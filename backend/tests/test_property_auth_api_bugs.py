"""Property tests for bugs that were fixed in the authentication / HTTP-edge area.

Each test states the general law a past bug broke and checks it over generated inputs (Hypothesis)
or over a finite domain read from the code itself (every public auth route, every HTTP status,
every schedule of two racing registrations). The comment above each test names the fix commit.
"""

from __future__ import annotations

import ast
import asyncio
import functools
import importlib.util
import inspect
import itertools
import json
import logging
import os
import string
import tempfile
import textwrap
import threading
from collections.abc import Coroutine, Iterator, Sequence
from contextlib import contextmanager
from http import HTTPStatus
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any, cast
from unittest import mock
from urllib.parse import urlencode

import httpx
import pytest
import structlog
from fastapi import FastAPI, HTTPException
from fastapi.routing import APIRoute
from httpx import ASGITransport, AsyncClient
from hypothesis import HealthCheck, assume, given, settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule
from pydantic import ValidationError
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker
from starlette.requests import Request

import api.middleware.logging as logging_mw
import api.utils.rate_limit as rate_limit_module
import application.services.auth_service as auth_service_module
import core.config as config_module
import core.i18n as i18n
import core.logging_config as logging_config
import main as main_module
from api import dependencies as deps
from api.middleware.locale import LocaleMiddleware
from api.middleware.logging import LoggingMiddleware
from api.routes.auth import OAuthProvider
from api.utils.access_token import require_access_token
from application.dto import LoginRequestDTO, RegisterRequestDTO
from application.ports.oauth import GoogleIdentity, OAuthIdentity
from application.ports.security import PasswordHasher
from application.services.auth_service import AuthApplicationService
from core.config import KafkaSettings, Settings
from core.exceptions import register_exception_handlers
from domain.common.exceptions import (
    BusinessException,
    PasswordErrorException,
    ServiceUnavailableException,
)
from domain.user.entity import User
from domain.user.service import UserDomainService
from infrastructure.external.google import GoogleAuthCodeExchanger
from infrastructure.external.http_client import LazyAsyncClient
from infrastructure.models.user import UserModel
from infrastructure.repositories.user_repository import SQLAlchemyUserRepository
from infrastructure.security import PwdlibPasswordHasher
from infrastructure.unit_of_work import SQLAlchemyUnitOfWork
from main import app
from shared.codes import TRANSPORT_STATUS, BusinessCode, transport_status
from tests._auth_fakes import FakeTokens, FakeUoW, FakeUserRepo

BACKEND = Path(__file__).resolve().parents[1]
STRONG_KEY = "unit-test-only-secret-key-0123456789abcdef"
# A value no code path produces by itself: finding it in a log or a response means it leaked.
MARKER = "zQ9xLEAKzQ9x"
ALNUM = string.ascii_letters + string.digits

leaky_value = st.text(alphabet=ALNUM, min_size=1, max_size=10).map(lambda tail: MARKER + tail)
usernames = st.from_regex(r"[a-z][a-z0-9_.-]{2,11}", fullmatch=True)


# ---------------------------------------------------------------------------
# Shared drivers
# ---------------------------------------------------------------------------


def _client(asgi_app: Any) -> AsyncClient:
    transport = ASGITransport(app=asgi_app, raise_app_exceptions=False)
    return AsyncClient(transport=transport, base_url="http://test")


def _api_routes(routes: Any) -> Iterator[Any]:
    """Every operation the app serves, including the ones behind ``include_router``."""
    for route in routes:
        contexts = getattr(route, "effective_route_contexts", None)
        if contexts is not None:
            yield from contexts()
        elif isinstance(route, APIRoute):
            yield route


def _dependency_calls(dependant: Any) -> set[Any]:
    calls, stack = set(), [dependant]
    while stack:
        current = stack.pop()
        calls.add(current.call)
        stack.extend(current.dependencies)
    return calls


def _public_auth_posts() -> list[tuple[str, Any]]:
    """(path, request-body model) of every auth POST that works without a login."""
    found = []
    for route in _api_routes(app.routes):
        if not route.path.startswith("/api/v1/auth/") or "POST" not in route.methods:
            continue
        if deps.get_current_user in _dependency_calls(route.dependant):
            continue
        (body,) = route.dependant.body_params
        found.append((route.path, body.field_info.annotation))
    return sorted(found, key=lambda item: item[0])


PUBLIC_AUTH_POSTS = _public_auth_posts()
ANY_PROVIDER = next(iter(OAuthProvider)).value


@contextmanager
def _rate_limit(limit: int) -> Iterator[None]:
    """Empty limiter state with the per-minute limit set to ``limit`` (0 switches it off)."""
    saved = dict(rate_limit_module._hits)
    rate_limit_module._hits.clear()
    fake = SimpleNamespace(RATE_LIMIT_PER_MINUTE=limit)
    try:
        with mock.patch.object(rate_limit_module, "settings", fake):
            yield
    finally:
        rate_limit_module._hits.clear()
        rate_limit_module._hits.update(saved)


async def _asgi_call(
    asgi_app: Any,
    *,
    method: str = "GET",
    path: str = "/api/v1/things",
    query: str = "",
    headers: dict[str, str] | None = None,
    body: bytes = b"",
) -> list[dict[str, Any]]:
    """Send one request straight into an ASGI app; headers may hold any latin-1 text."""
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": query.encode("latin-1"),
        "root_path": "",
        "headers": [
            (name.lower().encode("latin-1"), value.encode("latin-1"))
            for name, value in (headers or {}).items()
        ],
        "client": ("127.0.0.1", 50000),
        "server": ("testserver", 80),
    }
    pending = [{"type": "http.request", "body": body, "more_body": False}]
    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        return pending.pop(0) if pending else {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    await asgi_app(scope, receive, send)
    return sent


async def _ok_app(scope: Any, receive: Any, send: Any) -> None:
    while (await receive()).get("more_body"):
        pass
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b""})


class _LogRecorder:
    """Stands in for a structlog logger; keeps every event with the bound context of that moment."""

    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    def _record(self, event: str, **fields: Any) -> None:
        fields.pop("exc_info", None)
        context = dict(structlog.contextvars.get_contextvars())
        self.events.append({"event": event, "context": context, **fields})

    info = warning = error = _record

    def dump(self) -> str:
        return json.dumps(self.events, default=str, ensure_ascii=False)


@contextmanager
def _logging_middleware(
    *, debug: bool, body_by_default: bool = True
) -> Iterator[tuple[LoggingMiddleware, _LogRecorder]]:
    recorder = _LogRecorder()
    fake = SimpleNamespace(
        DEBUG=debug,
        LOG_REQUEST_BODY_ENABLE_BY_DEFAULT=body_by_default,
        LOG_REQUEST_BODY_MAX_BYTES=4096,
        LOG_REQUEST_BODY_ALLOW_MULTIPART=False,
    )
    with (
        mock.patch.object(logging_mw, "settings", fake),
        mock.patch.object(logging_mw, "logger", recorder),
    ):
        yield LoggingMiddleware(_ok_app), recorder


def _error_app() -> tuple[FastAPI, dict[str, BaseException]]:
    """The real exception handlers behind a route that raises whatever the test put in the box."""
    error_app = FastAPI()
    error_app.add_middleware(LocaleMiddleware)
    register_exception_handlers(error_app)
    box: dict[str, BaseException] = {}

    @error_app.get("/raise")
    async def _raise() -> None:
        raise box["exc"]

    return error_app, box


ERROR_APP, RAISED = _error_app()


async def _render_error(exc: BaseException, *, lang: str = "en") -> httpx.Response:
    RAISED["exc"] = exc
    async with _client(ERROR_APP) as client:
        return await client.get("/raise", headers={"accept-language": lang})


class _Probe:
    """Password hasher double: counts verifications and notes how many transactions were open."""

    def __init__(self) -> None:
        self.open_uows = 0
        self.uows: list[_ProbedUoW] = []
        self.verifications = 0
        self.open_during_password_work: list[int] = []

    async def hash(self, password: str) -> str:
        self.open_during_password_work.append(self.open_uows)
        return f"h${password}"

    async def verify(self, password: str, hashed: str) -> bool:
        self.verifications += 1
        self.open_during_password_work.append(self.open_uows)
        return hashed == f"h${password}"


class _ProbedUoW(FakeUoW):
    def __init__(self, repo: FakeUserRepo, probe: _Probe, *, readonly: bool = False) -> None:
        super().__init__(repo)
        self._readonly = readonly
        self.readonly = readonly
        self.failed = False
        self._probe = probe
        probe.uows.append(self)

    async def __aenter__(self) -> _ProbedUoW:
        self._probe.open_uows += 1
        await super().__aenter__()
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self._probe.open_uows -= 1
        self.failed = exc_type is not None
        await super().__aexit__(exc_type, exc, tb)


class _StagedExchanger:
    """OAuth code exchanger double: answers with whatever identity the test staged."""

    def __init__(self) -> None:
        self.identity: Any = None

    async def exchange(self, code: str) -> Any:
        return self.identity


def _probed_service(**exchangers: Any) -> tuple[AuthApplicationService, FakeUserRepo, _Probe]:
    repo, probe = FakeUserRepo(), _Probe()
    service = AuthApplicationService(
        uow_factory=lambda **kw: _ProbedUoW(repo, probe, **kw),
        password_hasher=probe,
        token_provider=FakeTokens(),
        **exchangers,
    )
    return service, repo, probe


def _fresh_login_dummy_hash() -> Any:
    """Keep the process-wide dummy hash of the login path from leaking between hashers."""
    return mock.patch.object(auth_service_module, "_LOGIN_DUMMY_HASH", None)


def _user(username: str, **overrides: Any) -> User:
    fields = {"id": None, "username": username, "email": f"{username}@example.com", **overrides}
    return User(**fields)


# ---------------------------------------------------------------------------
# Rate limiting and the registration race (016e527, 4063c0e)
# ---------------------------------------------------------------------------


# bug 016e527 + 4063c0e: login/register (then refresh) accepted unlimited attempts
@given(limit=st.integers(1, 3), extra=st.integers(1, 2))
@settings(max_examples=6)
async def test_every_public_auth_endpoint_stops_admitting_after_the_limit(
    limit: int, extra: int
) -> None:
    assert PUBLIC_AUTH_POSTS, "no public auth route found; this test would check nothing"
    with _rate_limit(limit):
        async with _client(app) as client:
            for path, _model in PUBLIC_AUTH_POSTS:
                url = path.format(provider=ANY_PROVIDER)
                responses = [await client.post(url, json={}) for _ in range(limit + extra)]
                assert [r.status_code for r in responses[:limit]] == [422] * limit, url
                for refused in responses[limit:]:
                    assert refused.status_code == 429, url
                    body = refused.json()
                    assert body["code"] == BusinessCode.TOO_MANY_REQUESTS
                    assert body["error"]["details"]["retry_after"] >= 1


class _Scheduler:
    """Runs coroutines one step at a time: a task parks at each checkpoint until released."""

    def __init__(self) -> None:
        self._parked: dict[int, asyncio.Event] = {}
        self._changed = asyncio.Event()
        self._tasks: dict[int, asyncio.Future[Any]] = {}

    async def checkpoint(self, who: int) -> None:
        gate = asyncio.Event()
        self._parked[who] = gate
        self._changed.set()
        await gate.wait()

    async def _settle(self) -> None:
        while any(not t.done() and who not in self._parked for who, t in self._tasks.items()):
            self._changed.clear()
            await self._changed.wait()

    async def run(self, coros: dict[int, Coroutine[Any, Any, Any]], order: Sequence[int]) -> list:
        for who, coro in coros.items():
            task = asyncio.ensure_future(coro)
            task.add_done_callback(lambda _task: self._changed.set())
            self._tasks[who] = task
        await self._settle()
        for who in [*order, *coros]:
            gate = self._parked.pop(who, None)
            if gate is not None:
                gate.set()
                await self._settle()
        assert not self._parked, "schedule too short: a task is still parked"
        return list(await asyncio.gather(*self._tasks.values(), return_exceptions=True))


class _GatedUoW(SQLAlchemyUnitOfWork):
    def __init__(self, scheduler: _Scheduler, who: int, session_factory: Any, **kw: Any) -> None:
        super().__init__(session_factory, **kw)
        self._scheduler, self._who = scheduler, who

    async def __aenter__(self) -> _GatedUoW:
        await self._scheduler.checkpoint(self._who)
        await super().__aenter__()
        return self


class _GatedHasher:
    def __init__(self, scheduler: _Scheduler, who: int) -> None:
        self._scheduler, self._who = scheduler, who

    async def hash(self, password: str) -> str:
        await self._scheduler.checkpoint(self._who)
        return f"h${password}"

    async def verify(self, password: str, hashed: str) -> bool:
        return hashed == f"h${password}"


# register() has three steps a rival can slip between: uniqueness pre-check, hashing, insert.
REGISTER_STEPS = 3
SCHEDULES = sorted(set(itertools.permutations((0,) * REGISTER_STEPS + (1,) * REGISTER_STEPS)))
COLLISIONS = [
    frozenset(fields)
    for size in range(3)
    for fields in itertools.combinations(("username", "email"), size)
]


def _racer(who: int, collide: frozenset[str]) -> RegisterRequestDTO:
    username = "racer" if "username" in collide else f"racer{who}"
    email = "racer@example.com" if "email" in collide else f"racer{who}@example.com"
    return RegisterRequestDTO(username=username, email=email, password="correct-horse")


async def _race_two_registrations(
    session_factory: Any, order: Sequence[int], collide: frozenset[str]
) -> list:
    scheduler = _Scheduler()

    def register(who: int) -> Coroutine[Any, Any, Any]:
        service = AuthApplicationService(
            uow_factory=lambda **kw: _GatedUoW(scheduler, who, session_factory, **kw),
            password_hasher=_GatedHasher(scheduler, who),
            token_provider=FakeTokens(),
        )
        return service.register(_racer(who, collide))

    return await scheduler.run({who: register(who) for who in (0, 1)}, order)


def _race_violations(outcomes: list, collide: frozenset[str], rows: int) -> list[str]:
    crashes = [
        o for o in outcomes if isinstance(o, BaseException) and not isinstance(o, BusinessException)
    ]
    conflicts = [o for o in outcomes if isinstance(o, BusinessException)]
    winners = [o for o in outcomes if not isinstance(o, BaseException)]
    problems = [f"non-domain error {crash!r}" for crash in crashes]
    if len(winners) != (1 if collide else 2):
        problems.append(f"{len(winners)} registrations succeeded")
    if rows != len(winners):
        problems.append(f"{rows} rows for {len(winners)} successes")
    for conflict in conflicts:
        if conflict.code != BusinessCode.USER_ALREADY_EXISTS or conflict.field not in collide:
            problems.append(f"wrong conflict {conflict.code}/{conflict.field}")
    return problems


# bug 016e527: two registrations racing for one username/email ended in a raw IntegrityError (500)
# invariant [PROVED-MODEL; transaction granularity, 20 schedules x 4 collisions]: the real
# service and unit of work on SQLite, with a rival let in only between register()'s three
# transactions/steps (pre-check, hashing, insert), never between two statements of one
# transaction; the 20 schedules are every interleaving of 3+3 steps, the 4 collisions every
# subset of {username, email}
async def test_racing_registrations_end_in_one_winner_and_a_domain_conflict(
    sqlite_engine: Any,
) -> None:
    failures, caught_by_the_index = [], 0
    async with sqlite_engine() as engine:
        session_factory = async_sessionmaker(engine, expire_on_commit=False)
        for collide in COLLISIONS:
            for order in SCHEDULES:
                outcomes = await _race_two_registrations(session_factory, order, collide)
                async with engine.begin() as connection:
                    count = await connection.execute(select(func.count()).select_from(UserModel))
                    rows = count.scalar_one()
                    await connection.execute(delete(UserModel))
                problems = _race_violations(outcomes, collide, rows)
                failures += [(sorted(collide), order, problem) for problem in problems]
                caught_by_the_index += sum(
                    isinstance(o, BusinessException) and isinstance(o.__cause__, IntegrityError)
                    for o in outcomes
                )
    assert failures == []
    assert caught_by_the_index, "no schedule got past the pre-check; the race was never exercised"


# bug 016e527 + 4063c0e: a unique-index violation on insert (then on update) escaped as a 500
@given(
    names=st.lists(usernames, min_size=2, max_size=2, unique=True),
    field=st.sampled_from(["username", "email"]),
    operation=st.sampled_from(["create", "update"]),
)
@settings(max_examples=12, suppress_health_check=[HealthCheck.function_scoped_fixture])
async def test_a_unique_violation_always_surfaces_as_the_domain_conflict(
    sqlite_session: Any, names: list[str], field: str, operation: str
) -> None:
    async with sqlite_session() as session:
        repo = SQLAlchemyUserRepository(session)
        first = await repo.create(_user(names[0]))
        second = _user(names[1])
        if operation == "update":
            second = await repo.create(second)
        setattr(second, field, getattr(first, field))
        with pytest.raises(BusinessException) as caught:
            if operation == "create":
                await repo.create(second)
            else:
                await repo.update(second)
    assert caught.value.code == BusinessCode.USER_ALREADY_EXISTS
    assert caught.value.field == field


# ---------------------------------------------------------------------------
# Error envelope and i18n (526dd47, 46496b3, 4063c0e, 1e48ed2, 64d2289)
# ---------------------------------------------------------------------------


# bug 526dd47: an error whose message key had no translation showed the raw key to the user
@given(
    key=st.from_regex(r"zz_untranslated(\.[a-z_]{1,8}){1,3}", fullmatch=True),
    message=st.text(min_size=1, max_size=40),
    lang=st.sampled_from(["en", "zh-CN", "fr"]),
)
@settings(max_examples=30)
async def test_an_untranslated_message_key_is_never_shown_to_the_client(
    key: str, message: str, lang: str
) -> None:
    assume(message != key)
    exc = BusinessException(code=BusinessCode.BUSINESS_ERROR, message=message, message_key=key)
    body = (await _render_error(exc, lang=lang)).json()
    assert body["message"] == message
    assert body["error"]["message_key"] == key


@functools.cache
def _validate_po() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "validate_po_under_test", BACKEND / "scripts" / "validate_po.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


message_keys = st.from_regex(r"[a-z]{1,6}(\.[a-z_]{1,6}){0,2}", fullmatch=True)


# bug 46496b3: the catalog validator took get("x") / split(".") for translation calls
@given(
    translated=st.lists(message_keys, max_size=3, unique=True),
    decoys=st.lists(
        st.tuples(
            st.sampled_from(["", "obj.", "self._"]),
            st.from_regex(r"[a-z_]{1,6}t", fullmatch=True),
            message_keys,
        ),
        max_size=3,
    ),
    quote=st.sampled_from(['"', "'"]),
)
@settings(max_examples=40)
def test_the_catalog_validator_collects_exactly_the_translation_calls(
    translated: list[str], decoys: list[tuple[str, str, str]], quote: str
) -> None:
    lines = [f"message = t({quote}{key}{quote})" for key in translated]
    lines += [f"value = {owner}{name}({quote}{key}{quote})" for owner, name, key in decoys]
    with tempfile.TemporaryDirectory() as root:
        Path(root, "module.py").write_text("\n".join(lines), encoding="utf-8")
        used = _validate_po()._used_keys(Path(root))
    assert used == set(translated)


class _FixedCatalog:
    def __init__(self, text: str) -> None:
        self._text = text

    def gettext(self, msgid: str) -> str:
        return self._text


# bug 64d2289: a translation that could not be formatted raised (stdlib logger given kwargs)
# instead of logging a warning and returning the unformatted text
@given(
    template=st.text(alphabet="ab{}:!.0 x", max_size=12),
    params=st.dictionaries(
        st.sampled_from(["x", "name", "retry_after"]),
        st.one_of(st.integers(), st.text(max_size=5)),
        max_size=2,
    ),
)
@settings(max_examples=80)
def test_translation_formatting_is_total(template: str, params: dict[str, Any]) -> None:
    expected = template
    if params:
        try:
            expected = template.format(**params)
        except (ValueError, LookupError, AttributeError):
            expected = template
    with mock.patch.dict(i18n._translators, {i18n.get_locale(): _FixedCatalog(template)}):
        assert i18n.t("any.key", **params) == expected


def _invalid_payload(draw: Any, model: Any) -> dict[str, Any]:
    """A body that must fail validation: one required field is absent or of the wrong type."""
    fields = model.model_fields
    required = sorted(name for name, field in fields.items() if field.is_required())
    broken = draw(st.sampled_from(required))
    payload: dict[str, Any] = {"note": MARKER}
    for name in sorted(fields):
        shapes = ["list", "dict", "omit"] if name == broken else ["text", "list", "dict", "omit"]
        shape = draw(st.sampled_from(shapes))
        value = f"{MARKER}-{name}"
        if shape != "omit":
            payload[name] = {"text": value, "list": [value], "dict": {"v": value}}[shape]
    return payload


# bug 4063c0e: the 422 body echoed pydantic's `input`, i.e. the password the client just sent
@given(data=st.data())
@settings(max_examples=20)
async def test_validation_errors_never_echo_what_the_client_sent(data: Any) -> None:
    with _rate_limit(0):
        async with _client(app) as client:
            for path, model in PUBLIC_AUTH_POSTS:
                payload = _invalid_payload(data.draw, model)
                response = await client.post(path.format(provider=ANY_PROVIDER), json=payload)
                assert response.status_code == 422, path
                assert response.json()["error"]["details"]["errors"], path
                assert MARKER not in response.text, path


# bug 4063c0e: an HTTP error with an unlisted 4xx status was labelled SYSTEM_ERROR
async def test_every_http_error_status_gets_a_business_code_of_its_own_class() -> None:
    statuses = [status for status in HTTPStatus if status >= 400]
    assert statuses
    for status in statuses:
        response = await _render_error(HTTPException(status_code=int(status)))
        assert response.status_code == status
        declared = transport_status(response.json()["code"]).http
        assert declared // 100 == status // 100, status


EXPECTED_STATUS_BY_NAME = [
    (("NOT_FOUND",), HTTPStatus.NOT_FOUND),
    (("_EXISTS",), HTTPStatus.CONFLICT),
    (("UNAUTHORIZED",), HTTPStatus.UNAUTHORIZED),
    (("FORBIDDEN", "PERMISSION_ERROR"), HTTPStatus.FORBIDDEN),
    (("TOO_MANY_REQUESTS", "RATE_LIMIT_ERROR"), HTTPStatus.TOO_MANY_REQUESTS),
    (("_TIMEOUT",), HTTPStatus.GATEWAY_TIMEOUT),
    (("_UNAVAILABLE",), HTTPStatus.SERVICE_UNAVAILABLE),
]


# bug 1e48ed2: not-found / already-exists / upstream codes fell into a silent default of 400
def test_a_business_code_is_served_with_the_status_its_name_promises() -> None:
    wrong, named = [], 0
    for code in BusinessCode:
        for suffixes, expected in EXPECTED_STATUS_BY_NAME:
            if code.name.endswith(suffixes):
                named += 1
                if transport_status(code).http != expected:
                    wrong.append((code.name, int(transport_status(code).http), int(expected)))
    assert wrong == []
    assert named >= len(EXPECTED_STATUS_BY_NAME)
    assert all(status.http >= 400 for status in TRANSPORT_STATUS.values())


def _production_business_exceptions() -> list[type[BusinessException]]:
    found: list[type[BusinessException]] = []
    stack: list[type[BusinessException]] = [BusinessException]
    while stack:
        for subclass in stack.pop().__subclasses__():
            if subclass not in found:
                found.append(subclass)
                stack.append(subclass)
    layers = ("domain.", "core.", "application.", "infrastructure.", "api.", "shared.")
    return sorted(
        (cls for cls in found if cls.__module__.startswith(layers)), key=lambda c: c.__name__
    )


def _instantiate(cls: type[BusinessException]) -> BusinessException:
    kwargs: dict[str, Any] = {}
    for name, parameter in inspect.signature(cls).parameters.items():
        if parameter.default is inspect.Parameter.empty and parameter.kind in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        ):
            kwargs[name] = 1 if "int" in str(parameter.annotation) else f"sample {name}"
    return cls(**kwargs)


# bug 1e48ed2 + 526dd47: every domain error reaches the client with its declared status and a
# human message (not the catalog key), whichever language was asked for
async def test_every_domain_exception_renders_its_declared_status_and_a_real_message() -> None:
    classes = _production_business_exceptions()
    assert len(classes) > 20
    for cls in classes:
        exc = _instantiate(cls)
        for lang in ("en", "zh-CN"):
            response = await _render_error(exc, lang=lang)
            body = response.json()
            assert response.status_code == TRANSPORT_STATUS[BusinessCode(exc.code)].http, cls
            assert body["code"] == exc.code, cls
            assert body["message"] and body["message"] != exc.message_key, cls


# ---------------------------------------------------------------------------
# Locale and request-id middleware (5915e48)
# ---------------------------------------------------------------------------

SUPPORTED_LOCALES = {path.name for path in (BACKEND / "locales").iterdir() if path.is_dir()}


async def _translating_app(scope: Any, receive: Any, send: Any) -> None:
    i18n.t("ok")  # what any handler does: look up a translator for the negotiated locale
    scope["negotiated"] = i18n.get_locale()
    await _ok_app(scope, receive, send)


# bug 5915e48: the client's raw language tag became a cache key, one translator per distinct tag
@given(
    raw=st.text(alphabet=st.characters(min_codepoint=32, max_codepoint=255), max_size=30),
    source=st.sampled_from(["lang", "x-lang", "accept-language"]),
)
@settings(max_examples=80)
async def test_a_client_language_tag_never_grows_the_translator_cache(
    raw: str, source: str
) -> None:
    query = urlencode({"lang": raw}, encoding="latin-1") if source == "lang" else ""
    headers = {} if source == "lang" else {source: raw}
    try:
        with mock.patch.dict(i18n._translators, clear=True):
            await _asgi_call(LocaleMiddleware(_translating_app), query=query, headers=headers)
            cached = set(i18n._translators)
    finally:
        i18n.set_locale("en")
    assert cached and cached <= SUPPORTED_LOCALES


LOGGED_GET_PATHS = sorted(
    {
        route.path
        for route in _api_routes(app.routes)
        if "GET" in route.methods
        and "{" not in route.path
        and route.path not in LoggingMiddleware.SKIP_PATHS
    }
    | {"/no/such/route"}
)


# bug 5915e48: RequestID sat inside Logging, so `request_started` was logged without a request id
@given(
    request_id=st.one_of(st.none(), st.text(alphabet=ALNUM + "-_", min_size=1, max_size=40)),
    path=st.sampled_from(LOGGED_GET_PATHS),
)
@settings(max_examples=30)
async def test_every_request_log_event_carries_the_id_returned_to_the_client(
    request_id: str | None, path: str
) -> None:
    recorder = _LogRecorder()
    headers = {"x-request-id": request_id} if request_id else {}
    structlog.contextvars.clear_contextvars()
    try:
        with mock.patch.object(logging_mw, "logger", recorder):
            async with _client(app) as client:
                response = await client.get(path, headers=headers)
    finally:
        structlog.contextvars.clear_contextvars()
    returned = response.headers["x-request-id"]
    assert request_id in (None, returned)
    assert [event["event"] for event in recorder.events][0] == "request_started"
    assert len(recorder.events) == 2
    assert [event["context"].get("request_id") for event in recorder.events] == [returned] * 2


# ---------------------------------------------------------------------------
# Request logging never writes secrets (5915e48, 4063c0e)
# ---------------------------------------------------------------------------


@st.composite
def _sensitive_key(draw: Any) -> str:
    word = draw(st.sampled_from(sorted(LoggingMiddleware.SENSITIVE_FIELDS)))
    upper = draw(st.lists(st.booleans(), min_size=len(word), max_size=len(word)))
    return "".join(c.upper() if flip else c for c, flip in zip(word, upper))


benign_params = st.dictionaries(
    st.sampled_from(["page", "q", "sort"]), st.text(alphabet="abc", min_size=1, max_size=4)
)


# bug 5915e48: query parameters were logged verbatim (?token=… went straight into the log)
@given(
    key=_sensitive_key(),
    secrets=st.lists(leaky_value, min_size=1, max_size=2),
    benign=benign_params,
)
@settings(max_examples=60)
async def test_sensitive_query_parameters_never_reach_the_request_log(
    key: str, secrets: list[str], benign: dict[str, str]
) -> None:
    query = urlencode([(key, secret) for secret in secrets] + sorted(benign.items()))
    with _logging_middleware(debug=False) as (middleware, recorder):
        await _asgi_call(middleware, query=query)
    logged = recorder.events[0]["query_params"]
    assert logged[key] == "***"
    assert {name: logged[name] for name in benign} == benign
    assert MARKER not in recorder.dump()


@st.composite
def _broken_json_with_secret(draw: Any) -> bytes:
    whole = json.dumps({"username": "bob", "password": draw(leaky_value), "remember": True})
    after_secret = whole.index(MARKER) + len(MARKER)
    cut = draw(st.integers(after_secret, len(whole) - 1))
    junk = draw(st.sampled_from(["", "}", ",", "]", "\x00"]))
    return (whole[:cut] + junk).encode()


def _is_json(raw: bytes) -> bool:
    try:
        json.loads(raw)
    except ValueError:
        return False
    return True


# bug 5915e48: a JSON body that failed to parse was logged as raw text, secrets included
@given(
    body=_broken_json_with_secret(),
    content_type=st.sampled_from(
        ["application/json", "application/json; charset=utf-8", "Application/JSON"]
    ),
    method=st.sampled_from(["POST", "PUT", "PATCH"]),
)
@settings(max_examples=60)
async def test_an_unparseable_json_body_is_never_logged_verbatim(
    body: bytes, content_type: str, method: str
) -> None:
    assume(not _is_json(body))
    with _logging_middleware(debug=True) as (middleware, recorder):
        await _asgi_call(
            middleware, method=method, headers={"content-type": content_type}, body=body
        )
    assert recorder.events[-1]["body"] == f"<unparseable json, {len(body)} bytes>"
    assert MARKER not in recorder.dump()


# Fields of the login/registration payloads that identify a person but are not credentials.
PUBLIC_IDENTITY_FIELDS = {"username", "email", "full_name"}


# bug 4063c0e: refresh_token / OAuth code / credential were missing from the redaction list
async def test_every_credential_field_of_every_auth_request_is_redacted_in_the_log() -> None:
    checked = 0
    for path, model in PUBLIC_AUTH_POSTS:
        payload = {name: f"{MARKER}<{name}>" for name in model.model_fields}
        with _logging_middleware(debug=True) as (middleware, recorder):
            await _asgi_call(
                middleware,
                method="POST",
                path=path.format(provider=ANY_PROVIDER),
                headers={"content-type": "application/json"},
                body=json.dumps(payload).encode(),
            )
        logged = recorder.dump()
        assert f"{MARKER}<" in logged or not PUBLIC_IDENTITY_FIELDS & set(payload), path
        for name in set(payload) - PUBLIC_IDENTITY_FIELDS:
            checked += 1
            assert payload[name] not in logged, (path, name)
    assert checked >= len(PUBLIC_AUTH_POSTS)


def _documents_with_secrets() -> st.SearchStrategy[Any]:
    scalars = st.one_of(st.none(), st.booleans(), st.integers(-5, 5), st.text("abc", max_size=4))
    secret = st.one_of(
        leaky_value,
        st.lists(leaky_value, max_size=2),
        st.dictionaries(st.sampled_from(["a", "b"]), leaky_value, max_size=2),
    )

    def nest(children: st.SearchStrategy[Any]) -> st.SearchStrategy[Any]:
        plain = st.tuples(st.sampled_from(["id", "name", "items", "meta"]), children)
        hidden = st.tuples(_sensitive_key(), secret)
        objects = st.lists(st.one_of(plain, hidden), max_size=4).map(dict)
        return st.one_of(st.lists(children, max_size=3), objects)

    return st.recursive(scalars, nest, max_leaves=12)


# bug 4063c0e (same list, general form): a secret under a sensitive key is redacted wherever it
# sits in the document (documents of ordinary depth; the invariants file has the deep case)
@given(document=_documents_with_secrets(), key=_sensitive_key(), secret=leaky_value)
@settings(max_examples=80)
async def test_secrets_are_redacted_wherever_they_sit_in_a_json_body(
    document: Any, key: str, secret: str
) -> None:
    body = json.dumps({"data": document, key: secret}).encode()
    with _logging_middleware(debug=True) as (middleware, recorder):
        await _asgi_call(
            middleware, method="POST", headers={"content-type": "application/json"}, body=body
        )
    assert recorder.events[-1]["body"][key] == "***"
    assert MARKER not in recorder.dump()


# bug 4063c0e: any client could force its request body into the server log with X-Log-Body: true
@given(
    header=st.one_of(
        st.sampled_from(["true", "1", "yes", "TRUE", "Yes"]),
        st.text(alphabet=st.characters(min_codepoint=32, max_codepoint=255), max_size=6),
    ),
    method=st.sampled_from(["POST", "PUT", "PATCH"]),
    body_by_default=st.booleans(),
)
@settings(max_examples=60)
async def test_no_request_header_turns_on_body_logging_outside_debug(
    header: str, method: str, body_by_default: bool
) -> None:
    with _logging_middleware(debug=False, body_by_default=body_by_default) as (middleware, rec):
        await _asgi_call(
            middleware,
            method=method,
            headers={"content-type": "application/json", "x-log-body": header},
            body=json.dumps({"note": MARKER}).encode(),
        )
    assert rec.events and all("body" not in event for event in rec.events)
    assert MARKER not in rec.dump()


@functools.cache
def _production_log_formatter() -> logging.Formatter:
    """The formatter configure_logging() installs, without leaving the test run reconfigured."""
    root = logging.getLogger()
    handlers, level, structlog_config = root.handlers[:], root.level, structlog.get_config()
    fake = SimpleNamespace(DEBUG=False, LOG_LEVEL="INFO", LOG_FILE=None)
    try:
        with mock.patch.object(logging_config, "settings", fake):
            logging_config.configure_logging()
        formatter = root.handlers[0].formatter
    finally:
        root.handlers[:] = handlers
        root.setLevel(level)
        structlog.configure(**structlog_config)
    assert formatter is not None
    return formatter


# bug 5915e48: fields passed as `extra=` to a stdlib logger were dropped from the rendered line
@given(
    key=st.from_regex(r"x_[a-z]{1,8}", fullmatch=True),
    value=st.one_of(st.integers(), st.text(alphabet=ALNUM, min_size=1, max_size=8)),
)
@settings(max_examples=40)
def test_stdlib_extra_fields_survive_into_the_rendered_log_line(key: str, value: Any) -> None:
    logger = logging.getLogger("kafka.consumer")
    record = logger.makeRecord(
        logger.name, logging.INFO, __file__, 1, "consumed", (), None, extra={key: value}
    )
    rendered = json.loads(_production_log_formatter().format(record))
    assert rendered["event"] == "consumed"
    assert rendered[key] == value


# ---------------------------------------------------------------------------
# Operational token guard (5915e48)
# ---------------------------------------------------------------------------


# bug 5915e48: the /health/ready and /metrics token was compared with `!=` (timing side channel).
# A static check, not a property: timing cannot be observed from a test, so this only asserts
# that the comparison is hmac.compare_digest and that no ==/!= is left in the guard.
def test_the_operational_token_is_compared_in_constant_time_by_construction() -> None:
    tree = ast.parse(textwrap.dedent(inspect.getsource(require_access_token)))
    calls = {ast.unparse(node.func) for node in ast.walk(tree) if isinstance(node, ast.Call)}
    equality = [
        ast.unparse(node)
        for node in ast.walk(tree)
        if isinstance(node, ast.Compare)
        and any(isinstance(op, (ast.Eq, ast.NotEq)) for op in node.ops)
    ]
    assert "hmac.compare_digest" in calls
    assert equality == []


header_text = st.text(alphabet=st.characters(min_codepoint=32, max_codepoint=255), max_size=20)


# bug 5915e48 (behaviour side): the guard admits exactly the configured token and answers every
# other header with 403, never with an exception (compare_digest refuses non-ASCII str)
@given(
    token=st.text(min_size=1, max_size=20),
    other=header_text,
    present_the_token=st.booleans(),
    scheme=st.sampled_from(["", "Bearer ", "bearer ", "BEARER "]),
    header=st.sampled_from(["authorization", "x-access-token"]),
)
@settings(max_examples=150)
def test_the_operational_token_guard_admits_exactly_the_configured_token(
    token: str, other: str, present_the_token: bool, scheme: str, header: str
) -> None:
    try:
        token.encode("latin-1")
        candidate = token if present_the_token else other
    except UnicodeEncodeError:
        candidate = other
    presented = scheme + candidate
    assume(presented)
    effective = presented[7:] if presented.lower().startswith("bearer ") else presented
    request = Request({"type": "http", "headers": [(header.encode(), presented.encode("latin-1"))]})
    try:
        require_access_token(request, token)
        admitted = True
    except HTTPException as refusal:
        assert refusal.status_code == 403
        admitted = False
    assert admitted == (effective == token)


# ---------------------------------------------------------------------------
# Sign-in service (5915e48, 4063c0e, 3348c80)
# ---------------------------------------------------------------------------

SIGN_IN_BY_CODE = [
    path.replace("{provider}", provider.value)
    for path, model in PUBLIC_AUTH_POSTS
    if "code" in model.model_fields
    for provider in (OAuthProvider if "{provider}" in path else [OAuthProvider.feishu])
]
SIGN_IN_BY_CODE = sorted(set(SIGN_IN_BY_CODE))
SETTING_NAMES = [name for name in Settings.model_fields if name.isupper() and len(name) > 5]


@contextmanager
def _auth_service_override(service: AuthApplicationService) -> Iterator[None]:
    saved = dict(app.dependency_overrides)
    app.dependency_overrides[deps.get_auth_service] = lambda: service
    try:
        yield
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(saved)


# bug 5915e48: an unconfigured sign-in provider (or LLM) surfaced as a RuntimeError → 500.
# Exhaustive over the sign-in-by-code endpoints (read from the routes: Google plus one per
# OAuthProvider member) and the LLM port. No generated input: the posted code is never read.
async def test_an_unconfigured_capability_answers_503_without_naming_configuration() -> None:
    service, _repo, _probe = _probed_service()
    assert len(SIGN_IN_BY_CODE) == 1 + len(OAuthProvider)
    with _rate_limit(0), _auth_service_override(service):
        async with _client(app) as client:
            for path in SIGN_IN_BY_CODE:
                response = await client.post(path, json={"code": "authorization-code"})
                assert response.status_code == 503, path
                assert response.json()["code"] == BusinessCode.SERVICE_UNAVAILABLE
                assert not [name for name in SETTING_NAMES if name in response.text], path
    no_llm = mock.patch.object(deps, "get_llm_client", return_value=None)
    with no_llm, pytest.raises(ServiceUnavailableException) as unavailable:
        await deps.get_llm_port()
    assert not [name for name in SETTING_NAMES if name in unavailable.value.message]


def _column_width(name: str) -> int:
    return int(UserModel.__table__.c[name].type.length)


def _is_valid_username(candidate: str) -> bool:
    try:
        RegisterRequestDTO(username=candidate, email="someone@example.com", password="x" * 8)
    except ValidationError:
        return False
    return True


# bug 5915e48: usernames derived for federated users kept non-ASCII letters (é passes isalnum),
# producing a username the API's own username rule rejects
@given(local=st.text(max_size=80), rounds=st.integers(1, 4))
@settings(max_examples=80)
async def test_a_derived_username_is_always_valid_and_unused(local: str, rounds: int) -> None:
    repo = FakeUserRepo()
    domain_service = UserDomainService(repo)
    derived: list[str] = []
    for index in range(rounds):
        candidate = await domain_service.derive_unique_username(f"{local}@example.com")
        assert _is_valid_username(candidate), candidate
        assert len(candidate) <= _column_width("username")
        assert candidate not in derived
        derived.append(candidate)
        await repo.create(_user(candidate, email=f"user{index}@example.com"))


# Provider display names of any length: Hypothesis rarely draws long text by itself.
display_names = st.builds(
    lambda unit, times: unit * times, st.text(min_size=1, max_size=4), st.integers(0, 150)
)


# bug 5915e48: a provider display name longer than users.full_name (100) broke the insert
@given(
    name=st.one_of(st.none(), display_names),
    sub=st.text(alphabet=ALNUM, min_size=1, max_size=64),
    verified=st.booleans(),
)
@settings(max_examples=60)
async def test_a_federated_sign_up_always_fits_the_users_table(
    name: str | None, sub: str, verified: bool
) -> None:
    exchanger = _StagedExchanger()
    service, repo, _probe = _probed_service(oauth_exchangers={"lark": exchanger})
    exchanger.identity = OAuthIdentity(
        sub=sub, email="member@example.com", email_verified=verified, name=name
    )
    await service.login_with_oauth("lark", "code")
    (user,) = repo.users.values()
    assert len(user.full_name or "") <= _column_width("full_name")
    assert len(user.username) <= _column_width("username")
    assert len(user.email) <= _column_width("email")
    assert _is_valid_username(user.username)


passwords = st.one_of(st.just("vibejet-login-timing-equalizer"), st.text(min_size=1, max_size=20))


def _seed_for_login(repo: FakeUserRepo, mode: str, username: str, password: str) -> str:
    """Put the repo in the state ``mode`` names; return the identifier to log in with."""
    if mode == "oauth_only":
        repo.users[1] = _user(username, id=1)
    elif mode in ("wrong_password", "wrong_password_by_email"):
        repo.users[1] = _user(username, id=1, hashed_password=f"h${password}-other")
    return f"{username}@example.com" if mode.endswith("by_email") else username


# bug 4063c0e: login returned early for an unknown user or one without a password, so response
# time told an attacker which usernames exist
@given(
    username=usernames,
    password=passwords,
    mode=st.sampled_from(
        ["unknown", "unknown_by_email", "oauth_only", "wrong_password", "wrong_password_by_email"]
    ),
)
@settings(max_examples=80)
async def test_every_failed_login_costs_one_verification_and_looks_the_same(
    username: str, password: str, mode: str
) -> None:
    with _fresh_login_dummy_hash():
        service, repo, probe = _probed_service()
        identifier = _seed_for_login(repo, mode, username, password)
        with pytest.raises(BusinessException) as caught:
            await service.login(LoginRequestDTO(username=identifier, password=password))
    reference = PasswordErrorException()
    seen = (type(caught.value), caught.value.code, caught.value.message, caught.value.details)
    assert seen == (PasswordErrorException, reference.code, reference.message, reference.details)
    assert probe.verifications == 1


def _service_methods_using(attribute: str) -> set[str]:
    """Public methods of the sign-in service whose own source reads ``self.<attribute>``."""
    return {
        name
        for name, member in vars(AuthApplicationService).items()
        if not name.startswith("_")
        and inspect.iscoroutinefunction(member)
        and f"self.{attribute}" in inspect.getsource(member)
    }


# Every way into password work, per service method that touches the hasher.
PASSWORD_WORK = {
    "register": ["sign-up"],
    "login": ["right_password", "wrong_password", "oauth_only", "unknown"],
}


async def _do_password_work(
    service: AuthApplicationService, repo: FakeUserRepo, method: str, scenario: str
) -> None:
    password = "correct-horse"
    if method == "register":
        await service.register(
            RegisterRequestDTO(username="alice", email="alice@example.com", password=password)
        )
        return
    if scenario == "right_password":
        repo.users[1] = _user("alice", id=1, hashed_password=f"h${password}")
    identifier = _seed_for_login(repo, scenario, "alice", password)
    try:
        await service.login(LoginRequestDTO(username=identifier, password=password))
    except PasswordErrorException:
        assert scenario != "right_password"


# bug 4063c0e: the password hash was computed while a database transaction was open.
# Exhaustive over the service methods that use the hasher (read from the class, so a new one
# fails here until it is driven) x a hand-listed list of 5 ways into them. No generated input:
# nothing a client sends can change when the hashing happens.
async def test_password_work_never_runs_inside_a_database_transaction() -> None:
    assert _service_methods_using("_hasher") == set(PASSWORD_WORK)
    inside = []
    for method, scenarios in PASSWORD_WORK.items():
        for scenario in scenarios:
            with _fresh_login_dummy_hash():
                service, repo, probe = _probed_service()
                await _do_password_work(service, repo, method, scenario)
            open_transactions = probe.open_during_password_work
            if not open_transactions or any(open_transactions):
                inside.append((method, scenario, open_transactions))
    assert inside == []


class _ThreadRecorder:
    """Stands in for pwdlib's hasher: notes which thread each call to it runs on."""

    def __init__(self) -> None:
        self.threads: list[int] = []

    def __getattr__(self, name: str) -> Any:
        def call(*args: Any) -> str:
            self.threads.append(threading.get_ident())
            return "stored"

        return call


def _port_methods(port: type) -> list[str]:
    return sorted(
        name
        for name, member in vars(port).items()
        if inspect.iscoroutinefunction(member) and not name.startswith("_")
    )


# bug 4063c0e: argon2 hashing ran on the event loop thread and stalled every other request.
# Exhaustive over the methods of the PasswordHasher port (read from the Protocol), not over
# passwords: no password can change which thread does the work.
async def test_every_password_hasher_method_does_its_work_off_the_event_loop_thread() -> None:
    methods = _port_methods(PasswordHasher)
    assert methods, "the PasswordHasher port has no methods; this test would check nothing"
    on_the_loop = []
    for name in methods:
        hasher, inner = PwdlibPasswordHasher(), _ThreadRecorder()
        hasher._hasher = cast(Any, inner)  # a stand-in for pwdlib's PasswordHash
        arity = len(inspect.signature(getattr(PasswordHasher, name)).parameters) - 1
        await getattr(hasher, name)(*["x"] * arity)
        if not inner.threads or threading.get_ident() in inner.threads:
            on_the_loop.append(name)
    assert on_the_loop == []


# bug 4063c0e: Google ID-token verification (blocking cert fetch + RS256) ran on the event loop.
# A regression example, not a property: nothing a caller sends can change which thread verifies.
async def test_google_token_verification_never_runs_on_the_event_loop_thread() -> None:
    id_token = "header.payload.signature"
    seen: list[tuple[str, int]] = []

    class _Verifier:
        def verify(self, credential: str) -> GoogleIdentity:
            seen.append((credential, threading.get_ident()))
            return GoogleIdentity(sub="s", email="e@example.com", email_verified=True, name=None)

    exchanger = GoogleAuthCodeExchanger(
        client_id="id", client_secret="cs", redirect_uri="postmessage", verifier=_Verifier()
    )
    answer = httpx.MockTransport(lambda request: httpx.Response(200, json={"id_token": id_token}))
    exchanger._http = LazyAsyncClient(timeout=1.0, transport=answer)
    try:
        await exchanger.exchange("code")
    finally:
        await exchanger.aclose()
    assert [credential for credential, _thread in seen] == [id_token]
    assert seen[0][1] != threading.get_ident()


PROVIDERS = ["google", *sorted(provider.value for provider in OAuthProvider)]


class FederatedLoginMachine(RuleBasedStateMachine):
    """Any sequence of sign-ups, password logins and federated logins, against a simple ledger."""

    def __init__(self) -> None:
        super().__init__()
        self.loop = asyncio.new_event_loop()
        self.exchanger = _StagedExchanger()
        self.service, self.repo, self.probe = _probed_service(
            google_exchanger=self.exchanger,
            oauth_exchangers={provider.value: self.exchanger for provider in OAuthProvider},
        )
        self.tokens: Any = self.service._tokens
        self.linked: dict[tuple[str, str], int] = {}

    def teardown(self) -> None:
        self.loop.close()

    @rule(name=st.sampled_from(["ann", "bob"]), email=st.sampled_from(["a@x.io", "b@x.io"]))
    def register(self, name: str, email: str) -> None:
        dto = RegisterRequestDTO(username=name, email=email, password="correct-horse")
        try:
            self.loop.run_until_complete(self.service.register(dto))
        except BusinessException as conflict:
            assert conflict.code == BusinessCode.USER_ALREADY_EXISTS

    @rule(
        identifier=st.sampled_from(["ann", "bob", "a@x.io", "nobody"]),
        password=st.sampled_from(["correct-horse", "wrong-horse"]),
    )
    def password_login(self, identifier: str, password: str) -> None:
        attempt = LoginRequestDTO(username=identifier, password=password)
        with _fresh_login_dummy_hash():
            try:
                self.loop.run_until_complete(self.service.login(attempt))
            except PasswordErrorException:
                return
        assert password == "correct-horse"

    @rule(
        provider=st.sampled_from(PROVIDERS),
        sub=st.sampled_from(["s1", "s2"]),
        email=st.sampled_from(["a@x.io", "b@x.io", None]),
        verified=st.booleans(),
    )
    def federated_login(self, provider: str, sub: str, email: str | None, verified: bool) -> None:
        existing = dict(self.repo.users)
        if provider == "google":
            self.exchanger.identity = GoogleIdentity(
                sub=sub, email=email or "a@x.io", email_verified=verified, name=None
            )
            login = self.service.login_with_google("code")
        else:
            self.exchanger.identity = OAuthIdentity(
                sub=sub, email=email, email_verified=verified, name=None
            )
            login = self.service.login_with_oauth(provider, "code")
        self.loop.run_until_complete(login)
        identity = self.exchanger.identity
        proven = identity.email if identity.email_verified and identity.email else None
        user_id = int(self.tokens.subjects[-1])
        self._check_login(provider, sub, user_id, proven, existing)

    def _check_login(
        self, provider: str, sub: str, user_id: int, proven: str | None, existing: dict[int, User]
    ) -> None:
        if (provider, sub) in self.linked:
            assert user_id == self.linked[(provider, sub)], "an identity changed accounts"
            return
        self.linked[(provider, sub)] = user_id
        if user_id in existing:
            assert proven is not None and existing[user_id].email == proven, "merged without proof"
        else:
            assert self.repo.users[user_id].email == (proven or f"{sub}@{provider}.local")

    @invariant()
    def no_two_accounts_share_an_email(self) -> None:
        emails = [user.email for user in self.repo.users.values()]
        assert len(emails) == len(set(emails))

    @invariant()
    def a_unit_of_work_commits_once_if_it_may_write_and_never_otherwise(self) -> None:
        expected = [0 if uow.readonly or uow.failed else 1 for uow in self.probe.uows]
        assert [uow.commits for uow in self.probe.uows] == expected


# bug 4063c0e: an unverified provider email was stored as users.email, so a later verified login
# with that address (or a password sign-up) was matched to the stranger's account
# bug 3348c80: an explicit uow.commit() inside the block committed twice (again on exit); checked
# as a machine invariant, because which unit of work opens and whether it writes depends on the
# history of operations, not on any single input value
TestFederatedLogin = FederatedLoginMachine.TestCase
TestFederatedLogin.settings = settings(max_examples=40, stateful_step_count=10)


# ---------------------------------------------------------------------------
# Settings and startup (64d2289, f3c0dd7, 3928498)
# ---------------------------------------------------------------------------


def _settings(**values: Any) -> Settings:
    return Settings(_env_file=None, **{"SECRET_KEY": STRONG_KEY, **values})


# bug 64d2289: a SECRET_KEY too short to sign tokens safely was accepted
@given(key=st.text(max_size=config_module.MIN_SECRET_KEY_LENGTH - 1))
@settings(max_examples=60)
def test_a_short_secret_key_never_boots(key: str) -> None:
    with pytest.raises(ValidationError):
        _settings(SECRET_KEY=key)


@st.composite
def _weak_key_variant(draw: Any) -> str:
    word = draw(st.sampled_from(sorted(config_module._KNOWN_WEAK_SECRET_KEYS)))
    upper = draw(st.lists(st.booleans(), min_size=len(word), max_size=len(word)))
    cased = "".join(c.upper() if flip else c for c, flip in zip(word, upper))
    padding = st.text(alphabet=" \t", max_size=3)
    return draw(padding) + cased + draw(padding)


# bug 64d2289: the secret keys printed in the templates and docs were accepted. Checked with the
# length rule switched off, because today every listed weak key is also too short.
@given(key=_weak_key_variant())
@settings(max_examples=60)
def test_a_published_secret_key_never_boots_whatever_its_case_or_padding(key: str) -> None:
    no_length_rule = mock.patch.object(config_module, "MIN_SECRET_KEY_LENGTH", 0)
    with no_length_rule, pytest.raises(ValidationError):
        _settings(SECRET_KEY=key)


@st.composite
def _production_spelling(draw: Any) -> str:
    upper = draw(st.lists(st.booleans(), min_size=10, max_size=10))
    cased = "".join(c.upper() if flip else c for c, flip in zip("production", upper))
    padding = st.text(alphabet=" \t", max_size=2)
    return draw(padding) + cased + draw(padding)


# bug 64d2289: DEBUG (tracebacks in responses) could be on with ENVIRONMENT=production
@given(environment=_production_spelling())
@settings(max_examples=40)
def test_debug_and_production_never_boot_together(environment: str) -> None:
    with pytest.raises(ValidationError):
        _settings(ENVIRONMENT=environment, DEBUG=True)
    assert _settings(ENVIRONMENT=environment, DEBUG=False).DEBUG is False


# bug 64d2289: DEBUG defaulted to True, so forgetting to set it meant a debug deployment
@given(environment=st.text(alphabet=string.ascii_letters + " ", max_size=12))
@settings(max_examples=40)
def test_debug_is_off_unless_asked_for_in_every_environment(environment: str) -> None:
    without_debug = {name: value for name, value in os.environ.items() if name.upper() != "DEBUG"}
    with mock.patch.dict(os.environ, without_debug, clear=True):
        assert _settings(ENVIRONMENT=environment).DEBUG is False


# bug f3c0dd7: a dependency marked required that failed to initialise only logged an error and
# let the app start without it
@given(
    required=st.booleans(),
    fails=st.booleans(),
    error=st.sampled_from([RuntimeError, ValueError, OSError, KeyError]),
    message=st.text(max_size=20),
)
@settings(max_examples=40)
async def test_startup_fails_exactly_when_a_required_dependency_cannot_initialise(
    required: bool, fails: bool, error: type[Exception], message: str
) -> None:
    calls = []

    async def initializer() -> None:
        calls.append(1)
        if fails:
            raise error(message)

    if required and fails:
        with pytest.raises(error) as raised:
            await main_module._init_optional("dep", required=True, initializer=initializer)
        assert raised.value.args == (message,)
    else:
        await main_module._init_optional("dep", required=required, initializer=initializer)
    assert calls == [1]


# bug 3928498: KAFKA__DRIVER values with no working driver behind them were accepted and only
# failed later; now anything but "aiokafka" stops startup and says how to migrate
@given(
    driver=st.one_of(st.text(max_size=12), st.sampled_from(["confluent", "AIOKAFKA", " aiokafka"]))
)
@settings(max_examples=60)
def test_an_unsupported_kafka_driver_stops_startup_with_the_migration_hint(driver: str) -> None:
    assume(driver != "aiokafka")
    with pytest.raises(ValidationError) as rejected:
        KafkaSettings(driver=driver)
    assert "uv sync --extra aiokafka" in str(rejected.value)
    assert repr(driver) in str(rejected.value)
