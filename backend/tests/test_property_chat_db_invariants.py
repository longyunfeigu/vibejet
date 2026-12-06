"""Implicit invariants of the chat / LLM / persistence core: proved or tested.

Every test carries ``# invariant [STATUS]: ...``; the statuses are the ones ``tests/README.md``
defines. Qualifiers follow a semicolon inside the bracket:

- ``[TESTED; exhaustive over <bound>]``: every case inside a bound that was chosen or listed by
  hand is run. Complete inside the bound, evidence beyond it; not a proof.

Every test here runs on SQLite. No test here is PROVED-MODEL: the fault-injection tests place
one failure or one cancellation at every checkpoint of a single request, which explores no
interleaving of concurrent requests.
"""

from __future__ import annotations

import asyncio
import dataclasses
import importlib
import itertools
import json
import pkgutil
import re
import types
import typing
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

import anyio
import httpx
import openai
import pytest
from fastapi.routing import APIRoute
from hypothesis import example, given, settings
from hypothesis import strategies as st
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from structlog.testing import capture_logs

import application.services.chat_service as chat_service_module
import domain
from api.routes.chat import router as chat_router
from api.routes.conversations import router as conversations_router
from application.dto import (
    MAX_JSON_DEPTH,
    RUN_CANCELLED_BY_CLIENT,
    RUN_FAILED_MESSAGE,
    ChatRequestDTO,
    CreateConversationDTO,
    RunDTO,
    UpdateConversationDTO,
)
from application.ports.llm import (
    LLMChunk,
    LLMMessage,
    TextBlock,
    ToolCall,
    ToolResultBlock,
    ToolUseBlock,
)
from application.services.chat_service import ChatApplicationService
from domain.common.entity import BaseEntity
from domain.conversation.entity import AgentConfig, Conversation, Message, Run
from domain.conversation.exceptions import ConversationNotFoundException, LLMProviderException
from domain.document.entity import Document
from domain.file_asset.entity import FileAsset
from domain.user.entity import User
from domain.user.oauth_account import OAuthAccount
from infrastructure.external.circuit_breaker import CircuitBreakerOpenError, SREBreaker
from infrastructure.external.llm import openai_provider
from infrastructure.external.llm._shared import UpstreamResponseError
from infrastructure.external.llm.circuit_breaking import CircuitBreakingLLM
from infrastructure.models import Base
from infrastructure.models.conversation import AgentConfigModel, MessageModel
from tests.test_llm_circuit_breaker import _FakeProvider
from tests.test_property_chat_db_bugs import (
    DONE,
    FRESH_DB_PER_EXAMPLE,
    GENERATION_ERROR,
    JSON_ARGUMENTS,
    OWNER,
    SAVE_ERROR,
    STRANGER,
    USER_TURN,
    ChatWorld,
    InjectedFault,
    ScriptedLLM,
    _repository_methods,
    _seed,
    after_generation,
    anthropic_on,
    build_app,
    call_and_undo,
    http_client,
    llm_scripts,
    openai_on,
    parse_sse,
    play,
    record_statements,
    request_stream,
    request_sync,
    settle,
    split_text,
    stored_text,
    undisturbed,
)

UTC = timezone.utc
EPOCH = datetime(2026, 1, 1, tzinfo=UTC)


# ---------------------------------------------------------------------------
# Unit of Work
# ---------------------------------------------------------------------------

_BLOCK_OPS = ("create", "commit")
_EXITS = [None] + [
    type("Exit", (base,), {"__bool__": lambda self, truthy=truthy: truthy})
    for base in (Exception, asyncio.CancelledError, BaseException)
    for truthy in (True, False)
]


# invariant [TESTED; exhaustive over every block of <= 3 operations from {write, commit} x 7
# ways to leave it (clean, or one of 3 exception bases, truthy and falsy)]: a Unit of Work
# block makes durable exactly the writes that precede its last successful commit (the implicit
# one at a clean exit included), and afterwards holds no session. One block at a time on the
# real Unit of Work and in-memory SQLite: no concurrency is explored.
async def test_uow_durability_for_every_small_block_and_every_exit(sqlite_engine) -> None:
    blocks = [ops for size in range(4) for ops in itertools.product(_BLOCK_OPS, repeat=size)]
    async with sqlite_engine() as engine:
        world = ChatWorld(engine)
        for number, (ops, exit_type) in enumerate(itertools.product(blocks, _EXITS)):
            marker = f"block-{number}"
            uow = world.uow()
            written = durable = 0
            leaving = exit_type() if exit_type else None
            try:
                async with uow:
                    for op in ops:
                        if op == "commit":
                            await uow.commit()
                            durable = written
                        else:
                            await uow.conversation_repository.create(Conversation(title=marker))
                            written += 1
                    if leaving is not None:
                        raise leaving
                durable = written
            except BaseException as raised:  # noqa: B036 - every exit kind is under test
                assert raised is leaving

            assert uow.session is None
            async with world.uow(readonly=True) as reader:
                stored = await reader.conversation_repository.list(limit=1000)
            assert sum(c.title == marker for c in stored) == durable, (ops, exit_type)


# ---------------------------------------------------------------------------
# Chat: what is persisted, on every path
# ---------------------------------------------------------------------------

# Chunk shapes that differ in control flow: a chunk with text yields an event, one without
# does not.
_SCRIPT_SHAPES = [
    [LLMChunk(content=text) for text in shape]
    for size in range(3)
    for shape in itertools.product(["a", ""], repeat=size)
    if shape in {(), ("a",), ("",), ("a", "a"), ("", "a")}
]


async def _persisted(world: ChatWorld, conversation_id: int) -> tuple[list[str], list[str]]:
    messages = [message.role for message in await world.messages(conversation_id)]
    return messages, [run.status for run in await world.runs(conversation_id)]


# invariant [TESTED; exhaustive over one fault or one cancellation at each harness checkpoint
# before the LLM is called, both modes]: starting a chat turn is all-or-nothing. Either nothing
# was written (and the conversation row is untouched) or the user message and its run were
# written together; the LLM is not called and no event is sent. A single request with a single
# disturbance: no interleaving of two requests is explored.
@pytest.mark.parametrize("mode", ["stream", "sync"])
async def test_starting_a_chat_turn_is_all_or_nothing(sqlite_engine, mode) -> None:
    script = [LLMChunk(content="a")]
    async with sqlite_engine() as engine:
        world = ChatWorld(engine)
        labels, _ = await undisturbed(world, mode, script)
        first_llm = min(i for i, label in enumerate(labels) if label.startswith("llm."))

        for at, kind in itertools.product(range(first_llm), ["fault", "cancel"]):
            conversation_id = await world.new_conversation()
            before = await world.conversation(conversation_id)
            world.arm({at: kind})
            llm = ScriptedLLM(world, script)
            events, outcome = await play(world, mode, llm, conversation_id)

            assert isinstance(outcome, InjectedFault if kind == "fault" else asyncio.CancelledError)
            assert events == [] and llm.calls == []
            persisted = await _persisted(world, conversation_id)
            assert persisted in [([], []), (["user"], ["running"])], (labels[at], kind)
            if persisted == ([], []):
                assert await world.conversation(conversation_id) == before
            else:
                assert labels[at].endswith(".committed")


# invariant [TESTED; exhaustive over one fault at each harness checkpoint from the first LLM
# await on, one close after each event from the second on, 5 chunk shapes, both modes]: once a
# run exists, a single infrastructure failure at any later checkpoint, or the consumer closing
# the event stream, leaves the run terminal: 'completed' exactly when the reply was saved,
# otherwise 'failed'; the user message is never lost or duplicated; a streaming client is
# always told (error + done) unless it left. Not covered, and false:
# (1) a stream closed before its second event leaves the run 'running' (the first `yield` is
# outside the try block); no HTTP client can do that through Starlette on uvicorn, see
# test_http_client_hanging_up_before_the_save_always_fails_the_run. (2) Cancelling the task of
# a non-streaming request leaves the run 'running' (that path has no cancellation handling);
# no HTTP client can do that either: uvicorn does not cancel a non-streaming request when its
# client leaves, only a forced shutdown does, and then a streaming run is stranded as well.
@pytest.mark.parametrize("mode", ["stream", "sync"])
async def test_one_failure_after_the_run_started_always_leaves_it_terminal(
    sqlite_engine, mode
) -> None:
    async with sqlite_engine() as engine:
        world = ChatWorld(engine)
        for script in _SCRIPT_SHAPES:
            labels, events = await undisturbed(world, mode, script)
            first_llm = min(i for i, label in enumerate(labels) if label.startswith("llm."))
            saving = after_generation(labels)
            faults: list[dict] = [
                {"actions": {at: "fault"}} for at in range(first_llm, len(labels))
            ]
            closes: list[dict] = [{"close_after": sent} for sent in range(2, len(events) + 1)]

            for disturbance in faults + closes:
                conversation_id = await world.new_conversation()
                world.arm(disturbance.get("actions"))
                llm = ScriptedLLM(world, script)
                if mode == "stream":
                    received, outcome = await request_stream(
                        world, llm, conversation_id, close_after=disturbance.get("close_after")
                    )
                else:
                    received, outcome = [], await request_sync(world, llm, conversation_id)

                roles, statuses = await _persisted(world, conversation_id)
                assert statuses in (["completed"], ["failed"]), disturbance
                assert roles == ["user"] + ["assistant"] * (statuses == ["completed"]), disturbance
                (run,) = await world.runs(conversation_id)
                assert run.completed_at is not None and run.completed_at >= run.started_at
                assert (run.error_message is None) == (run.status == "completed"), disturbance
                if "actions" not in disturbance:
                    continue
                (at,) = disturbance["actions"]
                if mode == "stream":
                    told = SAVE_ERROR if at in saving else GENERATION_ERROR
                    assert outcome is None and received[-2:] == [told, DONE], labels[at]
                else:
                    expected = InjectedFault if at in saving else LLMProviderException
                    assert type(outcome) is expected, labels[at]


@asynccontextmanager
async def _database_on_disk(folder: Any) -> AsyncIterator[AsyncEngine]:
    """SQLite in a file: a cancelled request loses its connection, and with it an in-memory db."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{folder}/chat.db")
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        yield engine
    finally:
        await engine.dispose()


async def _network_wait() -> None:
    """Stands for awaiting the network: where a pending cancellation reaches the request."""
    for _ in range(3):
        await asyncio.sleep(0)


async def _post_chat(app: Any, conversation_id: int, hung_up: asyncio.Event) -> None:
    """POST /chat the way uvicorn drives the app; ``hung_up`` is the client closing the socket.

    As with uvicorn (0.24 as locked, and 0.55): the scope announces ASGI spec 2.3, `receive`
    reports `http.disconnect` once the client is gone, `send` never raises and never waits.
    """
    path = f"/api/v1/conversations/{conversation_id}/chat"
    payload = json.dumps({"message": "hi"}).encode()
    inbox = [{"type": "http.request", "body": payload, "more_body": False}]

    async def receive() -> dict:
        if inbox:
            return inbox.pop()
        await hung_up.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict) -> None:
        return None

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(payload)).encode()),
        ],
        "client": ("testclient", 50000),
        "server": ("testserver", 80),
    }
    await app(scope, receive, send)


_TWO_DELTAS = [LLMChunk(content="a"), LLMChunk(content="b")]


async def _hang_up_at_each(
    world: ChatWorld, checkpoints: Any, labels: list[str], *, then: dict | None = None
) -> dict:
    """One streamed POST /chat per checkpoint, the client hanging up there -> what was stored.

    ``then`` arms further checkpoints of the same request (a fault after the hang-up).
    """
    app = build_app(world, ScriptedLLM(world, _TWO_DELTAS))
    llm_awaits = [at for at, label in enumerate(labels) if label.startswith("llm.")]
    stored = {}
    for at in checkpoints:
        hung_up = asyncio.Event()

        async def hang_up(hung_up: asyncio.Event = hung_up) -> None:
            hung_up.set()
            await _network_wait()

        conversation_id = await world.new_conversation()
        world.arm({**dict.fromkeys(llm_awaits, _network_wait), **(then or {}), at: hang_up})
        await _post_chat(app, conversation_id, hung_up)
        await settle()
        (run,) = await world.runs(conversation_id)
        roles = [message.role for message in await world.messages(conversation_id)]
        stored[f"{at} {labels[at]}"] = (run.status, run.error_message, roles)
    return stored


# invariant [TESTED; exhaustive over one hang-up at each harness checkpoint up to the last LLM
# await, one 2-delta reply]: through the real route and Starlette's StreamingResponse, a
# client that hangs up before the reply starts being saved (while the request is still being
# validated and recorded, before the first event, between deltas) leaves the run 'failed',
# never 'running', and its user message stored once. The ASGI server is the stand-in above
# (the same four moments were replayed against a real uvicorn 0.24 socket by hand, not in
# this suite).
async def test_http_client_hanging_up_before_the_save_always_fails_the_run(tmp_path) -> None:
    async with _database_on_disk(tmp_path) as engine:
        world = ChatWorld(engine)
        labels, _ = await undisturbed(world, "stream", _TWO_DELTAS)
        before_the_save = range(after_generation(labels).start)

        stored = await _hang_up_at_each(world, before_the_save, labels)

        assert len(stored) == len(before_the_save) >= 11
        gone = ("failed", "stream cancelled by client", ["user"])
        assert stored == dict.fromkeys(stored, gone)


# invariant [TESTED; exhaustive over one hang-up at each harness checkpoint of the save, one
# 2-delta reply]: a client that goes away never leaves a run in 'running', and a reply that
# was generated in full is not lost with it: a hang-up while the reply is being saved leaves
# the run 'completed' and the reply stored. Mechanism: the save runs in a task of its own
# behind asyncio.shield, so the CancelledError Starlette raises in the request on disconnect
# ends the request and not the save. (Without the shield the save was rolled back and, that
# phase catching only Exception, nobody failed the run.)
async def test_http_client_hanging_up_during_the_save_does_not_strand_the_run(tmp_path) -> None:
    async with _database_on_disk(tmp_path) as engine:
        world = ChatWorld(engine)
        labels, _ = await undisturbed(world, "stream", _TWO_DELTAS)
        the_save = after_generation(labels)

        stored = await _hang_up_at_each(world, the_save, labels)

        assert [label for label, (status, _, _) in stored.items() if status == "running"] == []
        assert len(stored) == len(the_save) >= 6
        assert stored == dict.fromkeys(stored, ("completed", None, ["user", "assistant"]))


# invariant [TESTED; exhaustive over a hang-up at the first checkpoint of the save followed by
# one fault at each later one]: when the save fails after the client has gone, the run still
# ends terminal, by the same fallback as with the client present: 'failed' with no reply
# stored, or 'completed' with the reply when the fault came after the commit went through.
async def test_a_save_that_fails_after_the_client_left_still_ends_the_run(tmp_path) -> None:
    async with _database_on_disk(tmp_path) as engine:
        world = ChatWorld(engine)
        labels, _ = await undisturbed(world, "stream", _TWO_DELTAS)
        hang_up_at, *later = after_generation(labels)

        outcomes = {}
        for fault_at in later:
            ((status, error, roles),) = (
                await _hang_up_at_each(world, [hang_up_at], labels, then={fault_at: "fault"})
            ).values()
            outcomes[labels[fault_at]] = (status, error is None, roles)

        assert len(outcomes) == len(later) >= 5
        saved = ("completed", True, ["user", "assistant"])
        lost = ("failed", False, ["user"])
        assert outcomes == {
            label: saved if label.endswith(".committed") else lost for label in outcomes
        }


# invariant [TESTED; exhaustive over one hang-up at each harness checkpoint of one 2-delta
# reply]: whenever a streaming client hangs up, every database connection its request took
# goes back to the pool, although Starlette cancels each later await of the request again.
# Mechanism: the two writes that can still be under way when the client leaves, the run
# cleanup and the save of the reply, run behind asyncio.shield, so the cancellation does not
# land inside their Unit of Work. What a Unit of Work does when it is cancelled all the same
# is the next test.
async def test_http_client_hanging_up_never_strands_a_database_connection(tmp_path) -> None:
    async with _database_on_disk(tmp_path) as engine:
        world = ChatWorld(engine)
        labels, _ = await undisturbed(world, "stream", _TWO_DELTAS)
        taken: list[Any] = []
        given_back: list[Any] = []
        event.listen(engine.sync_engine, "checkout", lambda *call: taken.append(call[0]))
        event.listen(engine.sync_engine, "checkin", lambda *call: given_back.append(call[0]))

        stranded = {}
        for at, label in enumerate(labels):
            del taken[:], given_back[:]
            await _hang_up_at_each(world, [at], labels)
            stranded[f"{at} {label}"] = len(taken) - len(given_back)

        assert len(stranded) >= 17 and stranded == dict.fromkeys(stranded, 0)


async def _write_one_message(world: ChatWorld, conversation_id: int) -> None:
    message = Message(
        id=None, conversation_id=conversation_id, role="user", content="x", created_at=EPOCH
    )
    async with world.probed_uow() as uow:
        await uow.message_repository.create(message)


# invariant [TESTED; exhaustive over one cancellation at each harness checkpoint of a Unit of
# Work block that writes one row]: a block cancelled the way Starlette cancels a streaming
# request whose client hung up (an anyio cancel scope: every later await of the task is
# cancelled again) gives its database connection back to the pool. Mechanism: the rollback
# SQLAlchemyUnitOfWork.__aexit__ issues while a transaction is still open (cd59d3d); without
# it, a cancellation at the commit strands the connection. A hang-up no longer reaches this
# path through the chat request (see the test above), so the guard is pinned on the Unit of
# Work itself.
async def test_a_unit_of_work_cancelled_by_a_cancel_scope_gives_its_connection_back(
    tmp_path,
) -> None:
    async with _database_on_disk(tmp_path) as engine:
        world = ChatWorld(engine)
        conversation_id = await world.new_conversation()
        probe = world.arm()
        await _write_one_message(world, conversation_id)
        labels = probe.labels
        taken: list[Any] = []
        given_back: list[Any] = []
        event.listen(engine.sync_engine, "checkout", lambda *call: taken.append(call[0]))
        event.listen(engine.sync_engine, "checkin", lambda *call: given_back.append(call[0]))

        connections = {}
        for at, label in enumerate(labels):
            del taken[:], given_back[:]
            with anyio.CancelScope() as scope:

                async def cancel(scope: anyio.CancelScope = scope) -> None:
                    scope.cancel()
                    await _network_wait()

                world.arm({at: cancel})
                await _write_one_message(world, conversation_id)
            await settle()
            assert scope.cancelled_caught, label
            connections[label] = (len(taken), len(given_back))

        assert list(connections) == [
            "uow1.enter",
            "uow1.message.create",
            "uow1.commit",
            "uow1.committed",
        ]
        assert connections["uow1.commit"] == (1, 1)
        assert all(took == gave_back for took, gave_back in connections.values()), connections


# ---------------------------------------------------------------------------
# Chat: what the client sees
# ---------------------------------------------------------------------------

_GRAMMAR = re.compile(
    r"message_created( message_delta)*( message_complete run_complete| error) done"
)


# invariant [TESTED]: for any chunk sequence and any upstream failure after it, the SSE stream
# is `message_created message_delta* (message_complete run_complete | error) done`; every
# frame is one well-formed UTF-8 event; the deltas are the provider's text in order; and the
# terminal events agree with the database (ids, content, token counts, run status).
@settings(max_examples=20, suppress_health_check=FRESH_DB_PER_EXAMPLE)
@given(script=llm_scripts(max_size=4), upstream_fails=st.booleans())
async def test_stream_follows_the_event_grammar_and_agrees_with_what_was_saved(
    sqlite_engine, script, upstream_fails
) -> None:
    async with sqlite_engine() as engine:
        world = ChatWorld(engine)
        conversation_id = await world.new_conversation()
        llm = ScriptedLLM(world, script, error=RuntimeError("boom") if upstream_fails else None)
        dto = ChatRequestDTO(message="hi")
        stream = await world.chat(llm).send_message_stream(conversation_id, dto, owner_id=OWNER)
        frames = [frame async for frame in stream]

        events = [parse_sse(frame.encode("utf-8").decode("utf-8")) for frame in frames]
        assert _GRAMMAR.fullmatch(" ".join(name for name, _ in events))
        texts = [chunk.content for chunk in script if chunk.content]
        assert [data["content"] for name, data in events if name == "message_delta"] == texts

        (run,) = await world.runs(conversation_id)
        user, *replies = await world.messages(conversation_id)
        assert events[0] == ("message_created", {"message_id": user.id, "role": "user"})
        if upstream_fails:
            assert events[-2] == GENERATION_ERROR
            assert (run.status, replies) == ("failed", [])
            return
        (reply,) = replies
        usage = next((c for c in reversed(script) if c.total_tokens > 0), LLMChunk())
        tokens = {
            "prompt_tokens": usage.prompt_tokens,
            "completion_tokens": usage.completion_tokens,
            "total_tokens": usage.total_tokens,
        }
        assert events[-3:-1] == [
            (
                "message_complete",
                {"message_id": reply.id, "role": "assistant", "content": "".join(texts)},
            ),
            ("run_complete", {"run_id": run.id} | tokens),
        ]
        assert (reply.content, reply.run_id, run.status) == ("".join(texts), run.id, "completed")
        assert {name: getattr(run, name) for name in tokens} == tokens


# invariant [TESTED; one upstream failure per mode, read back through three endpoints]: the
# upstream provider's error text never reaches the client (the stated goal of d2fe08e). The
# text stays on the stored run, which is deliberate (d2fe08e: "in the log and on the failed
# run"); GET /conversations/{id}/runs serves a fixed sentence in its place.
@pytest.mark.parametrize("stream", [False, True])
async def test_upstream_error_text_is_not_readable_through_any_endpoint(
    sqlite_engine, stream
) -> None:
    detail = "gateway-node-7f3a.internal"
    upstream = RuntimeError(f"401 from https://{detail}/v1: account acct-0123 is suspended")
    async with sqlite_engine() as engine:
        world = ChatWorld(engine)
        conversation_id = await world.new_conversation()
        base = f"/api/v1/conversations/{conversation_id}"
        async with http_client(world, ScriptedLLM(world, error=upstream)) as client:
            await client.post(f"{base}/chat", json={"message": "hi", "stream": stream})
            readable = [
                (await client.get(base + suffix)).text for suffix in ("", "/runs", "/messages")
            ]
            served = (await client.get(base + "/runs")).json()["data"]
        (stored,) = await world.runs(conversation_id)

        assert not [body for body in readable if detail in body]
        assert [(run["status"], run["error_message"]) for run in served] == [
            ("failed", RUN_FAILED_MESSAGE)
        ]
        assert stored.error_message == str(upstream)


# invariant [TESTED]: whatever text a run holds, the API serves it only when it is the fixed
# sentence the application itself writes for a client that went away (that the chat service
# stores exactly that sentence is pinned by
# test_client_disconnect_during_generation_always_fails_the_run); any other text (an upstream
# error, the exception of a failed save) is replaced by RUN_FAILED_MESSAGE, a run without an
# error stays without one, and what was served maps to itself when it passes through the DTO
# again (FastAPI validates a response once more on the way out).
@given(
    stored=st.one_of(
        st.none(),
        st.sampled_from([RUN_CANCELLED_BY_CLIENT, RUN_FAILED_MESSAGE, "", "finalize failed: x"]),
        st.text(max_size=40),
    )
)
def test_a_run_serves_only_error_text_the_application_wrote_itself(stored) -> None:
    status = "running" if stored is None else "failed"
    run = Run(id=1, conversation_id=1, status=status, error_message=stored, created_at=EPOCH)

    served = RunDTO.model_validate(run)

    own = stored is None or stored == RUN_CANCELLED_BY_CLIENT
    assert served.error_message == (stored if own else RUN_FAILED_MESSAGE)
    assert RunDTO.model_validate(served.model_dump()) == served


WINDOW = 200  # ChatApplicationService._load_history


# invariant [TESTED]: the context sent to the LLM is the system prompt (if any) followed by
# the conversation's messages in the order they were exchanged, ending with the message just
# sent; with a long history it is the newest WINDOW messages.
@settings(max_examples=10, suppress_health_check=FRESH_DB_PER_EXAMPLE)
@given(
    turns=st.integers(1, 4),
    system_prompt=st.one_of(st.none(), st.text(min_size=1, max_size=5)),
    streaming=st.booleans(),
    backlog=st.sampled_from([0, 0, WINDOW - 2, WINDOW + 3]),
)
async def test_llm_context_is_the_conversation_in_order_ending_with_the_new_message(
    sqlite_engine, turns, system_prompt, streaming, backlog
) -> None:
    async with sqlite_engine() as engine:
        world = ChatWorld(engine)
        conversation_id = await world.new_conversation(system_prompt=system_prompt)
        history = [("user" if n % 2 == 0 else "assistant", f"old {n}") for n in range(backlog)]
        async with world.uow() as uow:
            assert uow.session is not None
            uow.session.add_all(
                MessageModel(
                    conversation_id=conversation_id,
                    role=role,
                    content=content,
                    created_at=EPOCH + timedelta(seconds=n),
                )
                for n, (role, content) in enumerate(history)
            )
        system = [("system", system_prompt)] if system_prompt else []

        for turn in range(turns):
            llm = ScriptedLLM(world, [LLMChunk(content=f"answer {turn}")])
            dto = ChatRequestDTO(message=f"question {turn}", stream=streaming)
            service = world.chat(llm)
            if streaming:
                stream = await service.send_message_stream(conversation_id, dto, owner_id=OWNER)
                assert [frame async for frame in stream]
            else:
                await service.send_message_sync(conversation_id, dto, owner_id=OWNER)

            history.append(("user", f"question {turn}"))
            (context,) = llm.calls
            assert [(m.role, m.content) for m in context] == system + history[-WINDOW:]
            history.append(("assistant", f"answer {turn}"))


# invariant [TESTED; one request per mode, on SQLite]: a turn updates the conversation row
# first and only then reads the clock that stamps its message, inserts it and loads the
# history, all in one transaction. That order is what would keep two turns on one conversation
# from being recorded interleaved (the UPDATE holds the row lock until commit on PostgreSQL),
# but the lock itself is not exercised: no two requests run concurrently here and there is no
# PostgreSQL, so the mutual exclusion is an argument, not a result.
@pytest.mark.parametrize("mode", ["stream", "sync"])
async def test_a_turn_is_stamped_and_read_back_after_locking_the_conversation_row(
    sqlite_engine, monkeypatch, mode
) -> None:
    async with sqlite_engine() as engine:
        world = ChatWorld(engine)
        conversation_id = await world.new_conversation()
        labels = world.arm().labels
        readings: dict[int, datetime] = {}

        def recording_clock() -> datetime:
            labels.append("clock")
            return readings.setdefault(len(labels) - 1, datetime.now(UTC))

        monkeypatch.setattr(chat_service_module, "utcnow", recording_clock)
        await play(world, mode, ScriptedLLM(world, [LLMChunk(content="a")]), conversation_id)

        recorded = labels[: labels.index("uow1.commit")]
        locked = recorded.index("uow1.conversation.touch_activity")
        inserted = recorded.index("uow1.message.create")
        assert locked < inserted < recorded.index("uow1.message.list_recent_by_conversation")
        user, _ = await world.messages(conversation_id)
        assert user.created_at in [readings[at] for at in readings if locked < at < inserted]


# invariant [TESTED; one step chosen by hand: the wall clock goes back an hour after the first
# of three turns]: the LLM context is the conversation in the order its messages were written,
# ending with the message just sent, whatever the wall clock did (an NTP correction, or two app
# nodes whose clocks differ by more than the gap between turns). Mechanism: the context is
# ordered by the autoincrement id, not by the created_at the application clock stamps. The
# third turn is what tells the two orders apart for the earlier messages: by timestamp the
# first turn would follow the second.
async def test_llm_context_ends_with_the_new_message_even_if_the_clock_steps_back(
    sqlite_engine, monkeypatch
) -> None:
    turns = {
        "first": EPOCH + timedelta(hours=1),
        "second": EPOCH,
        "third": EPOCH + timedelta(minutes=1),
    }
    clock = iter([at for at in turns.values() for _ in range(3)])
    monkeypatch.setattr(chat_service_module, "utcnow", lambda: next(clock))
    async with sqlite_engine() as engine:
        world = ChatWorld(engine)
        conversation_id = await world.new_conversation()
        contexts = []
        for question in turns:
            llm = ScriptedLLM(world, [LLMChunk(content=f"answer to {question}")])
            dto = ChatRequestDTO(message=question, stream=False)
            await world.chat(llm).send_message_sync(conversation_id, dto, owner_id=OWNER)
            contexts.append([(m.role, m.content) for m in llm.calls[0]])

        assert contexts[1][-1] == ("user", "second")
        written = [
            ("user", "first"),
            ("assistant", "answer to first"),
            ("user", "second"),
            ("assistant", "answer to second"),
            ("user", "third"),
        ]
        assert contexts == [written[:1], written[:3], written[:5]]


# invariant [TESTED; one case chosen by hand]: the message just sent is in the LLM context,
# and last, even when the clock went back so far that a full window of older messages carries
# later timestamps. The window is still fetched by timestamp (the index it uses is on
# created_at), so without the guarantee the new message would not be among the newest WINDOW
# rows and the model would be asked to answer the previous message.
@pytest.mark.parametrize("streaming", [False, True])
async def test_llm_context_keeps_the_new_message_when_a_full_window_is_stamped_after_it(
    sqlite_engine, monkeypatch, streaming
) -> None:
    monkeypatch.setattr(chat_service_module, "utcnow", lambda: EPOCH)
    async with sqlite_engine() as engine:
        world = ChatWorld(engine)
        conversation_id = await world.new_conversation()
        backlog = [("user" if n % 2 == 0 else "assistant", f"old {n}") for n in range(WINDOW)]
        async with world.uow() as uow:
            assert uow.session is not None
            uow.session.add_all(
                MessageModel(
                    conversation_id=conversation_id,
                    role=role,
                    content=content,
                    created_at=EPOCH + timedelta(hours=1, seconds=n),
                )
                for n, (role, content) in enumerate(backlog)
            )

        llm = ScriptedLLM(world, [LLMChunk(content="answer")])
        dto = ChatRequestDTO(message="new", stream=streaming)
        if streaming:
            stream = await world.chat(llm).send_message_stream(conversation_id, dto, owner_id=OWNER)
            assert [frame async for frame in stream]
        else:
            await world.chat(llm).send_message_sync(conversation_id, dto, owner_id=OWNER)

        (context,) = llm.calls
        assert [(m.role, m.content) for m in context] == backlog + [("user", "new")]


# ---------------------------------------------------------------------------
# Conversations: isolation, soft delete, listings
# ---------------------------------------------------------------------------

_ACTORS = (OWNER, STRANGER)
_CRUD_OPS = st.lists(
    st.one_of(
        st.tuples(st.just("create"), st.sampled_from(_ACTORS)),
        st.tuples(
            st.just("edit"), st.sampled_from(_ACTORS), st.integers(0, 5), stored_text(max_size=5)
        ),
        st.tuples(st.just("delete"), st.sampled_from(_ACTORS), st.integers(0, 5)),
        st.tuples(st.just("chat"), st.sampled_from(_ACTORS), st.integers(0, 5)),
    ),
    max_size=10,
)


@dataclasses.dataclass
class _Known:
    owner: int
    title: str
    deleted: bool = False
    messages: int = 0


async def _apply_crud(world: ChatWorld, op: tuple, known: dict[int, _Known]) -> None:
    """Apply one request to the real services and, if it must succeed, to the model."""
    service = world.conversations
    kind, actor, *rest = op
    if kind == "create":
        created = await service.create_conversation(
            CreateConversationDTO(title="t"), owner_id=actor
        )
        known[created.id] = _Known(owner=actor, title="t")
        return
    target = sorted(known)[rest[0] % len(known)]
    allowed = known[target].owner == actor and not known[target].deleted
    try:
        if kind == "edit":
            dto = UpdateConversationDTO(title=rest[1])
            await service.update_conversation(target, dto, owner_id=actor)
        elif kind == "delete":
            await service.delete_conversation(target, owner_id=actor)
        else:
            chat = ChatApplicationService(world.uow, ScriptedLLM(world, [LLMChunk(content="a")]))
            dto = ChatRequestDTO(message="hi", stream=False)
            await chat.send_message_sync(target, dto, owner_id=actor)
    except ConversationNotFoundException:
        assert not allowed, op
        return
    assert allowed, op
    if kind == "edit":
        known[target].title = rest[1]
    elif kind == "delete":
        known[target].deleted = True
    else:
        known[target].messages += 2


# invariant [TESTED]: conversation CRUD + chat refine a dictionary model. A request succeeds
# exactly when the actor owns the conversation and it is not deleted (otherwise the same 404);
# each user's listing holds exactly their live conversations, newest activity first; a deleted
# conversation never comes back and keeps its rows; nobody's request changes another's data.
@settings(max_examples=25, suppress_health_check=FRESH_DB_PER_EXAMPLE)
@given(ops=_CRUD_OPS)
async def test_conversation_requests_refine_a_per_owner_model(sqlite_engine, ops) -> None:
    async with sqlite_engine() as engine:
        world = ChatWorld(engine)
        known: dict[int, _Known] = {}
        for op in ops:
            if op[0] != "create" and not known:
                continue
            await _apply_crud(world, op, known)

        for actor in _ACTORS:
            live = {cid: k for cid, k in known.items() if k.owner == actor and not k.deleted}
            listed, total = await world.conversations.list_conversations(owner_id=actor, limit=100)
            assert {c.id: c.title for c in listed} == {cid: k.title for cid, k in live.items()}
            assert total == len(live)
            order = [(c.updated_at, c.id) for c in listed]
            assert order == sorted(order, reverse=True)
        for conversation_id, expected in known.items():
            stored = await world.conversation(conversation_id)
            assert (stored.owner_id, stored.title) == (expected.owner, expected.title)
            assert (stored.deleted_at is not None) == expected.deleted
            assert len(await world.messages(conversation_id)) == expected.messages


async def _populate_listings(world: ChatWorld, stamps: list[int]) -> int:
    """Rows of every listed kind, with timestamps drawn from few values so that ties occur."""
    conversation_id = await world.new_conversation()
    async with world.uow() as uow:
        for number, stamp in enumerate(stamps):
            at = EPOCH + timedelta(seconds=stamp)
            await uow.conversation_repository.create(
                Conversation(title=f"c{number}", owner_id=OWNER, created_at=at, updated_at=at)
            )
            await uow.message_repository.create(
                Message(conversation_id=conversation_id, content=f"m{number}", created_at=at)
            )
            await uow.run_repository.create(Run(conversation_id=conversation_id, created_at=at))
            await uow.agent_config_repository.create(
                AgentConfig(name=f"a{number}", created_at=at, updated_at=at)
            )
    return conversation_id


def _listings(world: ChatWorld, conversation_id: int) -> dict[str, tuple[Any, Any]]:
    """name -> (fetch(skip, limit) returning items, documented sort key)."""
    service = world.conversations

    async def conversations(skip: int, limit: int) -> list:
        return (await service.list_conversations(owner_id=OWNER, skip=skip, limit=limit))[0]

    async def messages(skip: int, limit: int) -> list:
        listed = await service.list_messages(
            conversation_id, owner_id=OWNER, skip=skip, limit=limit
        )
        return listed[0]

    async def runs(skip: int, limit: int) -> list:
        return await service.list_runs(conversation_id, owner_id=OWNER, skip=skip, limit=limit)

    async def configs(skip: int, limit: int) -> list:
        return (await service.list_agent_configs(skip=skip, limit=limit))[0]

    return {
        "conversations": (conversations, lambda c: (-c.updated_at.timestamp(), -c.id)),
        "messages": (messages, lambda m: (m.created_at.timestamp(), m.id)),
        "runs": (runs, lambda r: (-r.created_at.timestamp(), -r.id)),
        "agent configs": (configs, lambda a: (-a.created_at.timestamp(), -a.id)),
    }


# invariant [TESTED]: every listing is one total order (timestamp, ties broken by id), so
# consecutive pages are disjoint and together are exactly the whole listing, for any page size
# and any number of rows sharing a timestamp; and the "recent messages" window is its tail.
@settings(max_examples=10, suppress_health_check=FRESH_DB_PER_EXAMPLE)
@given(stamps=st.lists(st.integers(0, 2), max_size=7), size=st.integers(1, 4))
async def test_pages_partition_every_listing_in_one_stable_order(
    sqlite_engine, stamps, size
) -> None:
    async with sqlite_engine() as engine:
        world = ChatWorld(engine)
        conversation_id = await _populate_listings(world, stamps)

        for name, (fetch, key) in _listings(world, conversation_id).items():
            everything = await fetch(0, 100)
            pages = [await fetch(skip, size) for skip in range(0, len(everything) + size, size)]

            assert [row for page in pages for row in page] == everything, name
            assert pages[-1] == [] and all(len(page) <= size for page in pages), name
            assert everything == sorted(everything, key=key), name
            assert len({row.id for row in everything}) == len(everything) >= len(stamps), name

        async with world.uow(readonly=True) as uow:
            chronological = await uow.message_repository.list_by_conversation(conversation_id)
            recent = await uow.message_repository.list_recent_by_conversation(
                conversation_id, limit=size
            )
        assert recent == chronological[-size:]


# invariant [PROVED-STATIC; every statement with a LIMIT sent by any public method of any
# repository the Unit of Work exposes, methods read from the code, one call each]: a query
# that pages through a listing ends its ORDER BY with the table's primary key, so the order is
# total on any database. Asserted on the SQL the real repositories send. The property above
# cannot show this: SQLite's index scans return ties in id order by themselves, so it still
# passes without the tie-break for three of the four listings.
async def test_every_paginated_query_orders_by_the_primary_key_last(sqlite_engine) -> None:
    async with sqlite_engine() as engine:
        world = ChatWorld(engine)
        seed = await _seed(world.sessions)
        statements = record_statements(engine)
        async with world.uow(readonly=True) as uow:
            methods = list(_repository_methods(uow))
        for repository_name, method_name in methods:
            await call_and_undo(world, seed, repository_name, method_name)

    paginated = [" ".join(sql.split()) for sql in statements if "LIMIT" in sql]
    tables = [sql.split(" FROM ")[1].split()[0] for sql in paginated]
    assert {"agent_configs", "conversations", "llm_runs", "messages"} <= set(tables)
    for sql, table in zip(paginated, tables):
        assert re.search(rf"ORDER BY .*\b{table}\.id (ASC|DESC) LIMIT", sql), sql


_ROUTES = [
    route
    for router in (conversations_router, chat_router)
    for route in router.routes
    if isinstance(route, APIRoute)
]


# invariant [PROVED-STATIC; every route of the two routers, page-size parameters recognised
# by their name]: no listing can be asked for an unbounded or non-positive page.
# Mechanism: FastAPI validates the `ge` / `le` bounds declared on every `size` / `limit` query
# parameter; this asserts each such parameter of every route in the two routers has both.
def test_every_page_size_parameter_is_bounded_on_both_sides() -> None:
    sizes = [
        (route.path, parameter)
        for route in _ROUTES
        for parameter in route.dependant.query_params
        if parameter.name in {"size", "limit"}
    ]
    assert len(sizes) >= 4
    for path, parameter in sizes:
        bounds = {type(m).__name__: m for m in parameter.field_info.metadata}
        assert bounds["Ge"].ge >= 1 and bounds["Le"].le >= 1, (path, parameter.name)


_BEYOND_INT64 = 2**63  # a well-formed integer no 64-bit column, bind parameter or OFFSET holds


def _largest_accepted(field_info: Any) -> int:
    """The largest value validation lets through for an integer field: its `le`, if any."""
    return next((m.le for m in field_info.metadata if hasattr(m, "le")), _BEYOND_INT64)


def _smallest_accepted(field_info: Any) -> int:
    """The smallest value validation lets through for an integer field: its `ge`, if any."""
    return next((m.ge for m in field_info.metadata if hasattr(m, "ge")), -_BEYOND_INT64 - 1)


# invariant [TESTED; every GET route with a path id of the two routers, at the largest and at
# the smallest id its validation accepts]: no request with well-formed integers makes a route
# answer 5xx. Mechanism: path ids are `ResourceId` (DB_INT_MIN..DB_INT_MAX), so an id the
# database integer type cannot hold is a 422 at the route, in either direction. This test runs
# on SQLite, whose integers span 64 bits; that the bounds are the PostgreSQL ones on every
# route of the app is asserted statically in test_property_contracts_invariants.py.
async def test_out_of_range_resource_id_is_not_a_server_error(sqlite_engine) -> None:
    async with sqlite_engine() as engine:
        world = ChatWorld(engine)
        failures = []
        async with http_client(world, ScriptedLLM(world)) as client:
            for route in _ROUTES:
                for extreme in (_largest_accepted, _smallest_accepted):
                    ids = {p.name: extreme(p.field_info) for p in route.dependant.path_params}
                    if not ids or "GET" not in route.methods:
                        continue
                    with capture_logs():  # rendering the traceback of a 500 takes seconds
                        response = await client.get("/api/v1" + route.path.format(**ids))
                    if response.status_code >= 500:
                        failures.append((route.path, ids))

        assert failures == []


# invariant [TESTED; every route of the two routers with a `page` / `skip` parameter, at the
# largest value its validation accepts]: same invariant for paging. Mechanism: `page` is
# `PageNumber` and `skip` is bounded the same way (le=DB_INT_MAX), so the row offset computed
# from them stays far inside the 64-bit OFFSET.
async def test_out_of_range_page_is_not_a_server_error(sqlite_engine) -> None:
    async with sqlite_engine() as engine:
        world = ChatWorld(engine)
        conversation_id = await world.new_conversation()
        failures = []
        async with http_client(world, ScriptedLLM(world)) as client:
            for route in _ROUTES:
                paging = {
                    p.name: _largest_accepted(p.field_info)
                    for p in route.dependant.query_params
                    if p.name in {"page", "skip"}
                }
                if not paging:
                    continue
                url = "/api/v1" + route.path.format(conversation_id=conversation_id)
                with capture_logs():  # rendering the traceback of a 500 takes seconds
                    response = await client.get(url, params=paging)
                if response.status_code >= 500:
                    failures.append(route.path)

        assert failures == []


_HALF_EMOJI = "\ud83d"  # an unpaired surrogate: what is left when text is cut inside an emoji
_JSON = {"content-type": "application/json"}


def _accepts(annotation: Any, kind: type) -> bool:
    """Whether a field annotated ``annotation`` (possibly Optional) takes a ``kind`` value."""
    union = typing.get_origin(annotation) in (typing.Union, types.UnionType)
    options = typing.get_args(annotation) if union else (annotation,)
    return any(option is kind or typing.get_origin(option) is kind for option in options)


_serials = itertools.count()


async def _send(world: ChatWorld, client: Any, route: APIRoute, fields: dict) -> int:
    """One request to ``route`` on a fresh target: its smallest valid body plus ``fields``."""
    serial = next(_serials)
    declared = route.body_field.field_info.annotation.model_fields
    required = [name for name, field in declared.items() if field.is_required()]
    assert all(_accepts(declared[name].annotation, str) for name in required), "extend the body"
    ids = {}
    if "{conversation_id}" in route.path:
        ids["conversation_id"] = await world.new_conversation()
    if "{config_id}" in route.path:
        preset = AgentConfig(name=f"preset {serial}", created_at=EPOCH, updated_at=EPOCH)
        async with world.uow() as uow:
            ids["config_id"] = (await uow.agent_config_repository.create(preset)).id
    (method,) = route.methods
    # json.dumps writes an unpaired surrogate as the escape \ud83d, as JSON.stringify does
    body = json.dumps(dict.fromkeys(required, f"x{serial}") | fields)
    with capture_logs():  # rendering the traceback of a 500 takes seconds
        response = await client.request(
            method, "/api/v1" + route.path.format(**ids), content=body, headers=_JSON
        )
    return response.status_code


def _body_fields(kind: type) -> list[tuple[APIRoute, str, Any]]:
    """(route, field name, field) for every JSON body field of the routers taking ``kind``."""
    return [
        (route, name, field)
        for route in _ROUTES
        if route.body_field is not None
        for name, field in route.body_field.field_info.annotation.model_fields.items()
        if _accepts(field.annotation, kind)
    ]


async def _send_half_an_emoji_everywhere(world: ChatWorld, client: Any) -> dict[str, int]:
    """One request per body route x free-text field (str, or a value inside a dict) -> status."""
    statuses: dict[str, int] = {}
    slots: list[tuple] = [(route, name, _HALF_EMOJI) for route, name, _ in _body_fields(str)]
    slots += [(route, name, {"note": _HALF_EMOJI}) for route, name, _ in _body_fields(dict)]
    for route, name, value in slots:
        (method,) = route.methods
        statuses[f"{method} {route.path} {name}"] = await _send(world, client, route, {name: value})
    return statuses


# invariant [TESTED; every integer field of every JSON body of the two routers, at the largest
# value its validation accepts]: same invariant for integers in a JSON body. Mechanism: the
# agent-config `max_tokens`, stored in an INTEGER column, is bounded by DB_INT_MAX; the chat
# `max_tokens` is not stored and stays unbounded.
async def test_out_of_range_body_integer_is_not_a_server_error(sqlite_engine) -> None:
    async with sqlite_engine() as engine:
        world = ChatWorld(engine)
        failures = []
        async with http_client(world, ScriptedLLM(world, [LLMChunk(content="ok")])) as client:
            for route, name, field in _body_fields(int):
                for value in (_largest_accepted(field), _smallest_accepted(field)):
                    status = await _send(world, client, route, {name: value})
                    if status >= 500:
                        failures.append(f"{sorted(route.methods)[0]} {route.path} {name}={value}")

        assert failures == []


# invariant [TESTED; every body route x every free-text field of its DTO, both read off the
# two routers, one request each]: half an emoji (an unpaired UTF-16 surrogate, valid in JSON
# as "\ud83d") in any text field or metadata value is a 422.
# Mechanism: the request DTOs derive from RequestDTO, whose validator refuses text that cannot
# be encoded as UTF-8 at any depth of a field.
async def test_text_cut_inside_an_emoji_is_never_a_server_error(sqlite_engine) -> None:
    async with sqlite_engine() as engine:
        world = ChatWorld(engine)
        llm = ScriptedLLM(world, [LLMChunk(content="ok")])
        async with http_client(world, llm) as client:
            statuses = await _send_half_an_emoji_everywhere(world, client)

        assert set(statuses.values()) == {422}, statuses


def _nested(levels: int, *, lists: bool = False) -> Any:
    """A JSON value made of ``levels`` containers inside one another (the outermost a dict)."""
    value: Any = 1
    for level in range(levels):
        value = [value] if lists and level < levels - 1 else {"a": value}
    return value


# What a JSON field must not hold, one value per reason: half an emoji as a value, as a key and
# deep inside; a number that is not valid JSON (PostgreSQL's json type refuses it); and nesting
# beyond MAX_JSON_DEPTH (such a row is stored, and no response containing it can be serialised:
# measured on the real routes, 254 levels and deeper).
_UNSTORABLE_JSON: list[Any] = [
    {"note": _HALF_EMOJI},
    {_HALF_EMOJI: 1},
    {"a": [{"b": _HALF_EMOJI}]},
    {"a": {_HALF_EMOJI: [1]}},
    {"v": float("nan")},
    {"v": [float("inf")]},
    {"v": {"w": float("-inf")}},
    _nested(MAX_JSON_DEPTH + 1),
    _nested(MAX_JSON_DEPTH + 1, lists=True),
    _nested(254),
    _nested(300, lists=True),
]


# invariant [TESTED; the values above x every body route with a JSON object field]: none of
# them gets past validation, wherever in the value the problem sits (as a key, half an emoji
# used to be stored and come back as three replacement characters), while what can be stored
# and read back is still accepted: whole emoji, a NUL inside a value, large and fractional
# numbers, and nesting of exactly MAX_JSON_DEPTH levels.
async def test_metadata_is_checked_at_every_depth_and_nothing_else_is_refused(
    sqlite_engine,
) -> None:
    refused = _UNSTORABLE_JSON
    accepted = [
        {"note": "\U0001f600 ok", "list": [1, None, {"deep": "x"}]},
        {"note": "a\x00b"},
        {"n": [10**30, -1.5e300, 0.1, True]},
        _nested(MAX_JSON_DEPTH),
        _nested(MAX_JSON_DEPTH, lists=True),
    ]
    async with sqlite_engine() as engine:
        world = ChatWorld(engine)
        llm = ScriptedLLM(world, [LLMChunk(content="ok")])
        async with http_client(world, llm) as client:
            for route, name, _ in _body_fields(dict):
                for value in refused:
                    assert await _send(world, client, route, {name: value}) == 422, (name, value)
                for value in accepted:
                    assert await _send(world, client, route, {name: value}) == 200, (name, value)


# invariant [TESTED; every body route x every string field of its DTO, both read off the two
# routers, one request each]: a NUL character in a text field is a 422. PostgreSQL refuses NUL
# in text / varchar (a 500 there before the check); SQLite, which this test runs on, would
# store it, so the 422 here comes from the validator and not from the database.
async def test_a_nul_in_a_text_field_is_refused_at_the_route(sqlite_engine) -> None:
    async with sqlite_engine() as engine:
        world = ChatWorld(engine)
        llm = ScriptedLLM(world, [LLMChunk(content="ok")])
        async with http_client(world, llm) as client:
            statuses = {
                f"{sorted(route.methods)[0]} {route.path} {name}": await _send(
                    world, client, route, {name: "a\x00b"}
                )
                for route, name, _ in _body_fields(str)
            }
            listing = await client.get("/api/v1/conversations", params={"status": "a\x00b"})

        assert len(statuses) >= 10 and set(statuses.values()) == {422}, statuses
        assert listing.status_code == 422


# invariant [TESTED; half an emoji in every free-text field, every unstorable JSON value above
# and the deepest accepted nesting in every JSON field, then every listing of the two routers
# read by the sender and by another user]: nothing one user sends can make a listing fail,
# least of all for other users. Before RequestDTO such metadata was stored (the JSON column
# takes it) and every later response containing the row failed to serialise; agent configs are
# shared, so one request broke GET /agent-configs for everybody. The deepest accepted nesting
# is sent too, so MAX_JSON_DEPTH can never exceed what a response is able to carry.
async def test_no_request_can_break_a_listing_for_everybody(sqlite_engine) -> None:
    listings = [r.path for r in _ROUTES if "GET" in r.methods and not r.param_convertors]
    deepest = [_nested(MAX_JSON_DEPTH), _nested(MAX_JSON_DEPTH, lists=True)]
    async with sqlite_engine() as engine:
        world = ChatWorld(engine)
        llm = ScriptedLLM(world, [LLMChunk(content="ok")])
        async with (
            http_client(world, llm) as sender,
            http_client(world, llm, user_id=STRANGER) as bystander,
        ):
            with capture_logs():  # rendering the traceback of a 500 takes seconds
                await _send_half_an_emoji_everywhere(world, sender)
                for route, name, _ in _body_fields(dict):
                    for value in _UNSTORABLE_JSON:
                        await _send(world, sender, route, {name: value})
                    for value in deepest:
                        assert await _send(world, sender, route, {name: value}) == 200
                seen = {
                    (who, path): await client.get("/api/v1" + path)
                    for who, client in (("sender", sender), ("bystander", bystander))
                    for path in listings
                }

        assert len(listings) >= 2
        assert {key for key, response in seen.items() if response.status_code != 200} == set()
        assert any(len(response.json()["data"]["items"]) > 0 for response in seen.values())


# invariant [PROVED-STATIC]: two agent configs can never share a name, whatever the callers
# race on. Mechanism: the unique index on agent_configs.name (the same index exists in the
# migrated schema: see the migration-vs-ORM test in the bugs file).
def test_agent_config_names_are_unique_by_database_constraint() -> None:
    unique = [index for index in AgentConfigModel.__table__.indexes if index.unique]

    assert [[column.name for column in index.columns] for index in unique] == [["name"]]


# ---------------------------------------------------------------------------
# Domain entities
# ---------------------------------------------------------------------------

_ENTITY_RECIPES: dict[type, dict[str, Any]] = {
    Conversation: {"title": "t"},
    Message: {"conversation_id": 1},
    Run: {"conversation_id": 1},
    AgentConfig: {"name": "n"},
    FileAsset: {"key": "k"},
    Document: {"file_asset_id": 1},
    User: {"username": "u", "email": "u@example.com"},
    OAuthAccount: {"provider": "google", "provider_sub": "s"},
}


def _subclasses(root: type) -> list[type]:
    return [found for sub in root.__subclasses__() for found in (sub, *_subclasses(sub))]


def _entity_classes() -> list[type]:
    """Every entity class of the domain package, whichever of its modules defines it."""
    for module in pkgutil.walk_packages(domain.__path__, "domain."):
        importlib.import_module(module.name)
    return [c for c in _subclasses(BaseEntity) if c.__module__.startswith("domain.")]


def _datetime_fields(entity_class: type) -> list[str]:
    hints = typing.get_type_hints(entity_class)
    return [
        field.name
        for field in dataclasses.fields(entity_class)
        if datetime in typing.get_args(hints[field.name]) or hints[field.name] is datetime
    ]


# invariant [TESTED; exhaustive over every entity class x datetime field, both read from the
# domain package; the datetime values are sampled]: whatever datetime an entity is built with
# (naive, UTC, any offset), the field holds the same instant as an aware UTC datetime (naive
# input is taken as UTC). Covers every BaseEntity subclass and every datetime field found by
# reflection, so a new timestamp field cannot skip normalisation.
@given(
    moment=st.datetimes(min_value=datetime(2000, 1, 1), max_value=datetime(2100, 1, 1)),
    offset=st.one_of(st.none(), st.integers(-12 * 60, 14 * 60)),
)
def test_every_entity_datetime_field_is_normalised_to_utc(moment, offset) -> None:
    classes = _entity_classes()
    assert set(classes) == set(_ENTITY_RECIPES), "add a recipe for the new entity class"
    given_value = moment
    if offset is not None:
        given_value = moment.replace(tzinfo=timezone(timedelta(minutes=offset)))
    instant = given_value if offset is not None else moment.replace(tzinfo=UTC)

    for entity_class in classes:
        names = _datetime_fields(entity_class)
        assert {"created_at", "updated_at", "deleted_at"} <= set(names)
        entity = entity_class(**_ENTITY_RECIPES[entity_class], **dict.fromkeys(names, given_value))
        for name in names:
            stored = getattr(entity, name)
            assert stored == instant and stored.utcoffset() == timedelta(0), (entity_class, name)


# ---------------------------------------------------------------------------
# LLM providers and the circuit breaker in front of them
# ---------------------------------------------------------------------------

_REQUEST = httpx.Request("POST", "https://llm.test/v1")


def _sdk_classifiers() -> list[tuple[Any, Any]]:
    """(SDK module, is_upstream_failure) for every provider SDK that is installed."""
    pairs: list[tuple[Any, Any]] = [(openai, openai_provider.is_upstream_failure)]
    try:
        import anthropic
    except ImportError:
        return pairs
    from infrastructure.external.llm import anthropic_provider

    return pairs + [(anthropic, anthropic_provider.is_upstream_failure)]


# invariant [TESTED; exhaustive over HTTP status 100..599 x the installed provider SDKs; the
# other error kinds are hand-listed]: a status error counts against the circuit breaker
# exactly when it is not a 4xx; so do connection errors, timeouts and unusable 2xx bodies;
# errors raised by our own code never do.
def test_upstream_failure_classification_for_every_status_code() -> None:
    for sdk, is_upstream_failure in _sdk_classifiers():
        for status in range(100, 600):
            error = sdk.APIStatusError(
                "boom", response=httpx.Response(status, request=_REQUEST), body=None
            )
            assert is_upstream_failure(error) == (not 400 <= status < 500), (sdk.__name__, status)
        for upstream in (
            sdk.APIConnectionError(request=_REQUEST),
            sdk.APITimeoutError(request=_REQUEST),
            UpstreamResponseError("no choices"),
            json.JSONDecodeError("bad", "<html>", 0),
        ):
            assert is_upstream_failure(upstream), upstream
        for ours in (ValueError("bad arguments"), KeyError("k"), TypeError("t"), RuntimeError("r")):
            assert not is_upstream_failure(ours), ours


_CALLS = st.lists(
    st.tuples(
        st.sampled_from(["generate", "stream"]),
        st.sampled_from(["ok", "upstream fails", "caller bug", "cancelled", "consumer leaves"]),
    ),
    max_size=25,
)
_OUTCOME_ERRORS: dict[str, BaseException | None] = {
    "ok": None,
    "consumer leaves": None,
    "upstream fails": openai.APIConnectionError(request=_REQUEST),
    "caller bug": ValueError("bad arguments"),
    "cancelled": asyncio.CancelledError(),
}


async def _call_through_breaker(llm: CircuitBreakingLLM, mode: str, outcome: str) -> bool:
    """Make one call; returns False if the breaker rejected it locally."""
    error = _OUTCOME_ERRORS[outcome]
    try:
        if mode == "generate":
            await llm.generate(USER_TURN)
        else:
            stream = llm.stream(USER_TURN)
            async for _ in stream:
                if outcome == "consumer leaves":
                    break
            await stream.aclose()
    except CircuitBreakerOpenError:
        return False
    except BaseException as raised:  # noqa: B036 - cancellation is one of the outcomes
        assert raised is error
    return True


# invariant [TESTED]: the breaker in front of a provider records every call at most once and
# with the right verdict: a rejected call never reaches the provider, and counts as a failure
# only while the latest real outcome was an upstream failure (once an admitted call succeeds,
# rejections stop adding failures, see SREBreaker); a finished call is a failure only for
# upstream errors; a cancelled or abandoned call records nothing; and the provider's stream is
# always closed. Checked against a counter model.
@given(calls=_CALLS)
# a rejection right after a success: the one case where "every rejection is a failure" differs
@example(calls=[("generate", "upstream fails")] * 2 + [("generate", "ok")] * 2)
async def test_circuit_breaker_wrapper_accounts_for_every_call_exactly_once(calls) -> None:
    breaker = SREBreaker("llm:test", request=3, clock=lambda: 0.0, random=lambda: 0.0)
    successes = total = 0
    failing = False  # the latest real outcome was an upstream failure

    for mode, outcome in calls:
        provider = _FakeProvider(error=_OUTCOME_ERRORS[outcome])
        llm = CircuitBreakingLLM(provider, breaker, openai_provider.is_upstream_failure)
        admitted = await _call_through_breaker(llm, mode, outcome)

        assert provider.calls == int(admitted)
        assert provider.stream_closed == (admitted and mode == "stream")
        if admitted:
            recorded = outcome in {"ok", "upstream fails", "caller bug"}
            if mode == "generate" and outcome == "consumer leaves":
                recorded = True  # nothing to leave: a plain successful call
            if recorded:
                failing = outcome == "upstream fails"
        else:
            recorded = failing
        total += recorded
        successes += recorded and admitted and outcome != "upstream fails"
        assert breaker._stat.summary() == (successes, total), (mode, outcome)


_ID = st.text(min_size=1, max_size=5)
_TOOL_CALLS = st.lists(st.tuples(_ID, _ID, JSON_ARGUMENTS), max_size=3, unique_by=lambda c: c[0])


# invariant [TESTED]: a tool call survives the round trip through the OpenAI mapping. What
# `generate` parses out of a response, sent back as assistant ToolUseBlocks plus user
# ToolResultBlocks, becomes one assistant message whose tool_calls carry the same ids, names
# and JSON-equal arguments, and one `tool` message per result, each answering a known call.
@given(calls=_TOOL_CALLS, text=st.text(max_size=5), failed=st.booleans())
async def test_openai_tool_calls_round_trip_through_response_and_request_mapping(
    calls, text, failed
) -> None:
    wire_calls = [
        SimpleNamespace(id=i, function=SimpleNamespace(name=n, arguments=json.dumps(a)))
        for i, n, a in calls
    ]
    message = SimpleNamespace(content=text or None, tool_calls=wire_calls or None)
    finish = "tool_calls" if calls else "stop"
    body = SimpleNamespace(
        choices=[SimpleNamespace(message=message, finish_reason=finish)], usage=None, model="m"
    )
    provider, fake = openai_on(response=body)

    response = await provider.generate(USER_TURN)

    assert response.tool_calls == [ToolCall(id=i, name=n, arguments=a) for i, n, a in calls]
    assert (response.content, response.finish_reason) == (text, "tool_use" if calls else "stop")

    echoed = [TextBlock(text=text)] + [
        ToolUseBlock(id=c.id, name=c.name, arguments=c.arguments) for c in response.tool_calls
    ]
    results = [
        ToolResultBlock(tool_use_id=c.id, content="r", is_error=failed) for c in response.tool_calls
    ]
    turns = [LLMMessage(role="assistant", content=echoed)]
    if results:
        turns.append(LLMMessage(role="user", content=results))
    await provider.generate(turns)

    assistant, *tool_messages = fake.kwargs["messages"]
    sent = [
        (c["id"], c["function"]["name"], json.loads(c["function"]["arguments"]))
        for c in assistant.get("tool_calls", [])
    ]
    assert sent == [tuple(call) for call in calls]
    assert assistant["content"] == (text or (None if calls else ""))
    assert [m["tool_call_id"] for m in tool_messages] == [i for i, _, _ in calls]
    assert all(
        m["role"] == "tool" and m["content"].startswith("[tool error] ") == failed
        for m in tool_messages
    )


@st.composite
def anthropic_event_streams(draw: st.DrawFn) -> tuple[list[SimpleNamespace], list[LLMChunk]]:
    """A Messages API event stream (text and tool_use blocks, fragmented) and its decoding."""
    blocks = draw(
        st.lists(
            st.one_of(st.text(min_size=1, max_size=6), st.tuples(_ID, _ID, JSON_ARGUMENTS)),
            max_size=4,
        )
    )
    prompt, completion = draw(st.integers(0, 99)), draw(st.integers(0, 99))
    stop = draw(st.sampled_from([None, "end_turn", "max_tokens", "tool_use"]))
    events = [
        SimpleNamespace(
            type="message_start",
            message=SimpleNamespace(usage=SimpleNamespace(input_tokens=prompt)),
        )
    ]
    decoded: list[LLMChunk] = []
    calls = []
    for index, block in enumerate(blocks):
        if isinstance(block, str):
            start = SimpleNamespace(type="text")
            deltas = [
                SimpleNamespace(type="text_delta", text=part) for part in split_text(draw, block)
            ]
            decoded += [LLMChunk(content=d.text, model="requested") for d in deltas if d.text]
        else:
            start = SimpleNamespace(type="tool_use", id=block[0], name=block[1])
            raw = json.dumps(block[2])
            deltas = [
                SimpleNamespace(type="input_json_delta", partial_json=part)
                for part in split_text(draw, raw)
            ]
            calls.append(ToolCall(id=block[0], name=block[1], arguments=block[2]))
        events.append(SimpleNamespace(type="content_block_start", index=index, content_block=start))
        events += [
            SimpleNamespace(type="content_block_delta", index=index, delta=d) for d in deltas
        ]
        events.append(SimpleNamespace(type="content_block_stop", index=index))
    events.append(
        SimpleNamespace(
            type="message_delta",
            delta=SimpleNamespace(stop_reason=stop),
            usage=SimpleNamespace(output_tokens=completion),
        )
    )
    events.append(SimpleNamespace(type="message_stop"))
    decoded.append(
        LLMChunk(
            content="",
            model="requested",
            finish_reason=stop,
            prompt_tokens=prompt,
            completion_tokens=completion,
            total_tokens=prompt + completion,
            tool_calls=calls,
        )
    )
    return events, decoded


# invariant [TESTED]: the Anthropic stream decodes to the same contract as the OpenAI one:
# text deltas in order, then exactly one final chunk with usage, stop reason and every tool
# call reassembled from its JSON fragments, in block order.
@given(stream=anthropic_event_streams())
async def test_anthropic_stream_decodes_any_block_layout(stream) -> None:
    events, decoded = stream
    provider, _ = anthropic_on(stream_events=events)

    assert [chunk async for chunk in provider.stream(USER_TURN, model="requested")] == decoded


def _response_with_tool_arguments(raw: str) -> SimpleNamespace:
    call = SimpleNamespace(id="call_1", function=SimpleNamespace(name="lookup", arguments=raw))
    message = SimpleNamespace(content=None, tool_calls=[call])
    choice = SimpleNamespace(message=message, finish_reason="tool_calls")
    return SimpleNamespace(choices=[choice], usage=None, model="m")


# invariant [TESTED; four texts chosen by hand, the OpenAI non-streaming path; no caller in
# this repository passes tools to a provider]: whatever argument text the model emits for a
# tool call, the provider returns a ToolCall; arguments that cannot be used degrade to {} as
# parse_tool_arguments documents. That includes JSON that is well-formed but beyond Python's
# limits: a huge integer (a plain ValueError from json.loads) and deep nesting (RecursionError).
@pytest.mark.parametrize(
    "arguments",
    ["9" * 5000, '{"n": ' + "9" * 5000 + "}", "[" * 100_000, '{"a":' * 5000 + "1" + "}" * 5000],
    ids=["huge-number", "huge-number-in-object", "unclosed-nesting", "deep-nesting"],
)
async def test_any_tool_argument_text_yields_a_tool_call(arguments) -> None:
    provider, _ = openai_on(response=_response_with_tool_arguments(arguments))

    try:
        response = await provider.generate(USER_TURN)
        outcome: Any = [(call.id, call.name, call.arguments) for call in response.tool_calls]
    except (ValueError, RecursionError) as escaped:
        outcome = type(escaped)

    assert outcome == [("call_1", "lookup", {})]
