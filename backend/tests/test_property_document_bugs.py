"""Every bug fixed in the document parsing module, restated as the law it broke.

Each test quantifies over inputs (Hypothesis, or complete enumeration where the input space is
finite) and has been run against its own bug: with the fix reverted the test fails.

A fix usually spans layers (route, service, repository, schema, parser factory). Each test
enters at the outermost layer its fix touched and runs the real code below it, so that
reverting the fix in any one of those layers fails the test. Each such revert was run; the
one place where a test enters lower than that says so in its comment.

Three of the fixed bugs are races. A test here can only run a race in the orders it picks;
every interleaving is explored by the model checker in test_property_document_invariants.py:

- a6bafb6, two workers both parse one document:
  test_model_queued_duplicate_workers_parse_exactly_once, and
  test_every_change_to_an_existing_row_is_one_guarded_update for the repository's half
- b76da8d, the late result of a recovered worker overwrites the new round:
  test_model_results_and_deletes_survive_every_interleaving[stale-recovery-vs-zombie]
  (the same law in chosen orders, through the service, is the first b76da8d (2/6) test below)
- 5915e48, a reparse racing DELETE brings the document back:
  test_model_results_and_deletes_survive_every_interleaving[reparse-vs-delete]

The SQLite and HTTP scaffolding is imported from that module rather than copied.
"""

from __future__ import annotations

import ast
import asyncio
import builtins
import dataclasses
import inspect
import itertools
import json
import string
import sys
import threading
import types
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import ExitStack, asynccontextmanager, contextmanager, suppress
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from typing import Any
from unittest import mock

import anyio
import httpx
import pytest
import sqlalchemy as sa
from hypothesis import HealthCheck, assume, given, settings
from hypothesis import strategies as st
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import main as main_module
from application.ports.document_parser import DocumentParserError, ParsedDocument
from core.config import settings as app_settings
from domain.document import Document, DocumentAlreadyProcessingException, DocumentNotFoundException
from domain.document.entity import _DOCUMENT_STATUSES
from domain.file_asset.entity import _ALLOWED_STATUSES as _ASSET_STATUSES
from infrastructure.external import parsing
from infrastructure.models import DocumentModel, FileAssetModel
from infrastructure.repositories.document_repository import SQLAlchemyDocumentRepository
from tests.test_property_document_invariants import (
    API,
    OWNER,
    STATUSES,
    _app,
    _client,
    _documents,
    _documents_metadata,
    _error_signature,
    _fields,
    _free_slots,
    _item_routes,
    _LogicalClock,
    _own_conversion_slots,
    _provider_modules,
    _recorded_sql,
    _routes,
    _ScriptedParser,
    _seed_asset,
    _seed_document,
    _service,
    _sqlite_database,
    _stale_after,
    _stored,
    _textin,
    _Untouchable,
    _upgrade_to_head,
)

_FIXTURE_OK = [HealthCheck.function_scoped_fixture]  # sqlite_engine is a stateless factory
_PARSED = ParsedDocument(markdown="# parsed", metadata={"chars": 8})
Sessions = async_sessionmaker[AsyncSession]


@asynccontextmanager
async def _database(sqlite_engine: Any) -> AsyncIterator[Sessions]:
    """A fresh SQLite database holding the documents and file_assets tables."""
    async with sqlite_engine(_documents_metadata()) as engine:
        yield async_sessionmaker(engine, expire_on_commit=False)


def _parser(outcome: Any = _PARSED) -> _ScriptedParser:
    parser = _ScriptedParser()
    parser.outcome = outcome
    return parser


async def _seed(sessions: Sessions, status: str = "pending", **fields: Any) -> Document:
    now = datetime.now(timezone.utc)
    fields.setdefault("created_at", now)
    fields.setdefault("updated_at", now)
    if status == "ready":
        fields.setdefault("content_md", "# old")
    return await _seed_document(sessions, status=status, **fields)


# ════════════════════════════════════════════════════════════════════
# a6bafb6 - atomic parse claim + stale-parsing recovery
# ════════════════════════════════════════════════════════════════════


async def _reparse_refused(service: Any, document_id: int) -> bool:
    try:
        await service.reset_for_reparse(document_id, owner_id=OWNER)
    except DocumentAlreadyProcessingException:
        return True
    return False


# bug a6bafb6: a document whose worker died stayed `parsing` forever, because reparse refused
# every `parsing` document. Law, for any threshold and any age of the claim on either side of
# it, and for every status: reparse is refused exactly for a `parsing` document whose claim is
# younger than the configured threshold (and then changes nothing); in every other case the
# document goes back to `pending`, cleared.
@settings(max_examples=20, suppress_health_check=_FIXTURE_OK)
@given(threshold=st.integers(30, 10**5), stale=st.booleans(), margin=st.integers(6, 10**5))
async def test_reparse_is_refused_exactly_while_the_claim_is_fresh(
    sqlite_engine, threshold: int, stale: bool, margin: int
) -> None:
    # The margin (>= 6 s) keeps the wall-clock comparison off the boundary.
    age = threshold + margin if stale else max(threshold - margin, 0)
    claimed_at = datetime.now(timezone.utc) - timedelta(seconds=age)
    async with _database(sqlite_engine) as sessions:
        service = _service(sessions, parser=_Untouchable(), storage=_Untouchable())
        with mock.patch.object(app_settings.document, "parsing_stale_seconds", threshold):
            for status in STATUSES:
                document = await _seed(sessions, status, updated_at=claimed_at)
                refused = await _reparse_refused(service, document.id)
                row = await _stored(sessions, document.id)
                assert refused == (status == "parsing" and not stale), (status, age)
                if refused:
                    assert row == document
                else:
                    assert (row.status, row.content_md, row.error_code) == ("pending", None, None)


# ════════════════════════════════════════════════════════════════════
# b76da8d - parse pipeline hardening (the six findings of the adversarial review)
# ════════════════════════════════════════════════════════════════════


# bug b76da8d (1/6): the claim accepted every status but `parsing`, so a duplicate task queued
# behind a finished one claimed the `ready` document and parsed (and billed) it a second time.
# Law, over every status x {live, deleted} x 1..4 queued tasks (complete enumeration): the parser
# runs exactly once for a live pending document and never for anything else, which is left
# exactly as it was.
async def test_queued_tasks_parse_only_a_pending_document_and_only_once(sqlite_engine) -> None:
    parser = _parser()
    async with _database(sqlite_engine) as sessions:
        asset = await _seed_asset(sessions)
        service = _service(sessions, parser=parser)
        for status in STATUSES:
            for deleted_at in (None, datetime.now(timezone.utc)):
                for tasks in range(1, 5):
                    document = await _seed(
                        sessions, status, file_asset_id=asset.id, deleted_at=deleted_at
                    )
                    calls = parser.calls
                    for _ in range(tasks):
                        await service.process_document(document.id)
                    row = await _stored(sessions, document.id)
                    claimable = status == "pending" and deleted_at is None
                    assert parser.calls - calls == int(claimable), (status, deleted_at, tasks)
                    if claimable:
                        assert (row.status, row.content_md) == ("ready", _PARSED.markdown)
                    else:
                        assert row == document


_WORKER: ContextVar[int] = ContextVar("document_worker")
_UPLOADS = itertools.count()  # file_assets.key is unique
# DOCUMENT__MAX_PARSE_BYTES while the workers below run. The limit also bounds the Markdown a
# worker returns, so it leaves room for "result of worker N" (18 bytes).
_PARSE_LIMIT = 32
_WORKER_ENDINGS = {
    # how a worker's attempt ends: (status, error code) of the row when that result is stored.
    # One ending per place process_document writes a result from.
    "parsed": ("ready", None),
    "refused": ("failed", "document.parse.empty_content"),
    "crashed": ("failed", "document.parse.internal_error"),
    "too_large": ("failed", "document.parse.too_large"),
}


class _HeldDownload:
    """StoragePort stand-in: a worker's download waits until the test lets that worker go on."""

    def __init__(self, endings: list[str]) -> None:
        self._endings = endings
        self.inside = [asyncio.Event() for _ in endings]
        self.go = [asyncio.Event() for _ in endings]

    async def download(self, key: str) -> bytes:
        worker = _WORKER.get()
        self.inside[worker].set()
        await self.go[worker].wait()
        oversized = self._endings[worker] == "too_large"
        return b"x" * (_PARSE_LIMIT + oversized)


class _WorkerParser:
    """Ends each worker's parse as planned; what it leaves behind names the worker."""

    name = "per-worker"

    def __init__(self, endings: list[str]) -> None:
        self._endings = endings

    async def parse(self, data: bytes, **_: Any) -> ParsedDocument:
        worker = _WORKER.get()
        if self._endings[worker] == "refused":
            raise DocumentParserError("document.parse.empty_content", f"refusal of worker {worker}")
        if self._endings[worker] == "crashed":
            raise RuntimeError(f"worker {worker} crashed")
        return ParsedDocument(markdown=f"result of worker {worker}")


@dataclasses.dataclass
class _Rounds:
    """One document and the workers that claim it, one stale recovery after another."""

    sessions: Sessions
    endings: list[str]
    document_id: int = 0
    tasks: dict[int, asyncio.Task] = dataclasses.field(default_factory=dict)

    def __post_init__(self) -> None:
        self.storage = _HeldDownload(self.endings)
        self.service = _service(
            self.sessions, parser=_WorkerParser(self.endings), storage=self.storage
        )

    async def _work(self, worker: int) -> None:
        _WORKER.set(worker)
        await self.service.process_document(self.document_id)

    async def start(self, worker: int) -> None:
        """The worker claims the document and is then held inside its download."""
        self.tasks[worker] = asyncio.create_task(self._work(worker))
        await asyncio.wait_for(self.storage.inside[worker].wait(), 5)

    async def report(self, worker: int) -> Document:
        """The worker's attempt ends and it writes its result; returns the row as stored."""
        self.storage.go[worker].set()
        await self.tasks[worker]
        return await self.row()

    async def row(self) -> Document:
        return await _stored(self.sessions, self.document_id)

    async def release_everyone(self) -> None:
        for gate in self.storage.go:
            gate.set()
        await asyncio.gather(*self.tasks.values(), return_exceptions=True)

    def result_of(self, worker: int) -> dict[str, Any]:
        """What the row holds once this worker's result is stored (the fields that tell)."""
        ending = self.endings[worker]
        status, error_code = _WORKER_ENDINGS[ending]
        fields = {"status": status, "error_code": error_code, "content_md": None}
        if ending == "parsed":
            fields["content_md"] = f"result of worker {worker}"
        if ending == "refused":
            fields["error_message"] = f"refusal of worker {worker}"
        return fields


@asynccontextmanager
async def _recovered_rounds(
    sessions: Sessions, endings: list[str], *, latest_claimed: bool
) -> AsyncIterator[_Rounds]:
    """Every worker but the last has gone silent and been recovered from; all are still running.

    Time passes on a clock, the row is never touched from outside: each recovery is the real
    reset_for_reparse of a claim older than the stale threshold.
    """
    clock = _LogicalClock()
    rounds = _Rounds(sessions, endings)
    asset = await _seed_asset(sessions, key=f"uploads/{next(_UPLOADS)}.txt")
    now = clock.utcnow()
    seeded = await _seed(sessions, file_asset_id=asset.id, created_at=now, updated_at=now)
    rounds.document_id = seeded.id
    with ExitStack() as stack:
        stack.enter_context(clock.installed())
        limit = mock.patch.object(app_settings.document, "max_parse_bytes", _PARSE_LIMIT)
        stack.enter_context(limit)
        try:
            for worker in range(len(endings)):
                if worker:  # the previous worker went silent: its owner recovers the claim
                    clock.advance(_stale_after() + 1)
                    await rounds.service.reset_for_reparse(seeded.id, owner_id=OWNER)
                if worker < len(endings) - 1 or latest_claimed:
                    await rounds.start(worker)
            yield rounds
        finally:
            await rounds.release_everyone()


def _holds_result(row: Document, result: dict[str, Any]) -> bool:
    return {field: getattr(row, field) for field in result} == result


async def _check_late_reports(
    sessions: Sessions, endings: list[str], order: list[int], latest_claimed: bool
) -> None:
    """The law of the two tests below, for one plan."""
    latest = len(endings) - 1
    superseded = [worker for worker in order if worker < latest]
    reports = [worker for worker in order if worker <= latest] if latest_claimed else superseded
    plan = (endings, reports, latest_claimed)
    async with _recovered_rounds(sessions, endings, latest_claimed=latest_claimed) as rounds:
        expected = await rounds.row()
        assert expected.status == ("parsing" if latest_claimed else "pending")
        for worker in reports:
            row = await rounds.report(worker)
            if worker == latest:
                assert _holds_result(row, rounds.result_of(latest)), (plan, row)
                expected = row
            assert row == expected, (plan, f"after the report of worker {worker}")
        if not latest_claimed:  # the queued worker of the newest round still finds it claimable
            await rounds.start(latest)
            row = await rounds.report(latest)
            assert _holds_result(row, rounds.result_of(latest)), (plan, row)


_ENDINGS = sorted(_WORKER_ENDINGS)
_ONE_RECOVERY = [
    ([superseded, latest], order, latest_claimed)
    for superseded in _ENDINGS
    for latest in _ENDINGS
    for order, latest_claimed in (([0, 1], True), ([1, 0], True), ([0, 1], False))
]


# bug b76da8d (2/6): a worker that lost its claim to stale recovery still wrote its late result
# into the document: over the new round's claim, over its result, or over the document waiting
# to be claimed again.
# Law, through the real service on a real database, after one stale recovery: a report from the
# superseded worker leaves the stored row exactly as it was, and the document ends with the
# result of the worker holding the latest claim.
# Complete enumeration: every way the superseded worker's attempt can end x every way its
# successor's can (one ending per place process_document stores a result from) x {it reports
# before its successor, after it, before the successor has even claimed}.
async def test_a_superseded_workers_late_result_never_changes_the_stored_document(
    sqlite_engine,
) -> None:
    assert len(_ONE_RECOVERY) == 3 * len(_WORKER_ENDINGS) ** 2
    async with _database(sqlite_engine) as sessions:
        for endings, order, latest_claimed in _ONE_RECOVERY:
            await _check_late_reports(sessions, endings, order, latest_claimed)


# bug b76da8d (2/6), continued: the same law after two and three stale recoveries, for sampled
# endings and any order in which the three or four workers report.
@settings(max_examples=10, suppress_health_check=_FIXTURE_OK)
@given(
    endings=st.lists(st.sampled_from(_ENDINGS), min_size=3, max_size=4),
    order=st.permutations(range(4)),
    latest_claimed=st.booleans(),
)
async def test_only_the_latest_of_several_recovered_claims_can_store_a_result(
    sqlite_engine, endings: list[str], order: list[int], latest_claimed: bool
) -> None:
    async with _database(sqlite_engine) as sessions:
        await _check_late_reports(sessions, endings, order, latest_claimed)


class _CountingStorage:
    def __init__(self, payload: bytes) -> None:
        self._payload = payload
        self.downloads = 0

    async def download(self, key: str) -> bytes:
        self.downloads += 1
        return self._payload


# bug b76da8d (3/6): the size limit was only checked after the whole object had been downloaded
# into memory. Law: a file whose recorded size exceeds the limit is refused without a download;
# a file that only turns out too large after download is refused without parsing; a limit of 0
# disables the check and a recorded size of 0 means "unknown".
# (The limit bounds the parsed Markdown too, see test_property_document_invariants.py; the one
# byte parsed here fits every limit drawn, so only the size of the file decides.)
@settings(max_examples=30, suppress_health_check=_FIXTURE_OK)
@given(limit=st.integers(0, 8), recorded=st.integers(0, 12), actual=st.integers(0, 12))
async def test_a_file_known_to_be_too_large_is_refused_without_downloading_it(
    sqlite_engine, limit: int, recorded: int, actual: int
) -> None:
    parser = _parser(ParsedDocument(markdown="#"))
    storage = _CountingStorage(b"x" * actual)
    async with _database(sqlite_engine) as sessions:
        asset = await _seed_asset(sessions, size=recorded)
        document = await _seed(sessions, file_asset_id=asset.id)
        with mock.patch.object(app_settings.document, "max_parse_bytes", limit):
            await _service(sessions, parser=parser, storage=storage).process_document(document.id)
        row = await _stored(sessions, document.id)

    known_too_large = bool(limit) and recorded > limit
    too_large = known_too_large or (bool(limit) and actual > limit)
    assert storage.downloads == int(not known_too_large)
    assert parser.calls == int(not too_large)
    failed = ("failed", "document.parse.too_large")
    assert (row.status, row.error_code) == (failed if too_large else ("ready", None))


_FUSE_SECONDS = 1.0  # a blocked conversion ends by itself, so a broken build fails, not hangs
_CONVERSION_TEXT = {"hang": "h" * 40, "ok": "k" * 40, "short": "s"}


class _GatedConversion:
    """Stands in for one MarkItDown conversion; the "hang" kind blocks until it is released."""

    def __init__(self, kind: str) -> None:
        self.text = _CONVERSION_TEXT[kind]
        self._blocks = kind == "hang"
        self.started = threading.Event()
        self.finished = threading.Event()
        self.release = threading.Event()

    def __call__(self) -> str:
        self.started.set()
        if self._blocks:
            self.release.wait(_FUSE_SECONDS)
        self.finished.set()
        return self.text


async def _parse_outcome(parser: Any, conversion: _GatedConversion) -> str:
    try:
        parsed = await parser.parse(conversion, filename="slow.pdf")
    except DocumentParserError as exc:
        return exc.code
    assert parsed.markdown == conversion.text
    return "parsed"


def _markitdown_from_the_factory(timeout: float) -> Any:
    """The parser as the application builds it for DOCUMENT__MARKITDOWN_TIMEOUT=timeout.

    The real factory and the real constructor run; only the markitdown library is replaced by a
    stand-in, so this needs no optional extra and can never be skipped. A conversion is a
    callable passed as the "file", as in _GatedConversion.
    """
    library = types.SimpleNamespace(MarkItDown=lambda **_: None)
    with ExitStack() as stack:
        stack.enter_context(mock.patch.dict(sys.modules, {"markitdown": library}))
        stack.enter_context(mock.patch.object(app_settings.document, "parser", "markitdown"))
        stack.enter_context(mock.patch.object(app_settings.document, "markitdown_timeout", timeout))
        parser = parsing.create_parser()
    parser._convert_sync = lambda data, content_type, filename: data()
    return parser


async def _eventually(condition: Callable[[], bool]) -> bool:
    with anyio.move_on_after(2 * _FUSE_SECONDS):
        while not condition():
            await anyio.sleep(0.005)
    return condition()


# bug b76da8d (4/6): a markitdown conversion had no time limit, so a pathological file kept its
# worker past the stale threshold.
# bug d9c75cc: the limit that was added never fired: the wait on the conversion thread could not
# be cancelled, so parse() returned only when the conversion did.
# bug d9c75cc: once the wait is abandoned at the timeout, nothing bounded the abandoned threads.
# Law, for any sequence of conversions and any cap, with the parser built by the real factory
# from the configured timeout: parse() gives up at that timeout while the conversion is still
# running; a running conversion holds one slot until it really ends; when every slot is held the
# next parse is refused (document.parse.busy) without starting; all slots come back in the end.
@settings(max_examples=12)
@given(
    cap=st.integers(1, 2),
    plan=st.lists(st.sampled_from(sorted(_CONVERSION_TEXT)), min_size=2, max_size=6),
)
async def test_parse_gives_up_at_the_timeout_and_running_conversions_stay_within_the_cap(
    cap: int, plan: list[str]
) -> None:
    hasty, patient = _markitdown_from_the_factory(0.01), _markitdown_from_the_factory(5)
    conversions: list[_GatedConversion] = []
    running = 0
    with _own_conversion_slots(cap) as slots:
        try:
            for kind in plan:
                conversions.append(conversion := _GatedConversion(kind))
                full = running == cap
                parser = hasty if kind == "hang" and not full else patient
                outcome = await _parse_outcome(parser, conversion)
                if full:
                    assert outcome == "document.parse.busy" and not conversion.started.is_set()
                elif kind == "hang":
                    assert outcome == "document.parse.timeout"
                    assert not conversion.finished.is_set()  # given up on, not waited for
                    # (a conversion the timeout beat to its thread never starts and holds nothing)
                    running += conversion.started.wait(_FUSE_SECONDS / 2)
                else:
                    expected = {"ok": "parsed", "short": "document.parse.empty_content"}
                    assert outcome == expected[kind]
                assert _free_slots(slots) == cap - running
        finally:
            for conversion in conversions:
                conversion.release.set()
        assert await _eventually(lambda: _free_slots(slots) == cap)


def _is_json_object(body: str) -> bool:
    with suppress(ValueError):
        return isinstance(json.loads(body.encode("utf-8")), dict)
    return False


_JSON_SCALARS = st.none() | st.booleans() | st.integers() | st.text(max_size=20)
_JSON_NOT_OBJECTS = st.recursive(
    _JSON_SCALARS, lambda inner: st.lists(inner, max_size=3), max_leaves=5
).map(json.dumps)


# bug b76da8d (5/6): TextIn answering 200 with something that is not a JSON object (a proxy's
# HTML page, a JSON array) escaped as a bare ValueError / AttributeError and lost the provider
# attribution. Law: every such body is a DocumentParserError `textin_invalid_response` that
# carries the first 200 characters of the body.
@settings(max_examples=80)
@given(body=st.text(max_size=300) | _JSON_NOT_OBJECTS)
async def test_textin_200_with_a_body_that_is_not_a_json_object_is_an_attributed_error(
    body: str,
) -> None:
    assume(not _is_json_object(body))
    parser = _textin(lambda request: httpx.Response(200, content=body.encode("utf-8")))
    try:
        with pytest.raises(DocumentParserError) as raised:
            await parser.parse(b"%PDF", filename="scan.pdf")
    finally:
        await parser.aclose()

    assert raised.value.code == "document.parse.textin_invalid_response"
    assert raised.value.details == {"body_prefix": body[:200], "filename": "scan.pdf"}


def _imported_modules(module: Any) -> Iterator[str]:
    for node in ast.walk(ast.parse(inspect.getsource(module))):
        if isinstance(node, ast.ImportFrom):
            yield node.module or ""
        elif isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)


# bug b76da8d (5/6, second half): the markitdown provider imported its exception class from the
# private module markitdown._exceptions, which a library upgrade is free to move.
# Law, over every import statement of every provider module: no module path has a private part.
def test_providers_import_from_public_modules_only() -> None:
    imports = [(m.__name__, name) for m in _provider_modules() for name in _imported_modules(m)]

    assert len(imports) > len(_provider_modules())  # the scan saw the import statements
    for provider, imported in imports:
        private = [p for p in imported.split(".") if p.startswith("_") and not p.endswith("__")]
        assert not private, f"{provider} imports {imported}"


@contextmanager
def _startup_reduced_to_the_parser_probe(required: bool) -> Iterator[None]:
    """main.lifespan with every other dependency's start and stop replaced by a no-op."""
    others = (
        "_migrate_schema",
        "_init_storage",
        "_init_llm",
        "shutdown_llm_client",
        "shutdown_storage_client",
        "shutdown_oauth_exchangers",
    )
    with ExitStack() as stack:
        for name in others:
            stack.enter_context(mock.patch.object(main_module, name, mock.AsyncMock()))
        stack.enter_context(mock.patch.object(app_settings.tracing, "enabled", False))
        stack.enter_context(mock.patch.object(app_settings.redis, "url", None))
        stack.enter_context(mock.patch.object(app_settings.document, "required", required))
        stack.enter_context(mock.patch.object(parsing, "_parser", None))
        yield


# bug b76da8d (6/6): a parser that cannot be built (missing extra, missing credentials) was only
# discovered by the first request. Law, for any construction failure and either value of
# DOCUMENT__REQUIRED: startup builds the parser exactly once; it aborts with that very error iff
# construction fails and the parser is required; otherwise it serves, with the built parser.
@settings(max_examples=20)
@given(
    required=st.booleans(),
    failure=st.none() | st.sampled_from([RuntimeError, ImportError, ValueError, OSError]),
)
async def test_startup_builds_the_parser_once_and_aborts_only_when_it_is_required(
    required: bool, failure: type[Exception] | None
) -> None:
    built = types.SimpleNamespace(name="probe")
    error = failure("cannot build the parser") if failure else None
    create = mock.Mock(side_effect=error, return_value=built)
    outcome: Any = "served"
    serving: Any = None
    with ExitStack() as stack:
        stack.enter_context(_startup_reduced_to_the_parser_probe(required))
        stack.enter_context(mock.patch.object(parsing, "create_parser", create))
        try:
            async with main_module.lifespan(main_module.app):
                serving = parsing._parser
        except Exception as exc:  # noqa: BLE001 - which error aborts startup is the property
            outcome = exc

    assert create.call_count == 1
    assert outcome is (error if error and required else "served")
    assert serving is (None if error else built)


# ════════════════════════════════════════════════════════════════════
# 4063c0e - ownership, input checks, leaks
# ════════════════════════════════════════════════════════════════════


# bug 4063c0e: the document routes had no ownership check: any logged-in user could read,
# reparse or delete any document by id, and listed everyone's documents.
# Law, for any requester, any other owner (another user, or the NULL owner of legacy rows) and
# any status, on every item route (read off the router; all of them in every example): someone
# else's document answers 404 and is left untouched; the requester's own document answers 404
# only once deleted; the listing shows the requester's live documents and nothing else.
@settings(max_examples=12, suppress_health_check=_FIXTURE_OK)
@given(
    requester=st.integers(1, 3),
    other=st.none() | st.integers(4, 6),
    status=st.sampled_from(STATUSES),
    deleted=st.booleans(),
)
async def test_a_document_is_reachable_only_by_its_owner(
    sqlite_engine, requester: int, other: int | None, status: str, deleted: bool
) -> None:
    parser = _parser()
    deleted_at = datetime.now(timezone.utc) if deleted else None
    async with _database(sqlite_engine) as sessions:
        asset = await _seed_asset(sessions, owner_id=requester)
        app = _app(_service(sessions, parser=parser), user_id=requester)
        async with _client(app) as client:
            for method, template in _item_routes():
                mine = await _seed(
                    sessions,
                    status,
                    owner_id=requester,
                    file_asset_id=asset.id,
                    deleted_at=deleted_at,
                )
                theirs = await _seed(sessions, status, owner_id=other, file_asset_id=asset.id)
                listed = (await client.get(f"{API}/documents")).json()["data"]["items"]
                assert [item["id"] for item in listed] == ([] if deleted else [mine.id])
                calls = parser.calls
                foreign = await client.request(method, template.format(document_id=theirs.id))
                assert foreign.status_code == 404, (method, template)
                assert (await _stored(sessions, theirs.id), parser.calls) == (theirs, calls)
                own = await client.request(method, template.format(document_id=mine.id))
                assert (own.status_code == 404) == deleted, (method, template, own.text)
                assert own.status_code < 500
                await _hide(sessions, mine.id)  # so the next route's listing starts clean


async def _hide(sessions: Sessions, document_id: int) -> None:
    gone = sa.update(DocumentModel).where(DocumentModel.id == document_id)
    async with sessions() as session:
        await session.execute(gone.values(deleted_at=datetime.now(timezone.utc)))
        await session.commit()


async def _create_outcome(client: httpx.AsyncClient, asset_id: int) -> tuple:
    response = await client.post(f"{API}/documents", json={"file_asset_id": asset_id})
    if response.status_code == 200:
        created = response.json()["data"]
        return ("created", created["owner_id"], created["file_asset_id"], created["status"])
    # Everything the refusal says, with the echo of the requested id blanked out.
    return _error_signature(response, {"asset_id": asset_id})


_ASSET_KINDS = [
    (status, ownership, soft_deleted)
    for status in sorted(_ASSET_STATUSES)
    for ownership in ("own", "foreign", "legacy")
    for soft_deleted in (False, True)
]


def _creation_expected(status: str, ownership: str, soft_deleted: bool) -> str:
    if ownership != "own" or status == "deleted" or soft_deleted:
        return "not found"
    return "created" if status == "active" else "not active"


async def _document_count(sessions: Sessions) -> int:
    async with sessions() as session:
        return await SQLAlchemyDocumentRepository(session).count()


async def _seed_asset_of_kind(sessions: Sessions, kind: tuple, owners: dict) -> int:
    status, ownership, soft_deleted = kind
    key = f"uploads/{status}-{ownership}-{soft_deleted}.txt"
    asset = await _seed_asset(sessions, owner_id=owners[ownership], status=status, key=key)
    if soft_deleted:
        gone = sa.update(FileAssetModel).where(FileAssetModel.id == asset.id)
        async with sessions() as session:
            await session.execute(gone.values(deleted_at=datetime.now(timezone.utc)))
            await session.commit()
    return asset.id


# bug 4063c0e: a document could be created from another user's file asset (its text then came
# back through /content), and from an asset whose upload was never completed.
# Law, through POST /documents as the requester, over every asset status x {own, someone else's,
# legacy NULL owner} x {live, soft-deleted} and for any two user ids: creation succeeds exactly
# for the requester's own live active asset; a foreign, deleted or missing asset gets one and
# the same 404 (nothing about a foreign asset leaks); an own asset that is not active is
# refused as such; a refusal creates nothing.
@settings(max_examples=5, suppress_health_check=_FIXTURE_OK)
@given(requester=st.integers(1, 10**6), stranger=st.integers(1, 10**6))
async def test_a_document_is_created_only_from_the_requesters_own_active_asset(
    sqlite_engine, requester: int, stranger: int
) -> None:
    assume(requester != stranger)
    owners = {"own": requester, "foreign": stranger, "legacy": None}
    async with _database(sqlite_engine) as sessions:
        app = _app(_service(sessions, parser=_parser()), user_id=requester)
        async with _client(app) as client:
            missing = await _create_outcome(client, 10**6)
            assert missing[0] == 404
            for kind in _ASSET_KINDS:
                asset_id = await _seed_asset_of_kind(sessions, kind, owners)
                before = await _document_count(sessions)
                outcome = await _create_outcome(client, asset_id)
                expected = _creation_expected(*kind)
                if expected == "created":
                    assert outcome == ("created", requester, asset_id, "pending"), kind
                elif expected == "not found":
                    assert outcome == missing, kind
                else:
                    assert outcome[0] == 422 and outcome[-1]["field"] == "file_asset_id", kind
                assert await _document_count(sessions) - before == int(expected == "created"), kind


def _builtin_errors() -> list[type[Exception]]:
    """Every builtin Exception class that can be raised with just a message."""
    found = set()
    for candidate in vars(builtins).values():
        if isinstance(candidate, type) and issubclass(candidate, Exception):
            with suppress(TypeError):  # e.g. UnicodeDecodeError takes five arguments
                candidate("probe")
                found.add(candidate)
    return sorted(found, key=lambda cls: cls.__name__)


class _FailingStorage:
    def __init__(self, error: Exception) -> None:
        self._error = error

    async def download(self, key: str) -> bytes:
        raise self._error


# bug 4063c0e: an unexpected failure was stored as error_message=str(exc) and served by the API,
# exposing storage endpoints, bucket paths and the like.
# Law, for every builtin exception type raised by the storage or the parser with any text: the
# document ends `failed` with the generic internal_error code, and the text of the exception
# appears in no response of any GET route (read off the router).
@settings(max_examples=20, suppress_health_check=_FIXTURE_OK)
@given(
    error_type=st.sampled_from(_builtin_errors()),
    culprit=st.sampled_from(["storage", "parser"]),
    secret=st.text(string.ascii_lowercase + string.digits, min_size=12, max_size=24),
)
async def test_an_unexpected_failure_never_shows_its_text_to_the_client(
    sqlite_engine, error_type: type[Exception], culprit: str, secret: str
) -> None:
    error = error_type(f"GET https://minio.internal:9000/private/{secret} refused")
    parser = _parser(error if culprit == "parser" else _PARSED)
    storage = _FailingStorage(error) if culprit == "storage" else None
    async with _database(sqlite_engine) as sessions:
        asset = await _seed_asset(sessions)
        document = await _seed(sessions, file_asset_id=asset.id)
        service = _service(sessions, parser=parser, storage=storage)
        await service.process_document(document.id)
        async with _client(_app(service, user_id=OWNER)) as client:
            answers = {
                template: await client.get(template.format(document_id=document.id))
                for method, template in _routes()
                if method == "GET"
            }

    served = answers[f"{API}/documents/{{document_id}}"].json()["data"]
    assert (served["status"], served["error_code"]) == ("failed", "document.parse.internal_error")
    assert len(answers) >= 3 and not [t for t, answer in answers.items() if secret in answer.text]


_ALMOST_STATUSES = [
    variant
    for status in STATUSES
    for variant in (status.upper(), f" {status}", f"{status} ", status[:-1])
]


def _accepted(engine: sa.Engine, statement: Any) -> bool:
    with engine.connect() as connection:
        try:
            connection.execute(statement)
            connection.commit()
        except IntegrityError:
            connection.rollback()
            return False
    return True


def _new_document(status: str) -> Any:
    now = datetime.now(timezone.utc)
    return sa.insert(DocumentModel).values(
        file_asset_id=1, status=status, extra_metadata={}, created_at=now, updated_at=now
    )


_SCHEMA_BUILDERS: dict[str, Callable[[sa.Connection], None]] = {
    "the Alembic revisions": _upgrade_to_head,  # what a deployment runs on
    "the ORM models": lambda connection: _documents_metadata().create_all(connection),
}


# bug 4063c0e: nothing but application code kept documents.status inside the state machine; any
# writer that bypassed the entity could store an arbitrary status.
# Law, for any text, in the schema built by the Alembic revisions and in the one built from the
# ORM models (the constraint was added to both): the database accepts the text as a status, on
# INSERT and on UPDATE, exactly when it is one of the entity's statuses.
def test_the_database_itself_refuses_every_status_outside_the_state_machine() -> None:
    with ExitStack() as stack:
        databases = {
            source: stack.enter_context(_sqlite_database(build))
            for source, build in _SCHEMA_BUILDERS.items()
        }
        for engine in databases.values():
            assert _accepted(engine, _new_document("pending"))  # the row the UPDATE targets

        @settings(max_examples=30)
        @given(
            status=st.sampled_from(STATUSES)
            | st.sampled_from(_ALMOST_STATUSES)
            | st.text(max_size=12)
        )
        def law(status: str) -> None:
            change = sa.update(DocumentModel).where(DocumentModel.id == 1).values(status=status)
            for source, engine in databases.items():
                accepted = [_accepted(engine, _new_document(status)), _accepted(engine, change)]
                assert accepted == [status in _DOCUMENT_STATUSES] * 2, (source, status)

        law()


# bug 4063c0e: listing documents loaded every Markdown body (unbounded) just to drop it.
# Law, for any filter and page, through the service: the SQL a listing sends never names
# content_md and nothing listed carries a body, while the content read still returns it.
@settings(max_examples=20, suppress_health_check=_FIXTURE_OK)
@given(
    status=st.none() | st.sampled_from(STATUSES),
    asset=st.none() | st.integers(1, 2),
    skip=st.integers(0, 3),
    limit=st.integers(1, 5),
)
async def test_listing_never_reads_a_markdown_body_from_the_database(
    sqlite_engine, status: str | None, asset: int | None, skip: int, limit: int
) -> None:
    async with _database(sqlite_engine) as sessions:
        seeded = {s: await _seed(sessions, s, content_md="# the body") for s in STATUSES}
        service = _service(sessions, parser=_Untouchable(), storage=_Untouchable())
        with _recorded_sql(sessions) as statements:
            listed, total = await service.list_documents(
                owner_id=OWNER, status=status, file_asset_id=asset, skip=skip, limit=limit
            )
            listing_sql = list(statements)
            content = await service.get_document_content(seeded["ready"].id, owner_id=OWNER)

    assert listing_sql and not [sql for sql in listing_sql if "content_md" in sql]
    assert len(listed) <= total and "the body" not in "".join(d.model_dump_json() for d in listed)
    assert content.markdown == "# the body"
    assert "content_md" in statements[-1]  # the column name this test looks for is the real one


# ════════════════════════════════════════════════════════════════════
# 5915e48 - security/behaviour fixes
# ════════════════════════════════════════════════════════════════════


async def _soft_delete(sessions: Sessions, document_id: int) -> Document:
    async with sessions() as session:
        repository = SQLAlchemyDocumentRepository(session)
        document = await repository.get_by_id(document_id)
        assert document is not None
        document.soft_delete()
        await repository.update(document)
        await session.commit()
    return await _stored(sessions, document_id)


# bug 5915e48: update() wrote the whole row back, deleted_at included, so a request that had read
# a document before a concurrent DELETE (a reparse, typically) brought the deleted row back.
# Law, for any document and anything the late request writes: a write based on a read older than
# the delete fails as "not found" and leaves the deleted row exactly as the delete left it.
# (The fix is in the repository, which is where this test enters; the same law through the
# service's reparse and delete, in every interleaving, is the model's [reparse-vs-delete].)
@settings(max_examples=20, suppress_health_check=_FIXTURE_OK)
@given(original=_documents(), late=_documents())
async def test_a_write_based_on_a_read_older_than_the_delete_cannot_undelete(
    sqlite_engine, original: Document, late: Document
) -> None:
    async with _database(sqlite_engine) as sessions:
        live = await _seed_document(sessions, **(_fields(original) | {"deleted_at": None}))
        async with sessions() as session:
            repository = SQLAlchemyDocumentRepository(session)
            read = await repository.get_by_id(live.id)  # request A reads the live document
            assert read is not None
            deleted = await _soft_delete(sessions, live.id)  # request B deletes it and commits
            with pytest.raises(DocumentNotFoundException):
                await repository.update(dataclasses.replace(late, id=read.id, deleted_at=None))
            await session.commit()
        row = await _stored(sessions, live.id)

    assert deleted.deleted_at is not None and row == deleted


# bug 5915e48: DELETE /documents/{id} answered {"deleted": true, "status": ...}: no id, unlike
# every other delete endpoint. Law, for a document of any status and id: DELETE answers exactly
# {"id": <that id>, "deleted": true}, the row is soft-deleted, and a second DELETE is a 404.
@settings(max_examples=25, suppress_health_check=_FIXTURE_OK)
@given(status=st.sampled_from(STATUSES), earlier=st.integers(0, 3))
async def test_delete_answers_with_the_id_it_deleted_and_nothing_else(
    sqlite_engine, status: str, earlier: int
) -> None:
    async with _database(sqlite_engine) as sessions:
        for _ in range(earlier + 1):
            document = await _seed(sessions, status)
        service = _service(sessions, parser=_Untouchable(), storage=_Untouchable())
        async with _client(_app(service, user_id=OWNER)) as client:
            first = await client.delete(f"{API}/documents/{document.id}")
            again = await client.delete(f"{API}/documents/{document.id}")
        row = await _stored(sessions, document.id)

    assert (first.status_code, first.json()["data"]) == (200, {"id": document.id, "deleted": True})
    assert again.status_code == 404 and row.deleted_at is not None
