"""Reference integrity of the repository plumbing, enumerated from the files themselves.

Whatever CI, pre-commit, docker-compose, the npm scripts, the skills and the documents that
describe the current state point at must exist, and the copies of one fact kept in several tools
must agree. Each test reads the referencing file, extracts every reference and checks all of them,
so deleting or renaming a file that something still points at fails here.

The only hand-written lists are the three exception tables right below the imports.

Every test carries `# invariant [STATUS]: …`:
  PROVED-EXHAUSTIVE  every reference found in the enumerated files is checked
  PROVED-STATIC      a fact stated in several configuration files is compared across all of them
  COUNTEREXAMPLE     the invariant is false today; the test asserts it and is
                     xfail(strict=True, raises=AssertionError)

Run with the backend virtualenv (pytest + PyYAML):
    backend/.venv/bin/python -m pytest .agents/tests -q -p no:cacheprovider
"""

from __future__ import annotations

import ast
import configparser
import csv
import functools
import json
import os
import re
import shlex
import tempfile
import tomllib
import unittest
from pathlib import Path
from urllib.parse import unquote

try:
    import pytest
except ImportError as exc:  # plain `python3 -m unittest` without the backend virtualenv
    raise unittest.SkipTest(f"reference checks need pytest: {exc}") from exc

# The module is imported under an alias, not its TestCase classes: a TestCase bound in this
# namespace would be collected and run a second time from here.
import test_workflow_tools as workflow_tools
from test_workflow_tools import ROOT, load_module

yaml = pytest.importorskip("yaml")

BACKEND, FRONTEND, AUTOTEST = ROOT / "backend", ROOT / "frontend", ROOT / "AutoTest"
SKILLS = ROOT / ".agents/skills"

# Directory names that only exist after an install, a build or a test run (all git-ignored): a path
# through one of them is never required to exist, so the checks give the same answer on a fresh clone.
GENERATED_SEGMENTS = {".venv", "node_modules", "dist", "report", "__pycache__"}

# Paths the documents and scripts name on purpose although the base library does not contain them.
EXPECTED_ABSENT = {
    # local files, git-ignored
    "backend/.env",
    "frontend/.env",
    "AutoTest/config/environments.json",
    "config/environments.json",
    # written by a skill inside a product repository; the base library ships none of them
    "docs/product/requirements.md",
    "docs/project/DESIGN.md",
    "docs/project/architecture.md",
    "docs/project/data/overview.md",
    "docs/reference/research/designs/candidates",
    "docs/reference/research/designs/golden",
    # legacy single-file contracts, read only as a fallback when present
    "docs/project/api_spec.md",
    "docs/project/database_schema.md",
    # reserved or optional locations with nothing in them yet
    "backend/application/dtos",
    "core/api/entities",
    # examples in prose
    "docs/work/delivery/2026-11/09-feature-example/design.md",
    "modules/auth/register",
    "tests/test_x.py",
    # named as history ("曾在 …")
    ".claude/rules/doc-maintenance.md",
}


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def search(pattern: str, text: str, flags: int = 0) -> re.Match[str]:
    match = re.search(pattern, text, flags)
    assert match, f"{pattern!r} not found"
    return match


def must_exist(path: str) -> bool:
    """False for install / build / run outputs and for the documented exceptions."""
    return not GENERATED_SEGMENTS & set(path.split("/")) and path not in EXPECTED_ABSENT


@functools.cache
def ci() -> dict:
    return yaml.safe_load(read(ROOT / ".github/workflows/ci.yml"))


@functools.cache
def pre_commit_hooks() -> dict[str, dict]:
    """hook id -> hook settings plus the `repo` and `rev` it comes from."""
    config = yaml.safe_load(read(ROOT / ".pre-commit-config.yaml"))
    return {
        hook["id"]: {**hook, "repo": repo["repo"], "rev": str(repo.get("rev", ""))}
        for repo in config["repos"]
        for hook in repo["hooks"]
    }


@functools.cache
def pyproject() -> dict:
    return tomllib.loads(read(BACKEND / "pyproject.toml"))


def ci_steps() -> list[tuple[str, str, dict]]:
    """(job id, working directory, step) for every step of every job in the workflow."""
    steps = []
    for job_id, job in ci()["jobs"].items():
        default = job.get("defaults", {}).get("run", {}).get("working-directory", ".")
        for step in job.get("steps", []):
            steps.append((job_id, step.get("working-directory", default), step))
    return steps


def ci_commands() -> list[tuple[str, str, str]]:
    """(job id, working directory, one command line) for every line of every `run:` block."""
    return [
        (job_id, cwd, line.strip())
        for job_id, cwd, step in ci_steps()
        for line in str(step.get("run", "")).splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]


def distribution(requirement: str) -> str:
    return re.split(r"[\[<>=!~; ]", requirement, maxsplit=1)[0].lower().replace("_", "-")


def pinned(extras: set[str] | None) -> dict[str, str]:
    """distribution -> pinned version for `uv sync` with these extras (None means --all-extras)."""
    project = pyproject()["project"]
    optional = project.get("optional-dependencies", {})
    groups = optional.values() if extras is None else [optional[name] for name in sorted(extras)]
    requirements = [*project.get("dependencies", []), *(r for group in groups for r in group)]
    return {distribution(r): r.partition("==")[2] for r in requirements}


# console script -> the distribution that ships it, where the two names differ
SCRIPT_DISTRIBUTIONS = {"lint-imports": "import-linter"}


def provided_by(tool: str) -> str:
    return SCRIPT_DISTRIBUTIONS.get(tool, tool)


# ══ CI workflow ↔ repository ══════════════════════════════════════════════


# invariant [PROVED-EXHAUSTIVE]: every working directory and every dependency-cache lockfile named
# anywhere in .github/workflows/ci.yml exists.
def test_ci_working_directories_and_lockfiles_exist() -> None:
    steps = ci_steps()
    lockfiles = [
        s["with"]["cache-dependency-path"]
        for _, _, s in steps
        if "cache-dependency-path" in s.get("with", {})
    ]
    assert steps and lockfiles
    for job_id, cwd, _step in steps:
        assert (ROOT / cwd).is_dir(), f"job {job_id}: working-directory {cwd} does not exist"
    for lockfile in lockfiles:
        assert (ROOT / lockfile).is_file(), f"cache-dependency-path {lockfile} does not exist"


# invariant [PROVED-EXHAUSTIVE]: every `npm run <script>` / `pnpm <script>` in the workflow names a
# script defined in the package.json of the directory that step runs in.
def test_ci_runs_only_package_scripts_that_exist() -> None:
    pnpm_builtins = {"install", "exec", "dlx", "add", "run"}
    checked = []
    for job_id, cwd, line in ci_commands():
        for tool, name in re.findall(r"\b(npm run|pnpm run|pnpm)\s+([\w:.-]+)", line):
            if tool == "pnpm" and name in pnpm_builtins:
                continue
            scripts = json.loads(read(ROOT / cwd / "package.json"))["scripts"]
            assert (
                name in scripts
            ), f"job {job_id}: `{tool} {name}` — no such script in {cwd}/package.json"
            checked.append((cwd, name))
    assert {cwd for cwd, _ in checked} == {"frontend", "AutoTest"}, checked


# invariant [PROVED-EXHAUSTIVE]: every Python job installs what it then runs. For each job that runs
# in a directory with a pyproject.toml: each `--extra` it syncs is declared, each `uv run <tool>` is
# shipped by a distribution pinned in the dependencies that job installs, and each file argument
# (tests/…​.py, pyproject.toml) exists.
def test_ci_python_jobs_install_what_they_run() -> None:
    declared = pyproject()["project"]["optional-dependencies"]
    tools_seen = set()
    for job_id in ci()["jobs"]:
        lines = [(cwd, line) for job, cwd, line in ci_commands() if job == job_id]
        sync = [
            line
            for cwd, line in lines
            if "uv sync" in line and (ROOT / cwd / "pyproject.toml").is_file()
        ]
        if not sync:
            continue
        extras = (
            None if "--all-extras" in sync[0] else set(re.findall(r"--extra\s+([\w-]+)", sync[0]))
        )
        assert extras is None or extras <= set(
            declared
        ), f"job {job_id}: undeclared extra in `{sync[0]}`"
        installed = pinned(extras)
        for cwd, line in lines:
            for command in re.findall(r"\buv run (.+)", line):
                tool, *arguments = shlex.split(command)
                tools_seen.add(tool)
                assert (
                    provided_by(tool) in installed
                ), f"job {job_id}: `uv run {tool}` is not installed by `{sync[0]}`"
                for argument in arguments:
                    if re.fullmatch(r"[\w.-][\w./-]*\.(py|toml|cfg|ini)", argument):
                        assert (
                            ROOT / cwd / argument
                        ).is_file(), f"job {job_id}: {cwd}/{argument} does not exist"
    assert {"pytest", "lint-imports", "flake8", "bandit"} <= tools_seen, tools_seen


def generated_code_dirs() -> list[str]:
    """Backend directories CI deletes from its lint file list (the `sed -e '/^dir\\//d'` filters)."""
    script = "\n".join(line for _, _, line in ci_commands())
    deleted = re.findall(r"-e '/\^((?:\w+\\/)+)/d'", script)
    return sorted({expression.replace("\\/", "/").rstrip("/") for expression in deleted})


# invariant [PROVED-STATIC]: generated code is kept out of every linter in the same way. For each
# backend directory CI removes from its lint list (read from the workflow): the directory exists,
# and the pre-commit flake8 and mypy hooks, backend/.flake8, mypy's and bandit's pyproject sections
# and the duplication gate all exclude it too. The duplication gate scans directories that exist.
def test_generated_code_is_excluded_from_every_linter() -> None:
    generated = generated_code_dirs()
    assert generated, "no lint exclusions found in the workflow"
    hooks = pre_commit_hooks()
    flake8_hook, mypy_hook = " ".join(hooks["flake8"]["args"]), " ".join(hooks["mypy"]["args"])
    flake8_file = configparser.ConfigParser()
    flake8_file.read_string(read(BACKEND / ".flake8"))
    flake8_excluded = flake8_file["flake8"]["exclude"].split()
    tool = pyproject()["tool"]
    (jscpd,) = (line for _, _, line in ci_commands() if "jscpd" in line)
    for directory in generated:
        assert (
            BACKEND / directory
        ).is_dir(), f"backend/{directory} is excluded from lint but does not exist"
        assert f"backend/{directory}/*" in flake8_hook
        assert f"--exclude=backend/{directory}/" in mypy_hook
        assert directory in flake8_excluded
        assert any(pattern.startswith(f"{directory}/") for pattern in tool["mypy"]["exclude"])
        assert directory in tool["bandit"]["exclude_dirs"]
        assert f"**/{directory}/**" in jscpd
    arguments = shlex.split(jscpd)
    start = next(i for i, token in enumerate(arguments) if token.startswith("jscpd"))
    scanned = [t for t in arguments[start + 1 :] if not t.startswith("-")][:2]
    assert scanned and all((ROOT / directory).is_dir() for directory in scanned), scanned


# invariant [PROVED-STATIC]: a commit that passes pre-commit is linted by CI under the same rules.
# Hook versions equal the versions pinned in backend's dev dependencies (every hook that is also a
# pinned distribution); flake8's line length and ignore list are identical in the hook, in CI's
# command line and in backend/.flake8; black, isort and mypy flags passed by the hooks equal the
# pyproject sections CI reads; bandit skips the same checks in both and reads the same config file.
def test_ci_and_pre_commit_lint_with_the_same_rules_and_versions() -> None:
    hooks = pre_commit_hooks()
    dev = pinned({"dev"})
    versioned = sorted(hook_id for hook_id in hooks if hook_id in dev)
    assert {"black", "isort", "flake8", "mypy", "bandit"} <= set(versioned), versioned
    for hook_id in versioned:
        assert (
            hooks[hook_id]["rev"].lstrip("v") == dev[hook_id]
        ), f"{hook_id}: hook rev differs from the dev pin"
    plugins = {distribution(d) for d in hooks["flake8"]["additional_dependencies"]}
    assert plugins <= set(dev), f"flake8 plugins not pinned for CI: {sorted(plugins - set(dev))}"

    commands = [line for _, _, line in ci_commands()]
    (ci_flake8,) = (line for line in commands if "uv run flake8" in line and "--select" not in line)
    flake8_file = configparser.ConfigParser()
    flake8_file.read_string(read(BACKEND / ".flake8"))
    for flag in ("max-line-length", "extend-ignore"):
        (hook_value,) = (
            a.split("=", 1)[1] for a in hooks["flake8"]["args"] if a.startswith(f"--{flag}=")
        )
        assert f"--{flag}={hook_value}" in ci_flake8
        assert flake8_file["flake8"][flag].replace(" ", "") == hook_value

    tool = pyproject()["tool"]
    assert f"--line-length={tool['black']['line-length']}" in hooks["black"]["args"]
    assert f"--profile={tool['isort']['profile']}" in hooks["isort"]["args"]
    assert f"--line-length={tool['isort']['line_length']}" in hooks["isort"]["args"]
    for argument in hooks["mypy"]["args"]:
        if argument.startswith("--exclude"):
            continue
        name = argument.removeprefix("--").replace("-", "_")
        expected = not name.startswith("no_")
        assert (
            tool["mypy"][name.removeprefix("no_")] is expected
        ), f"mypy {argument} differs from pyproject"

    (ci_bandit,) = (shlex.split(line) for line in commands if "uv run bandit" in line)
    hook_bandit = hooks["bandit"]["args"]
    assert ci_bandit[ci_bandit.index("-s") + 1] == hook_bandit[hook_bandit.index("-s") + 1]
    hook_config = ROOT / hook_bandit[hook_bandit.index("-c") + 1]
    assert hook_config.samefile(BACKEND / ci_bandit[ci_bandit.index("-c") + 1])
    assert "bandit" in tomllib.loads(read(hook_config))["tool"]


# invariant [PROVED-EXHAUSTIVE]: every local pre-commit hook runs something that exists — its
# working directory, the script it passes to python or the pinned tool it calls, and (when it has a
# `files` filter) at least one file for the filter to match.
def test_pre_commit_local_hooks_run_things_that_exist() -> None:
    local = [hook for hook in pre_commit_hooks().values() if hook["repo"] == "local"]
    assert local
    for hook in local:
        (script,) = re.findall(r"bash -c '(.*)'", hook["entry"])
        directory, command = search(r"^cd (\S+) && (.+)$", script).groups()
        cwd = ROOT / directory
        assert cwd.is_dir(), f"hook {hook['id']}: {directory} does not exist"
        tokens = [token for token in shlex.split(command) if not token.startswith("--")]
        assert tokens[:2] == ["uv", "run"], hook["entry"]
        if tokens[2] == "python":
            assert (
                cwd / tokens[3]
            ).is_file(), f"hook {hook['id']}: {directory}/{tokens[3]} does not exist"
        else:
            assert provided_by(tokens[2]) in pinned(
                {"dev"}
            ), f"hook {hook['id']}: {tokens[2]} is not pinned"
        if "files" in hook:
            names = [path.relative_to(ROOT).as_posix() for path in cwd.iterdir() if path.is_file()]
            assert any(re.search(hook["files"], name) for name in names), hook["files"]


# invariant [PROVED-STATIC]: one Python and one Node version everywhere. The Python minor version
# is the same in every CI job, the Docker base images, pre-commit, and backend's black / mypy /
# requires-python settings; every CI job's Node major satisfies the frontend's `engines.node`.
def test_runtime_versions_agree_across_ci_docker_pre_commit_and_packages() -> None:
    steps = [step.get("with", {}) for _, _, step in ci_steps()]
    config = yaml.safe_load(read(ROOT / ".pre-commit-config.yaml"))
    tool, project = pyproject()["tool"], pyproject()["project"]
    python = {
        "ci": {str(w["python-version"]) for w in steps if "python-version" in w},
        "dockerfile": set(
            re.findall(r"^FROM python:(\d+\.\d+)", read(BACKEND / "Dockerfile"), flags=re.M)
        ),
        "pre-commit": {config["default_language_version"]["python"].removeprefix("python")},
        "pre-commit black": {
            pre_commit_hooks()["black"]["language_version"].removeprefix("python")
        },
        "black target": {f"{v[2]}.{v[3:]}" for v in tool["black"]["target-version"]},
        "mypy": {tool["mypy"]["python_version"]},
        "requires-python": {project["requires-python"].removeprefix(">=")},
    }
    assert all(len(versions) == 1 for versions in python.values()), python
    assert len({next(iter(versions)) for versions in python.values()}) == 1, python

    node = {str(w["node-version"]) for w in steps if "node-version" in w}
    engines = json.loads(read(FRONTEND / "package.json"))["engines"]["node"]
    minimum = int(search(r"^>=(\d+)\.\d+\.\d+$", engines).group(1))
    assert len(node) == 1 and int(next(iter(node))) >= minimum, (node, engines)


# invariant [PROVED-STATIC]: the Kafka broker of the integration tests has one configuration. The
# environment CI gives its `kafka` service container is, key for key, the file the local
# instructions hand to `docker run --env-file` (backend/tests/kafka-broker.env).
def test_ci_kafka_broker_is_configured_like_the_local_one() -> None:
    local = dict(
        line.split("=", 1)
        for line in read(BACKEND / "tests/kafka-broker.env").splitlines()
        if line.strip() and not line.startswith("#")
    )
    service = ci()["jobs"]["kafka-integration"]["services"]["kafka"]
    assert {key: str(value) for key, value in service["env"].items()} == local
    assert "--env-file tests/kafka-broker.env" in read(BACKEND / "tests/test_kafka_integration.py")


# ══ AutoTest scripts, docker-compose ══════════════════════════════════════


# invariant [PROVED-EXHAUSTIVE]: every npm script in AutoTest/package.json runs a file that exists —
# each .ts/.mjs/.sh/.json path in the command is a file (directly invoked scripts are executable),
# each test glob matches at least one file — and so does every .ts/.mjs path run-bdd.sh names.
def test_autotest_npm_scripts_and_runner_point_at_existing_files() -> None:
    scripts = json.loads(read(AUTOTEST / "package.json"))["scripts"]
    for name, command in scripts.items():
        targets = [t for t in shlex.split(command) if re.search(r"\.(ts|mjs|js|sh|json)$", t)]
        assert targets, f"npm script {name} names no file: {command}"
        for target in targets:
            if any(char in target for char in "*?["):
                assert list(AUTOTEST.glob(target)), f"npm script {name}: {target} matches nothing"
                continue
            assert (AUTOTEST / target).is_file(), f"npm script {name}: {target} does not exist"
            if target.startswith("./"):
                assert os.access(
                    AUTOTEST / target, os.X_OK
                ), f"npm script {name}: {target} is not executable"
    runner = read(AUTOTEST / "core/runner/run-bdd.sh")
    named = set(re.findall(r"(?<![\w$/.-])((?:core|config|modules)/[\w./-]+\.(?:mjs|ts))", runner))
    assert named
    assert all((AUTOTEST / path).is_file() for path in named), sorted(named)


# invariant [PROVED-EXHAUSTIVE]: docker-compose and the Dockerfile only point at things that exist.
# For every service: bind-mount sources exist; a build context has its Dockerfile, declares every
# build arg compose passes, and contains every script / module the service command starts and
# every COPY source of the Dockerfile.
def test_compose_and_dockerfile_reference_existing_paths() -> None:
    services = yaml.safe_load(read(ROOT / "docker-compose.yml"))["services"]
    built = 0
    for name, service in services.items():
        for volume in service.get("volumes", []):
            source = str(volume).split(":")[0]
            if source.startswith("."):
                assert (
                    ROOT / source
                ).exists(), f"service {name}: volume source {source} does not exist"
        build = service.get("build")
        if not build:
            continue
        built += 1
        context = ROOT / build["context"]
        dockerfile = context / build.get("dockerfile", "Dockerfile")
        assert (
            dockerfile.is_file()
        ), f"service {name}: {dockerfile.relative_to(ROOT)} does not exist"
        text = read(dockerfile)
        for argument in build.get("args", {}):
            assert re.search(
                rf"^ARG {argument}\b", text, flags=re.M
            ), f"service {name}: ARG {argument} undeclared"
        commands = [str(service.get("command", "")), *re.findall(r"^CMD (.+)$", text, flags=re.M)]
        for command in commands:
            for script in re.findall(r"[\w./-]+\.(?:sh|py)\b", command):
                assert (context / script).is_file(), f"service {name}: {script} does not exist"
            for module in re.findall(r"uvicorn\W+(\w+):", command):
                assert (
                    context / f"{module}.py"
                ).is_file(), f"service {name}: {module}.py does not exist"
        for line in re.findall(r"^(?:COPY|ADD) (.+)$", text, flags=re.M):
            if "--from=" in line:
                continue
            *sources, _destination = (token for token in line.split() if not token.startswith("--"))
            for source in sources:
                assert (
                    context / source
                ).exists(), f"{dockerfile.relative_to(ROOT)}: COPY source {source} missing"
    assert built


# ══ skills ════════════════════════════════════════════════════════════════


def skill_dirs() -> list[Path]:
    return sorted(path for path in SKILLS.iterdir() if path.is_dir() and path.name != "_shared")


# invariant [PROVED-EXHAUSTIVE]: every directory under .agents/skills (except _shared) is a skill an
# agent can load — it has a SKILL.md whose YAML front matter parses, whose `name` equals the
# directory name and whose `description` is non-empty — and .claude/skills is that same directory.
def test_every_skill_directory_is_a_loadable_skill() -> None:
    directories = skill_dirs()
    assert directories
    assert (ROOT / ".claude/skills").resolve() == SKILLS.resolve()
    for directory in directories:
        skill = directory / "SKILL.md"
        assert skill.is_file(), f"{directory.name}: no SKILL.md"
        front_matter = re.match(r"---\n(.*?)\n---\n", read(skill), flags=re.S)
        assert front_matter, f"{directory.name}: SKILL.md has no front matter"
        meta = yaml.safe_load(front_matter.group(1))
        assert isinstance(meta, dict), directory.name
        assert (
            meta.get("name") == directory.name
        ), f"{directory.name}: front matter name is {meta.get('name')!r}"
        description = meta.get("description")
        assert (
            isinstance(description, str) and description.strip()
        ), f"{directory.name}: empty description"


def fingerprint_names() -> list[str]:
    """Relative file names written out in vj_eval.workflow_fingerprint (read from its AST)."""
    tree = ast.parse(read(ROOT / ".agents/evals/vj-workflow/scripts/vj_eval.py"))
    (function,) = (
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.FunctionDef) and n.name == "workflow_fingerprint"
    )
    strings = [
        n.value
        for n in ast.walk(function)
        if isinstance(n, ast.Constant) and isinstance(n.value, str)
    ]
    return sorted(s for s in strings if re.fullmatch(r"[\w./-]+/?[\w-]+\.(md|json|py|sh)", s))


# invariant [PROVED-EXHAUSTIVE]: the eval fingerprint covers what it claims to. Every file it names
# explicitly exists (a missing one is skipped silently and stale eval results would look current),
# and — in a scratch copy holding just those files — changing any one of them changes the fingerprint.
def test_eval_fingerprint_names_existing_files_and_hashes_each_of_them() -> None:
    vj_eval = load_module("vj_eval", ROOT / ".agents/evals/vj-workflow/scripts/vj_eval.py")
    names = fingerprint_names()
    assert len(names) >= 5, names
    located = {
        name: next(
            (base for base in ("", ".agents/skills/_shared/") if (ROOT / base / name).is_file()),
            None,
        )
        for name in names
    }
    assert all(base is not None for base in located.values()), located
    with tempfile.TemporaryDirectory() as raw:
        root = Path(raw)
        for name, base in located.items():
            target = root / f"{base}{name}"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes((ROOT / f"{base}{name}").read_bytes())
        baseline = vj_eval.workflow_fingerprint(root)
        assert baseline == vj_eval.workflow_fingerprint(root)
        for name, base in located.items():
            target = root / f"{base}{name}"
            original = target.read_bytes()
            target.write_bytes(original + b"\n# changed")
            assert (
                vj_eval.workflow_fingerprint(root) != baseline
            ), f"{name} is not part of the fingerprint"
            target.write_bytes(original)


def tooling_scripts() -> list[Path]:
    skip = {"tests", "assets", "vendor", "__pycache__"}
    return sorted(p for p in (ROOT / ".agents").rglob("*.py") if not skip & set(p.parts))


# invariant [PROVED-EXHAUSTIVE]: every repository path written as a string literal in the .agents
# tooling scripts (plan lint, doctor, verify, eval harness, validators, …) exists, except install /
# build outputs and the product documents in EXPECTED_ABSENT, which the scripts read only when present.
def test_tooling_scripts_name_only_existing_repository_paths() -> None:
    repo_path = re.compile(
        r"(?:\.agents|\.claude|\.github|AutoTest|backend|docs|frontend)(?:/[\w.@-]+)+/?"
    )
    found, missing = 0, []
    for script in tooling_scripts():
        for node in ast.walk(ast.parse(read(script))):
            if (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and repo_path.fullmatch(node.value)
            ):
                found += 1
                name = node.value.rstrip("/")
                if must_exist(name) and not (ROOT / name).exists():
                    missing.append(f"{script.relative_to(ROOT)}:{node.lineno} {name}")
    assert found >= 20, found
    assert missing == []


# ══ one fact, several copies ══════════════════════════════════════════════


def case_csv_headers() -> dict[str, list[str]]:
    headers = {}
    for path in sorted(AUTOTEST.glob("modules/**/cases/manual-test-cases-cn.csv")):
        with path.open(encoding="utf-8-sig", newline="") as handle:
            headers[path.relative_to(ROOT).as_posix()] = next(csv.reader(handle))
    return headers


# invariant [PROVED-STATIC]: the 16-column case table is the same everywhere it is spelled out. The
# column list documented in the prd-to-bdd skill, the header of every real case CSV and the header
# the plan-trace tests use are identical, and the positional constants in plan_case_trace.py and
# lint-bdd.ts point at the columns their names say (ID, requirement, title, execution type, notes).
def test_case_table_columns_agree_across_skill_csvs_and_tools() -> None:
    documented = re.findall(
        r"^\| \d+ \| [^|]+ \| ([^|*]+?)(?: \*\*[^|]*)? \|$",
        read(SKILLS / "prd-to-bdd/SKILL.md"),
        flags=re.M,
    )
    headers = case_csv_headers()
    assert headers, "no case CSV found"
    assert len(documented) == 16, documented
    for path, header in headers.items():
        assert header == documented, f"{path}: header differs from the prd-to-bdd column list"
    assert workflow_tools.PlanCaseTraceTest.HEADER == documented

    trace = load_module("plan_case_trace", SKILLS / "_shared/scripts/plan_case_trace.py")
    positions = {
        trace.ID_COL: "用例编号",
        trace.REQ_COL: "需求/缺陷编号",
        trace.TITLE_COL: "场景标题",
        trace.NOTE_COL: "备注",
    }
    lint_source = read(AUTOTEST / "core/runner/lint-bdd.ts")
    constant = {
        name: int(value)
        for name, value in re.findall(r"^const (\w+_COL\w*) = (\d+);", lint_source, flags=re.M)
    }
    positions |= {constant["EXEC_COL"]: "执行方式", constant["NOTES_COL"]: "备注"}
    assert constant["CSV_COLUMN_COUNT"] == len(documented)
    for index, name in positions.items():
        assert (
            documented[index] == name
        ), f"column {index} is {documented[index]!r}, the tools expect {name!r}"


# invariant [PROVED-STATIC]: check_refs.py (Python) keeps its own copy of two enums that schema.ts
# calls the single source of truth; the copies agree. Its service keys are exactly schema.ts's
# SERVICES and each maps to an existing directory; the sections whose code references it checks are
# exactly the headings (either language) of schema.ts's `entry` and `verify` sections.
def test_check_refs_agrees_with_the_release_check_schema() -> None:
    check_refs = load_module("check_refs", SKILLS / "writing-release-check/scripts/check_refs.py")
    schema = read(AUTOTEST / "core/release-check/schema.ts")
    services = re.findall(r"'([\w-]+)'", search(r"SERVICES = \[(.*?)\]", schema).group(1))
    assert sorted(check_refs.SERVICE_DIRS) == sorted(services)
    assert all((ROOT / directory).is_dir() for directory in check_refs.SERVICE_DIRS.values())
    headings = set()
    for section in ("entry", "verify"):
        row = search(rf"^\s*'{section}': \[(.*?)\],$", schema, re.M).group(1)
        headings |= {heading.lower() for heading in re.findall(r"'([^']+)'", row)}
    assert headings == check_refs.CHECKED_SECTIONS


# ══ documents that describe the current state ═════════════════════════════


def is_template_or_vendored(path: Path) -> bool:
    return bool({"assets", "vendor"} & set(path.parts)) or path.name.endswith(".template.md")


def current_state_documents() -> list[Path]:
    """Agent instructions, guides, contracts, AutoTest and skill documentation.

    Left out on purpose: docs/archive, research notes and ADRs (history), work plans, and skill
    templates / vendored design references (their links are placeholders or third-party).
    """
    documents = [
        ROOT / "AGENTS.md",
        ROOT / "README.md",
        ROOT / "CLAUDE.md",
        AUTOTEST / "AGENTS.md",
        AUTOTEST / "CLAUDE.md",
    ]
    for directory in (
        "docs/reference/guides",
        "docs/project",
        ".agents/evals",
        ".claude/agents",
        ".claude/rules",
    ):
        documents += sorted((ROOT / directory).rglob("*.md"))
    for directory in ("Release-Check", "docs", "core"):
        documents += sorted((AUTOTEST / directory).rglob("*.md"))
    documents += sorted(path for path in SKILLS.rglob("*.md") if not is_template_or_vendored(path))
    return documents


def linked_documents() -> list[Path]:
    """Everything above plus the rest of docs/ except the archive."""
    extra = [
        path
        for path in sorted((ROOT / "docs").rglob("*.md"))
        if "archive" not in path.relative_to(ROOT).parts
    ]
    return sorted({*current_state_documents(), *extra})


MARKDOWN_LINK = re.compile(r"\[[^\]\n]*\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")


def relative_links() -> list[tuple[str, str, bool]]:
    """(document, link target, resolves) for every relative link or image outside code."""
    links: list[tuple[str, str, bool]] = []
    for document in linked_documents():
        text = re.sub(r"```.*?```", "", read(document), flags=re.S)
        text = re.sub(r"`[^`\n]*`", "", text)
        for target in MARKDOWN_LINK.findall(text):
            if re.match(r"[a-z][a-z0-9+.-]*:", target) or target.startswith("#"):
                continue
            resolved = (document.parent / unquote(target.split("#", 1)[0])).exists()
            links.append((document.relative_to(ROOT).as_posix(), target, resolved))
    return links


# invariant [PROVED-EXHAUSTIVE]: every relative Markdown link and image in the agent instructions,
# README, guides, contracts, AutoTest and skill documentation and the rest of docs/ (archive
# excluded) resolves to an existing file or directory, without exception. `@AGENTS.md` imports in
# the CLAUDE.md files resolve too.
def test_relative_links_resolve() -> None:
    links = relative_links()
    assert len(links) >= 50, len(links)
    broken = {(document, target) for document, target, resolved in links if not resolved}
    assert sorted(broken) == []
    for claude in (ROOT / "CLAUDE.md", AUTOTEST / "CLAUDE.md"):
        imports = re.findall(r"^@(\S+)$", read(claude), flags=re.M)
        assert imports and all((claude.parent / name).is_file() for name in imports), claude


# invariant [PROVED-EXHAUSTIVE]: the same for docs/reference/guides/delivery on its own (it was
# imported from another repository with three links to files that have never been in this one:
# ../common/testing.md, ../common/documentation.md, ../ai-era-dev-workflow.md). Both documents that
# carried them still link to their neighbours, and every one of those links resolves.
def test_delivery_guide_links_resolve() -> None:
    delivery = [
        (document, target, resolved)
        for document, target, resolved in relative_links()
        if document.startswith("docs/reference/guides/delivery/")
    ]
    linking = {document for document, _target, _resolved in delivery}
    assert {
        "docs/reference/guides/delivery/README.md",
        "docs/reference/guides/delivery/checklist-templates/README.md",
    } <= linking
    assert sorted((d, t) for d, t, resolved in delivery if not resolved) == []


CODE_SPAN = re.compile(r"`([^`\n]+)`")
REPO_DIRS = ("backend", "frontend", "AutoTest", "docs", "scripts", ".agents", ".github", ".claude")
AUTOTEST_DIRS = ("core", "config", "modules", "Release-Check", "tests", "report")
PLACEHOLDER = re.compile(r"YYYY|XXX|xxx|\.\.\.")


def paths_in(span: str, first_segments: tuple[str, ...]) -> list[str]:
    """Repository paths written in one inline-code span.

    A path starts with one of `first_segments`. Where it turns into a pattern (`{name}`, `<name>`,
    `*`, `a|b`, a YYYY-MM placeholder) only the fixed directory in front of the pattern is kept.
    """
    paths = []
    alternatives = "|".join(re.escape(segment) for segment in first_segments)
    for match in re.finditer(rf"(?<![\w./@-])\.?/?((?:{alternatives})/[\w.@/-]*)(.?)", span):
        path, following = match.groups()
        is_pattern = following != "" and following in "{*<[$|"
        segments = path.split("/")
        for index, segment in enumerate(segments):
            if PLACEHOLDER.search(segment):
                segments, is_pattern = [*segments[:index], ""], True
                break
        path = "/".join(segments)
        if is_pattern:
            path = path.rsplit("/", 1)[0]
        path = path.rstrip("/.")
        if "/" in path:
            paths.append(path)
    return paths


def unresolved_paths() -> tuple[int, dict[str, set[str]]]:
    """(references checked, {path that exists nowhere: documents naming it}).

    Install / build / run outputs (GENERATED_SEGMENTS) are not counted either way.
    """
    checked = 0
    unresolved: dict[str, set[str]] = {}
    script_dirs = [skill / "scripts" for skill in SKILLS.iterdir() if (skill / "scripts").is_dir()]
    for document in current_state_documents():
        relative = document.relative_to(ROOT)
        bases = [ROOT, document.parent]
        first_segments: tuple[str, ...] = REPO_DIRS
        if relative.parts[0] == "AutoTest" or relative.parts[:2] == (".agents", "skills"):
            bases.append(AUTOTEST)  # these documents also write paths relative to AutoTest/
            first_segments = REPO_DIRS + AUTOTEST_DIRS
        if relative.parts[:2] == (".agents", "skills"):
            bases.append(SKILLS / relative.parts[2])  # … and relative to their own skill
        for span in CODE_SPAN.findall(read(document)):
            for path in paths_in(span, first_segments):
                if GENERATED_SEGMENTS & set(path.split("/")):
                    continue
                checked += 1
                found = any((base / path).exists() for base in bases)
                if not found and path.startswith("scripts/"):  # a script of another skill
                    found = any((directory.parent / path).exists() for directory in script_dirs)
                if not found:
                    unresolved.setdefault(path, set()).add(relative.as_posix())
    return checked, unresolved


# invariant [PROVED-EXHAUSTIVE]: every repository path written in inline code in the documents that
# describe the current state (agent instructions, README, guides, contracts, AutoTest and skill
# documentation) exists. Exceptions are exactly: install / build / run outputs and the
# EXPECTED_ABSENT table (local files, product documents the skills generate, examples). Deleting a
# file one of these documents still names fails here.
def test_documented_repository_paths_exist() -> None:
    checked, unresolved = unresolved_paths()
    assert checked >= 300, checked
    unexpected = {
        path: sorted(documents) for path, documents in unresolved.items() if must_exist(path)
    }
    assert unexpected == {}


# invariant [PROVED-EXHAUSTIVE]: the same for AutoTest/docs/test-automation-doctrine.md on its own.
# It used to present `modules/voice-agent/capability-e2e/` as "the existing proof" — a framework of
# the repository AutoTest was copied from. No path it names is missing here, and nothing under
# AutoTest/ carries that name.
def test_autotest_doctrine_cites_only_existing_frameworks() -> None:
    doctrine = "AutoTest/docs/test-automation-doctrine.md"
    assert (ROOT / doctrine).is_file()
    _checked, unresolved = unresolved_paths()
    assert sorted(path for path, documents in unresolved.items() if doctrine in documents) == []
    assert "capability-e2e" in read(ROOT / doctrine)  # still told, as the source project's history
    assert not list((AUTOTEST / "modules").rglob("capability-e2e"))
