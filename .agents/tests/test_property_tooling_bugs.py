"""Property tests for bugs fixed in the .agents tooling (eval harness, plan lint) and in the
repository plumbing (docker-compose, the Docker build context).

Each test names the fix commit (`# bug <sha>: …`), states the general law the bug broke and
quantifies over inputs. Every property was checked against a scratch copy with the bug put back.

Run with the backend virtualenv (the only place hypothesis is installed):
    backend/.venv/bin/python -m pytest .agents/tests -q -p no:cacheprovider
"""

from __future__ import annotations

import ast
import configparser
import json
import os
import posixpath
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

try:
    import pytest
    from hypothesis import assume, given, settings
    from hypothesis import strategies as st
except ImportError as exc:  # plain `python3 -m unittest` without the backend virtualenv
    raise unittest.SkipTest(f"property tests need pytest + hypothesis: {exc}") from exc

from test_workflow_tools import PLAN_FIXTURE, ROOT, load_module

PROPERTY = settings(derandomize=True, deadline=None, database=None, max_examples=100)

PLAN_LINT = load_module("plan_lint", ROOT / ".agents/skills/_shared/scripts/plan_lint.py")
VJ_EVAL = load_module("vj_eval", ROOT / ".agents/evals/vj-workflow/scripts/vj_eval.py")


def lint_errors(text: str) -> list[str]:
    report = PLAN_LINT.Report()
    PLAN_LINT.lint(PLAN_LINT.parse_plan(text), ROOT, False, report)
    return list(report.errors)


# ── vj_eval: output of a timed-out runner ─────────────────────────────────


def _is_json_non_object(line: str) -> bool:
    try:
        return not isinstance(json.loads(line), dict)
    except json.JSONDecodeError:
        return False


# bug 8125dd6: a timed-out agent run copied TimeoutExpired.stdout / .stderr straight into the
# result; those are bytes even with text=True, so everything downstream that expects str broke.
# Law: whatever a runner left on its pipes (nothing, text, or arbitrary bytes, valid UTF-8 or not),
# the harness sees text — and that text survives the final-message parser of both runners.
@PROPERTY
@given(
    raw=st.one_of(st.none(), st.text(), st.binary()), runner=st.sampled_from(["claude", "codex"])
)
def test_timeout_output_is_always_text(raw: bytes | str | None, runner: str) -> None:
    text = VJ_EVAL.as_text(raw)
    assert isinstance(text, str)
    if raw is None:
        assert text == ""
    elif isinstance(raw, str):
        assert text == raw
    else:
        assert text == raw.decode("utf-8", errors="replace")
    # A codex output line that is a bare JSON scalar crashes the parser for an unrelated reason
    # (counterexample recorded in test_property_tooling_invariants.py); keep that out of this law.
    assume(runner != "codex" or not any(_is_json_non_object(line) for line in text.splitlines()))
    final, _payload = VJ_EVAL.extract_final_message(runner, text)
    assert isinstance(final, str)


# bug 8125dd6 (same fix, the lossless half): partial output that is valid UTF-8 is not mangled.
@PROPERTY
@given(text=st.text())
def test_timeout_output_bytes_round_trip(text: str) -> None:
    assert VJ_EVAL.as_text(text.encode("utf-8")) == text


# ── vj_eval: trial worktrees ──────────────────────────────────────────────


def _git(cwd: Path, *args: str) -> str:
    identity = [
        "-c",
        "user.name=prop",
        "-c",
        "user.email=prop@example.com",
        "-c",
        "commit.gpgsign=false",
    ]
    out = subprocess.run(
        ["git", *identity, *args], cwd=cwd, check=True, capture_output=True, text=True
    )
    return out.stdout.strip()


def _registered(repo: Path, destination: Path) -> bool:
    listed = _git(repo, "worktree", "list", "--porcelain").splitlines()
    return f"worktree {destination.resolve()}" in listed


# bug 8125dd6: trial worktrees live in the system temp dir; once the OS cleaned one up, git still
# had it registered and `git worktree add` at the same path exited 128, failing every later trial.
# Law: prepare_worktree succeeds from every prior state of the destination and always leaves a
# registered worktree at HEAD carrying the candidate files.
# Evidence: TESTED; exhaustive for the four prior states {registered, not registered} ×
# {directory present, directory gone} (a model of the destination chosen here, not read from the
# code), driving the real git in a throw-away repository.
@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
@pytest.mark.parametrize("registered", [False, True])
@pytest.mark.parametrize("directory_present", [False, True])
def test_prepare_worktree_succeeds_from_every_prior_state(
    registered: bool, directory_present: bool
) -> None:
    # A git hook exports GIT_DIR / GIT_WORK_TREE; never let them point this test at the real repo.
    clean_env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    with tempfile.TemporaryDirectory() as raw, mock.patch.dict(os.environ, clean_env, clear=True):
        base = Path(raw).resolve()
        repo, destination = base / "repo", base / "trials" / "case-1" / "worktree"
        repo.mkdir()
        _git(repo, "init", "-q")
        (repo / "tracked.txt").write_text("committed\n", encoding="utf-8")
        _git(repo, "add", "tracked.txt")
        _git(repo, "commit", "-q", "-m", "init")
        (repo / "candidate.txt").write_text("uncommitted candidate change\n", encoding="utf-8")

        if registered:
            destination.parent.mkdir(parents=True)
            _git(repo, "worktree", "add", "--detach", str(destination), "HEAD")
            if not directory_present:
                shutil.rmtree(destination)  # what the OS temp cleaner does: git is not told
        elif directory_present:
            destination.mkdir(parents=True)
            (destination / "stale.txt").write_text("left by an earlier run\n", encoding="utf-8")
        assert _registered(repo, destination) == registered
        assert destination.exists() == directory_present

        VJ_EVAL.prepare_worktree(repo, destination, variant="candidate", baseline_root=None)

        assert _registered(repo, destination)
        assert _git(destination, "rev-parse", "HEAD") == _git(repo, "rev-parse", "HEAD")
        assert (destination / "tracked.txt").read_text(encoding="utf-8") == "committed\n"
        assert (destination / "candidate.txt").is_file(), "candidate overlay missing"
        assert not (destination / "stale.txt").exists()


# ── plan_lint: placeholder scan (L10) ─────────────────────────────────────

PLAIN = st.text(alphabet=st.sampled_from(list("abcXYZ019 /_-.:=，。路径")), max_size=12)
BRACED = st.one_of(
    st.text(alphabet=st.sampled_from(list("abcXYZ019 /_-.:=名字")), min_size=1, max_size=40).map(
        lambda inner: "{" + inner + "}"
    ),
    st.just("YYYY-MM-DD"),
)


# bug 2bbba85: the leftover-placeholder check (L10) stripped fenced code blocks but not inline code,
# so real content such as the endpoint `DELETE /files/{id}` was reported as a template placeholder.
# Law: text inside an inline code span or a fenced block never triggers L10, whatever braces it
# holds — and the very same token in prose still does.
@PROPERTY
@given(before=PLAIN, token=BRACED, after=PLAIN, fenced=st.booleans())
def test_braces_inside_code_are_never_placeholders(
    before: str, token: str, after: str, fenced: bool
) -> None:
    code = f"{before}{token}{after}"
    quoted = f"\n```\n{code}\n```\n" if fenced else f"调 `{code}` 删除。"
    in_code = PLAN_FIXTURE.replace("卡片确认后才写入记录。", quoted)
    assert in_code != PLAN_FIXTURE
    assert lint_errors(in_code) == []

    in_prose = PLAN_FIXTURE.replace("卡片确认后才写入记录。", f"调 {token} 删除。")
    assert any(error.startswith("[L10]") and token in error for error in lint_errors(in_prose))


# ── plan_lint: table rows ─────────────────────────────────────────────────

CELL_FRAGMENT = st.one_of(
    st.text(alphabet=st.sampled_from(list("abc XYZ019/_-.，。")), min_size=1, max_size=8),
    st.text(alphabet=st.sampled_from(list("ab|/_ ")), min_size=1, max_size=8).map(
        lambda s: f"`{s}`"
    ),
    st.just("\\|"),
)
CELL = st.lists(CELL_FRAGMENT, min_size=1, max_size=4).map("".join)


# bug 8c985c2: table rows were split on every `|`, so a pipe inside a code span
# (`docs/project/api|data|ui/`) or an escaped pipe (\|) shifted every later column and the row was
# misread (wrong column count, wrong "怎么查" / "挡哪一步" cell).
# Law: a GFM row splits into exactly the cells it was written with; a pipe that is inside a code
# span or escaped never starts a new cell. Checked on the splitter and through the decision table.
@PROPERTY
@given(cells=st.lists(CELL, min_size=1, max_size=7), outer_pipes=st.booleans())
def test_table_row_splits_into_the_written_cells(cells: list[str], outer_pipes: bool) -> None:
    row = " | ".join(cells)
    # Without outer pipes a blank first / last cell or an edge pipe cannot be written unambiguously.
    edge_needs_pipes = (
        not cells[0].strip()
        or not cells[-1].strip()
        or cells[0].startswith("`|")
        or cells[-1].endswith("|")
    )
    if outer_pipes or edge_needs_pipes:
        row = f"| {row} |"
    assert PLAN_LINT.split_markdown_table_row(row) == [cell.strip() for cell in cells]


@PROPERTY
@given(options=CELL, question=CELL)
def test_pipes_in_code_spans_do_not_shift_decision_columns(options: str, question: str) -> None:
    row = f"| D1 | 待证据 | {question} | 白做 | {options} | — | 第 2 步 |"
    text = PLAN_FIXTURE.replace(
        "| D1 | 待证据 | AI 能不能听懂口语 | 白做 | 先测；不测则可能返工 | — | 第 2 步 |", row
    )
    assert text != PLAN_FIXTURE
    plan = PLAN_LINT.parse_plan(text)
    assert [len(cells) for cells in plan.decisions] == [7]
    assert plan.decisions[0][5:] == ["—", "第 2 步"]
    assert [error for error in lint_errors(text) if error.startswith("[L3]")] == []


# ── docker-compose: the signing key ───────────────────────────────────────

SECRET_NAME = re.compile(r"SECRET|PRIVATE_KEY|SIGNING")
REQUIRED_FROM_THE_ENVIRONMENT = re.compile(r"\$\{(\w+):\?[^}]*\}")


# bug 64d2289: docker-compose gave the API and gRPC services
# `SECRET_KEY: ${SECRET_KEY:-your-secret-key-here}`, so a deployment that forgot the variable ran
# with a JWT signing key anyone can read in the repository.
# Law: no compose service can start with a signing secret that comes from the file. Every service
# built from the backend sets SECRET_KEY, and every secret-named entry of every service is exactly
# `${NAME:?message}` — compose aborts when NAME is unset or empty; a literal value or a
# `${NAME:-default}` / `${NAME-default}` fallback is rejected.
# Evidence: PROVED-STATIC — all services and all their environment entries are enumerated.
def test_compose_never_supplies_a_default_signing_secret() -> None:
    yaml = pytest.importorskip("yaml")
    services = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))["services"]
    backend_services = 0
    for name, service in services.items():
        environment = service.get("environment") or {}
        if isinstance(environment, list):  # the `- KEY=value` form
            environment = dict(entry.partition("=")[::2] for entry in environment)
        build = service.get("build") or {}
        context = build if isinstance(build, str) else build.get("context", "")
        if Path(context).name == "backend":
            backend_services += 1
            assert (
                "SECRET_KEY" in environment
            ), f"service {name} runs the backend without SECRET_KEY"
        for key, value in environment.items():
            if not SECRET_NAME.search(key):
                continue
            required = REQUIRED_FROM_THE_ENVIRONMENT.fullmatch(str(value))
            assert required, f"service {name}: {key} has a value or fallback in the file: {value!r}"
            assert (
                required.group(1) == key
            ), f"service {name}: {key} is read from {required.group(1)}"
    assert backend_services >= 1


# ── docker build context ──────────────────────────────────────────────────

Rules = list[tuple[re.Pattern[str], bool]]


def dockerignore_rules(text: str) -> Rules:
    """One (regex, excludes) per pattern line, in file order.

    Docker's rules, not git's: a pattern is anchored at the context root, `*` and `?` stay inside
    one path segment, `**` crosses segments, and `!` re-includes.
    """
    rules: Rules = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        tokens = re.findall(r"\*\*/?|\*|\?|\[[^\]]*\]|.", line.lstrip("!").strip().strip("/"))
        regex = ""
        for index, token in enumerate(tokens):
            if token.startswith("**"):
                regex += ".*" if index == len(tokens) - 1 else "(?:.*/)?"
            elif token == "*":
                regex += "[^/]*"
            elif token == "?":
                regex += "[^/]"
            elif token.startswith("["):
                regex += token
            else:
                regex += re.escape(token)
        rules.append((re.compile(regex), not line.startswith("!")))
    return rules


def excluded_from_context(rules: Rules, path: str) -> bool:
    """The last rule that matches the path or one of its parent directories decides."""
    parts = path.strip("/").split("/")
    prefixes = ["/".join(parts[:count]) for count in range(1, len(parts) + 1)]
    excluded = False
    for regex, excludes in rules:
        if any(regex.fullmatch(prefix) for prefix in prefixes):
            excluded = excludes
    return excluded


# invariant [TESTED; the 13 cases below, taken from the examples in Docker's .dockerignore
# reference]: the matcher the two tests after this one rely on follows Docker's rules. It was not
# compared against a Docker daemon (nothing here starts Docker).
def test_dockerignore_matcher_follows_the_documented_examples() -> None:
    rules = dockerignore_rules(
        "# comment\n*/temp*\n*/*/temp*\ntemp?\n**/*.go\n*.md\n!README.md\ndocs/\n"
    )
    documented = {
        "somedir/temporary.txt": True,  # */temp*
        "somedir/temp": True,
        "somedir/subdir/temporary.txt": True,  # */*/temp*
        "tempa": True,  # temp?
        "tempb": True,
        "temp": False,
        "main.go": True,  # **/*.go
        "a/b/main.go": True,
        "notes.md": True,  # *.md, at the context root only
        "sub/notes.md": False,
        "README.md": False,  # !README.md
        "docs/guide/a.txt": True,  # a directory pattern covers everything below it
        "srcdocs/a.txt": False,
    }
    assert {path: excluded_from_context(rules, path) for path in documented} == documented


PYTHON_ENTRY = re.compile(r"uvicorn\W+(\w+):|python[\d.]*\W+([\w./-]+\.py)")


def python_entry_points(command: str) -> set[str]:
    """`uvicorn main:app` -> main.py, `python grpc_main.py` -> grpc_main.py."""
    return {
        f"{module}.py" if module else script for module, script in PYTHON_ENTRY.findall(command)
    }


def compose_builds() -> list[tuple[str, Path, Path, dict[str, Any]]]:
    """(service, build context, Dockerfile, service definition) for every service compose builds."""
    yaml = pytest.importorskip("yaml")
    services = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))["services"]
    builds = []
    for name, service in services.items():
        build = service.get("build")
        if not build:
            continue
        build = {"context": build} if isinstance(build, str) else build
        context = (ROOT / build["context"]).resolve()
        builds.append((name, context, context / build.get("dockerfile", "Dockerfile"), service))
    return builds


def context_rules(context: Path, dockerfile: Path) -> Rules:
    """The ignore file Docker applies: `<Dockerfile>.dockerignore` if present, else the context's."""
    for candidate in (
        dockerfile.with_name(f"{dockerfile.name}.dockerignore"),
        context / ".dockerignore",
    ):
        if candidate.is_file():
            return dockerignore_rules(candidate.read_text(encoding="utf-8"))
    return []


def command_text(value: object) -> str:
    return " ".join(map(str, value)) if isinstance(value, list) else str(value or "")


def import_closure(context: Path, entry_points: set[str]) -> tuple[set[str], set[str]]:
    """(first-party files reachable from the entry points through static imports,
    top-level names of the imports that resolve to no first-party file)."""

    def module_files(dotted: str) -> list[str]:
        """Files behind `a.b.c`: the module file and each package __init__ on the way. A directory
        without __init__.py is a namespace package (application/, core/, domain/ are)."""
        files, parts = [], dotted.split(".")
        for count in range(1, len(parts) + 1):
            base = "/".join(parts[:count])
            if (context / f"{base}.py").is_file():
                files.append(f"{base}.py")
                break
            if not (context / base).is_dir():
                break
            if (context / base / "__init__.py").is_file():
                files.append(f"{base}/__init__.py")
        return files

    seen: set[str] = set()
    foreign: set[str] = set()
    queue = sorted(entry_points)
    while queue:
        current = queue.pop()
        if current in seen:
            continue
        seen.add(current)
        package = current.split("/")[:-1]
        for node in ast.walk(ast.parse((context / current).read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                anchor = package[: len(package) - (node.level - 1)] if node.level else []
                base = ".".join([*anchor, *([node.module] if node.module else [])])
                names = [base, *(f"{base}.{alias.name}" for alias in node.names)]
            else:
                continue
            for name in names:
                files = module_files(name)
                queue.extend(files)
                if not files:
                    foreign.add(name.split(".")[0])
    return seen, foreign


# bug 71ddb68: backend/.dockerignore listed pyproject.toml — a source of `COPY pyproject.toml
# uv.lock ./`, so the image could not be built — and alembic.ini / alembic/script.py.mako, which the
# application's migrations need inside the image.
# Law: nothing an image is built from or starts with is filtered out of its build context. For
# every Dockerfile a compose service builds, under the ignore file Docker applies to it, none of
# these is excluded: (1) each explicit COPY / ADD source; (2) the Python entry point of each CMD /
# ENTRYPOINT and of each compose command; (3) every first-party module those entry points import,
# transitively (import graph read with ast); (4) when that code imports Alembic: alembic.ini and,
# under its script_location, env.py, script.py.mako and every revision.
def test_dockerignore_keeps_what_the_image_is_built_from_and_starts_with() -> None:
    builds = compose_builds()
    assert builds
    for context, dockerfile in sorted({(c, d) for _, c, d, _ in builds}):
        rules = context_rules(context, dockerfile)
        lines = dockerfile.read_text(encoding="utf-8").splitlines()
        needed: dict[str, str] = {}
        for line in lines:
            if not re.match(r"(?:COPY|ADD)\s", line) or "--from=" in line:
                continue
            *sources, _destination = (t for t in line.split()[1:] if not t.startswith("--"))
            for source in sources:
                if source.strip("./") and "://" not in source:
                    needed[posixpath.normpath(source)] = f"source of `{line.strip()}`"
        entry_points = python_entry_points(
            " ".join(line for line in lines if re.match(r"(?:CMD|ENTRYPOINT)\s", line))
        )
        for _service, service_context, _dockerfile, service in builds:
            if service_context == context:
                entry_points |= python_entry_points(command_text(service.get("command")))
        assert entry_points, f"{dockerfile}: no Python entry point found"
        modules, foreign = import_closure(context, entry_points)
        assert len(modules) > len(entry_points), "the import graph was not followed"
        needed.update(dict.fromkeys(modules, "imported from an entry point"))
        if "alembic" in foreign and (context / "alembic.ini").is_file():
            ini = configparser.ConfigParser(defaults={"here": "."})
            ini.read(context / "alembic.ini", encoding="utf-8")
            location = posixpath.normpath(ini["alembic"]["script_location"])
            revisions = (context / location / "versions").glob("*.py")
            for path in (
                "alembic.ini",
                f"{location}/env.py",
                f"{location}/script.py.mako",
                *(revision.relative_to(context).as_posix() for revision in revisions),
            ):
                needed[path] = "needed by the Alembic migrations the application runs"
        dropped = {path: why for path, why in needed.items() if excluded_from_context(rules, path)}
        assert dropped == {}, f"{dockerfile.relative_to(ROOT)}: .dockerignore drops {dropped}"


# invariant [COUNTEREXAMPLE; latent, the compose file bind-mounts ./backend over /app]: the same law
# for the scripts a compose command runs — each is inside the image its service builds. The grpc
# service starts with `bash scripts/gen_protos.sh && python grpc_main.py`, and backend/.dockerignore
# keeps `scripts/` out of the image ("unless needed for container"), so that image only starts
# while the development bind mount puts the host tree over it.
@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="counterexample: the grpc command runs scripts/gen_protos.sh, which .dockerignore keeps out of the image",
)
def test_every_script_a_compose_command_runs_is_in_the_image() -> None:
    missing = []
    for name, context, dockerfile, service in compose_builds():
        rules = context_rules(context, dockerfile)
        for script in re.findall(r"[\w./-]+\.(?:sh|py)\b", command_text(service.get("command"))):
            if excluded_from_context(rules, script):
                missing.append(f"{name}: {script}")
    assert missing == []
