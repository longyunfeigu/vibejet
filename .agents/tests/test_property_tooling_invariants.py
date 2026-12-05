"""Implicit invariants of the .agents tooling: proved, tested, or broken by a counterexample.

Covers verify.py (pure helpers only — nothing here starts Docker or the app), plan_lint.py,
workflow_doctor.py, plan_case_trace.py, validate-frontmatter.py and the eval harness.

Every test carries `# invariant [STATUS]: …`:
  PROVED-EXHAUSTIVE  the real code is run on every element of a finite domain that is read from
                     the code and complete (the comment cites where the bound comes from)
  TESTED             evidence, not proof: a Hypothesis property, or an enumeration over a range
                     chosen by hand — then the bracket names the bound
  A COUNTEREXAMPLE bracket may add `uncertain` (the behaviour may be intended) or `latent, <why>`
  (nothing in today's tree reaches it).
  COUNTEREXAMPLE     the invariant is false; the test asserts it and is
                     xfail(strict=True, raises=<the exception it fails with today>)

Run with the backend virtualenv (the only place hypothesis is installed):
    backend/.venv/bin/python -m pytest .agents/tests -q -p no:cacheprovider
"""

from __future__ import annotations

import codecs
import contextlib
import csv
import http.server
import io
import itertools
import json
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

try:
    import pytest
    from hypothesis import assume, given, settings
    from hypothesis import strategies as st
except ImportError as exc:  # plain `python3 -m unittest` without the backend virtualenv
    raise unittest.SkipTest(f"property tests need pytest + hypothesis: {exc}") from exc

# The module is imported under an alias, not its TestCase classes: a TestCase bound in this
# namespace would be collected and run a second time from here.
import test_workflow_tools as workflow_tools
from test_workflow_tools import PLAN_FIXTURE, ROOT, TEST_MAP, load_module

PROPERTY = settings(derandomize=True, deadline=None, database=None, max_examples=100)
SLOW_PROPERTY = settings(derandomize=True, deadline=None, database=None, max_examples=30)

SCRIPTS = ROOT / ".agents/skills/_shared/scripts"
VERIFY = load_module("verify", ROOT / ".agents/skills/verify/scripts/verify.py")
PLAN_LINT = load_module("plan_lint", SCRIPTS / "plan_lint.py")
DOCTOR = load_module("workflow_doctor", SCRIPTS / "workflow_doctor.py")
CASE_TRACE = load_module("plan_case_trace", SCRIPTS / "plan_case_trace.py")
FRONTMATTER = load_module(
    "validate_frontmatter", ROOT / ".agents/skills/vj-compound/scripts/validate-frontmatter.py"
)
VJ_EVAL = load_module("vj_eval", ROOT / ".agents/evals/vj-workflow/scripts/vj_eval.py")


def lint_errors(text: str, for_execution: bool = False) -> list[str]:
    report = PLAN_LINT.Report()
    PLAN_LINT.lint(PLAN_LINT.parse_plan(text), ROOT, for_execution, report)
    return list(report.errors)


# ══ verify.py ═════════════════════════════════════════════════════════════

PATH_SEGMENT = st.sampled_from(
    ["backend", "frontend", "AutoTest", "docs", ".agents", ".claude", ".github", "scripts", "src"]
)
FILE_NAME = st.sampled_from(
    ["main.py", "README.md", "x.ts", "ci.yml", "docker-compose.yml", "notes.MD", "a.feature"]
)
CHANGED_PATH = st.builds(
    lambda dirs, name: "/".join([*dirs, name]), st.lists(PATH_SEGMENT, max_size=3), FILE_NAME
)
CHECK_DIRS = {"backend", "frontend", "AutoTest"}


# invariant [TESTED]: the verification level only widens — it is one of LEVELS, does not depend on
# the order of the changed files, and for two change sets it is the wider of their two levels, so
# adding a file can never lower it. The cheap checks agree with it: level `none` runs no check, and
# every check runs in a top-level directory that a non-documentation change actually touched.
@PROPERTY
@given(
    left=st.lists(CHANGED_PATH, min_size=1, max_size=6),
    right=st.lists(CHANGED_PATH, min_size=1, max_size=6),
)
def test_level_is_the_widest_of_the_changes_and_checks_follow_it(
    left: list[str], right: list[str]
) -> None:
    order = VERIFY.LEVELS.index
    level = VERIFY.pick_level(left + right)
    assert level in VERIFY.LEVELS
    assert level == VERIFY.pick_level(right + left)
    assert level == max(VERIFY.pick_level(left), VERIFY.pick_level(right), key=order)
    assert VERIFY.pick_level(left) == max((VERIFY.classify(p) for p in left), key=order)

    checks = VERIFY.cheap_checks(left)
    touched = {p.split("/", 1)[0] for p in left if VERIFY.classify(p) != "none"}
    assert {cwd for _, cwd, _ in checks} == touched & CHECK_DIRS
    if VERIFY.pick_level(left) == "none":
        assert checks == []
    assert len({name for name, _, _ in checks}) == len(checks)


def _report(*step_ok: bool) -> object:
    report = VERIFY.Report()
    for i, ok in enumerate(step_ok):
        report.steps.append(VERIFY.Step(f"step-{i}", ok, 0.1))
    return report


# invariant [TESTED; exhaustive for LEVELS × every pass/fail pattern of 1..3 steps]: every level
# has its own `Verified:` trailer and a failed run can
# never produce a passing one. Enumerates LEVELS × every pass/fail pattern of up to three steps:
# an all-pass report maps each level to a distinct `Verified: <word>`; any failure yields
# `Verified: none (…)` naming the first failed step, whatever the level.
def test_trailer_is_total_and_never_passes_a_failed_run() -> None:
    passing = {level: VERIFY.trailer(_report(True), level) for level in VERIFY.LEVELS}
    assert len(set(passing.values())) == len(VERIFY.LEVELS)
    for level in VERIFY.LEVELS:
        assert passing[level].startswith("Verified: ") and "none" not in passing[level]
        for pattern in itertools.chain.from_iterable(
            itertools.product([True, False], repeat=n) for n in (1, 2, 3)
        ):
            stamp = VERIFY.trailer(_report(*pattern), level)
            if all(pattern):
                assert stamp == passing[level]
            else:
                first_failed = f"step-{pattern.index(False)}"
                assert stamp.startswith("Verified: none (") and first_failed in stamp


# invariant [COUNTEREXAMPLE; uncertain]: a trailer other than `Verified: none (…)` means something
# was run. (May be intended as "nothing needed checking"; the owner decides.)
# For a change set classified `none` (docs, .agents/, .claude/, *.md) `verify.py run` executes zero
# steps, an empty report counts as passed, and the trailer still reads `Verified: checks`.
@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="counterexample: a docs/.agents-only change runs 0 steps yet gets 'Verified: checks'",
)
@PROPERTY
@given(paths=st.lists(CHANGED_PATH, min_size=1, max_size=5))
def test_trailer_claims_checks_only_when_a_step_ran(paths: list[str]) -> None:
    assume(VERIFY.pick_level(paths) == "none")
    report = VERIFY.Report()  # what main() holds after running cheap_checks(paths) == []
    assert VERIFY.cheap_checks(paths) == []
    assert VERIFY.trailer(report, VERIFY.pick_level(paths)).startswith("Verified: none")


DETAIL = st.text(alphabet=st.sampled_from(list("ab 12|\n\t：，错误Error:/._-")), max_size=40)


# invariant [TESTED]: report.md stays machine-readable whatever a failing command printed — the last
# non-blank line is exactly the trailer main() prints (AGENTS.md: "copy the last line of the verify
# report"), and every step is one table row of four cells even when its detail holds pipes or line
# breaks (cells counted with plan_lint's GFM-aware splitter). A backslash right before a pipe is
# the counterexample below.
@PROPERTY
@given(
    steps=st.lists(st.tuples(st.booleans(), DETAIL), max_size=6),
    level=st.sampled_from(VERIFY.LEVELS),
)
def test_report_ends_with_the_trailer_and_keeps_one_row_per_step(
    steps: list[tuple[bool, str]], level: str
) -> None:
    report = VERIFY.Report()
    for i, (ok, detail) in enumerate(steps):
        report.steps.append(VERIFY.Step(f"步骤 {i}", ok, 1.25, detail))
    with tempfile.TemporaryDirectory() as raw:
        stamp = VERIFY.write_report(Path(raw), report, level, ["backend/main.py"])
        text = (Path(raw) / ".vj/verify/report.md").read_text(encoding="utf-8")
    lines = text.split("\n")
    assert stamp == VERIFY.trailer(report, level)
    assert [line for line in lines if line.strip()][-1].strip() == stamp
    rows = [
        line for line in lines if line.startswith("| 步骤 ") and not line.startswith("| 步骤 |")
    ]
    assert len(rows) == len(steps)
    for row, (ok, _detail) in zip(rows, steps, strict=True):
        cells = PLAN_LINT.split_markdown_table_row(row)
        assert len(cells) == 4
        assert cells[1] == ("通过" if ok else "失败")


# invariant [COUNTEREXAMPLE; latent, needs a failing command that prints `\|`]: the same row shape
# for output that holds a backslash right before a
# pipe (a regex alternation such as `grep 'a\|b'` echoed by a failing command). write_report escapes
# the pipe but not the backslash, so `\|` becomes `\\|` — an escaped backslash followed by a live
# cell separator — and the row gains a column.
@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="counterexample: a step detail containing `\\|` splits the report row into 5 cells",
)
@PROPERTY
@given(before=DETAIL, backslashes=st.sampled_from([1, 3]), after=DETAIL)
def test_report_row_keeps_four_cells_when_the_detail_holds_a_backslash_pipe(
    before: str, backslashes: int, after: str
) -> None:
    detail = f"{before}{chr(92) * backslashes}|{after}"
    report = VERIFY.Report()
    report.steps.append(VERIFY.Step("步骤 0", False, 1.0, detail))
    with tempfile.TemporaryDirectory() as raw:
        VERIFY.write_report(Path(raw), report, "api", [])
        text = (Path(raw) / ".vj/verify/report.md").read_text(encoding="utf-8")
    (row,) = (line for line in text.split("\n") if line.startswith("| 步骤 0 |"))
    assert len(PLAN_LINT.split_markdown_table_row(row)) == 4


# invariant [PROVED-EXHAUSTIVE]: free_port is bounded and only hands out a port that is free at that
# moment. A real socket holds one port of the script's range and the random draws are scripted to
# hit it k times first, for every k in 0..100: for k < 100 the held port is skipped and the free
# one is returned after exactly k + 1 draws; for k = 100 it gives up with RuntimeError after exactly
# 100 draws instead of looping forever. Every bind attempt stays inside 20000-39999.
# The domain is complete and comes from the code: free_port draws at most `range(100)` times
# (verify.py:204), so 0..100 busy draws are all the cases the loop can meet.
def test_free_port_skips_ports_in_use_and_gives_up_after_100_draws() -> None:
    with contextlib.ExitStack() as stack:
        holder = stack.enter_context(socket.socket())
        busy = VERIFY.free_port()
        holder.bind(("127.0.0.1", busy))
        free = next(port for port in iter(VERIFY.free_port, None) if port != busy)
        assert 20000 <= busy <= 39999 and 20000 <= free <= 39999
        for busy_draws in range(101):
            draws: list[int] = []

            def scripted(bound: int, busy_draws: int = busy_draws, draws: list[int] = draws) -> int:
                assert bound == 20000
                draws.append(busy if len(draws) < busy_draws else free)
                return draws[-1] - 20000

            with mock.patch.object(VERIFY.secrets, "randbelow", scripted):
                if busy_draws < 100:
                    assert VERIFY.free_port() == free, f"after {busy_draws} busy draws"
                    assert draws == [busy] * busy_draws + [free]
                else:
                    with pytest.raises(RuntimeError):
                        VERIFY.free_port()
                    assert draws == [busy] * 100


# invariant [COUNTEREXAMPLE; latent, 1 draw in 20000]: the ports of one environment are distinct.
# up() takes
# `pg_port, be_port = free_port(), free_port()` before binding either, and free_port keeps no
# memory, so when the random draw repeats (1 in 20000) Postgres and the backend get the same port.
@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="counterexample: two consecutive free_port() calls can return the same port (verify.py:348)",
)
@SLOW_PROPERTY
@given(offset=st.integers(min_value=0, max_value=19999))
def test_two_ports_of_one_environment_are_distinct(offset: int) -> None:
    with mock.patch.object(VERIFY.secrets, "randbelow", lambda _n: offset):
        try:
            pg_port, be_port = VERIFY.free_port(), VERIFY.free_port()
        except RuntimeError:  # the drawn port is really in use on this machine: nothing to compare
            assume(False)
    assert pg_port != be_port


class _FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


# invariant [TESTED; exhaustive for half-second ticks 0..6 on a fake clock]: wait_until is bounded
# and fails fast. For every
# combination of (timeout in half-second ticks 0..6) × (probe turns true at tick 0..6 or never) ×
# (process exits at tick 0..6, never, or no process): it returns True iff the probe turns true
# strictly before the deadline and before the process has exited, never probes after an exit, and
# never sleeps past the deadline.
def test_wait_until_is_bounded_and_fails_fast_when_the_process_exits() -> None:
    ticks: list[int | None] = [None, *range(7)]
    for timeout_ticks, probe_at, exit_at, has_proc in itertools.product(
        range(7), ticks, ticks, [True, False]
    ):
        clock = _FakeClock()
        probes: list[int] = []

        def tick(clock: _FakeClock = clock) -> int:
            return round(clock.now / 0.5)

        def probe(
            clock: _FakeClock = clock, at: int | None = probe_at, seen: list[int] = probes
        ) -> bool:
            seen.append(round(clock.now / 0.5))
            return at is not None and seen[-1] >= at

        def poll(clock: _FakeClock = clock, at: int | None = exit_at) -> int | None:
            return 0 if at is not None and round(clock.now / 0.5) >= at else None

        proc = SimpleNamespace(poll=poll) if has_proc else None
        with mock.patch.object(VERIFY, "time", clock):
            result = VERIFY.wait_until(probe, proc, timeout_ticks * 0.5)

        # the first tick at which anything happens decides: deadline, process exit, then probe
        seen_exit = exit_at if has_proc else None
        events = [t for t in (timeout_ticks, probe_at, seen_exit) if t is not None]
        stop = min(events)
        expected = (
            probe_at is not None
            and probe_at == stop
            and probe_at < timeout_ticks
            and (seen_exit is None or probe_at < seen_exit)
        )
        label = f"timeout={timeout_ticks} probe_at={probe_at} exit_at={exit_at} proc={has_proc}"
        assert result is expected, label
        assert tick() == stop, label  # returns at once; never sleeps past the deadline
        assert probes == list(range(len(probes))), label  # one probe per half-second tick
        if seen_exit is not None:
            assert all(t < seen_exit for t in probes), label  # never probes a dead process


SERVICES = sorted(VERIFY.SERVICE_MARKERS)
COMMAND_LINE = st.sampled_from(
    [
        "",  # the process is gone
        "/usr/bin/python3 manage.py runserver",  # the PID was reused by something else
        "node server.js",
        "{marker} main:app --port 21000",
        "uv run {marker}",
        "node_modules/.bin/vite --port 5173",  # the other service's kind of process
        "python -m uvicorn other:app",
    ]
)


# invariant [TESTED]: `down` only ever signals a process it can recognise as its own, and leaves no
# environment behind — for any recorded pids and whatever now runs under them, exactly the pids
# whose command line carries that service's marker get SIGTERM (a PID that has exited or now runs
# something without the marker is left alone), the recorded container is removed once, state.json
# is deleted, the logs stay, and a second `down` does nothing.
@PROPERTY
@given(
    processes=st.dictionaries(
        st.sampled_from(SERVICES), st.tuples(st.integers(2, 99999), COMMAND_LINE)
    )
)
def test_down_kills_only_its_own_services_and_is_idempotent(
    processes: dict[str, tuple[int, str]],
) -> None:
    command_of = {
        pid: cmd.format(marker=VERIFY.SERVICE_MARKERS[svc]) for svc, (pid, cmd) in processes.items()
    }
    calls: list[list[str]] = []

    def fake_run(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(list(args))
        stdout = command_of.get(int(args[-1]), "") if args[0] == "ps" else ""
        return subprocess.CompletedProcess(args, 0, stdout=stdout, stderr="")

    with tempfile.TemporaryDirectory() as raw, contextlib.ExitStack() as stack:
        root = Path(raw)
        stack.enter_context(mock.patch.object(VERIFY, "subprocess", SimpleNamespace(run=fake_run)))
        killpg = stack.enter_context(mock.patch.object(VERIFY.os, "killpg"))
        stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        logs = VERIFY.state_dir(root) / "backend.log"
        logs.write_text("kept for the post-mortem", encoding="utf-8")
        state = {
            "container": "vj-verify-12345678",
            "pids": {svc: pid for svc, (pid, _cmd) in processes.items()},
            "level": "ui",
            "logs": str(logs.parent),
        }
        VERIFY.save_state(root, state)
        assert VERIFY.load_state(root) == state

        VERIFY.down(root)

        own = [
            pid
            for svc, (pid, _cmd) in processes.items()
            if VERIFY.SERVICE_MARKERS[svc] in command_of[pid]
        ]
        assert [call.args for call in killpg.call_args_list] == [
            (pid, signal.SIGTERM) for pid in own
        ]
        assert [c for c in calls if c[0] == "docker"] == [
            ["docker", "rm", "-f", "vj-verify-12345678"]
        ]
        assert VERIFY.load_state(root) is None
        assert logs.is_file()

        calls.clear()
        killpg.reset_mock()
        VERIFY.down(root)
        assert calls == [] and killpg.call_count == 0


# invariant [COUNTEREXAMPLE; latent, needs an `up` interrupted while Postgres boots]: `up` recovers
# from whatever an earlier run left behind. A run killed
# between "state saved" and "backend started" (Ctrl-C while Postgres boots) leaves a state file with
# no pids; `all()` over no pids is true, so the next `up --level api` treats it as a reusable
# environment and dies on state["backend_url"] instead of tearing it down and starting over.
@pytest.mark.xfail(
    strict=True,
    raises=KeyError,
    reason="counterexample: up() on the state of an interrupted up raises KeyError('backend_url')",
)
def test_up_recovers_from_an_interrupted_up() -> None:
    calls: list[list[str]] = []

    def fake_run(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(list(args))
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    with tempfile.TemporaryDirectory() as raw, contextlib.ExitStack() as stack:
        root = Path(raw)
        stack.enter_context(mock.patch.object(VERIFY, "subprocess", SimpleNamespace(run=fake_run)))
        stack.enter_context(
            mock.patch.object(VERIFY, "shutil", SimpleNamespace(which=lambda _name: None))
        )
        stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        interrupted = {
            "container": "vj-verify-12345678",
            "pids": {},
            "level": "api",
            "logs": raw,
            "password": "p",
        }
        VERIFY.save_state(root, interrupted)  # exactly what up() writes before starting Postgres
        report = VERIFY.Report()
        assert VERIFY.up(root, "api", report) is None  # no docker here: must report that, not crash
        assert [step.ok for step in report.steps] == [False]


@contextlib.contextmanager
def _local_server(body: bytes) -> Iterator[str]:
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 - name fixed by http.server
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args: object) -> None:
            return None

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}/health/live"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


JSON_VALUE = st.recursive(
    st.one_of(st.none(), st.booleans(), st.integers(), st.text(max_size=8)),
    lambda inner: st.one_of(
        st.lists(inner, max_size=3),
        st.dictionaries(st.sampled_from(["data", "code", "x"]), inner, max_size=3),
    ),
    max_leaves=8,
)


# invariant [TESTED]: envelope_data turns any response body into a dict — the `data` object when the
# body is an envelope holding one, otherwise {} — so a broken endpoint fails a step, not the script.
@PROPERTY
@given(body=JSON_VALUE)
def test_envelope_data_is_total(body: object) -> None:
    data = VERIFY.envelope_data(body)
    assert isinstance(data, dict)
    is_envelope = isinstance(body, dict) and isinstance(body.get("data"), dict)
    assert data == (body["data"] if is_envelope else {})  # type: ignore[index]


# invariant [COUNTEREXAMPLE; latent, needs a 2xx answer with a malformed body]: the same promise one
# layer down — http() returns (status, body) for
# whatever a server answers ("让步骤判失败而不是脚本崩"). A 200 whose body starts like JSON but is
# not (truncated, or not UTF-8) escapes as JSONDecodeError / UnicodeDecodeError and kills the run
# without a report. Uses a stdlib HTTP server on 127.0.0.1, not the app.
@pytest.mark.xfail(
    strict=True,
    raises=ValueError,
    reason="counterexample: http() raises on a 200 response with a malformed JSON or non-UTF-8 body",
)
@pytest.mark.parametrize(
    "body",
    [b'{"data": ', b"[1,", b"\xff\xfe\x00"],
    ids=["truncated-object", "truncated-list", "not-utf8"],
)
def test_http_reports_a_malformed_body_instead_of_raising(body: bytes) -> None:
    with _local_server(body) as url:
        status, payload = VERIFY.http("GET", url)
    assert status == 200
    assert VERIFY.envelope_data(payload) == {}


SHELL_TEXT = st.text(
    alphabet=st.characters(blacklist_categories=["Cs"], blacklist_characters="\x00"),
    min_size=1,
    max_size=20,
)


# invariant [TESTED]: `eval "$(verify.py env)"` gives AutoTest exactly the values in the state file —
# all five variables are set, and quotes, spaces, `$`, backticks, newlines and non-ASCII in the
# password or URL survive a real POSIX shell unchanged; nothing in them is executed.
@pytest.mark.skipif(sys.platform == "win32", reason="needs a POSIX sh")
@SLOW_PROPERTY
@given(password=SHELL_TEXT, url=SHELL_TEXT)
def test_env_exports_round_trip_through_a_shell(password: str, url: str) -> None:
    state = {"container": "c", "pids": {}, "level": "ui", "frontend_url": url, "password": password}
    expected = VERIFY.autotest_env(state)
    out = io.StringIO()
    with tempfile.TemporaryDirectory() as raw, contextlib.ExitStack() as stack:
        root = Path(raw)
        VERIFY.save_state(root, state)
        stack.enter_context(mock.patch.object(VERIFY, "repo_root", lambda: root))
        stack.enter_context(mock.patch.object(sys, "argv", ["verify.py", "env"]))
        stack.enter_context(contextlib.redirect_stdout(out))
        assert VERIFY.main() == 0
        # The shell runs inside the throw-away directory and without a PATH: should the quoting
        # ever break, whatever the generated text does as shell code stays in there.
        variables = " ".join(f'"${name}"' for name in expected)
        shown = subprocess.run(
            ["/bin/sh", "-c", f"{out.getvalue()}\nprintf '%s\\0' {variables}"],
            capture_output=True,
            check=True,
            cwd=root,
            env={"PATH": "/nonexistent"},
        )
    assert shown.stdout.decode("utf-8").split("\0")[:-1] == list(expected.values())


# invariant [TESTED]: tail() never invents text and never hides the cause — every line it returns
# is a line of the input, the input's last line is always there, at most n + 1 lines come back, and
# when some line contains "Error:" the first such line is included even if it is far above the end.
@PROPERTY
@given(
    lines=st.lists(
        st.sampled_from(["ok", "  Error: boom ", "E   assert 1 == 2", "TypeError: x", "", "行 3"]),
        max_size=40,
    ),
    n=st.integers(1, 12),
)
def test_tail_keeps_the_end_and_the_first_error(lines: list[str], n: int) -> None:
    text = "\n".join(lines)
    kept = VERIFY.tail(text, n).split("\n") if VERIFY.tail(text, n) else []
    source = text.strip().splitlines()
    assert len(kept) <= n + 1
    assert all(line in source or line in [s.strip() for s in source] for line in kept)
    if source:
        assert kept[-1] == source[-1]
    errors = [line.strip() for line in source if "Error:" in line]
    if errors:
        assert errors[0] in VERIFY.tail(text, n)


# ══ plan_lint.py ══════════════════════════════════════════════════════════

FIXTURE_LINES = PLAN_FIXTURE.split("\n")
NOISE = st.text(
    alphabet=st.sampled_from(list("|-#`{}[]:： \tA1D2第步不挡开工已定待你定")), max_size=12
)
EDIT = st.one_of(
    st.tuples(st.just("delete"), st.integers(0, len(FIXTURE_LINES) - 1), st.just("")),
    st.tuples(st.just("duplicate"), st.integers(0, len(FIXTURE_LINES) - 1), st.just("")),
    st.tuples(st.just("replace"), st.integers(0, len(FIXTURE_LINES) - 1), NOISE),
    st.tuples(st.just("append"), st.integers(0, len(FIXTURE_LINES) - 1), NOISE),
)


def _edited_fixture(edits: list[tuple[str, int, str]]) -> str:
    lines = list(FIXTURE_LINES)
    for kind, index, noise in edits:
        at = index % len(lines) if lines else 0
        if not lines:
            break
        if kind == "delete":
            del lines[at]
        elif kind == "duplicate":
            lines.insert(at, lines[at])
        elif kind == "replace":
            lines[at] = noise
        else:
            lines[at] += noise
    return "\n".join(lines)


# invariant [TESTED]: the plan lint is total — arbitrary text and arbitrarily damaged plans (lines
# deleted, duplicated, overwritten or extended with table / heading / placeholder debris) are
# reported, never crashed on; every finding is a rule-tagged string, and the exit code of dump() is
# 1 exactly when there is an error.
@PROPERTY
@given(
    text=st.one_of(st.text(max_size=200), st.lists(EDIT, max_size=6).map(_edited_fixture)),
    for_execution=st.booleans(),
    with_test_map=st.booleans(),
)
def test_plan_lint_is_total_and_its_exit_code_follows_the_errors(
    text: str, for_execution: bool, with_test_map: bool
) -> None:
    report = PLAN_LINT.Report()
    plan = PLAN_LINT.parse_plan(text + (TEST_MAP if with_test_map else ""))
    PLAN_LINT.lint(plan, ROOT, for_execution, report)
    assert all(isinstance(e, str) and e.startswith("[L") for e in report.errors + report.warnings)
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        assert report.dump() == (1 if report.errors else 0)
    assert ("RESULT: FAIL" in out.getvalue()) == bool(report.errors)


DECISION_ROW = "| D1 | 待证据 | AI 能不能听懂口语 | 白做 | 先测；不测则可能返工 | — | 第 2 步 |"
BLOCK_CELLS = ["不挡", "开工", "第 1 步", "第 2 步"]
START_BLOCKS = {"开工", "第 1 步"}
RUNNABLE = {"ready", "in-progress"}


# invariant [TESTED; exhaustive for the enums read from plan_lint × 4 hand-picked "挡哪一步" cells]:
# no plan the lint accepts breaks the decision gate. Enumerates every
# plan status × decision state × "由谁定" × "挡哪一步" × {delivery, --for-execution} (the enums are
# read from plan_lint): an accepted plan is never runnable while an open decision blocks the start,
# is never accepted for execution unless runnable, names a decider exactly when the decision is
# 已定, and lets only an open decision block a step. Each status is accepted by some combination,
# so the gate is not vacuous. 480 combinations.
def test_no_accepted_plan_violates_the_decision_gate() -> None:
    deciders = [*sorted(PLAN_LINT.DECIDERS), "—"]
    assert PLAN_FIXTURE.count(DECISION_ROW) == 1 and PLAN_FIXTURE.count("status: ready") == 1
    accepted_statuses: set[str] = set()
    explored = 0
    for status, state, decider, block, for_execution in itertools.product(
        sorted(PLAN_LINT.STATUSES),
        sorted(PLAN_LINT.DECISION_STATUSES),
        deciders,
        BLOCK_CELLS,
        [False, True],
    ):
        explored += 1
        text = PLAN_FIXTURE.replace("status: ready", f"status: {status}").replace(
            DECISION_ROW,
            f"| D1 | {state} | AI 能不能听懂口语 | 白做 | 先测；不测则可能返工 | {decider} | {block} |",
        )
        if lint_errors(text + TEST_MAP, for_execution):
            continue
        label = f"{status} / {state} / {decider} / {block} / for_execution={for_execution}"
        accepted_statuses.add(status)
        is_open = state in PLAN_LINT.OPEN_DECISION
        assert not (status in RUNNABLE and is_open and block in START_BLOCKS), label
        assert not for_execution or status in RUNNABLE, label
        assert (decider in PLAN_LINT.DECIDERS) == (state == "已定"), label
        assert is_open or block == "不挡", label
    assert explored == len(PLAN_LINT.STATUSES) * len(PLAN_LINT.DECISION_STATUSES) * 3 * 4 * 2
    assert accepted_statuses == PLAN_LINT.STATUSES


def _fixture_sections() -> tuple[str, list[str]]:
    head, *rest = (PLAN_FIXTURE + TEST_MAP).split("\n## ")
    return head, [f"\n## {section}" for section in rest]


# invariant [TESTED]: only three sections are fixed and they are found by title, not by position —
# any reordering of a plan's level-2 sections (free-form ones included) gives the same findings.
@PROPERTY
@given(
    order=st.permutations(range(len(_fixture_sections()[1]))),
    for_execution=st.booleans(),
    break_it=st.booleans(),
)
def test_plan_findings_do_not_depend_on_section_order(
    order: list[int], for_execution: bool, break_it: bool
) -> None:
    head, sections = _fixture_sections()
    if break_it:  # a plan with findings must keep exactly those findings too
        sections = [
            s.replace("| 第 2 步 |", "| 第 9 步 |").replace(
                "| A2 | 改一下份量 | 自动测试 |", "| A2 |  | 口头 |"
            )
            for s in sections
        ]
    original = sorted(lint_errors(head + "".join(sections), for_execution))
    shuffled = sorted(lint_errors(head + "".join(sections[i] for i in order), for_execution))
    assert shuffled == original
    assert bool(original) == break_it


# invariant [TESTED on the three one-line forms; COUNTEREXAMPLE; latent (no plan uses a block list
# today) for the YAML block list]: an upstream
# plan named in `after:` is always checked (L12), however the list is written. The YAML block-list
# form parses to an empty list, so a missing or unfinished upstream plan is silently accepted.
@pytest.mark.parametrize(
    "after",
    [
        "after: 2026-01-01-no-such-plan",
        "after: [2026-01-01-no-such-plan]",
        "after: 2026-01-01-no-such-plan, 2026-01-02-also-missing",
        pytest.param(
            "after:\n  - 2026-01-01-no-such-plan",
            marks=pytest.mark.xfail(
                strict=True,
                raises=AssertionError,
                reason="counterexample: a YAML block list under after: is read as no upstream plan, L12 never runs",
            ),
        ),
    ],
)
def test_upstream_plans_are_checked_in_every_list_form(after: str) -> None:
    text = PLAN_FIXTURE.replace("status: ready", f"status: ready\n{after}")
    assert any(e.startswith("[L12]") and "2026-01-01-no-such-plan" in e for e in lint_errors(text))


# invariant [TESTED for CRLF; COUNTEREXAMPLE; latent (no plan is saved with a BOM today) for a UTF-8
# BOM]: how the file is saved does not change
# the verdict. Read the way main() reads it (utf-8 text mode), CRLF line endings are transparent,
# but a BOM hides the front matter and a valid plan fails with "frontmatter 缺 type: plan".
@pytest.mark.parametrize(
    "encode",
    [
        pytest.param(lambda text: text.replace("\n", "\r\n").encode("utf-8"), id="crlf"),
        pytest.param(
            lambda text: codecs.BOM_UTF8 + text.encode("utf-8"),
            id="utf8-bom",
            marks=pytest.mark.xfail(
                strict=True,
                raises=AssertionError,
                reason="counterexample: a plan saved with a UTF-8 BOM fails L1/L2 although its content is valid",
            ),
        ),
    ],
)
def test_plan_verdict_does_not_depend_on_how_the_file_was_saved(
    encode: Callable[[str], bytes],
) -> None:
    with tempfile.TemporaryDirectory() as raw:
        path = Path(raw) / "plan.md"
        path.write_bytes(encode(PLAN_FIXTURE))
        assert lint_errors(path.read_text(encoding="utf-8")) == lint_errors(PLAN_FIXTURE) == []


# ══ workflow_doctor.py ════════════════════════════════════════════════════

# where a generated `cd <dir> && …` lands, decided here and not by the code under test
WORKING_DIRS = {
    "": "inside",
    ".": "inside",
    "backend": "inside",
    "AutoTest": "inside",
    "backend/../docs": "inside",
    "no_such_dir": "missing",
    "..": "outside",
    "/tmp": "outside",
    "backend/../..": "outside",
}
TOOLS = {"git": True, "sh": True, "definitely-not-a-tool-xyz": False}  # on PATH or not
KNOWN_REPORTERS = {"default", "minimal"}
REPORTER_FLAGS = {  # flag as written -> the reporter it selects (None: no flag)
    "": None,
    "--reporter=basic": "basic",
    "--reporter minimal": "minimal",
    "--reporter=default": "default",
    "--reporter  json": "json",
}
COMMAND = st.tuples(
    st.sampled_from(sorted(WORKING_DIRS)),
    st.sampled_from(sorted(TOOLS)),
    st.lists(
        st.sampled_from(["-q", "run", "vitest", "tests/test_x.py", "'quoted arg'"]), max_size=3
    ),
    st.sampled_from(sorted(REPORTER_FLAGS)),
)


def _expected_finding(cwd: str, tool: str, arguments: list[str], reporter_flag: str) -> str | None:
    if WORKING_DIRS[cwd] != "inside":
        return "CMD_CWD"
    if not TOOLS[tool]:
        return "CMD_TOOL"
    reporter = REPORTER_FLAGS[reporter_flag]
    if "vitest" in arguments and reporter is not None and reporter not in KNOWN_REPORTERS:
        return "VITEST_REPORTER"
    return None


# invariant [TESTED]: every verification command of a plan gets exactly the verdict its text calls
# for, and never more than one — a working directory outside the repository or missing is refused
# (CMD_CWD) before anything else, then an unknown tool (CMD_TOOL), then a Vitest reporter that is
# not available (VITEST_REPORTER); anything else passes. The summary is consistent: one invalid
# command per finding, the rate is their ratio, and the exit code is 1 exactly when there is one.
@PROPERTY
@given(commands=st.lists(COMMAND, max_size=6))
def test_command_checks_give_one_expected_verdict_and_a_consistent_summary(
    commands: list[tuple[str, str, list[str], str]],
) -> None:
    report = DOCTOR.Report()
    expected = []
    for cwd, tool, arguments, reporter_flag in commands:
        command = (f"cd {cwd} && " if cwd else "") + " ".join([tool, *arguments, reporter_flag])
        before = len(report.findings)
        report.command_count += 1
        DOCTOR.check_command(command.strip(), repo=ROOT, reporters=KNOWN_REPORTERS, report=report)
        verdict = _expected_finding(cwd, tool, arguments, reporter_flag)
        assert [finding.code for finding in report.findings[before:]] == (
            [verdict] if verdict else []
        ), command
        expected.append(verdict)
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        exit_code = report.render(as_json=True)
    payload = json.loads(out.getvalue())
    invalid = sum(verdict is not None for verdict in expected)
    assert (payload["commands"], payload["invalid_commands"], payload["errors"]) == (
        len(commands),
        invalid,
        invalid,
    )
    assert payload["invalid_command_rate"] == (invalid / len(commands) if commands else 0.0)
    assert exit_code == (1 if invalid else 0)


# invariant [COUNTEREXAMPLE; latent, needs a mistyped command in a plan]: the same totality for
# commands a plan author can mistype. The `cd`
# part is split with shlex outside the try block: an unbalanced quote raises ValueError and an
# empty directory raises IndexError, so the preflight dies with a traceback instead of CMD_PARSE.
@pytest.mark.xfail(
    strict=True,
    raises=(ValueError, IndexError),
    reason='counterexample: check_command crashes on `cd "dir && …` (ValueError) and `cd  && …` (IndexError)',
)
@pytest.mark.parametrize(
    "command", ['cd "frontend && pnpm test', "cd 'backend && uv run pytest -q", "cd  && ls"]
)
def test_command_check_reports_a_malformed_cd_instead_of_raising(command: str) -> None:
    report = DOCTOR.Report()
    DOCTOR.check_command(command, repo=ROOT, reporters=set(), report=report)
    assert report.invalid_command_count == 1


# ══ plan_case_trace.py ════════════════════════════════════════════════════

PLAN_STEM = "2026-11-13-epic-1"
TRACE_ROW = st.fixed_dictionaries(
    {
        "req": st.sampled_from([PLAN_STEM, PLAN_STEM, "other-plan", ""]),
        "ids": st.lists(st.sampled_from(["A1", "A2", "A3", "A10", "A12"]), max_size=3, unique=True),
        "marker": st.sampled_from(["对应验收：", "对应验收:", "对应验收： "]),
        "separator": st.sampled_from(["、", ",", "，", " ", "和", "、 "]),
        "prefix": st.sampled_from(["", "PRD R2；", "见验收 A3 的说明。"]),
        "suffix": st.sampled_from(["", "。", "（主流程）", "；其余手工"]),
    }
)


def _trace_note(row: dict[str, Any]) -> str:
    traced = f"{row['marker']}{row['separator'].join(row['ids'])}" if row["ids"] else ""
    return f"{row['prefix']}{traced}{row['suffix']}"


# invariant [TESTED]: tracing conserves acceptance items — against the fixture plan (A1..A3), for any
# case table: `missing` is exactly the plan's items no row of this plan traces (in plan order),
# `extras` are exactly this plan's rows that trace nothing, the total counts this plan's rows only,
# rows of other plans never cover anything, and an id is never matched by a longer one (A1 vs A10).
@SLOW_PROPERTY
@given(rows=st.lists(TRACE_ROW, max_size=6))
def test_case_trace_conserves_acceptance_items(rows: list[dict[str, Any]]) -> None:
    with tempfile.TemporaryDirectory() as raw:
        repo = Path(raw)
        cases = repo / "AutoTest/modules/demo/feat/cases"
        cases.mkdir(parents=True)
        with (cases / "manual-test-cases-cn.csv").open("w", newline="", encoding="utf-8") as fh:
            writer = csv.writer(fh)
            writer.writerow(workflow_tools.PlanCaseTraceTest.HEADER)
            for i, row in enumerate(rows, 1):
                writer.writerow(
                    [f"DEMO-FT-{i:03d}", row["req"], "", "", f"场景{i}"]
                    + [""] * 10
                    + [_trace_note(row)]
                )
        plan = repo / f"docs/work/plans/{PLAN_STEM}.md"
        plan.parent.mkdir(parents=True)
        plan.write_text(
            PLAN_FIXTURE.replace(
                "date: 2026-11-13", "date: 2026-11-13\ncases: AutoTest/modules/demo"
            ),
            encoding="utf-8",
        )
        missing, extras, total = CASE_TRACE.check(plan, repo)

    mine = [row for row in rows if row["req"] == PLAN_STEM]
    covered = {aid for row in mine for aid in row["ids"]}
    assert missing == [aid for aid in ["A1", "A2", "A3"] if aid not in covered]
    assert len(extras) == sum(1 for row in mine if not row["ids"])
    assert total == len(mine)


# ══ vj-compound/validate-frontmatter.py ═══════════════════════════════════

VALUE_TAIL = st.text(alphabet=st.sampled_from(list("ab1 #:-.")), max_size=10)


def _frontmatter_verdict(values: list[str]) -> tuple[int, dict[str, Any] | None]:
    """(validator exit code, what PyYAML reads — None when it raises loudly)."""
    yaml = pytest.importorskip("yaml")
    body = "".join(f"k{i}: {value}\n" for i, value in enumerate(values))
    with tempfile.TemporaryDirectory() as raw:
        doc = Path(raw) / "doc.md"
        doc.write_text(f"---\n{body}---\n\n# Title\n", encoding="utf-8")
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            code = FRONTMATTER.main(["validate-frontmatter.py", str(doc)])
    try:
        return code, yaml.safe_load(body)
    except yaml.YAMLError:
        return code, None


# invariant [TESTED]: the validator's promise — front matter it passes is not silently misread. For
# top-level `key: value` lines whose value starts with a letter: whenever the validator says OK, a
# strict YAML parser either rejects the document loudly or reads back every value exactly as written.
@PROPERTY
@given(
    values=st.lists(
        st.builds(
            lambda head, tail: (head + tail).strip(), st.sampled_from(["a", "b"]), VALUE_TAIL
        ),
        min_size=1,
        max_size=3,
    )
)
def test_frontmatter_the_validator_passes_is_read_back_intact(values: list[str]) -> None:
    code, parsed = _frontmatter_verdict(values)
    assume(code == 0 and parsed is not None)
    assert parsed == {f"k{i}": value for i, value in enumerate(values)}


# invariant [COUNTEREXAMPLE; latent, no docs/solutions file holds such a value today]: the same
# promise for a value that starts with `#` (an issue reference
# such as `title: #123 login fails`). Check 2 looks for whitespace-then-# inside the stripped value,
# so the `#` right after the colon is missed: the validator prints OK and YAML reads the value as null.
@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="counterexample: `key: #123 …` passes the validator but YAML reads it as null (silent data loss)",
)
@PROPERTY
@given(
    values=st.lists(
        st.builds(lambda tail: ("#" + tail).strip(), VALUE_TAIL), min_size=1, max_size=3
    )
)
def test_frontmatter_value_starting_with_hash_is_not_silently_dropped(values: list[str]) -> None:
    code, parsed = _frontmatter_verdict(values)
    assume(code == 0 and parsed is not None)
    assert parsed == {f"k{i}": value for i, value in enumerate(values)}


# ══ eval harness (vj_eval.py) ═════════════════════════════════════════════

REMOVE_PATTERN = st.sampled_from(
    [
        "a.txt",
        "sub",
        "sub/*",
        "*",
        "**/*.md",
        "link",
        "link/*",
        "../outside",
        "../outside/*",
        "../*",
        "..",
        ".",
        "",
        "sub/..",
        "*/../../outside/keep.txt",
        "{outside}",
        "{outside}/*",
    ]
)


# invariant [TESTED]: a case's setup can only delete inside its own trial worktree. Whatever the
# `remove` globs are — parent traversal, absolute paths, a symlink pointing out of the worktree —
# apply_setup either refuses (RuntimeError) or deletes, and in both cases every file outside the
# worktree and the worktree directory itself are still there afterwards.
@SLOW_PROPERTY
@given(patterns=st.lists(REMOVE_PATTERN, min_size=1, max_size=4))
def test_setup_never_removes_anything_outside_the_worktree(patterns: list[str]) -> None:
    with tempfile.TemporaryDirectory() as raw:
        base = Path(raw).resolve()
        outside, worktree = base / "outside", base / "trial" / "worktree"
        (outside / "nested").mkdir(parents=True)
        (worktree / "sub").mkdir(parents=True)
        for path in (outside / "keep.txt", outside / "nested/keep.md", base / "sibling.md"):
            path.write_text("must survive", encoding="utf-8")
        for path in (worktree / "a.txt", worktree / "sub/b.md", worktree / "sub/c.txt"):
            path.write_text("disposable", encoding="utf-8")
        (worktree / "link").symlink_to(outside, target_is_directory=True)

        with contextlib.suppress(RuntimeError):
            VJ_EVAL.apply_setup(worktree, {"remove": [p.format(outside=outside) for p in patterns]})

        assert worktree.is_dir()
        assert (outside / "keep.txt").read_text(encoding="utf-8") == "must survive"
        assert (outside / "nested/keep.md").is_file()
        assert (base / "sibling.md").is_file()


USAGE = st.fixed_dictionaries(
    {"input_tokens": st.integers(0, 10**6), "output_tokens": st.integers(0, 10**6)},
    optional={
        "cached_input_tokens": st.integers(0, 10**6),
        "reasoning_output_tokens": st.integers(0, 10**6),
    },
)


# invariant [TESTED]: a codex turn's cost is input + output, once — the cached-input and reasoning
# counts are subsets and never change the total, a `total_tokens` field wins when present, and
# only the last turn that reports usage counts.
@PROPERTY
@given(
    turns=st.lists(USAGE, min_size=1, max_size=4), total=st.one_of(st.none(), st.integers(0, 10**7))
)
def test_codex_tokens_count_each_token_once(turns: list[dict[str, int]], total: int | None) -> None:
    last = dict(turns[-1])
    expected = last["input_tokens"] + last["output_tokens"]
    if total is not None:
        last["total_tokens"] = total
        expected = total
    events = [{"type": "turn.completed", "usage": usage} for usage in [*turns[:-1], last]]
    events.append({"type": "item.completed", "item": {"type": "agent_message", "text": "done"}})
    assert VJ_EVAL.extract_tokens("codex", {"events": events}) == expected
    stdout = "\n".join(json.dumps(event) for event in events)
    final, payload = VJ_EVAL.extract_final_message("codex", stdout)
    assert final == "done"
    assert VJ_EVAL.extract_tokens("codex", payload) == expected


# invariant [COUNTEREXAMPLE; latent, needs a bare JSON scalar line in codex output]: runner output
# never crashes the harness (the law behind bug 8125dd6).
# The codex parser skips lines that are not JSON, but a line that is JSON and not an object — a bare
# number, string, null or list printed by the agent's tools — reaches `event.get` and raises.
@pytest.mark.xfail(
    strict=True,
    raises=AttributeError,
    reason="counterexample: extract_final_message('codex', …) raises on an output line that is a JSON scalar or list",
)
@pytest.mark.parametrize("line", ["0", "null", '"done"', "[1, 2]", "true"])
def test_codex_parser_skips_json_lines_that_are_not_events(line: str) -> None:
    event = json.dumps(
        {"type": "item.completed", "item": {"type": "agent_message", "text": "final answer"}}
    )
    final, _payload = VJ_EVAL.extract_final_message("codex", f"{line}\n{event}\n")
    assert final == "final answer"
