"""Implicit invariants of the file-asset / object-storage area: proved, tested or broken.

Every test carries its status:

- ``PROVED-EXHAUSTIVE``: real code run on every element of a finite domain that is read from
  the code and complete (every enum member, column, route, reachable entity state).
- ``PROVED-MODEL``: every interleaving of the real coroutines under a deterministic scheduler
  (``explore``), within the bounds the comment states; storage and database are in-memory fakes
  whose operations are atomic, so this proves the service's control flow, not the isolation
  level of a real database.
- ``PROVED-STATIC``: true by construction; the test asserts the mechanism is in place.
- ``TESTED``: evidence, not proof. Either a Hypothesis property over an unbounded domain, or an
  exhaustive run over a domain that was picked by hand or cut off at a chosen number; the
  bracket then says what was enumerated.
- ``COUNTEREXAMPLE``: the invariant is false today. The test asserts the invariant and is marked
  ``xfail(strict=True, raises=...)``, so it turns red the day the code is fixed. The bracket says
  how it can be reached: over HTTP, or latent (no caller in this repository today), and what
  the finding depends on (file system, database).

Where a property runs against in-memory fakes, its comment says which part is real and which is
modelled. The two fake stores are themselves held to the real implementations:
``AssetTable`` to the SQLAlchemy repository on SQLite
(``test_asset_table_fake_answers_like_the_real_repository``) and ``IdemStore`` to the Redis
idempotency store (``test_idem_store_fake_answers_like_the_real_redis_store``).
"""

from __future__ import annotations

import asyncio
import functools
import hashlib
import inspect
import os
import pathlib
import tempfile
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from unittest import mock

import anyio
import pytest
import sqlalchemy as sa
from fastapi.dependencies.models import Dependant
from httpx import ASGITransport, AsyncClient
from hypothesis import HealthCheck, example, given
from hypothesis import settings as hypothesis_settings
from hypothesis import strategies as st
from sqlalchemy.ext.asyncio import async_sessionmaker
from structlog.testing import capture_logs

from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from api.dependencies import get_current_user
from api.routes import storage as storage_routes
from api.utils.idempotency import validate_idempotency_key
from application.dto import PresignUploadRequestDTO
from application.services.file_asset_service import FileAssetApplicationService
from application.services.idempotency_service import (
    IdempotencyDecision,
    IdempotencyService,
    _store_key,
)
from application.utils.storage import build_storage_key
from application.utils.time import utcnow
from domain.common.exceptions import (
    BusinessException,
    DomainValidationException,
    FileAssetAlreadyDeletedException,
    FileAssetNotFoundException,
    FileNotUploadedException,
    FileTooLargeException,
    FileUploadClosedException,
)
from domain.file_asset.entity import _ALLOWED_STATUSES, FileAsset
from infrastructure.adapters import idempotency_store as idempotency_store_module
from infrastructure.adapters import storage_port as storage_port_module
from infrastructure.adapters.idempotency_store import RedisIdempotencyStore
from infrastructure.adapters.storage_port import StorageProviderPortAdapter
from infrastructure.external.storage import factory as storage_factory
from infrastructure.external.storage.config import StorageConfig, StorageType
from infrastructure.external.storage.exceptions import NotFoundError, StorageError
from infrastructure.external.storage.providers.local import LocalProvider
from infrastructure.external.storage.utils import LoggingMiddleware, MiddlewareStorage
from infrastructure.models.file_asset import FileAssetModel
from infrastructure.repositories.file_asset_repository import SQLAlchemyFileAssetRepository
from infrastructure.unit_of_work import SQLAlchemyUnitOfWork
from tests.test_file_ownership import _app
from tests.test_property_storage_bugs import (
    API_PREFIX,
    MEDIA_TYPES,
    OWNER,
    STATUSES,
    STRANGER,
    AssetTable,
    FlakyCache,
    IdemStore,
    Race,
    RecordingMultipart,
    ScriptedFiles,
    World,
    _DeleteAfter,
    aiter_chunks,
    api_routes,
    check_values,
    committed,
    delete_race_outcomes,
    explore,
    listening,
    listing_prefixes,
    local_arguments,
    local_sandbox,
    loop_thread_audit,
    outcome,
    pause_here,
    presign,
    provider_call,
    public_async_methods,
    reset_local,
    storage_settings,
    string_widths,
)
from tests.test_storage_middleware_upload import _FakeProvider, _RecordingMiddleware

BACKEND = pathlib.Path(__file__).resolve().parent.parent
FILE_ASSETS = FileAssetModel.__table__

# ---------------------------------------------------------------------------
# One fact, several representations
# ---------------------------------------------------------------------------


@functools.lru_cache(maxsize=1)
def _migrated_file_assets() -> SimpleNamespace:
    """Run every Alembic revision, oldest first, on an empty SQLite database; reflect the table."""
    revisions = list(ScriptDirectory(str(BACKEND / "alembic")).walk_revisions("base", "heads"))
    assert revisions, "no Alembic revisions found"
    engine = sa.create_engine("sqlite://")
    with engine.connect() as connection:
        with Operations.context(MigrationContext.configure(connection)):
            for revision in reversed(revisions):
                revision.module.upgrade()
        schema = sa.inspect(connection)
        checks = sa.Table("file_assets", sa.MetaData())
        for check in schema.get_check_constraints("file_assets"):
            checks.append_constraint(sa.CheckConstraint(check["sqltext"]))
        reflected = SimpleNamespace(
            checks=checks,
            columns=schema.get_columns("file_assets"),
            indexes=schema.get_indexes("file_assets"),
        )
    engine.dispose()
    return reflected


# invariant [PROVED-EXHAUSTIVE]: the storage type is one fact in four places (enum, provider
# registry, ORM CHECK constraint, migrated CHECK constraint), so no provider can produce a row
# the database refuses and no registered type is missing from the enum
async def test_storage_types_agree_across_enum_registry_model_and_migration() -> None:
    await storage_factory._auto_register_providers()
    enum_values = {member.value for member in StorageType}

    assert {member.value for member in storage_factory._provider_registry} == enum_values
    assert check_values(FILE_ASSETS, "storage_type") == enum_values
    assert check_values(_migrated_file_assets().checks, "storage_type") == enum_values


# invariant [PROVED-EXHAUSTIVE]: the asset status set is the same in the entity, the ORM CHECK
# constraint and the migrated CHECK constraint
def test_asset_statuses_agree_across_entity_model_and_migration() -> None:
    assert check_values(FILE_ASSETS, "status") == _ALLOWED_STATUSES
    assert check_values(_migrated_file_assets().checks, "status") == _ALLOWED_STATUSES


# invariant [PROVED-EXHAUSTIVE]: every column of file_assets has the same name, nullability and
# string width in the ORM model and in the schema the migrations actually build (on SQLite;
# column types, defaults and foreign keys are not compared)
def test_file_assets_columns_match_the_migrated_schema() -> None:
    migrated = {
        column["name"]: (column["nullable"], getattr(column["type"], "length", None))
        for column in _migrated_file_assets().columns
    }
    declared = {
        column.name: (column.nullable, getattr(column.type, "length", None))
        for column in FILE_ASSETS.columns
    }
    assert migrated == declared


# invariant [PROVED-STATIC]: storage keys are unique because a unique index on ``key`` exists in
# both the ORM model and the migrated schema (the repository's conflict mapping relies on it)
def test_storage_key_uniqueness_is_enforced_by_a_unique_index() -> None:
    declared = [index for index in FILE_ASSETS.indexes if index.unique]
    migrated = [index for index in _migrated_file_assets().indexes if index["unique"]]
    assert [[column.name for column in index.columns] for index in declared] == [["key"]]
    assert [index["column_names"] for index in migrated] == [["key"]]
    assert {index.name for index in declared} == {index["name"] for index in migrated}


def _max_length(metadata: list[Any]) -> int:
    return next(item.max_length for item in metadata if hasattr(item, "max_length"))


# invariant [TESTED; 3 hand-listed bounds: presign ``kind``, presign ``mime_type``, relay
# ``?kind=``; the pairing of a request field with its column is written here, not read from the
# code]: a length bound declared at the API boundary is no wider than the column the value ends
# up in (so the boundary, not the database, rejects over-long input)
def test_declared_request_bounds_fit_their_columns() -> None:
    widths = string_widths()
    fields = PresignUploadRequestDTO.model_fields
    relay_kind = inspect.signature(storage_routes.upload_file).parameters["kind"].default

    assert _max_length(fields["kind"].metadata) <= widths["kind"]
    assert _max_length(fields["mime_type"].metadata) <= widths["content_type"]
    assert _max_length(relay_kind.metadata) <= widths["kind"]


def _dependency_calls(dependant: Dependant) -> set[Any]:
    calls = {dependant.call}
    for dependency in dependant.dependencies:
        calls |= _dependency_calls(dependency)
    return calls


# invariant [PROVED-EXHAUSTIVE]: every files/storage route resolves the authenticated user, so
# none can be reached without passing the login gate
def test_every_route_depends_on_the_authenticated_user() -> None:
    routes = api_routes()
    assert len(routes) >= 8
    for route in routes:
        assert get_current_user in _dependency_calls(route.dependant), route.path


# ---------------------------------------------------------------------------
# The repository fake against the real repository
# ---------------------------------------------------------------------------

_REPOSITORY_WRITES: dict[str, Callable[[FileAsset], None]] = {
    "activate": FileAsset.mark_active,
    "delete": FileAsset.mark_deleted,
    "describe": lambda asset: asset.update_object_metadata(size=7, etag="etag"),
}
_REPOSITORY_WRITE_VERBS = ["update", "update_if_not_deleted", "update_if_pending"]
_OWNERS = st.sampled_from([None, OWNER, STRANGER])
_HOLDERS = st.sampled_from(["a", "b"])
_REPOSITORY_STEP = st.one_of(
    st.tuples(st.just("create"), _OWNERS, st.integers(0, 2)),
    st.tuples(st.just("get"), st.integers(1, 4), st.booleans()),
    st.tuples(st.just("get_by_key"), st.integers(0, 2), st.booleans()),
    st.tuples(st.just("hold"), _HOLDERS, st.integers(1, 3), st.booleans()),
    st.tuples(
        st.just("write"),
        _HOLDERS,
        st.sampled_from(sorted(_REPOSITORY_WRITES)),
        st.sampled_from(_REPOSITORY_WRITE_VERBS),
    ),
    st.tuples(
        st.just("list"),
        _OWNERS,
        st.none() | st.sampled_from(STATUSES),
        st.integers(0, 2),
        st.integers(1, 3),
    ),
)
# Two rows, both callers holding a copy of the first; some steps; one caller soft-deletes the
# row it holds; more steps. Everything readable is compared after the delete and at the end.
_REPOSITORY_HISTORIES = st.builds(
    lambda before, after: [
        ("create", OWNER, 0),
        ("create", STRANGER, 1),
        ("hold", "a", 1, False),
        ("hold", "b", 1, False),
        *before,
        ("write", "b", "delete", "update"),
        ("observe",),
        *after,
        ("observe",),
    ],
    st.lists(_REPOSITORY_STEP, max_size=4),
    st.lists(_REPOSITORY_STEP, max_size=6),
)


async def _everything_readable(repository: Any) -> list[Any]:
    """Every read the repository offers, over the whole key and id space the steps use."""
    seen: list[Any] = [await repository.list(limit=100), await repository.count()]
    for include_deleted in (False, True):
        for index in range(3):
            seen.append(await repository.get_by_key(f"k/{index}", include_deleted=include_deleted))
        for asset_id in range(1, 4):
            seen.append(await repository.get_by_id(asset_id, include_deleted=include_deleted))
    return seen


def _answer(result: Any, raised: BaseException | None) -> Any:
    """What a repository call answered, in a form the fake and the real one can be compared by."""
    if raised is not None:
        return type(raised).__name__
    if isinstance(result, list):
        return [_answer(item, None) for item in result]
    if isinstance(result, FileAsset):
        live = result.deleted_at is None
        return (result.id, result.owner_id, result.key, result.status, result.size, live)
    return result


class _RepositoryTwin:
    """The same repository calls sent to ``AssetTable`` and to the real repository on SQLite.

    Every real call runs in its own committed transaction; ``hold`` gives a caller a copy of a
    row (one per side), so its later writes can be stale.
    """

    def __init__(self, sessions: Any) -> None:
        self._fake = AssetTable()
        self._sessions = sessions
        self._held: dict[str, tuple[FileAsset, FileAsset]] = {}
        self._epoch = utcnow()

    async def _ask(self, call_fake: Callable, call_real: Callable | None = None) -> tuple:
        fake, fake_error = await outcome(call_fake(self._fake))
        real, real_error = await outcome(committed(self._sessions, call_real or call_fake))
        assert _answer(fake, fake_error) == _answer(real, real_error)
        return fake, real

    async def create(self, owner: int | None, index: int) -> None:
        created = self._epoch + timedelta(seconds=index % 2)  # ties in the sort key
        asset = FileAsset(
            id=None, owner_id=owner, key=f"k/{index}", created_at=created, updated_at=created
        )
        await self._ask(lambda repo: repo.create(replace(asset)))

    async def get(self, asset_id: int, include_deleted: bool) -> None:
        await self._ask(lambda repo: repo.get_by_id(asset_id, include_deleted=include_deleted))

    async def get_by_key(self, index: int, include_deleted: bool) -> None:
        await self._ask(lambda repo: repo.get_by_key(f"k/{index}", include_deleted=include_deleted))

    async def hold(self, holder: str, asset_id: int, include_deleted: bool) -> None:
        fake, real = await self._ask(
            lambda repo: repo.get_by_id(asset_id, include_deleted=include_deleted)
        )
        if fake is not None:
            self._held[holder] = (fake, real)

    async def write(self, holder: str, kind: str, verb: str) -> None:
        fake, real = self._held[holder]
        for copy in (fake, real):
            _REPOSITORY_WRITES[kind](copy)
        await self._ask(
            lambda repo: getattr(repo, verb)(fake), lambda repo: getattr(repo, verb)(real)
        )

    async def list(self, owner: int | None, status: str | None, skip: int, limit: int) -> None:
        await self._ask(
            lambda repo: repo.list(owner_id=owner, status=status, skip=skip, limit=limit)
        )
        await self._ask(lambda repo: repo.count(owner_id=owner, status=status))

    async def observe(self) -> None:
        await self._ask(_everything_readable)


# invariant [TESTED]: the in-memory AssetTable that the service-level properties of both files
# run against answers like the real SQLAlchemy repository on SQLite: for any sequence of create
# / get / get-by-key / list / count / update / either guarded update around a soft delete, with
# possibly stale copies held by two callers, both sides return the same rows, the same pages and
# the same errors (so the soft-delete filter, the owner filter, key uniqueness and the two
# guards, ``deleted_at IS NULL`` and ``status = 'pending'``, that the fake re-implements are the
# real ones). Not compared: the kind filter, and behaviour under concurrent transactions (the
# fake has none)
@hypothesis_settings(max_examples=15, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(steps=_REPOSITORY_HISTORIES)
async def test_asset_table_fake_answers_like_the_real_repository(
    sqlite_engine, steps: list[tuple]
) -> None:
    async with sqlite_engine() as engine:
        twin = _RepositoryTwin(async_sessionmaker(engine, expire_on_commit=False))
        for verb, *arguments in steps:
            await getattr(twin, verb)(*arguments)


# ---------------------------------------------------------------------------
# The idempotency-store fake against the real Redis store
# ---------------------------------------------------------------------------

_ADDRESS = {
    "scope": st.sampled_from(["scope-a", "scope-b"]),
    "key": st.sampled_from(["user:1:key-1", "user:2:key-1", "user:1:key-2"]),
}
_REQUEST_HASH = st.sampled_from(["hash-1", "hash-2"])
_STORE_CALLS = st.one_of(
    st.tuples(st.just("get"), st.fixed_dictionaries(_ADDRESS)),
    st.tuples(st.just("release"), st.fixed_dictionaries(_ADDRESS)),
    st.tuples(
        st.just("try_start"),
        st.fixed_dictionaries(
            {**_ADDRESS, "request_hash": _REQUEST_HASH, "ttl_seconds": st.just(30)}
        ),
    ),
    st.tuples(
        st.just("set_result"),
        st.fixed_dictionaries(
            {
                **_ADDRESS,
                "request_hash": _REQUEST_HASH,
                "payload": st.sampled_from([{}, {"id": 1}, {"id": 2}]),
                "ttl_seconds": st.just(60),
            }
        ),
    ),
)


# invariant [TESTED]: the in-memory IdemStore that the idempotency properties of both files run
# against answers like the real RedisIdempotencyStore, for any sequence of the port's four
# operations over 2 scopes x 3 store keys.
# real: RedisIdempotencyStore (key layout, SET NX as the lock, decoding of a stored result);
# modelled: the Redis client, a dict with NX and DEL (no expiry, no outage, no real Redis)
@given(calls=st.lists(_STORE_CALLS, max_size=12))
async def test_idem_store_fake_answers_like_the_real_redis_store(calls: list[tuple]) -> None:
    fake, real, cache = IdemStore(), RedisIdempotencyStore(), FlakyCache([])

    async def _client() -> FlakyCache:
        return cache

    with mock.patch.object(idempotency_store_module, "get_redis_client", _client):
        for verb, arguments in calls:
            modelled = await outcome(getattr(fake, verb)(**arguments))
            actual = await outcome(getattr(real, verb)(**arguments))
            assert _answer(*modelled) == _answer(*actual), (verb, arguments)


# ---------------------------------------------------------------------------
# Status machine
# ---------------------------------------------------------------------------


def _state(asset: FileAsset) -> tuple[str, bool]:
    return asset.status, asset.deleted_at is not None


def _reachable_states(mutators: list[str]) -> dict[tuple[str, bool], str]:
    """Close the consistent initial states under ``mutators``; map each state to how it is hit."""
    seen: dict[tuple[str, bool], str] = {}
    frontier = []
    for status in STATUSES:
        asset = World().table.seed(status=status)
        seen[_state(asset)] = f"new {status}"
        frontier.append(asset)
    while frontier:
        asset = frontier.pop()
        for name in mutators:
            successor = replace(asset)
            getattr(successor, name)()
            if _state(successor) not in seen:
                seen[_state(successor)] = f"{seen[_state(asset)]} -> {name}()"
                frontier.append(successor)
    return seen


def _zero_argument_methods(owner: type, names: Any) -> list[str]:
    methods = []
    for name in names:
        member = getattr(owner, name)
        if name.startswith("_") or not inspect.isfunction(member):
            continue
        required = [
            parameter
            for parameter in list(inspect.signature(member).parameters.values())[1:]
            if parameter.default is inspect.Parameter.empty
        ]
        if not required:
            methods.append(name)
    return sorted(methods)


def _disagreements(states: dict[tuple[str, bool], str]) -> dict[tuple[str, bool], str]:
    return {state: how for state, how in states.items() if (state[0] == "deleted") != state[1]}


# invariant [PROVED-EXHAUSTIVE; domain read from the class: one consistent asset per status,
# closed under every public method FileAsset defines that can be called without arguments
# (update_object_metadata therefore runs with its defaults only; belongs_to, a query that needs
# an argument, is the one method not run)]: "deleted" and ``deleted_at`` always agree; the
# repository filters on ``deleted_at`` while the service asks ``is_deleted()`` (status), so a
# disagreement would make the two layers see different assets
def test_status_and_deleted_at_agree_under_the_assets_own_transitions() -> None:
    own = _zero_argument_methods(FileAsset, vars(FileAsset))
    defined = {
        name
        for name, member in vars(FileAsset).items()
        if inspect.isfunction(member) and not name.startswith("_")
    }
    assert defined - set(own) == {"belongs_to"}
    assert _disagreements(_reachable_states(own)) == {}


# invariant [COUNTEREXAMPLE; latent, no caller today]: the same agreement over every public
# mutator the entity exposes, inherited ones included (BaseEntity.restore() itself is deliberate
# and pinned by tests/test_base_entity.py::test_base_entity_touch_and_soft_delete; what is
# missing is a FileAsset override that also resets the status)
@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="counterexample: inherited restore() clears deleted_at but leaves status='deleted'",
)
def test_status_and_deleted_at_agree_under_every_public_mutator() -> None:
    public = _zero_argument_methods(FileAsset, dir(FileAsset))
    assert _disagreements(_reachable_states(public)) == {}


_STORED = {"none": None, "compliant": 10, "oversized": 11}
_EXTRA_ARGUMENTS = {"key": None, "method": "PUT", "expires_in": 600}


def _asset_operations() -> list[str]:
    """Public service coroutines that act on one asset on behalf of one user."""
    names = []
    for name, method in inspect.getmembers(FileAssetApplicationService, inspect.isfunction):
        parameters = set(inspect.signature(method).parameters)
        if not name.startswith("_") and {"asset_id", "owner_id"} <= parameters:
            names.append(name)
    return names


async def _apply(operation: str, status: str, stored: str) -> SimpleNamespace:
    """Run one operation as the owner on an asset in the given state; report what changed."""
    world = World()
    asset = world.table.seed(status=status, metadata={"expected_size": 10})
    if _STORED[stored] is not None:
        world.put_object(asset.key, size=_STORED[stored])
    before = replace(world.table.rows[asset.id])

    method = getattr(world.service, operation)
    arguments = {"asset_id": asset.id, "owner_id": OWNER}
    for name in inspect.signature(method).parameters:
        if name not in arguments:
            arguments[name] = _EXTRA_ARGUMENTS[name]
    _, raised = await outcome(method(**arguments))

    after = world.table.rows[asset.id]
    return SimpleNamespace(
        label=(status, stored, operation),
        before=before,
        after=after,
        raised=raised,
        object_kept=(asset.key in world.objects) == (_STORED[stored] is not None),
        minted=world.minted,
    )


def _check_transition(step: SimpleNamespace) -> None:
    status, stored, operation = step.label
    after = step.after.status
    assert (after == "deleted") == (step.after.deleted_at is not None), step.label
    assert step.raised is None or isinstance(step.raised, BusinessException), step.label
    if status == "deleted":  # terminal: nothing an owner can call changes or reads it
        assert step.after == step.before and step.raised is not None, step.label
    if after == "active" and status != "active":  # the only way in is a compliant confirm
        assert (operation, stored) == ("confirm_direct_upload", "compliant"), step.label
    if status != "pending":  # no way back
        assert after != "pending", step.label
    if after != status and after == "deleted":
        rejected = (operation, stored) == ("confirm_direct_upload", "oversized")
        assert operation == "soft_delete" or rejected, step.label
    if not step.object_kept:  # only a rejecting confirm removes an object
        assert (operation, stored) == ("confirm_direct_upload", "oversized"), step.label
    if step.minted:  # write URLs exist only while the upload is open
        assert (operation, status) == ("generate_upload_presign", "pending"), step.label


# invariant [TESTED; exhaustive over every status (read from the entity) x 3 hand-picked object
# states (none / compliant / oversized) x every per-asset service operation (read from the
# service class)]: the asset status machine: "deleted" is terminal, only a confirm of a compliant
# object activates, nothing returns to "pending", only a rejecting confirm removes an object, and
# write URLs are minted only for pending assets.
# real: FileAssetApplicationService; modelled: repository (AssetTable) and storage port (World)
async def test_every_service_operation_respects_the_status_machine() -> None:
    operations = _asset_operations()
    assert {"confirm_direct_upload", "soft_delete", "generate_upload_presign"} <= set(operations)
    for status in STATUSES:
        for stored in _STORED:
            for operation in operations:
                _check_transition(await _apply(operation, status, stored))


# invariant [TESTED; exhaustive over every status x 3 hand-picked object states]: the outcome
# of a confirm is a function of the state alone; in particular a confirm never takes an asset
# out of "active" whatever its object looks like (an object that breaks the presign policy is
# refused either way, the clean-up is for pending uploads only), and a missing object leaves
# the asset pending for a later retry.
# real: FileAssetApplicationService; modelled: repository (AssetTable) and storage port (World)
async def test_confirm_outcomes_by_state() -> None:
    expected = {
        ("pending", "none"): (FileNotUploadedException, "pending"),
        ("pending", "compliant"): (None, "active"),
        ("pending", "oversized"): (FileTooLargeException, "deleted"),
        ("active", "none"): (FileNotUploadedException, "active"),
        ("active", "compliant"): (None, "active"),
        ("active", "oversized"): (FileTooLargeException, "active"),
        ("deleted", "none"): (FileAssetNotFoundException, "deleted"),
        ("deleted", "compliant"): (FileAssetNotFoundException, "deleted"),
        ("deleted", "oversized"): (FileAssetNotFoundException, "deleted"),
    }
    assert set(expected) == {(status, stored) for status in STATUSES for stored in _STORED}
    for (status, stored), (error, final) in expected.items():
        step = await _apply("confirm_direct_upload", status, stored)
        assert type(step.raised) is (error or type(None)), step.label
        assert step.after.status == final, step.label


# invariant [TESTED; one relay upload larger than the presign limit]: confirming never takes
# an asset out of "active" and never touches its object or its record. A relay upload is not
# bound by the presign policy, so re-applying that policy on /storage/complete used to delete
# the asset and its object; the answer is still the refusal, the clean-up is now for pending
# uploads only.
# real: FileAssetApplicationService; modelled: repository (AssetTable) and storage port (World)
async def test_confirm_never_destroys_an_active_asset() -> None:
    world = World()
    with storage_settings(presign_max_size=4):  # stands in for a relay upload > 100 MB
        relayed = await world.service.relay_upload_stream(
            user_id=OWNER, file_stream=aiter_chunks([b"12345"]), filename="a.bin", kind="uploads"
        )
        assert relayed.file_status == "active"
        before = (deepcopy(world.table.rows[relayed.file_id]), dict(world.objects))

        _, error = await outcome(
            world.service.confirm_direct_upload(asset_id=relayed.file_id, owner_id=OWNER)
        )

    assert isinstance(error, FileTooLargeException)
    assert (world.table.rows[relayed.file_id], world.objects) == before
    assert before[0].status == "active" and relayed.key in before[1]


# ---------------------------------------------------------------------------
# Concurrency: confirm / delete
# ---------------------------------------------------------------------------

_CONFIRM, _DELETE = "confirm", "delete"
_TASK_SETS = [
    (_CONFIRM, _DELETE),
    (_CONFIRM, _CONFIRM),
    (_CONFIRM, _CONFIRM, _DELETE),
    (_CONFIRM, _DELETE, _DELETE),
]


def _asset_race(tasks: tuple[str, ...], stored: str) -> Callable[[], Race]:
    def build() -> Race:
        world = World(pause_here)
        asset = world.table.seed(status="pending", metadata={"expected_size": 10})
        if _STORED[stored] is not None:
            world.put_object(asset.key, size=_STORED[stored])
        calls = {
            _CONFIRM: lambda: world.service.confirm_direct_upload(
                asset_id=asset.id, owner_id=OWNER
            ),
            _DELETE: lambda: world.service.soft_delete(asset.id, owner_id=OWNER),
        }
        return Race([calls[task]() for task in tasks], world)

    return build


def _check_quiescent(race: Race, tasks: tuple[str, ...], stored: str, trace: Any) -> None:
    world = race.world
    row = world.table.rows[1]
    label = (tasks, stored, trace)
    confirms = [index for index, task in enumerate(tasks) if task == _CONFIRM]
    deletes = [index for index, task in enumerate(tasks) if task == _DELETE]

    assert len(race.results) + len(race.errors) == len(tasks), label
    assert world.storage_calls_inside_uow == [], label
    assert (row.status == "deleted") == (row.deleted_at is not None), label
    if row.status == "active":
        assert world.objects, label
    if deletes:  # nothing undoes a delete; a delete only fails because the asset is gone
        assert row.status == "deleted", label
        for index in deletes:
            if index in race.errors:
                assert isinstance(race.errors[index], FileAssetAlreadyDeletedException), label
        assert any(index in race.results for index in deletes) or stored == "oversized", label
        return
    expected = {"compliant": "active", "oversized": "deleted", "none": "pending"}[stored]
    assert row.status == expected, label
    assert (len(world.objects) == 1) == (stored == "compliant"), label
    assert all((index in race.results) == (stored == "compliant") for index in confirms), label


# invariant [PROVED-MODEL]: for every interleaving of up to three concurrent confirm/delete
# requests on one pending asset (statement-atomic store; bounds: the task sets below x three
# stored-object states): a successful delete is final, status and deleted_at agree, an active row
# always has its object, concurrent confirms converge on one outcome, and no task ever calls
# storage while its own unit of work is open.
# real: FileAssetApplicationService; modelled: repository (AssetTable, one atomic step per call)
# and storage port. The SQL guard itself is exercised on the real repository by
# test_a_guarded_write_never_changes_a_deleted_row in the bugs file
def test_concurrent_confirms_and_deletes_always_converge() -> None:
    explored = 0
    for tasks in _TASK_SETS:
        for stored in _STORED:
            for race, trace in explore(_asset_race(tasks, stored)):
                _check_quiescent(race, tasks, stored, trace)
                explored += 1
    assert explored > 1000


def _stale_confirm_race() -> Race:
    """A confirm that meets an oversized object, racing a compliant re-upload and its confirm."""
    world = World(pause_here)
    asset = world.table.seed(status="pending", metadata={"expected_size": 10})
    world.put_object(asset.key, size=_STORED["oversized"])

    async def reupload_then_confirm() -> Any:
        await pause_here()
        world.put_object(asset.key, size=_STORED["compliant"])  # the signed URL is still valid
        return await world.service.confirm_direct_upload(asset_id=asset.id, owner_id=OWNER)

    first = world.service.confirm_direct_upload(asset_id=asset.id, owner_id=OWNER)
    return Race([first, reupload_then_confirm()], world)


# invariant [PROVED-MODEL]: an upload whose confirm succeeded stays, whatever another confirm of
# the same asset does. For every interleaving of a confirm that met a non-compliant object with
# the owner's compliant re-upload and the confirm of that re-upload (bounds: these two requests
# on one pending asset, statement-atomic store): when a confirm answered 200 the asset is active
# and its object is there; when none did, the asset is deleted, as the rejecting confirm
# decided. The rejecting confirm used to clean up from what it had read earlier; it now removes
# the object only after its own guarded write moved the row from pending to deleted.
# real: FileAssetApplicationService; modelled: repository (AssetTable, one atomic step per call)
# and storage port. The SQL guard itself is exercised on the real repository by
# test_a_rejecting_write_only_changes_a_row_that_is_still_pending
def test_a_confirmed_upload_survives_a_stale_confirm() -> None:
    survived = 0
    schedules = list(explore(_stale_confirm_race))
    for race, trace in schedules:
        row = race.world.table.rows[1]
        assert race.world.storage_calls_inside_uow == [], trace
        if race.results:  # the first confirm can succeed too, when it only saw the re-upload
            assert row.status == "active" and race.world.objects, trace
        else:
            assert (row.status, row.deleted_at is not None) == ("deleted", True), trace
        if isinstance(race.errors.get(0), FileTooLargeException) and 1 in race.results:
            survived += 1  # the shape that used to lose the file: rejected first, confirmed second
    assert survived > 0 and len(schedules) > 100


_STALE_WRITES: dict[str, Callable[[FileAsset], None]] = {
    "pending": lambda asset: None,
    "active": FileAsset.mark_active,
    "deleted": FileAsset.mark_deleted,
}


async def _reject_a_stale_copy(
    sessions: Any, key: str, change: Callable[[FileAsset], None]
) -> tuple[bool, FileAsset]:
    """Read a new pending row, let another request commit ``change``, then reject the old copy.

    Returns whether the rejecting write was applied, and the row as stored afterwards.
    """
    now = utcnow()
    fresh = FileAsset(key=key, owner_id=OWNER, created_at=now, updated_at=now)
    created = await committed(sessions, lambda repo: repo.create(fresh))
    stale = await committed(sessions, lambda repo: repo.get_by_id(created.id))
    other = replace(stale)
    change(other)
    await committed(sessions, lambda repo: repo.update(other))

    stale.mark_deleted()
    applied = await committed(sessions, lambda repo: repo.update_if_pending(stale))
    row = await committed(sessions, lambda repo: repo.get_by_id(created.id, include_deleted=True))
    return applied, row


# invariant [TESTED; exhaustive over every status (read from the entity) the row can have moved
# to since it was read]: the guarded write behind a rejection changes a row only while it is
# still pending. A request holds a copy of a pending row; another request commits a change of
# status; the first then writes its copy back as deleted with ``update_if_pending``: the write
# is applied exactly when the stored row was still pending, and otherwise the row stays as the
# other request left it.
# real: SQLAlchemy repository and SQL on SQLite, every statement its own committed transaction
# (this checks the WHERE clause, not what two open PostgreSQL transactions see of each other)
async def test_a_rejecting_write_only_changes_a_row_that_is_still_pending(sqlite_engine) -> None:
    assert set(_STALE_WRITES) == set(STATUSES)
    async with sqlite_engine() as engine:
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        for stored, change in _STALE_WRITES.items():
            applied, row = await _reject_a_stale_copy(sessions, f"k/{stored}", change)
            assert applied is (stored == "pending"), stored
            assert row.status == ("deleted" if applied else stored), stored
            assert (row.deleted_at is not None) == (row.status == "deleted"), stored
        missing = FileAsset(id=10**6, key="k/missing", owner_id=OWNER)
        assert await committed(sessions, lambda repo: repo.update_if_pending(missing)) is False


# ---------------------------------------------------------------------------
# Concurrency: idempotent presign
# ---------------------------------------------------------------------------


def _presign_race(filenames: tuple[str, ...], failures: int) -> Callable[[], Race]:
    def build() -> Race:
        store = IdemStore(pause_here)
        errors = [_INJECTED] * failures
        files = ScriptedFiles(errors, pause_here)
        tasks = [presign(store, files, filename=name) for name in filenames]
        return Race(tasks, SimpleNamespace(store=store, files=files, current=None))

    return build


_PRESIGN_RACES = [
    (filenames, failures)
    for filenames in (("a.txt", "a.txt"), ("a.txt", "b.txt"))
    for failures in (0, 1, 2)
]
_INJECTED = FileTooLargeException(size=2, max_size=1)
_REFUSALS = {"idempotency.in_progress", "idempotency.key.reused", _INJECTED.message_key}


# invariant [PROVED-MODEL]: for every interleaving of two presign requests that share one user
# and one Idempotency-Key, through the real route handler (bounds: 2 requests, same or different
# body, 0-2 injected failures, atomic store operations, no lock expiry, no store outage): the two
# executions never overlap, no lock survives the requests, every request ends as a success or a
# known refusal, and every success names a file that an execution really created.
# real: route handler, IdempotencyContext, IdempotencyService; modelled: the idempotency store
# (IdemStore: GET / SET NX / SET / DEL, each atomic) and the file service (ScriptedFiles)
def test_concurrent_presigns_never_overlap_and_never_leak_the_lock() -> None:
    explored = 0
    for filenames, failures in _PRESIGN_RACES:
        for race, trace in explore(_presign_race(filenames, failures)):
            world = race.world
            label = (filenames, failures, trace)
            created = set(range(1, len(world.files.executed) + 1))

            assert world.files.max_in_flight <= 1, label
            assert world.store.locks == set(), label
            assert len(race.results) + len(race.errors) == 2, label
            assert {error.message_key for error in race.errors.values()} <= _REFUSALS, label
            assert {response.data.file.id for response in race.results.values()} <= created, label
            if not failures:
                assert race.results, label
            explored += 1
    assert explored > 500


# invariant [PROVED-MODEL]: one Idempotency-Key runs its side effect exactly once, however two
# requests carrying it interleave (bounds: 2 requests, same or different body, no failure, atomic
# store operations, no lock expiry, no store outage). decide() used to read the result only
# before taking the lock, so a request that read "no result" just before the first one finished
# ran again; it now reads again once it holds the lock.
# real: route handler, IdempotencyContext, IdempotencyService; modelled: the idempotency store
# (IdemStore) and the file service (ScriptedFiles)
def test_one_idempotency_key_executes_at_most_once() -> None:
    for filenames in (("a.txt", "a.txt"), ("a.txt", "b.txt")):
        for race, trace in explore(_presign_race(filenames, 0)):
            assert len(race.world.files.executed) == 1, (filenames, trace)


class _ResultLandsBeforeTheLock(IdemStore):
    """The first request stores its result and frees the lock just after this one's first read."""

    async def try_start(self, *, scope: str, key: str, request_hash: str, ttl_seconds: int) -> bool:
        await self.set_result(
            scope=scope, key=key, request_hash="first", payload={"id": 1}, ttl_seconds=ttl_seconds
        )
        return await super().try_start(
            scope=scope, key=key, request_hash=request_hash, ttl_seconds=ttl_seconds
        )


# invariant [TESTED]: a request that takes the lock and then finds a stored result does not
# execute and gives the lock back: the same body replays the result, another body is refused as
# a reused key (2 cases: the result arrives between the first read and the lock)
@pytest.mark.parametrize("request_hash", ["first", "second"])
async def test_a_result_found_after_taking_the_lock_is_replayed(request_hash: str) -> None:
    store = _ResultLandsBeforeTheLock()
    service = IdempotencyService(store=store)

    decision, raised = await outcome(
        service.decide(scope="scope", subject="user:1", key="retry-key", request_hash=request_hash)
    )

    assert store.locks == set()
    if request_hash == "first":
        assert decision == IdempotencyDecision(execute=False, payload={"id": 1})
    else:
        assert getattr(raised, "message_key", None) == "idempotency.key.reused"


class _LockCannotBeGivenBack(_ResultLandsBeforeTheLock):
    """The store goes away right after the result was read back: the release fails."""

    async def release(self, *, scope: str, key: str) -> None:
        raise RuntimeError("store is down")


# invariant [TESTED]: once the stored result has been read, a lock that cannot be given back does
# not change the answer. The request still replays (or is refused as a reused key) and the lock
# is left to its TTL; letting the failure out would make the route fall back to executing, a
# second time (2 cases)
@pytest.mark.parametrize("request_hash", ["first", "second"])
async def test_a_lock_that_cannot_be_released_does_not_lose_the_stored_result(
    request_hash: str,
) -> None:
    store = _LockCannotBeGivenBack()
    service = IdempotencyService(store=store)

    decision, raised = await outcome(
        service.decide(scope="scope", subject="user:1", key="retry-key", request_hash=request_hash)
    )

    if request_hash == "first":
        assert decision == IdempotencyDecision(execute=False, payload={"id": 1})
    else:
        assert getattr(raised, "message_key", None) == "idempotency.key.reused"


# ---------------------------------------------------------------------------
# Sequential idempotent presign through the real route and service
# ---------------------------------------------------------------------------


class _AuditedWorld(World):
    """World that checks, at mint time, that a write URL only targets an open upload."""

    async def generate_presigned_url(self, key: str, *args: Any, **kwargs: Any) -> Any:
        if kwargs.get("method") in {"PUT", "POST"}:
            statuses = {row.status for row in self.table.rows.values() if row.key == key}
            assert statuses <= {"pending"}, f"write URL minted for a {statuses} asset"
        return await super().generate_presigned_url(key, *args, **kwargs)


_PRESIGN_STEP = st.tuples(
    st.just("presign"),
    st.sampled_from([OWNER, STRANGER]),
    st.none() | st.sampled_from(["retry-key-1", "retry-key-2"]),
    st.sampled_from(["a.txt", "b.txt"]),
)
_ASSET_STEP = st.tuples(st.sampled_from(["confirm", "delete"]), st.integers(0, 5))


async def _close_upload(world: World, verb: str, pick: int) -> None:
    """Confirm or delete one existing asset as its owner (no-op while there are none)."""
    rows = list(world.table.rows.values())
    if not rows:
        return
    row = rows[pick % len(rows)]
    if verb == "confirm":
        world.put_object(row.key, size=1)
        await outcome(world.service.confirm_direct_upload(asset_id=row.id, owner_id=row.owner_id))
    else:
        await outcome(world.service.soft_delete(row.id, owner_id=row.owner_id))


async def _presign_step(
    world: World, store: IdemStore, records: dict, user_id: int, key: str | None, filename: str
) -> None:
    rows_before = len(world.table.rows)
    response, raised = await outcome(
        presign(store, world.service, user_id=user_id, key=key, filename=filename)
    )
    known = records.get((user_id, key)) if key else None
    if known is None:  # first use of this key by this user (or no key): a fresh upload
        assert raised is None and len(world.table.rows) == rows_before + 1
        assert world.table.rows[response.data.file.id].owner_id == user_id
        if key:
            records[(user_id, key)] = (filename, response.data.file.id)
        return
    assert len(world.table.rows) == rows_before  # a replay never creates an asset
    if known[0] != filename:
        assert getattr(raised, "message_key", None) == "idempotency.key.reused"
    elif world.table.rows[known[1]].status == "pending":
        assert raised is None and response.data.file.id == known[1]
    else:
        assert isinstance(raised, FileUploadClosedException)


# invariant [TESTED]: sequential idempotency law of POST /storage/presign-upload (real route
# handler, real service, in-memory store): per user, same key + same body replays the same file
# without creating anything; same key + different body is refused; another user's identical key
# is independent; once the upload is confirmed or deleted a replay is refused; and a write URL
# is never minted for an asset that is no longer pending.
# real: route handler, idempotency context and service, FileAssetApplicationService; modelled:
# idempotency store (IdemStore), repository (AssetTable) and storage port (World)
@given(steps=st.lists(_PRESIGN_STEP | _ASSET_STEP, max_size=10))
async def test_presign_replays_follow_the_idempotency_law(steps: list[tuple]) -> None:
    world, store = _AuditedWorld(), IdemStore()
    records: dict[tuple[int, str], tuple[str, int]] = {}

    for step in steps:
        if step[0] == "presign":
            await _presign_step(world, store, records, *step[1:])
        else:
            await _close_upload(world, *step)
        assert store.locks == set()

    keys = [row.key for row in world.table.rows.values()]
    assert len(set(keys)) == len(keys)


_VISIBLE = st.characters(min_codepoint=33, max_codepoint=126)


# invariant [TESTED]: an accepted Idempotency-Key is 8-128 visible ASCII characters and equals
# the trimmed header; anything else is refused with ValueError (never another exception)
@given(header=st.text(max_size=140) | st.text(_VISIBLE, min_size=1, max_size=140))
def test_idempotency_key_validation_is_total(header: str) -> None:
    trimmed = header.strip()
    acceptable = 8 <= len(trimmed) <= 128 and all(33 <= ord(char) <= 126 for char in trimmed)
    if acceptable:
        assert validate_idempotency_key(header) == trimmed
    else:
        with pytest.raises(ValueError):
            validate_idempotency_key(header)


_IDEMPOTENCY_KEYS = st.text(_VISIBLE, min_size=8, max_size=20)
_SUBJECTS = st.tuples(st.integers(1, 2**31 - 1), _IDEMPOTENCY_KEYS)


# invariant [TESTED]: within one scope, distinct (user, Idempotency-Key) pairs never share a
# lock or a result entry in Redis, and no lock entry collides with a result entry (the key may
# itself contain ':' and digits, so this is not obvious from the format string)
@given(first=_SUBJECTS, second=_SUBJECTS)
def test_redis_idempotency_entries_never_collide(first: tuple, second: tuple) -> None:
    store = RedisIdempotencyStore()
    scope = "storage:presign-upload"
    names = [_store_key(f"user:{user_id}", key) for user_id, key in (first, second)]
    locks = [store._lock_key(scope, name) for name in names]
    results = [store._result_key(scope, name) for name in names]

    assert (locks[0] == locks[1]) == (first == second)
    assert (results[0] == results[1]) == (first == second)
    assert not set(locks) & set(results)


# ---------------------------------------------------------------------------
# Middleware hooks
# ---------------------------------------------------------------------------

_OPERATION = {"before": "before_upload", "provider": "upload", "after": "after_upload"}


class _LoggedProvider(_FakeProvider):
    def __init__(self, events: list, error: Exception | None) -> None:
        super().__init__(error)
        self._events = events

    async def upload(self, file: bytes, key: str, metadata=None, content_type=None):
        self._events.append(("provider", "upload"))
        return await super().upload(file, key, metadata, content_type)


def _expected_hooks(names: list[str], site: tuple[str, int] | None) -> list[tuple[str, str]]:
    """before* (in order) -> provider -> after* (in order); any failure -> every on_error."""
    phase, index = site or (None, len(names))
    befores = names[: index + 1] if phase == "before" else names
    events = [(name, "before") for name in befores]
    if phase != "before":
        events.append(("provider", "upload"))
    if phase in (None, "after"):
        events += [(name, "after") for name in names[: index + 1]]
    if phase is not None:
        events += [(name, "on_error") for name in names]
    return events


async def _run_hooks(count: int, site: tuple[str, int] | None) -> None:
    events: list[tuple] = []
    error = RuntimeError("injected")
    names = [f"m{index}" for index in range(count)]
    middlewares = [
        _RecordingMiddleware(
            name,
            events,
            fail_before=error if site == ("before", index) else None,
            fail_after=error if site == ("after", index) else None,
        )
        for index, name in enumerate(names)
    ]
    provider = _LoggedProvider(events, error if site == ("provider", 0) else None)

    result, raised = await outcome(
        MiddlewareStorage(provider, middlewares).upload(b"data", "k/a.bin", None, "text/plain")
    )

    label = (count, site)
    assert [event[:2] for event in events] == _expected_hooks(names, site), label
    assert (raised is error) if site else (raised is None and result.key == "k/a.bin"), label
    for event in events:
        if event[1] == "on_error":
            assert event[2] is error and event[3] == _OPERATION[site[0]], label


# invariant [TESTED; exhaustive over stacks of 0-3 middlewares (depth chosen by hand) x every
# place a failure can occur: each before hook, the provider, each after hook]: hooks run in
# order, the provider is called at most once and only after every before hook, and on failure
# every middleware's on_error is called exactly once with the original error, which the caller
# then receives. real: MiddlewareStorage; modelled: the middlewares and the provider
async def test_upload_hooks_run_exactly_once_on_every_path() -> None:
    cases = 0
    for count in range(4):
        sites: list[tuple[str, int] | None] = [None, ("provider", 0)]
        sites += [(phase, index) for phase in ("before", "after") for index in range(count)]
        for site in sites:
            await _run_hooks(count, site)
            cases += 1
    assert cases == 20


# ---------------------------------------------------------------------------
# Relay upload bounds and keys
# ---------------------------------------------------------------------------

_PART = 8


# invariant [TESTED]: with validation enabled, a relay upload never stores more than
# ``max_file_size`` bytes: an over-limit stream is refused with nothing left behind (no object,
# no open multipart session, no row), and a stream of exactly the limit is accepted whole.
# real: service, port adapter, MiddlewareStorage; modelled: multipart backend and repository
@given(chunks=st.lists(st.binary(max_size=2 * _PART), max_size=6), limit=st.integers(1, 40))
async def test_relay_upload_never_stores_more_than_the_configured_maximum(
    chunks: list[bytes], limit: int
) -> None:
    provider = RecordingMultipart()
    provider.config = StorageConfig(type=StorageType.LOCAL)
    world = World()
    port = StorageProviderPortAdapter(MiddlewareStorage(provider, [LoggingMiddleware()]))
    service = FileAssetApplicationService(uow_factory=world.uow, storage=port)
    data = b"".join(chunks)

    limits = storage_settings(validation_enabled=True, max_file_size=limit, allowed_types=None)
    with limits, mock.patch.object(storage_port_module, "_PART_SIZE", _PART):
        result, raised = await outcome(
            service.relay_upload_stream(
                user_id=OWNER, file_stream=aiter_chunks(chunks), filename="a.bin", kind="uploads"
            )
        )

    sent = sum(len(part) for parts in provider.sessions.values() for part in parts)
    assert sent + sum(map(len, provider.plain_uploads)) <= limit
    if len(data) > limit:
        assert isinstance(raised, FileTooLargeException) and world.table.rows == {}
        assert provider.plain_uploads == []
        assert [verb for verb, _ in provider.closed] == ["aborted"] * len(provider.sessions)
    else:
        assert raised is None and result.size == len(data)
        assert [row.size for row in world.table.rows.values()] == [len(data)]


_SEGMENT = st.text(st.characters(exclude_categories=["Cs"]), max_size=12)


# invariant [TESTED]: the client's filename can only ever contribute the extension of the final
# path segment of a storage key: the key is exactly date/kind/user/uuid+ext, the extension never
# contains '/', and two keys built from the same inputs differ
@given(stem=_SEGMENT, extension=_SEGMENT, directory=_SEGMENT, user_id=st.integers(1, 2**31 - 1))
def test_a_filename_cannot_add_path_segments_to_a_storage_key(
    stem: str, extension: str, directory: str, user_id: int
) -> None:
    filename = f"{directory}/{stem}.{extension}"
    _, ext = os.path.splitext(filename)

    first = build_storage_key(kind="uploads", user_id=str(user_id), ext=ext)
    second = build_storage_key(kind="uploads", user_id=str(user_id), ext=ext)

    year, month, day, kind, owner, name = first.split("/")
    assert (len(year), len(month), len(day)) == (4, 2, 2)
    assert (kind, owner) == ("uploads", str(user_id))
    assert name[36:] == ext and len(name[:36].split("-")) == 5
    assert first != second


# invariant [TESTED]: a Content-Disposition built from any filename is a single header line (no
# CR/LF) with exactly the two delimiting double quotes
@given(filename=st.text(max_size=40), mode=st.sampled_from(["inline", "attachment"]))
async def test_content_disposition_is_a_single_well_delimited_line(
    filename: str, mode: str
) -> None:
    world = World()
    asset = world.table.seed(status="active", original_filename="stored.bin")

    await world.service.generate_access_url_for_asset(
        asset=asset, expires_in=600, filename=filename, disposition_mode=mode
    )

    header = world.minted[-1]["disposition"]
    assert "\r" not in header and "\n" not in header
    assert header.startswith(f'{mode}; filename="') and header.endswith('"')
    assert header.count('"') == 2


# ---------------------------------------------------------------------------
# Repository on a real (SQLite) database
# ---------------------------------------------------------------------------

_ROWS = st.lists(
    st.tuples(
        st.sampled_from([None, 1, 2]),
        st.sampled_from(STATUSES),
        st.integers(0, 2),  # created_at offset in seconds, so ties occur
    ),
    max_size=10,
)


def _as_asset(index: int, owner_id: int | None, status: str, offset: int) -> FileAsset:
    created = World().table.seed(status=status, owner_id=owner_id, key=f"k/{index}")
    created.id = None
    created.created_at = created.created_at.replace(microsecond=0, second=offset)
    return created


# invariant [TESTED]: listing through the real repository: for any rows, owner filter and page
# size, the pages partition exactly the owner's live rows (nothing lost, nothing repeated, no
# soft-deleted or foreign row), in newest-first order, and count() equals the number listed
@hypothesis_settings(max_examples=15, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(rows=_ROWS, owner=st.sampled_from([1, 2]), page_size=st.integers(1, 4))
async def test_repository_pages_partition_the_owners_live_rows(
    sqlite_session, rows: list[tuple], owner: int, page_size: int
) -> None:
    async with sqlite_session() as session:
        repository = SQLAlchemyFileAssetRepository(session)
        stored = [await repository.create(_as_asset(i, *row)) for i, row in enumerate(rows)]
        live = [row for row in stored if row.owner_id == owner and row.deleted_at is None]

        listed: list[FileAsset] = []
        while True:
            page = await repository.list(owner_id=owner, skip=len(listed), limit=page_size)
            listed += page
            if len(page) < page_size:
                break

        assert sorted(row.id for row in listed) == sorted(row.id for row in live)
        order = [(row.created_at, row.id) for row in listed]
        assert order == sorted(order, reverse=True)
        assert await repository.count(owner_id=owner) == len(live)


@asynccontextmanager
async def _database_backed_client(sqlite_engine: Any) -> AsyncIterator[AsyncClient]:
    """HTTP client whose service uses the real unit of work and repository on SQLite."""
    async with sqlite_engine() as engine:
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        service = FileAssetApplicationService(
            uow_factory=lambda **kwargs: SQLAlchemyUnitOfWork(session_factory=sessions, **kwargs),
            storage=World(),
        )
        transport = ASGITransport(app=_app(service, OWNER), raise_app_exceptions=False)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            yield client


# invariant [TESTED; the three requests below, at the first values PostgreSQL's INTEGER cannot
# hold and the first ones SQLite's cannot, above and below]: an integer the database cannot
# hold is refused at the route (422) instead of failing in the driver. Mechanism: ids are
# `ResourceId`, `page` is `PageNumber`, the confirm body's `id` is bounded by DB_INT_MIN and
# DB_INT_MAX; the largest and the smallest id that fit are still an ordinary 404. The same
# bounds on every route of the app are asserted statically in
# test_property_contracts_invariants.py.
async def test_out_of_range_integers_are_refused_not_crashed(sqlite_engine) -> None:
    async with _database_backed_client(sqlite_engine) as client:
        for huge in (2**31, 2**63, -(2**31) - 1, -(2**63) - 1):
            responses = [
                await client.get(f"{API_PREFIX}/files/{huge}"),
                await client.get(f"{API_PREFIX}/files", params={"page": huge}),
                await client.post(f"{API_PREFIX}/storage/complete", json={"id": huge}),
            ]
            assert [response.status_code for response in responses] == [422, 422, 422], huge
        for fits in (2**31 - 1, -(2**31)):
            responses = [
                await client.get(f"{API_PREFIX}/files/{fits}"),
                await client.post(f"{API_PREFIX}/storage/complete", json={"id": fits}),
            ]
            assert [response.status_code for response in responses] == [404, 404], fits


# invariant [TESTED; the two text filters of the listing]: a NUL character in a filter that is
# compared with a text column is a 422 (PostgreSQL refuses NUL in a text parameter, a 500 there
# before the check; SQLite, which this test runs on, would simply find nothing).
async def test_a_nul_in_a_listing_filter_is_refused(sqlite_engine) -> None:
    async with _database_backed_client(sqlite_engine) as client:
        for name in ("kind", "status"):
            refused = await client.get(f"{API_PREFIX}/files", params={name: "a\x00b"})
            plain = await client.get(f"{API_PREFIX}/files", params={name: "ab"})
            assert (refused.status_code, plain.status_code) == (422, 200), name


# ---------------------------------------------------------------------------
# Local provider: containment
# ---------------------------------------------------------------------------

_SECRET = b"outside-the-root"


@contextmanager
def _sandbox() -> Iterator[SimpleNamespace]:
    """``top/root`` is the storage root; ``top/outside/secret.txt`` must stay untouched.

    ``root/link`` is a symlink to ``outside`` (as an operator might leave behind).
    """
    with tempfile.TemporaryDirectory() as top:
        top_path = pathlib.Path(top).resolve()
        root, outside = top_path / "root", top_path / "outside"
        outside.mkdir()
        (outside / "secret.txt").write_bytes(_SECRET)
        provider = LocalProvider(StorageConfig(type=StorageType.LOCAL, local_base_path=str(root)))
        (root / "link").symlink_to(outside, target_is_directory=True)
        yield SimpleNamespace(top=top_path, root=root, outside=outside, provider=provider)


def _outside_tree(box: SimpleNamespace) -> dict[str, bytes | None]:
    """Everything under ``top`` that is not inside the storage root: path -> content."""
    tree: dict[str, bytes | None] = {}
    for path in box.top.rglob("*"):
        if box.root != path and box.root not in path.parents:
            tree[str(path.relative_to(box.top))] = path.read_bytes() if path.is_file() else None
    return tree


_HOSTILE_SEGMENTS = [
    "..",
    ".",
    "",
    "a",
    "outside",
    "secret.txt",
    "link",
    "root",
    "..\\",
    "%2e%2e",
    "\x00",
    "a\x00b",
    "~",
    "‥",  # two-dot leader: must not be folded into ".."
    "x" * 300,
]
_HOSTILE_KEYS = st.builds(
    lambda prefix, segments: prefix + "/".join(segments),
    st.sampled_from(["", "/", "//", "../", "/..//", "link/"]),
    st.lists(st.sampled_from(_HOSTILE_SEGMENTS), min_size=1, max_size=5),
)


def _plain_operations(provider: LocalProvider, key: str, other: str) -> dict[str, Callable]:
    """One call per provider method that takes a caller-chosen key (multipart handled apart)."""

    async def _stream() -> bytes:
        return b"".join([chunk async for chunk in provider.stream_download(key)])

    return {
        "upload": lambda: provider.upload(b"new", key, {"a": "b"}, "text/plain"),
        "download": lambda: provider.download(key),
        "stream_download": _stream,
        "delete": lambda: provider.delete(key),
        "exists": lambda: provider.exists(key),
        "list_objects": lambda: provider.list_objects(key),
        "get_metadata": lambda: provider.get_metadata(key),
        "generate_presigned_url": lambda: provider.generate_presigned_url(key),
        "copy": lambda: provider.copy(key, other),
        "move": lambda: provider.move(other, key),
        "batch_upload": lambda: provider.batch_upload([(b"new", key)]),
        "batch_delete": lambda: provider.batch_delete([key]),
        "create_directory": lambda: provider.create_directory(key),
        "delete_directory": lambda: provider.delete_directory(key, recursive=True),
    }


_KEYLESS = {"public_url", "health_check"}
_MULTIPART = {name for name in vars(LocalProvider) if name.startswith("multipart_")}


def _leaks_secret(result: Any) -> bool:
    return _SECRET in result if isinstance(result, bytes) else _SECRET.decode() in repr(result)


# invariant [TESTED]: whatever key a caller passes ('..', absolute paths, NUL, backslashes, empty
# segments, over-long names, a symlink that leaves the root), no non-multipart operation of the
# local provider reads, writes, lists or deletes anything outside its root
@hypothesis_settings(max_examples=40)
@given(key=_HOSTILE_KEYS, other=_HOSTILE_KEYS)
async def test_local_provider_never_leaves_its_root(key: str, other: str) -> None:
    with _sandbox() as box, capture_logs():
        before = _outside_tree(box)
        operations = _plain_operations(box.provider, key, other)
        public = {name for name in vars(LocalProvider) if not name.startswith("_")}
        assert set(operations) == public - _MULTIPART - _KEYLESS  # every keyed method is driven

        for name, call in operations.items():
            result, _ = await outcome(call())
            assert not _leaks_secret(result), (name, key)
            assert _outside_tree(box) == before, (name, key, other)


@asynccontextmanager
async def _local_storage_client(box: SimpleNamespace, world: World) -> AsyncIterator[AsyncClient]:
    """HTTP client on the real stack: middleware + port adapter + local provider on disk."""
    provider = MiddlewareStorage(box.provider, [LoggingMiddleware()])
    service = FileAssetApplicationService(
        uow_factory=world.uow, storage=StorageProviderPortAdapter(provider)
    )
    transport = ASGITransport(app=_app(service, OWNER), raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


# invariant [TESTED; one upload of one part size whose kind climbs five levels, on the real
# local stack]: no upload request can touch the filesystem outside the storage root. Two
# independent mechanisms, each with its own test below: the service refuses a kind with a '..'
# segment before storage is called, and LocalProvider keeps its multipart temp file inside the
# root whatever key it is given.
async def test_no_upload_request_escapes_the_storage_root() -> None:
    part = storage_port_module._PART_SIZE
    with _sandbox() as box, capture_logs():
        before = _outside_tree(box)
        async with _local_storage_client(box, World()) as client:
            response = await client.post(
                f"{API_PREFIX}/storage/upload",
                params={"kind": "../../../../../esc"},
                files={"file": ("a.bin", b"x" * part, "application/octet-stream")},
            )
        assert response.status_code == 422
        assert _outside_tree(box) == before
        assert not list(box.root.rglob("*.bin"))


_PARENT_KINDS = ["..", "../x", "x/..", "a/../b", "..\\x", "a\\..\\b", "../../../../../esc"]
_PLAIN_KINDS = ["uploads", "avatar", "a/b", "", ".", "..a", "a..", "...", "a.b/c", "\u6587\u4ef6"]


def _upload_entry_points(world: World, kind: str, filename: str = "a.bin") -> list[Any]:
    """The two service operations that build a storage key from a caller-chosen kind."""
    return [
        world.service.presign_upload(
            user_id=OWNER, filename=filename, mime_type=None, size_bytes=5, kind=kind
        ),
        world.service.relay_upload_stream(
            user_id=OWNER, file_stream=aiter_chunks([b"12345"]), filename=filename, kind=kind
        ),
    ]


# invariant [TESTED; the kinds listed above x the two upload entry points of the service]: a
# kind is refused exactly when one of its path segments is '..' (with either slash) or it
# holds a NUL, and a refusal happens before anything is signed, stored or recorded; every other
# kind, nested or odd-looking ones included, still uploads.
# real: FileAssetApplicationService; modelled: repository (AssetTable) and storage port (World)
async def test_a_kind_that_could_move_the_object_is_refused_before_storage_is_touched() -> None:
    for kind in [*_PARENT_KINDS, "a\x00b"]:
        world = World()
        for call in _upload_entry_points(world, kind):
            _, error = await outcome(call)
            assert isinstance(error, DomainValidationException) and error.field == "kind", kind
        assert (world.objects, world.minted, world.table.rows) == ({}, [], {}), kind
    for kind in _PLAIN_KINDS:
        world = World()
        for call in _upload_entry_points(world, kind):
            _, error = await outcome(call)
            assert error is None, kind
        assert len(world.table.rows) == 2 and all(
            f"/{kind}/" in row.key for row in world.table.rows.values()
        ), kind


# invariant [TESTED; one file name and one content type, the two upload entry points]: a NUL in
# the file name or in the content type the client declares is refused the same way (both land
# in varchar columns, which PostgreSQL will not store).
async def test_upload_text_holding_a_nul_is_refused_before_storage_is_touched() -> None:
    world = World()
    for call in _upload_entry_points(world, "uploads", filename="a\x00b.bin"):
        _, error = await outcome(call)
        assert isinstance(error, DomainValidationException) and error.field == "filename"
    typed = [
        world.service.presign_upload(
            user_id=OWNER, filename="a.bin", mime_type="text/pl\x00ain", size_bytes=5, kind="k"
        ),
        world.service.relay_upload_stream(
            user_id=OWNER,
            file_stream=aiter_chunks([b"12345"]),
            filename="a.bin",
            content_type="text/pl\x00ain",
            kind="k",
        ),
    ]
    for call in typed:
        _, error = await outcome(call)
        assert isinstance(error, DomainValidationException) and error.field == "content_type"
    assert (world.objects, world.minted, world.table.rows) == ({}, [], {})


# invariant [TESTED; each multipart operation on its own and all four in order, with the same
# hostile text as key and as upload id]: the multipart operations of the local provider obey
# the same containment as the others: nothing outside the root is created, appended to, moved
# or removed, and neither a stored object nor another upload in flight is touched. The temp
# file used to be joined to the root unchecked; it now has to be a file below `.uploads/`
# once every `..` in the upload id is folded away.
# Another upload is in flight throughout, so `.uploads/` exists as it does on a server in use
# (without it a later step fails for lack of the directory, whatever the check does).
@hypothesis_settings(max_examples=40)
@given(key=_HOSTILE_KEYS)
@example(key="../../outside/secret.txt")
@example(key="../../outside/new.bin")  # the temp file would be created outside the root
@example(key="../bystander.bin")  # the temp file would be the bystander itself
async def test_local_multipart_touches_only_its_own_upload(key: str) -> None:
    with _sandbox() as box, capture_logs():
        provider = box.provider
        await provider.upload(b"keep", "bystander.bin")
        in_flight = await provider.multipart_upload_start("in-flight.bin")
        await provider.multipart_upload_part("in-flight.bin", in_flight, 1, b"so far")
        kept = {
            box.root / "bystander.bin": b"keep",
            box.root / ".uploads" / "in-flight.bin": b"so far",
        }
        before = _outside_tree(box)
        steps = {
            "start": lambda: provider.multipart_upload_start(key),
            "part": lambda: provider.multipart_upload_part(key, key, 1, b"appended"),
            # a hostile upload id with an ordinary destination: the temp path alone must hold
            "complete elsewhere": lambda: provider.multipart_upload_complete(key, "landed.bin", []),
            "complete": lambda: provider.multipart_upload_complete(key, key, [{"PartNumber": 1}]),
            "abort": lambda: provider.multipart_upload_abort(key, key),
        }
        assert {f"multipart_upload_{name.split()[0]}" for name in steps} == _MULTIPART
        for name, step in steps.items():
            await outcome(step())
            assert _outside_tree(box) == before, (name, key)
            assert {path: path.read_bytes() for path in kept} == kept, (name, key)


# invariant [TESTED; one upload]: a storage root whose `.uploads` is a symlink to another
# place (an operator moving the temp files to another disk) keeps taking multipart uploads.
# The containment check is on the upload id and does not ask where the directory really is.
async def test_local_multipart_follows_a_relocated_temp_directory() -> None:
    with _sandbox() as box, capture_logs():
        provider = box.provider
        (box.root / ".uploads").symlink_to(box.outside, target_is_directory=True)

        upload = await provider.multipart_upload_start("2026/a.bin")
        await provider.multipart_upload_part("2026/a.bin", upload, 1, b"body")
        await provider.multipart_upload_complete(upload, "2026/a.bin", [{"PartNumber": 1}])

        assert await provider.download("2026/a.bin") == b"body"
        assert not (box.outside / "2026" / "a.bin").exists()  # the temp file was moved, not left


# invariant [TESTED; one key]: a key written with a leading slash names the same object for a
# multipart upload as for every other operation (`_safe_path` drops the slash as well), and
# its temp file stays below `.uploads/`.
async def test_local_multipart_reads_a_leading_slash_like_the_other_operations() -> None:
    with _sandbox() as box, capture_logs():
        provider = box.provider
        before = _outside_tree(box)

        upload = await provider.multipart_upload_start("/2026/a.bin")
        assert (box.root / ".uploads" / "2026" / "a.bin").is_file()
        await provider.multipart_upload_part("/2026/a.bin", upload, 1, b"body")
        await provider.multipart_upload_complete(upload, "/2026/a.bin", [{"PartNumber": 1}])

        assert await provider.download("2026/a.bin") == b"body"
        assert _outside_tree(box) == before


def _unreferenced_files(box: SimpleNamespace, world: World) -> list[str]:
    known = {row.key for row in world.table.rows.values()}
    known |= {f"{key}.meta" for key in known}
    files = [
        str(path.relative_to(box.root))
        for path in box.root.rglob("*")
        if path.is_file() and not path.is_symlink()
    ]
    return sorted(set(files) - known)


# characters every filesystem stores as given (APFS, for one, refuses unassigned code points)
_PORTABLE = st.sampled_from("abcXYZ019 ._-()'\u00e9\u6587")


# invariant [TESTED]: relay uploads through the real local stack conserve objects: after any
# upload with a short, portable filename, every file under the root belongs to an asset row and
# every row's object can be read back byte for byte.
# real: route, service, port adapter, middleware, LocalProvider on disk; modelled: repository
@hypothesis_settings(max_examples=25)
@given(
    stem=st.text(_PORTABLE, max_size=8),
    extension=st.text(_PORTABLE, max_size=8),
    body=st.binary(max_size=64),
)
async def test_local_relay_uploads_leave_no_unreferenced_file(
    stem: str, extension: str, body: bytes
) -> None:
    world = World()
    with _sandbox() as box, capture_logs():
        async with _local_storage_client(box, world) as client:
            response = await client.post(
                f"{API_PREFIX}/storage/upload",
                files={"file": (f"{stem}.{extension}", body, "application/octet-stream")},
            )
        assert response.status_code < 500
        assert _unreferenced_files(box, world) == []
        for row in world.table.rows.values():
            assert await box.provider.download(row.key) == body


# invariant [TESTED; one filename, the outcome depends on filesystem NAME_MAX = 255]: the same
# conservation law for a filename the route accepts but local storage cannot hold. A legal
# 216-char filename with a 214-char extension makes the object fit NAME_MAX but its '.meta'
# sidecar not; the upload is still refused (500), and the object it had already written used to
# stay behind.
# real: route, service, port adapter, middleware, LocalProvider on disk; modelled: repository
async def test_local_relay_upload_with_a_long_extension_leaves_no_orphan() -> None:
    world = World()
    with _sandbox() as box, capture_logs():
        async with _local_storage_client(box, world) as client:
            await client.post(
                f"{API_PREFIX}/storage/upload",
                files={"file": ("a." + "e" * 214, b"x", "application/octet-stream")},
            )
        assert _unreferenced_files(box, world) == []


def _files_under(root: pathlib.Path) -> list[str]:
    return sorted(str(path.relative_to(root)) for path in root.rglob("*") if path.is_file())


# invariant [TESTED]: a local upload that fails once its data file exists leaves neither the data
# file nor a sidecar, whatever interrupts it (2 interruptions, injected at the sidecar write: the
# OSError an over-long sidecar name gives, and a cancellation); an upload that cannot open its
# file at all removes nothing (1 case: the key names a directory)
# real: LocalProvider on a real directory; injected: the failure of the sidecar write
@pytest.mark.parametrize("failure", [OSError("File name too long"), asyncio.CancelledError()])
async def test_a_failed_local_upload_leaves_no_file(failure: BaseException) -> None:
    with _sandbox() as box, capture_logs():
        await box.provider.upload(b"kept", "d/kept.txt", None, "text/plain")
        before = _files_under(box.root)

        with mock.patch.object(box.provider, "_save_metadata", side_effect=failure):
            _, raised = await outcome(box.provider.upload(b"x", "d/new.txt", None, "text/plain"))
        assert raised is not None and _files_under(box.root) == before

        _, raised = await outcome(box.provider.upload(b"x", "d", None, "text/plain"))
        assert raised is not None and _files_under(box.root) == before


# invariant [TESTED; one case]: the same when the upload is cancelled the way a web request is,
# by a cancel scope that keeps cancelling whatever its task awaits next (the clean-up itself
# awaits, once per file)
# real: LocalProvider on a real directory; injected: the scope is cancelled right after the
# sidecar was written
async def test_a_local_upload_cancelled_by_its_scope_leaves_no_file() -> None:
    with _sandbox() as box, capture_logs():
        before = _files_under(box.root)
        with anyio.CancelScope() as scope:

            async def cancelled_here(file_path: pathlib.Path, *_arguments: Any) -> None:
                box.provider._metadata_path(file_path).write_bytes(b"{}")
                scope.cancel()
                await anyio.sleep(0)

            with mock.patch.object(box.provider, "_save_metadata", cancelled_here):
                await box.provider.upload(b"x", "d/new.txt", None, "text/plain")
        assert scope.cancelled_caught and _files_under(box.root) == before


# ---------------------------------------------------------------------------
# Local provider as an object store
# ---------------------------------------------------------------------------

_KEY_SPACE = ["a.txt", "b.bin", "d/a.txt", "d/e/f.json"]
_OBJECT_KEYS = st.sampled_from(_KEY_SPACE)
_TWO_KEYS = st.tuples(_OBJECT_KEYS, _OBJECT_KEYS).filter(lambda pair: pair[0] != pair[1])
_STORE_STEPS = st.one_of(
    st.tuples(st.just("upload"), _OBJECT_KEYS, st.binary(max_size=8), st.sampled_from(MEDIA_TYPES)),
    st.tuples(st.just("delete"), _OBJECT_KEYS),
    st.tuples(st.just("copy"), _TWO_KEYS),
    st.tuples(st.just("move"), _TWO_KEYS),
)


async def _store_step(provider: LocalProvider, model: dict, step: tuple) -> None:
    """Apply one step to the provider and to the dict model; compare what the step returns."""
    if step[0] == "upload":
        _, key, data, content_type = step
        result = await provider.upload(data, key, {"origin": "test"}, content_type)
        model[key] = (data, content_type)
        assert (result.key, result.size) == (key, len(data))
    elif step[0] == "delete":
        assert await provider.delete(step[1]) == (model.pop(step[1], None) is not None)
    else:
        source, target = step[1]
        result, raised = await outcome(getattr(provider, step[0])(source, target))
        if source not in model:
            assert isinstance(raised, NotFoundError)
            return
        assert raised is None and result is True
        model[target] = model[source] if step[0] == "copy" else model.pop(source)


async def _assert_store_matches(provider: LocalProvider, model: dict) -> None:
    listed = await provider.list_objects("")
    assert sorted(item.key for item in listed) == sorted(model)
    nested = await provider.list_objects("d/")
    assert sorted(item.key for item in nested) == sorted(k for k in model if k.startswith("d/"))
    for key in _KEY_SPACE:
        assert await provider.exists(key) == (key in model)
        if key not in model:
            assert isinstance((await outcome(provider.download(key)))[1], NotFoundError)
            assert isinstance((await outcome(provider.get_metadata(key)))[1], NotFoundError)
            continue
        data, content_type = model[key]
        meta = await provider.get_metadata(key)
        assert await provider.download(key) == data
        assert (meta.size, meta.content_type) == (len(data), content_type)
        assert meta.etag == hashlib.md5(data, usedforsecurity=False).hexdigest()
        assert meta.custom_metadata == {"origin": "test"}


# invariant [TESTED]: the local provider behaves like a flat key -> object map: after any sequence
# of upload / delete / copy / move over a small key space (keys that nest but never collide with
# sidecar names), existence, content, size, etag, content type, custom metadata and both listings
# equal a plain dict model
@hypothesis_settings(max_examples=30)
@given(steps=st.lists(_STORE_STEPS, max_size=8))
async def test_local_provider_matches_a_dict_model(steps: list[tuple]) -> None:
    with _sandbox() as box, capture_logs():
        model: dict[str, tuple[bytes, str]] = {}
        for step in steps:
            await _store_step(box.provider, model, step)
        await _assert_store_matches(box.provider, model)


# invariant [COUNTEREXAMPLE; latent, no caller today]: an object that was never uploaded does
# not exist
@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="counterexample: the '<key>.meta' sidecar lives in the object namespace, so uploading "
    "'report' makes 'report.meta' exist and download as JSON (and list_objects hides real keys "
    "ending in '.meta')",
)
async def test_local_sidecar_files_are_not_objects() -> None:
    with _sandbox() as box, capture_logs():
        await box.provider.upload(b"x", "report", None, "text/plain")
        assert await box.provider.exists("report.meta") is False


# invariant [TESTED; 2 keys, one a prefix of the other]: list_objects(prefix) returns every key
# that starts with the prefix. A prefix that was itself an object key used to return that object
# alone (an exact-file shortcut) and drop the other keys sharing the prefix.
async def test_local_listing_by_prefix_returns_every_matching_key() -> None:
    with _sandbox() as box, capture_logs():
        for key in ("ab", "abc"):
            await box.provider.upload(b"x", key)
        listed = await box.provider.list_objects("ab")
        assert sorted(item.key for item in listed) == ["ab", "abc"]


# invariant [TESTED; one key]: exists() answers for any key and never raises (its own comment:
# an invalid key counts as "does not exist"). A key containing NUL used to raise
# ValueError('embedded null byte') since 64d2289 narrowed the bare except.
async def test_local_exists_never_raises() -> None:
    with _sandbox() as box, capture_logs():
        assert await box.provider.exists("a\x00b") is False


_RACE_KEY = "d/e/f.json"
# the calls that used to test for the object and then act on it (download and stream_download
# were fixed earlier, 4063c0e)
_ONCE_CHECK_THEN_ACT = ["copy", "delete", "get_metadata", "list_objects", "move"]


# invariant [TESTED; one nested key, one body, the delete injected after each path-based
# file-system call the operation makes, not between two descriptor-level steps]: a provider call
# that races a delete of its object answers exactly as it would with the object there for the
# whole call or deleted before it. These six used to end in a generic StorageError (a raw
# FileNotFoundError for multipart_upload_complete); for get_metadata that was reachable over
# HTTP: an object deleted while /storage/complete read it answered 500 instead of 409.
# Compared: how the call ends (value or exception type), not what it leaves on disk.
# real: LocalProvider on a real directory, nothing modelled
@pytest.mark.parametrize("name", [*_ONCE_CHECK_THEN_ACT, "multipart_upload_complete"])
async def test_every_local_call_racing_a_delete_sees_the_object_or_its_absence(name: str) -> None:
    prefixes = listing_prefixes(_RACE_KEY) if name == "list_objects" else [_RACE_KEY]
    with local_sandbox() as box, capture_logs():
        for prefix in prefixes:
            race = await delete_race_outcomes(box, name, _RACE_KEY, b"payload", prefix=prefix)
            for point, seen in race.racing.items():
                assert seen in (race.there, race.gone), (name, point, seen)
            if name in {"copy", "move", "get_metadata"}:
                assert race.gone == ("raised", "NotFoundError"), name
            assert race.racing, name


# invariant [TESTED; one nested key, the delete injected after each path-based file-system call
# the copy makes]: a copy that races a delete of its source is all or nothing: it answers
# NotFoundError and writes nothing, or it returns True and the destination holds the source's
# bytes and its sidecar.
# real: LocalProvider on a real directory, nothing modelled
async def test_a_local_copy_racing_a_delete_is_all_or_nothing() -> None:
    body, target = b"payload", f"{_RACE_KEY}.copy"
    with local_sandbox() as box, capture_logs():
        copy, sidecar = box.root / target, box.provider._metadata_path(box.root / target)
        steps: list[str] = []
        await reset_local(box, _RACE_KEY, body, present=True)
        with listening(box, steps.append):
            assert await box.provider.copy(_RACE_KEY, target) is True
        endings = set()
        for step in range(1, len(steps) + 1):
            files = await reset_local(box, _RACE_KEY, body, present=True)
            metadata = files[1].read_bytes()
            with listening(box, _DeleteAfter(step, files)):
                copied, raised = await outcome(box.provider.copy(_RACE_KEY, target))
            if raised is None:
                assert copied is True, step
                assert (copy.read_bytes(), sidecar.read_bytes()) == (body, metadata), step
            else:
                assert isinstance(raised, NotFoundError), (step, raised)
                assert not copy.exists() and not sidecar.exists(), step
            endings.add(raised is None)
        assert endings == {True, False}  # the delete landed on both sides of the copy


# invariant [TESTED; one case]: copy writes the destination key it was given or nothing. A
# destination that names an existing directory is refused; it used to receive the source under
# the source's own name inside that directory, replacing whatever object had that key.
async def test_local_copy_never_writes_a_key_it_was_not_given() -> None:
    with _sandbox() as box, capture_logs():
        await box.provider.upload(b"new", "a.txt", None, "text/plain")
        await box.provider.upload(b"old", "d/a.txt")
        before = _files_under(box.root)

        _, raised = await outcome(box.provider.copy("a.txt", "d"))

        assert isinstance(raised, StorageError) and not isinstance(raised, NotFoundError)
        assert _files_under(box.root) == before
        assert await box.provider.download("d/a.txt") == b"old"


# invariant [TESTED; every public async method read from the class, one nested key, object
# there]: provider code makes no path-based file-system call on the event-loop thread at all.
# _safe_path used to resolve the key with Path.resolve() (lstat/stat per path component) there;
# 4063c0e had moved every other blocking call to a thread.
# real: LocalProvider on a real directory, nothing modelled
async def test_local_provider_makes_no_file_system_call_on_the_event_loop() -> None:
    with local_sandbox() as box, capture_logs():
        for name in public_async_methods(LocalProvider):
            await reset_local(box, _RACE_KEY, b"payload", present=True)
            arguments = local_arguments(getattr(box.provider, name), _RACE_KEY, b"payload")
            with loop_thread_audit(box) as audit:
                await provider_call(box.provider, name, arguments)
            assert audit.file_calls == [], name
