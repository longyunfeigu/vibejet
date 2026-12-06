"""Implicit invariants of the document parsing module: proved or sampled.

Every test names one invariant and the strongest status it can honestly carry (a qualifier after
a semicolon says what the test does not establish, e.g. "not run against PostgreSQL here"):

- PROVED-EXHAUSTIVE: the real code runs on every element of a finite domain that is read from
  the code itself and is complete (the status set, the router, the provider package, ...).
- PROVED-MODEL: every interleaving of the real service + repository + unit of work on SQLite,
  under a deterministic scheduler and clock. Bounds are stated at each test.
- PROVED-STATIC: true by construction; the test pins the mechanism.
- TESTED: evidence, not proof. Either Hypothesis sampling, or "TESTED; exhaustive over ..."
  when every element of a domain is run but part of that domain is listed or bounded by hand
  in this file (worker outcomes, two claim ages, one argument set per method).
"""

from __future__ import annotations

import ast
import asyncio
import dataclasses
import functools
import importlib.util
import inspect
import io
import json
import pkgutil
import re
import sys
import threading
import zipfile
from collections.abc import Awaitable, Callable, Iterator
from contextlib import ExitStack, asynccontextmanager, contextmanager, suppress
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from functools import cached_property
from pathlib import Path
from typing import Any, TypeGuard
from unittest import mock

import httpx
import pytest
import sqlalchemy as sa
from fastapi import FastAPI
from fastapi.routing import APIRoute
from httpx import ASGITransport, AsyncClient
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from api.dependencies import get_current_user, get_document_service, get_storage_port
from api.routes.documents import router as documents_router
from application.dto import MAX_JSON_DEPTH, CreateDocumentDTO, DocumentDTO, RequestDTO, UserDTO
from application.ports.document_parser import (
    DocumentParserError,
    DocumentParserPort,
    ParsedDocument,
    UnavailableDocumentParser,
)
from application.services.document_service import DocumentApplicationService
from application.utils.storable import storable_json, storable_text
from core.config import DocumentSettings
from core.config import settings as app_settings
from core.exceptions import register_exception_handlers
from domain.document import (
    Document,
    DocumentAlreadyProcessingException,
    DocumentNotFoundException,
    DocumentNotReadyException,
    DocumentRepository,
)
from domain.document.entity import _DOCUMENT_STATUSES
from domain.file_asset import FileAsset
from infrastructure.external import parsing
from infrastructure.external.parsing import providers as provider_package
from infrastructure.external.parsing.providers import markitdown as markitdown_provider
from infrastructure.external.parsing.providers.textin import TextInParser
from infrastructure.models import Base, DocumentModel, FileAssetModel
from infrastructure.repositories.document_repository import SQLAlchemyDocumentRepository
from infrastructure.repositories.file_asset_repository import SQLAlchemyFileAssetRepository
from infrastructure.unit_of_work import SQLAlchemyUnitOfWork
from shared.codes import BusinessCode

BACKEND = Path(__file__).resolve().parents[1]
STATUSES = sorted(_DOCUMENT_STATUSES)
OWNER = 7
STRANGER = 8
API = "/api/v1"

requires_markitdown = pytest.mark.skipif(
    importlib.util.find_spec("markitdown") is None, reason="documents extra not installed"
)


def _stale_after() -> int:
    return app_settings.document.parsing_stale_seconds


def _documents_metadata() -> sa.MetaData:
    """Only the two tables the document module touches: a fresh database costs ~2 ms, not ~8."""
    metadata = sa.MetaData()
    for model in (DocumentModel, FileAssetModel):
        model.__table__.to_metadata(metadata)
    return metadata


class _Storage:
    """StoragePort stand-in: every object has the same bytes."""

    def __init__(self, payload: bytes = b"abc") -> None:
        self._payload = payload

    async def download(self, key: str) -> bytes:
        return self._payload


class _Untouchable:
    """Stands in for a collaborator the code under test must never reach."""

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"collaborator touched: .{name}")


def _service(
    sessions: async_sessionmaker[AsyncSession],
    *,
    parser: Any,
    storage: Any = None,
    uow_cls: type[SQLAlchemyUnitOfWork] = SQLAlchemyUnitOfWork,
) -> DocumentApplicationService:
    """The real service on the real unit of work and repositories (SQLite underneath)."""
    return DocumentApplicationService(
        uow_factory=lambda **kwargs: uow_cls(sessions, **kwargs),
        parser=parser,
        storage=storage or _Storage(),
    )


async def _seed_asset(sessions: async_sessionmaker[AsyncSession], **overrides: Any) -> FileAsset:
    fields: dict[str, Any] = {
        "owner_id": OWNER,
        "key": "uploads/report.txt",
        "original_filename": "report.txt",
        "content_type": "text/plain",
        "status": "active",
    }
    fields.update(overrides)
    async with sessions() as session:
        asset = await SQLAlchemyFileAssetRepository(session).create(FileAsset(**fields))
        await session.commit()
    return asset


async def _seed_document(sessions: async_sessionmaker[AsyncSession], **fields: Any) -> Document:
    fields.setdefault("owner_id", OWNER)
    fields.setdefault("file_asset_id", 1)
    async with sessions() as session:
        created = await SQLAlchemyDocumentRepository(session).create(Document(**fields))
        await session.commit()
    return created


async def _stored(sessions: async_sessionmaker[AsyncSession], document_id: int) -> Document:
    """The row as it is in the database right now, soft-deleted or not."""
    async with sessions() as session:
        row = await SQLAlchemyDocumentRepository(session).get_by_id(
            document_id, include_deleted=True
        )
    assert row is not None
    return row


# ════════════════════════════════════════════════════════════════════
# 1. One fact, several representations: they must agree
# ════════════════════════════════════════════════════════════════════


def _reflect_documents(connection: sa.Connection) -> dict[str, Any]:
    inspector = sa.inspect(connection)
    return {
        "columns": [
            (c["name"], str(c["type"]), c["nullable"], c["default"])
            for c in inspector.get_columns("documents")
        ],
        "indexes": sorted(
            (i["name"], tuple(i["column_names"]), bool(i["unique"]))
            for i in inspector.get_indexes("documents")
        ),
        "checks": sorted(c["sqltext"] for c in inspector.get_check_constraints("documents")),
        "primary_key": inspector.get_pk_constraint("documents"),
    }


def _upgrade_to_head(connection: sa.Connection) -> None:
    """Build the schema the way a deployment does: every Alembic revision, base to head."""
    config = Config(str(BACKEND / "alembic.ini"))
    config.set_main_option("script_location", str(BACKEND / "alembic"))
    revisions = reversed(list(ScriptDirectory.from_config(config).walk_revisions()))
    with Operations.context(MigrationContext.configure(connection)):
        for revision in revisions:
            revision.module.upgrade()


@contextmanager
def _sqlite_database(build: Callable[[sa.Connection], None]) -> Iterator[sa.Engine]:
    """An in-memory SQLite database whose schema was created by ``build``."""
    engine = sa.create_engine("sqlite://")
    try:
        with engine.begin() as connection:
            build(connection)
        yield engine
    finally:
        engine.dispose()


def _schema_built_by(build: Callable[[sa.Connection], None]) -> dict[str, Any]:
    with _sqlite_database(build) as engine, engine.connect() as connection:
        return _reflect_documents(connection)


def _schema_from_migrations() -> dict[str, Any]:
    return _schema_built_by(_upgrade_to_head)


def _schema_from_orm() -> dict[str, Any]:
    return _schema_built_by(Base.metadata.create_all)


# invariant [PROVED-EXHAUSTIVE]: the documents table built by the Alembic revisions equals the one
# built from the ORM model, for every column, index, check constraint and the primary key.
# Caveat: compared as SQLite DDL; column comments and Postgres-only type details are not reflected.
def test_documents_table_from_migrations_matches_orm_model() -> None:
    migrated, mapped = _schema_from_migrations(), _schema_from_orm()

    assert migrated == mapped
    assert {name for name, *_ in migrated["columns"]} == set(DocumentModel.__table__.c.keys())


def _statuses_in_check(sqltext: str) -> set[str]:
    return {node.value for node in ast.walk(ast.parse(_as_python(sqltext))) if _is_text(node)}


def _as_python(sqltext: str) -> str:
    # "status IN ('pending', 'parsing')" parses as a Python comparison once IN is lower-cased.
    return sqltext.replace(" IN ", " in ")


def _is_text(node: ast.AST) -> TypeGuard[ast.Constant]:
    return isinstance(node, ast.Constant) and isinstance(node.value, str)


# invariant [PROVED-EXHAUSTIVE]: the status set of the entity, the ORM CHECK constraint and the
# migrated CHECK constraint are the same set, and the column default is a member of it.
def test_status_set_agrees_between_entity_orm_and_migration() -> None:
    orm_checks = [
        str(constraint.sqltext)
        for constraint in DocumentModel.__table__.constraints
        if isinstance(constraint, sa.CheckConstraint)
    ]
    migrated_checks = _schema_from_migrations()["checks"]

    assert [_statuses_in_check(check) for check in orm_checks] == [_DOCUMENT_STATUSES]
    assert [_statuses_in_check(check) for check in migrated_checks] == [_DOCUMENT_STATUSES]
    assert DocumentModel.__table__.c.status.default.arg in _DOCUMENT_STATUSES
    assert Document(file_asset_id=1).status in _DOCUMENT_STATUSES
    assert max(map(len, _DOCUMENT_STATUSES)) <= DocumentModel.__table__.c.status.type.length


def _provider_modules() -> list[Any]:
    return [
        importlib.import_module(f"{provider_package.__name__}.{module.name}")
        for module in pkgutil.iter_modules(provider_package.__path__)
    ]


@functools.cache
def _provider_classes() -> dict[str, type]:
    """Every parser class shipped in the providers package, keyed by its ``name``."""
    found: dict[str, type] = {}
    for module in _provider_modules():
        for _, cls in inspect.getmembers(module, inspect.isclass):
            if cls.__module__ == module.__name__ and isinstance(getattr(cls, "name", None), str):
                found[cls.name] = cls
    return found


def _error_code_sources() -> list[Path]:
    service = BACKEND / "application" / "services" / "document_service.py"
    return [service, *(Path(module.__file__) for module in _provider_modules())]


def _code_arguments(tree: ast.AST) -> Iterator[ast.expr]:
    """The expression passed as the error code at every place one is produced."""
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        callee = getattr(node.func, "attr", getattr(node.func, "id", ""))
        keywords = {keyword.arg: keyword.value for keyword in node.keywords}
        if callee == "DocumentParserError":
            yield keywords["code"] if "code" in keywords else node.args[0]
        elif callee == "mark_failed":
            yield keywords["error_code"]


@functools.cache
def _literal_error_codes() -> frozenset[str]:
    codes: set[str] = set()
    for source in _error_code_sources():
        for argument in _code_arguments(ast.parse(source.read_text(encoding="utf-8"))):
            if isinstance(argument, ast.Constant):
                codes.add(argument.value)
            else:
                # The only non-literal allowed is the service passing a parser's own code through.
                assert ast.unparse(argument) == "exc.code", (source.name, ast.unparse(argument))
    return frozenset(codes)


# invariant [TESTED; exhaustive over every DocumentParserError(...) call in the provider package
# and every DocumentParserError(...) / mark_failed(...) call in document_service.py, found by
# parsing the sources; that the service is the only other place a code is produced is assumed
# here, not derived]: every error code that can be persisted is a literal
# "document.parse.<snake_case>" that fits documents.error_code, and every provider name fits
# documents.parser. (A longer value would be a truncation error at finalize time on a database
# that enforces VARCHAR lengths; SQLite does not, and PostgreSQL was not run.)
def test_every_error_code_and_parser_name_fits_its_column() -> None:
    codes = _literal_error_codes()
    code_width = DocumentModel.__table__.c.error_code.type.length
    parser_width = DocumentModel.__table__.c.parser.type.length

    assert len(codes) >= 10  # the scan found the call sites; an empty scan would prove nothing
    for code in codes:
        prefix, _, reason = code.rpartition(".")
        assert prefix == "document.parse" and reason.replace("_", "").isalpha(), code
        assert reason == reason.lower() and len(code) <= code_width, code
    assert _provider_classes()
    assert all(len(name) <= parser_width for name in _provider_classes())


# invariant [PROVED-STATIC]: the columns a document snapshots from its file asset (and the title
# a client may send) are at least as wide as their sources, so create_document cannot overflow.
def test_snapshot_columns_are_as_wide_as_their_sources() -> None:
    document, asset = DocumentModel.__table__.c, FileAssetModel.__table__.c
    (title_limit,) = (
        m.max_length
        for m in CreateDocumentDTO.model_fields["title"].metadata
        if hasattr(m, "max_length")
    )

    assert document.source_filename.type.length >= asset.original_filename.type.length
    assert document.content_type.type.length >= asset.content_type.type.length
    assert document.title.type.length >= max(title_limit, asset.original_filename.type.length)


@contextmanager
def _configured_parser(name: str) -> Iterator[None]:
    with ExitStack() as stack:
        for field, value in {
            "parser": name,
            "textin_app_id": "id",
            "textin_secret_code": "s",
        }.items():
            stack.enter_context(mock.patch.object(app_settings.document, field, value))
        yield


# invariant [PROVED-EXHAUSTIVE]: for every parser class in the providers package, the settings
# accept its name, the factory builds exactly that class, and the instance satisfies the port.
@requires_markitdown
def test_provider_package_settings_and_factory_agree() -> None:
    providers = _provider_classes()

    assert providers
    for name, cls in providers.items():
        DocumentSettings(parser=name, textin_app_id="id", textin_secret_code="s")
        with _configured_parser(name):
            built = parsing.create_parser()
        assert built.name == name and type(built) is cls
        assert isinstance(built, DocumentParserPort)


# invariant [TESTED]: the settings reject every parser name that no provider declares.
@settings(max_examples=30)
@given(name=st.text(max_size=20))
def test_settings_reject_unknown_parser_names(name: str) -> None:
    if name in _provider_classes():
        return
    with pytest.raises(ValueError):
        DocumentSettings(parser=name, textin_app_id="id", textin_secret_code="s")


# invariant [PROVED-STATIC]: with the shipped defaults every parser gives up before its claim can
# be declared stale, so an honest worker is never overtaken by stale recovery.
def test_default_parser_timeouts_are_below_the_stale_threshold() -> None:
    defaults = DocumentSettings()

    assert 0 < defaults.markitdown_timeout < defaults.parsing_stale_seconds
    assert 0 < defaults.textin_timeout < defaults.parsing_stale_seconds
    assert defaults.max_parse_bytes > 0


# invariant [TESTED; two values picked by hand]: the settings refuse values that defeat the claim
# protocol (a parser timeout that is not below the stale threshold; a negative stale threshold).
@pytest.mark.parametrize(
    "overrides",
    [
        {"markitdown_timeout": 900, "parsing_stale_seconds": 900},
        {"parsing_stale_seconds": -1},
    ],
    ids=["timeout-equals-stale-threshold", "negative-stale-threshold"],
)
def test_settings_refuse_values_that_defeat_the_claim(overrides: dict) -> None:
    with pytest.raises(ValueError):
        DocumentSettings(**overrides)


# invariant [TESTED]: the settings load exactly when the parser in use gives up before its claim
# can be declared stale: its timeout is below the threshold, or the threshold is 0 (stale
# recovery is off, so no claim is ever overtaken). The timeout of the parser that is not in use
# is not looked at: nobody waits on it.
@settings(max_examples=60)
@given(
    parser=st.sampled_from(["markitdown", "textin"]),
    markitdown_timeout=st.integers(1, 4),
    textin_timeout=st.integers(1, 4),
    stale_after=st.integers(-2, 5),
)
def test_settings_load_exactly_when_the_parser_in_use_gives_up_before_its_claim_goes_stale(
    parser: str, markitdown_timeout: int, textin_timeout: int, stale_after: int
) -> None:
    in_use = {"markitdown": markitdown_timeout, "textin": textin_timeout}[parser]
    try:
        DocumentSettings(
            parser=parser,
            textin_app_id="id",
            textin_secret_code="s",
            markitdown_timeout=markitdown_timeout,
            textin_timeout=textin_timeout,
            parsing_stale_seconds=stale_after,
        )
        loaded = True
    except ValueError:
        loaded = False

    assert loaded == (stale_after == 0 or in_use < stale_after)


# invariant [TESTED; one document, one claim as old as the clock allows]: with a stale threshold
# of 0 a reparse never takes over a claim, however old (what "0 = no stale recovery" promises).
async def test_a_stale_threshold_of_zero_never_recovers_a_claim(sqlite_engine) -> None:
    async with sqlite_engine(_documents_metadata()) as engine:
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        long_ago = datetime(2000, 1, 1, tzinfo=timezone.utc)
        seeded = await _seed_document(
            sessions, status="parsing", created_at=long_ago, updated_at=long_ago
        )
        claimed = await _stored(sessions, seeded.id)
        never_stale = mock.patch.object(app_settings.document, "parsing_stale_seconds", 0)
        with never_stale, pytest.raises(DocumentAlreadyProcessingException):
            await _service(sessions, parser=_Untouchable()).reset_for_reparse(
                claimed.id, owner_id=OWNER
            )

        assert await _stored(sessions, claimed.id) == claimed


# ════════════════════════════════════════════════════════════════════
# 2. The entity state machine
# ════════════════════════════════════════════════════════════════════

_ENTITY_CALLS: dict[str, Callable[[Document], Any]] = {
    "mark_ready": lambda d: d.mark_ready(content_md="# new", parser="p", metadata={"k": 1}),
    "mark_failed": lambda d: d.mark_failed(error_code="document.parse.x", error_message="why"),
    "reset_for_reparse": lambda d: d.reset_for_reparse(parsing_stale_after_seconds=_stale_after()),
    "soft_delete": lambda d: d.soft_delete(),
    "mark_deleted": lambda d: d.mark_deleted(),
    "restore": lambda d: d.restore(),
    "is_ready": lambda d: d.is_ready(),
    "is_deleted": lambda d: d.is_deleted(),
    "belongs_to": lambda d: d.belongs_to(OWNER),
}
_ENTITY_QUERIES = {"is_ready", "is_deleted", "belongs_to"}
_ENTITY_TARGET = {"mark_ready": "ready", "mark_failed": "failed", "reset_for_reparse": "pending"}


def _entity(status: str, *, claim_age: float) -> Document:
    now = datetime.now(timezone.utc)
    return Document(
        id=1,
        owner_id=OWNER,
        file_asset_id=1,
        status=status,
        content_md="# old" if status == "ready" else None,
        parser="old" if status in {"ready", "failed"} else None,
        metadata={"pages": 3} if status == "ready" else {},
        error_code="document.parse.old" if status == "failed" else None,
        error_message="old failure" if status == "failed" else None,
        created_at=now - timedelta(days=1),
        updated_at=now - timedelta(seconds=claim_age),
    )


def _check_entity_call(status: str, stale: bool, method: str) -> None:
    doc = _entity(status, claim_age=_stale_after() * (2 if stale else 0))
    before = dataclasses.replace(doc)
    refused = method == "reset_for_reparse" and status == "parsing" and not stale
    try:
        _ENTITY_CALLS[method](doc)
    except DocumentAlreadyProcessingException:
        assert refused and doc == before  # a refused transition leaves the entity untouched
        return
    assert not refused
    assert doc.status == _ENTITY_TARGET.get(method, status)
    if method in _ENTITY_QUERIES:
        assert doc == before
    if doc.status != status:
        assert doc.status != "parsing"  # the claim has no entity method; only the repository
    if method == "reset_for_reparse":
        assert (doc.content_md, doc.error_code, doc.error_message) == (None, None, None)
        assert (doc.parser, doc.metadata) == (None, {})
    if method == "mark_ready":
        assert (doc.content_md, doc.error_code, doc.error_message) == ("# new", None, None)


# invariant [TESTED; exhaustive over every status (read from the entity) x every public Document
# method (read off the class) x two claim ages (0 and twice the threshold), with one argument
# set per method listed by hand in _ENTITY_CALLS]: the result is a known status; no method
# enters `parsing`; queries do not mutate; a reparse is refused exactly for a fresh `parsing`
# and a refusal changes nothing.
# Note: mark_ready/mark_failed accept any source status. The entity does not enforce
# "only from parsing"; the repository's conditional UPDATE does (see sections 3 and 4).
def test_entity_transitions_over_every_status_and_method() -> None:
    public = {
        name
        for name, _ in inspect.getmembers(Document, inspect.isfunction)
        if not name.startswith("_")
    }
    assert public == set(_ENTITY_CALLS)  # a new method must be added to the table above

    for status in STATUSES:
        for stale in (False, True):
            for method in sorted(public):
                _check_entity_call(status, stale, method)


# ════════════════════════════════════════════════════════════════════
# 3. Sequential reachability: every reachable row x every service operation
# ════════════════════════════════════════════════════════════════════


class _WorkerKilled(BaseException):
    """The worker process dies mid-parse (not an Exception: nothing in the service catches it)."""


class _ScriptedParser:
    name = "scripted"

    def __init__(self) -> None:
        self.outcome: Any = None
        self.calls = 0

    async def parse(self, data: bytes, **_: Any) -> ParsedDocument:
        self.calls += 1
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return self.outcome


_WORKER_OUTCOMES: dict[str, tuple[Any, str]] = {
    # variant -> (what the parser does, status a pending document ends in)
    "parsed": (ParsedDocument(markdown="# parsed", metadata={"chars": 8}), "ready"),
    "parser_error": (DocumentParserError("document.parse.empty_content", "no text"), "failed"),
    "unexpected_error": (RuntimeError("boom"), "failed"),
    "too_large": (None, "failed"),
    "asset_missing": (None, "failed"),
    "worker_killed": (_WorkerKilled(), "parsing"),
}
_OWNER_CALLS = ("reset_for_reparse", "soft_delete", "get_document", "get_document_content")


@dataclasses.dataclass
class _Sequential:
    """One SQLite database, the real service on it, and the operations a row can undergo."""

    sessions: async_sessionmaker[AsyncSession]
    parser: _ScriptedParser = dataclasses.field(default_factory=_ScriptedParser)

    def __post_init__(self) -> None:
        self.service = _service(self.sessions, parser=self.parser)

    def operations(self) -> list[str]:
        workers = [f"process_document:{variant}" for variant in _WORKER_OUTCOMES]
        return [*workers, *_OWNER_CALLS, "list_documents", "stale_threshold_elapses"]

    async def clone(self, source_id: int) -> int:
        row = await _stored(self.sessions, source_id)
        return (await _seed_document(self.sessions, **_fields(row))).id

    async def _execute(self, statement: sa.Update) -> None:
        async with self.sessions() as session:
            await session.execute(statement)
            await session.commit()

    async def _hide_asset(self, hidden: bool) -> None:
        deleted_at = datetime.now(timezone.utc) if hidden else None
        await self._execute(sa.update(FileAssetModel).values(deleted_at=deleted_at))

    async def apply(self, operation: str, document_id: int) -> str:
        """Run one operation; the label is "ok" or the name of the exception it raised."""
        name, _, variant = operation.partition(":")
        try:
            await getattr(self, f"_{name}")(document_id, variant)
        except (DocumentNotFoundException, DocumentAlreadyProcessingException) as exc:
            return type(exc).__name__
        except (DocumentNotReadyException, _WorkerKilled) as exc:
            return type(exc).__name__
        return "ok"

    async def _process_document(self, document_id: int, variant: str) -> None:
        self.parser.outcome = _WORKER_OUTCOMES[variant][0]
        limit = 1 if variant == "too_large" else app_settings.document.max_parse_bytes
        await self._hide_asset(variant == "asset_missing")
        try:
            with mock.patch.object(app_settings.document, "max_parse_bytes", limit):
                await self.service.process_document(document_id)
        finally:
            await self._hide_asset(False)

    async def _reset_for_reparse(self, document_id: int, _: str) -> None:
        await self.service.reset_for_reparse(document_id, owner_id=OWNER)

    async def _soft_delete(self, document_id: int, _: str) -> None:
        await self.service.soft_delete(document_id, owner_id=OWNER)

    async def _get_document(self, document_id: int, _: str) -> None:
        await self.service.get_document(document_id, owner_id=OWNER)

    async def _get_document_content(self, document_id: int, _: str) -> None:
        await self.service.get_document_content(document_id, owner_id=OWNER)

    async def _list_documents(self, document_id: int, _: str) -> None:
        await self.service.list_documents(owner_id=OWNER, limit=1000)

    async def _stale_threshold_elapses(self, document_id: int, _: str) -> None:
        aged = (await _stored(self.sessions, document_id)).updated_at - timedelta(
            seconds=_stale_after() + 60
        )
        await self._execute(
            sa.update(DocumentModel).where(DocumentModel.id == document_id).values(updated_at=aged)
        )


def _fields(row: Document) -> dict[str, Any]:
    return {f.name: getattr(row, f.name) for f in dataclasses.fields(row) if f.name != "id"}


def _phase(row: Document) -> str:
    """Where the row is in its lifecycle: a status, "parsing-stale", or "deleted"."""
    if row.deleted_at is not None:
        return "deleted"
    age = (datetime.now(timezone.utc) - row.updated_at).total_seconds()
    return "parsing-stale" if row.status == "parsing" and age > _stale_after() else row.status


def _shape(row: Document) -> tuple:
    present = [getattr(row, f) is not None for f in ("content_md", "error_code", "error_message")]
    return (_phase(row), row.status, *present, row.parser is not None)


def _check_shape(row: Document) -> None:
    artifacts = (bool(row.content_md), row.error_code is not None, row.error_message is not None)
    expected = {"ready": (True, False, False), "failed": (False, True, True)}
    assert row.status in _DOCUMENT_STATUSES
    assert artifacts == expected.get(row.status, (False, False, False)), row
    if row.status in expected:
        assert row.parser is not None
    else:  # waiting for a round or inside one: nothing an earlier round produced is left
        assert (row.parser, row.metadata) == (None, {}), row


def _expected_phase(phase: str, operation: str) -> str:
    """The specification: what each operation does to a row in each phase."""
    name, _, variant = operation.partition(":")
    if phase == "deleted":
        return "deleted"
    if name == "process_document":
        return _WORKER_OUTCOMES[variant][1] if phase == "pending" else phase
    if name == "reset_for_reparse":
        return phase if phase == "parsing" else "pending"
    if name == "stale_threshold_elapses":
        return "parsing-stale" if phase == "parsing" else phase
    return "deleted" if name == "soft_delete" else phase


def _expected_label(phase: str, operation: str) -> str:
    name, _, variant = operation.partition(":")
    if name in _OWNER_CALLS and phase == "deleted":
        return "DocumentNotFoundException"
    if name == "reset_for_reparse" and phase == "parsing":
        return "DocumentAlreadyProcessingException"
    if name == "get_document_content" and phase != "ready":
        return "DocumentNotReadyException"
    killed = name == "process_document" and variant == "worker_killed" and phase == "pending"
    return "_WorkerKilled" if killed else "ok"


async def _check_step(world: _Sequential, source_id: int, operation: str) -> int:
    """Apply one operation to a copy of a reached row and check it against the specification."""
    before = await _stored(world.sessions, source_id)
    target_id = await world.clone(source_id)
    calls = world.parser.calls
    label = await world.apply(operation, target_id)
    after = await _stored(world.sessions, target_id)

    _check_shape(after)
    assert _phase(after) == _expected_phase(_phase(before), operation), (operation, before)
    assert label == _expected_label(_phase(before), operation), (operation, before)
    claimed = operation.startswith("process_document") and _phase(before) == "pending"
    reaches_parser = claimed and operation.split(":")[1] not in {"too_large", "asset_missing"}
    assert world.parser.calls - calls == int(reaches_parser)
    if _phase(before) == "deleted" and operation != "stale_threshold_elapses":
        assert _fields(after) == _fields(before)  # a deleted row is never written again
    return target_id


# invariant [TESTED; exhaustive over every reachable row shape x every public service operation
# (read off the class) x the six worker outcomes listed by hand in _WORKER_OUTCOMES]: closure of
# the reachable rows (breadth-first to a fixpoint, real service + SQLite):
#   - the transition relation is exactly the documented machine (_expected_phase);
#   - every reachable row is well-formed: ready has a body and no error, failed has an error
#     and no body, pending/parsing have neither, and no parser name or metadata either;
#   - ready/failed/parsing are untouched by duplicate workers; `deleted` absorbs everything;
#   - every status of the entity is reachable and nothing else is.
# Bounds: sequential operations on one row; rows are identified by _shape (phase, status and
# which artifacts are present), with one representative row explored per shape.
async def test_reachable_rows_are_closed_under_every_service_operation(sqlite_engine) -> None:
    public = {
        name
        for name, _ in inspect.getmembers(DocumentApplicationService, inspect.iscoroutinefunction)
        if not name.startswith("_")
    }
    async with sqlite_engine(_documents_metadata()) as engine:
        world = _Sequential(async_sessionmaker(engine, expire_on_commit=False))
        exercised = {operation.partition(":")[0] for operation in world.operations()}
        assert public | {"stale_threshold_elapses"} == exercised | {"create_document"}

        asset = await _seed_asset(world.sessions)
        created = await world.service.create_document(
            CreateDocumentDTO(file_asset_id=asset.id), owner_id=OWNER
        )
        reached = {_shape(await _stored(world.sessions, created.id)): created.id}
        frontier = [created.id]
        while frontier:
            source_id = frontier.pop()
            for operation in world.operations():
                target_id = await _check_step(world, source_id, operation)
                shape = _shape(await _stored(world.sessions, target_id))
                if shape not in reached:
                    reached[shape] = target_id
                    frontier.append(target_id)

    assert {shape[1] for shape in reached} == _DOCUMENT_STATUSES
    assert {shape[0] for shape in reached} == _DOCUMENT_STATUSES | {"parsing-stale", "deleted"}


# ════════════════════════════════════════════════════════════════════
# 4. Concurrency: every interleaving of the real code
# ════════════════════════════════════════════════════════════════════
#
# Actors are the HTTP-visible operations, written as the routes run them
# (api/routes/documents.py): a queued background worker (`process_document`, lines 48 and 116),
# a reparse request (`reset_for_reparse`, then its own worker, lines 115-116), a delete request
# (line 130), and the wall clock passing the stale threshold.
#
# A yield point sits before every DocumentRepository call, which is where the real code awaits
# the database. Between two yield points an actor runs alone, so each SQL statement is atomic and
# a unit of work becomes visible to others as a whole: the behaviours of single-row statements
# under READ COMMITTED. The explorer runs every schedule from scratch, depth first.

_ACTOR: ContextVar[str] = ContextVar("document_model_actor", default="")
_READS = frozenset({"get_by_id", "list", "count"})
Step = tuple[list[str], str]  # (actors that could run, actor that ran)
Chooser = Callable[[int, list[str]], str]


class _LogicalClock:
    """A wall clock that never repeats: every reading is one microsecond after the previous."""

    def __init__(self) -> None:
        self._now = datetime(2026, 1, 1, tzinfo=timezone.utc)

    def utcnow(self) -> datetime:
        self._now += timedelta(microseconds=1)
        return self._now

    def now(self, tz: Any = None) -> datetime:  # stands in for datetime.now(tz)
        return self.utcnow()

    def advance(self, seconds: float) -> None:
        self._now += timedelta(seconds=seconds)

    @contextmanager
    def installed(self) -> Iterator[None]:
        with ExitStack() as stack:
            for target, replacement in {
                "infrastructure.repositories.document_repository.datetime": self,
                "domain.common.entity.utcnow": self.utcnow,
                "domain.document.entity.utcnow": self.utcnow,
            }.items():
                stack.enter_context(mock.patch(target, replacement))
            yield


class _Scheduler:
    """Runs actors one at a time; an actor only gives way at a checkpoint."""

    def __init__(self) -> None:
        self._parked: dict[str, asyncio.Future[None]] = {}
        self._finished: set[str] = set()
        self._progress = asyncio.Event()
        self.errors: dict[str, Exception] = {}

    async def checkpoint(self) -> None:
        actor = _ACTOR.get()
        assert actor, "only actors are scheduled; setup and observation use the plain repository"
        gate = asyncio.get_running_loop().create_future()
        self._parked[actor] = gate
        self._progress.set()
        await gate

    async def _play(self, actor: str, body: Callable[[], Awaitable[None]]) -> None:
        _ACTOR.set(actor)
        try:
            await body()
        except Exception as exc:  # noqa: BLE001 - reported by the test, with the schedule
            self.errors[actor] = exc
        finally:
            self._finished.add(actor)
            self._progress.set()

    async def _settled(self, actor: str) -> None:
        while actor not in self._parked and actor not in self._finished:
            self._progress.clear()
            await self._progress.wait()

    async def run(
        self,
        actors: dict[str, Callable[[], Awaitable[None]]],
        choose: Chooser,
        after_step: Callable[[], Awaitable[None]],
        steps: list[Step],
    ) -> None:
        """Run the actors to completion, recording each scheduling decision in ``steps``."""
        tasks = []
        for actor, body in actors.items():
            tasks.append(asyncio.create_task(self._play(actor, body)))
            await self._settled(actor)
        while self._parked:
            enabled = sorted(self._parked)
            chosen = choose(len(steps), enabled)
            steps.append((enabled, chosen))
            self._parked.pop(chosen).set_result(None)
            await self._settled(chosen)
            await after_step()
        await asyncio.gather(*tasks)


@dataclasses.dataclass
class _Run:
    """What one schedule did to one document."""

    steps: list[Step] = dataclasses.field(default_factory=list)
    claims: list[str] = dataclasses.field(default_factory=list)  # actors that won the claim
    stored: list[str] = dataclasses.field(default_factory=list)  # actors whose result landed
    parses: list[str] = dataclasses.field(default_factory=list)  # parser invocations
    working: set[str] = dataclasses.field(default_factory=set)  # parsing, result not yet stored
    most_working: int = 0
    deleted: bool = False
    claims_when_deleted: int = 0

    @property
    def schedule(self) -> list[str]:
        return [chosen for _, chosen in self.steps]

    def note(self, operation: str, result: Any) -> None:
        # A claim is whatever moves the live row into `parsing`, and a stored result is whatever
        # a worker writes once its parser has run, however either of them is implemented.
        actor = _ACTOR.get()
        written = result.status if operation == "update" and result.deleted_at is None else None
        if written == "parsing" or (operation == "try_mark_parsing" and result is not None):
            self.claims.append(actor)
        by_update = written in {"ready", "failed"} and actor in self.working
        if by_update or (operation == "update_if_claimed" and result):
            self.stored.append(actor)


def _artifact(actor: str) -> str:
    return f"result of {actor}"


class _ModelParser:
    """Actors with an odd number fail, the others succeed; each leaves a recognisable artifact."""

    name = "model"

    def __init__(self, run: _Run) -> None:
        self._run = run

    async def parse(self, data: bytes, **_: Any) -> ParsedDocument:
        actor = _ACTOR.get()
        self._run.parses.append(actor)
        self._run.working.add(actor)
        self._run.most_working = max(self._run.most_working, len(self._run.working))
        if int(actor[1:]) % 2:
            raise DocumentParserError(code="document.parse.model", message=_artifact(actor))
        return ParsedDocument(markdown=_artifact(actor))


def _instrumented_repository(scheduler: _Scheduler, run: _Run) -> type:
    """The real repository with a yield point before, and a monitor after, every operation."""

    def instrument(name: str) -> Callable[..., Awaitable[Any]]:
        real = getattr(SQLAlchemyDocumentRepository, name)

        async def operation(self: Any, *args: Any, **kwargs: Any) -> Any:
            # Model assumption, checked: a unit of work never yields after its first write, so
            # nothing uncommitted is visible to another actor on the shared SQLite connection.
            assert not self.wrote, f"{name} after a write in the same unit of work"
            await scheduler.checkpoint()
            self.depth += 1
            try:
                result = await real(self, *args, **kwargs)
            finally:
                self.depth -= 1
            self.wrote = name not in _READS
            if not self.depth:
                # Only the operation the service asked for is monitored. One that the
                # repository builds from others still yields at each of them.
                run.note(name, result)
            return result

        return operation

    members: dict[str, Any] = {"wrote": False, "depth": 0}
    members |= {name: instrument(name) for name in DocumentRepository.__abstractmethods__}
    return type("InstrumentedRepository", (SQLAlchemyDocumentRepository,), members)


class _ModelUnitOfWork(SQLAlchemyUnitOfWork):
    repository_cls: type

    @cached_property
    def document_repository(self) -> DocumentRepository:
        return self.repository_cls(self._require_session())


@dataclasses.dataclass
class _Model:
    """A SQLite database under the logical clock; runs one schedule per fresh document."""

    sessions: async_sessionmaker[AsyncSession]
    clock: _LogicalClock
    asset_id: int

    async def play(self, initial: str, cast: str, choose: Chooser) -> _Run:
        run, scheduler = _Run(), _Scheduler()
        uow_cls = type(
            "RunUnitOfWork",
            (_ModelUnitOfWork,),
            {"repository_cls": _instrumented_repository(scheduler, run)},
        )
        service = _service(self.sessions, parser=_ModelParser(run), uow_cls=uow_cls)
        now = self.clock.utcnow()
        document = await _seed_document(
            self.sessions,
            file_asset_id=self.asset_id,
            status=initial,
            content_md="initial result" if initial == "ready" else None,
            parser="model" if initial == "ready" else None,
            created_at=now,
            updated_at=now,
        )

        async def after_step() -> None:
            _check_safety(run, await _stored(self.sessions, document.id))

        actors = self._actors(cast, service, document.id, scheduler, run)
        await scheduler.run(actors, choose, after_step, run.steps)
        assert not scheduler.errors, (run.schedule, scheduler.errors)
        _check_quiescent(run, await _stored(self.sessions, document.id))
        return run

    def _actors(
        self,
        cast: str,
        service: DocumentApplicationService,
        document_id: int,
        scheduler: _Scheduler,
        run: _Run,
    ) -> dict[str, Callable[[], Awaitable[None]]]:
        async def worker() -> None:
            try:
                await service.process_document(document_id)
            finally:
                run.working.discard(_ACTOR.get())

        async def reparse() -> None:
            try:
                await service.reset_for_reparse(document_id, owner_id=OWNER)
            except (DocumentAlreadyProcessingException, DocumentNotFoundException):
                return  # 400 / 404: the route schedules no worker
            await worker()

        async def delete() -> None:
            with suppress(DocumentNotFoundException):
                await service.soft_delete(document_id, owner_id=OWNER)

        async def time_passes() -> None:
            await scheduler.checkpoint()
            self.clock.advance(_stale_after() + 1)

        roles = {"W": worker, "R": reparse, "D": delete, "T": time_passes}
        return {f"{letter}{index}": roles[letter] for index, letter in enumerate(cast)}


def _check_safety(run: _Run, row: Document) -> None:
    """Holds after every step of every schedule."""
    assert row.status in _DOCUMENT_STATUSES
    assert len(set(run.stored)) == len(run.stored) <= len(run.claims)
    # Soft delete is final: once a schedule has seen the row deleted, it stays deleted.
    assert row.deleted_at is not None or not run.deleted, run.schedule
    if row.deleted_at is not None:
        # ... and nobody claims (parses, bills for) a document after it was deleted.
        run.claims_when_deleted = run.claims_when_deleted if run.deleted else len(run.claims)
        run.deleted = True
        assert len(run.claims) == run.claims_when_deleted, run.schedule
        return
    # Only the holder of the latest claim can have produced what is stored.
    latest = _artifact(run.claims[-1]) if run.claims else "initial result"
    expected = {"ready": (latest, None), "failed": (None, latest)}
    assert (row.content_md, row.error_message) == expected.get(row.status, (None, None)), (
        run.schedule,
        row,
    )


def _check_quiescent(run: _Run, row: Document) -> None:
    """Holds once every actor has finished."""
    assert run.parses == run.claims, run.schedule  # one parse per claim, none without
    assert not run.working
    if row.deleted_at is None:
        # Nobody is left waiting: the document reached a terminal state, written by the
        # worker that claimed it last.
        assert row.status in {"ready", "failed"}, (run.schedule, row)
        assert run.stored and run.stored[-1] == run.claims[-1], run.schedule


def _replay(prefix: list[str]) -> Chooser:
    """Follow a recorded prefix, then always pick the first enabled actor."""
    return lambda step, enabled: prefix[step] if step < len(prefix) else enabled[0]


async def _every_schedule(model: _Model, initial: str, cast: str) -> list[_Run]:
    """Depth-first over all schedules; each complete schedule runs exactly once."""
    runs: list[_Run] = []
    prefixes: list[list[str]] = [[]]
    while prefixes:
        prefix = prefixes.pop()
        run = await model.play(initial, cast, _replay(prefix))
        runs.append(run)
        for depth in range(len(prefix), len(run.steps)):
            enabled, chosen = run.steps[depth]
            prefixes.extend(run.schedule[:depth] + [o] for o in enabled if o > chosen)
    return runs


@asynccontextmanager
async def _model(sqlite_engine: Any) -> Any:
    clock = _LogicalClock()
    async with sqlite_engine(_documents_metadata()) as engine:
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        asset = await _seed_asset(sessions)
        with clock.installed():
            yield _Model(sessions, clock, asset.id)


# bug a6bafb6: process_document read the status and wrote `parsing` in two steps, so two
# scheduled workers could both pass the check and both parse (and both bill TextIn).
# invariant [PROVED-MODEL]: for 2 and 3 workers queued on one pending document, under every
# interleaving, exactly one wins the claim, the parser runs exactly once, and never twice at once.
# Bounds: <= 3 workers, one document, yield points at repository calls.
@pytest.mark.parametrize("workers", [2, 3])
async def test_model_queued_duplicate_workers_parse_exactly_once(sqlite_engine, workers) -> None:
    async with _model(sqlite_engine) as model:
        runs = await _every_schedule(model, "pending", "W" * workers)

    assert len(runs) > workers  # the schedules really differ
    for run in runs:
        assert len(run.parses) == 1 and run.most_working == 1, run.schedule


_SAFE_CASTS = {
    # id: (initial status, cast, whether at most one worker may ever be parsing,
    #      whether some schedule turns the result of a claim holder away)
    "worker-vs-delete": ("pending", "WD", True, True),
    "reparse-vs-delete": ("ready", "RD", True, True),
    "reparse-vs-worker": ("pending", "WR", True, False),
    "two-reparses": ("ready", "RR", True, False),
    # not exclusive by design: the zombie and the worker of the recovered round overlap
    "stale-recovery-vs-zombie": ("pending", "WTR", False, True),
}


# invariant [PROVED-MODEL]: under every interleaving of each cast below (checked after every
# step, see _check_safety and _check_quiescent):
#   - the stored result always belongs to the holder of the latest claim: a worker that lost its
#     claim to stale recovery never overwrites the newer round (b76da8d);
#   - soft delete is final: no late write un-deletes the row (5915e48), and a deleted document
#     is never claimed afterwards;
#   - every claim parses once and stores at most once; when all actors are done the document is
#     ready or failed (or deleted), never left pending or parsing;
#   - only a delete or a stale recovery takes a claim away: in the casts without either, at most
#     one worker is parsing at any time and every claim stores its result.
# Bounds: the casts listed (<= 3 actors, one document); yield points at repository calls; the
# parser always returns (worker crashes are covered sequentially in section 3).
@pytest.mark.parametrize(
    "initial, cast, exclusive, overtaken", _SAFE_CASTS.values(), ids=_SAFE_CASTS.keys()
)
async def test_model_results_and_deletes_survive_every_interleaving(
    sqlite_engine, initial: str, cast: str, exclusive: bool, overtaken: bool
) -> None:
    async with _model(sqlite_engine) as model:
        runs = await _every_schedule(model, initial, cast)

    assert len(runs) >= 6
    # Where a claim can be taken away, some schedule did turn a claim holder's result away (the
    # checks are not vacuous); where it cannot, no schedule did.
    assert any(set(run.claims) - set(run.stored) for run in runs) == overtaken
    assert not exclusive or all(run.most_working <= 1 for run in runs)


# invariant [TESTED]: the same safety and quiescence checks on a larger cast (worker, two
# reparse requests, a delete and the clock), for sampled schedules beyond the exhaustive bound.
@settings(max_examples=15, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(picks=st.lists(st.integers(0, 4), max_size=24))
async def test_sampled_schedules_of_a_larger_cast_stay_safe(sqlite_engine, picks) -> None:
    def choose(step: int, enabled: list[str]) -> str:
        return enabled[picks[step] % len(enabled)] if step < len(picks) else enabled[0]

    async with _model(sqlite_engine) as model:
        await model.play("pending", "WRRDT", choose)


# invariant [PROVED-MODEL; on SQLite, not run against PostgreSQL here]: without stale recovery,
# at most one worker parses a document at a time (the promise of a6bafb6: no double parse, no
# double TextIn bill), also when the claim lands between a reparse request's read and its write.
# The request's write is conditional on the row still being what it read, so it does not land;
# the request reads again, finds the fresh claim and is refused.
# Bounds: one queued worker and one reparse request on one pending document; yield points at
# repository calls.
async def test_model_a_reparse_never_takes_over_a_claim_made_while_it_decides(
    sqlite_engine,
) -> None:
    async with _model(sqlite_engine) as model:
        runs = await _every_schedule(model, "pending", "WR")

    doubled = sorted((run.schedule for run in runs if run.most_working > 1), key=len)
    assert not doubled, f"{len(doubled)}/{len(runs)} schedules, shortest first: {doubled[:1]}"
    # Not vacuous: the explorer did put the claim between the request's read and its write. There
    # the claim stands and its result is stored; the request is refused, or, when the worker
    # finished before the request looked again, starts the next round after it.
    raced = [run for run in runs if run.schedule[:3] == ["R1", "W0", "R1"]]
    assert all(run.claims[0] == "W0" == run.stored[0] for run in raced)
    assert {tuple(run.claims) for run in raced} == {("W0",), ("W0", "R1")}


# ════════════════════════════════════════════════════════════════════
# 5. The HTTP surface: authentication, ownership, robustness
# ════════════════════════════════════════════════════════════════════


def _app(service: Any, *, user_id: int | None) -> FastAPI:
    """The documents router as main.py mounts it; ``user_id=None`` keeps the real auth gate."""
    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(documents_router, prefix=API)
    app.dependency_overrides[get_document_service] = lambda: service
    if user_id is not None:
        app.dependency_overrides[get_current_user] = lambda: UserDTO(
            id=user_id, username=f"user{user_id}", email=f"user{user_id}@example.com"
        )
    return app


def _client(app: FastAPI) -> AsyncClient:
    # raise_app_exceptions=False: an unhandled error is observed as the 500 a real client gets.
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    return AsyncClient(transport=transport, base_url="http://test")


def _routes() -> list[tuple[str, str]]:
    """(method, path template) of every documents route, read off the router main.py mounts."""
    assert all(isinstance(route, APIRoute) for route in documents_router.routes)
    return sorted(
        (method, API + route.path) for route in documents_router.routes for method in route.methods
    )


def _item_routes() -> list[tuple[str, str]]:
    collection = [(method, path) for method, path in _routes() if "{" not in path]
    # A route that is neither of these nor /documents/{document_id}... must be classified here.
    assert collection == [("GET", f"{API}/documents"), ("POST", f"{API}/documents")]
    items = [(method, path) for method, path in _routes() if "{document_id}" in path]
    assert len(items) + len(collection) == len(_routes())
    return items


def _error_signature(response: httpx.Response, echoed: dict[str, int]) -> tuple:
    """Everything a client can see of an error, minus what only echoes the request."""
    body = response.json()
    error = dict(body["error"], request_id=None, timestamp=None)
    error["details"] = error["details"] == echoed or error["details"]
    return (response.status_code, body["code"], body["message"], body["data"], error)


# invariant [PROVED-EXHAUSTIVE]: every documents route (read off the router) answers 401 without
# credentials, before the service is touched.
async def test_every_document_route_requires_authentication() -> None:
    app = _app(_Untouchable(), user_id=None)

    assert len(_routes()) >= 6
    async with _client(app) as client:
        for method, template in _routes():
            response = await client.request(method, template.format(document_id=1))
            assert response.status_code == 401, (method, template)
            assert response.json()["code"] == BusinessCode.UNAUTHORIZED


async def _seed_every_kind_of_document(
    sessions: async_sessionmaker[AsyncSession], owner_id: int | None
) -> list[Document]:
    now = datetime.now(timezone.utc)
    return [
        await _seed_document(
            sessions,
            owner_id=owner_id,
            status=status,
            content_md="# body" if status == "ready" else None,
            deleted_at=deleted_at,
            created_at=now,
            updated_at=now,
        )
        for status in STATUSES
        for deleted_at in (None, now)
    ]


# bug 4063c0e: document routes acted on any user's documents.
# invariant [TESTED; exhaustive over every item route (read off the router) x every status x
# {live, soft-deleted} x {another user's, legacy NULL-owner} document, for one fixed pair of
# users (arbitrary users are sampled in test_property_document_bugs.py)]: the answer is the same
# 404 a never-existing id gets (status, code, message and error type all equal, so existence is
# not disclosed), and the row is untouched. Real service and SQL repository underneath.
async def test_foreign_documents_look_exactly_like_missing_ones_on_every_route(
    sqlite_engine,
) -> None:
    async with sqlite_engine(_documents_metadata()) as engine:
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        service = _service(sessions, parser=_Untouchable(), storage=_Untouchable())
        owned = await _seed_every_kind_of_document(sessions, OWNER)
        foreign = owned + await _seed_every_kind_of_document(sessions, None)
        app = _app(service, user_id=STRANGER)

        async with _client(app) as client:
            for method, template in _item_routes():
                missing = await client.request(method, template.format(document_id=10**6))
                assert missing.status_code == 404
                assert missing.json()["code"] == BusinessCode.DOCUMENT_NOT_FOUND
                for document in foreign:
                    before = await _stored(sessions, document.id)
                    answer = await client.request(method, template.format(document_id=document.id))
                    assert answer.status_code == 404, (method, before)
                    seen = _error_signature(answer, {"document_id": document.id})
                    never_existed = _error_signature(missing, {"document_id": 10**6})
                    assert seen == never_existed, (method, before)
                    assert await _stored(sessions, document.id) == before
            listing = (await client.get(f"{API}/documents", params={"size": 100})).json()["data"]
            assert (listing["items"], listing["total"]) == ([], 0)

        # Not vacuous: through the same routes the owner does reach the live documents.
        async with _client(_app(service, user_id=OWNER)) as client:
            for document in owned:
                answer = await client.get(f"{API}/documents/{document.id}")
                assert answer.status_code == (200 if document.deleted_at is None else 404)


# invariant [TESTED; every item route plus the three other integer inputs of the router, at the
# first values PostgreSQL's INTEGER cannot hold and the first ones SQLite's cannot, above and
# below]: an integer the database cannot hold is refused at the route (422) instead of failing
# in the driver, and so is a NUL in the text filter of the listing. Mechanism: `document_id`
# is `ResourceId`, `page` is `PageNumber`, both `file_asset_id` inputs are bounded by
# DB_INT_MIN / DB_INT_MAX, `status` is `FilterText`. The integer bounds on every route of the
# app are asserted statically in test_property_contracts_invariants.py.
async def test_out_of_range_integers_are_refused_at_the_route(sqlite_engine) -> None:
    async with sqlite_engine(_documents_metadata()) as engine:
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        app = _app(_service(sessions, parser=_Untouchable()), user_id=OWNER)
        async with _client(app) as client:
            for huge in (2**31, 2**63, -(2**31) - 1, -(2**63) - 1):
                calls: list[tuple[str, str, Any]] = [
                    (method, template.format(document_id=huge), None)
                    for method, template in _item_routes()
                ]
                calls.append(("GET", f"{API}/documents?file_asset_id={huge}", None))
                calls.append(("GET", f"{API}/documents?page={huge}&size=2", None))
                calls.append(("POST", f"{API}/documents", {"file_asset_id": huge}))
                answers = {
                    f"{method} {url}": (await client.request(method, url, json=body)).status_code
                    for method, url, body in calls
                }
                assert set(answers.values()) == {422}, answers
            for fits in (2**31 - 1, -(2**31)):
                item = await client.get(f"{API}/documents/{fits}")
                listing = await client.get(f"{API}/documents?file_asset_id={fits}")
                assert (item.status_code, listing.status_code) == (404, 200), fits
            filters = [
                (await client.get(f"{API}/documents", params={"status": text})).status_code
                for text in ("a\x00b", "ready")
            ]
            assert filters == [422, 200]


_ROUTES_THAT_QUEUE_A_PARSE = {
    ("POST", f"{API}/documents"),
    ("POST", f"{API}/documents/{{document_id}}/reparse"),
}


# invariant [TESTED; exhaustive over every documents route (read off the router), with the two
# that queue a parse listed by hand above; one install: no documents extra and
# DOCUMENT__REQUIRED=false]: an optional capability that is not available answers 503 (the rule
# pinned for LLM/OAuth in tests/test_service_unavailable.py) on the routes that need it, before
# anything is written, and never takes the other routes down with it: what was parsed earlier
# stays listable, readable and deletable. Through the real composition root, on SQLite.
async def test_an_unavailable_parser_is_a_503_where_a_parse_is_asked_for_and_nowhere_else(
    sqlite_engine,
) -> None:
    async with sqlite_engine(_documents_metadata()) as engine:
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        asset = await _seed_asset(sessions)
        seeded = await _seed_document(
            sessions, file_asset_id=asset.id, status="ready", content_md="# body", parser="p"
        )
        parsed = await _stored(sessions, seeded.id)
        app = _app(None, user_id=OWNER)
        del app.dependency_overrides[get_document_service]  # the real composition root
        app.dependency_overrides[get_storage_port] = lambda: _Untouchable()

        answers: dict[tuple[str, str], int] = {}
        with ExitStack() as stack:
            stack.enter_context(_configured_parser("markitdown"))
            stack.enter_context(mock.patch.object(parsing, "_parser", None))
            # What a base install without the optional documents extra looks like to the import.
            stack.enter_context(mock.patch.dict(sys.modules, {"markitdown": None}))
            on_sqlite = functools.partial(SQLAlchemyUnitOfWork, sessions)
            stack.enter_context(mock.patch("api.dependencies.SQLAlchemyUnitOfWork", on_sqlite))
            async with _client(app) as client:
                # the delete goes last: every other route is asked while the document is there
                for route in sorted(_routes(), key=lambda route: route[0] == "DELETE"):
                    method, template = route
                    answer = await client.request(
                        method,
                        template.format(document_id=parsed.id),
                        json={"file_asset_id": asset.id},
                    )
                    answers[route] = answer.status_code
                    if answer.status_code != 200:
                        assert answer.json()["code"] == BusinessCode.SERVICE_UNAVAILABLE, route
                        assert await _stored(sessions, parsed.id) == parsed  # nothing written
        async with sessions() as session:
            rows = await session.scalar(sa.select(sa.func.count()).select_from(DocumentModel))

    assert set(answers) == set(_routes()) and rows == 1  # and no document was created
    assert dict.fromkeys(_ROUTES_THAT_QUEUE_A_PARSE, 503) == {
        route: status for route, status in answers.items() if status != 200
    }, answers


# invariant [TESTED; one document]: a worker that finds the parser unavailable (queued before the
# parser went away, or by a caller that skipped the check above) fails its document instead of
# leaving it claimed.
async def test_a_worker_without_a_parser_fails_its_document(sqlite_engine) -> None:
    async with sqlite_engine(_documents_metadata()) as engine:
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        asset = await _seed_asset(sessions)
        queued = await _seed_document(sessions, file_asset_id=asset.id)

        service = _service(sessions, parser=UnavailableDocumentParser())
        await service.process_document(queued.id)
        row = await _stored(sessions, queued.id)

    assert (row.status, row.error_code) == ("failed", "document.parse.internal_error")
    _check_shape(row)


# ════════════════════════════════════════════════════════════════════
# 6. Parser providers
# ════════════════════════════════════════════════════════════════════


def _free_slots(slots: threading.Semaphore) -> int:
    taken = 0
    while slots.acquire(blocking=False):
        taken += 1
    for _ in range(taken):
        slots.release()
    return taken


@contextmanager
def _own_conversion_slots(
    cap: int = markitdown_provider._MAX_CONCURRENT_CONVERSIONS,
) -> Iterator[threading.Semaphore]:
    """A private slot counter: another test's abandoned conversion may still hold a shared slot."""
    slots = threading.BoundedSemaphore(cap)
    with mock.patch.object(markitdown_provider, "_conversion_slots", slots):
        yield slots


def _as_first_imported(module: Any) -> Any:
    """The module run afresh: its module-level objects as its own code creates them."""
    spec = importlib.util.spec_from_file_location(f"pristine_{module.__name__}", module.__file__)
    assert spec is not None and spec.loader is not None
    pristine = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(pristine)
    return pristine


async def _process_on_own_slots(service: DocumentApplicationService, document_id: int) -> None:
    with _own_conversion_slots():
        await service.process_document(document_id)


def _bare_markitdown_parser(timeout: float = 5) -> markitdown_provider.MarkitdownParser:
    """A parser without the markitdown library: only the code around the conversion is real."""
    parser = object.__new__(markitdown_provider.MarkitdownParser)
    parser._timeout = timeout
    parser._convert_sync = lambda data, content_type, filename: data()
    return parser


class _Conversion:
    """One _convert_guarded call in its own thread, parked inside the conversion until told."""

    def __init__(self, parser: Any, outcome: Any = "text") -> None:
        self._outcome = outcome
        self._inside = threading.Event()
        self._go = threading.Event()
        self.result: Any = None
        self._thread = threading.Thread(target=self._run, args=(parser,), daemon=True)
        self._thread.start()
        assert self._inside.wait(5), "conversion never started"

    def _body(self) -> str:
        self._inside.set()
        self._go.wait(5)
        if isinstance(self._outcome, Exception):
            raise self._outcome
        return self._outcome

    def _run(self, parser: Any) -> None:
        try:
            self.result = parser._convert_guarded(self._body, None, None)
        except Exception as exc:  # noqa: BLE001 - the outcome under observation
            self.result = exc

    def finish(self) -> Any:
        self._go.set()
        self._thread.join(5)
        return self.result


def _check_slots_with(occupied: int, slots: threading.Semaphore, cap: int) -> None:
    parser = _bare_markitdown_parser()
    running = [_Conversion(parser) for _ in range(occupied)]
    try:
        assert _free_slots(slots) == cap - occupied
        if occupied == cap:
            # start while full: refused at once, nothing changes
            with pytest.raises(DocumentParserError) as refused:
                parser._convert_guarded(lambda: "never runs", None, "f.txt")
            assert refused.value.code == "document.parse.busy"
        else:
            # start while a slot is free: admitted, takes exactly one slot
            running.append(_Conversion(parser))
        assert _free_slots(slots) == cap - len(running) < cap
        # finish by raising, then finish by returning: either way the slot comes back
        failure = RuntimeError("converter blew up")
        running[0]._outcome = failure
        assert running.pop(0).finish() is failure
        assert _free_slots(slots) == cap - len(running)
        while running:
            assert running.pop().finish() == "text"
    finally:
        for conversion in running:
            conversion.finish()
    assert _free_slots(slots) == cap


# invariant [TESTED; exhaustive over every occupancy 0..cap (cap read from the module) x
# {start, finish by returning, finish by raising}, the three events listed by hand]: slot
# accounting of _convert_guarded: occupancy == running conversions,
# a start is refused (document.parse.busy) exactly when all slots are taken, and every finished
# conversion returns its slot. Runs the real _convert_guarded with the real cap.
# invariant [PROVED-STATIC]: occupancy can never exceed the cap or go below zero: the process-wide
# counter is a BoundedSemaphore created with the cap (an extra release raises instead of minting
# a slot).
def test_conversion_slots_are_conserved_at_every_occupancy() -> None:
    cap = markitdown_provider._MAX_CONCURRENT_CONVERSIONS
    # The counter exactly as the module creates it: no conversion has taken a slot from this one.
    created = _as_first_imported(markitdown_provider)._conversion_slots

    assert type(created) is threading.BoundedSemaphore and _free_slots(created) == cap > 0
    with pytest.raises(ValueError):
        created.release()  # with all `cap` slots free, one more is refused: the bound is the cap
    assert type(markitdown_provider._conversion_slots) is type(created)
    with _own_conversion_slots() as slots:
        assert type(slots) is type(created) and _free_slots(slots) == cap
        with pytest.raises(ValueError):
            slots.release()
        for occupied in range(cap + 1):
            _check_slots_with(occupied, slots, cap)


# invariant [TESTED]: MarkitdownParser.parse returns exactly the conversions with at least
# _MIN_MEANINGFUL_CHARS non-blank characters, unchanged, with metadata.chars == len(markdown);
# everything shorter is document.parse.empty_content. Every stripped length from 0 to twice the
# threshold runs in each example (both sides of the boundary); the content is sampled.
@settings(max_examples=10)
@given(
    filler=st.characters().filter(lambda c: not c.isspace()),
    left=st.text(" \t\n", max_size=3),
    right=st.text(" \t\n", max_size=3),
)
async def test_markitdown_keeps_exactly_the_conversions_with_enough_text(
    filler: str, left: str, right: str
) -> None:
    threshold = markitdown_provider._MIN_MEANINGFUL_CHARS
    parser = _bare_markitdown_parser()
    with _own_conversion_slots():
        for length in range(2 * threshold + 1):
            text = left + filler * length + right
            try:
                parsed = await parser.parse(lambda text=text: text, filename="a.txt")
            except DocumentParserError as exc:
                assert length < threshold and exc.code == "document.parse.empty_content", length
            else:
                assert length >= threshold, length
                assert (parsed.markdown, parsed.metadata) == (text, {"chars": len(text)})


def _textin(respond: Callable[[httpx.Request], httpx.Response]) -> TextInParser:
    return TextInParser(
        app_id="app-id", secret_code="top-secret", transport=httpx.MockTransport(respond)
    )


_TEXTIN_OPTIONAL = {
    "message": st.none() | st.text(max_size=20),
    "x_request_id": st.none() | st.text(max_size=12),
}
_TEXTIN_PAGES = {"total_page_number": st.none() | st.integers(0, 999)}
_TEXTIN_SUCCESSES = st.fixed_dictionaries(
    {
        "code": st.just(200),
        "result": st.fixed_dictionaries(
            {"markdown": st.text(min_size=1, max_size=30)}, optional=_TEXTIN_PAGES
        ),
    },
    optional=_TEXTIN_OPTIONAL,
)
_TEXTIN_ANYTHING = st.fixed_dictionaries(
    {},
    optional={
        "code": st.sampled_from([200, 40101, 500, "200", None]),
        "result": st.none()
        | st.fixed_dictionaries(
            {}, optional={"markdown": st.none() | st.text(max_size=30)} | _TEXTIN_PAGES
        ),
    }
    | _TEXTIN_OPTIONAL,
)


def _textin_error_expected(status: int, payload: dict) -> str | None:
    """The documented mapping of a well-formed response; None means it is a success."""
    markdown = (payload.get("result") or {}).get("markdown") or ""
    if status != 200:
        return "document.parse.textin_http_error"
    if payload.get("code") != 200:
        return "document.parse.textin_error"
    return None if markdown.strip() else "document.parse.empty_content"


# invariant [TESTED]: for every HTTP status and every well-formed TextIn payload, parse() maps
# the response exactly as documented: HTTP != 200 -> textin_http_error; business code != 200 ->
# textin_error carrying that code; blank markdown -> empty_content; otherwise the markdown
# unchanged with metadata {chars, pages if given, textin_request_id if given}. The secret never
# appears in an error.
@settings(max_examples=80)
@given(
    status=st.just(200) | st.sampled_from([201, 204, 400, 401, 429, 500, 503]),
    payload=_TEXTIN_SUCCESSES | _TEXTIN_ANYTHING,
)
async def test_textin_maps_every_well_formed_response_to_markdown_or_a_parser_error(
    status: int, payload: dict
) -> None:
    result = payload.get("result") or {}
    expected_error = _textin_error_expected(status, payload)
    parser = _textin(lambda request: httpx.Response(status, json=payload))
    try:
        parsed = await parser.parse(b"%PDF", filename="a.pdf")
    except DocumentParserError as exc:
        assert exc.code == expected_error and exc.code in _literal_error_codes()
        assert "top-secret" not in f"{exc.message} {exc.details}"
        if exc.code == "document.parse.textin_error":
            assert exc.details["textin_code"] == payload.get("code")
    else:
        metadata = {"chars": len(result["markdown"])}
        if result.get("total_page_number") is not None:
            metadata["pages"] = result["total_page_number"]
        if payload.get("x_request_id"):
            metadata["textin_request_id"] = payload["x_request_id"]
        assert expected_error is None
        assert (parsed.markdown, parsed.metadata) == (result["markdown"], metadata)
    finally:
        await parser.aclose()


# invariant [TESTED; two answers picked by hand]: a 200 JSON object whose `result` or `markdown`
# has the wrong type is refused as textin_invalid_response, like any other malformed answer (the
# law b76da8d states for malformed responses), not as an error that has lost its attribution.
@pytest.mark.parametrize(
    "payload",
    [{"code": 200, "result": [0]}, {"code": 200, "result": {"markdown": 1}}],
    ids=["result-is-a-list", "markdown-is-a-number"],
)
async def test_textin_wrong_typed_result_is_an_attributed_parser_error(payload) -> None:
    parser = _textin(lambda request: httpx.Response(200, json=payload))
    try:
        with pytest.raises(DocumentParserError) as refusal:
            await parser.parse(b"%PDF", filename="a.pdf")
    finally:
        await parser.aclose()

    assert refusal.value.code == "document.parse.textin_invalid_response"


_ANY_JSON = st.recursive(
    st.none() | st.booleans() | st.integers(-9, 9) | st.floats(-9, 9) | st.text(max_size=6),
    lambda inner: st.lists(inner, max_size=3) | st.dictionaries(st.text(max_size=3), inner),
    max_leaves=6,
)


# invariant [TESTED]: whatever TextIn puts under `result` and `markdown` of a 200 answer, parse()
# returns non-blank Markdown text or raises DocumentParserError with a known code; nothing else
# gets out.
@settings(max_examples=80)
@given(result=_ANY_JSON, markdown=_ANY_JSON, wrap=st.booleans())
async def test_textin_answers_of_any_type_end_in_markdown_or_a_parser_error(
    result: Any, markdown: Any, wrap: bool
) -> None:
    payload = {"code": 200, "result": {"markdown": markdown} if wrap else result}
    parser = _textin(lambda request: httpx.Response(200, json=payload))
    try:
        parsed = await parser.parse(b"%PDF", filename="a.pdf")
    except DocumentParserError as exc:
        assert exc.code in _literal_error_codes()
    else:
        assert isinstance(parsed.markdown, str) and parsed.markdown.strip()
    finally:
        await parser.aclose()


# invariant [TESTED; one archive through the real converter]: DOCUMENT__MAX_PARSE_BYTES bounds
# what one parse stores, not only what it downloads: markitdown unpacks archives, so a zip well
# inside the limit becomes Markdown many times larger. Such a result is refused whole: the
# document fails as too large, nothing of the Markdown is kept, nothing is truncated.
# Not bounded, and not claimed: what the converter holds in memory while it runs. It returns the
# whole text at once, so the service can only measure it afterwards; the conversion timeout is
# the one thing that stops a conversion that grows without end.
@requires_markitdown
async def test_markdown_over_the_parse_limit_fails_the_document_and_is_not_stored(
    sqlite_engine,
) -> None:
    limit = 64 * 1024
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as bundle:
        bundle.writestr("notes.txt", "A" * (8 * limit))
    upload = archive.getvalue()
    assert len(upload) < limit // 16  # far inside the limit
    parser = markitdown_provider.MarkitdownParser(timeout=30)
    async with sqlite_engine(_documents_metadata()) as engine:
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        asset = await _seed_asset(
            sessions,
            size=len(upload),
            original_filename="notes.zip",
            content_type="application/zip",
        )
        service = _service(sessions, parser=parser, storage=_Storage(upload))
        created = await service.create_document(
            CreateDocumentDTO(file_asset_id=asset.id), owner_id=OWNER
        )
        with mock.patch.object(app_settings.document, "max_parse_bytes", limit):
            await _process_on_own_slots(service, created.id)
        row = await _stored(sessions, created.id)

    assert (row.status, row.error_code) == ("failed", "document.parse.too_large"), row
    assert row.content_md is None and row.metadata == {}
    assert row.error_message == "Parsed content too large"  # generic: no sizes, no paths


# invariant [TESTED]: the limit counts the Markdown the way the column stores it, in UTF-8 bytes:
# a result of exactly the limit is stored unchanged, one byte more is refused, and a limit of 0
# switches the check off (as it does for the upload).
@settings(max_examples=60, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(
    markdown=st.text(alphabet="aé中😀", min_size=1, max_size=6),
    slack=st.integers(-2, 2),
    limited=st.booleans(),
)
async def test_the_parse_limit_counts_the_markdown_in_utf8_bytes(
    sqlite_engine, markdown: str, slack: int, limited: bool
) -> None:
    size = len(markdown.encode("utf-8"))
    limit = max(1, size + slack) if limited else 0
    parser = _ScriptedParser()
    parser.outcome = ParsedDocument(markdown=markdown)
    async with sqlite_engine(_documents_metadata()) as engine:
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        asset = await _seed_asset(sessions)
        queued = await _seed_document(sessions, file_asset_id=asset.id)
        service = _service(sessions, parser=parser, storage=_Storage(b"x"))
        with mock.patch.object(app_settings.document, "max_parse_bytes", limit):
            await service.process_document(queued.id)
        row = await _stored(sessions, queued.id)

    stored = ("ready", markdown, None)
    refused = ("failed", None, "document.parse.too_large")
    fits = not limit or size <= limit
    assert (row.status, row.content_md, row.error_code) == (stored if fits else refused), limit


# ════════════════════════════════════════════════════════════════════
# 7. Persistence
# ════════════════════════════════════════════════════════════════════

_MOMENTS = st.datetimes(
    min_value=datetime(2000, 1, 1), max_value=datetime(2100, 1, 1), timezones=st.just(timezone.utc)
)
_JSON_OBJECTS = st.dictionaries(
    st.text(max_size=8),
    st.none() | st.booleans() | st.integers(-(10**9), 10**9) | st.text(max_size=8),
    max_size=3,
)


def _column_text(column: str) -> st.SearchStrategy[str | None]:
    width = getattr(DocumentModel.__table__.c[column].type, "length", None) or 60
    return st.none() | st.text(max_size=min(width, 60))


@st.composite
def _documents(draw: st.DrawFn) -> Document:
    columns = ("title", "source_filename", "content_type", "parser", "content_md")
    return Document(
        owner_id=draw(st.none() | st.integers(1, 10**6)),
        file_asset_id=draw(st.integers(1, 10**6)),
        status=draw(st.sampled_from(STATUSES)),
        error_code=draw(_column_text("error_code")),
        error_message=draw(_column_text("error_message")),
        metadata=draw(_JSON_OBJECTS),
        created_at=draw(_MOMENTS),
        updated_at=draw(_MOMENTS),
        deleted_at=draw(st.none() | _MOMENTS),
        **{column: draw(_column_text(column)) for column in columns},
    )


# invariant [TESTED]: the repository loses nothing: create() then a read from a fresh session
# returns every field as written, and so does update() (which never rewrites created_at and
# refuses a row that is already soft-deleted, leaving it as it was).
@settings(max_examples=20, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(first=_documents(), second=_documents())
async def test_repository_round_trips_every_field(sqlite_engine, first, second) -> None:
    async with sqlite_engine(_documents_metadata()) as engine:
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        created = await _seed_document(sessions, **_fields(first))
        assert _fields(created) == _fields(first)
        assert await _stored(sessions, created.id) == created

        changed = dataclasses.replace(second, id=created.id, created_at=created.created_at)
        async with sessions() as session:
            repository = SQLAlchemyDocumentRepository(session)
            if created.deleted_at is None:
                await repository.update(changed)
            else:
                with pytest.raises(DocumentNotFoundException):
                    await repository.update(changed)
            await session.commit()
        expected = changed if created.deleted_at is None else created
        assert await _stored(sessions, created.id) == expected


_LISTED = st.lists(
    st.tuples(
        st.sampled_from([OWNER, STRANGER, None]),
        st.sampled_from(STATUSES),
        st.booleans(),  # soft-deleted
        st.integers(0, 2),  # created_at tick: ties are the interesting case
        st.sampled_from([1, 2]),  # file asset
    ),
    max_size=8,
)


async def _seed_listing(sessions: async_sessionmaker[AsyncSession], rows: list) -> list[Document]:
    epoch = datetime(2026, 1, 1, tzinfo=timezone.utc)
    async with sessions() as session:
        repository = SQLAlchemyDocumentRepository(session)
        seeded = [
            await repository.create(
                Document(
                    owner_id=owner,
                    file_asset_id=asset,
                    status=status,
                    content_md="# body",
                    created_at=epoch + timedelta(seconds=tick),
                    updated_at=epoch,
                    deleted_at=epoch if deleted else None,
                )
            )
            for owner, status, deleted, tick, asset in rows
        ]
        await session.commit()
    return seeded


# bug 4063c0e: listing loaded every Markdown body and was not owner-scoped.
# invariant [TESTED]: for any mix of rows and any filter, paging through list() yields exactly the
# caller's live matching documents, each once, newest first (ties broken by id), count() agrees
# with the number of rows returned, and no listed entity carries a body.
@settings(max_examples=20, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(
    rows=_LISTED,
    status=st.none() | st.sampled_from(STATUSES),
    asset=st.none() | st.sampled_from([1, 2]),
    size=st.integers(1, 3),
)
async def test_listing_is_owner_scoped_and_pages_without_loss_or_repeat(
    sqlite_engine, rows, status, asset, size
) -> None:
    async with sqlite_engine(_documents_metadata()) as engine:
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        seeded = await _seed_listing(sessions, rows)
        filters = {"owner_id": OWNER, "status": status, "file_asset_id": asset}
        listed: list[Document] = []
        async with sessions() as session:
            repository = SQLAlchemyDocumentRepository(session)
            while page := await repository.list(**filters, skip=len(listed), limit=size):
                assert len(page) <= size
                listed.extend(page)
            total = await repository.count(**filters)

    matching = [
        d
        for d in seeded
        if d.owner_id == OWNER
        and d.deleted_at is None
        and status in (None, d.status)
        and asset in (None, d.file_asset_id)
    ]
    matching.sort(key=lambda d: (d.created_at, d.id), reverse=True)
    assert [d.id for d in listed] == [d.id for d in matching]
    assert total == len(matching)
    assert all(d.content_md is None for d in listed)


@contextmanager
def _recorded_sql(sessions: async_sessionmaker[AsyncSession]) -> Iterator[list[str]]:
    """Every SQL statement sent through these sessions while the block runs."""
    statements: list[str] = []

    def record(connection: Any, cursor: Any, statement: str, *_: Any) -> None:
        statements.append(statement)

    engine = sessions.kw["bind"].sync_engine
    sa.event.listen(engine, "before_cursor_execute", record)
    try:
        yield statements
    finally:
        sa.event.remove(engine, "before_cursor_execute", record)


# invariant [PROVED-STATIC]: paging can neither skip nor repeat a document on any database,
# because the listing's ORDER BY ends with the primary key and is therefore a total order.
# (SQLite returns created_at ties in id order even without that term, so the sampled test above
# cannot see its removal; this pins the mechanism.)
async def test_listing_order_ends_with_the_primary_key(sqlite_engine) -> None:
    async with sqlite_engine(_documents_metadata()) as engine:
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        with _recorded_sql(sessions) as statements:
            async with sessions() as session:
                await SQLAlchemyDocumentRepository(session).list(owner_id=OWNER)

    (order_by,) = re.findall(r"ORDER BY (.+?)\s+LIMIT", statements[-1], flags=re.S)
    terms = [term.strip() for term in order_by.split(",")]
    assert terms == ["documents.created_at DESC", "documents.id DESC"]
    assert [column.name for column in DocumentModel.__table__.primary_key] == ["id"]


_ROW_WRITES: dict[str, tuple[str, Callable[..., Awaitable[Any]], tuple[str, ...]]] = {
    # operation: (status of the row it is run on, the call, the guards its WHERE must carry)
    "try_mark_parsing": (
        "pending",
        lambda repository, row: repository.try_mark_parsing(row.id),
        ("documents.status = ?", "documents.deleted_at IS NULL"),
    ),
    "update_if_claimed": (
        "parsing",
        lambda repository, row: repository.update_if_claimed(row, claimed_at=row.updated_at),
        ("documents.status = ?", "documents.updated_at = ?", "documents.deleted_at IS NULL"),
    ),
    "update_if_unchanged": (
        "ready",
        lambda repository, row: repository.update_if_unchanged(
            row, seen_status=row.status, seen_updated_at=row.updated_at
        ),
        ("documents.status = ?", "documents.updated_at = ?", "documents.deleted_at IS NULL"),
    ),
    "update": (
        "ready",
        lambda repository, row: repository.update(row),
        ("documents.deleted_at IS NULL",),
    ),
}


# bug a6bafb6 (the repository's half): the claim has to be one statement. A read followed by a
# write inside try_mark_parsing is the same check-then-act race one layer down, and the model in
# section 4 cannot see it, because there a repository call is one step.
# invariant [PROVED-STATIC]: every repository operation that changes an existing row (read off
# the repository interface) sends exactly one statement, an UPDATE whose WHERE clause carries
# the operation's guards, so the database decides between two concurrent callers. This is the
# mechanism the model's "one repository call = one atomic step" stands on.
async def test_every_change_to_an_existing_row_is_one_guarded_update(sqlite_engine) -> None:
    changing = DocumentRepository.__abstractmethods__ - _READS - {"create"}
    assert set(_ROW_WRITES) == changing  # a new write operation must be added to the table above

    async with sqlite_engine(_documents_metadata()) as engine:
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        for operation, (status, call, guards) in _ROW_WRITES.items():
            row = await _seed_document(sessions, status=status)
            with _recorded_sql(sessions) as statements:
                async with sessions() as session:
                    assert await call(SQLAlchemyDocumentRepository(session), row), operation
                    sent = list(statements)
                    await session.commit()
            assert len(sent) == 1 and sent[0].startswith("UPDATE documents SET "), (operation, sent)
            where = sent[0].partition(" WHERE ")[2].partition(" RETURNING ")[0]
            assert all(guard in where for guard in guards), (operation, where)


# invariant [TESTED; exhaustive over the three things the guard looks at, each changed alone, and
# the row left as it was read]: update_if_unchanged writes exactly when the row is still what the
# caller read; otherwise it answers False and the row stays as the other writer left it.
async def test_update_if_unchanged_writes_only_over_the_row_that_was_read(sqlite_engine) -> None:
    read_at = datetime(2026, 1, 1, tzinfo=timezone.utc)
    written_since: dict[str, dict[str, Any]] = {
        "nothing": {},
        "status": {"status": "parsing"},
        "updated_at": {"updated_at": read_at + timedelta(microseconds=1)},
        "deleted_at": {"deleted_at": read_at},
    }
    async with sqlite_engine(_documents_metadata()) as engine:
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        for changed, values in written_since.items():
            seeded = await _seed_document(sessions, created_at=read_at, updated_at=read_at)
            read = await _stored(sessions, seeded.id)
            async with sessions() as session:
                if values:
                    this_row = sa.update(DocumentModel).where(DocumentModel.id == read.id)
                    await session.execute(this_row.values(**values))
                    await session.commit()
            current = await _stored(sessions, read.id)
            wanted = dataclasses.replace(read, status="ready", content_md="# new", parser="p")
            async with sessions() as session:
                written = await SQLAlchemyDocumentRepository(session).update_if_unchanged(
                    wanted, seen_status=read.status, seen_updated_at=read.updated_at
                )
                await session.commit()

            assert written == (changed == "nothing"), changed
            assert await _stored(sessions, read.id) == (wanted if written else current), changed


def _half_emoji_from_textin() -> tuple[Any, bytes, str]:
    # Valid JSON from the provider: the markdown ends in half of a surrogate pair.
    body = b'{"code": 200, "result": {"markdown": "half an emoji: \\ud83d"}}'
    return _textin(lambda request: httpx.Response(200, content=body)), b"%PDF", "scan.pdf"


def _half_emoji_from_markitdown() -> tuple[Any, bytes, str]:
    # A notebook any user can upload: it is JSON, and "\ud83d" is a legal JSON escape.
    cell = '{"cell_type": "markdown", "metadata": {}, "source": ["half an emoji \\ud83d, %s"]}'
    notebook = '{"cells": [%s], "metadata": {}, "nbformat": 4, "nbformat_minor": 5}' % cell
    upload = (notebook % "followed by more than twenty characters").encode("ascii")
    return markitdown_provider.MarkitdownParser(timeout=30), upload, "notes.ipynb"


# invariant [TESTED; the two real sources of half an emoji found so far; on SQLite, not run
# against PostgreSQL here]: a worker that won the claim always leaves the document ready or
# failed ("errors are persisted to the document record, never raised"). Text the database cannot
# hold does not cost the user the document: the half emoji is stored as U+FFFD, the rest as
# parsed.
@pytest.mark.parametrize(
    "source",
    [
        pytest.param(_half_emoji_from_textin, id="textin-response"),
        pytest.param(
            _half_emoji_from_markitdown, id="uploaded-notebook", marks=requires_markitdown
        ),
    ],
)
async def test_parser_output_the_database_cannot_hold_is_cleaned_and_stored(
    sqlite_engine, source: Callable[[], tuple[Any, bytes, str]]
) -> None:
    parser, upload, filename = source()
    async with sqlite_engine(_documents_metadata()) as engine:
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        asset = await _seed_asset(sessions, original_filename=filename, size=len(upload))
        service = _service(sessions, parser=parser, storage=_Storage(upload))
        created = await service.create_document(
            CreateDocumentDTO(file_asset_id=asset.id), owner_id=OWNER
        )
        try:
            await _process_on_own_slots(service, created.id)  # raises nothing
        finally:
            if isinstance(parser, TextInParser):
                await parser.aclose()
        row = await _stored(sessions, created.id)

    assert row.status == "ready", row
    assert "half an emoji" in row.content_md and "�" in row.content_md
    assert "\ud83d" not in row.content_md


# the two halves of U+1F600 are in the alphabet on their own: alone each is a half emoji, side by
# side in this order they spell the character
_DIRTY_TEXT = st.text(alphabet=list("aé中 \x00😀�") + ["\ud83d", "\ude00"], max_size=8)


def _plain_characters(text: str) -> list[str]:
    """The characters cleaning has no reason to touch, in order: all below the surrogates but NUL
    (above them sit U+FFFD, which cleaning writes, and the characters two halves can spell)."""
    return [c for c in text if "\x00" < c < "\ud800"]


# invariant [TESTED]: storable_text returns text a text column can hold (no NUL, encodable as
# UTF-8) and loses nothing else: text that already was storable comes back unchanged, every
# ordinary character survives in place, and two surrogate halves that sit next to each other in
# the right order are read as the character they spell, not thrown away.
@settings(max_examples=200)
@given(text=_DIRTY_TEXT)
def test_storable_text_removes_only_what_a_text_column_cannot_hold(text: str) -> None:
    cleaned = storable_text(text)

    assert "\x00" not in cleaned and cleaned.encode("utf-8").decode("utf-8") == cleaned
    assert _plain_characters(cleaned) == _plain_characters(text)
    # a pair of halves comes back as the character, so nothing but the pairs adds one
    spelled = text.count("\ud83d\ude00")
    assert cleaned.count("\U0001f600") == text.count("\U0001f600") + spelled
    assert storable_text(cleaned) == cleaned
    if "\x00" not in text and not re.search("[\ud800-\udfff]", text):
        assert cleaned == text
    assert storable_text("😀") == "😀" and storable_text("a\ud83d") == "a�"


class _StoredRequest(RequestDTO):
    """A request body with one stored JSON field: what RequestDTO lets through is storable."""

    metadata: Any


_DIRTY_LEAVES = st.sampled_from([None, True, 3, 1.5, float("nan"), float("inf")]) | _DIRTY_TEXT


# invariant [TESTED]: what storable_json returns passes every rule a stored request body must
# pass (RequestDTO: valid Unicode in keys and values, finite numbers, at most MAX_JSON_DEPTH
# levels), for parser metadata of any shape, and is real JSON. The same rules on both paths: a
# request is refused, a parser result is cleaned.
@settings(max_examples=100)
@given(
    content=st.recursive(
        _DIRTY_LEAVES,
        lambda inner: st.lists(inner, max_size=3) | st.dictionaries(_DIRTY_TEXT, inner, max_size=3),
        max_leaves=8,
    ),
    wrappers=st.integers(0, MAX_JSON_DEPTH + 2),
)
def test_storable_json_returns_what_a_stored_request_body_may_carry(
    content: Any, wrappers: int
) -> None:
    metadata: Any = {"content": content}
    for _ in range(wrappers):
        metadata = {"deeper": [metadata]} if wrappers % 2 else [metadata]

    cleaned = storable_json(metadata)

    assert _StoredRequest(metadata=cleaned).metadata == cleaned
    json.dumps(cleaned, allow_nan=False, ensure_ascii=False).encode("utf-8")
    try:
        _StoredRequest(metadata=metadata)
    except ValueError:
        return  # a request would have been refused: there was something to clean
    assert cleaned == metadata  # nothing to clean, so nothing changed


# invariant [TESTED]: whatever text a parser returns as Markdown and inside its metadata (NUL
# bytes, half emojis, NaN), the worker raises nothing and the document ends ready with the
# cleaned text, or failed as empty when cleaning left no text at all; a ready document can be
# sent in a response.
@settings(max_examples=60, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(
    markdown=_DIRTY_TEXT,
    note=_DIRTY_TEXT,
    number=st.sampled_from([1.5, float("nan"), float("-inf")]),
)
async def test_whatever_text_a_parser_returns_the_document_ends_ready_or_failed(
    sqlite_engine, markdown: str, note: str, number: float
) -> None:
    parser = _ScriptedParser()
    parser.outcome = ParsedDocument(markdown=markdown, metadata={"note": note, note: [number]})
    async with sqlite_engine(_documents_metadata()) as engine:
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        asset = await _seed_asset(sessions)
        queued = await _seed_document(sessions, file_asset_id=asset.id)
        await _service(sessions, parser=parser).process_document(queued.id)
        row = await _stored(sessions, queued.id)

    _check_shape(row)
    if storable_text(markdown).strip():
        assert (row.status, row.content_md) == ("ready", storable_text(markdown))
        assert row.metadata == storable_json(parser.outcome.metadata)
        DocumentDTO.model_validate(row).model_dump_json()
    else:
        assert (row.status, row.error_code) == ("failed", "document.parse.empty_content")


# invariant [TESTED; one result that no cleaning makes storable: metadata that is not JSON]: when
# the final write itself fails, the worker records a failure on the document instead of raising
# and leaving the claim behind until the stale threshold.
async def test_a_result_that_cannot_be_written_fails_the_document(sqlite_engine) -> None:
    parser = _ScriptedParser()
    parser.outcome = ParsedDocument(markdown="# parsed", metadata={"raw": b"not JSON"})
    async with sqlite_engine(_documents_metadata()) as engine:
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        asset = await _seed_asset(sessions)
        queued = await _seed_document(sessions, file_asset_id=asset.id)
        await _service(sessions, parser=parser).process_document(queued.id)
        row = await _stored(sessions, queued.id)

    _check_shape(row)
    assert (row.status, row.error_code) == ("failed", "document.parse.internal_error")
    assert (row.error_message, row.metadata) == ("internal error, see server logs", {})


# invariant [TESTED; one document, one round]: reset_for_reparse clears every artifact of the
# previous round: a document waiting for its next parse reports no parser and no metadata of
# the last one, and the next result does not inherit the old keys.
async def test_reparse_clears_the_previous_rounds_parser_and_metadata(sqlite_engine) -> None:
    async with sqlite_engine(_documents_metadata()) as engine:
        world = _Sequential(async_sessionmaker(engine, expire_on_commit=False))
        asset = await _seed_asset(world.sessions)
        created = await world.service.create_document(
            CreateDocumentDTO(file_asset_id=asset.id), owner_id=OWNER
        )
        await world.apply("process_document:parsed", created.id)
        parsed = await _stored(world.sessions, created.id)
        reset = await world.service.reset_for_reparse(created.id, owner_id=OWNER)
        waiting = await _stored(world.sessions, created.id)
        world.parser.outcome = ParsedDocument(markdown="# second round", metadata={"pages": 2})
        await world.service.process_document(created.id)
        again = await _stored(world.sessions, created.id)

    assert (parsed.parser, parsed.metadata) == ("scripted", {"chars": 8})  # there was something
    assert reset.status == "pending"
    assert reset.metadata == {}
    assert (reset.parser, waiting.parser, waiting.metadata) == (None, None, {})
    assert (again.status, again.metadata) == ("ready", {"pages": 2})
