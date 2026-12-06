"""Application service for the chat workflow (send message → LLM → stream response).

Transaction shape (deliberate): three short UoWs instead of one long one so the
DB transaction is never held open across the LLM call —
phase 1 persist user message + create run / phase 2 call LLM (no tx) /
phase 3 persist assistant message + finalize run.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from typing import Protocol

from application.dto import RUN_CANCELLED_BY_CLIENT, ChatRequestDTO, MessageDTO_Agent, RunDTO
from application.ports.llm import LLMMessage, LLMPort, LLMResponse
from application.utils.time import utcnow
from core.logging_config import get_logger
from domain.conversation.entity import Message, Run
from domain.conversation.exceptions import ConversationNotFoundException, LLMProviderException
from domain.conversation.repository import ConversationRepository, MessageRepository, RunRepository

logger = get_logger(__name__)

# 客户端断连后还在落库的 task。事件循环只弱引用 task（asyncio.create_task 文档的 Important），
# 请求那一侧的引用随生成器关闭而消失，这里拿住它直到做完
_detached_saves: set[asyncio.Future[list[str]]] = set()


class ChatUnitOfWork(Protocol):
    @property
    def conversation_repository(self) -> ConversationRepository: ...

    @property
    def message_repository(self) -> MessageRepository: ...

    @property
    def run_repository(self) -> RunRepository: ...

    async def __aenter__(self) -> ChatUnitOfWork: ...

    async def __aexit__(self, exc_type, exc, tb) -> None: ...

    async def commit(self) -> None: ...


@dataclass
class _StartedRun:
    """Phase-1 result: everything later phases need, detached from the UoW."""

    run_id: int
    user_message_id: int
    model: str | None
    llm_messages: list[LLMMessage]


class ChatApplicationService:
    """Orchestrates sending a message to LLM and streaming the response."""

    def __init__(
        self,
        uow_factory: Callable[..., ChatUnitOfWork],
        llm: LLMPort,
    ) -> None:
        self._uow_factory = uow_factory
        self._llm = llm

    # ------------------------------------------------------------------
    # Shared phases
    # ------------------------------------------------------------------
    async def _load_history(
        self, uow: ChatUnitOfWork, conversation_id: int, *, new_message: Message
    ) -> list[LLMMessage]:
        """Context for the LLM: the newest N messages in the order they were written,
        ending with ``new_message`` (the user message this turn has just stored)."""
        # 长对话上下文窗口：拿最近 N 条而不是最早 N 条
        messages = await uow.message_repository.list_recent_by_conversation(
            conversation_id, limit=200
        )
        # 顺序按落库顺序（自增 id），不按应用时钟写的 created_at：时钟回拨（NTP 校正、多节点
        # 时钟不一致）后，新消息的时间戳会比旧消息还早，按时间排它就不在最后。
        # 窗口本身仍按时间戳取（走 ix_messages_conversation_created），所以回拨得够远时
        # 这条新消息会排不进最近 N 条——它是这一轮要回答的问题，必须在，且在最后
        earlier = sorted((m for m in messages if m.id != new_message.id), key=lambda m: m.id or 0)
        return [LLMMessage(role=m.role, content=m.content) for m in (*earlier, new_message)]

    async def _start_run(
        self, conversation_id: int, dto: ChatRequestDTO, *, owner_id: int
    ) -> _StartedRun:
        """Phase 1: validate conversation + ownership, persist user message, create run."""
        async with self._uow_factory() as uow:
            conv = await uow.conversation_repository.get_by_id(conversation_id)
            # 归属断言必须先于任何写库：越权与不存在同 404
            if conv is None or not conv.belongs_to(owner_id):
                raise ConversationNotFoundException(conversation_id)

            # 发消息即视为会话活跃：bump updated_at，列表按"最近活跃"排序。
            # 只写 updated_at 且守卫 deleted_at IS NULL：整行回写会覆盖并发 PATCH、
            # 复活刚被软删的会话；守卫落空（期间被删）→ 404 并回滚本事务
            await uow.conversation_repository.touch_activity(conversation_id, at=utcnow())

            model = dto.model or conv.model
            now = utcnow()

            user_msg = Message(
                id=None,
                conversation_id=conversation_id,
                role="user",
                content=dto.message,
                created_at=now,
            )
            user_msg = await uow.message_repository.create(user_msg)

            run = Run(
                id=None,
                conversation_id=conversation_id,
                status="running",
                model=model,
                started_at=now,
                created_at=now,
            )
            run = await uow.run_repository.create(run)

            history = await self._load_history(uow, conversation_id, new_message=user_msg)

        llm_messages: list[LLMMessage] = []
        if conv.system_prompt:
            llm_messages.append(LLMMessage(role="system", content=conv.system_prompt))
        llm_messages.extend(history)

        assert run.id is not None and user_msg.id is not None
        return _StartedRun(
            run_id=run.id,
            user_message_id=user_msg.id,
            model=model,
            llm_messages=llm_messages,
        )

    async def _finalize_run(
        self,
        started: _StartedRun,
        conversation_id: int,
        *,
        content: str,
        prompt_tokens: int,
        completion_tokens: int,
        total_tokens: int,
    ) -> tuple[Message, Run | None]:
        """Phase 3: persist assistant message and mark run completed."""
        async with self._uow_factory() as uow:
            assistant_msg = Message(
                id=None,
                conversation_id=conversation_id,
                role="assistant",
                content=content,
                run_id=started.run_id,
                token_count=completion_tokens,
                created_at=utcnow(),
            )
            assistant_msg = await uow.message_repository.create(assistant_msg)

            run_entity = await uow.run_repository.get_by_id(started.run_id)
            if run_entity:
                run_entity.mark_completed(
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    total_tokens=total_tokens,
                )
                await uow.run_repository.update(run_entity)

        return assistant_msg, run_entity

    async def _fail_run(self, run_id: int, error: str) -> None:
        """Mark a run as failed (best effort, used on LLM errors and stream aborts)."""
        async with self._uow_factory() as uow:
            run_entity = await uow.run_repository.get_by_id(run_id)
            if run_entity and run_entity.status == "running":
                run_entity.mark_failed(error)
                await uow.run_repository.update(run_entity)

    async def _fail_run_safely(
        self, run_id: int, error: str, *, log_event: str, shielded: bool = False
    ) -> None:
        """Best-effort 收尾：失败仅记日志不再上抛（流已 200，不能因收尾再截断）。"""
        try:
            failing = self._fail_run(run_id, error)
            if shielded:
                # 断连路径：shield 保证收尾写库不被二次取消打断
                await asyncio.shield(failing)
            else:
                await failing
        except Exception as cleanup_exc:  # pragma: no cover - best effort
            logger.error(log_event, run_id=run_id, error=str(cleanup_exc))

    async def _finalize_stream_events(
        self,
        started: _StartedRun,
        conversation_id: int,
        *,
        full_content: str,
        prompt_tokens: int,
        completion_tokens: int,
        total_tokens: int,
    ) -> list[str]:
        """Phase 3 → 终态 SSE 事件序列：成功或失败都必须给客户端一个终态。

        phase-3 失败若不兜底，run 会永远停留在 running，且流已 200、
        客户端等不到任何终态事件。
        """
        try:
            assistant_msg, _ = await self._finalize_run(
                started,
                conversation_id,
                content=full_content,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                total_tokens=total_tokens,
            )
        except Exception as exc:
            logger.error("llm_stream_finalize_failed", error=str(exc), run_id=started.run_id)
            await self._fail_run_safely(
                started.run_id,
                f"finalize failed: {exc}",
                log_event="llm_stream_finalize_cleanup_failed",
            )
            return [
                _sse_event("error", {"message": "An error occurred while saving the response."}),
                _sse_event("done", {}),
            ]
        return [
            _sse_event(
                "message_complete",
                {
                    "message_id": assistant_msg.id,
                    "role": "assistant",
                    "content": full_content,
                },
            ),
            _sse_event(
                "run_complete",
                {
                    "run_id": started.run_id,
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": completion_tokens,
                    "total_tokens": total_tokens,
                },
            ),
            _sse_event("done", {}),
        ]

    # ------------------------------------------------------------------
    # Use cases
    # ------------------------------------------------------------------
    async def send_message_stream(
        self,
        conversation_id: int,
        dto: ChatRequestDTO,
        *,
        owner_id: int,
    ) -> AsyncIterator[str]:
        """Send a user message and stream the assistant response as SSE events.

        Phase 1（会话存在/归属校验、落用户消息）在这里同步 await 完成：
        校验失败的域异常在 StreamingResponse 构造之前抛出，路由能正常映射 4xx，
        而不是 200 之后流被掐断。
        """
        started = await self._start_run(conversation_id, dto, owner_id=owner_id)
        return self._stream_started_run(started, conversation_id, dto)

    async def _stream_started_run(
        self,
        started: _StartedRun,
        conversation_id: int,
        dto: ChatRequestDTO,
    ) -> AsyncIterator[str]:
        """Phases 2-3 as an SSE generator: stream LLM chunks, then finalize the run.

        Yields SSE-formatted strings: `data: {...}\\n\\n`
        """
        yield _sse_event(
            "message_created",
            {
                "message_id": started.user_message_id,
                "role": "user",
            },
        )

        # Phase 2: stream LLM response
        # 长回复有成百上千个 delta，用 list+join 累积保证与解释器无关的线性行为
        content_parts: list[str] = []
        prompt_tokens = 0
        completion_tokens = 0
        total_tokens = 0

        try:
            async for chunk in self._llm.stream(
                started.llm_messages,
                model=started.model,
                temperature=dto.temperature,
                max_tokens=dto.max_tokens,
            ):
                if chunk.content:
                    content_parts.append(chunk.content)
                    yield _sse_event(
                        "message_delta",
                        {
                            "content": chunk.content,
                        },
                    )
                # Capture usage from final chunk
                if chunk.total_tokens > 0:
                    prompt_tokens = chunk.prompt_tokens
                    completion_tokens = chunk.completion_tokens
                    total_tokens = chunk.total_tokens

        except (asyncio.CancelledError, GeneratorExit):
            # 客户端断连：CancelledError/GeneratorExit 是 BaseException，
            # 不收尾的话 Run 会永远停留在 running。
            logger.warning("llm_stream_cancelled", run_id=started.run_id)
            await self._fail_run_safely(
                started.run_id,
                RUN_CANCELLED_BY_CLIENT,
                log_event="llm_stream_cancel_cleanup_failed",
                shielded=True,
            )
            raise
        except Exception as exc:
            logger.error("llm_stream_failed", error=str(exc), run_id=started.run_id)
            # 收尾也要 best-effort：流已 200，收尾再抛会让客户端连 error/done 都收不到
            await self._fail_run_safely(
                started.run_id, str(exc), log_event="llm_stream_fail_cleanup_failed"
            )
            yield _sse_event(
                "error", {"message": "An error occurred while generating the response."}
            )
            yield _sse_event("done", {})
            return

        # Phase 3: persist assistant message and complete run（含失败兜底）
        # shield：客户端在落库期间断连时，CancelledError 只打断这里的等待，落库在自己的
        # task 里照常做完——回复已经完整生成，不能丢；落库真失败了，里面的兜底把 run 标成
        # failed。不 shield 的话落库被回滚、又没人收尾，run 永远停在 running。
        saving = asyncio.ensure_future(
            self._finalize_stream_events(
                started,
                conversation_id,
                full_content="".join(content_parts),
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                total_tokens=total_tokens,
            )
        )
        _detached_saves.add(saving)
        saving.add_done_callback(_detached_saves.discard)
        try:
            events = await asyncio.shield(saving)
        except asyncio.CancelledError:
            logger.warning("llm_stream_cancelled_while_saving", run_id=started.run_id)
            raise
        for event in events:
            yield event

    async def send_message_sync(
        self,
        conversation_id: int,
        dto: ChatRequestDTO,
        *,
        owner_id: int,
    ) -> dict:
        """Send a user message and return the full assistant response (non-streaming)."""
        started = await self._start_run(conversation_id, dto, owner_id=owner_id)

        # Phase 2: call LLM
        try:
            response: LLMResponse = await self._llm.generate(
                started.llm_messages,
                model=started.model,
                temperature=dto.temperature,
                max_tokens=dto.max_tokens,
            )
        except Exception as exc:
            logger.error("llm_generate_failed", error=str(exc), run_id=started.run_id)
            # best-effort 收尾：不能让收尾异常顶掉要抛给调用方的 LLMProviderException
            await self._fail_run_safely(
                started.run_id, str(exc), log_event="llm_generate_fail_cleanup_failed"
            )
            # 上游报错原文已记日志和 run 记录；不放进响应 message，避免把上游内部信息返回给调用方
            raise LLMProviderException()

        # Phase 3: persist assistant message and complete run
        # 与流式路径同纪律：phase-3 失败必须把 run 收敛到终态再抛
        try:
            assistant_msg, run_entity = await self._finalize_run(
                started,
                conversation_id,
                content=response.content,
                prompt_tokens=response.prompt_tokens,
                completion_tokens=response.completion_tokens,
                total_tokens=response.total_tokens,
            )
        except Exception as exc:
            logger.error("llm_generate_finalize_failed", error=str(exc), run_id=started.run_id)
            await self._fail_run_safely(
                started.run_id,
                f"finalize failed: {exc}",
                log_event="llm_generate_finalize_cleanup_failed",
            )
            raise

        return {
            "message": MessageDTO_Agent.model_validate(assistant_msg).model_dump(),
            "run": RunDTO.model_validate(run_entity).model_dump() if run_entity else None,
        }


def _sse_event(event: str, data: dict) -> str:
    """Format an SSE event string."""
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
