"""Property tests: every bug fixed in the chat / LLM / persistence core, restated as a law.

Each test names the fix it guards in a ``# bug <sha>: ...`` comment and quantifies over the
input space the original bug lived in (Hypothesis), or enumerates it completely when the space
is finite and can be read off the code (routes, checkpoints, repository methods). The idle
pre-ping tests at the end are invariants, not fixed bugs: that code is not committed yet.

The harness at the top is shared with ``test_property_chat_db_invariants``: the real services
and the real SQLAlchemy Unit of Work on in-memory SQLite, with a checkpoint (``Probe``) in front
of every await the chat service makes on a collaborator. A checkpoint can inject a failure,
cancel the request task (what a client disconnect does) or run another request in between.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import re
import time
import types
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import timezone
from functools import cache, cached_property, partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
from fastapi import FastAPI
from fastapi.routing import APIRoute
from httpx import ASGITransport, AsyncClient
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st
from pydantic import BaseModel, ValidationError
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine
from sqlalchemy.pool import AsyncAdaptedQueuePool

import domain.conversation.entity as conversation_entities
import infrastructure.database as database_module
from api.dependencies import get_chat_service, get_conversation_service, get_current_user
from api.routes.chat import router as chat_router
from api.routes.conversations import router as conversations_router
from application.dto import (
    DB_INT_MAX,
    ChatRequestDTO,
    CreateAgentConfigDTO,
    CreateConversationDTO,
    UpdateAgentConfigDTO,
    UpdateConversationDTO,
    UserDTO,
)
from application.ports.llm import LLMChunk, LLMMessage, LLMResponse, ToolCall
from application.services.chat_service import ChatApplicationService
from application.services.conversation_service import ConversationApplicationService
from application.utils.time import utcnow
from core.config import settings as app_settings
from core.exceptions import register_exception_handlers
from domain.common.exceptions import BusinessException
from domain.conversation.entity import AgentConfig, Conversation, Message, Run
from domain.conversation.exceptions import (
    AgentConfigNameExistsException,
    AgentConfigNotFoundException,
    ConversationNotFoundException,
    LLMProviderException,
    RunNotFoundException,
)
from domain.document.entity import Document
from domain.file_asset.entity import FileAsset
from domain.user.entity import User
from domain.user.oauth_account import OAuthAccount
from infrastructure.database import _install_idle_pre_ping, _run_alembic_upgrade_to_head
from infrastructure.external.llm import openai_provider
from infrastructure.external.llm._shared import UpstreamResponseError
from infrastructure.external.llm.openai_provider import OpenAIProvider
from infrastructure.models import Base
from infrastructure.models.conversation import (
    AgentConfigModel,
    ConversationModel,
    MessageModel,
    RunModel,
)
from infrastructure.repositories.agent_config_repository import SQLAlchemyAgentConfigRepository
from infrastructure.repositories.conversation_repository import SQLAlchemyConversationRepository
from infrastructure.repositories.run_repository import SQLAlchemyRunRepository
from infrastructure.unit_of_work import SQLAlchemyUnitOfWork
from shared.codes import BusinessCode
from tests.test_base_repository import Tag, TagRepository, _TagBase
from tests.test_delete_response_shape import _FakeDeleteService
from tests.test_llm_openai_provider_tools import _FakeCompletions

OWNER = 1
STRANGER = 2
BACKEND = Path(__file__).resolve().parent.parent

# The conftest factories return a fresh database per call, so sharing the fixture object between
# Hypothesis examples is safe.
FRESH_DB_PER_EXAMPLE = [HealthCheck.function_scoped_fixture]


# ---------------------------------------------------------------------------
# Harness: checkpoints, the probed Unit of Work, the scripted LLM, the world
# ---------------------------------------------------------------------------


class InjectedFault(RuntimeError):
    """Stands for an infrastructure failure (database down, network drop) at a checkpoint."""


Action = str | Callable[[], Awaitable[None]]


class Probe:
    """Deterministic checkpoint hook threaded through the Unit of Work and the fake LLM.

    ``actions`` maps the ordinal of a checkpoint to what happens there: ``"fault"`` raises
    ``InjectedFault``, ``"cancel"`` cancels the request task the way a client disconnect does,
    and a coroutine function is awaited (another request landing in between).
    """

    def __init__(self, actions: Mapping[int, Action] | None = None) -> None:
        self.labels: list[str] = []
        self.actions = dict(actions or {})
        self.request_task: asyncio.Future | None = None

    async def __call__(self, label: str) -> None:
        action = self.actions.get(len(self.labels))
        self.labels.append(label)
        if action == "fault":
            raise InjectedFault(label)
        if action == "cancel":
            assert self.request_task is not None
            self.request_task.cancel()
            await asyncio.sleep(0)
        elif callable(action):
            await action()


class _ProbedRepository:
    """Puts a checkpoint in front of every repository call."""

    def __init__(self, target: object, tag: str, probe: Probe) -> None:
        self._target = target
        self._tag = tag
        self._probe = probe

    def __getattr__(self, name: str) -> Callable[..., Awaitable[Any]]:
        method = getattr(self._target, name)

        async def checkpointed(*args: Any, **kwargs: Any) -> Any:
            await self._probe(f"{self._tag}.{name}")
            return await method(*args, **kwargs)

        return checkpointed


class ProbedUnitOfWork(SQLAlchemyUnitOfWork):
    """The real SQLAlchemy Unit of Work with a checkpoint before each step a service awaits.

    ``<tag>.committed`` sits after the commit went through: a fault there is the ambiguous
    commit (the database committed, the caller saw an error).
    """

    def __init__(self, sessions, probe: Probe, ordinal: int, *, readonly: bool = False) -> None:
        super().__init__(sessions, readonly=readonly)
        self._probe = probe
        self._tag = f"uow{ordinal}"

    def _probed(self, name: str) -> Any:
        real = getattr(SQLAlchemyUnitOfWork, name).func(self)
        tag = f"{self._tag}.{name.removesuffix('_repository')}"
        return _ProbedRepository(real, tag, self._probe)

    @property
    def conversation_repository(self) -> Any:
        return self._probed("conversation_repository")

    @property
    def message_repository(self) -> Any:
        return self._probed("message_repository")

    @property
    def run_repository(self) -> Any:
        return self._probed("run_repository")

    async def __aenter__(self) -> ProbedUnitOfWork:
        await self._probe(f"{self._tag}.enter")
        await super().__aenter__()
        return self

    async def commit(self) -> None:
        await self._probe(f"{self._tag}.commit")
        await super().commit()
        await self._probe(f"{self._tag}.committed")


class ChatWorld:
    """Real chat + conversation services on one in-memory SQLite database."""

    def __init__(self, engine: AsyncEngine) -> None:
        self.engine = engine
        self.sessions = async_sessionmaker(engine, expire_on_commit=False)
        self.probe = Probe()
        self._uows = 0

    def arm(self, actions: Mapping[int, Action] | None = None) -> Probe:
        """Start a fresh request: new checkpoint log, Unit of Work ordinals from 1."""
        self.probe = Probe(actions)
        self._uows = 0
        return self.probe

    def uow(self, **kwargs: Any) -> SQLAlchemyUnitOfWork:
        return SQLAlchemyUnitOfWork(self.sessions, **kwargs)

    def probed_uow(self, **kwargs: Any) -> ProbedUnitOfWork:
        self._uows += 1
        return ProbedUnitOfWork(self.sessions, self.probe, self._uows, **kwargs)

    def chat(self, llm: Any) -> ChatApplicationService:
        return ChatApplicationService(self.probed_uow, llm)

    @property
    def conversations(self) -> ConversationApplicationService:
        return ConversationApplicationService(self.uow)

    async def new_conversation(self, *, owner_id: int | None = OWNER, **fields: Any) -> int:
        now = utcnow()
        fields.setdefault("title", "t")
        conversation = Conversation(owner_id=owner_id, created_at=now, updated_at=now, **fields)
        async with self.uow() as uow:
            created = await uow.conversation_repository.create(conversation)
        assert created.id is not None
        return created.id

    async def conversation(self, conversation_id: int) -> Conversation:
        async with self.uow(readonly=True) as uow:
            found = await uow.conversation_repository.get_by_id(
                conversation_id, include_deleted=True
            )
        assert found is not None
        return found

    async def runs(self, conversation_id: int) -> list[Run]:
        async with self.uow(readonly=True) as uow:
            return await uow.run_repository.list_by_conversation(conversation_id, limit=1000)

    async def messages(self, conversation_id: int) -> list[Message]:
        async with self.uow(readonly=True) as uow:
            return await uow.message_repository.list_by_conversation(conversation_id, limit=1000)

    async def dump(self) -> dict[str, list[tuple]]:
        """Every row of every table: the whole persistent state, for before/after comparison."""
        async with self.engine.connect() as connection:
            return {
                table.name: sorted(
                    (tuple(row) for row in (await connection.execute(sa.select(table))).all()),
                    key=repr,
                )
                for table in Base.metadata.sorted_tables
            }


class ScriptedLLM:
    """LLMPort fake: replays ``chunks``, then raises ``error`` if one is given."""

    def __init__(
        self, world: ChatWorld, chunks: Sequence[LLMChunk] = (), *, error: Exception | None = None
    ) -> None:
        self._world = world
        self._chunks = list(chunks)
        self._error = error
        self.calls: list[list[LLMMessage]] = []

    async def generate(self, messages: list[LLMMessage], **kwargs: Any) -> LLMResponse:
        self.calls.append(list(messages))
        await self._world.probe("llm.generate")
        if self._error is not None:
            raise self._error
        last = self._chunks[-1] if self._chunks else LLMChunk()
        return LLMResponse(
            content="".join(chunk.content for chunk in self._chunks),
            model="scripted",
            prompt_tokens=last.prompt_tokens,
            completion_tokens=last.completion_tokens,
            total_tokens=last.total_tokens,
        )

    async def stream(self, messages: list[LLMMessage], **kwargs: Any) -> AsyncIterator[LLMChunk]:
        self.calls.append(list(messages))
        for chunk in self._chunks:
            await self._world.probe("llm.next")
            yield chunk
        await self._world.probe("llm.next")
        if self._error is not None:
            raise self._error


def llm_scripts(max_size: int = 3) -> st.SearchStrategy[list[LLMChunk]]:
    """Chunk sequences a provider may deliver: text deltas, empty deltas, usage-bearing chunks."""
    tokens = st.integers(0, 40)
    chunk = st.builds(
        LLMChunk,
        content=st.text(max_size=4),
        prompt_tokens=tokens,
        completion_tokens=tokens,
        total_tokens=tokens,
    )
    return st.lists(chunk, max_size=max_size)


def parse_sse(frame: str) -> tuple[str, dict]:
    """Decode one frame as an SSE client would; fail if it is not exactly one event."""
    assert frame.endswith("\n\n") and "\r" not in frame
    head, data = frame[:-2].split("\n")
    assert head.startswith("event: ") and data.startswith("data: ")
    return head.removeprefix("event: "), json.loads(data.removeprefix("data: "))


async def settle() -> None:
    """Let detached work (the shielded run cleanup) finish before the database is inspected."""
    me = asyncio.current_task()
    others = [task for task in asyncio.all_tasks() if task is not me]
    if others:
        await asyncio.gather(*others, return_exceptions=True)


async def as_request(world: ChatWorld, call: Callable[[], Awaitable[Any]]) -> Any:
    """Run ``call`` as its own task (the HTTP request task) and return its result or exception."""
    task = asyncio.ensure_future(call())
    world.probe.request_task = task
    outcome = (await asyncio.gather(task, return_exceptions=True))[0]
    await settle()
    return outcome


async def request_stream(
    world: ChatWorld,
    llm: Any,
    conversation_id: int,
    *,
    owner_id: int = OWNER,
    dto: ChatRequestDTO | None = None,
    close_after: int | None = None,
) -> tuple[list[tuple[str, dict]], BaseException | None]:
    """Play one streaming chat request; ``close_after=N`` hangs up after N events.

    Returns the decoded events the client received and what ended the request task
    (``None`` for a normal end).
    """
    frames: list[str] = []

    async def request() -> None:
        stream = await world.chat(llm).send_message_stream(
            conversation_id, dto or ChatRequestDTO(message="hi"), owner_id=owner_id
        )
        try:
            if close_after != 0:
                async for frame in stream:
                    frames.append(frame)
                    if len(frames) == close_after:
                        break
        finally:
            await stream.aclose()

    outcome = await as_request(world, request)
    return [parse_sse(frame) for frame in frames], outcome


async def request_sync(
    world: ChatWorld, llm: Any, conversation_id: int, *, owner_id: int = OWNER
) -> Any:
    """Play one non-streaming chat request; returns the payload or the exception it raised."""
    dto = ChatRequestDTO(message="hi", stream=False)
    return await as_request(
        world, lambda: world.chat(llm).send_message_sync(conversation_id, dto, owner_id=owner_id)
    )


def build_app(world: ChatWorld, llm: Any, *, user_id: int = OWNER) -> FastAPI:
    """The real routers and exception handlers on the services of ``world``, as ``user_id``."""
    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(conversations_router, prefix="/api/v1")
    app.include_router(chat_router, prefix="/api/v1")
    app.dependency_overrides[get_current_user] = lambda: UserDTO(
        id=user_id, username=f"u{user_id}", email=f"u{user_id}@example.com"
    )
    app.dependency_overrides[get_conversation_service] = lambda: world.conversations
    app.dependency_overrides[get_chat_service] = lambda: world.chat(llm)
    return app


@asynccontextmanager
async def http_client(world: ChatWorld, llm: Any, *, user_id: int = OWNER) -> AsyncIterator:
    """An HTTP client on ``build_app``; a 500 comes back as a response, as it would in prod."""
    transport = ASGITransport(
        app=build_app(world, llm, user_id=user_id), raise_app_exceptions=False
    )
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


UNREACHABLE = ("missing", "foreign", "orphan", "deleted")


async def unreachable_conversation(world: ChatWorld, scenario: str) -> int:
    """A conversation id that ``OWNER`` must not be able to tell apart from a missing one."""
    if scenario == "missing":
        return await world.new_conversation(owner_id=STRANGER) + 1000
    if scenario == "foreign":
        return await world.new_conversation(owner_id=STRANGER)
    if scenario == "orphan":
        return await world.new_conversation(owner_id=None)
    conversation_id = await world.new_conversation(owner_id=OWNER)
    await world.conversations.delete_conversation(conversation_id, owner_id=OWNER)
    return conversation_id


def conversation_routes() -> list[APIRoute]:
    """Every route of the two routers that addresses one conversation."""
    return [
        route
        for router in (conversations_router, chat_router)
        for route in router.routes
        if isinstance(route, APIRoute) and "{conversation_id}" in route.path
    ]


# One valid body per request model. Totality over the routes is asserted where it is used, so a
# new route with a new body model fails loudly instead of being skipped.
VALID_BODIES: dict[type[BaseModel], list[dict]] = {
    ChatRequestDTO: [{"message": "hi", "stream": True}, {"message": "hi", "stream": False}],
    UpdateConversationDTO: [{"title": "renamed"}],
}


def requests_for(route: APIRoute, conversation_id: int) -> Iterator[tuple[str, str, dict | None]]:
    """(method, url, json body) for every method and body variant of ``route``."""
    url = "/api/v1" + route.path.format(conversation_id=conversation_id)
    bodies: list[dict | None] = [None]
    if route.body_field is not None:
        body_model = route.body_field.field_info.annotation
        assert body_model in VALID_BODIES, f"add a valid body for {body_model} to VALID_BODIES"
        bodies = list(VALID_BODIES[body_model])
    for method in sorted(route.methods):
        for body in bodies:
            yield method, url, body


# ---------------------------------------------------------------------------
# Unit of Work
# ---------------------------------------------------------------------------

_EXCEPTION_BASES = (Exception, LookupError, asyncio.CancelledError, BaseException)


@st.composite
def block_exits(draw: st.DrawFn) -> BaseException | None:
    """How an ``async with uow`` block ends: cleanly, or by any exception, truthy or falsy."""
    if draw(st.booleans()):
        return None
    truthy = draw(st.booleans())
    base = draw(st.sampled_from(_EXCEPTION_BASES))
    return type("DrawnError", (base,), {"__bool__": lambda self: truthy})()


async def _leave_block(block: Callable[[], Awaitable[None]], exit_with: BaseException | None):
    if exit_with is None:
        await block()
        return
    with pytest.raises(type(exit_with)) as raised:
        await block()
    assert raised.value is exit_with


# bug 3348c80: (a) a falsy exception instance skipped the rollback and committed the block;
# (b) the _committed flag dropped every write made after an explicit mid-block commit;
# (c) commit was skipped when the session had not begun, losing pending objects.
@settings(max_examples=18, suppress_health_check=FRESH_DB_PER_EXAMPLE)
@given(
    ops=st.lists(st.sampled_from(["create", "add", "commit"]), max_size=6), exit_with=block_exits()
)
async def test_uow_block_persists_exactly_the_writes_it_committed(
    sqlite_engine, ops, exit_with
) -> None:
    async with sqlite_engine() as engine:
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        progress = {"written": 0, "durable": 0}

        async def block() -> None:
            async with SQLAlchemyUnitOfWork(sessions) as uow:
                for op in ops:
                    if op == "commit":
                        await uow.commit()
                        progress["durable"] = progress["written"]
                    elif op == "create":  # flushed write, as every repository does
                        await uow.conversation_repository.create(Conversation(title="c"))
                        progress["written"] += 1
                    else:  # pending object the session has not flushed yet
                        assert uow.session is not None
                        uow.session.add(ConversationModel(title="p"))
                        progress["written"] += 1
                if exit_with is not None:
                    raise exit_with
            progress["durable"] = progress["written"]

        await _leave_block(block, exit_with)

        async with SQLAlchemyUnitOfWork(sessions, readonly=True) as uow:
            assert await uow.conversation_repository.count() == progress["durable"]


class _FailingSession:
    """A session whose transaction cannot start (pool exhausted, cancelled while connecting)."""

    def __init__(self, error: BaseException) -> None:
        self._error = error
        self.closed = 0

    @property
    def sync_session(self) -> Any:
        raise self._error

    async def begin(self) -> None:
        raise self._error

    async def close(self) -> None:
        self.closed += 1


# bug 3348c80: when starting the transaction failed inside __aenter__ the session leaked,
# because __aexit__ never runs for a context that was not entered.
@given(base=st.sampled_from(_EXCEPTION_BASES), readonly=st.booleans())
async def test_uow_enter_failure_closes_the_session_for_any_error(base, readonly) -> None:
    error = type("DrawnError", (base,), {})("cannot begin")
    session = _FailingSession(error)
    uow = SQLAlchemyUnitOfWork(lambda: session, readonly=readonly)

    with pytest.raises(base) as raised:
        await uow.__aenter__()

    assert raised.value is error
    assert session.closed == 1
    assert uow.session is None
    with pytest.raises(RuntimeError, match="not entered"):
        uow.conversation_repository


def repository_names(uow_class: type = SQLAlchemyUnitOfWork) -> list[str]:
    """Every repository a Unit of Work class exposes, read off the class and its bases."""
    return sorted(
        name
        for klass in uow_class.__mro__
        for name, member in vars(klass).items()
        if isinstance(member, cached_property)
    )


def _uow_subclass(depth: int) -> type[SQLAlchemyUnitOfWork]:
    """A Unit of Work ``depth`` subclasses deep; each level adds one repository of its own."""
    klass: type[SQLAlchemyUnitOfWork] = SQLAlchemyUnitOfWork
    for level in range(depth):
        own = cached_property(lambda self: SimpleNamespace(session=self._require_session()))
        klass = type(f"Level{level}UoW", (klass,), {f"level{level}_repository": own})
    return klass


# bug cd59d3d / 3348c80: repositories cached on the Unit of Work stayed bound to the previous,
# closed session; the first fix only cleared the ones declared on the concrete class.
@given(depth=st.integers(0, 2), data=st.data())
async def test_repositories_never_outlive_the_session_they_were_built_on(depth, data) -> None:
    uow = _uow_subclass(depth)(async_sessionmaker(expire_on_commit=False))
    names = repository_names(type(uow))
    assert len(names) == len(repository_names()) + depth
    blocks = data.draw(
        st.lists(st.lists(st.sampled_from(names), unique=True), min_size=2, max_size=4)
    )
    seen_sessions = []

    for touched in blocks:
        async with uow:
            assert uow.session is not None and uow.session not in seen_sessions
            seen_sessions.append(uow.session)
            for name in touched:
                assert getattr(uow, name).session is uow.session
        assert not set(names) & set(vars(uow))
        for name in names:
            with pytest.raises(RuntimeError, match="not entered"):
                getattr(uow, name)


@dataclass
class _Seed:
    """One persisted row of every aggregate, so every repository method has a real target."""

    user: User
    conversation: Conversation
    message: Message
    run: Run
    config: AgentConfig
    asset: FileAsset
    document: Document

    def persisted(self) -> dict[str, Any]:
        return {
            "user": self.user,
            "conversation": self.conversation,
            "message": self.message,
            "run": self.run,
            "config": self.config,
            "asset": self.asset,
            "document": self.document,
        }

    def fresh(self) -> dict[str, Any]:
        now = utcnow()
        stamps = {"created_at": now, "updated_at": now}
        return {
            "user": User(username="fresh", email="fresh@example.com", **stamps),
            "account": OAuthAccount(
                user_id=self.user.id, provider="google", provider_sub="fresh", created_at=now
            ),
            "conversation": Conversation(title="fresh", owner_id=self.user.id, **stamps),
            "message": Message(conversation_id=self.conversation.id, content="m", created_at=now),
            "run": Run(conversation_id=self.conversation.id, created_at=now),
            "config": AgentConfig(name="fresh", **stamps),
            "asset": FileAsset(owner_id=self.user.id, key="fresh-key", **stamps),
            "document": Document(owner_id=self.user.id, file_asset_id=self.asset.id, **stamps),
        }

    def scalars(self) -> dict[str, Any]:
        ids = {f"{name}_id": entity.id for name, entity in self.persisted().items()}
        return ids | {
            "at": utcnow(),
            "claimed_at": utcnow(),
            "seen_status": self.document.status,
            "seen_updated_at": self.document.updated_at,
            "name": self.config.name,
            "key": self.asset.key,
            "username": self.user.username,
            "email": self.user.email,
            "provider": "google",
            "provider_sub": "seeded",
        }


async def _seed(sessions) -> _Seed:
    now = utcnow()
    stamps = {"created_at": now, "updated_at": now}
    async with SQLAlchemyUnitOfWork(sessions) as uow:
        user = await uow.user_repository.create(User(username="u", email="u@example.com", **stamps))
        await uow.user_repository.add_oauth_account(
            OAuthAccount(user_id=user.id, provider="google", provider_sub="seeded", created_at=now)
        )
        conversation = await uow.conversation_repository.create(
            Conversation(title="seeded", owner_id=user.id, **stamps)
        )
        run = await uow.run_repository.create(Run(conversation_id=conversation.id, created_at=now))
        message = await uow.message_repository.create(
            Message(conversation_id=conversation.id, content="seeded", created_at=now)
        )
        config = await uow.agent_config_repository.create(AgentConfig(name="seeded", **stamps))
        asset = await uow.file_asset_repository.create(
            FileAsset(owner_id=user.id, key="seeded-key", **stamps)
        )
        document = await uow.document_repository.create(
            Document(owner_id=user.id, file_asset_id=asset.id, **stamps)
        )
    return _Seed(user, conversation, message, run, config, asset, document)


def _arguments(method: Callable[..., Any], seed: _Seed) -> dict[str, Any]:
    """Valid arguments for a repository method, resolved from its required parameter names."""
    creates = method.__name__.startswith(("create", "add_"))
    entities = seed.fresh() if creates else seed.persisted()
    known = seed.scalars() | entities
    required = [
        name
        for name, parameter in inspect.signature(method).parameters.items()
        if parameter.default is inspect.Parameter.empty
    ]
    missing = [name for name in required if name not in known]
    assert not missing, f"teach _Seed how to fill {method.__qualname__}({', '.join(missing)})"
    return {name: known[name] for name in required}


def _repository_methods(uow: SQLAlchemyUnitOfWork) -> Iterator[tuple[str, str]]:
    for repository_name in repository_names():
        repository = getattr(uow, repository_name)
        for method_name, _ in inspect.getmembers(type(repository), inspect.iscoroutinefunction):
            if not method_name.startswith("_"):
                yield repository_name, method_name


def record_statements(engine: AsyncEngine) -> list[str]:
    """Every statement ``engine`` sends from now on, in order."""
    statements: list[str] = []
    sa.event.listen(
        engine.sync_engine,
        "before_cursor_execute",
        lambda conn, cursor, statement, *rest: statements.append(statement),
    )
    return statements


class _Undo(Exception):
    """Raised to leave a writable Unit of Work by the rollback path."""


async def call_and_undo(world: ChatWorld, seed: _Seed, repository_name: str, method: str) -> None:
    """Call one repository method with valid arguments, then roll back whatever it wrote."""
    with pytest.raises(_Undo):
        async with world.uow() as uow:
            bound = getattr(getattr(uow, repository_name), method)
            await bound(**_arguments(bound, seed))
            raise _Undo


_DML = re.compile(r"^\s*(INSERT|UPDATE|DELETE)\b", re.IGNORECASE)


# bug 3348c80: a read-only Unit of Work silently discarded writes (and commit() was a no-op).
# invariant [PROVED-EXHAUSTIVE; every public method of every repository the Unit of Work
# exposes, both read from the code, each called once with one valid set of arguments]: a
# read-only Unit of Work rejects every repository method that writes and persists nothing;
# every method that only reads keeps working.
async def test_readonly_uow_rejects_every_write_of_every_repository(sqlite_engine) -> None:
    async with sqlite_engine() as engine:
        world = ChatWorld(engine)
        seed = await _seed(world.sessions)
        statements = record_statements(engine)
        before = await world.dump()
        async with world.uow(readonly=True) as uow:
            methods = list(_repository_methods(uow))
        writers = set()

        for repository_name, method_name in methods:
            # Classify by what the method really sends, under a writable Unit of Work.
            del statements[:]
            await call_and_undo(world, seed, repository_name, method_name)
            writes = any(_DML.match(statement) for statement in statements)

            async with world.uow(readonly=True) as uow:
                method = getattr(getattr(uow, repository_name), method_name)
                if writes:
                    writers.add(repository_name)
                    with pytest.raises(RuntimeError, match="read-only"):
                        await method(**_arguments(method, seed))
                else:
                    await method(**_arguments(method, seed))

        assert writers == set(repository_names())  # every repository has at least one writer
        async with world.uow(readonly=True) as uow:
            with pytest.raises(RuntimeError, match="read-only"):
                await uow.commit()
        assert await world.dump() == before


# ---------------------------------------------------------------------------
# Chat service: disconnects and failures at every checkpoint
# ---------------------------------------------------------------------------

SAVE_ERROR = ("error", {"message": "An error occurred while saving the response."})
GENERATION_ERROR = ("error", {"message": "An error occurred while generating the response."})
DONE: tuple[str, dict[str, Any]] = ("done", {})


async def play(world: ChatWorld, mode: str, llm: Any, conversation_id: int) -> tuple[list, Any]:
    """One chat request in either mode -> (events the client received, how the request ended)."""
    if mode == "stream":
        return await request_stream(world, llm, conversation_id)
    return [], await request_sync(world, llm, conversation_id)


async def undisturbed(world: ChatWorld, mode: str, script: Sequence[LLMChunk]) -> tuple[list, list]:
    """Checkpoint labels and client events of one request nothing interferes with."""
    conversation_id = await world.new_conversation()
    probe = world.arm()
    events, outcome = await play(world, mode, ScriptedLLM(world, script), conversation_id)
    assert not isinstance(outcome, BaseException)
    return probe.labels, events


def after_generation(labels: list[str]) -> range:
    """Ordinals of the checkpoints that follow the last LLM await: saving the reply."""
    last_llm = max(i for i, label in enumerate(labels) if label.startswith("llm."))
    return range(last_llm + 1, len(labels))


def last_unit_of_work(labels: list[str]) -> list[int]:
    """Ordinals of the checkpoints of the Unit of Work opened last (the run cleanup)."""
    tag = max((label.split(".")[0] for label in labels if label.startswith("uow")), key=len)
    newest = max(label.split(".")[0] for label in labels if len(label.split(".")[0]) == len(tag))
    return [i for i, label in enumerate(labels) if label.startswith(newest + ".")]


def generation_cuts(labels: list[str], events: list) -> list[dict]:
    """Every point of the generation phase at which the client can go away.

    Either the request task is cancelled while the service awaits the provider, or the
    response generator is closed while it is suspended on a delta it has just sent.
    """
    deltas = sum(1 for name, _ in events if name == "message_delta")
    cancels = [{"actions": {i: "cancel"}} for i, label in enumerate(labels) if label == "llm.next"]
    closes = [{"actions": {}, "close_after": 1 + sent} for sent in range(1, deltas + 1)]
    return cancels + closes


# bug a69faa2: a client disconnect during generation (CancelledError in the task, or
# GeneratorExit at a yield) skipped the cleanup and left the run in 'running' forever.
@settings(max_examples=6, suppress_health_check=FRESH_DB_PER_EXAMPLE)
@given(script=llm_scripts())
@example(script=[LLMChunk(content="a"), LLMChunk(content="b"), LLMChunk(total_tokens=3)])
async def test_client_disconnect_during_generation_always_fails_the_run(
    sqlite_engine, script
) -> None:
    async with sqlite_engine() as engine:
        world = ChatWorld(engine)
        labels, events = await undisturbed(world, "stream", script)

        for cut in generation_cuts(labels, events):
            conversation_id = await world.new_conversation()
            world.arm(cut["actions"])
            received, outcome = await request_stream(
                world,
                ScriptedLLM(world, script),
                conversation_id,
                close_after=cut.get("close_after"),
            )

            (run,) = await world.runs(conversation_id)
            assert (run.status, run.error_message) == ("failed", "stream cancelled by client")
            assert run.completed_at is not None
            assert [m.role for m in await world.messages(conversation_id)] == ["user"]
            assert received[1:] == events[1 : len(received)] and DONE not in received
            assert isinstance(outcome, asyncio.CancelledError) == bool(cut["actions"])


# bug a69faa2: the cleanup write ran unshielded, so a second cancellation arriving while the
# run was being marked failed aborted that write and the run stayed 'running'.
@settings(max_examples=2, suppress_health_check=FRESH_DB_PER_EXAMPLE)
@given(script=llm_scripts(max_size=2))
@example(script=[LLMChunk(content="a"), LLMChunk(content="b")])
async def test_second_cancellation_cannot_interrupt_the_run_cleanup(sqlite_engine, script) -> None:
    async with sqlite_engine() as engine:
        world = ChatWorld(engine)
        labels, events = await undisturbed(world, "stream", script)

        for cut in generation_cuts(labels, events):
            conversation_id = await world.new_conversation()
            probe = world.arm(cut["actions"])
            llm = ScriptedLLM(world, script)
            await request_stream(world, llm, conversation_id, close_after=cut.get("close_after"))
            cleanup = last_unit_of_work(probe.labels)
            assert cleanup and min(cleanup) > max(cut["actions"], default=-1)

            for again in cleanup:
                conversation_id = await world.new_conversation()
                world.arm(cut["actions"] | {again: "cancel"})
                _, outcome = await request_stream(
                    world, llm, conversation_id, close_after=cut.get("close_after")
                )

                assert isinstance(outcome, asyncio.CancelledError)
                assert [run.status for run in await world.runs(conversation_id)] == ["failed"]


# bug 4063c0e: a failure while saving the reply left the run 'running' and, when streaming,
# ended the stream without any terminal event (stream: phase 3 had no fallback; sync: same).
# bug a69faa2: the cleanup flipped runs that were already terminal (commit went through, the
# caller saw an error): only a run that is still 'running' may be marked failed.
@settings(max_examples=6, suppress_health_check=FRESH_DB_PER_EXAMPLE)
@given(script=llm_scripts(), mode=st.sampled_from(["stream", "sync"]))
async def test_failure_while_saving_the_reply_ends_the_run_and_tells_the_client(
    sqlite_engine, script, mode
) -> None:
    async with sqlite_engine() as engine:
        world = ChatWorld(engine)
        labels, _ = await undisturbed(world, mode, script)

        for at in after_generation(labels):
            conversation_id = await world.new_conversation()
            world.arm({at: "fault"})
            events, outcome = await play(world, mode, ScriptedLLM(world, script), conversation_id)

            (run,) = await world.runs(conversation_id)
            replies = [m for m in await world.messages(conversation_id) if m.role == "assistant"]
            assert run.status in {"completed", "failed"}, labels[at]
            assert (run.status == "completed") == (len(replies) == 1), labels[at]
            if mode == "stream":
                assert outcome is None and events[-2:] == [SAVE_ERROR, DONE], labels[at]
            else:
                assert isinstance(outcome, InjectedFault) and outcome.args == (labels[at],)


def _client_view(events: list, outcome: Any) -> tuple:
    """What the caller can observe of a failed request, without row ids."""
    visible = [event for event in events if event[0] != "message_created"]
    return visible, type(outcome), getattr(outcome, "args", None)


# bug 4063c0e: when marking the run failed itself failed, that second error replaced the
# outcome the client was owed: no error/done events (stream), a raw DB error instead of
# LLMProviderException or of the original save error (sync).
@settings(max_examples=7, suppress_health_check=FRESH_DB_PER_EXAMPLE)
@given(
    script=llm_scripts(max_size=2),
    mode=st.sampled_from(["stream", "sync"]),
    upstream_fails=st.booleans(),
    data=st.data(),
)
async def test_cleanup_failure_never_changes_what_the_client_is_told(
    sqlite_engine, script, mode, upstream_fails, data
) -> None:
    async with sqlite_engine() as engine:
        world = ChatWorld(engine)
        error = RuntimeError("upstream exploded") if upstream_fails else None
        first: dict[int, Action] = {}
        if not upstream_fails:
            labels, _ = await undisturbed(world, mode, script)
            first = {
                data.draw(st.sampled_from(after_generation(labels)), label="first fault"): "fault"
            }

        conversation_id = await world.new_conversation()
        probe = world.arm(first)
        llm = ScriptedLLM(world, script, error=error)
        expected = _client_view(*await play(world, mode, llm, conversation_id))
        if mode == "stream":
            told = GENERATION_ERROR if upstream_fails else SAVE_ERROR
            assert expected[0][-2:] == [told, DONE] and expected[1] is type(None)
        else:
            assert expected[1] is (LLMProviderException if upstream_fails else InjectedFault)
        cleanup = last_unit_of_work(probe.labels)
        assert cleanup and min(cleanup) > max(first, default=-1)

        for again in cleanup:
            conversation_id = await world.new_conversation()
            world.arm(first | {again: "fault"})
            assert _client_view(*await play(world, mode, llm, conversation_id)) == expected


# ---------------------------------------------------------------------------
# Ownership, validation timing and response shapes (through the real routes)
# ---------------------------------------------------------------------------


def stored_text(**sizes: int) -> st.SearchStrategy[str]:
    """Text a request may carry into a text column: any character but NUL, which PostgreSQL
    cannot store and the request bodies therefore refuse (422)."""
    return st.text(st.characters(codec="utf-8", exclude_characters="\x00"), **sizes)


def chat_payloads() -> st.SearchStrategy[dict]:
    return st.fixed_dictionaries(
        {"message": stored_text(min_size=1, max_size=20)},
        optional={
            "stream": st.booleans(),
            "model": stored_text(min_size=1, max_size=12),
            "temperature": st.floats(0, 2),
            "max_tokens": st.integers(1, 4096),
        },
    )


def _not_found_view(response: httpx.Response) -> tuple:
    body = response.json()
    error = body.get("error") or {}
    return response.status_code, body.get("code"), body.get("message"), error.get("type")


# bug 64d2289: a missing / foreign conversation was only detected when the SSE generator was
# first iterated, after the 200 and the headers had gone out, so the client got a broken stream.
# bug 4063c0e: chat had no ownership check at all: any user could post into (and bill an LLM
# call against) any conversation.
@settings(max_examples=10, suppress_health_check=FRESH_DB_PER_EXAMPLE)
@given(scenario=st.sampled_from(UNREACHABLE), payload=chat_payloads())
async def test_chat_on_an_unreachable_conversation_is_a_404_before_anything_happens(
    sqlite_engine, scenario, payload
) -> None:
    async with sqlite_engine() as engine:
        world = ChatWorld(engine)
        llm = ScriptedLLM(world, [LLMChunk(content="never sent")])
        conversation_id = await unreachable_conversation(world, scenario)
        before = await world.dump()

        async with http_client(world, llm) as client:
            response = await client.post(
                f"/api/v1/conversations/{conversation_id}/chat", json=payload
            )

        assert response.status_code == 404
        assert response.headers["content-type"] == "application/json"
        assert response.json()["code"] == BusinessCode.CONVERSATION_NOT_FOUND
        assert llm.calls == []
        assert await world.dump() == before


# bug 4063c0e: conversation / message / run / chat endpoints had no owner check.
# invariant [PROVED-EXHAUSTIVE over the routes, read from the two routers; the 4 UNREACHABLE
# scenarios and the request bodies (VALID_BODIES) are hand-listed]: every route addressing a
# conversation answers a non-owner exactly as it answers for a conversation that does not
# exist, and changes nothing.
async def test_every_conversation_route_treats_non_owners_as_not_found(sqlite_engine) -> None:
    routes = conversation_routes()
    assert len(routes) >= 6
    async with sqlite_engine() as engine:
        world = ChatWorld(engine)
        llm = ScriptedLLM(world, [LLMChunk(content="never sent")])
        targets = {name: await unreachable_conversation(world, name) for name in UNREACHABLE}
        own = await world.new_conversation(owner_id=OWNER)
        before = await world.dump()

        async with http_client(world, llm) as client:
            for route in routes:
                for method, _, body in requests_for(route, own):
                    views = set()
                    for conversation_id in targets.values():
                        url = "/api/v1" + route.path.format(conversation_id=conversation_id)
                        response = await client.request(method, url, json=body)
                        views.add(_not_found_view(response))
                    assert len(views) == 1, (method, route.path, views)
                    (view,) = views
                    assert view[:2] == (404, BusinessCode.CONVERSATION_NOT_FOUND), route.path
            assert llm.calls == []
            assert await world.dump() == before

            # The same requests do reach the owner's own conversation (the 404 is the check).
            for route in routes:
                for method, url, body in requests_for(route, own):
                    if method != "DELETE":
                        assert (await client.request(method, url, json=body)).status_code == 200


def _delete_routes() -> list[APIRoute]:
    return [
        route
        for route in conversations_router.routes
        if isinstance(route, APIRoute) and "DELETE" in route.methods
    ]


@cache
def _delete_app() -> tuple[FastAPI, _FakeDeleteService]:
    app = FastAPI()
    app.include_router(conversations_router, prefix="/api/v1")
    fake = _FakeDeleteService()
    app.dependency_overrides[get_conversation_service] = lambda: fake
    app.dependency_overrides[get_current_user] = lambda: UserDTO(
        id=OWNER, username="u", email="u@example.com"
    )
    return app, fake


# bug 5915e48: DELETE endpoints answered with whatever the service returned (the full entity
# for conversations, nothing for agent configs) instead of one uniform payload.
@given(resource_id=st.integers(1, DB_INT_MAX))  # every id a route accepts
async def test_every_delete_route_answers_with_the_uniform_deleted_payload(resource_id) -> None:
    routes = _delete_routes()
    assert len(routes) >= 2
    app, fake = _delete_app()
    del fake.calls[:]

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        for route in routes:
            (parameter,) = route.param_convertors
            response = await client.delete(
                "/api/v1" + route.path.format(**{parameter: resource_id})
            )

            assert response.status_code == 200, route.path
            assert response.json()["data"] == {"id": resource_id, "deleted": True}, route.path
    assert [call[1] for call in fake.calls] == [resource_id] * len(routes)


# ---------------------------------------------------------------------------
# Repositories: uniqueness, guarded writes, enum agreement, column bounds
# ---------------------------------------------------------------------------

_CONFIG_OPS = st.lists(
    st.one_of(
        st.tuples(st.just("create"), st.sampled_from("abc")),
        st.tuples(st.just("rename"), st.integers(0, 3), st.sampled_from("abc")),
        st.tuples(st.just("delete"), st.integers(0, 3)),
    ),
    max_size=8,
)


async def _apply_config_op(uow: SQLAlchemyUnitOfWork, op: tuple, names: dict[int, str]) -> None:
    """Apply one operation to the repository and to the reference model ``names``."""
    repository = uow.agent_config_repository
    now = utcnow()
    if op[0] == "create":
        created = await repository.create(AgentConfig(name=op[1], created_at=now, updated_at=now))
        names[created.id] = op[1]
        return
    config_id = sorted(names)[op[1] % len(names)]
    if op[0] == "delete":
        await repository.delete(config_id)
        del names[config_id]
        return
    config = await repository.get_by_id(config_id)
    assert config is not None
    config.rename(op[2])
    await repository.update(config)
    names[config_id] = op[2]


def _collides(op: tuple, names: dict[int, str]) -> bool:
    if op[0] == "create":
        return op[1] in names.values()
    if op[0] == "rename":
        target = sorted(names)[op[1] % len(names)]
        return any(name == op[2] for config_id, name in names.items() if config_id != target)
    return False


async def _config_step(sessions: async_sessionmaker, op: tuple, names: dict[int, str]) -> None:
    """Apply ``op``; a colliding one must raise the domain error and change nothing."""
    if _collides(op, names):
        with pytest.raises(AgentConfigNameExistsException):
            async with SQLAlchemyUnitOfWork(sessions) as uow:
                await _apply_config_op(uow, op, dict(names))
    else:
        async with SQLAlchemyUnitOfWork(sessions) as uow:
            await _apply_config_op(uow, op, names)

    async with SQLAlchemyUnitOfWork(sessions, readonly=True) as uow:
        stored = await uow.agent_config_repository.list(limit=100)
    assert {config.id: config.name for config in stored} == names


# bug 64d2289: a duplicate agent-config name that slipped past the service's check-then-act
# surfaced as a raw IntegrityError (HTTP 500) on create and on rename.
@settings(max_examples=20, suppress_health_check=FRESH_DB_PER_EXAMPLE)
@given(population=st.integers(0, 3), ops=_CONFIG_OPS, pick=st.integers(0, 3))
async def test_agent_config_name_collisions_are_always_domain_errors(
    sqlite_engine, population, ops, pick
) -> None:
    async with sqlite_engine() as engine:
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        names: dict[int, str] = {}

        # Start from a few existing names: collisions need neighbours.
        for op in [("create", name) for name in "abc"[:population]] + ops:
            if op[0] == "create" or names:
                await _config_step(sessions, op, names)

        # Whatever the history, finish on both collisions when two configs are left: drawn
        # operations alone rarely rename one config onto the name of another.
        if len(names) >= 2:
            neighbour = names[sorted(names)[(pick + 1) % len(names)]]
            for op in [("rename", pick, neighbour), ("create", neighbour)]:
                assert _collides(op, names)
                await _config_step(sessions, op, names)


def conversation_edits() -> st.SearchStrategy[dict]:
    return st.fixed_dictionaries(
        {},
        optional={
            "title": stored_text(max_size=8),
            "system_prompt": stored_text(min_size=1, max_size=8),
            "model": stored_text(min_size=1, max_size=8),
        },
    )


ORIGINAL: dict[str, Any] = {"title": "original", "system_prompt": "s0", "model": "m0"}


def stale_read_window(labels: list[str]) -> range:
    """Checkpoints up to the first one after the request has read the conversation.

    Another request landing there acts on a row the first request has read (or is about to
    read) and has not written yet: the window in which a whole-row write-back loses updates.
    """
    return range(labels.index("uow1.conversation.get_by_id") + 2)


async def _fields(world: ChatWorld, conversation_id: int) -> dict:
    conversation = await world.conversation(conversation_id)
    return {name: getattr(conversation, name) for name in ORIGINAL}


# bug 5915e48: sending a message bumped the conversation's activity by writing the whole row
# it had read earlier, silently undoing an edit that landed in between; guarded now, so a chat
# racing a delete loses cleanly instead of writing into (or resurrecting) the deleted row.
@settings(max_examples=8, suppress_health_check=FRESH_DB_PER_EXAMPLE)
@given(
    concurrent=st.one_of(conversation_edits(), st.just("delete")),
    mode=st.sampled_from(["stream", "sync"]),
)
async def test_chat_never_overwrites_a_concurrent_change_to_the_conversation(
    sqlite_engine, concurrent, mode
) -> None:
    async with sqlite_engine() as engine:
        world = ChatWorld(engine)
        script = [LLMChunk(content="ok")]
        labels, _ = await undisturbed(world, mode, script)

        for at in stale_read_window(labels):
            conversation_id = await world.new_conversation(**ORIGINAL)
            service = world.conversations
            if concurrent == "delete":
                other = partial(service.delete_conversation, conversation_id, owner_id=OWNER)
            else:
                dto = UpdateConversationDTO(**concurrent)
                other = partial(service.update_conversation, conversation_id, dto, owner_id=OWNER)
            world.arm({at: other})
            llm = ScriptedLLM(world, script)
            events, outcome = await play(world, mode, llm, conversation_id)

            if concurrent == "delete":
                assert isinstance(outcome, ConversationNotFoundException)
                assert (await world.conversation(conversation_id)).deleted_at is not None
                assert await world.messages(conversation_id) == []
                assert await world.runs(conversation_id) == []
                assert llm.calls == [] and events == []
            else:
                assert not isinstance(outcome, BaseException)
                assert await _fields(world, conversation_id) == ORIGINAL | concurrent


# bug 5915e48: ConversationRepository.update wrote back the whole row it had read, including
# deleted_at = NULL, so an edit racing a delete resurrected the deleted conversation.
@settings(max_examples=8, suppress_health_check=FRESH_DB_PER_EXAMPLE)
@given(edit=conversation_edits())
async def test_editing_never_resurrects_a_concurrently_deleted_conversation(
    sqlite_engine, edit
) -> None:
    async with sqlite_engine() as engine:
        world = ChatWorld(engine)
        editor = ConversationApplicationService(world.probed_uow)
        dto = UpdateConversationDTO(**edit)
        probe = world.arm()
        await editor.update_conversation(await world.new_conversation(), dto, owner_id=OWNER)

        for at in stale_read_window(probe.labels):
            conversation_id = await world.new_conversation(**ORIGINAL)
            delete = partial(
                world.conversations.delete_conversation, conversation_id, owner_id=OWNER
            )
            world.arm({at: delete})

            with pytest.raises(ConversationNotFoundException):
                await editor.update_conversation(conversation_id, dto, owner_id=OWNER)

            assert (await world.conversation(conversation_id)).deleted_at is not None
            assert await _fields(world, conversation_id) == ORIGINAL


@dataclass(frozen=True)
class _KeyedWrite:
    """A repository write addressed by primary key, and the error it owes for a missing row."""

    repository: Callable[[Any], Any]
    method: str
    row: str
    missing: type[BusinessException]


KEYED_WRITES = (
    _KeyedWrite(SQLAlchemyRunRepository, "update", "run", RunNotFoundException),
    _KeyedWrite(
        SQLAlchemyConversationRepository, "update", "conversation", ConversationNotFoundException
    ),
    _KeyedWrite(SQLAlchemyAgentConfigRepository, "update", "config", AgentConfigNotFoundException),
    _KeyedWrite(SQLAlchemyAgentConfigRepository, "delete", "config", AgentConfigNotFoundException),
    # the generic base class, which no production repository extends today
    _KeyedWrite(TagRepository, "update", "tag", BusinessException),
    _KeyedWrite(TagRepository, "delete", "tag", BusinessException),
)

_SHORT = st.text(max_size=12)
_MAYBE = st.none() | _SHORT
_MOMENT = st.datetimes(timezones=st.just(timezone.utc))
_COUNT = st.integers(0, 2**31 - 1)
_JSON_OBJECT = st.dictionaries(
    _SHORT, st.none() | st.booleans() | st.integers(-(2**53), 2**53) | _SHORT, max_size=3
)
KEYED_STATES = st.fixed_dictionaries(
    {
        "run": st.fixed_dictionaries(
            {
                "status": st.sampled_from(sorted(conversation_entities._RUN_STATUSES)),
                "model": _MAYBE,
                "prompt_tokens": _COUNT,
                "completion_tokens": _COUNT,
                "total_tokens": _COUNT,
                "error_message": _MAYBE,
                "started_at": st.none() | _MOMENT,
                "completed_at": st.none() | _MOMENT,
            }
        ),
        "conversation": st.fixed_dictionaries(
            {
                "title": _SHORT,
                "system_prompt": _MAYBE,
                "model": _MAYBE,
                "metadata": _JSON_OBJECT,
                "updated_at": _MOMENT,
            }
        ),
        "config": st.fixed_dictionaries(
            {
                "name": _SHORT.filter(str.strip),
                "system_prompt": _MAYBE,
                "model": _MAYBE,
                "temperature": st.none() | st.floats(0, 2),
                "max_tokens": st.none() | st.integers(1, 2**31 - 1),
                "metadata": _JSON_OBJECT,
                "updated_at": _MOMENT,
            }
        ),
        "tag": st.fixed_dictionaries({"name": _SHORT, "updated_at": _MOMENT}),
    }
)


async def _seed_keyed_rows(world: ChatWorld) -> dict[str, Any]:
    async with world.engine.begin() as connection:
        await connection.run_sync(_TagBase.metadata.create_all)
    async with world.sessions() as session:
        conversation = await SQLAlchemyConversationRepository(session).create(
            Conversation(title="seeded", owner_id=OWNER)
        )
        rows = {
            "conversation": conversation,
            "run": await SQLAlchemyRunRepository(session).create(
                Run(conversation_id=conversation.id)
            ),
            "config": await SQLAlchemyAgentConfigRepository(session).create(
                AgentConfig(name="seeded")
            ),
            "tag": await TagRepository(session).create(Tag(name="seeded")),
        }
        await session.commit()
    return rows


async def _keyed_write(world: ChatWorld, write: _KeyedWrite, entity: Any) -> Any:
    """Run ``write`` on ``entity`` in a transaction of its own and return what it returned."""
    async with world.sessions() as session:
        argument = entity if write.method == "update" else entity.id
        returned = await getattr(write.repository(session), write.method)(argument)
        await session.commit()
    return returned


async def _keyed_row(world: ChatWorld, write: _KeyedWrite, entity_id: int) -> Any:
    async with world.sessions() as session:
        return await write.repository(session).get_by_id(entity_id)


# bug 4063c0e: update() and delete() of the run, agent-config, conversation and generic
# repositories read the row, changed it through the ORM and read it back: three round trips per
# write. Each is one targeted statement now, which leaves to the repository what the ORM used
# to give for free: noticing that the row is not there, and returning what was really stored.
@settings(max_examples=8, suppress_health_check=FRESH_DB_PER_EXAMPLE)
@given(states=KEYED_STATES, beyond=st.integers(1, 2**31))
async def test_every_write_by_primary_key_is_one_statement_that_stores_what_it_returns(
    sqlite_engine, states, beyond
) -> None:
    async with sqlite_engine() as engine:
        world = ChatWorld(engine)
        rows = await _seed_keyed_rows(world)
        statements = record_statements(engine)
        for write in KEYED_WRITES:
            wanted = replace(rows[write.row], **states[write.row])
            one_statement = [write.method.upper()]

            del statements[:]
            with pytest.raises(write.missing):
                await _keyed_write(world, write, replace(wanted, id=wanted.id + beyond))
            assert [statement.split()[0] for statement in statements] == one_statement
            assert await _keyed_row(world, write, wanted.id) == rows[write.row]

            del statements[:]
            returned = await _keyed_write(world, write, wanted)
            assert [statement.split()[0] for statement in statements] == one_statement
            rows[write.row] = await _keyed_row(world, write, wanted.id)
            assert rows[write.row] == returned == (wanted if write.method == "update" else None)


def check_values(model: type[Base]) -> dict[str, set[str]]:
    """column -> values admitted by each ``<column> IN (...)`` CHECK constraint of ``model``."""
    admitted: dict[str, set[str]] = {}
    for constraint in model.__table__.constraints:
        if isinstance(constraint, sa.CheckConstraint):
            match = re.fullmatch(r"(\w+) IN \((.*)\)", str(constraint.sqltext))
            if match:
                admitted[match.group(1)] = set(re.findall(r"'([^']*)'", match.group(2)))
    return admitted


@dataclass
class _EnumColumn:
    """How to store a raw value of a CHECK-constrained column and read it back as an entity."""

    model: type
    column: str
    entity_values: set[str]
    row: Callable[[int, str], Any]
    entity: Callable[[int, str], Any]
    repository: str
    load: Callable[[Any, Any], Awaitable[Any]]


async def _load_conversation(repository: Any, row: Any) -> Any:
    return await repository.get_by_id(row.id, include_deleted=True)


async def _load_message(repository: Any, row: Any) -> Any:
    return next(
        m for m in await repository.list_by_conversation(row.conversation_id) if m.id == row.id
    )


async def _load_run(repository: Any, row: Any) -> Any:
    return await repository.get_by_id(row.id)


ENUM_COLUMNS = [
    _EnumColumn(
        ConversationModel,
        "status",
        conversation_entities._CONVERSATION_STATUSES,
        lambda parent, value: ConversationModel(title="t", status=value),
        lambda parent, value: Conversation(title="t", status=value),
        "conversation_repository",
        _load_conversation,
    ),
    _EnumColumn(
        MessageModel,
        "role",
        conversation_entities._MESSAGE_ROLES,
        lambda parent, value: MessageModel(conversation_id=parent, role=value, content="c"),
        lambda parent, value: Message(conversation_id=parent, role=value, content="c"),
        "message_repository",
        _load_message,
    ),
    _EnumColumn(
        RunModel,
        "status",
        conversation_entities._RUN_STATUSES,
        lambda parent, value: RunModel(conversation_id=parent, status=value),
        lambda parent, value: Run(conversation_id=parent, status=value),
        "run_repository",
        _load_run,
    ),
]

CONVERSATION_MODELS = [
    mapper.class_
    for mapper in Base.registry.mappers
    if mapper.class_.__module__ == ConversationModel.__module__
]


# bug 5915e48: rows written by the old soft delete (status='archived', still admitted by the
# CHECK constraint) could no longer be loaded once the entity accepted only 'active'.
# invariant [PROVED-EXHAUSTIVE; every CHECK-constrained column of every model in
# infrastructure.models.conversation and every value it admits, all read from the ORM; run on
# SQLite]: every value a CHECK constraint admits loads into a valid entity, and every value
# the entity accepts is admitted by the CHECK constraint.
async def test_every_value_the_database_admits_loads_and_every_entity_value_stores(
    sqlite_engine,
) -> None:
    constrained = {
        (model, column) for model in CONVERSATION_MODELS for column in check_values(model)
    }
    assert constrained == {(spec.model, spec.column) for spec in ENUM_COLUMNS}

    async with sqlite_engine() as engine:
        world = ChatWorld(engine)
        parent = await world.new_conversation()
        for spec in ENUM_COLUMNS:
            admitted = check_values(spec.model)[spec.column]
            assert spec.entity_values <= admitted

            for value in sorted(admitted):
                async with world.uow() as uow:
                    assert uow.session is not None
                    row = spec.row(parent, value)
                    uow.session.add(row)
                    await uow.session.flush()
                    loaded = await spec.load(getattr(uow, spec.repository), row)
                assert getattr(loaded, spec.column) in spec.entity_values, (spec.model, value)

            for value in sorted(spec.entity_values):
                async with world.uow() as uow:
                    stored = await getattr(uow, spec.repository).create(spec.entity(parent, value))
                assert getattr(stored, spec.column) == value


STORED_IN: dict[type[BaseModel], type[Base]] = {
    CreateConversationDTO: ConversationModel,
    UpdateConversationDTO: ConversationModel,
    CreateAgentConfigDTO: AgentConfigModel,
    UpdateAgentConfigDTO: AgentConfigModel,
    ChatRequestDTO: RunModel,
}


def declared_max_length(dto: type[BaseModel], field: str) -> int | None:
    lengths = [m.max_length for m in dto.model_fields[field].metadata if hasattr(m, "max_length")]
    return lengths[0] if lengths else None


def length_limited_fields() -> list[tuple[type[BaseModel], str, int]]:
    """(request DTO, field, column length) for every field stored in a VARCHAR(n) column."""
    return [
        (dto, name, column.type.length)
        for dto, model in STORED_IN.items()
        for name in dto.model_fields
        for column in [model.__table__.columns.get(name)]
        if column is not None and isinstance(column.type, sa.String) and column.type.length
    ]


def _minimal_payload(dto: type[BaseModel]) -> dict:
    return {name: "x" for name, field in dto.model_fields.items() if field.is_required()}


# bug 5915e48: `model` (stored in VARCHAR(100)) had no bound in the request DTOs, so an
# over-long value passed validation and died in the database on Postgres.
# bug 4063c0e: ChatRequestDTO.message had no upper bound at all.
@given(data=st.data(), excess=st.integers(1, 64))
def test_no_request_string_is_accepted_beyond_what_can_be_stored(data, excess) -> None:
    limited = length_limited_fields()
    assert len(limited) >= 7
    dto, name, length = data.draw(st.sampled_from(limited))
    payload = _minimal_payload(dto)

    dto(**payload | {name: "x" * length})
    with pytest.raises(ValidationError):
        dto(**payload | {name: "x" * (length + excess)})

    for text_field, field in ChatRequestDTO.model_fields.items():
        if str in getattr(field.annotation, "__args__", (field.annotation,)):
            bound = declared_max_length(ChatRequestDTO, text_field)
            assert bound is not None, text_field
            with pytest.raises(ValidationError):
                ChatRequestDTO(**{"message": "x", text_field: "x" * (bound + excess)})


# ---------------------------------------------------------------------------
# LLM providers
# ---------------------------------------------------------------------------

USER_TURN = [LLMMessage(role="user", content="hi")]


@cache
def _openai() -> OpenAIProvider:
    return OpenAIProvider(api_key="test-key")


def openai_on(response: Any = None, stream_chunks: Any = None) -> tuple[Any, _FakeCompletions]:
    """The OpenAI provider talking to a fake SDK client (building a real client per example
    would dominate the run time)."""
    fake = _FakeCompletions(response=response, stream_chunks=stream_chunks)
    provider = _openai()
    provider._client = SimpleNamespace(chat=SimpleNamespace(completions=fake))
    return provider, fake


@cache
def _anthropic() -> Any:
    from infrastructure.external.llm.anthropic_provider import AnthropicProvider

    return AnthropicProvider(api_key="test-key")


def anthropic_on(response: Any = None, stream_events: Any = None) -> tuple[Any, Any]:
    """The Anthropic provider on a fake SDK client; skips when the optional SDK is absent."""
    pytest.importorskip("anthropic")
    from tests.test_llm_anthropic_provider_tools import _FakeMessages

    fake = _FakeMessages(response=response, stream_events=stream_events)
    provider = _anthropic()
    provider._client = SimpleNamespace(messages=fake)
    return provider, fake


def wire_chunk(
    *, content=None, tool_calls=None, finish_reason=None, usage=None, model=None, choice=True
) -> SimpleNamespace:
    """One chat.completions stream chunk as the OpenAI SDK hands it over."""
    delta = SimpleNamespace(content=content, tool_calls=tool_calls)
    choices = [SimpleNamespace(finish_reason=finish_reason, delta=delta)] if choice else []
    return SimpleNamespace(model=model, usage=usage, choices=choices)


# bug 5915e48: when the consumer stopped reading early the OpenAI HTTP response stayed open
# until garbage collection; it must be closed at whichever chunk the consumer stops.
@given(texts=st.lists(st.text(min_size=1, max_size=3), max_size=5), data=st.data())
async def test_openai_stream_closes_the_response_wherever_the_consumer_stops(texts, data) -> None:
    provider, fake = openai_on(stream_chunks=[wire_chunk(content=text) for text in texts])
    stop_after = data.draw(st.integers(0, len(texts) + 1), label="chunks read before leaving")
    stream = provider.stream(USER_TURN)

    received = 0
    if stop_after:
        async for _ in stream:
            received += 1
            if received == stop_after:
                break
    await stream.aclose()

    assert received == stop_after
    assert fake.stream is None if stop_after == 0 else fake.stream.closed


JSON_ARGUMENTS = st.dictionaries(
    st.text(max_size=3),
    st.one_of(st.none(), st.booleans(), st.integers(-9, 9), st.text(max_size=3)),
    max_size=2,
)
_NAME = st.text(min_size=1, max_size=4)
_USAGE = st.builds(
    SimpleNamespace,
    prompt_tokens=st.integers(0, 99),
    completion_tokens=st.integers(0, 99),
    total_tokens=st.integers(0, 199),
)


def split_text(draw: st.DrawFn, raw: str) -> list[str]:
    """``raw`` cut into consecutive fragments at drawn positions (fragments may be empty)."""
    cuts = sorted(draw(st.lists(st.integers(0, len(raw)), max_size=3)))
    return [raw[start:end] for start, end in zip([0, *cuts], [*cuts, len(raw)])]


@st.composite
def openai_wire_streams(draw: st.DrawFn) -> tuple[list[SimpleNamespace], list[LLMChunk]]:
    """A chunk stream as an OpenAI-compatible server may send it, and what it must decode to.

    Text deltas and tool-call argument fragments of several calls arrive interleaved; the
    served model, the finish reason and the usage may sit on any chunk, with or without choices.
    """
    calls = draw(st.lists(st.tuples(_NAME, _NAME, JSON_ARGUMENTS), max_size=3))
    fragments = [split_text(draw, json.dumps(arguments)) for _, _, arguments in calls]
    tokens: list[tuple[str, Any]] = [("text", text) for text in draw(st.lists(_NAME, max_size=3))]
    tokens += [("tool", index) for index, parts in enumerate(fragments) for _ in parts]

    wire: list[SimpleNamespace] = []
    decoded: list[LLMChunk] = []
    sent = [0] * len(calls)
    model = "requested"
    for kind, value in draw(st.permutations(tokens)):
        served = draw(st.sampled_from([None, "served"]))
        model = served or model
        if kind == "text":
            wire.append(wire_chunk(content=value, model=served))
            decoded.append(LLMChunk(content=value, model=model))
            continue
        first = sent[value] == 0
        function = SimpleNamespace(
            name=calls[value][1] if first else None, arguments=fragments[value][sent[value]]
        )
        fragment = SimpleNamespace(
            index=value, id=calls[value][0] if first else None, function=function
        )
        sent[value] += 1
        wire.append(wire_chunk(tool_calls=[fragment], model=served))

    finish = draw(st.sampled_from([None, "stop", "length", "tool_calls"]))
    if finish:
        wire.append(wire_chunk(finish_reason=finish))
    usage = SimpleNamespace(prompt_tokens=0, completion_tokens=0, total_tokens=0)
    for placement in draw(st.lists(st.sampled_from(["attached", "trailing"]), max_size=2)):
        usage = draw(_USAGE)
        if placement == "attached" and wire and wire[-1].choices:
            wire[-1].usage = usage
        else:
            wire.append(wire_chunk(usage=usage, choice=False))

    decoded.append(
        LLMChunk(
            content="",
            model=model,
            finish_reason="tool_use" if finish == "tool_calls" else finish,
            prompt_tokens=usage.prompt_tokens,
            completion_tokens=usage.completion_tokens,
            total_tokens=usage.total_tokens,
            tool_calls=[ToolCall(id=i, name=n, arguments=a) for i, n, a in calls],
        )
    )
    return wire, decoded


# bug 4063c0e: usage was only read from chunks without choices, so servers that attach it to
# the last content chunk reported 0 tokens for every streamed reply.
# bug 4063c0e: a chunk without `model` (vLLM and other compatible servers) was reported with
# an empty model name instead of the model that was asked for.
# invariant [TESTED]: text deltas pass through in order; exactly one final chunk carries the
# last usage seen, the normalised finish reason and every tool call reassembled in index order.
@given(stream=openai_wire_streams())
async def test_openai_stream_decodes_any_chunk_layout(stream) -> None:
    wire, decoded = stream
    provider, _ = openai_on(stream_chunks=wire)

    assert [chunk async for chunk in provider.stream(USER_TURN, model="requested")] == decoded


@st.composite
def bodies_that_are_not_a_result(draw: st.DrawFn, required: str) -> SimpleNamespace:
    """A parsed 2xx body lacking the field that makes it a generation result."""
    filler = st.one_of(st.none(), st.text(max_size=5), st.dictionaries(_NAME, _NAME, max_size=2))
    fields = draw(st.dictionaries(st.sampled_from(["error", "message", "id", "usage"]), filler))
    return SimpleNamespace(**fields | draw(st.sampled_from([{}, {required: None}])))


# bug 1e48ed2: a 2xx response whose body is not a completion (an error object, a gateway's
# HTML) exploded as AttributeError / TypeError inside the provider: indistinguishable from a
# caller bug, and never counted by the circuit breaker.
@given(body=bodies_that_are_not_a_result("choices"), empty=st.sampled_from([None, [], ()]))
async def test_openai_2xx_body_without_choices_is_an_upstream_failure(body, empty) -> None:
    if empty is not None:
        body.choices = empty
    provider, _ = openai_on(response=body)

    with pytest.raises(UpstreamResponseError) as raised:
        await provider.generate(USER_TURN)

    assert openai_provider.is_upstream_failure(raised.value)


# bug 1e48ed2: same defect in the Anthropic provider (a body without `content`).
@given(body=bodies_that_are_not_a_result("content"))
async def test_anthropic_2xx_body_without_content_is_an_upstream_failure(body) -> None:
    provider, _ = anthropic_on(response=body)
    from infrastructure.external.llm import anthropic_provider

    with pytest.raises(UpstreamResponseError) as raised:
        await provider.generate(USER_TURN)

    assert anthropic_provider.is_upstream_failure(raised.value)


_SECRET = st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789", min_size=16, max_size=24)


# bug d2fe08e: the non-streaming chat response carried the upstream provider's error text
# (hosts, keys, raw provider messages) in LLMProviderException.message.
@settings(max_examples=6, suppress_health_check=FRESH_DB_PER_EXAMPLE)
@given(
    secret=_SECRET,
    around=st.tuples(st.text(max_size=8), st.text(max_size=8)),
    error_type=st.sampled_from([RuntimeError, ValueError, KeyError, UpstreamResponseError]),
    script=llm_scripts(max_size=2),
)
async def test_upstream_error_text_never_reaches_the_chat_response(
    sqlite_engine, secret, around, error_type, script
) -> None:
    upstream = error_type(f"{around[0]}{secret}{around[1]}")
    async with sqlite_engine() as engine:
        world = ChatWorld(engine)
        llm = ScriptedLLM(world, script, error=upstream)

        outcome = await request_sync(world, llm, await world.new_conversation())
        assert type(outcome) is LLMProviderException
        assert secret not in f"{outcome.message} {outcome.details} {outcome}"

        conversation_id = await world.new_conversation()
        async with http_client(world, llm) as client:
            for stream in (False, True):
                response = await client.post(
                    f"/api/v1/conversations/{conversation_id}/chat",
                    json={"message": "hi", "stream": stream},
                )
                assert response.status_code == (200 if stream else 502)
                assert secret not in response.text


# ---------------------------------------------------------------------------
# Alembic
# ---------------------------------------------------------------------------


def alembic_database_url(environment: Mapping[str, str]) -> str:
    """Run alembic/env.py's ``get_database_url`` against ``environment``.

    env.py cannot be imported outside an Alembic run, so the function is taken from the
    compiled module and bound to a stand-in ``os``; no real environment or .env file is read.
    """
    module = compile((BACKEND / "alembic" / "env.py").read_text(), "alembic/env.py", "exec")
    (code,) = (
        const
        for const in module.co_consts
        if isinstance(const, types.CodeType) and const.co_name == "get_database_url"
    )
    dotenv = SimpleNamespace(load_dotenv=lambda: None)
    builtins = {"print": lambda *args: None, "__import__": lambda name, *rest: dotenv}
    scope = {"os": SimpleNamespace(getenv=environment.get), "__builtins__": builtins}
    return types.FunctionType(code, scope)()


_URL_SETTING = st.one_of(
    st.none(),
    st.just(""),
    st.sampled_from(["postgresql+asyncpg://app@db/app", "sqlite+aiosqlite:///./other.db"]),
)


# bug 5915e48: Alembic read DATABASE_URL before DATABASE__URL (the key the application's
# settings use), so with both set the migration ran against a different database than the app.
@given(nested=_URL_SETTING, flat=_URL_SETTING)
def test_alembic_prefers_the_database_url_key_the_application_uses(nested, flat) -> None:
    given_keys = {"DATABASE__URL": nested, "DATABASE_URL": flat}
    resolved = alembic_database_url({k: v for k, v in given_keys.items() if v is not None})

    if nested or flat:
        assert resolved == (nested or flat)
    else:
        assert resolved.startswith("sqlite+aiosqlite:///")


def reflect_schema(url: str) -> dict[str, dict[str, list]]:
    """Everything SQLite can tell about every table: the schema as the database sees it."""
    engine = sa.create_engine(url)
    try:
        inspector = sa.inspect(engine)
        return {
            table: {
                "columns": [
                    (c["name"], str(c["type"]), c["nullable"], c["default"], c["primary_key"])
                    for c in map(dict, inspector.get_columns(table))  # "primary_key" is undeclared
                ],
                "indexes": sorted(
                    (i["name"], tuple(i["column_names"]), bool(i["unique"]))
                    for i in inspector.get_indexes(table)
                ),
                "uniques": sorted(
                    (str(u["name"]), tuple(u["column_names"]))
                    for u in inspector.get_unique_constraints(table)
                ),
                "checks": sorted(
                    (str(c["name"]), c["sqltext"]) for c in inspector.get_check_constraints(table)
                ),
                "foreign_keys": sorted(
                    (
                        tuple(f["constrained_columns"]),
                        f["referred_table"],
                        tuple(f["referred_columns"]),
                        str(f.get("options")),
                    )
                    for f in inspector.get_foreign_keys(table)
                ),
            }
            for table in inspector.get_table_names()
            if table != "alembic_version"
        }
    finally:
        engine.dispose()


# bug 5915e48: the in-process startup migration (a) could migrate a different database than
# the application connects to and (b) let alembic.ini reconfigure logging, which replaced the
# root handlers and disabled every existing logger.
# bug e60c45e / 4063c0e: model changes shipped without their migration (schema drift).
# invariant [PROVED-EXHAUSTIVE; every table of Base.metadata, on the SQLite dialect only]: the
# schema the migrations build equals the schema the ORM models describe (columns, indexes,
# constraints), as far as SQLite's reflection can tell them apart.
def test_startup_migration_builds_the_orm_schema_in_the_application_database(
    tmp_path, monkeypatch
) -> None:
    target, decoy, mapped = tmp_path / "app.db", tmp_path / "decoy.db", tmp_path / "orm.db"
    monkeypatch.setattr(app_settings.database, "url", f"sqlite+aiosqlite:///{target}")
    monkeypatch.setenv("DATABASE__URL", "replaced-by-the-migration-runner")
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{decoy}")
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    enabled = [
        logger
        for logger in logging.Logger.manager.loggerDict.values()
        if isinstance(logger, logging.Logger) and not logger.disabled
    ]

    _run_alembic_upgrade_to_head()

    assert root.handlers == handlers and root.level == level
    assert [logger.name for logger in enabled if logger.disabled] == []
    assert target.exists() and not decoy.exists()

    orm_engine = sa.create_engine(f"sqlite:///{mapped}")
    Base.metadata.create_all(orm_engine)
    orm_engine.dispose()
    from_migrations = reflect_schema(f"sqlite:///{target}")
    from_models = reflect_schema(f"sqlite:///{mapped}")
    assert set(from_models) == set(Base.metadata.tables)
    for table in Base.metadata.tables:
        assert from_migrations.get(table) == from_models[table], table
    assert set(from_migrations) == set(from_models)


# ---------------------------------------------------------------------------
# Connection pool (infrastructure/database.py)
# ---------------------------------------------------------------------------

IDLE_SECONDS = 10.0
POOL_SIZE = 3
PG_URL = "postgresql+asyncpg://u:p@localhost/db"
DATABASE_URLS = (
    PG_URL,
    "postgresql://u:p@db.internal:5432/app",
    "postgres://u:p@db.internal/app",
    "sqlite+aiosqlite:///./app.db",
    "sqlite:///./app.db",
    "sqlite+aiosqlite://",
)
POOL_SETTINGS = st.fixed_dictionaries(
    {
        "pool_size": st.integers(0, 100),
        "max_overflow": st.integers(-1, 100),
        "pool_timeout": st.floats(0, 600),
        "pool_recycle": st.integers(-1, 86_400),
        "pool_pre_ping": st.booleans(),
        "pool_pre_ping_idle_seconds": st.just(0.0) | st.floats(-5, 3600),
    }
)


def _pool_shape(pool: Any) -> tuple:
    """(size, overflow, timeout, recycle) of a pool; None where its class has no such knob."""
    size = pool.size() if hasattr(pool, "size") else None
    return (
        size,
        getattr(pool, "_max_overflow", None),
        getattr(pool, "_timeout", None),
        pool._recycle,
    )


# bug 4063c0e: the engine was built with SQLAlchemy's defaults whatever the settings said. With
# no liveness check and no recycling, a connection the server had dropped while it sat idle
# was handed to the next request, and the pool's capacity could not be set at all.
@settings(max_examples=60)
@given(url=st.sampled_from(DATABASE_URLS), pool=POOL_SETTINGS)
def test_engine_pool_is_what_the_settings_say_for_any_configuration(url, pool) -> None:
    async_url = database_module._build_async_url(url)
    untouched = create_async_engine(async_url).sync_engine.pool
    with pytest.MonkeyPatch.context() as patch:
        for name, value in pool.items():
            patch.setattr(app_settings.database, name, value)
        built = database_module._create_engine(async_url).sync_engine.pool

    probes = (built._pre_ping, bool(built.dispatch.checkout and built.dispatch.checkin))
    if async_url.startswith("sqlite"):
        # Local files and memory keep SQLAlchemy's own pool: nothing to size, nothing to ping.
        assert (type(built), _pool_shape(built)) == (type(untouched), _pool_shape(untouched))
        assert probes == (False, False)
    else:
        # SQLAlchemy reads pool_size 0 as "no limit" and then ignores max_overflow
        overflow = pool["max_overflow"] if pool["pool_size"] else -1
        wanted = (pool["pool_size"], overflow, pool["pool_timeout"], pool["pool_recycle"])
        assert _pool_shape(built) == wanted
        # liveness is checked by exactly one mechanism, or by none when it is switched off
        on_idle = pool["pool_pre_ping"] and pool["pool_pre_ping_idle_seconds"] > 0
        assert probes == (pool["pool_pre_ping"] and not on_idle, on_idle)


class PoolUnderTest:
    """A real pool with idle pre-ping installed, a scripted server and a model of the pool.

    The engine and the pool are real (``AsyncAdaptedQueuePool`` over aiosqlite); only the
    dialect's ping is scripted, so the "server" can kill or break any connection. The model
    tracks which connection objects sit idle in the pool and since when; every checkout is
    checked against it:

    (a) a connection handed out after idling for the threshold or longer was pinged first;
    (b) a connection idle for less than the threshold is never pinged;
    (c) a connection that fails its ping is never handed out and takes every other pooled
        connection with it;
    (d) a ping error that is not a disconnect reaches the caller.

    The pool has a clock of its own (``time.time()`` inside ``sqlalchemy.pool.base``), which
    it uses to tell the connections made before an invalidation from the ones made after it.
    Here that clock is scripted as well and moves at every read, so an invalidation and the
    reconnect that follows it never share a tick. Without that, (c) depends on how fast the
    machine reads its clock twice; the same-tick case is the counterexample further down.
    """

    def __init__(self) -> None:
        self.engine = create_async_engine(
            "sqlite+aiosqlite://",
            poolclass=AsyncAdaptedQueuePool,
            pool_size=POOL_SIZE,
            max_overflow=0,
        )
        dialect = self.engine.sync_engine.dialect
        self.dbapi = dialect.loaded_dbapi
        dialect.do_ping = self._ping  # type: ignore[method-assign]  # scripted, not SQLite's
        dialect.is_disconnect = (  # type: ignore[method-assign]  # scripted, not SQLite's
            lambda e, connection, cursor: "server closed" in str(e)
        )
        self.now = 1000.0
        _install_idle_pre_ping(self.engine, IDLE_SECONDS, clock=lambda: self.now)

        self.serials: dict[int, int] = {}  # id(DBAPI connection) -> order of first appearance
        self.held: list[tuple[Any, int]] = []  # (AsyncConnection, serial of its connection)
        self.idle: dict[int, float] = {}  # healthy-looking pooled connection -> checked in at
        self.stale = 0  # pooled records whose connection the pool already knows to replace
        self.fate: dict[int, str] = {}  # what the server did to a connection
        self.condemned: set[int] = set()  # connections that must never be handed out again
        self.pinged: list[int] = []
        self.keep_alive: list[Any] = []  # strong references, so ids are never reused
        self.seen: list[str] = []  # which of (a)-(d) each checkout exercised

        # the pool's own clock (see the class docstring); close() puts the real one back
        self.pool_now = 0.0
        self.pool_ticks = True
        self._patch = pytest.MonkeyPatch()
        self._patch.setattr("sqlalchemy.pool.base.time", SimpleNamespace(time=self._pool_time))

    def _pool_time(self) -> float:
        """What the pool reads instead of ``time.time()``: later at every read while it ticks."""
        if self.pool_ticks:
            self.pool_now += 1.0
        return self.pool_now

    def _serial(self, dbapi_connection: Any) -> int:
        """A stable name for a connection object (ids differ from run to run)."""
        return self.serials.setdefault(id(dbapi_connection), len(self.serials))

    def _ping(self, dbapi_connection: Any) -> bool:
        key = self._serial(dbapi_connection)
        self.pinged.append(key)
        fate = self.fate.get(key)
        if fate == "killed":
            raise self.dbapi.OperationalError("server closed the connection")
        if fate == "broken":
            raise self.dbapi.OperationalError("permission denied")
        return fate != "killed quietly"

    async def _connect(self) -> tuple[Any, Any]:
        connection = await self.engine.connect()
        raw = await connection.get_raw_connection()
        return connection, raw.dbapi_connection

    async def checkout(self) -> None:
        if len(self.held) == POOL_SIZE:  # the pool would block: not an event that can happen
            return
        idle = dict(self.idle)
        del self.pinged[:]
        try:
            connection, dbapi_connection = await self._connect()
        except OperationalError as error:
            self._ping_error_surfaced(idle, error)
            return
        self.keep_alive.append(dbapi_connection)
        key = self._serial(dbapi_connection)
        self.held.append((connection, key))

        # (c) a connection the pool was told to drop is never handed out.
        assert key not in self.condemned
        if key in idle:
            self._reused(key, idle)
        elif self.pinged:
            self._replaced_after_failed_ping(key, idle)
        elif self.stale:
            self.stale -= 1
        else:
            assert not idle  # a brand-new connection only when nothing healthy is idle

    def _reused(self, key: int, idle: Mapping[int, float]) -> None:
        del self.idle[key]
        if self.now - idle[key] >= IDLE_SECONDS:
            # (a) idle for the threshold or longer: pinged first, and the ping said alive.
            assert self.pinged == [key]
            assert key not in self.fate
            self.seen.append("a: pinged before reuse")
        else:
            # (b) used recently: handed out without a ping, whatever the server did to it.
            assert self.pinged == []
            self.seen.append("b: reused without ping")

    def _replaced_after_failed_ping(self, key: int, idle: Mapping[int, float]) -> None:
        (victim,) = self.pinged
        assert self.now - idle[victim] >= IDLE_SECONDS  # (b)
        assert self.fate[victim] in {"killed", "killed quietly"}
        # (c) the failed ping takes every other connection with it: the rest of the pool now,
        # the ones still checked out as soon as they come back.
        others = (set(idle) - {victim}) | {held for _, held in self.held if held != key}
        self.condemned |= others | {victim}
        self.stale += len(idle) - 1
        self.idle.clear()
        self.seen.append(f"c: {self.fate[victim]}, {len(others)} other connections dropped")

    def _ping_error_surfaced(self, idle: Mapping[int, float], error: OperationalError) -> None:
        # (d) a ping error that is not a disconnect reaches the caller as it is.
        (victim,) = self.pinged
        assert self.now - idle[victim] >= IDLE_SECONDS  # (b)
        assert self.fate[victim] == "broken" and "permission denied" in str(error)
        del self.idle[victim]
        self.condemned.add(victim)
        self.stale += 1
        self.seen.append("d: ping error surfaced")

    async def checkin(self, which: int) -> None:
        if not self.held:
            return
        connection, key = self.held.pop(which % len(self.held))
        await connection.close()
        if key in self.condemned:
            self.stale += 1
        else:
            self.idle[key] = self.now

    async def clock(self, seconds: float) -> None:
        self.now += seconds

    async def pool_clock_ticks(self, ticks: bool) -> None:
        """False: from now on every read of the pool's own clock falls in one tick, the way two
        reads in quick succession do on a real clock. Time has passed since the last read."""
        self.pool_now += 1.0
        self.pool_ticks = ticks

    async def server(self, mask: int, fate: str) -> None:
        alive = sorted(set(self.idle) | {key for _, key in self.held})
        for position, key in enumerate(alive):
            if mask >> position & 1:
                self.fate[key] = fate

    def check_accounting(self) -> None:
        pool = self.engine.sync_engine.pool
        assert isinstance(pool, AsyncAdaptedQueuePool)
        assert pool.checkedout() == len(self.held)
        assert pool.checkedin() == len(self.idle) + self.stale

    async def play(self, events: Sequence[tuple]) -> None:
        for name, *arguments in events:
            await getattr(self, name)(*arguments)
            self.check_accounting()

    async def close(self) -> None:
        try:
            for connection, _ in self.held:
                await connection.close()
            await self.engine.dispose()
        finally:
            self._patch.undo()


_CHECKOUT = st.tuples(st.just("checkout"))
_CHECKIN = st.tuples(st.just("checkin"), st.integers(0, POOL_SIZE - 1))
_CLOCK = st.tuples(st.just("clock"), st.sampled_from([-3.0, 1.0, 9.0, 10.0, 11.0, 30.0]))
_SERVER = st.tuples(
    st.just("server"),
    st.integers(1, 2 ** (2 * POOL_SIZE) - 1),
    st.sampled_from(["killed", "killed quietly", "broken"]),
)
POOL_EVENTS = st.lists(
    st.one_of(_CHECKOUT, _CHECKOUT, _CHECKIN, _CHECKIN, _CLOCK, _CLOCK, _SERVER),
    min_size=12,
    max_size=40,
)


async def play_pool_events(warm: int, events: Sequence[tuple]) -> list[str]:
    """Start from a pool that already served ``warm`` connections, then apply ``events``."""
    pool = PoolUnderTest()
    try:
        await pool.play([("checkout",)] * warm + [("checkin", 0)] * warm)
        await pool.play(events)
    finally:
        await pool.close()
    return pool.seen


# invariant [TESTED]: whatever order checkouts, checkins, clock steps and server-side kills
# arrive in, the idle pre-ping keeps (a)-(d) of PoolUnderTest: a ping that answers False, a
# ping error that is not a disconnect, and the other pooled connections of a dead server are
# all handled. Not a fixed bug: _install_idle_pre_ping exists in the working tree only.
# Bound: (c) is checked with a pool clock that advances between an invalidation and the
# reconnect; the test below is what happens when it does not.
@settings(max_examples=120)
@given(warm=st.integers(0, POOL_SIZE), events=POOL_EVENTS)
async def test_idle_pre_ping_holds_for_any_order_of_pool_events(warm, events) -> None:
    await play_pool_events(warm, events)


# invariant [COUNTEREXAMPLE; latent, needs a second server-side kill in the life of one process
# and the connection that replaced the first failed ping created in the clock tick of that
# invalidation; the tick is 1 microsecond on this macOS, finer on Linux, not measured there]:
# rule (c) whatever the pool's own clock reads: a failed ping takes every other pooled
# connection with it. SQLAlchemy's Pool._invalidate only moves the invalidation time when it
# is earlier than the start time of the connection that failed, and a reconnect reads the
# clock right after the invalidation did: equal in 2% of invalidations measured here. The
# native pool_pre_ping goes through the same code.
@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="counterexample: a connection created in the clock tick of a pool invalidation does "
    "not invalidate the pool when its own ping fails, so a dead pooled connection is handed out",
)
async def test_failed_idle_ping_drops_the_rest_of_the_pool_after_a_same_tick_reconnect() -> None:
    pool = PoolUnderTest()
    try:
        await pool.play(
            [
                *[("checkout",), ("checkout",), ("checkin", 0), ("checkin", 0)],  # two pooled
                ("clock", IDLE_SECONDS),
                ("server", 0b11, "killed"),  # the first server-side kill
                ("pool_clock_ticks", False),
                ("checkout",),  # failed ping; its replacement is created in the same tick
                ("pool_clock_ticks", True),
                ("checkout",),  # the rest of the pool is renewed later
                ("checkin", 0),  # the replacement goes back to the pool first...
                ("clock", IDLE_SECONDS),
                ("checkin", 0),  # ...the other connection only now: too fresh to be pinged
                ("server", 0b11, "killed"),  # the second server-side kill
                ("checkout",),  # the replacement fails its ping
            ]
        )
        assert pool.seen[-1] == "c: killed, 1 other connections dropped"
        dropped = set(pool.condemned)

        connection, handed_out = await pool._connect()
        pool.held.append((connection, pool._serial(handed_out)))
        assert pool._serial(handed_out) not in dropped
    finally:
        await pool.close()


# invariant [PROVED-STATIC]: idleness is measured on the wall clock, never on a monotonic one
# (which stands still while the machine sleeps, so a connection that died during the sleep
# would look freshly used). Mechanism, both halves asserted here: the default of the `clock`
# parameter, and the engine factory not overriding it. Working-tree code, like the tests above.
def test_idle_pre_ping_measures_idleness_on_the_wall_clock(monkeypatch) -> None:
    assert inspect.signature(_install_idle_pre_ping).parameters["clock"].default is time.time

    installed: list[tuple[tuple, dict]] = []
    monkeypatch.setattr(
        database_module, "_install_idle_pre_ping", lambda *a, **kw: installed.append((a, kw))
    )
    database_module._create_engine(PG_URL)

    ((arguments, keywords),) = installed
    assert arguments[1:] == (app_settings.database.pool_pre_ping_idle_seconds,)
    assert keywords == {}
