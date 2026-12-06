"""Invariants that tie two descriptions of the same fact together.

The backend states several facts twice: settings live in ``core/config.py`` and in
``env.example``; endpoints live in the routers and in ``docs/project/api``; columns live in the
ORM models and in ``docs/project/data``; the frontend and the e2e suite call paths the backend
must serve. Each test enumerates one side completely (derived from the source, never hand-listed)
and checks it against the other, so a complete pass is a proof for the current tree.
"""

import re
from pathlib import Path

import pytest
from hypothesis import HealthCheck, assume, example, given, settings
from hypothesis import strategies as st
from pydantic import AliasChoices, BaseModel

from application import dto
from application.dto import DB_INT_MAX, DB_INT_MIN, RequestDTO
from core.config import Settings
from infrastructure.models import Base
from infrastructure.security.password import PwdlibPasswordHasher
from main import app

BACKEND = Path(__file__).resolve().parents[1]
REPO = BACKEND.parent
SECRET = "unit-test-only-secret-key-0123456789abcdef"
HTTP_METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE"}


def _shape(path: str) -> str:
    """``/files/{id}`` and ``/files/{file_id}`` are the same endpoint."""
    return re.sub(r"\{[^}]+\}|\$\{[^}]+\}", "{}", path)


def _operations() -> set[tuple[str, str]]:
    paths = app.openapi()["paths"]
    return {
        (method.upper(), _shape(path))
        for path, operations in paths.items()
        for method in operations
        if method.upper() in HTTP_METHODS
    }


def _settings_groups(model: type[BaseModel] = Settings, prefix: str = "") -> list[str]:
    """Env prefix of every settings group, groups inside groups included (GRPC, GRPC__TLS)."""
    found = []
    for name, field in model.model_fields.items():
        if isinstance(field.annotation, type) and issubclass(field.annotation, BaseModel):
            path = f"{prefix}{name.upper()}"
            found += [path, *_settings_groups(field.annotation, f"{path}__")]
    return found


def _load_settings(tmp_path: Path, env_text: str) -> Settings:
    env_file = tmp_path / ".env"
    env_file.write_text(env_text, encoding="utf-8")
    return Settings(_env_file=str(env_file))


def _env_example() -> str:
    text = (BACKEND / "env.example").read_text(encoding="utf-8")
    return text.replace("SECRET_KEY=\n", f"SECRET_KEY={SECRET}\n")


# invariant [TESTED; one artifact, checked as shipped]: env.example, copied to .env with a real
# SECRET_KEY, boots Settings
def test_env_example_is_accepted_as_is(tmp_path: Path) -> None:
    _load_settings(tmp_path, _env_example())


# invariant [PROVED-EXHAUSTIVE]: every commented-out key in env.example is a real setting, so
# uncommenting any one line never turns a working .env into a startup failure
def test_every_commented_env_example_key_is_accepted_when_enabled(tmp_path: Path) -> None:
    lines = _env_example().splitlines()
    commented = [i for i, line in enumerate(lines) if re.match(r"^#\s*[A-Z][A-Z0-9_]*=", line)]
    assert commented, "env.example no longer has commented-out keys; this test checks nothing"

    rejected = []
    for index in commented:
        enabled = lines.copy()
        enabled[index] = re.sub(r"^#\s*", "", enabled[index])
        try:
            _load_settings(tmp_path, "\n".join(enabled) + "\n")
        except ValueError as exc:
            rejected.append((lines[index], str(exc).splitlines()[0]))
    assert rejected == []


def _accepted_top_level_names() -> set[str]:
    names = set()
    for name, field in Settings.model_fields.items():
        names.add(name.upper())
        alias = field.validation_alias
        choices = alias.choices if isinstance(alias, AliasChoices) else [alias]
        names.update(choice.upper() for choice in choices if isinstance(choice, str))
    return names


# invariant [TESTED]: a top-level key that is not a setting fails at startup, whatever its name.
# tmp_path is only a scratch directory; every example overwrites the same .env.
@settings(max_examples=40, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(name=st.from_regex(r"[A-Z][A-Z0-9]{2,10}(_[A-Z0-9]{1,8}){0,2}", fullmatch=True))
def test_unknown_top_level_key_fails_fast(tmp_path: Path, name: str) -> None:
    assume(name not in _accepted_top_level_names())
    with pytest.raises(ValueError, match=name.lower()):
        _load_settings(tmp_path, f"SECRET_KEY={SECRET}\n{name}=1\n")


# invariant [TESTED; every group Settings declares, groups inside groups included, one unknown
# key each, set in .env and set in the process environment]: a key that is not a field of its
# group fails at startup and the error names it, as the comment on model_config promises for
# .env ("fail fast for unknown keys"). A misspelt DATABASE__POOL_SIZEE=5 used to be dropped
# silently, leaving the default in force.
@pytest.mark.parametrize("source", ["dotenv", "environ"])
def test_unknown_nested_key_fails_fast_in_every_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    groups = _settings_groups()
    assert "GRPC__TLS" in groups and len(groups) >= 13

    for group in groups:
        key = f"{group}__NOT_A_FIELD"
        with monkeypatch.context() as environment:
            env_text = f"SECRET_KEY={SECRET}\n"
            if source == "dotenv":
                env_text += f"{key}=1\n"
            else:
                environment.setenv(key, "1")
            with pytest.raises(ValueError, match=re.escape(key.lower().replace("__", "."))):
                _load_settings(tmp_path, env_text)


def _documented_endpoints() -> set[tuple[str, str]]:
    documented = set()
    for doc in sorted((REPO / "docs/project/api").glob("*.md")):
        for line in doc.read_text(encoding="utf-8").splitlines():
            match = re.match(
                r"^\|\s*(GET|POST|PUT|PATCH|DELETE)\s*\|\s*`([^`]+)`", line
            ) or re.match(r"^#+\s*(GET|POST|PUT|PATCH|DELETE)\s+(/[^\s（]+)", line)
            if not match:
                continue
            path = match.group(2).split("?")[0]
            if not path.startswith("/api/v1"):
                path = "/api/v1" + path
            documented.add((match.group(1), _shape(path)))
    return documented


# invariant [PROVED-EXHAUSTIVE]: every endpoint the API docs promise is served by the app
@pytest.mark.skipif(not (REPO / "docs/project/api").is_dir(), reason="docs not present")
def test_every_documented_endpoint_exists() -> None:
    documented = _documented_endpoints()
    assert len(documented) > 20, "endpoint tables in docs/project/api were not parsed"
    assert documented - _operations() == set()


# invariant [PROVED-EXHAUSTIVE]: every resource the app serves under /api/v1 is named in the docs
@pytest.mark.skipif(not (REPO / "docs/project/api").is_dir(), reason="docs not present")
def test_every_served_resource_is_mentioned_in_the_api_docs() -> None:
    docs = "\n".join(
        doc.read_text(encoding="utf-8") for doc in (REPO / "docs/project/api").glob("*.md")
    )
    resources = {
        "/".join(path.split("/")[:4]) for _, path in _operations() if path.startswith("/api/v1/")
    }
    assert resources
    # auth.md writes its paths relative to the /api/v1 prefix it names in its title
    undocumented = sorted(
        resource
        for resource in resources
        if resource not in docs and resource.removeprefix("/api/v1") + "/" not in docs
    )
    assert undocumented == []


def _documented_columns() -> dict[str, set[str]]:
    tables = Base.metadata.tables
    documented: dict[str, set[str]] = {}
    for doc in sorted((REPO / "docs/project/data").glob("*.md")):
        current = None
        title_table = None
        for line in doc.read_text(encoding="utf-8").splitlines():
            heading = re.match(r"^(#{1,3})\s+`?([a-z_]+)`?", line)
            if heading and heading.group(2) in tables:
                current = heading.group(2)
                if heading.group(1) == "#":
                    title_table = current
                continue
            if re.match(r"^##\s+列", line):
                current = title_table
                continue
            if line.startswith("#"):
                current = None
                continue
            row = re.match(r"^\|([^|]+)\|", line)
            if not (row and current):
                continue
            names = [name.strip(" `") for name in row.group(1).split("/")]
            if all(re.fullmatch(r"[a-z][a-z0-9_]*", name) for name in names):
                documented.setdefault(current, set()).update(names)
    return documented


# invariant [PROVED-EXHAUSTIVE]: for every table that has a column table in docs/project/data,
# the documented columns are exactly the ORM's columns
@pytest.mark.skipif(not (REPO / "docs/project/data").is_dir(), reason="docs not present")
def test_documented_columns_match_the_orm() -> None:
    documented = _documented_columns()
    assert len(documented) >= 3, "column tables in docs/project/data were not parsed"

    drift = {
        table: {
            "only in docs": sorted(columns - set(Base.metadata.tables[table].columns.keys())),
            "only in ORM": sorted(set(Base.metadata.tables[table].columns.keys()) - columns),
        }
        for table, columns in documented.items()
        if columns != set(Base.metadata.tables[table].columns.keys())
    }
    assert drift == {}


def _calls_in(root: Path, patterns: list[str], suffixes: tuple[str, ...]) -> set[tuple[str, str]]:
    calls = set()
    for source in root.rglob("*"):
        if source.suffix not in suffixes or ".test." in source.name:
            continue
        text = source.read_text(encoding="utf-8")
        for pattern in patterns:
            for method, path in re.findall(pattern, text):
                full = path if path.startswith("/api/v1") else "/api/v1" + path
                calls.add((method.upper(), _shape(full)))
    return calls


# invariant [PROVED-EXHAUSTIVE]: every request the frontend sends has an endpoint to receive it
@pytest.mark.skipif(not (REPO / "frontend/src").is_dir(), reason="frontend not present")
def test_every_frontend_api_call_hits_a_real_endpoint() -> None:
    calls = _calls_in(
        REPO / "frontend/src",
        [
            r"apiClient\.(get|post|put|patch|delete)(?:<[^(]*>)?\(\s*['`](/[^'`]*)['`]",
            r"()fetch\(\s*`\$\{baseURL\}(/[^`]*)`",
        ],
        (".ts", ".tsx"),
    )
    # the bare fetch is the token refresh, which is a POST
    calls = {(method or "POST", path) for method, path in calls}
    assert len(calls) >= 5, "frontend API calls were not found; the pattern needs updating"
    assert calls - _operations() == set()


# invariant [PROVED-EXHAUSTIVE]: every backend path the e2e suite calls exists
@pytest.mark.skipif(not (REPO / "AutoTest").is_dir(), reason="AutoTest not present")
def test_every_autotest_api_path_is_a_real_endpoint() -> None:
    served = {path for _, path in _operations()}
    called: set[str] = set()
    for source in (REPO / "AutoTest").rglob("*.ts"):
        if "node_modules" in source.parts or ".test." in source.name:
            continue
        code = re.sub(r"/\*.*?\*/|//[^\n]*", "", source.read_text(encoding="utf-8"), flags=re.S)
        called.update(_shape(path) for path in re.findall(r"['`](/api/v1/[^'`?]*)['`]", code))
    assert called, "AutoTest no longer calls the API by literal path; this test checks nothing"
    assert called - served == set()


# ---------------------------------------------------------------------------
# What a route accepts is what the database can hold
# ---------------------------------------------------------------------------


def _api_operations() -> list[tuple[str, dict]]:
    return [
        (f"{method.upper()} {path}", operation)
        for path, operations in app.openapi()["paths"].items()
        for method, operation in operations.items()
        if method.upper() in HTTP_METHODS
    ]


# invariant [PROVED-STATIC; every integer parameter of every route, read off the OpenAPI
# document FastAPI enforces]: no integer a route accepts in its path or query string is outside
# what an INTEGER column holds on PostgreSQL, in either direction (ids and counts are INTEGER
# there; a value beyond it fails inside the driver as a 500 instead of being refused).
def test_every_integer_route_parameter_is_bounded_by_the_database_range() -> None:
    bounds = {
        f"{call} {parameter['in']} {parameter['name']}": (
            option.get("minimum"),
            option.get("maximum"),
        )
        for call, operation in _api_operations()
        for parameter in operation.get("parameters", [])
        for option in parameter["schema"].get("anyOf", [parameter["schema"]])
        if option.get("type") == "integer"
    }
    assert len(bounds) >= 30
    unbounded = {
        name: (low, high)
        for name, (low, high) in bounds.items()
        if low is None or high is None or low < DB_INT_MIN or high > DB_INT_MAX
    }
    assert unbounded == {}


# Bodies none of whose fields is stored: a download file name that only goes into a signed URL,
# and credentials that are exchanged or verified. They keep today's behaviour.
_NOTHING_STORED = {
    "FileAccessURLRequestDTO",
    "GoogleLoginRequestDTO",
    "OAuthLoginRequestDTO",
    "RefreshRequestDTO",
}


# invariant [PROVED-STATIC; every route of the app with a JSON body]: text that cannot be
# stored (half an emoji anywhere in a field, a NUL in a string field) never gets past
# validation of a body that is written to the database.
# Mechanism: RequestDTO's validator runs on every field of its subclasses; this asserts every
# body model is a RequestDTO unless it is listed above as storing nothing.
def test_every_stored_request_body_goes_through_the_request_base() -> None:
    names = {
        operation["requestBody"]["content"]["application/json"]["schema"]["$ref"].rsplit("/", 1)[1]
        for _, operation in _api_operations()
        if "application/json" in operation.get("requestBody", {}).get("content", {})
    }
    assert len(names) >= 12
    unchecked = {name for name in names if not issubclass(getattr(dto, name), RequestDTO)}
    assert unchecked == _NOTHING_STORED


# invariant [TESTED]: a password is never looked into: whatever characters it holds (a NUL
# included, which every stored text field refuses), both auth bodies accept it and the real
# hasher verifies it. So no account is locked out by the text check above.
@settings(max_examples=5, deadline=None)
@given(password=st.text(alphabet=st.characters(codec="utf-8"), min_size=8, max_size=40))
@example(password="pass\x00word-123")
async def test_a_password_may_hold_any_character(password: str) -> None:
    registered = dto.RegisterRequestDTO(
        username="someone", email="s@example.com", password=password
    )
    presented = dto.LoginRequestDTO(username="someone", password=password)
    hasher = PwdlibPasswordHasher()

    assert await hasher.verify(presented.password, await hasher.hash(registered.password))
