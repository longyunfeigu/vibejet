"""Property tests for bugs fixed in the file-asset / object-storage area.

Each test states the general law a past fix restored and quantifies over inputs (Hypothesis) or
over a domain derived from the code (routes, protocol members, enum members, every interleaving
of two requests). None of them replays the original failing example.

Where a test replaces part of the stack with an in-memory fake, its comment ends with a
``real: ... / modelled: ...`` line. A fix that also changed the modelled part has a second
property that drives that part for real, and the comment names it. The repository fake and the
idempotency-store fake are themselves compared with the real implementations in
``test_property_storage_invariants.py`` (``test_asset_table_fake_answers_like_the_real_repository``,
``test_idem_store_fake_answers_like_the_real_redis_store``).

The fakes at the top are shared with ``test_property_storage_invariants.py``.
"""

from __future__ import annotations

import asyncio
import base64
import builtins
import functools
import importlib.util
import inspect
import io
import itertools
import json
import os
import pathlib
import re
import shutil
import sys
import tempfile
import threading
from collections import Counter
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Coroutine,
    Generator,
    Iterator,
    Sequence,
)
from contextlib import ExitStack, asynccontextmanager, contextmanager, suppress
from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from unittest import mock
from urllib.parse import parse_qs, urlsplit

import aiofiles.os
import aiofiles.threadpool
import pytest
from fastapi.routing import APIRoute
from httpx import ASGITransport, AsyncClient
from hypothesis import HealthCheck, given
from hypothesis import settings as hypothesis_settings
from hypothesis import strategies as st
from pydantic import BaseModel
from pydantic import ValidationError as PydanticValidationError
from sqlalchemy import CheckConstraint, String, Table
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker
from starlette.requests import Request
from structlog.testing import capture_logs

import infrastructure.external.storage as storage_package
from api.dependencies import get_idempotency_service
from api.routes import files as files_routes
from api.routes import storage as storage_routes
from application.dto import FileAssetSummaryDTO, PresignUploadRequestDTO, UserDTO
from application.ports.idempotency import IdempotencyRecord
from application.ports.storage import (
    ObjectMetadata,
    PresignedURL,
    StorageInfo,
    StorageObjectNotFoundError,
    UploadOutcome,
)
from application.services.file_asset_service import FileAssetApplicationService
from application.services.idempotency_service import IdempotencyService
from application.utils.time import utcnow
from core.config import settings
from domain.common.exceptions import (
    BusinessException,
    FileAssetKeyConflictException,
    FileAssetNotFoundException,
    FileNotUploadedException,
    FileTooLargeException,
    FileUploadClosedException,
    UnsupportedMimeTypeException,
)
from domain.file_asset.entity import _ALLOWED_STATUSES, FileAsset
from infrastructure.adapters import idempotency_store as idempotency_store_module
from infrastructure.adapters import storage_port as storage_port_module
from infrastructure.adapters.idempotency_store import RedisIdempotencyStore
from infrastructure.adapters.storage_port import StorageProviderPortAdapter
from infrastructure.external.cache import CacheUnavailableError
from infrastructure.external.storage.base import AdvancedStorageProvider
from infrastructure.external.storage.config import StorageConfig, StorageType
from infrastructure.external.storage.exceptions import NotFoundError, StorageError
from infrastructure.external.storage.models import UploadResult
from infrastructure.external.storage.providers import local as local_module
from infrastructure.external.storage.providers.local import LocalProvider
from infrastructure.external.storage.providers.s3 import S3Provider
from infrastructure.external.storage.utils import LoggingMiddleware, MiddlewareStorage
from infrastructure.models.file_asset import FileAssetModel
from infrastructure.repositories.file_asset_repository import SQLAlchemyFileAssetRepository
from tests.test_file_ownership import _app
from tests.test_storage_upload_stream_abort import _FakeAdvancedProvider

OWNER = 1
STRANGER = 2
STATUSES = sorted(_ALLOWED_STATUSES)

# ---------------------------------------------------------------------------
# Shared machinery
# ---------------------------------------------------------------------------


class Yield:
    """Awaitable that suspends the running coroutine exactly once: a scheduling point."""

    def __await__(self) -> Generator[None, None, None]:
        yield


async def no_pause() -> None:
    return None


async def pause_here() -> None:
    await Yield()


class Interrupt(BaseException):
    """A non-``Exception`` interruption, the same family as ``asyncio.CancelledError``."""


async def outcome(awaitable: Awaitable[Any]) -> tuple[Any, BaseException | None]:
    """Await and return ``(result, None)`` or ``(None, raised)``, interruptions included."""
    try:
        return await awaitable, None
    except (Exception, asyncio.CancelledError, Interrupt) as exc:
        return None, exc


async def aiter_chunks(chunks: Sequence[bytes]) -> AsyncIterator[bytes]:
    for chunk in chunks:
        yield chunk


@contextmanager
def storage_settings(**overrides: Any) -> Iterator[None]:
    """Temporarily override ``settings.storage`` fields (usable inside ``@given``)."""
    saved = {name: getattr(settings.storage, name) for name in overrides}
    for name, value in overrides.items():
        setattr(settings.storage, name, value)
    try:
        yield
    finally:
        for name, value in saved.items():
            setattr(settings.storage, name, value)


def check_values(table: Table, column: str) -> set[str]:
    """The literal values a ``<column> IN (...)`` CHECK constraint of ``table`` allows."""
    for constraint in table.constraints:
        text = str(getattr(constraint, "sqltext", ""))
        if isinstance(constraint, CheckConstraint) and text.startswith(f"{column} IN"):
            return set(re.findall(r"'([^']*)'", text))
    raise AssertionError(f"no CHECK constraint on {table.name}.{column}")


def string_widths() -> dict[str, int]:
    """Width of every bounded string column of ``file_assets`` (entity attributes share names)."""
    return {
        column.name: column.type.length
        for column in FileAssetModel.__table__.columns
        if isinstance(column.type, String) and column.type.length
    }


class AssetTable:
    """Statement-atomic in-memory ``file_assets`` table.

    Mirrors ``SQLAlchemyFileAssetRepository`` where the service depends on it: a row is live
    while ``deleted_at IS NULL``, every read hands out a detached copy, ``key`` is unique and
    ``update_if_not_deleted`` is a guarded write. ``pause`` runs before each statement so the
    interleaving explorer can preempt between statements.
    """

    def __init__(self, pause: Callable[[], Awaitable[None]] = no_pause) -> None:
        self.rows: dict[int, FileAsset] = {}
        self.fail_create: BaseException | None = None
        self._pause = pause

    def seed(self, *, status: str, owner_id: int | None = OWNER, **fields: Any) -> FileAsset:
        now = utcnow()
        asset_id = len(self.rows) + 1
        fields.setdefault("key", f"seed/{asset_id}.bin")
        self.rows[asset_id] = FileAsset(
            id=asset_id,
            owner_id=owner_id,
            status=status,
            created_at=now,
            updated_at=now,
            deleted_at=now if status == "deleted" else None,
            **fields,
        )
        return replace(self.rows[asset_id])

    @staticmethod
    def _visible(row: FileAsset | None, include_deleted: bool) -> FileAsset | None:
        if row is None or (row.deleted_at is not None and not include_deleted):
            return None
        return replace(row)

    async def create(self, asset: FileAsset) -> FileAsset:
        await self._pause()
        if self.fail_create is not None:
            raise self.fail_create
        if any(row.key == asset.key for row in self.rows.values()):
            raise FileAssetKeyConflictException(asset.key)
        stored = replace(asset, id=len(self.rows) + 1)
        self.rows[stored.id] = stored
        return replace(stored)

    async def get_by_id(self, asset_id: int, *, include_deleted: bool = False) -> FileAsset | None:
        await self._pause()
        return self._visible(self.rows.get(asset_id), include_deleted)

    async def get_by_key(self, key: str, *, include_deleted: bool = False) -> FileAsset | None:
        await self._pause()
        row = next((row for row in self.rows.values() if row.key == key), None)
        return self._visible(row, include_deleted)

    async def list(
        self,
        *,
        owner_id: int | None = None,
        kind: str | None = None,
        status: str | None = None,
        skip: int = 0,
        limit: int = 20,
    ) -> list[FileAsset]:
        await self._pause()
        live = [
            replace(row)
            for row in self.rows.values()
            if row.deleted_at is None
            and (owner_id is None or row.owner_id == owner_id)
            and (not kind or row.kind == kind)
            and (not status or row.status == status)
        ]
        live.sort(key=lambda row: (row.created_at, row.id), reverse=True)
        return live[skip : skip + limit]

    async def count(
        self, *, owner_id: int | None = None, kind: str | None = None, status: str | None = None
    ) -> int:
        return len(await self.list(owner_id=owner_id, kind=kind, status=status, limit=10**9))

    async def update(self, asset: FileAsset) -> FileAsset:
        await self._pause()
        if asset.id not in self.rows:
            raise FileAssetNotFoundException(asset.id)
        self.rows[asset.id] = replace(asset)
        return asset

    async def update_if_not_deleted(self, asset: FileAsset) -> FileAsset:
        await self._pause()
        row = self.rows.get(asset.id)
        if row is None or row.deleted_at is not None:
            raise FileAssetNotFoundException(asset.id)
        self.rows[asset.id] = replace(asset)
        return asset


class _UnitOfWork:
    def __init__(self, world: World) -> None:
        self._world = world
        self.file_asset_repository = world.table

    async def __aenter__(self) -> _UnitOfWork:
        self._world.open_uows[self._world.current] += 1
        return self

    async def __aexit__(self, *exc_info: Any) -> None:
        self._world.open_uows[self._world.current] -= 1

    async def commit(self) -> None:
        return None


class World:
    """Everything the real ``FileAssetApplicationService`` talks to, in memory.

    Holds the fake table and is itself the storage port. It records every side effect the
    properties care about: stored objects, minted URLs, and storage calls made while the calling
    task still had a unit of work open (``current`` is the task the scheduler is running).
    """

    def __init__(self, pause: Callable[[], Awaitable[None]] = no_pause) -> None:
        self._pause = pause
        self.table = AssetTable(pause)
        self.objects: dict[str, ObjectMetadata] = {}
        self.minted: list[dict[str, Any]] = []
        self.delete_attempts: list[str] = []
        self.fail_delete: Exception | None = None
        self.current: Any = None
        self.open_uows: Counter[Any] = Counter()
        self.storage_calls_inside_uow: list[str] = []
        self.service = FileAssetApplicationService(uow_factory=self.uow, storage=self)

    def uow(self, **_kwargs: Any) -> _UnitOfWork:
        return _UnitOfWork(self)

    def put_object(self, key: str, *, size: int = 10, content_type: str | None = None) -> None:
        self.objects[key] = ObjectMetadata(etag="etag", content_type=content_type, size=size)

    def _storage_call(self, name: str) -> None:
        if self.open_uows[self.current]:
            self.storage_calls_inside_uow.append(name)

    # --- StoragePort ---
    def info(self) -> StorageInfo:
        return StorageInfo(type="local", bucket=None, region=None)

    def public_url(self, key: str) -> str | None:
        return None

    async def get_metadata(self, key: str) -> ObjectMetadata:
        await self._pause()
        self._storage_call("get_metadata")
        if key not in self.objects:
            raise StorageObjectNotFoundError(key)
        return self.objects[key]

    async def delete(self, key: str) -> bool:
        await self._pause()
        self._storage_call("delete")
        self.delete_attempts.append(key)
        if self.fail_delete is not None:
            raise self.fail_delete
        return self.objects.pop(key, None) is not None

    async def upload_stream(
        self,
        stream: AsyncIterator[bytes],
        key: str,
        metadata: dict | None = None,
        content_type: str | None = None,
    ) -> UploadOutcome:
        data = b"".join([chunk async for chunk in stream])
        self._storage_call("upload_stream")
        self.put_object(key, size=len(data), content_type=content_type)
        return UploadOutcome(key=key, etag="etag", size=len(data), content_type=content_type)

    async def generate_presigned_url(
        self,
        key: str,
        expires_in: int = 3600,
        method: str = "GET",
        content_type: str | None = None,
        response_content_disposition: str | None = None,
        response_content_type: str | None = None,
        content_length: int | None = None,
    ) -> PresignedURL:
        self._storage_call("generate_presigned_url")
        self.minted.append(
            {
                "key": key,
                "method": method,
                "content_type": content_type,
                "content_length": content_length,
                "disposition": response_content_disposition,
            }
        )
        url = f"https://signed.example/{method}/{len(self.minted)}"
        return PresignedURL(url=url, method=method, expires_in=expires_in)


class Race:
    """Coroutines advanced one scheduling point at a time, in the order the explorer picks."""

    def __init__(self, tasks: Sequence[Coroutine[Any, Any, Any]], world: Any = None) -> None:
        self.world = world
        self.results: dict[int, Any] = {}
        self.errors: dict[int, BusinessException] = {}
        self.alive: list[int] = list(range(len(tasks)))
        self._tasks = list(tasks)
        for index in list(self.alive):  # run every task up to its first scheduling point
            self.step(index)

    def step(self, index: int) -> None:
        if self.world is not None:
            self.world.current = index
        try:
            self._tasks[index].send(None)
        except StopIteration as done:
            self.results[index] = done.value
            self.alive.remove(index)
        except BusinessException as exc:
            self.errors[index] = exc
            self.alive.remove(index)


def explore(build: Callable[[], Race]) -> Iterator[tuple[Race, tuple[int, ...]]]:
    """Run ``build()`` to quiescence under every interleaving; yield each final state.

    Stateless depth-first search by replay: at each scheduling point every still-running task is
    tried as the next one to move. Exhaustive (no partial-order reduction), so the number of
    schedules is the multinomial of the tasks' step counts.
    """
    pending: list[tuple[int, ...]] = [()]
    while pending:
        prefix = pending.pop()
        race = build()
        trace: list[int] = []
        for choice in prefix:
            race.step(choice)
            trace.append(choice)
        while race.alive:
            first, *others = race.alive
            pending.extend((*trace, other) for other in others)
            race.step(first)
            trace.append(first)
        yield race, tuple(trace)


class IdemStore:
    """In-memory ``IdempotencyStore`` whose four operations are each atomic."""

    def __init__(self, pause: Callable[[], Awaitable[None]] = no_pause) -> None:
        self.locks: set[tuple[str, str]] = set()
        self.results: dict[tuple[str, str], IdempotencyRecord] = {}
        self._pause = pause

    async def get(self, *, scope: str, key: str) -> IdempotencyRecord | None:
        await self._pause()
        return self.results.get((scope, key))

    async def try_start(self, *, scope: str, key: str, request_hash: str, ttl_seconds: int) -> bool:
        await self._pause()
        if (scope, key) in self.locks:
            return False
        self.locks.add((scope, key))
        return True

    async def set_result(
        self, *, scope: str, key: str, request_hash: str, payload: dict[str, Any], ttl_seconds: int
    ) -> None:
        await self._pause()
        self.results[(scope, key)] = IdempotencyRecord(
            scope=scope, key=key, request_hash=request_hash, payload=payload
        )

    async def release(self, *, scope: str, key: str) -> None:
        await self._pause()
        self.locks.discard((scope, key))


class ScriptedFiles:
    """File service double for the presign route: fails with each scripted error, then succeeds.

    Tracks how many executions overlap, so an explorer can check mutual exclusion.
    """

    def __init__(
        self,
        failures: Sequence[Exception] = (),
        pause: Callable[[], Awaitable[None]] = no_pause,
    ) -> None:
        self.failures = list(failures)
        self.executed: list[str] = []
        self.in_flight = 0
        self.max_in_flight = 0
        self._pause = pause

    async def presign_upload(
        self, *, filename: str, method: str = "PUT", expires_in: int = 600, **_ignored: Any
    ) -> tuple[FileAssetSummaryDTO, PresignedURL]:
        await self._pause()
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        await self._pause()
        self.in_flight -= 1
        if self.failures:
            raise self.failures.pop(0)
        self.executed.append(filename)
        file_id = len(self.executed)
        summary = FileAssetSummaryDTO(
            id=file_id,
            key=f"k/{file_id}",
            status="pending",
            original_filename=filename,
            content_type=None,
            etag=None,
            size=0,
            url=None,
        )
        url = f"https://signed.example/first/{file_id}"
        return summary, PresignedURL(url=url, method=method, expires_in=expires_in)

    async def generate_upload_presign(
        self, *, asset_id: int, owner_id: int, method: str, expires_in: int
    ) -> PresignedURL:
        url = f"https://signed.example/replay/{asset_id}"
        return PresignedURL(url=url, method=method, expires_in=expires_in)


# the very dependency the presign route declares, so scope and subject come from the code
_presign_idempotency = (
    inspect.signature(storage_routes.presign_upload).parameters["idem"].default.dependency
)


def user(user_id: int) -> UserDTO:
    return UserDTO(id=user_id, username=f"u{user_id}", email=f"u{user_id}@example.com")


async def presign(
    store: Any,
    files: Any,
    *,
    user_id: int = OWNER,
    key: str | None = "retry-key-1",
    filename: str = "a.txt",
    authorization: str = "Bearer token",
) -> Any:
    """Call the real presign route handler with the context its own dependency builds."""
    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/api/v1/storage/presign-upload",
            "query_string": b"",
            "headers": [(b"authorization", authorization.encode())],
        }
    )
    idem = await _presign_idempotency(
        request=request,
        idem_service=IdempotencyService(store=store),
        current_user=user(user_id),
        idempotency_key=key,
    )
    return await storage_routes.presign_upload(
        payload=PresignUploadRequestDTO(filename=filename, size_bytes=1),
        service=files,
        idem=idem,
        current_user=user(user_id),
    )


@asynccontextmanager
async def client_for(service: Any, user_id: int) -> AsyncIterator[AsyncClient]:
    """HTTP client on the files + storage routers, authenticated as ``user_id``."""
    app = _app(service, user_id)
    app.dependency_overrides[get_idempotency_service] = lambda: IdempotencyService(
        store=IdemStore()
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client


API_PREFIX = "/api/v1"  # where ``_app`` mounts both routers


def api_routes() -> list[APIRoute]:
    """Every route of the files and storage routers (paths relative to ``API_PREFIX``)."""
    routes = [*files_routes.router.routes, *storage_routes.router.routes]
    return [route for route in routes if isinstance(route, APIRoute)]


KEYS = st.text(alphabet=st.characters(exclude_categories=["Cs", "Cc"]), min_size=1, max_size=40)
MEDIA_TYPES = ["image/png", "text/plain", "application/pdf"]

# ---------------------------------------------------------------------------
# Local provider on a real directory
# ---------------------------------------------------------------------------

# every path-based ``os`` function the interpreter lists, plus the aliases those lists omit
_PATH_FUNCTIONS = sorted(
    {
        function.__name__
        for function in os.supports_dir_fd | os.supports_fd | os.supports_follow_symlinks
    }
    | {"lstat", "remove", "replace"}
)
_real_unlink = os.unlink
READ_CHUNK = inspect.signature(LocalProvider.stream_download).parameters["chunk_size"].default
DELETE_RACE_GAPS = frozenset(
    {"copy", "delete", "get_metadata", "list_objects", "move", "multipart_upload_complete"}
)  # check-then-act survivors; the invariants file keeps each as a strict-xfail counterexample


def _tapped(original: Callable, name: str, root: str, tap: SimpleNamespace) -> Callable:
    @functools.wraps(original)
    def call(*args: Any, **kwargs: Any) -> Any:
        try:
            return original(*args, **kwargs)
        finally:
            listener, target = tap.listener, args[0] if args else None
            inside = isinstance(target, (str, os.PathLike)) and str(os.fspath(target)).startswith(
                root
            )
            if listener is not None and inside:
                listener(name)

    return call


@contextmanager
def fs_tap(root: pathlib.Path) -> Iterator[SimpleNamespace]:
    """Report every path-based file-system call under ``root`` to ``tap.listener``.

    The listener (none until one is set) gets the function name after the call ran, on whatever
    thread made it. Taps the ``os`` functions, ``open`` (builtin, ``io`` and the copy aiofiles
    kept) and the wrappers aiofiles bound to the untapped ``os`` functions at import time. Calls
    that address a file through a descriptor (reads, writes, ``dir_fd``-relative names) are not
    reported.
    """
    tap, prefix = SimpleNamespace(listener=None), str(root)
    opener = _tapped(builtins.open, "open", prefix, tap)
    with ExitStack() as stack:
        for name in _PATH_FUNCTIONS:
            if not hasattr(os, name):
                continue
            function = _tapped(getattr(os, name), name, prefix, tap)
            stack.enter_context(mock.patch.object(os, name, function))
            if name in aiofiles.os.__all__:
                wrapped = aiofiles.os.wrap(function)
                stack.enter_context(mock.patch.object(aiofiles.os, name, wrapped))
        for owner in (builtins, io):
            stack.enter_context(mock.patch.object(owner, "open", opener))
        stack.enter_context(mock.patch.object(aiofiles.threadpool, "sync_open", opener))
        yield tap


@contextmanager
def listening(box: SimpleNamespace, listener: Callable[[str], None]) -> Iterator[None]:
    box.tap.listener = listener
    try:
        yield
    finally:
        box.tap.listener = None


@contextmanager
def local_sandbox() -> Iterator[SimpleNamespace]:
    """A real ``LocalProvider`` rooted at ``top/root`` in a fresh temporary directory.

    ``box.tap`` is a file-system tap on that directory, silent until it is given a listener.
    """
    with tempfile.TemporaryDirectory() as top:
        top_path = pathlib.Path(top).resolve()
        root = top_path / "root"
        provider = LocalProvider(StorageConfig(type=StorageType.LOCAL, local_base_path=str(root)))
        with fs_tap(top_path) as tap:
            yield SimpleNamespace(top=top_path, root=root, provider=provider, tap=tap)


def public_async_methods(owner: type) -> list[str]:
    """Names of the public coroutine and async-generator methods ``owner`` exposes."""
    return sorted(
        name
        for name, member in inspect.getmembers(owner)
        if not name.startswith("_")
        and (inspect.iscoroutinefunction(member) or inspect.isasyncgenfunction(member))
    )


def listing_prefixes(key: str) -> list[str]:
    """The object itself (exact-file path), its directory, and everything."""
    return [key, f"{key.rsplit('/', 1)[0]}/", ""]


def local_arguments(method: Callable, key: str, body: bytes, **overrides: Any) -> dict[str, Any]:
    """Arguments for any provider method, picked by parameter name.

    A required parameter this table does not know raises ``KeyError``, so a method added to the
    provider later cannot be skipped silently.
    """
    samples = {
        "key": key,
        "source_key": key,
        "keys": [key],
        "upload_id": key,
        "prefix": key,
        "dest_key": f"{key}.copy",
        "path": key.rsplit("/", 1)[0],
        "file": body,
        "data": body,
        "files": [(body, key)],
        "parts": [],
        "part_number": 1,
        "recursive": True,
        **overrides,
    }
    return {
        name: samples[name]
        for name, parameter in inspect.signature(method).parameters.items()
        if name in samples or parameter.default is inspect.Parameter.empty
    }


async def _drain(stream: AsyncIterator[bytes]) -> bytes:
    return b"".join([chunk async for chunk in stream])


async def provider_call(
    provider: Any, name: str, arguments: dict[str, Any]
) -> tuple[Any, BaseException | None]:
    """Call one provider method to completion (async generators are drained)."""
    method = getattr(provider, name)
    if inspect.isasyncgenfunction(method):
        return await outcome(_drain(method(**arguments)))
    return await outcome(method(**arguments))


def remove_files(files: Sequence[pathlib.Path]) -> None:
    """What a finished concurrent delete leaves: the files gone, their directory still there."""
    for path in files:
        with suppress(FileNotFoundError):
            _real_unlink(path)


async def reset_local(
    box: SimpleNamespace, key: str, body: bytes, *, present: bool
) -> list[pathlib.Path]:
    """Empty the root, open a multipart session for ``key`` and store the object.

    ``present=False`` then deletes the object again, so "absent" means "deleted before the call",
    not "never uploaded". Returns the object's files (data and sidecar).
    """
    shutil.rmtree(box.root, ignore_errors=True)
    box.root.mkdir()
    await box.provider.multipart_upload_start(key)
    await box.provider.multipart_upload_part(key, key, 1, body)
    await box.provider.upload(body, key, {"a": "b"}, "text/plain")
    path = box.root / key
    files = [path, box.provider._metadata_path(path)]
    if not present:
        remove_files(files)
    return files


def _provider_function() -> str | None:
    """Innermost ``local.py`` function on the current call stack, if there is one."""
    frame = sys._getframe()
    while frame is not None:
        if frame.f_code.co_filename == local_module.__file__:
            return frame.f_code.co_name
        frame = frame.f_back
    return None


class LoopThreadAudit:
    """What ``LocalProvider`` code does on the thread that created the audit (the event loop).

    ``file_calls``: (file-system function, provider function that reached it).
    ``hashed``: how many bytes each md5 call was fed there.
    """

    def __init__(self) -> None:
        self._thread = threading.get_ident()
        self._md5 = local_module.hashlib.md5
        self.file_calls: list[tuple[str, str]] = []
        self.hashed: list[int] = []

    def on_file_call(self, primitive: str) -> None:
        function = _provider_function() if threading.get_ident() == self._thread else None
        if function is not None:
            self.file_calls.append((primitive, function))

    def _on_hash(self, size: int) -> None:
        if threading.get_ident() == self._thread:
            self.hashed.append(size)

    def md5(self, data: bytes = b"", **kwargs: Any) -> SimpleNamespace:
        self._on_hash(len(data))
        digest = self._md5(data, **kwargs)

        def update(chunk: bytes) -> None:
            self._on_hash(len(chunk))
            digest.update(chunk)

        return SimpleNamespace(update=update, hexdigest=digest.hexdigest)


@contextmanager
def loop_thread_audit(box: SimpleNamespace) -> Iterator[LoopThreadAudit]:
    audit = LoopThreadAudit()
    hashing = SimpleNamespace(md5=audit.md5)
    with listening(box, audit.on_file_call), mock.patch.object(local_module, "hashlib", hashing):
        yield audit


class _DeleteAfter:
    """File-system tap callback: delete ``files`` right after the ``step``-th call completes."""

    def __init__(self, step: int, files: Sequence[pathlib.Path]) -> None:
        self._left = step
        self._files = files

    def __call__(self, _primitive: str) -> None:
        self._left -= 1
        if self._left == 0:
            remove_files(self._files)


def outcome_summary(result: Any, raised: BaseException | None) -> tuple[str, str]:
    """How a provider call ended, in a form two runs can be compared by (no timestamps)."""
    if raised is not None:
        return "raised", type(raised).__name__
    if isinstance(result, BaseModel):
        result = result.model_dump(exclude={"last_modified"})
    elif isinstance(result, list):
        result = sorted(getattr(item, "key", item) for item in result)
    return "returned", repr(result)


async def _tapped_call(
    box: SimpleNamespace, name: str, arguments: dict[str, Any], on_call: Callable[[str], None]
) -> tuple[str, str]:
    with listening(box, on_call):
        return outcome_summary(*await provider_call(box.provider, name, arguments))


async def delete_race_outcomes(
    box: SimpleNamespace, name: str, key: str, body: bytes, **overrides: Any
) -> SimpleNamespace:
    """How ``name`` ends with the object there, deleted beforehand, and deleted mid-call.

    "Mid-call" is tried at every step, a step being one path-based file-system call the
    operation makes under the sandbox when the object is there (``racing`` is keyed by step).
    """
    arguments = local_arguments(getattr(box.provider, name), key, body, **overrides)
    steps: list[str] = []
    await reset_local(box, key, body, present=True)
    there = await _tapped_call(box, name, arguments, steps.append)
    await reset_local(box, key, body, present=False)
    gone = await _tapped_call(box, name, arguments, lambda _primitive: None)
    racing = {}
    for step, primitive in enumerate(steps, start=1):
        files = await reset_local(box, key, body, present=True)
        racing[(step, primitive)] = await _tapped_call(
            box, name, arguments, _DeleteAfter(step, files)
        )
    return SimpleNamespace(there=there, gone=gone, racing=racing)


# ---------------------------------------------------------------------------
# Relay upload: nothing is left behind on any error path
# ---------------------------------------------------------------------------

_INTERRUPTIONS = st.sampled_from(
    [RuntimeError, FileAssetKeyConflictException, asyncio.CancelledError, Interrupt]
)


# bug 64d2289: a relay upload whose DB write failed left the uploaded object orphaned in storage.
# real: FileAssetApplicationService (the fix is its cleanup); modelled: repository (AssetTable,
# failing on demand) and storage port (World)
@given(
    chunks=st.lists(st.binary(max_size=16), max_size=6),
    failure=st.none() | _INTERRUPTIONS,
    cleanup_fails=st.booleans(),
)
async def test_relay_upload_never_leaves_an_object_without_a_row(
    chunks: list[bytes], failure: type[BaseException] | None, cleanup_fails: bool
) -> None:
    world = World()
    world.table.fail_create = failure("db write failed") if failure else None
    world.fail_delete = RuntimeError("storage down") if cleanup_fails else None

    _, raised = await outcome(
        world.service.relay_upload_stream(
            user_id=OWNER, file_stream=aiter_chunks(chunks), filename="a.bin", kind="uploads"
        )
    )

    # the caller sees the DB failure itself, never the cleanup's own failure
    assert raised is world.table.fail_create
    row_keys = {row.key for row in world.table.rows.values()}
    if failure is None:
        assert set(world.objects) == row_keys and len(row_keys) == 1
        assert [meta.size for meta in world.objects.values()] == [sum(map(len, chunks))]
    elif cleanup_fails:
        assert world.delete_attempts == list(world.objects) and not row_keys
    else:
        assert world.objects == {} and not row_keys


_PART = 8  # scaled-down part size: same control flow as the real 5 MiB threshold


class RecordingMultipart(_FakeAdvancedProvider):
    """Multipart backend that keeps every part and can fail at one chosen call."""

    def __init__(self, fail_at: tuple[str, int] | None = None, error: BaseException | None = None):
        super().__init__()
        self.sessions: dict[str, list[bytes]] = {}
        self.closed: list[tuple[str, str]] = []
        self.listed_parts: list[dict] = []
        self.plain_uploads: list[bytes] = []
        self._fail_at = fail_at
        self._error = error
        self._seen: Counter[str] = Counter()

    def _maybe_fail(self, operation: str) -> None:
        self._seen[operation] += 1
        if self._error is not None and self._fail_at == (operation, self._seen[operation]):
            raise self._error

    async def multipart_upload_start(self, key: str, content_type: str | None = None) -> str:
        self._maybe_fail("start")
        upload_id = f"upload-{len(self.sessions) + 1}"
        self.sessions[upload_id] = []
        return upload_id

    async def multipart_upload_part(
        self, key: str, upload_id: str, part_number: int, data: bytes
    ) -> str:
        self._maybe_fail("part")
        assert part_number == len(self.sessions[upload_id]) + 1
        self.sessions[upload_id].append(data)
        return f"etag-{part_number}"

    async def multipart_upload_complete(self, upload_id: str, key: str, parts: list[dict]):
        self._maybe_fail("complete")
        self.closed.append(("completed", upload_id))
        self.listed_parts = parts
        return UploadResult(key=key, etag="final", size=0)

    async def multipart_upload_abort(self, upload_id: str, key: str) -> None:
        self.closed.append(("aborted", upload_id))

    async def upload(self, data, key, metadata=None, content_type=None):
        self._maybe_fail("upload")
        self.plain_uploads.append(data)
        return UploadResult(key=key, etag="small", size=len(data))


async def _failing_stream(
    chunks: Sequence[bytes], fail_before: int | None, error: BaseException
) -> AsyncIterator[bytes]:
    for index, chunk in enumerate(chunks):
        if index == fail_before:
            raise error
        yield chunk
    if fail_before is not None:
        raise error


_FAILURE_SITES = st.none() | st.tuples(
    st.sampled_from(["stream", "start", "part", "complete", "upload"]), st.integers(1, 4)
)


def _assert_whole_stream_stored(provider: RecordingMultipart, data: bytes) -> None:
    if not provider.sessions:
        assert provider.plain_uploads == [data] and len(data) < _PART
        return
    (parts,) = provider.sessions.values()
    assert provider.plain_uploads == [] and b"".join(parts) == data
    assert all(len(part) == _PART for part in parts[:-1]) and 0 < len(parts[-1]) <= _PART
    assert provider.listed_parts == [
        {"PartNumber": number, "ETag": f"etag-{number}"} for number in range(1, len(parts) + 1)
    ]


# bug 64d2289: a multipart session opened by upload_stream stayed open when the upload failed.
# real: StorageProviderPortAdapter (the abort-on-failure half of the fix); modelled: the provider
# (RecordingMultipart). The other half, multipart_upload_abort of each provider, runs for real in
# test_every_provider_discards_the_parts_of_a_failed_multipart_upload below
@given(
    chunks=st.lists(st.binary(max_size=3 * _PART), max_size=6),
    site=_FAILURE_SITES,
    error_type=_INTERRUPTIONS,
)
async def test_upload_stream_closes_every_multipart_session_exactly_once(
    chunks: list[bytes], site: tuple[str, int] | None, error_type: type[BaseException]
) -> None:
    error = error_type("injected")
    provider = RecordingMultipart(site, error)
    fail_before = site[1] - 1 if site and site[0] == "stream" else None
    stream = _failing_stream(chunks, fail_before, error)

    with mock.patch.object(storage_port_module, "_PART_SIZE", _PART):
        result, raised = await outcome(
            StorageProviderPortAdapter(provider).upload_stream(stream, "k/a.bin")
        )

    closed_ids = [upload_id for _, upload_id in provider.closed]
    assert sorted(closed_ids) == sorted(provider.sessions)  # each opened session closed once
    data = b"".join(chunks)
    if raised is None:
        assert {verb for verb, _ in provider.closed} <= {"completed"}
        assert result.size == len(data)
        _assert_whole_stream_stored(provider, data)
    else:
        assert raised is error
        assert {verb for verb, _ in provider.closed} <= {"aborted"}


# ---------------------------------------------------------------------------
# Multipart abort: the provider half, on the real providers
# ---------------------------------------------------------------------------


class _Endpoint:
    """The multipart bookkeeping of an object-storage service: which sessions are still open.

    As on S3 and OSS, a session is addressed by key and upload id together, so closing one with
    the wrong pair closes nothing.
    """

    def __init__(self) -> None:
        self.open: dict[str, str] = {}
        self.completed: list[str] = []
        self._started = 0

    def start(self, key: str) -> str:
        self._started += 1
        self.open[f"upload-{self._started}"] = key
        return f"upload-{self._started}"

    def close(self, key: str, upload_id: str, *, completed: bool) -> None:
        if self.open.get(upload_id) != key:
            raise LookupError("NoSuchUpload")
        del self.open[upload_id]
        if completed:
            self.completed.append(key)


class _S3Client(_Endpoint):
    """The boto3 calls S3Provider makes for a multipart upload."""

    def create_multipart_upload(self, **call: Any) -> dict[str, str]:
        return {"UploadId": self.start(call["Key"])}

    def upload_part(self, **call: Any) -> dict[str, str]:
        return {"ETag": f"etag-{call['PartNumber']}"}

    def complete_multipart_upload(self, **call: Any) -> dict[str, str]:
        self.close(call["Key"], call["UploadId"], completed=True)
        return {"ETag": '"final"'}

    def abort_multipart_upload(self, **call: Any) -> None:
        self.close(call["Key"], call["UploadId"], completed=False)


class _OssBucket(_Endpoint):
    """The oss2 calls OSSProvider makes for a multipart upload."""

    def init_multipart_upload(self, key: str, headers: dict | None = None) -> SimpleNamespace:
        return SimpleNamespace(upload_id=self.start(key))

    def upload_part(self, key: str, upload_id: str, number: int, data: bytes) -> SimpleNamespace:
        return SimpleNamespace(etag=f"etag-{number}")

    def complete_multipart_upload(self, key: str, upload_id: str, parts: list) -> SimpleNamespace:
        self.close(key, upload_id, completed=True)
        return SimpleNamespace(etag="final")

    def abort_multipart_upload(self, key: str, upload_id: str) -> None:
        self.close(key, upload_id, completed=False)


def _multipart_backend(name: str, root: pathlib.Path) -> SimpleNamespace:
    """One real provider, on a backend that can say what it still holds."""
    if name == "local":
        config = StorageConfig(type=StorageType.LOCAL, local_base_path=str(root))

        def files(*, parts: bool) -> list[str]:
            found = [path.relative_to(root) for path in root.rglob("*") if path.is_file()]
            return sorted(str(path) for path in found if (path.parts[0] == ".uploads") == parts)

        return SimpleNamespace(
            provider=LocalProvider(config),
            open_sessions=lambda: files(parts=True),
            stored=lambda: files(parts=False),
        )
    endpoint: _Endpoint
    if name == "s3":
        endpoint = _S3Client()
        provider: Any = S3Provider(endpoint, StorageConfig(type=StorageType.S3, bucket="bucket-a"))
    else:
        from infrastructure.external.storage.providers.oss import OSSProvider

        endpoint = _OssBucket()
        provider = OSSProvider(endpoint, StorageConfig(type=StorageType.OSS, bucket="bucket-a"))
    return SimpleNamespace(
        provider=provider,
        open_sessions=lambda: sorted(endpoint.open),
        stored=lambda: endpoint.completed,
    )


@contextmanager
def _failing_call(
    provider: Any, operation: str | None, nth: int, error: BaseException
) -> Iterator[None]:
    """Make the provider's nth ``multipart_upload_<operation>`` raise; all other calls are real."""
    if operation is None:
        yield
        return
    name = f"multipart_upload_{operation}"
    real, calls = getattr(provider, name), itertools.count(1)

    async def call(*args: Any, **kwargs: Any) -> Any:
        if next(calls) == nth:
            raise error
        return await real(*args, **kwargs)

    with mock.patch.object(provider, name, call):
        yield


_ABORT_SITES = st.none() | st.tuples(
    st.sampled_from(["stream", "part", "complete"]), st.integers(1, 3)
)
# OSSProvider completes an upload with the SDK's own part objects, so that case needs the SDK
_NEEDS_OSS2 = pytest.mark.skipif(importlib.util.find_spec("oss2") is None, reason="needs oss2")


# bug 64d2289 (provider half): every provider gained multipart_upload_abort, so that the parts of
# a failed upload are discarded instead of staying in the bucket. Law: however an upload that
# went multipart ends, the backend holds no open session; a failed one stored nothing, a
# successful one exactly its key.
# real: port adapter, middleware wrapper, LocalProvider on a real directory, S3Provider and
# OSSProvider; modelled: the S3 / OSS service behind the SDK (_Endpoint keeps the SDK's call
# shapes and the open sessions)
@pytest.mark.parametrize("name", ["local", "s3", pytest.param("oss", marks=_NEEDS_OSS2)])
@hypothesis_settings(max_examples=10)
@given(
    tail=st.lists(st.binary(max_size=2 * _PART), max_size=3),
    site=_ABORT_SITES,
    error_type=_INTERRUPTIONS,
    depth=st.integers(0, 2),
)
async def test_every_provider_discards_the_parts_of_a_failed_multipart_upload(
    name: str,
    tail: list[bytes],
    site: tuple[str, int] | None,
    error_type: type[BaseException],
    depth: int,
) -> None:
    chunks = [bytes(_PART), *tail]  # the first chunk alone crosses the part size
    error = error_type("injected")
    place, nth = site or (None, 0)
    with tempfile.TemporaryDirectory() as root, capture_logs():
        backend = _multipart_backend(name, pathlib.Path(root))
        port = StorageProviderPortAdapter(_wrap(backend.provider, depth))
        stream = _failing_stream(chunks, nth if place == "stream" else None, error)
        call = _failing_call(backend.provider, None if place == "stream" else place, nth, error)
        with mock.patch.object(storage_port_module, "_PART_SIZE", _PART), call:
            _, raised = await outcome(port.upload_stream(stream, "k/a.bin"))

        assert raised is None or raised is error
        assert backend.open_sessions() == []
        assert backend.stored() == ([] if raised else ["k/a.bin"])


# ---------------------------------------------------------------------------
# Middleware wrapper transparency
# ---------------------------------------------------------------------------


class _Innermost:
    """Provider that answers every public method by recording the call."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple, dict]] = []

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_") or name in {"provider", "config", "aclose"}:
            raise AttributeError(name)

        async def _record(*args: Any, **kwargs: Any) -> tuple[str, str]:
            self.calls.append((name, args, kwargs))
            return (name, "result")

        return _record


def _wrap(provider: Any, depth: int) -> Any:
    for _ in range(depth):
        provider = MiddlewareStorage(provider, [LoggingMiddleware()])
    return provider


def _own_methods(protocol: type) -> list[str]:
    return sorted(
        name
        for name, member in vars(protocol).items()
        if inspect.isfunction(member) and not name.startswith("_")
    )


# bug 4063c0e: the middleware wrapper hid multipart/batch/directory methods, so wrapped providers
# were judged "no multipart support" and uploads past the part size failed.
# real: MiddlewareStorage; modelled: the innermost provider, which only records what reaches it
@pytest.mark.parametrize("depth", [1, 2, 3])
async def test_wrapped_provider_keeps_every_advanced_capability(depth: int) -> None:
    advanced_only = _own_methods(AdvancedStorageProvider)
    assert advanced_only, "protocol introspection found nothing to check"
    for name in advanced_only:
        inner = _Innermost()
        wrapped = _wrap(inner, depth)
        assert isinstance(wrapped, AdvancedStorageProvider)

        signature = inspect.signature(getattr(AdvancedStorageProvider, name))
        sent = {parameter: object() for parameter in list(signature.parameters)[1:]}
        result = await getattr(wrapped, name)(**sent)

        ((called, args, kwargs),) = inner.calls
        assert called == name and result == (name, "result")
        assert signature.bind(None, *args, **kwargs).arguments == {"self": None, **sent}


_INNERMOST = ["a provider with nothing to close", "a provider with aclose", "the real S3Provider"]


# bug 4063c0e: shutdown_storage_client dropped the client without closing the wrapped provider
# (and S3Provider had no aclose to close its connection pool with).
# real: shutdown_storage_client, MiddlewareStorage and, in the third case, S3Provider.aclose;
# modelled: the boto3 client (only its close() is observed) and the other two innermost providers
@given(depth=st.integers(0, 4), innermost=st.sampled_from(_INNERMOST), close_fails=st.booleans())
async def test_shutdown_closes_the_innermost_provider_exactly_once(
    depth: int, innermost: str, close_fails: bool
) -> None:
    closes: list[int] = []

    def close() -> None:
        closes.append(1)
        if close_fails:
            raise RuntimeError("pool already closed")

    async def aclose() -> None:
        close()

    s3_config = StorageConfig(type=StorageType.S3, bucket="bucket-a")
    client: Any = {
        "a provider with nothing to close": SimpleNamespace(),
        "a provider with aclose": SimpleNamespace(aclose=aclose),
        "the real S3Provider": S3Provider(SimpleNamespace(close=close), s3_config),
    }[innermost]
    for _ in range(depth):
        client = MiddlewareStorage(client, [])

    with mock.patch.object(storage_package, "_storage_client", client), capture_logs():
        await storage_package.shutdown_storage_client()
        assert storage_package.get_storage_client() is None
    assert len(closes) == int(innermost != "a provider with nothing to close")


# bug d98e5a1: info() read ``config`` off the middleware wrapper and reported an empty storage
# type, which the file_assets CHECK constraint then rejected (every upload failed).
# real: StorageProviderPortAdapter.info and MiddlewareStorage; modelled: the innermost provider
@given(
    depth=st.integers(0, 4),
    bucket=st.none() | st.text(max_size=20),
    region=st.none() | st.text(max_size=20),
)
def test_storage_info_sees_through_any_number_of_wrappers(
    depth: int, bucket: str | None, region: str | None
) -> None:
    allowed = check_values(FileAssetModel.__table__, "storage_type")
    for storage_type in StorageType:
        config = StorageConfig(type=storage_type, bucket=bucket, region=region)
        provider = _wrap(SimpleNamespace(config=config), depth)

        info = StorageProviderPortAdapter(provider).info()

        assert (info.type, info.bucket, info.region) == (storage_type.value, bucket, region)
        assert info.type in allowed


# ---------------------------------------------------------------------------
# Repository error mapping (real SQLite)
# ---------------------------------------------------------------------------


def _new_asset(key: str, **fields: Any) -> FileAsset:
    now = utcnow()
    return FileAsset(id=None, key=key, status="pending", created_at=now, updated_at=now, **fields)


# bug 4063c0e: a duplicate key surfaced as a raw IntegrityError (500) instead of a domain conflict
# bug d98e5a1: ...and the first fix then reported every IntegrityError as that key conflict.
# real: SQLAlchemy repository, ORM model and SQL on SQLite. The conflict is recognised by the
# driver's message text; the PostgreSQL wording ("uq_file_assets_key") is not exercised here
@hypothesis_settings(max_examples=15, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(key=KEYS, bad_type=st.text(max_size=16))
async def test_repository_reports_exactly_the_key_collision_as_a_conflict(
    sqlite_session, key: str, bad_type: str
) -> None:
    allowed = check_values(FileAssetModel.__table__, "storage_type")
    async with sqlite_session() as session:
        repository = SQLAlchemyFileAssetRepository(session)
        await repository.create(_new_asset(key, owner_id=OWNER))

        with pytest.raises(FileAssetKeyConflictException) as conflict:
            await repository.create(_new_asset(key, owner_id=STRANGER))
        assert conflict.value.details == {"key": key}
        await session.rollback()

        other = _new_asset(f"{key}-other", storage_type=bad_type)
        if bad_type in allowed:
            assert (await repository.create(other)).id is not None
        else:
            with pytest.raises(IntegrityError):
                await repository.create(other)


# ---------------------------------------------------------------------------
# Direct upload confirmation
# ---------------------------------------------------------------------------


def _confirm_against_delete() -> Race:
    world = World(pause_here)
    asset = world.table.seed(status="pending", metadata={"expected_size": 10})
    world.put_object(asset.key, size=10)
    confirm = world.service.confirm_direct_upload(asset_id=asset.id, owner_id=OWNER)
    delete = world.service.soft_delete(asset.id, owner_id=OWNER)
    return Race([confirm, delete], world)


# bug 5915e48: activation resurrected an asset that was soft-deleted between confirm's reload
# and its write (every interleaving of confirm and delete, statement by statement).
# real: FileAssetApplicationService, i.e. the half of the fix that makes confirm use the guarded
# write; modelled: the repository (AssetTable re-implements the ``deleted_at IS NULL`` guard, so
# this test cannot see the guard missing from the real repository) and the storage port. The
# repository half runs for real in test_a_guarded_write_never_changes_a_deleted_row below
def test_a_concurrent_confirm_never_undoes_a_delete() -> None:
    schedules = list(explore(_confirm_against_delete))
    for race, trace in schedules:
        row = race.world.table.rows[1]
        assert 1 in race.results, trace  # the delete itself always succeeds
        assert (row.status, row.deleted_at is not None) == ("deleted", True), trace
        if 0 in race.errors:
            assert isinstance(race.errors[0], FileAssetNotFoundException), trace
    assert len(schedules) > 10  # the two requests really were interleaved


# ---------------------------------------------------------------------------
# Guarded write: the repository half, on the real repository
# ---------------------------------------------------------------------------

_WRITE_KINDS: dict[str, Callable[[FileAsset], None]] = {
    "activate": FileAsset.mark_active,
    "reopen": FileAsset.mark_pending,
    "describe": lambda asset: asset.update_object_metadata(size=asset.size + 1, etag="etag"),
}
_HOLDERS = ["first", "second"]
_ROW_STEP = st.tuples(st.sampled_from(["read", *_WRITE_KINDS]), st.sampled_from(_HOLDERS))
_ROW_DELETE = st.tuples(st.just("delete"), st.sampled_from(_HOLDERS))
# reads and writes, then (usually) a delete, then more reads, writes and deletes
_ROW_HISTORIES = st.builds(
    lambda before, delete, after: [*before, *delete, *after],
    st.lists(_ROW_STEP, max_size=3),
    st.lists(_ROW_DELETE, max_size=1),
    st.lists(_ROW_STEP | _ROW_DELETE, max_size=4),
)


async def committed(
    sessions: Any, call: Callable[[SQLAlchemyFileAssetRepository], Awaitable[Any]]
) -> Any:
    """Run one call on the real repository in its own session and commit it."""
    async with sessions() as session:
        result = await call(SQLAlchemyFileAssetRepository(session))
        await session.commit()
        return result


class _GuardedRow:
    """One ``file_assets`` row behind the real repository, and what the law says it holds.

    Each holder is a request that read the row earlier and writes its (possibly stale) copy
    back later, every statement in its own committed transaction.
    """

    def __init__(self, sessions: Any, asset: FileAsset) -> None:
        self._sessions = sessions
        self._id = asset.id
        self._held: dict[str, FileAsset] = {}
        self._deleted = False
        self._expected = (asset.status, asset.size)

    async def read(self, holder: str) -> None:
        found = await committed(self._sessions, lambda repo: repo.get_by_id(self._id))
        assert (found is None) == self._deleted
        self._held.pop(holder, None)
        if found is not None:
            self._held[holder] = found

    async def delete(self, holder: str) -> None:
        copy = self._held[holder]
        copy.mark_deleted()
        await committed(self._sessions, lambda repo: repo.update(copy))
        self._deleted, self._expected = True, (copy.status, copy.size)

    async def write(self, holder: str, kind: str) -> None:
        copy = self._held[holder]
        _WRITE_KINDS[kind](copy)
        _, raised = await outcome(
            committed(self._sessions, lambda repo: repo.update_if_not_deleted(copy))
        )
        if self._deleted:  # a delete is final: the write is refused and changes nothing
            assert isinstance(raised, FileAssetNotFoundException), (holder, kind)
        else:
            assert raised is None, (holder, kind)
            self._expected = (copy.status, copy.size)

    async def step(self, verb: str, holder: str) -> None:
        if verb == "read":
            await self.read(holder)
        elif holder in self._held:
            await (self.delete(holder) if verb == "delete" else self.write(holder, verb))
        row = await committed(
            self._sessions, lambda repo: repo.get_by_id(self._id, include_deleted=True)
        )
        assert (row.status, row.size) == self._expected, (verb, holder)
        assert (row.deleted_at is not None) == self._deleted == (row.status == "deleted")


# bug 5915e48 (repository half; real SQLAlchemy repository and real SQL on SQLite): the
# activation write must be guarded by ``deleted_at IS NULL``. Two requests have read a pending
# or active row; for any later order of re-reads, deletes and guarded writes (activate / reopen
# / describe) of their possibly stale copies, a guarded write that comes after a committed
# delete is refused and leaves the row deleted, and one that comes before it is applied.
# Nothing is modelled, but every statement is its own committed transaction: this checks the
# WHERE clause of the write, not what two open PostgreSQL transactions see of each other
@hypothesis_settings(max_examples=15, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(initial=st.sampled_from(["pending", "active"]), steps=_ROW_HISTORIES)
async def test_a_guarded_write_never_changes_a_deleted_row(
    sqlite_engine, initial: str, steps: list[tuple[str, str]]
) -> None:
    async with sqlite_engine() as engine:
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        asset = await committed(
            sessions, lambda repo: repo.create(_new_asset("k/a.bin", owner_id=OWNER))
        )
        if initial == "active":
            asset.mark_active()
            await committed(sessions, lambda repo: repo.update(asset))

        row = _GuardedRow(sessions, asset)
        for verb, holder in [*(("read", holder) for holder in _HOLDERS), *steps]:
            await row.step(verb, holder)


_SPELLINGS = [*MEDIA_TYPES, "IMAGE/PNG", "image/png; charset=binary", "Text/Plain;q=1"]


def _base_type(media_type: str) -> str:
    return media_type.split(";")[0].strip().lower()


@st.composite
def _direct_uploads(draw: st.DrawFn) -> SimpleNamespace:
    stored = st.builds(
        ObjectMetadata,
        etag=st.just("etag"),
        content_type=st.none() | st.sampled_from(_SPELLINGS),
        size=st.integers(0, 8),
    )
    return SimpleNamespace(
        declared=draw(st.integers(0, 6)),  # 0 means "size not declared"
        presigned_type=draw(st.sampled_from(MEDIA_TYPES)),
        max_size=draw(st.sampled_from([0, 3, 5, 100])),  # 0 disables the limit
        allowlist=draw(st.none() | st.lists(st.sampled_from(_SPELLINGS), max_size=3)),
        stored=draw(st.none() | stored),
        by_key=draw(st.booleans()),
        delete_fails=draw(st.booleans()),
    )


def _complies(case: SimpleNamespace) -> bool:
    """The presign policy, restated: what the stored object must satisfy to be activated."""
    size = case.stored.size
    size_ok = (not case.max_size or size <= case.max_size) and case.declared in (0, size)
    actual_type = case.stored.content_type or case.presigned_type
    allowed = {_base_type(entry) for entry in case.allowlist or []}
    return size_ok and (not allowed or _base_type(actual_type) in allowed)


def _assert_rejected(world: World, case: SimpleNamespace, key: str, raised: Any) -> None:
    row = world.table.rows[1]
    assert isinstance(raised, BusinessException)
    assert not isinstance(raised, (FileNotUploadedException, FileAssetNotFoundException))
    assert (row.status, row.deleted_at is not None) == ("deleted", True)
    assert world.delete_attempts == [key]
    assert (key in world.objects) == case.delete_fails


# bug 5915e48: confirm activated whatever was in storage, even when it broke the presign policy
# bug 4063c0e: confirm kept a DB transaction open across the storage round trip.
# real: FileAssetApplicationService (both fixes live there); modelled: repository (AssetTable),
# storage port (World) and the unit of work, which only counts whether one is open
@given(case=_direct_uploads())
async def test_confirm_activates_exactly_the_objects_that_satisfy_the_presign_policy(
    case: SimpleNamespace,
) -> None:
    world = World()
    asset = world.table.seed(
        status="pending",
        content_type=case.presigned_type,
        metadata={"expected_size": case.declared},
    )
    if case.stored is not None:
        world.objects[asset.key] = case.stored
    world.fail_delete = RuntimeError("storage down") if case.delete_fails else None
    target = {"key": asset.key} if case.by_key else {"asset_id": asset.id}

    with storage_settings(presign_max_size=case.max_size, presign_content_types=case.allowlist):
        result, raised = await outcome(
            world.service.confirm_direct_upload(owner_id=OWNER, **target)
        )

    assert world.storage_calls_inside_uow == []
    row = world.table.rows[asset.id]
    if case.stored is None:
        assert isinstance(raised, FileNotUploadedException)
        assert (row.status, world.delete_attempts) == ("pending", [])
    elif _complies(case):
        assert raised is None and result.status == row.status == "active"
        assert (row.size, row.deleted_at) == (case.stored.size, None)
        assert world.delete_attempts == []
    else:
        _assert_rejected(world, case, asset.key, raised)


# bug 5915e48: replaying a presign minted a fresh write URL for an already confirmed or deleted
# asset, signed from fields the client had cached instead of the stored asset.
# real: FileAssetApplicationService; modelled: repository (AssetTable) and storage port (World
# records what it is asked to sign). The signing itself runs for real in
# test_a_write_url_binds_the_declared_size_through_the_whole_stack
@given(
    caller=st.sampled_from([OWNER, STRANGER]),
    key=KEYS,
    content_type=st.none() | st.sampled_from(MEDIA_TYPES),
    declared=st.integers(0, 10),
    method=st.sampled_from(["PUT", "POST"]),
)
async def test_write_urls_are_minted_only_for_the_callers_pending_assets(
    caller: int, key: str, content_type: str | None, declared: int, method: str
) -> None:
    for status in STATUSES:
        world = World()
        asset = world.table.seed(
            status=status,
            key=key,
            content_type=content_type,
            metadata={"expected_size": declared},
        )

        _, raised = await outcome(
            world.service.generate_upload_presign(
                asset_id=asset.id, owner_id=caller, method=method, expires_in=600
            )
        )

        if caller == OWNER and status == "pending":
            assert raised is None
            assert world.minted == [
                {
                    "key": key,
                    "method": method,
                    "content_type": content_type,
                    "content_length": declared or None,
                    "disposition": None,
                }
            ]
        else:
            expected = FileUploadClosedException if caller == OWNER else FileAssetNotFoundException
            assert isinstance(raised, expected) and world.minted == []
        assert world.storage_calls_inside_uow == []


# ---------------------------------------------------------------------------
# Idempotent presign
# ---------------------------------------------------------------------------

_PRESIGN_ERRORS = st.sampled_from(
    [
        lambda: UnsupportedMimeTypeException("application/x-msdownload"),
        lambda: FileTooLargeException(size=2, max_size=1),
        lambda: RuntimeError("storage down"),
        lambda: ValueError("bad key"),
    ]
)


# bug 5915e48: a failed presign kept its idempotency lock, so every retry was refused as
# "in progress" until the lock TTL ran out.
# real: presign route handler, IdempotencyContext, IdempotencyService (the fix is in the
# context); modelled: the store (IdemStore) and the file service (ScriptedFiles)
@given(failures=st.lists(_PRESIGN_ERRORS, max_size=3))
async def test_a_failed_presign_never_consumes_the_idempotency_key(
    failures: list[Callable[[], Exception]],
) -> None:
    store = IdemStore()
    errors = [make() for make in failures]
    files = ScriptedFiles(errors)

    for error in errors:
        _, raised = await outcome(presign(store, files))
        assert raised is error  # the real error every time, never "in progress"
        assert store.locks == set()

    first, raised = await outcome(presign(store, files))
    assert raised is None and len(files.executed) == 1
    replay, raised = await outcome(presign(store, files))
    assert raised is None and len(files.executed) == 1
    assert replay.data.file == first.data.file and store.locks == set()


# bug 5915e48: idempotency records were keyed by the bare header value, so two users sending
# the same Idempotency-Key shared one record.
# real: route handler, IdempotencyContext, IdempotencyService (the fix is its store key);
# modelled: the store (IdemStore) and the file service (ScriptedFiles)
@given(
    calls=st.lists(
        st.tuples(st.sampled_from([1, 2, 3]), st.sampled_from(["retry-key-1", "retry-key-2"])),
        min_size=1,
        max_size=6,
    )
)
async def test_idempotency_records_are_private_to_each_user(calls: list[tuple[int, str]]) -> None:
    store, files = IdemStore(), ScriptedFiles()
    file_of: dict[tuple[int, str], int] = {}

    for user_id, key in calls:
        response, raised = await outcome(presign(store, files, user_id=user_id, key=key))
        assert raised is None
        file_id = response.data.file.id
        assert file_of.setdefault((user_id, key), file_id) == file_id

    assert len(set(file_of.values())) == len(file_of) == len(files.executed)


_TOKENS = st.text(alphabet=st.characters(min_codepoint=33, max_codepoint=126), min_size=1)


# bug 5915e48: the idempotency subject was a hash of the Authorization header, so a retry sent
# after a token refresh no longer matched its own record and executed again.
# real: the route's own idempotency dependency (where the subject is chosen), context, service;
# modelled: the store (IdemStore) and the file service (ScriptedFiles)
@given(tokens=st.lists(_TOKENS, min_size=2, max_size=4), user_id=st.integers(1, 2**31 - 1))
async def test_idempotent_replay_survives_any_change_of_access_token(
    tokens: list[str], user_id: int
) -> None:
    store, files = IdemStore(), ScriptedFiles()
    file_ids = set()

    for token in tokens:
        response = await presign(store, files, user_id=user_id, authorization=f"Bearer {token}")
        file_ids.add(response.data.file.id)

    assert len(file_ids) == 1 and len(files.executed) == 1


class FlakyCache:
    """Redis client stand-in: each call fails as an outage where the schedule says so."""

    def __init__(self, outages: Sequence[bool]) -> None:
        self._outages = iter(outages)
        self._data: dict[str, Any] = {}

    def _call(self) -> None:
        if next(self._outages, False):
            raise CacheUnavailableError("redis down")

    async def get(self, key: str) -> Any:
        self._call()
        return self._data.get(key)

    async def set(self, key: str, value: Any, ttl: int | None = None, nx: bool = False) -> bool:
        self._call()
        if nx and key in self._data:
            return False
        self._data[key] = value
        return True

    async def delete(self, *keys: str) -> int:
        self._call()
        return sum(self._data.pop(key, None) is not None for key in keys)


# bug 4063c0e / d865077: a Redis outage looked like "lock already held", so the request was
# refused as "in progress" instead of running without deduplication.
# real: route handler, IdempotencyContext, IdempotencyService, RedisIdempotencyStore; modelled:
# the Redis client (FlakyCache raises the client's own CacheUnavailableError where the schedule
# says so; that the real client raises it on an outage belongs to the cache area's tests) and
# the file service (ScriptedFiles)
@given(outages=st.lists(st.booleans(), max_size=5))
async def test_presign_runs_exactly_once_through_any_idempotency_store_outage(
    outages: list[bool],
) -> None:
    cache = FlakyCache(outages)

    async def _client() -> FlakyCache:
        return cache

    files = ScriptedFiles()
    with mock.patch.object(idempotency_store_module, "get_redis_client", _client):
        response, raised = await outcome(presign(RedisIdempotencyStore(), files))

    assert raised is None and len(files.executed) == 1
    assert response.data.file.id == 1


# ---------------------------------------------------------------------------
# Providers
# ---------------------------------------------------------------------------


@functools.lru_cache(maxsize=1)
def _real_s3() -> S3Provider:
    """S3Provider on a real boto3 client; presigning is local arithmetic, no network."""
    boto3 = pytest.importorskip("boto3")
    config = pytest.importorskip("botocore.config").Config(signature_version="s3v4")
    client = boto3.client(
        "s3",
        region_name="us-east-1",
        aws_access_key_id="test-access-key",
        aws_secret_access_key="test-secret-key",  # nosec B106 - not a real credential
        config=config,
    )
    return S3Provider(client, StorageConfig(type=StorageType.S3, bucket="bucket-a"))


def _size_binding(presigned: Any) -> Any:
    """How a presigned S3 upload request restricts the size of the body it will accept."""
    if presigned.method == "POST":
        conditions = json.loads(base64.b64decode(presigned.fields["policy"]))["conditions"]
        return [entry for entry in conditions if isinstance(entry, list)]
    signed_headers = parse_qs(urlsplit(presigned.url).query)["X-Amz-SignedHeaders"][0]
    return "content-length" in signed_headers.split(";")


def _expected_binding(method: str, size: int | None) -> Any:
    if method == "POST":
        return [["content-length-range", size, size]] if size else []
    return bool(size)


# bug 5915e48: S3 presigned PUT/POST requests did not bind the declared size, so a client could
# upload any size with a URL issued for a small file.
# real: S3Provider and the boto3 signer (offline); nothing is modelled, nothing is sent
@hypothesis_settings(max_examples=25)
@given(
    size=st.none() | st.integers(0, 5 * 2**30),
    content_type=st.none() | st.sampled_from(MEDIA_TYPES),
)
async def test_s3_presign_binds_the_declared_size(
    size: int | None, content_type: str | None
) -> None:
    provider = _real_s3()

    for method in ("PUT", "POST"):
        presigned = await provider.generate_presigned_url(
            "k/a.bin", 600, method, content_type, content_length=size
        )
        assert _size_binding(presigned) == _expected_binding(method, size), method


# bug 5915e48 (the whole chain): the declared size has to survive every hop between the request
# and the signature (service -> port adapter -> middleware wrapper -> provider), for the first
# presign and for a replay of it.
# real: FileAssetApplicationService, StorageProviderPortAdapter, MiddlewareStorage, S3Provider
# and the boto3 signer; modelled: the repository (AssetTable)
@hypothesis_settings(max_examples=15)
@given(
    size=st.integers(0, 2**20),
    content_type=st.none() | st.sampled_from(MEDIA_TYPES),
    method=st.sampled_from(["PUT", "POST"]),
    depth=st.integers(0, 2),
    replay=st.booleans(),
)
async def test_a_write_url_binds_the_declared_size_through_the_whole_stack(
    size: int, content_type: str | None, method: str, depth: int, replay: bool
) -> None:
    world = World()
    port = StorageProviderPortAdapter(_wrap(_real_s3(), depth))
    service = FileAssetApplicationService(uow_factory=world.uow, storage=port)

    with storage_settings(presign_max_size=2**20, presign_content_types=None), capture_logs():
        summary, presigned = await service.presign_upload(
            user_id=OWNER,
            filename="a.bin",
            mime_type=content_type,
            size_bytes=size,
            kind="uploads",
            method=method,
        )
        if replay:
            presigned = await service.generate_upload_presign(
                asset_id=summary.id, owner_id=OWNER, method=method, expires_in=600
            )

    assert _size_binding(presigned) == _expected_binding(method, size)


class _SdkError(Exception):
    def __init__(self, response: Any) -> None:
        super().__init__("sdk failure")
        self.response = response


_ERROR_CODES = st.sampled_from(
    ["NoSuchKey", "404", "AccessDenied", "403", "SlowDown", "InternalError", ""]
) | st.text(max_size=8)
_ERROR_DOCUMENTS = st.fixed_dictionaries(
    {}, optional={"Code": _ERROR_CODES, "Message": st.text(max_size=5)}
)
_SDK_RESPONSES = st.one_of(
    st.none(),
    st.text(max_size=5),
    st.integers(),
    st.lists(st.integers(), max_size=2),
    st.fixed_dictionaries({}, optional={"Error": st.none() | _ERROR_DOCUMENTS}),
)


def _raiser(error: BaseException) -> Callable[..., Any]:
    def _raise(*_args: Any, **_kwargs: Any) -> Any:
        raise error

    return _raise


# bug 5915e48: the S3 error mapper crashed with AttributeError on SDK errors whose ``response``
# is None or not a dict, so those failures escaped as raw 500s instead of StorageError.
# real: S3Provider; modelled: the SDK client, which raises the generated error
@given(response=_SDK_RESPONSES, carries_response=st.booleans())
async def test_s3_error_mapping_is_total(response: Any, carries_response: bool) -> None:
    error = _SdkError(response) if carries_response else RuntimeError("socket closed")
    client = SimpleNamespace(head_object=_raiser(error))
    provider = S3Provider(client, StorageConfig(type=StorageType.S3, bucket="bucket-a"))

    with pytest.raises(StorageError) as mapped:
        await provider.get_metadata("k/a.bin")

    document = response.get("Error") if carries_response and isinstance(response, dict) else None
    code = (document or {}).get("Code", "")
    assert isinstance(mapped.value, NotFoundError) == (code in {"NoSuchKey", "404"})


def _oss_404(code: str | None, *, in_header: bool = False) -> Exception:
    """The exception oss2 itself builds for a 404 response carrying ``code`` (or no body)."""
    oss2 = pytest.importorskip("oss2")
    body = f"<Error><Code>{code}</Code><Message>m</Message></Error>".encode() if code else b""
    headers = {"x-oss-request-id": "request-1"}
    if in_header:
        headers["x-oss-err"] = base64.b64encode(body).decode()
        body = b""
    response = SimpleNamespace(status=404, headers=headers, read=lambda _amount=-1: body)
    return oss2.exceptions.make_exception(response)


def _missing_object_providers(root: str) -> dict[str, Any]:
    """One provider per way a backend reports "no such object" on a metadata lookup."""
    from infrastructure.external.storage.providers.oss import OSSProvider

    botocore_exceptions = pytest.importorskip("botocore.exceptions")
    providers: dict[str, Any] = {
        "local": LocalProvider(StorageConfig(type=StorageType.LOCAL, local_base_path=root))
    }
    for code in ("404", "NoSuchKey"):
        error = botocore_exceptions.ClientError({"Error": {"Code": code}}, "HeadObject")
        providers[f"s3 {code}"] = S3Provider(
            SimpleNamespace(head_object=_raiser(error)),
            StorageConfig(type=StorageType.S3, bucket="bucket-a"),
        )
    oss_errors = {
        "oss bodyless head": _oss_404(None),
        "oss NoSuchKey": _oss_404("NoSuchKey"),
        "oss NoSuchKey in x-oss-err": _oss_404("NoSuchKey", in_header=True),
    }
    for name, error in oss_errors.items():
        providers[name] = OSSProvider(
            SimpleNamespace(get_object_meta=_raiser(error)),
            StorageConfig(type=StorageType.OSS, bucket="bucket-a"),
        )
    return providers


_SAFE_KEYS = st.from_regex(r"[a-z0-9]{1,8}(/[a-z0-9]{1,8}){0,2}\.[a-z]{1,3}", fullmatch=True)


# bug 5915e48: /storage/complete before the object existed was a 500; every provider's "no such
# object" must reach the service as the one port-level error it turns into a retryable 409.
# real: service, port adapter, middleware wrapper, each provider's error mapping, LocalProvider
# on disk, and the exceptions botocore / oss2 themselves build for a 404; modelled: the SDK
# transport (the client raises that exception) and the repository (AssetTable)
@hypothesis_settings(max_examples=10)
@given(key=_SAFE_KEYS)
async def test_every_provider_reports_a_missing_object_as_not_uploaded(key: str) -> None:
    with tempfile.TemporaryDirectory() as root:
        for name, provider in _missing_object_providers(root).items():
            port = StorageProviderPortAdapter(_wrap(provider, 1))
            with pytest.raises(StorageObjectNotFoundError) as missing:
                await port.get_metadata(key)
            assert missing.value.key == key, name

            world = World()
            asset = world.table.seed(status="pending", key=key)
            service = FileAssetApplicationService(uow_factory=world.uow, storage=port)
            with pytest.raises(FileNotUploadedException):
                await service.confirm_direct_upload(asset_id=asset.id, owner_id=OWNER)
            assert world.table.rows[asset.id].status == "pending", name


# bug 5915e48 (other half): a missing *bucket* is a misconfiguration and must not be mistaken
# for "object not uploaded yet"
async def test_oss_missing_bucket_is_not_reported_as_a_missing_object() -> None:
    from infrastructure.external.storage.providers.oss import OSSProvider

    provider = OSSProvider(
        SimpleNamespace(get_object_meta=_raiser(_oss_404("NoSuchBucket"))),
        StorageConfig(type=StorageType.OSS, bucket="bucket-a"),
    )
    with pytest.raises(StorageError) as raised:
        await StorageProviderPortAdapter(provider).get_metadata("k/a.bin")
    assert not isinstance(raised.value, NotFoundError)


# ---------------------------------------------------------------------------
# Local provider: event-loop discipline and delete races (real files)
# ---------------------------------------------------------------------------

_LOCAL_KEY = "d/e/f.json"


def _argument_sets(provider: Any, name: str, key: str, body: bytes) -> list[dict[str, Any]]:
    """One call per way of addressing the object (only listings have more than one)."""
    method = getattr(provider, name)
    if "prefix" not in inspect.signature(method).parameters:
        return [local_arguments(method, key, body)]
    return [local_arguments(method, key, body, prefix=prefix) for prefix in listing_prefixes(key)]


# bug 4063c0e: LocalProvider did blocking disk work on the event loop (mkdir, directory scan,
# copy/move, rmtree, health probe, multipart prepare/finalize, exists/stat checks) and hashed
# whole upload buffers there. Law, checked on the real provider and a real directory for every
# public async method (read from the class) x object there / deleted: provider code makes no
# path-based file-system call on the loop thread and never feeds md5 more than one read chunk
# there. Exempt: path resolution inside _safe_path (lstat/stat), which still runs on the loop
# and is kept as a counterexample in the invariants file.
# real: LocalProvider on a real directory, nothing modelled; calls are observed at the os /
# open / aiofiles entry points. Inputs: one nested key, one body one byte longer than a chunk
async def test_local_provider_keeps_blocking_file_work_off_the_event_loop() -> None:
    body = b"x" * (READ_CHUNK + 1)
    with local_sandbox() as box, capture_logs():
        for present in (True, False):
            for name in public_async_methods(LocalProvider):
                for arguments in _argument_sets(box.provider, name, _LOCAL_KEY, body):
                    await reset_local(box, _LOCAL_KEY, body, present=present)
                    with loop_thread_audit(box) as audit:
                        await provider_call(box.provider, name, arguments)
                    label = (name, present, arguments.get("prefix"))
                    blocking = [call for call in audit.file_calls if call[1] != "_safe_path"]
                    assert blocking == [], label
                    assert max(audit.hashed, default=0) <= READ_CHUNK, label


# bug 4063c0e: download / stream_download checked exists() and then opened the file, so an
# object deleted in between surfaced as a generic StorageError instead of NotFoundError.
# Law: a call that races a delete of its object ends exactly as it would with the object there
# for the whole call or deleted before it. Checked on the real provider for every public async
# method (read from the class) except DELETE_RACE_GAPS, with the delete landing after each
# path-based file-system call the operation makes (not between two descriptor-level steps).
# real: LocalProvider on a real directory, nothing modelled. Inputs: one nested key, one body.
# Every method is either checked here or is a strict-xfail counterexample in the invariants file
async def test_local_calls_racing_a_delete_see_the_object_or_its_absence() -> None:
    methods = set(public_async_methods(LocalProvider))
    assert DELETE_RACE_GAPS <= methods
    body = b"payload"
    with local_sandbox() as box, capture_logs():
        for name in sorted(methods - DELETE_RACE_GAPS):
            race = await delete_race_outcomes(box, name, _LOCAL_KEY, body)
            for point, seen in race.racing.items():
                assert seen in (race.there, race.gone), (name, point, seen)
            if name in {"download", "stream_download"}:  # the two calls the fix was about
                assert race.there == ("returned", repr(body)), name
                assert race.gone == ("raised", "NotFoundError"), name


# ---------------------------------------------------------------------------
# Ownership on every route
# ---------------------------------------------------------------------------

_NOT_ASSET_ROUTES = {"/files", "/storage/presign-upload", "/storage/complete", "/storage/upload"}


def _no_body(_asset: FileAsset) -> None:
    return None


def _empty_body(_asset: FileAsset) -> dict[str, Any]:
    return {}


def _asset_requests() -> list[tuple[str, str, Callable[[FileAsset], dict[str, Any] | None]]]:
    """Every request that addresses one asset: ``(method, path template, JSON body builder)``.

    Derived from the routers; a new route must be classified here before this test passes.
    """
    requests: list[tuple[str, str, Callable[[FileAsset], dict[str, Any] | None]]] = []
    for route in api_routes():
        if "{asset_id}" not in route.path:
            assert route.path in _NOT_ASSET_ROUTES, f"unclassified route {route.path}"
            continue
        for method in sorted(route.methods):
            requests.append((method, route.path, _empty_body if method == "POST" else _no_body))
    complete = "/storage/complete"
    requests.append(("POST", complete, lambda asset: {"id": asset.id}))
    requests.append(("POST", complete, lambda asset: {"key": asset.key}))
    return requests


async def _send(client: AsyncClient, request: tuple, asset: FileAsset) -> tuple[int, Any]:
    method, path, body = request
    url = API_PREFIX + path.format(asset_id=asset.id)
    response = await client.request(method, url, json=body(asset))
    payload = response.json()
    for volatile in ("request_id", "timestamp"):
        (payload.get("error") or {}).pop(volatile, None)
    return response.status_code, payload


_STORED_SIZES = {"compliant object": 10, "oversized object": 11, "no object": None}


def _world_with_asset(status: str, stored: str = "compliant object") -> tuple[World, FileAsset]:
    world = World()
    asset = world.table.seed(status=status, metadata={"expected_size": 10})
    if _STORED_SIZES[stored] is not None:
        world.put_object(asset.key, size=_STORED_SIZES[stored])
    return world, asset


async def _as_stranger(request: tuple, status: str, stored: str) -> None:
    """One request against someone else's asset must equal the same request for a missing one."""
    world, asset = _world_with_asset(status, stored)
    rows_before, objects_before = dict(world.table.rows), dict(world.objects)
    async with client_for(world.service, STRANGER) as client:
        theirs = await _send(client, request, asset)
    async with client_for(World().service, STRANGER) as client:
        missing = await _send(client, request, asset)

    label = (status, stored, request[0], request[1])
    assert theirs[0] == 404 and theirs == missing, label
    assert world.table.rows == rows_before and world.objects == objects_before, label
    assert world.minted == [] and world.delete_attempts == [], label


# bug 4063c0e: files routes and /storage/complete acted on any user's asset, and DELETE told a
# stranger whether the asset had already been deleted.
# real: the app's routes, auth dependency override, FileAssetApplicationService (the ownership
# checks are there); modelled: repository (AssetTable) and storage port (World)
async def test_every_asset_route_treats_a_strangers_asset_as_missing() -> None:
    requests = _asset_requests()
    assert len(requests) >= 6
    for status, stored, request in itertools.product(STATUSES, _STORED_SIZES, requests):
        await _as_stranger(request, status, stored)


# bug 4063c0e: (control for the test above) the same requests do reach the owner's own asset
async def test_every_asset_route_serves_the_owner() -> None:
    for request in _asset_requests():
        world, asset = _world_with_asset("active")
        async with client_for(world.service, OWNER) as client:
            status_code, _ = await _send(client, request, asset)
        assert status_code == 200, request[:2]


# bug 4063c0e: GET /files returned every user's files.
# real: route and service (the fix: the caller's id is passed down as the owner filter);
# modelled: the repository, so AssetTable applies that filter here. The real repository's owner
# filter is checked on SQLite by test_repository_pages_partition_the_owners_live_rows and the
# fake/real comparison, both in the invariants file
@hypothesis_settings(max_examples=20)
@given(
    assets=st.lists(
        st.tuples(st.sampled_from([None, 1, 2, 3]), st.sampled_from(STATUSES)), max_size=8
    ),
    caller=st.sampled_from([1, 2, 3]),
)
async def test_file_list_contains_exactly_the_callers_live_assets(
    assets: list[tuple[int | None, str]], caller: int
) -> None:
    world = World()
    for owner_id, status in assets:
        world.table.seed(status=status, owner_id=owner_id)

    async with client_for(world.service, caller) as client:
        response = await client.get("/api/v1/files", params={"status": "all", "size": 100})

    data = response.json()["data"]
    mine = {
        row.id
        for row in world.table.rows.values()
        if row.owner_id == caller and row.status != "deleted"
    }
    assert {item["id"] for item in data["items"]} == mine and data["total"] == len(mine)


# bug e655883: uploads were stored with owner_id=None, so nobody (or everybody) owned them.
# real: routes and service; modelled: repository (AssetTable) and storage port (World)
@hypothesis_settings(max_examples=20)
@given(user_id=st.integers(1, 2**31 - 1), relay=st.booleans())
async def test_uploads_belong_to_the_authenticated_caller(user_id: int, relay: bool) -> None:
    world = World()
    async with client_for(world.service, user_id) as client:
        if relay:
            files = {"file": ("a.txt", b"hi", "text/plain")}
            response = await client.post("/api/v1/storage/upload", files=files)
        else:
            body = {"filename": "a.txt", "size_bytes": 2}
            response = await client.post("/api/v1/storage/presign-upload", json=body)

    assert response.status_code == 200
    (row,) = world.table.rows.values()
    assert row.owner_id == user_id
    assert f"/{user_id}/" in row.key


# ---------------------------------------------------------------------------
# Column widths
# ---------------------------------------------------------------------------


async def _store_upload(
    world: World, entry: str, filename: str, content_type: str | None, kind: str
) -> BaseException | None:
    """Create an asset through one entry point; return what stopped it, if anything."""
    if entry == "relay":
        call = world.service.relay_upload_stream(
            user_id=OWNER,
            file_stream=aiter_chunks([b"x"]),
            filename=filename,
            kind=kind,
            content_type=content_type,
        )
    else:
        try:
            payload = PresignUploadRequestDTO(
                filename=filename, mime_type=content_type, size_bytes=1, kind=kind
            )
        except PydanticValidationError as rejected:
            return rejected
        call = world.service.presign_upload(
            user_id=OWNER,
            filename=payload.filename,
            mime_type=payload.mime_type,
            size_bytes=payload.size_bytes,
            kind=payload.kind,
        )
    return (await outcome(call))[1]


_TEXT = st.characters(exclude_categories=["Cs"])


def _text_up_to(limit: int, *, min_size: int = 0) -> st.SearchStrategy[str]:
    """Text whose length is spread evenly over ``min_size..limit`` (plain ``st.text`` is short)."""
    unit = st.text(_TEXT, min_size=1, max_size=6)
    return st.builds(lambda u, n: (u * limit)[:n], unit, st.integers(min_size, limit))


# bug 5915e48: an over-long relay filename or content type reached the database, which was the
# only thing rejecting it (a 500 on PostgreSQL).
# real: request DTO and service (the checks), column widths read from the ORM model; modelled:
# repository (AssetTable accepts any length, so only the checks keep a long value out)
@given(
    entry=st.sampled_from(["relay", "presign"]),
    filename=st.builds(str.__add__, _text_up_to(300), st.sampled_from(["", ".txt", ".tar.gz"])),
    content_type=st.none() | _text_up_to(130),
    kind=_text_up_to(string_widths()["kind"], min_size=1),
)
async def test_uploads_only_persist_strings_that_fit_their_columns(
    entry: str, filename: str, content_type: str | None, kind: str
) -> None:
    world = World()

    raised = await _store_upload(world, entry, filename, content_type, kind)

    if raised is not None:
        assert isinstance(raised, (BusinessException, PydanticValidationError)), raised
        assert world.table.rows == {} and world.objects == {}
        return
    (row,) = world.table.rows.values()
    for column, width in string_widths().items():
        value = getattr(row, column)
        assert value is None or len(value) <= width, column


# bug 5915e48: /storage/upload accepted an unbounded ?kind=, again rejected only by the database.
# real: route (the bound is on its query parameter) and service; modelled: repository, storage
@hypothesis_settings(max_examples=20)
@given(length=st.integers(1, 120))
async def test_relay_route_refuses_a_kind_that_cannot_fit_its_column(length: int) -> None:
    world = World()
    async with client_for(world.service, OWNER) as client:
        response = await client.post(
            "/api/v1/storage/upload",
            params={"kind": "k" * length},
            files={"file": ("a.txt", b"x", "text/plain")},
        )

    if length > string_widths()["kind"]:
        assert response.status_code == 422
        assert world.table.rows == {} and world.objects == {}
    else:
        assert response.status_code == 200
        assert [row.kind for row in world.table.rows.values()] == ["k" * length]
