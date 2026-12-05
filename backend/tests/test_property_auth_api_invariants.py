"""Implicit invariants of the authentication / HTTP-edge area: proved, tested, or broken.

The comment above each test carries its status, with qualifiers after a semicolon:

- PROVED-EXHAUSTIVE: the real code ran on every element of a finite domain that is itself read
  from the code (the app's routes, the catalog files). A domain written down by hand is never
  called this.
- PROVED-STATIC: true by construction; the test asserts the mechanism is still in place.
- TESTED: a Hypothesis property over an unbounded domain, or ("exhaustive over a hand-listed
  list of N") every element of a list this file wrote down. Evidence, not proof.
- COUNTEREXAMPLE: the invariant is false today. The test asserts the invariant and is marked
  ``xfail(strict=True)``: it turns red the day the code is fixed, and the marker must go.
  A qualifier says when it is not a live defect: "latent, <the condition it needs>",
  "DEBUG mode only", "unverified on PostgreSQL". Where an existing test pins the mechanism a
  counterexample goes through, the comment names that test and says what the gap is.

(The PROVED-MODEL item of this area, two registrations racing under a deterministic scheduler,
lives next to its bug in test_property_auth_api_bugs.py.)
"""

from __future__ import annotations

import ast
import base64
import gettext
import hashlib
import hmac
import importlib
import inspect
import itertools
import json
import pkgutil
import re
import string
import textwrap
import uuid
import warnings
from collections import Counter, defaultdict
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest import mock

import httpx
import jwt
import pytest
from babel.messages.pofile import read_po
from fastapi import FastAPI
from hypothesis import example, given, settings
from hypothesis import strategies as st
from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.requests import Request

import api.middleware.logging as logging_mw
import api.middleware.metrics as metrics_mw
import api.routes as routes_package
import api.utils.rate_limit as rate_limit_module
import core.i18n as i18n
from api import dependencies as deps
from api.docs import _map_locale_to_swagger_lang
from api.middleware.locale import LocaleMiddleware
from api.middleware.metrics import PrometheusMiddleware
from api.utils.rate_limit import rate_limit
from application.dto import LoginRequestDTO, RegisterRequestDTO
from application.ports.oauth import GoogleIdentity, OAuthIdentity
from application.ports.security import TokenType
from application.services.auth_service import AuthApplicationService
from core.config import Settings
from core.config import settings as app_settings
from core.exceptions import RateLimitException, register_exception_handlers
from core.observability import metrics as metrics_registry
from domain.common.exceptions import BusinessException, InvalidTokenException
from infrastructure.external.google import GoogleAuthCodeExchanger
from infrastructure.external.http_client import LazyAsyncClient
from infrastructure.external.lark import LarkAuthCodeExchanger
from infrastructure.models import Base
from infrastructure.repositories.user_repository import SQLAlchemyUserRepository
from infrastructure.security import JwtTokenProvider, PwdlibPasswordHasher
from infrastructure.unit_of_work import SQLAlchemyUnitOfWork
from main import app
from shared.codes import BusinessCode
from tests._auth_fakes import FakeTokens, FakeUoW, FakeUserRepo
from tests.test_property_auth_api_bugs import (
    ALNUM,
    MARKER,
    _asgi_call,
    _auth_service_override,
    _client,
    _logging_middleware,
    _LogRecorder,
    _ok_app,
    _Probe,
    _probed_service,
    _rate_limit,
    _StagedExchanger,
    _user,
    leaky_value,
)

BACKEND = Path(__file__).resolve().parents[1]
REPO = BACKEND.parent
SECRET = "unit-test-only-secret-key-0123456789abcdef"
ENVELOPE = {"code", "message", "data", "error"}
B64URL = string.ascii_letters + string.digits + "-_"


def counterexample(reason: str) -> Any:
    """Mark a test that asserts an invariant the code breaks today."""
    return pytest.mark.xfail(strict=True, raises=AssertionError, reason=f"counterexample: {reason}")


def premise(holds: bool, what: str) -> None:
    """A precondition of a counterexample. Not an AssertionError, so xfail cannot swallow it."""
    if not holds:
        pytest.fail(f"premise of the counterexample no longer holds: {what}")


def all_or_none(reproducing: list[Any], listed: list[Any]) -> None:
    """Every listed counterexample still reproduces (or none does, once the code is fixed)."""
    premise(reproducing in ([], listed), f"only {reproducing} of {listed} still reproduce")


@contextmanager
def _dependency_override(dependency: Any, replacement: Any) -> Iterator[None]:
    saved = dict(app.dependency_overrides)
    app.dependency_overrides[dependency] = replacement
    try:
        yield
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(saved)


def _crashing_auth_service(error: BaseException) -> Any:
    async def broken() -> None:
        raise error

    return _dependency_override(deps.get_auth_service, broken)


# ---------------------------------------------------------------------------
# Who may call what
# ---------------------------------------------------------------------------

# The operations meant to work without a login. This list is the policy: anything else the app
# serves, including a route added tomorrow, must refuse an anonymous caller or this file fails.
INTENTIONALLY_PUBLIC = {
    ("GET", "/"),
    ("GET", "/docs"),
    ("GET", "/health"),
    ("GET", "/health/live"),
    ("GET", "/health/ready"),
    ("GET", "/metrics"),
    # FastAPI's own schema pages, switched on in main.py; plain routes, which answer HEAD too
    ("GET", "/openapi.json"),
    ("HEAD", "/openapi.json"),
    ("GET", "/redoc"),
    ("HEAD", "/redoc"),
    ("POST", "/api/v1/auth/register"),
    ("POST", "/api/v1/auth/login"),
    ("POST", "/api/v1/auth/google"),
    ("POST", "/api/v1/auth/oauth/{provider}"),
    ("POST", "/api/v1/auth/refresh"),
}


def _operations() -> set[tuple[str, str]]:
    """Every (method, path) the app routes: all of ``app.routes``, included routers unfolded."""
    operations, unreadable = set(), []
    for entry in app.routes:
        unfold = getattr(entry, "effective_route_contexts", None)
        for route in unfold() if unfold is not None else [entry]:
            methods = getattr(route, "methods", None) or set()
            operations |= {(method, route.path) for method in methods}
            if not methods:
                unreadable.append(route)
    assert unreadable == [], "a mount or websocket route: what it serves cannot be listed here"
    return operations


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _handmade_token(
    algorithm: str, claims: dict[str, Any], key: bytes | None, digest: str = "sha256"
) -> str:
    """A JWT assembled by hand: ``key=None`` leaves it unsigned, otherwise an HMAC of ``digest``."""
    header = {"alg": algorithm, "typ": "JWT"}
    signing_input = ".".join(_b64(json.dumps(part).encode()) for part in (header, claims))
    signature = b""
    if key is not None:
        signature = hmac.new(key, signing_input.encode(), getattr(hashlib, digest)).digest()
    return f"{signing_input}.{_b64(signature)}"


def _claims(*, token_type: str = "access", expires_in: int = 3600) -> dict[str, Any]:
    now = int(datetime.now(timezone.utc).timestamp())
    return {"sub": "1", "type": token_type, "exp": now + expires_in}


def _credentials_that_must_be_refused() -> dict[str, str | None]:
    key, algorithm = app_settings.SECRET_KEY or "", app_settings.auth.algorithm
    refresh = deps._get_token_provider().issue_pair(subject="1").refresh_token
    expired = jwt.encode(_claims(expires_in=-60), key, algorithm=algorithm)
    foreign = jwt.encode(_claims(), "another-key-0123456789-0123456789-0123456789", algorithm)
    return {
        "not a token": "Bearer not-a-jwt",
        "empty bearer": "Bearer ",
        "basic scheme": "Basic dXNlcjpwYXNz",
        "refresh token": f"Bearer {refresh}",
        "expired access token": f"Bearer {expired}",
        "signed with another key": f"Bearer {foreign}",
        "unsigned (alg none)": "Bearer " + _handmade_token("none", _claims(), None),
    }


def _refusal_problems(response: httpx.Response, origin: str) -> list[str]:
    problems = []
    if response.status_code != 401:
        return [f"status {response.status_code}"]
    body = response.json()
    if set(body) != ENVELOPE or body["code"] != BusinessCode.UNAUTHORIZED:
        problems.append(f"body {response.text[:80]}")
    if response.headers.get("www-authenticate") != "Bearer":
        problems.append("no WWW-Authenticate")
    if body["error"]["request_id"] != response.headers.get("x-request-id"):
        problems.append("request id missing or different in header and body")
    if response.headers.get("access-control-allow-origin") != origin:
        problems.append("no CORS header")
    return problems


async def _failed_refusals(credentials: dict[str, str | None]) -> list[tuple[str, ...]]:
    """Call every non-public operation with each credential; list whatever is not a clean 401."""
    operations = _operations()
    assert INTENTIONALLY_PUBLIC <= operations, "the public list names an operation that is gone"
    protected = sorted(operations - INTENTIONALLY_PUBLIC)
    assert len(protected) > 20
    origin = app_settings.CORS_ORIGINS[0]
    failures: list[tuple[str, ...]] = []
    async with _client(app) as client:
        for method, path in protected:
            url = re.sub(r"\{[^}]+\}", "1", path)
            body: dict[str, Any] | None = {} if method in ("POST", "PUT", "PATCH") else None
            for name, credential in credentials.items():
                headers = {
                    "origin": origin,
                    **({"authorization": credential} if credential else {}),
                }
                response = await client.request(method, url, headers=headers, json=body)
                failures += [(method, path, name, p) for p in _refusal_problems(response, origin)]
    return failures


# invariant [PROVED-EXHAUSTIVE]: every (method, path) the HTTP app routes (all of app.routes,
# read at run time; a route that cannot be listed fails the test) is either on the public
# policy list above or answers 401 (envelope, WWW-Authenticate, request id, CORS) to a caller
# who sends no credentials; never 2xx, never 5xx. One request per operation: path parameters
# set to 1, an empty JSON body.
async def test_every_non_public_operation_refuses_an_anonymous_caller() -> None:
    assert await _failed_refusals({"no Authorization header": None}) == []


# invariant [TESTED; exhaustive over every non-public operation (read from the routes) x a
# hand-listed list of 7 bad credentials]: a malformed, empty, basic-scheme, expired, foreign-key
# or unsigned token, or a refresh token, gets the same 401
async def test_every_non_public_operation_refuses_every_listed_bad_credential() -> None:
    credentials = _credentials_that_must_be_refused()
    assert len(credentials) == 7
    assert await _failed_refusals(credentials) == []


# invariant [TESTED; one example]: the 401s above are not vacuous: the same check lets a valid
# access token in
async def test_a_valid_access_token_is_let_through() -> None:
    repo = FakeUserRepo()
    repo.users[1] = _user("holder", id=1)
    tokens = JwtTokenProvider(secret_key=SECRET)
    service = AuthApplicationService(
        uow_factory=lambda **kw: FakeUoW(repo), password_hasher=_Probe(), token_provider=tokens
    )
    access = tokens.issue_pair(subject="1").access_token
    with _auth_service_override(service):
        async with _client(app) as client:
            response = await client.get(
                "/api/v1/auth/me", headers={"authorization": f"Bearer {access}"}
            )
    assert response.status_code == 200
    assert response.json()["data"]["username"] == "holder"


def _guarded_routes() -> list[tuple[Any, str]]:
    """(route module, path) of every route whose handler calls the operational token guard."""
    found = []
    for info in pkgutil.iter_modules(routes_package.__path__):
        module = importlib.import_module(f"{routes_package.__name__}.{info.name}")
        for route in getattr(getattr(module, "router", None), "routes", []):
            if "require_access_token(" in inspect.getsource(route.endpoint):
                found.append((module, route.path))
    return found


# invariant [TESTED; exhaustive over the routes that call the guard (read from the route
# modules) x a hand-listed list of 3 header sets]: once an operational token is configured,
# such a route refuses a caller without it (403 envelope) before doing any work
async def test_every_token_guarded_route_refuses_callers_without_the_token() -> None:
    guarded = _guarded_routes()
    assert len(guarded) >= 2
    if not metrics_registry.HAS_PROMETHEUS:
        pytest.skip("prometheus_client not installed: /metrics answers 404 before the guard")
    locked = SimpleNamespace(access_token="operational-token", enabled=True, include_details=False)
    fake = SimpleNamespace(health=locked, metrics=locked, redis=SimpleNamespace(url=None))
    async with _client(app) as client:
        for module, path in guarded:
            with mock.patch.object(module, "settings", fake):
                for headers in ({}, {"authorization": "Bearer wrong"}, {"x-access-token": "wrong"}):
                    response = await client.get(path, headers=headers)
                    assert response.status_code == 403, (path, headers)
                    assert response.json()["code"] == BusinessCode.FORBIDDEN


# ---------------------------------------------------------------------------
# Tokens
# ---------------------------------------------------------------------------


def _accepts(provider: JwtTokenProvider, token: str, token_type: TokenType = "access") -> bool:
    try:
        provider.verify(token, expected_type=token_type)
    except InvalidTokenException:
        return False
    return True


ALGORITHMS = sorted(jwt.algorithms.get_default_algorithms())


# invariant [TESTED; exhaustive over PyJWT's algorithm registry (read from the library) x a
# hand-listed list of 5 signers]: a token is accepted only if it claims the configured
# algorithm and carries a MAC made with the configured key (signers: unsigned, keyed with the
# empty key, keyed with the right key under each HMAC digest)
def test_only_the_configured_algorithm_with_the_configured_key_is_accepted() -> None:
    provider = JwtTokenProvider(secret_key=SECRET)
    signers: dict[str, tuple[bytes | None, str]] = {
        "unsigned": (None, "sha256"),
        "empty key": (b"", "sha256"),
        "configured key, SHA-256": (SECRET.encode(), "sha256"),
        "configured key, SHA-384": (SECRET.encode(), "sha384"),
        "configured key, SHA-512": (SECRET.encode(), "sha512"),
    }
    accepted = [
        (algorithm, name)
        for algorithm in ALGORITHMS
        for name, (key, digest) in signers.items()
        if _accepts(provider, _handmade_token(algorithm, _claims(), key, digest))
    ]
    assert accepted == [("HS256", "configured key, SHA-256")]


def _returns_a_subject(provider: JwtTokenProvider, token: str) -> bool:
    try:
        provider.verify(token, expected_type="access")
    except Exception:  # noqa: BLE001 - any refusal counts, the question is only "accepted?"
        return False
    return True


# invariant [TESTED; exhaustive over PyJWT's algorithm registry (read from the library) x a
# hand-listed list of 2 unsigned tokens]: AUTH__ALGORITHM is a free-form string, yet no value
# PyJWT knows makes the provider accept an unsigned token (a wrong value breaks sign-in, it
# never opens it)
def test_no_configurable_algorithm_accepts_an_unsigned_token() -> None:
    accepted = []
    for configured in ALGORITHMS:
        provider = JwtTokenProvider(secret_key=SECRET, algorithm=configured)
        for claimed in (configured, "none"):
            if _returns_a_subject(provider, _handmade_token(claimed, _claims(), None)):
                accepted.append((configured, claimed))
    assert accepted == []


def _can_issue(algorithm: str) -> bool:
    with warnings.catch_warnings():
        # HS384/HS512 only warn about a short key; a warning is not an inability to sign
        warnings.simplefilter("ignore")
        try:
            JwtTokenProvider(secret_key=SECRET, algorithm=algorithm).issue_pair(subject="1")
        except Exception:  # noqa: BLE001 - whatever the reason, sign-in would answer 500
            return False
    return True


# invariant [COUNTEREXAMPLE; latent, needs an operator to set AUTH__ALGORITHM to such a value]:
# a token algorithm the app cannot sign with stops startup
@counterexample("AUTH__ALGORITHM is unchecked: RS256, 'none' or a typo boot, then sign-in is 500")
def test_an_unusable_token_algorithm_never_boots() -> None:
    unusable = [name for name in [*ALGORITHMS, "HS265"] if not _can_issue(name)]
    premise(len(unusable) >= 2, "some algorithms cannot sign with a shared secret")
    booted = [name for name in unusable if _boots(auth={"algorithm": name})]
    all_or_none(booted, unusable)
    assert booted == []


# invariant [TESTED]: no single-character substitution of a valid token is accepted (every
# position × the whole base64url alphabet and '.', for the tokens drawn)
@given(
    subject=st.text(alphabet=ALNUM, min_size=1, max_size=12),
    token_type=st.sampled_from(["access", "refresh"]),
)
@settings(max_examples=3)
def test_no_single_character_substitution_of_a_token_is_accepted(
    subject: str, token_type: TokenType
) -> None:
    provider = JwtTokenProvider(secret_key=SECRET)
    token = getattr(provider.issue_pair(subject=subject), f"{token_type}_token")
    assert _accepts(provider, token, token_type)
    forgeries = (
        (index, replacement, token[:index] + replacement + token[index + 1 :])
        for index, original in enumerate(token)
        for replacement in B64URL + "."
        if replacement != original
    )
    assert [(i, r) for i, r, forged in forgeries if _accepts(provider, forged, token_type)] == []


# invariant [TESTED]: tokens round-trip their subject, and the two token types never stand in
# for each other
@given(subject=st.text(min_size=1, max_size=30))
@settings(max_examples=60)
def test_a_token_returns_its_subject_only_as_the_type_it_was_issued_as(subject: str) -> None:
    provider = JwtTokenProvider(secret_key=SECRET)
    pair = provider.issue_pair(subject=subject)
    assert provider.verify(pair.access_token, expected_type="access") == subject
    assert provider.verify(pair.refresh_token, expected_type="refresh") == subject
    assert not _accepts(provider, pair.access_token, "refresh")
    assert not _accepts(provider, pair.refresh_token, "access")


# invariant [TESTED]: a token is accepted strictly before its `exp` second and refused from that
# instant on (clock frozen inside PyJWT, millisecond offsets around the boundary)
@given(expiry=st.integers(1_000_000_000, 2_000_000_000), offset_ms=st.integers(-3000, 3000))
@example(expiry=1_800_000_000, offset_ms=0)
@example(expiry=1_800_000_000, offset_ms=-1)
@settings(max_examples=80)
def test_a_token_expires_exactly_at_its_expiry_second(expiry: int, offset_ms: int) -> None:
    provider = JwtTokenProvider(secret_key=SECRET)
    token = _handmade_token("HS256", {"sub": "1", "type": "access", "exp": expiry}, SECRET.encode())
    now = datetime.fromtimestamp(expiry + offset_ms / 1000, tz=timezone.utc)
    with mock.patch("jwt.api_jwt.datetime") as clock:
        clock.now.return_value = now
        accepted = _accepts(provider, token)
    assert accepted == (offset_ms < 0)


# ---------------------------------------------------------------------------
# Passwords
# ---------------------------------------------------------------------------

HASHER = PwdlibPasswordHasher()


# invariant [TESTED]: a password verifies against its own hash and no other password does, with
# no truncation at NUL or at any length (argon2 runs for real, hence the small example budget)
@given(password=st.text(max_size=40), other=st.text(max_size=40))
@example(password="", other=" ")
@example(password="pass\x00word", other="pass")
@example(password="p" * 5000, other="p" * 4999)
@settings(max_examples=4)
async def test_a_password_verifies_against_its_own_hash_and_no_other(
    password: str, other: str
) -> None:
    hashed = await HASHER.hash(password)
    assert await HASHER.verify(password, hashed)
    assert other == password or not await HASHER.verify(other, hashed)


# invariant [TESTED]: a stored value that is not a hash never verifies and never raises
@given(password=st.text(max_size=20), stored=st.text(max_size=60))
@settings(max_examples=60)
async def test_a_malformed_stored_hash_never_verifies_and_never_raises(
    password: str, stored: str
) -> None:
    assert await HASHER.verify(password, stored) is False


# ---------------------------------------------------------------------------
# Rate limiter
# ---------------------------------------------------------------------------


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now


class _SlidingLog:
    """Reference model: admit iff fewer than ``limit`` admissions lie within ``window`` of now."""

    def __init__(self, limit: int, window: float) -> None:
        self.limit, self.window = limit, window
        self.admitted: list[float] = []

    def admits(self, now: float) -> bool:
        return sum(1 for at in self.admitted if now - at <= self.window) < self.limit

    def offer(self, now: float) -> bool:
        admitted = self.admits(now)
        if admitted:
            self.admitted.append(now)
        return admitted

    def busiest_window(self) -> int:
        return max(
            (sum(1 for b in self.admitted if 0 <= a - b <= self.window) for a in self.admitted),
            default=0,
        )


def _caller(ip: str, forwarded_for: str | None = None) -> Request:
    headers = [(b"x-forwarded-for", forwarded_for.encode())] if forwarded_for else []
    return Request({"type": "http", "client": (ip, 40000), "headers": headers})


async def _attempt(dependency: Any, request: Request) -> int | None:
    """None when admitted, otherwise the retry_after the refusal advertises."""
    try:
        await dependency(request)
    except RateLimitException as refused:
        return int((refused.details or {})["retry_after"])
    return None


def _refusal_is_honest(model: _SlidingLog, now: float, retry_after: int | None) -> bool:
    """retry_after is the smallest whole number of seconds after which the caller gets in."""
    if retry_after is None:
        return True
    return (
        retry_after >= 1
        and model.admits(now + retry_after)
        and not model.admits(now + retry_after - 1)
    )


WINDOW = 10
GAPS = (0, WINDOW // 2, WINDOW, WINDOW + 1)
PATTERN_LENGTH = 6


# invariant [TESTED; exhaustive over hand-listed bounds: limits 1..3 x every arrival pattern of
# 6 requests with gaps in {0, W/2, W, W+1}]: the limiter decides like a sliding window and its
# retry_after is exact
async def test_the_limiter_is_a_sliding_window_for_every_short_arrival_pattern() -> None:
    clock = _Clock()
    mismatches: list[tuple[int, tuple[int, ...], int | str | None]] = []
    with _rate_limit(0), mock.patch.object(rate_limit_module, "time", clock):
        for limit in (1, 2, 3):
            dependency = rate_limit("pattern", limit=limit, window_seconds=WINDOW)
            for pattern in itertools.product(GAPS, repeat=PATTERN_LENGTH):
                rate_limit_module._hits.clear()
                model = _SlidingLog(limit, WINDOW)
                for gap in pattern:
                    clock.now += gap
                    retry_after = await _attempt(dependency, _caller("10.0.0.1"))
                    agrees = (retry_after is None) == model.offer(clock.now)
                    if not (agrees and _refusal_is_honest(model, clock.now, retry_after)):
                        mismatches.append((limit, pattern, retry_after))
                if model.busiest_window() > limit:
                    mismatches.append((limit, pattern, "window overfull"))
    assert mismatches == []


ADDRESSES = ("10.0.0.1", "10.0.0.2")
SCOPES = ("login", "register")
# What a caller can put in X-Forwarded-For: nothing, a stranger's address, the other caller's
FORWARDED = (None, "203.0.113.9", ADDRESSES[1])
BURST_LENGTH = 3


# invariant [TESTED; exhaustive over hand-listed bounds: every burst of 3 simultaneous requests
# from 2 addresses x 2 scopes x 3 X-Forwarded-For values]: each (scope, address) is limited on
# its own: the header neither buys a fresh budget nor spends someone else's
async def test_a_forwarded_header_never_moves_a_request_to_another_budget() -> None:
    callers = list(itertools.product(ADDRESSES, SCOPES, FORWARDED))
    mismatches = []
    with _rate_limit(0):
        dependencies = {scope: rate_limit(scope, limit=1) for scope in SCOPES}
        for burst in itertools.product(callers, repeat=BURST_LENGTH):
            rate_limit_module._hits.clear()
            seen: set[tuple[str, str]] = set()
            for ip, scope, forwarded_for in burst:
                admitted = await _attempt(dependencies[scope], _caller(ip, forwarded_for)) is None
                if admitted != ((scope, ip) not in seen):
                    mismatches.append(burst)
                seen.add((scope, ip))
    assert mismatches == []


# Gaps are fractions of the window, so that most examples do fill a window and get refusals
arrivals = st.lists(
    st.tuples(
        st.one_of(st.sampled_from([0.0, 0.5, 1.0]), st.floats(0, 1.5, allow_nan=False)),
        st.sampled_from(ADDRESSES),
        st.sampled_from(SCOPES),
        st.sampled_from(FORWARDED),
    ),
    max_size=25,
)


# invariant [TESTED]: for arbitrary arrival times, each (scope, client address) has its own
# sliding window: never more than `limit` admissions in any window, one client or scope never
# spends another's budget, and a spoofed X-Forwarded-For changes nothing
@given(limit=st.integers(1, 4), window=st.floats(0.5, 120, allow_nan=False), arrivals=arrivals)
@settings(max_examples=80)
async def test_the_limiter_is_one_sliding_window_per_scope_and_client(
    limit: int, window: float, arrivals: list[tuple[float, str, str, str | None]]
) -> None:
    clock = _Clock()
    models: dict[tuple[str, str], _SlidingLog] = defaultdict(lambda: _SlidingLog(limit, window))
    with _rate_limit(0), mock.patch.object(rate_limit_module, "time", clock):
        dependencies = {
            scope: rate_limit(scope, limit=limit, window_seconds=window) for scope in SCOPES
        }
        for gap, ip, scope, forwarded_for in arrivals:
            clock.now += gap * window
            retry_after = await _attempt(dependencies[scope], _caller(ip, forwarded_for))
            assert (retry_after is None) == models[(scope, ip)].offer(clock.now)
    assert all(model.busiest_window() <= limit for model in models.values())


# invariant [PROVED-STATIC]: check-then-record cannot be interleaved by another request on the
# same event loop, because the limiter's body never awaits
def test_the_limiter_never_yields_between_checking_and_recording() -> None:
    dependency = rate_limit("static-check")
    tree = ast.parse(textwrap.dedent(inspect.getsource(dependency)))
    yields = [
        type(node).__name__
        for node in ast.walk(tree)
        if isinstance(node, (ast.Await, ast.AsyncFor, ast.AsyncWith, ast.Yield, ast.YieldFrom))
    ]
    assert inspect.iscoroutinefunction(dependency)
    assert yields == []


# invariant [COUNTEREXAMPLE; latent, needs more live client addresses within one window than
# the cap]: the limiter tracks at most _MAX_TRACKED_KEYS clients
@counterexample("the tracked-client cap only evicts expired entries, so live clients exceed it")
async def test_the_limiter_never_tracks_more_clients_than_its_cap() -> None:
    cap = 50
    with _rate_limit(0), mock.patch.object(rate_limit_module, "_MAX_TRACKED_KEYS", cap):
        dependency = rate_limit("cap", limit=5)
        for client in range(4 * cap):
            await dependency(_caller(f"10.1.{client // 200}.{client % 200}"))
        tracked = len(rate_limit_module._hits)
    assert tracked <= cap


# ---------------------------------------------------------------------------
# Error responses
# ---------------------------------------------------------------------------


# invariant [TESTED]: an exception nobody handles becomes the 500 envelope, with the request id
# in the body and none of the exception's text
@given(error=st.sampled_from([RuntimeError, ValueError, KeyError, OSError]), detail=leaky_value)
@settings(max_examples=15)
async def test_an_unexpected_exception_never_leaks_its_text_to_the_client(
    error: type[Exception], detail: str
) -> None:
    assert app.debug is False
    with _rate_limit(0), _crashing_auth_service(error(detail)):
        async with _client(app) as client:
            response = await client.post(
                "/api/v1/auth/login", json={"username": "someone", "password": "secret-pw"}
            )
    body = response.json()
    assert response.status_code == 500
    assert set(body) == ENVELOPE and body["code"] == BusinessCode.SYSTEM_ERROR
    assert uuid.UUID(body["error"]["request_id"])
    assert MARKER not in response.text and "Traceback" not in response.text


# invariant [COUNTEREXAMPLE]: every response carries X-Request-ID and the CORS headers
@counterexample("the 500 for an unhandled exception has neither X-Request-ID nor CORS headers")
async def test_a_500_carries_the_request_id_and_cors_headers_like_every_other_response() -> None:
    origin = app_settings.CORS_ORIGINS[0]
    with _rate_limit(0), _crashing_auth_service(RuntimeError("database is down")):
        async with _client(app) as client:
            response = await client.post(
                "/api/v1/auth/login",
                json={"username": "someone", "password": "secret-pw"},
                headers={"origin": origin},
            )
    premise(response.status_code == 500, "a crashing dependency is answered with 500")
    expected = ["x-request-id", "access-control-allow-origin"]
    missing = [name for name in expected if name not in response.headers]
    all_or_none(missing, expected)
    assert missing == []


# invariant [COUNTEREXAMPLE]: every error response uses the {code, message, data, error} envelope
@counterexample("router-level 404 and 405 are answered as {'detail': ...}, not the envelope")
async def test_unknown_paths_and_wrong_methods_are_answered_with_the_envelope() -> None:
    async with _client(app) as client:
        responses = {
            "unknown path": await client.get("/no/such/route"),
            "wrong method": await client.delete("/api/v1/auth/login"),
        }
    statuses = [response.status_code for response in responses.values()]
    premise(statuses == [404, 405], "the router answers these two with 404 and 405")
    bare = [name for name, response in responses.items() if set(response.json()) != ENVELOPE]
    all_or_none(bare, list(responses))
    assert bare == []


# invariant [COUNTEREXAMPLE; DEBUG mode only]: an unhandled exception is still the JSON envelope,
# now with the traceback under error.details (what the `if app.debug:` branch is written for)
@counterexample("with debug on Starlette answers first (text/plain); that branch never runs")
async def test_the_500_envelope_is_also_what_debug_mode_returns() -> None:
    debug_app = FastAPI(debug=True)
    register_exception_handlers(debug_app)

    @debug_app.get("/crash")
    async def _crash() -> None:
        raise RuntimeError("boom")

    async with _client(debug_app) as client:
        response = await client.get("/crash")
    premise(response.status_code == 500, "the crash is answered with 500")
    assert response.headers["content-type"].startswith("application/json")


# ---------------------------------------------------------------------------
# Translations and language negotiation
# ---------------------------------------------------------------------------


def _catalogs() -> dict[str, dict[str, str]]:
    catalogs = {}
    for po_file in sorted((BACKEND / "locales").glob("*/LC_MESSAGES/*.po")):
        with po_file.open("rb") as handle:
            messages = read_po(handle)
        locale = po_file.parts[-3]
        catalogs[locale] = {m.id: m.string for m in messages if m.id and isinstance(m.id, str)}
    return catalogs


def _placeholders(text: str) -> set[str] | None:
    """Names of the {placeholders} in a translation; None when it cannot be formatted at all."""
    try:
        return {name for _, name, _, _ in string.Formatter().parse(text) if name is not None}
    except ValueError:
        return None


# invariant [PROVED-EXHAUSTIVE]: every message id found in any .po catalog (read from
# locales/) exists, non-empty and well-formed, in every locale, and asks for the same
# placeholders in each (so no language fails to format where another succeeds)
def test_every_locale_has_every_message_with_the_same_placeholders() -> None:
    catalogs = _catalogs()
    assert len(catalogs) >= 2
    problems: list[tuple[str, str, str | list[list[str]]]] = []
    for msgid in sorted(set().union(*catalogs.values())):
        shapes = {}
        for locale, messages in catalogs.items():
            text = messages.get(msgid)
            if not text or _placeholders(text) is None:
                problems.append((msgid, locale, "missing, empty or malformed"))
            else:
                shapes[locale] = frozenset(_placeholders(text) or ())
        if len(set(shapes.values())) > 1:
            problems.append((msgid, "placeholders differ", sorted(map(sorted, shapes.values()))))
    assert problems == []


async def _negotiated_locale(*, query: str = "", headers: dict[str, str] | None = None) -> str:
    seen = []

    async def handler(scope: Any, receive: Any, send: Any) -> None:
        seen.append(i18n.get_locale())
        await _ok_app(scope, receive, send)

    try:
        await _asgi_call(LocaleMiddleware(handler), query=query, headers=headers)
    finally:
        i18n.set_locale("en")
    return seen[0]


TAGS = {None: None, "zh-CN": "zh_Hans", "en": "en", "fr": "en"}


# invariant [TESTED; exhaustive over a hand-listed list of 4 values in each of the 3 places, 64
# combinations]: the documented precedence ?lang > X-Lang > Accept-Language > "en", for
# {absent, zh-CN, en, an unsupported tag}
async def test_language_sources_are_consulted_in_the_documented_order() -> None:
    wrong = []
    for query, header, accept in itertools.product(TAGS, repeat=3):
        headers = {"x-lang": header, "accept-language": accept}
        negotiated = await _negotiated_locale(
            query=f"lang={query}" if query else "",
            headers={name: value for name, value in headers.items() if value},
        )
        first = next((tag for tag in (query, header, accept) if tag), None)
        if negotiated != (TAGS[first] or "en"):
            wrong.append((query, header, accept, negotiated))
    assert wrong == []


# invariant [COUNTEREXAMPLE]: Accept-Language picks the supported language the client ranks
# highest. The parser returns the client's top-ranked tag whether or not it is supported, and
# an unsupported tag then falls back to "en" without looking at the next one.
@counterexample("only the top-ranked tag is looked at: 'zh-TW,zh;q=0.9,en;q=0.8' is served 'en'")
async def test_accept_language_falls_through_to_the_best_supported_language() -> None:
    weighted = await _negotiated_locale(headers={"accept-language": "zh-CN;q=0,en"})
    premise(weighted == "en", "q weights are read at all ('zh-CN;q=0,en' is served 'en')")
    preferences = {
        "zh-TW,zh;q=0.9,en;q=0.8": "zh_Hans",
        "ja,zh-CN;q=0.9,en;q=0.8": "zh_Hans",
    }
    wrong = [
        header
        for header, best in preferences.items()
        if await _negotiated_locale(headers={"accept-language": header}) != best
    ]
    all_or_none(wrong, list(preferences))
    assert wrong == []


# invariant [COUNTEREXAMPLE; latent, only where the .mo catalogs were not compiled]: a client
# never sees a raw catalog key as the message. The .mo files are gitignored; the Docker image
# compiles them, a fresh checkout does not until someone runs `pybabel compile`, and neither
# does CI.
@counterexample("with no compiled .mo (fresh clone, CI) a 422 says 'validation.failed'")
async def test_no_raw_message_key_reaches_the_client_when_catalogs_are_not_compiled() -> None:
    # What gettext hands back (fallback=True) when no .mo file exists for the locale.
    untranslated = gettext.NullTranslations()
    uncompiled = mock.patch.object(i18n.gettext, "translation", return_value=untranslated)
    with uncompiled, mock.patch.dict(i18n._translators, clear=True), _rate_limit(0):
        async with _client(app) as client:
            invalid = await client.post("/api/v1/auth/login", json={})
            home = await client.get("/")
    premise(invalid.status_code == 422 and home.status_code == 200, "both requests are served")
    keys = ["validation.failed", "welcome"]
    shown = [key for key in keys if key in (invalid.json()["message"], home.json()["message"])]
    all_or_none(shown, keys)
    assert shown == []


# ---------------------------------------------------------------------------
# Request id and request logging
# ---------------------------------------------------------------------------


# invariant [TESTED]: the id a client sends is the id it gets back, in the header and in the
# error body; without one the server mints a UUID
@given(request_id=st.one_of(st.none(), st.text(alphabet=ALNUM + "-", min_size=1, max_size=36)))
@settings(max_examples=30)
async def test_the_request_id_is_the_same_in_the_header_and_the_error_body(
    request_id: str | None,
) -> None:
    headers = {"x-request-id": request_id} if request_id else {}
    async with _client(app) as client:
        response = await client.get("/api/v1/auth/me", headers=headers)
    returned = response.headers["x-request-id"]
    assert response.json()["error"]["request_id"] == returned
    assert returned == request_id if request_id else uuid.UUID(returned)


# invariant [COUNTEREXAMPLE]: a client-supplied X-Request-ID is bounded before it is logged and
# echoed. Taking the client's id is deliberate; the gap is that the app sets no limit, so
# whatever the HTTP server allows for one header gets through (that limit was not measured).
@counterexample("X-Request-ID is echoed and bound to every log line verbatim, at any length")
async def test_a_client_supplied_request_id_is_bounded() -> None:
    oversized = "A" * 4000
    async with _client(app) as client:
        response = await client.get("/api/v1/auth/me", headers={"x-request-id": oversized})
    assert len(response.headers["x-request-id"]) <= 128


# invariant [COUNTEREXAMPLE; DEBUG mode only]: no credential value is ever written to the request
# log. Logging a body that is not `application/json` as plain text is deliberate (pinned, for
# text/plain and for no content type, by tests/test_http_logging_middleware.py::
# test_other_bodies_are_logged_as_decoded_text); the gap is that the login route also accepts
# JSON sent under another JSON media type, and then that text contains the password.
@counterexample("in DEBUG a JSON body sent as application/vnd.api+json is logged unredacted")
async def test_a_password_is_not_logged_whatever_content_type_carries_it() -> None:
    service, repo, _probe = _probed_service()
    repo.users[1] = _user("bob", id=1, hashed_password=f"h${MARKER}")
    recorder = _LogRecorder()
    # Only DEBUG is switched: the app builds its middleware on the first request, and the
    # logging middleware reads its other settings there, so this also holds as the first test.
    debug_on = mock.patch.object(logging_mw.settings, "DEBUG", True)
    captured = mock.patch.object(logging_mw, "logger", recorder)
    with _rate_limit(0), _auth_service_override(service), debug_on, captured:
        async with _client(app) as client:
            response = await client.post(
                "/api/v1/auth/login",
                content=json.dumps({"username": "bob", "password": MARKER}),
                headers={"content-type": "application/vnd.api+json"},
            )
    premise(response.status_code == 200, "the login route accepts this content type")
    assert MARKER not in recorder.dump()


# invariant [COUNTEREXAMPLE; DEBUG mode only]: no credential value is ever written to the
# request log. The depths are a scan, not a list of counterexamples: which of them overflow
# the redactor's recursion depends on the interpreter's stack.
@counterexample("redaction fails open: a body nested a few hundred levels deep is logged as sent")
async def test_redaction_does_not_give_up_on_a_deeply_nested_body() -> None:
    leaked_at = []
    for depth in range(100, 1000, 100):  # 900 levels still fit the default 2048-byte capture
        body = "[" * depth + json.dumps({"password": MARKER}) + "]" * depth
        with _logging_middleware(debug=True) as (middleware, recorder):
            await _asgi_call(
                middleware,
                method="POST",
                headers={"content-type": "application/json"},
                body=body.encode(),
            )
        if MARKER in recorder.dump():
            leaked_at.append(depth)
    premise(100 not in leaked_at, "a body nested 100 levels deep is redacted")
    assert leaked_at == []


# invariant [COUNTEREXAMPLE]: no credential value is ever written to the request log. Logging
# the Referer is deliberate (pinned by tests/test_http_logging_middleware.py::
# test_request_and_response_are_logged_with_process_time_header); the gap is its query string,
# which, unlike the request's own, is not redacted.
@counterexample("the Referer header is logged raw, so '?code=…' of an OAuth callback is logged")
async def test_an_oauth_code_in_the_referer_is_not_logged() -> None:
    referer = f"https://app.example.com/auth/callback?code={MARKER}&state=xyz"
    with _logging_middleware(debug=False) as (middleware, recorder):
        await _asgi_call(
            middleware,
            method="POST",
            path="/api/v1/auth/oauth/feishu",
            headers={"referer": referer},
        )
    premise(bool(recorder.events), "the request is logged")
    assert MARKER not in recorder.dump()


# invariant [TESTED]: logging a request body never changes what the handler receives, and never
# keeps more than the configured number of bytes, however the body is chunked
@given(chunks=st.lists(st.binary(max_size=40), min_size=1, max_size=6), cap=st.integers(1, 64))
@settings(max_examples=80)
async def test_body_capture_is_transparent_and_bounded(chunks: list[bytes], cap: int) -> None:
    received: list[bytes] = []
    pending = [
        {"type": "http.request", "body": chunk, "more_body": index < len(chunks) - 1}
        for index, chunk in enumerate(chunks)
    ]

    async def handler(scope: Any, receive: Any, send: Any) -> None:
        more = True
        while more:
            message = await receive()
            received.append(message["body"])
            more = message["more_body"]
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    async def receive() -> dict[str, Any]:
        return pending.pop(0)

    async def send(message: dict[str, Any]) -> None:
        return None

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/upload",
        "query_string": b"",
        "headers": [(b"content-type", b"text/plain")],
    }
    with _logging_middleware(debug=True) as (middleware, recorder):
        middleware.app, middleware.max_body_log_bytes = handler, cap
        await middleware(scope, receive, send)
    assert received == chunks
    logged = recorder.events[-1].get("body", "")
    assert len(logged.encode()) <= cap
    assert logged == b"".join(chunks)[:cap].decode("utf-8", errors="ignore")


# ---------------------------------------------------------------------------
# Settings and wiring
# ---------------------------------------------------------------------------


def _boots(**values: Any) -> bool:
    try:
        Settings(_env_file=None, **{"SECRET_KEY": SECRET, **values})
    except ValidationError:
        return False
    return True


# invariant [COUNTEREXAMPLE; latent, needs an operator to set such a key]: an accepted SECRET_KEY
# has at least 32 meaningful characters
@counterexample("length is measured before stripping: 32 spaces, or 'x' plus 31 spaces, boot")
def test_a_secret_key_made_of_padding_never_boots() -> None:
    padded = {"blank": " " * 32, "tabs": "\t" * 40, "one character": "x" + " " * 31}
    booted = [name for name, key in padded.items() if _boots(SECRET_KEY=key)]
    all_or_none(booted, list(padded))
    assert booted == []


# invariant [COUNTEREXAMPLE; latent, needs an operator to call production something else and to
# turn DEBUG on]: DEBUG cannot be on in a production deployment. What is false, precisely: the
# guard matches only the literal "production" (in any case, with surrounding blanks: that part
# holds and is bug 64d2289's property). ENVIRONMENT is a free string, so a look-alike name is
# not treated as production. Info-level: the repo itself names no other spelling.
@counterexample("the DEBUG guard knows only the literal 'production': prod, live, prd boot")
def test_debug_never_boots_under_a_look_alike_name_for_production() -> None:
    names = ["prod", "live", "prd"]
    booted = [name for name in names if _boots(ENVIRONMENT=name, DEBUG=True)]
    all_or_none(booted, names)
    assert booted == []


CREDENTIAL_SETTINGS = sorted(
    name
    for name in Settings.model_fields
    if name.endswith(("_CLIENT_ID", "_CLIENT_SECRET", "_APP_ID", "_APP_SECRET"))
)


def _wired_providers(values: dict[str, Any]) -> set[str]:
    fake = SimpleNamespace(
        GOOGLE_OAUTH_REDIRECT_URI="postmessage",
        FEISHU_OAUTH_REDIRECT_URI=None,
        LARK_OAUTH_REDIRECT_URI=None,
        **values,
    )
    deps._google_exchanger, deps._oauth_exchangers = None, None
    with mock.patch.object(deps, "settings", fake):
        google = {"google"} if deps._get_google_exchanger() is not None else set()
        return google | set(deps._get_oauth_exchangers())


# invariant [TESTED; exhaustive over the 6 credential settings (read from Settings) x a
# hand-listed list of 3 values each, 729 combinations]: a sign-in provider is wired iff both
# its id and its secret are set (values: unset, empty, set)
def test_a_sign_in_provider_is_wired_exactly_when_both_credentials_are_set() -> None:
    assert len(CREDENTIAL_SETTINGS) == 6
    providers = {name.split("_")[0].lower() for name in CREDENTIAL_SETTINGS}
    wrong = []
    with (
        mock.patch.object(deps, "_google_exchanger", None),
        mock.patch.object(deps, "_oauth_exchangers", None),
    ):
        for combination in itertools.product((None, "", "configured"), repeat=6):
            values = dict(zip(CREDENTIAL_SETTINGS, combination))
            expected = {
                provider
                for provider in providers
                if all(v for n, v in values.items() if n.lower().startswith(provider))
            }
            if _wired_providers(values) != expected:
                wrong.append(values)
    assert wrong == []


# Every statement of the HTTP port outside Settings: (file, pattern capturing the port).
PORT_STATEMENTS = [
    (BACKEND / "env.example", r"^PORT=(\d+)"),
    (BACKEND / "Dockerfile", r'"--port", "(\d+)"'),
    (BACKEND / "Dockerfile", r"localhost:(\d+)/health"),
    (REPO / "docker-compose.yml", r"uvicorn .*--port (\d+)"),
    (REPO / "frontend" / "vite.config.ts", r"'http://localhost:(\d+)'"),
]


# invariant [TESTED; exhaustive over a hand-listed list of 5 statements]: each listed place that
# names the HTTP port agrees with the Settings default (bug 5915e48: the default was 8000 while
# every other file said 8010). A new file that names the port is not covered until listed.
def test_the_listed_statements_of_the_http_port_agree_with_the_settings_default() -> None:
    default = Settings.model_fields["PORT"].default
    disagreeing = []
    for file, pattern in PORT_STATEMENTS:
        if not file.exists() and BACKEND not in file.parents:
            continue  # the backend tree on its own (its image, a partial copy), no monorepo
        found = re.findall(pattern, file.read_text(encoding="utf-8"), flags=re.M)
        assert found, f"{file.name} no longer names a port the way this test expects"
        disagreeing += [(file.name, port) for port in found if int(port) != default]
    assert disagreeing == []
    assert f"http://localhost:{default}" in Settings.model_fields["CORS_ORIGINS"].default


# ---------------------------------------------------------------------------
# Accounts and federated identities
# ---------------------------------------------------------------------------

UNIQUE_KEYS = {
    ("users", ("username",)),
    ("users", ("email",)),
    ("oauth_accounts", ("provider", "provider_sub")),
}


def _orm_unique_indexes() -> dict[tuple[str, tuple[str, ...]], str]:
    return {
        (table, tuple(column.name for column in index.columns)): str(index.name)
        for table in ("users", "oauth_accounts")
        for index in Base.metadata.tables[table].indexes
        if index.unique
    }


def _migrated_unique_indexes() -> dict[tuple[str, tuple[str, ...]], str]:
    created = {}
    for migration in sorted((BACKEND / "alembic" / "versions").glob("*.py")):
        for node in ast.walk(ast.parse(migration.read_text(encoding="utf-8"))):
            if not (isinstance(node, ast.Call) and ast.unparse(node.func) == "op.create_index"):
                continue
            name, table, columns = (ast.literal_eval(arg) for arg in node.args[:3])
            unique = any(k.arg == "unique" and ast.literal_eval(k.value) for k in node.keywords)
            if unique and table in ("users", "oauth_accounts"):
                created[(table, tuple(columns))] = name
    return created


# invariant [PROVED-STATIC]: username, email and (provider, provider_sub) are each unique by
# exactly one unique index, declared identically in the ORM and in the migrations, with no
# second column-level constraint beside it (bug bddc93e: users had both)
def test_account_uniqueness_is_carried_by_one_index_each_in_orm_and_migrations() -> None:
    orm = _orm_unique_indexes()
    assert set(orm) == UNIQUE_KEYS
    assert _migrated_unique_indexes() == orm
    for table in ("users", "oauth_accounts"):
        columns = Base.metadata.tables[table].columns
        assert [column.name for column in columns if column.unique] == []
        constraints = {type(c).__name__ for c in Base.metadata.tables[table].constraints}
        assert "UniqueConstraint" not in constraints


# invariant [COUNTEREXAMPLE]: a federated login is only ever attached to an account whose email
# was proven to belong to that person; nobody else holds a password to it. Linking a verified
# identity to an existing account by email is deliberate: documented in
# docs/project/data/auth.md (linking policy) and pinned by
# tests/test_auth_google_service.py::test_verified_email_links_to_existing_user. The hole is on
# the other side: POST /auth/register takes any email with no proof of ownership, so the
# existing account can be a stranger's, who keeps the password.
@counterexample("register needs no proof of email ownership; a stranger's account gets linked")
async def test_a_verified_federated_login_never_lands_in_an_account_a_stranger_can_open() -> None:
    google = _StagedExchanger()
    service, _repo, _probe = _probed_service(google_exchanger=google)
    tokens: Any = service._tokens
    # Mallory signs up with the victim's address; registration proves nothing about ownership.
    mallory = RegisterRequestDTO(
        username="mallory", email="victim@example.com", password="mallory-pw"
    )
    await service.register(mallory)
    # Later the real owner signs in with Google, which vouches for the address.
    google.identity = GoogleIdentity(
        sub="google-sub-of-the-victim", email="victim@example.com", email_verified=True, name=None
    )
    await service.login_with_google("authorization-code")
    victims_account = tokens.subjects[-1]
    try:
        await service.login(LoginRequestDTO(username="mallory", password="mallory-pw"))
        mallorys_account = tokens.subjects[-1]
    except BusinessException:
        mallorys_account = None
    assert mallorys_account != victims_account


# invariant [COUNTEREXAMPLE]: placeholder emails live in a namespace no real sign-up can take, so
# a new federated identity can always sign in (docs/project/data/auth.md says the synthetic
# .local domain cannot collide with an existing account; registration accepts such an address)
@counterexample("'<sub>@feishu.local' is registrable; that identity's first login then gets 409")
async def test_nobody_can_block_a_federated_identity_by_registering_its_placeholder(
    sqlite_engine: Any,
) -> None:
    feishu = _StagedExchanger()
    feishu.identity = OAuthIdentity(sub="on_abc123", email=None, email_verified=False, name=None)
    async with sqlite_engine() as engine:
        session_factory = async_sessionmaker(engine, expire_on_commit=False)
        service = AuthApplicationService(
            uow_factory=lambda **kw: SQLAlchemyUnitOfWork(session_factory, **kw),
            password_hasher=_Probe(),
            token_provider=FakeTokens(),
            oauth_exchangers={"feishu": feishu},
        )
        squatter = RegisterRequestDTO(
            username="squatter", email="on_abc123@feishu.local", password="squatter-pw"
        )
        await service.register(squatter)
        try:
            await service.login_with_oauth("feishu", "authorization-code")
            outcome = "signed in"
        except BusinessException as refused:
            outcome = f"refused with {BusinessCode(refused.code).name}"
    assert outcome == "signed in"


class _FailingSession:
    """A session whose flush fails the way the database driver reports a unique violation."""

    def __init__(self, error: IntegrityError) -> None:
        self._error = error

    def add(self, model: Any) -> None:
        return None

    async def flush(self) -> None:
        raise self._error


def _postgres_unique_violation(index: str, column: str, value: str) -> IntegrityError:
    """What SQLAlchemy raises for a PostgreSQL unique violation, built from asyncpg's own class.

    The server's wording ('Key (col)=(value) already exists.') is reproduced from PostgreSQL's
    standard message; this was not run against a live server.
    """
    asyncpg = pytest.importorskip("asyncpg")
    dbapi = pytest.importorskip("sqlalchemy.dialects.postgresql.asyncpg").AsyncAdapt_asyncpg_dbapi
    fields = {
        "S": "ERROR",
        "C": "23505",
        "M": f'duplicate key value violates unique constraint "{index}"',
        "D": f"Key ({column})=({value}) already exists.",
    }
    server_error = asyncpg.exceptions.PostgresError.new(fields)
    wrapped = dbapi(asyncpg).IntegrityError(f"{type(server_error)}: {server_error}")
    return IntegrityError("INSERT INTO users ...", {}, wrapped)


# invariant [COUNTEREXAMPLE; unverified on PostgreSQL]: a unique violation is reported against
# the field that collided. The PostgreSQL error text is reconstructed (see
# _postgres_unique_violation), not produced by a server; and the path is only reachable
# through the race backstop, on PostgreSQL.
@counterexample(
    "unverified on PostgreSQL: an email holding 'username' is reported as a username conflict"
)
async def test_a_unique_violation_names_the_field_that_collided() -> None:
    email = "my.username@example.com"
    error = _postgres_unique_violation("ix_users_email", "email", email)
    # A stand-in for the session: the repository only calls add() and flush() on it.
    repo = SQLAlchemyUserRepository(cast(AsyncSession, _FailingSession(error)))
    with pytest.raises(BusinessException) as conflict:
        await repo.create(_user("alice", email=email))
    assert conflict.value.field == "email"


# ---------------------------------------------------------------------------
# Upstream identity providers
# ---------------------------------------------------------------------------

json_values = st.recursive(
    st.one_of(st.none(), st.booleans(), st.integers(-3, 3), st.text(max_size=5)),
    lambda children: st.one_of(
        st.lists(children, max_size=3),
        st.dictionaries(
            st.sampled_from(["code", "access_token", "data", "union_id", "open_id", "name"]),
            children,
            max_size=4,
        ),
    ),
    max_leaves=8,
)
upstream_replies = st.tuples(
    st.sampled_from([200, 400, 500]),
    st.one_of(json_values.map(lambda value: json.dumps(value).encode()), st.binary(max_size=20)),
)


async def _lark_exchange(token_reply: tuple[int, bytes], user_info_reply: tuple[int, bytes]) -> Any:
    """One code exchange against an upstream answering as given: the identity, or what it raised."""

    def upstream(request: httpx.Request) -> httpx.Response:
        status, body = token_reply if request.url.path.endswith("/token") else user_info_reply
        return httpx.Response(status, content=body)

    exchanger = LarkAuthCodeExchanger(
        host="https://open.feishu.cn", app_id="app", app_secret="app-secret", redirect_uri="r"
    )
    exchanger._http = LazyAsyncClient(timeout=1.0, transport=httpx.MockTransport(upstream))
    try:
        return await exchanger.exchange("authorization-code")
    except Exception as error:
        return error
    finally:
        await exchanger.aclose()


def _access_token_is_ascii(token_reply: tuple[int, bytes]) -> bool:
    """Whether the access token a token reply carries, if it carries one, is plain ASCII."""
    try:
        token = json.loads(token_reply[1]).get("access_token")
    except (ValueError, AttributeError):
        return True
    return str(token).isascii()


# invariant [TESTED; token replies whose access token, if any, is ASCII]: whatever Feishu/Lark
# answers (any status, any JSON, any bytes), the code exchange ends in an identity with a
# non-empty subject or in InvalidTokenException (→ 401)
@given(
    token_reply=upstream_replies.filter(_access_token_is_ascii), user_info_reply=upstream_replies
)
@settings(max_examples=60)
async def test_the_lark_exchange_is_total_over_upstream_replies(
    token_reply: tuple[int, bytes], user_info_reply: tuple[int, bytes]
) -> None:
    identity = await _lark_exchange(token_reply, user_info_reply)
    if isinstance(identity, InvalidTokenException):
        return
    if isinstance(identity, Exception):
        raise identity
    assert isinstance(identity.sub, str) and identity.sub
    assert identity.email is None or isinstance(identity.email, str)


# invariant [COUNTEREXAMPLE; latent: needs Feishu/Lark to hand out an access token that is not
# ASCII; found by the explore profile]: the same law for the token replies left out above
@counterexample(
    "an access_token holding a non-ASCII character makes httpx fail while it builds the "
    "Authorization header (UnicodeEncodeError, a 500) instead of ending as InvalidTokenException"
)
async def test_the_lark_exchange_is_total_over_a_non_ascii_access_token() -> None:
    outcome = await _lark_exchange((200, b'{"access_token": "\\u0080"}'), (200, b""))
    known = isinstance(outcome, (InvalidTokenException, UnicodeEncodeError))
    premise(known, f"the exchange ends in InvalidTokenException or UnicodeEncodeError: {outcome!r}")
    assert isinstance(outcome, InvalidTokenException)


class _UnreachableVerifier:
    def verify(self, credential: str) -> GoogleIdentity:
        raise AssertionError("no id_token was returned, so nothing should be verified")


ORDINARY_REFUSALS = [b'{"error": "invalid_grant"}', b"<html>"]
NON_OBJECT_REFUSALS = [b"[]", b"null"]


# invariant [COUNTEREXAMPLE; latent, needs Google (or a middlebox) to answer an error with a JSON
# body that is not an object]: the same totality for Google
@counterexample("a non-200 reply whose JSON body is not an object raises AttributeError (→ 500)")
async def test_the_google_exchange_is_total_over_upstream_replies() -> None:
    outcomes = {}
    for body in [*ORDINARY_REFUSALS, *NON_OBJECT_REFUSALS]:
        reply = httpx.Response(400, content=body)
        exchanger = GoogleAuthCodeExchanger(
            client_id="id", client_secret="cs", redirect_uri="r", verifier=_UnreachableVerifier()
        )
        answer = httpx.MockTransport(lambda request, reply=reply: reply)
        exchanger._http = LazyAsyncClient(timeout=1.0, transport=answer)
        try:
            await exchanger.exchange("authorization-code")
        except Exception as error:  # noqa: BLE001 - the point is to see which type comes out
            outcomes[body] = type(error).__name__
        finally:
            await exchanger.aclose()
    refused_properly = [body for body in outcomes if outcomes[body] == "InvalidTokenException"]
    premise(refused_properly[:2] == ORDINARY_REFUSALS, "an ordinary refusal is a domain error")
    crashing = [body for body in NON_OBJECT_REFUSALS if body not in refused_properly]
    all_or_none(crashing, NON_OBJECT_REFUSALS)
    assert crashing == []


# ---------------------------------------------------------------------------
# /docs and /metrics
# ---------------------------------------------------------------------------


# invariant [PROVED-STATIC]: the language written into the /docs page is one of a few literals,
# so no request value can reach the inline script
def test_the_docs_language_is_always_one_of_a_few_literals() -> None:
    tree = ast.parse(textwrap.dedent(inspect.getsource(_map_locale_to_swagger_lang)))
    returns = [node.value for node in ast.walk(tree) if isinstance(node, ast.Return)]
    assert returns and all(isinstance(value, ast.Constant) for value in returns)
    assert {value.value for value in returns if isinstance(value, ast.Constant)} <= {
        "en",
        "zh-CN",
        "zh-TW",
    }


# invariant [TESTED]: nothing a client puts in ?lang, X-Lang or Accept-Language is reflected
# into the /docs HTML
@given(
    payload=st.text(alphabet=ALNUM + "'\"<>/;()", max_size=20).map(lambda tail: MARKER + tail),
    source=st.sampled_from(["lang", "x-lang", "accept-language"]),
)
@settings(max_examples=30)
async def test_the_docs_page_never_reflects_the_requested_language(
    payload: str, source: str
) -> None:
    params = {"lang": payload} if source == "lang" else {}
    headers = {} if source == "lang" else {source: payload}
    try:
        async with _client(app) as client:
            response = await client.get("/docs", params=params, headers=headers)
    finally:
        i18n.set_locale("en")
    assert response.status_code == 200 and "SwaggerUIBundle" in response.text
    assert MARKER not in response.text


class _FakeMetric:
    def __init__(self) -> None:
        self.values: Counter[tuple[str, ...]] = Counter()

    def labels(self, *labels: str) -> Any:
        values = self.values

        def add(amount: int = 1) -> None:
            values[labels] += amount

        def observe(_seconds: float) -> None:
            values[labels] += 1

        return SimpleNamespace(inc=add, dec=lambda amount=1: add(-amount), observe=observe)


def _metered_app() -> FastAPI:
    metered = FastAPI()
    metered.add_middleware(PrometheusMiddleware)

    @metered.get("/items/{item_id}")
    async def _item(item_id: int) -> dict[str, int]:
        if item_id < 0:
            raise RuntimeError("boom")
        return {"id": item_id}

    return metered


METERED_APP = _metered_app()
METERED_PATHS = {"/items/{item_id}", "/_unknown"}
request_paths = st.one_of(
    st.integers(-3, 50).map(lambda number: f"/items/{number}"),
    st.text(alphabet=ALNUM, min_size=1, max_size=8).map(lambda word: f"/items/{word}"),
    st.text(alphabet=ALNUM + "/", min_size=1, max_size=12).map(lambda tail: f"/x{tail}"),
)


async def _measure(paths: list[str]) -> SimpleNamespace:
    fake = SimpleNamespace(
        HTTP_REQUESTS_IN_FLIGHT=_FakeMetric(),
        HTTP_REQUEST_DURATION=_FakeMetric(),
        HTTP_REQUESTS_TOTAL=_FakeMetric(),
    )
    with mock.patch.object(metrics_mw, "metrics", fake):
        async with _client(METERED_APP) as client:
            for path in paths:
                await client.get(path)
    return fake


# invariant [TESTED]: for any sequence of requests (served, rejected, unknown, crashing) every
# request is counted exactly once, the in-flight gauge returns to zero, and the path label is a
# route template or "/_unknown", never text chosen by the client
@given(paths=st.lists(request_paths, max_size=8))
@settings(max_examples=40)
async def test_http_metrics_count_each_request_once_under_a_bounded_label(paths: list[str]) -> None:
    measured = await _measure(paths)
    totals = measured.HTTP_REQUESTS_TOTAL.values
    assert sum(totals.values()) == len(paths)
    assert sum(measured.HTTP_REQUEST_DURATION.values.values()) == len(paths)
    assert set(measured.HTTP_REQUESTS_IN_FLIGHT.values.values()) <= {0}
    assert {path for _method, path, _status in totals} <= METERED_PATHS


# invariant [COUNTEREXAMPLE; latent, only with METRICS__ENABLED (off by default)]: a request is
# counted under the route that served it
@counterexample("a request that raises is counted under path '/_unknown', not its route")
async def test_a_crashing_request_is_counted_under_its_route() -> None:
    measured = await _measure(["/items/-1"])
    counted = dict(measured.HTTP_REQUESTS_TOTAL.values)
    premise(list(counted.values()) == [1], "the crashing request is counted exactly once")
    assert counted == {("GET", "/items/{item_id}", "500"): 1}
