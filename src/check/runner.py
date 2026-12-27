"""Run the tests on both sides, repeat what fails, and hand the results to ``decide``."""

from __future__ import annotations

import contextlib
import functools
import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from src.agents.testrun import pytest_command
from src.check import decide as d
from src.check import edits
from src.check import project as pj

if TYPE_CHECKING:
    from src.check.part import Part

PLUGIN_DIR = Path(__file__).resolve().parent / "plugin"
PREFIX = "blastradius-check-"
SUITE = "the whole test suite"


# ---- the private work area --------------------------------------------------------------------------------------
def _lock(path: Path):
    """An exclusive lock on ``path``, or None when a live check holds it."""
    import fcntl

    handle = open(path, "a")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None
    return handle


def clean_leftovers(root: Path) -> int:
    """Delete work areas of this user whose check was killed. A live check holds a lock and is left alone."""
    removed = 0
    for area in sorted(root.glob(PREFIX + "*")):
        try:
            info = area.lstat()
        except OSError:
            continue
        if area.is_symlink() or not area.is_dir() or info.st_uid != os.getuid():
            continue
        if not (area / "lock").exists():
            if time.time() - info.st_mtime < 3600:      # may be starting up right now
                continue
        else:
            handle = _lock(area / "lock")
            if handle is None:
                continue
            handle.close()
        shutil.rmtree(area, ignore_errors=True)
        removed += 1
    return removed


@contextlib.contextmanager
def work_area(top: Path) -> Iterator[Path]:
    """A temporary folder only this user can read, deleted however the check ends."""
    root = Path(tempfile.gettempdir()).resolve()
    if root == top or top in root.parents:
        raise pj.CannotCheck("The temporary folder is inside your project, so copies can't be kept apart from it.")
    clean_leftovers(root)
    area = Path(tempfile.mkdtemp(prefix=PREFIX, dir=root))       # mode 0700
    handle = _lock(area / "lock")
    try:
        yield area
    finally:
        _remove(area)
        if handle:
            handle.close()


def _remove(folder: Path) -> None:
    """Delete a copy, also when a test left read-only folders in it."""
    shutil.rmtree(folder, ignore_errors=True)
    if folder.exists():
        for here, _, _ in os.walk(folder):
            with contextlib.suppress(OSError):
                os.chmod(here, 0o700)
        shutil.rmtree(folder, ignore_errors=True)


# ---- one run ----------------------------------------------------------------------------------------------------
@dataclass
class Run:
    """What one pytest process reported."""

    exit_code: int | None = None
    timed_out: bool = False
    items: set[str] | None = None                       # None: pytest never finished finding the tests
    results: dict[str, dict] = field(default_factory=dict)
    loads: dict[str, dict] = field(default_factory=dict)
    last_started: str | None = None                     # the test that was running when the process ended
    ended: bool = False
    outside: list[tuple[str, str]] = field(default_factory=list)      # (code | read | child, what)
    blocked: list[str] = field(default_factory=list)
    output: str = ""
    patterns: list[str] = field(default_factory=list)                 # how the project names its test files
    files: set[str] = field(default_factory=set)        # when only these were asked for: the files with tests
    seconds: float = 0.0
    only: tuple[str, ...] = ()                          # the tests that were asked for, when not whole files
    hung: float = 0.0                                   # how long the test in ``last_started`` had been running

    @property
    def complete(self) -> bool:
        """pytest reached its normal end and every test it found reported a result."""
        return self.ended and self.items is not None and self.items <= self.results.keys()

    @property
    def refused_to_start(self) -> bool:
        """pytest gave up by itself before it could run anything."""
        return self.items is None and not self.timed_out and self.exit_code is not None

    @functools.cached_property
    def _failed_loads(self) -> list[tuple[str, dict]]:
        return [(i, e) for i, e in self.loads.items() if e["state"] in (d.FAIL, d.BLOCKED)]

    def bad_load(self, test_id: str) -> dict | None:
        """The failed load (of a file, class or folder) that hides this test, if any."""
        return next((e for i, e in self._failed_loads if i != test_id and test_id.startswith((i + "::", i + "/"))), None)

    def state(self, test_id: str, parent: str | None = None) -> str:
        """The state of one test in this run."""
        if test_id in self.results:
            return self.results[test_id]["state"]
        if test_id in self.loads:
            return self.loads[test_id]["state"]
        if parent is not None and parent in self.results:
            return d.GONE
        if self.only and not (test_id + "::").startswith(self.only):
            return d.UNFINISHED                         # it was not asked for
        if self.items is None or (parent or test_id) in self.items:
            return d.UNFINISHED
        bad = self.bad_load(test_id)
        if bad:
            return bad["state"]
        if any(e["state"] == d.SKIP and test_id.startswith((i + "::", i + "/")) for i, e in self.loads.items()):
            return d.SKIP
        return d.GONE


def read_events(path: Path, run: Run, moved: dict[str, str] | None = None) -> None:
    """Fill ``run`` from the plugin's event file. A last line cut off by a kill is ignored.

    ``moved`` maps the old path of a moved test file to its new one: its tests are known by the new path everywhere.
    """
    def known_as(test_id: str) -> str:
        file, sep, rest = test_id.partition("::")
        return (moved or {}).get(file, file) + sep + rest

    child_blocked = False
    for line in path.read_text(encoding="utf-8").splitlines() if path.exists() else ():
        try:
            e = json.loads(line)
        except ValueError:
            continue
        kind = e["e"]
        for key in ("id", "parent"):
            if e.get(key):
                e[key] = known_as(e[key])
        if kind == "items":
            run.items, run.patterns = {known_as(i) for i in e["ids"]}, e["patterns"]
        elif kind == "files":
            run.files = {known_as(f) for f in e["files"]}
        elif kind == "load":
            run.loads[e["id"]] = e
        elif kind == "start":
            run.last_started, run.hung = e["id"], time.monotonic() - e["at"]
        elif kind == "done":
            if child_blocked and e["state"] == d.FAIL:
                e["state"] = d.BLOCKED          # which test a child process belonged to can't be known for sure
            if e["id"] in run.results and run.results[e["id"]]["state"] != e["state"]:
                e["state"] = d.RERUN
            run.results[e["id"]] = e
            if e["id"] == run.last_started:
                run.last_started = None
        elif kind == "blocked":
            run.blocked.append(e["path"])
            child_blocked |= e["child"]
        elif kind == "outside":
            run.outside.append((e["kind"], e["path"]))
        elif kind == "end":
            run.ended = True


def _why_not_started(output: str) -> str:
    lines = [ln.strip() for ln in output.splitlines() if ln.strip()]
    errors = [ln for ln in lines if ln.startswith(("E ", "ERROR", "ImportError")) or "rror:" in ln]
    return ((errors or lines or ["no output"])[-1]).removeprefix("E ").strip()[:300]


@dataclass
class Settings:
    """Options of one check."""

    timeout: float = 600.0
    total_timeout: float = 2400.0
    progress: Callable[[str], None] = lambda text: None
    related: list[str] | None = None        # not None: don't try the whole suite, and run these test files first
    order: str = "related"                  # for the exam only: "alphabetical" is what the order is compared with, and
    fill: bool = False                      # this goes on with tests that have no link to the change until time is up


class Side:
    """The old code, the new code, or the new code with the old tests. Every run gets its own fresh copy."""

    def __init__(self, label: str, clean: Path, area: Path, name: str, folder: str, imports: list[str],
                 names: set[str], cmp: pj.Comparison, python: pj.UserPython, old_tests: bool = True) -> None:
        self.moved = dict(cmp.moved) if old_tests else {}      # new path -> the path this side has a moved test file at
        self.label, self.clean, self.area, self.name, self.folder = label, clean, area, name, folder
        self.imports, self.names, self.cmp, self.python = imports, names, cmp, python
        self.count = 0

    def _env(self, root: Path, here: Path, only: tuple[str, ...], listing: bool) -> dict[str, str]:
        env = {k: v for k, v in os.environ.items()
               if not k.startswith("GIT_") and k not in ("PYTHONHOME", "__PYVENV_LAUNCHER__", "PYTEST_CURRENT_TEST")}
        top, prefix = self.cmp.top, self.python.prefix
        old_path = [p for p in env.get("PYTHONPATH", "").split(os.pathsep) if p]
        moved = []
        for p in old_path:
            real = Path(p).resolve()
            moved.append(str(root / real.relative_to(top)) if real == top or top in real.parents else p)
        # Only the plugin folder is added besides the copy: BlastRadius's own ``src`` must stay out of reach.
        env["PYTHONPATH"] = os.pathsep.join([str(PLUGIN_DIR), *(str(root / f) for f in self.imports), *moved])
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        ours = Path(pj.sys.prefix).resolve()
        path = [p for p in env.get("PATH", "").split(os.pathsep)
                if p and (prefix == ours or Path(p).resolve() != ours / "bin")]
        env["PATH"] = os.pathsep.join([str(Path(self.python.path).parent), *path])
        env.pop("VIRTUAL_ENV", None)
        if (prefix / "pyvenv.cfg").exists():
            env["VIRTUAL_ENV"] = str(prefix)
        real_places = {str(top), str(Path(pj.git(top, "rev-parse", "--path-format=absolute", "--git-common-dir")).resolve())}
        source = self.python.source
        env["BR_CHECK_MAIN"] = "1"
        # In a file: one environment variable holds at most 128 KiB, and a change can have thousands of files.
        env["BR_CHECK"] = str(here / "config")
        (here / "config").write_text(json.dumps({
            "events": str(here / "events"), "root": str(root), "real": sorted(real_places), "prefix": str(prefix),
            "other_sources": [source] if source and source != str(top) else [], "names": sorted(self.names),
            "changed": sorted(str(top / p) for p in self.cmp.changed), "installed": self.python.installed, "only": only, "listing": listing,
            "homes": [str(top), *([source] if source and source != str(top) else [])]}, ensure_ascii=False),
            encoding="utf-8", errors="backslashreplace")     # a name that is not valid text, as an escape Python reads
        return env

    def _command(self, here: Path, files: list[str] | None) -> list[str]:
        settings = os.environ.get("PYTEST_ADDOPTS", "") + "".join(
            f.read_text(encoding="utf-8", errors="replace") for n in ("pyproject.toml", "pytest.ini", ".pytest.ini",
                                                                      "setup.cfg", "tox.ini")
            if (f := self.clean / self.folder / n).is_file())
        cmd = [*pytest_command(self.python.path), "-p", "br_check_plugin", "--maxfail=0",
               "--continue-on-collection-errors", "-o", f"cache_dir={here / 'cache'}", f"--basetemp={here / 't'}"]
        off = "PYTEST_DISABLE_PLUGIN_AUTOLOAD" in os.environ
        if "pytest-xdist" in self.python.plugins and not off and "no:xdist" not in settings:
            cmd += ["-n", "0"]
        if "pytest-cov" in self.python.plugins and not off and "no:cov" not in settings \
                and "no:pytest_cov" not in settings:
            cmd += ["--no-cov"]
        if self.count > 1 or self.label == "edits":
            # Python's own error text: pytest's takes ten times as long to write when hundreds of tests fail. Only a side's
            # first run needs that longer text (see _doubts); from repeats only the state and the message are used.
            cmd += ["--tb=native"]
        return cmd + ([os.path.relpath(f, self.folder) for f in files] if files is not None else [])

    def run(self, files: list[str] | None, timeout: float, extra: list[str] = (), only: tuple[str, ...] = (),
            listing: bool = False) -> Run:
        """One pytest process in a fresh copy.

        Args:
            files: Test files relative to the project's top; None runs the whole suite.
            timeout: Seconds before the process and everything it started is killed.
            extra: Files of the new side to add to this copy where they do not exist.
            only: Run just these tests of the files, each given as its id and ``::``.
            listing: Only find the files with tests.
        """
        if files is not None:
            files = [self.moved.get(f, f) for f in files]
            files = [f for f in files if (self.clean / f).is_file()]
            if not files:
                return Run(exit_code=5, items=set(), ended=True)
        self.count += 1
        here = self.area / f"{self.label}{self.count}"
        root = here / self.name
        here.mkdir()
        shutil.copytree(self.clean, root, symlinks=True)
        for f in extra:
            if pj.through_link(root, f) or not os.path.lexists(root / f):
                pj.put(self.cmp.top / f, root, f)
        cwd = root / self.folder
        cwd.mkdir(parents=True, exist_ok=True)
        run = Run(only=only)
        only = tuple(self.moved.get(f, f) + sep + rest for f, sep, rest in (o.partition("::") for o in only))
        proc, started = None, time.monotonic()
        try:
            with open(here / "output", "wb") as out:
                proc = subprocess.Popen(self._command(here, files) + (["--collect-only"] if listing else []), cwd=cwd,
                                        env=self._env(root, here, only, listing), stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, start_new_session=True)
                try:
                    run.exit_code = proc.wait(timeout)
                except subprocess.TimeoutExpired:
                    run.timed_out = True
        finally:
            if proc is not None:
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(proc.pid, signal.SIGKILL)         # and whatever the tests left running
                proc.wait()
        run.seconds = time.monotonic() - started
        read_events(here / "events", run, {old: new for new, old in self.moved.items()})
        with open(here / "output", "rb") as fh:
            fh.seek(max(0, os.path.getsize(here / "output") - 20000))
            run.output = fh.read().decode("utf-8", "replace").replace(str(root), "<project>")
        if not run.timed_out and not run.ended and run.last_started and run.last_started not in run.results:
            run.results[run.last_started] = {"state": d.FAIL, "message": "stopped Python while it was running",
                                             "text": "", "error": "crash", "parent": None}
        _remove(here)
        return run


# ---- the whole check --------------------------------------------------------------------------------------------
_FAILISH = {d.FAIL, d.BLOCKED, d.RERUN}
_WORKED = {d.PASS, d.XPASS}


def _file(test_id: str) -> str:
    return test_id.partition("::")[0]


class Check:
    """Runs both sides and collects one ``Case`` per test."""

    def __init__(self, cmp: pj.Comparison, old: Side, new: Side, settings: Settings, copies: pj.Copies,
                 edits_side: Callable[[dict[str, str]], Side] | None = None) -> None:
        self.cmp, self.old, self.new, self.settings, self.copies = cmp, old, new, settings, copies
        self.edits_side = edits_side                # makes the side with the new code and the old tests
        self.mixed: Side | None = None
        self.crossed: list[Run] = []                # its runs
        self.linked: set[str] = set()               # changed files pytest knows by another path (see edits.behind_links)
        self.only_new_tests = False                 # the tests' side of the change is nothing but new files with tests in them
        self.ignored: list[str] = []                # files of tests whose changes git can't show (see edits.ignored_files)
        self.files: dict[str, str] | None = None    # the changed files that may belong to the tests (see edits.sort_files)
        self.deadline = time.monotonic() + settings.total_timeout
        self.out_of_time = False
        self.before: list[Run] = []
        self.now: list[Run] = []
        self.full: list[Run] = []
        self.confirmed: dict[str, tuple] = {}       # clear answers from the shorter runs, kept if time runs out
        self.untrusted: list[str] = []
        self.unfinished: list[str] = []
        self.too_slow = False                       # the whole suite can't be run on both sides in the time there is
        self.group: list[str] | None = None         # the test files this is about, when it isn't about all of them
        self.known: set[str] = set()                # then: every file with tests, in the group or not
        self.listing = False                        # only find the files with tests

    def _run(self, side: Side, files: list[str] | None, what: str, extra: list[str] = (), share: float = 1.0,
             only: tuple[str, ...] = ()) -> Run:
        """One run, for at most this ``share`` of the time that is left. ``files`` None: everything this check is about."""
        left = self.deadline - time.monotonic()
        if left <= 0:
            self.out_of_time = True
            return Run()
        self.settings.progress(what + ("" if side is self.mixed else f" ({'old' if side is self.old else 'new'} code)"))
        limit = min(left * share, self.settings.timeout)
        more = {k: v for k, v in (("only", only), ("listing", self.listing)) if v}
        run = side.run(self.group if files is None else files, limit, extra, **more)
        if run.timed_out and limit < self.settings.timeout:
            self.out_of_time = True
        if files is None and side is not self.mixed:
            self.full.append(run)
        return run

    # -- the old tests on the new code
    def _try_old_tests(self) -> None:
        """One run of the whole suite, when a changed file belongs to the tests. Like with like: both others ran in full too."""
        runs = (self.now[0], self.before[0])
        with_tests = {_file(i) for r in runs for i in r.items or ()} | {i for r in runs for i, e in r.loads.items() if e["state"] == d.FAIL}
        with_tests |= self.known
        now_tests = {_file(i) for i in runs[0].items or ()} | {f for f in self.known if self.cmp.changed.get(f) != "D"}
        patterns = [p for r in runs for p in r.patterns]
        edits.keep_moved_tests(self.cmp, with_tests, patterns)
        self.linked = edits.behind_links(self.cmp, self.copies, with_tests)
        self.ignored = edits.ignored_files(self.cmp, self.copies, with_tests)
        self.files = edits.sort_files(self.cmp, self.copies, with_tests, self.linked, {i for r in runs for i in r.items or ()}, patterns)
        self.only_new_tests = all(self.cmp.changed[p] == "A" and p in with_tests for p, kind in self.files.items() if kind == edits.BACK)
        if self.group is None:
            asked = all(r.complete for r in runs)
        else:                                            # an edited test file changes nothing for a group it isn't in
            asked = any(kind == edits.BACK and (p in self.group or p not in self.known) for p, kind in self.files.items())
        if self.edits_side and asked and edits.worth_a_run(self.cmp, self.files, with_tests, now_tests):
            self.mixed = self.edits_side(self.files)
            self.crossed = [self._run(self.mixed, None, "Running the old tests on the new code", share=1.0 if self.group is None else 0.5)]

    def _old_test(self, test_id: str, parent: str | None) -> tuple[str, ...]:
        """States of the old version of a test on the new code. Empty: not tried, or told once for all (``_edit_cases``)."""
        if not self.crossed or self._crossed_failed() or self.crossed[0].bad_load(test_id):
            return ()
        states = tuple(r.state(test_id, parent) for r in self.crossed)
        if self.only_new_tests and set(states) == {d.PASS, d.FAIL}:
            return ()                                    # shaky by itself: new test files could only have hidden a steady failure
        # When its file did not load before, a test that is not in the old file is simply new.
        return () if states[0] == d.UNFINISHED or states[0] == d.GONE and self.before[0].bad_load(test_id) else states

    def _crossed_failed(self) -> str:
        """Why the old tests could not be run on the new code at all; empty when they could."""
        for r in self.crossed:
            if r.outside:
                return f"they use {r.outside[0][1]}, which is not part of the new version"
        return _why_not_started(self.crossed[0].output) if self.crossed and self.crossed[0].refused_to_start else ""

    # -- which tests need three runs
    def _parents(self) -> dict[str, str | None]:
        """Every test seen in a whole-suite or repeat run, with the test a subtest belongs to."""
        seen: dict[str, str | None] = {}
        for run in self.before + self.now:
            for i, e in run.results.items():
                seen[i] = e.get("parent")
            for i in run.items or ():
                seen.setdefault(i, None)
            for i, e in run.loads.items():
                if e["state"] in (d.FAIL, d.BLOCKED):
                    seen.setdefault(i, None)
        return seen

    @staticmethod
    def _needs_repeats(b: str, n: str) -> bool:
        return bool({b, n} & _FAILISH) or (b in _WORKED and n not in _WORKED | {d.UNFINISHED})

    def _pairs(self) -> dict[str, tuple[tuple[str, ...], tuple[str, ...]]]:
        return {i: (tuple(r.state(i, p) for r in self.before), tuple(r.state(i, p) for r in self.now))
                for i, p in self._parents().items()}

    def _candidates(self) -> set[str]:
        return {i for i, (b, n) in self._pairs().items()
                if any(self._needs_repeats(b[k], n[k]) for k in range(max(len(b), len(n))))} | self._maybe_hidden()

    def _maybe_hidden(self) -> set[str]:
        """Tests that pass now, but whose old version did not pass every time on the new code."""
        parents = self._parents() if self.crossed else {}
        return {i for i, (b, n) in (self._pairs().items() if self.crossed else ())
                if d.classify_edit(b, n, self._old_test(i, parents[i])) != d.OK}

    def _repeat(self, files: list[str] | None, what: str, only: tuple[str, ...] = ()) -> None:
        """Runs 2 and 3 of both sides, after new, old: old, new, new, old.

        Not strictly in turns: a test that flips every time it runs would then always pass on one side and always
        fail on the other, and look like a clean break.
        """
        order = [(self.old, self.before, 2), (self.new, self.now, 2), (self.new, self.now, 3), (self.old, self.before, 3)]
        if self._maybe_hidden():
            order[2:2] = [(self.mixed, self.crossed, 2), (self.mixed, self.crossed, 3)]
        for n, (side, runs, k) in enumerate(order):
            # A group must leave something for the runs that follow, in case a test hangs.
            share = 1.0 if self.group is None else min(1.0, 2 / (len(order) - n))
            runs.append(self._run(side, files, f"{what}, {k} of 3" + (" (old tests on the new code)" if side is self.mixed else ""),
                                  share=share, only=only))

    def _drop_what_did_not_start(self) -> tuple[str, ...]:
        """After a first run that was cut off: keep the files it got to, and return what the old code should run of them."""
        run = self.now[0]
        there = {_file(i) for i in run.items or ()}
        begun = [*run.results, *([run.last_started] if run.last_started else [])]
        others = {i for i, e in run.loads.items() if e["state"] in _FAILISH} | {f for f in self.group if f not in there}
        self.group = [f for f in self.group if f in {_file(i) for i in begun} | others] if run.items is not None else []
        return tuple(sorted(f"{i}::" for i in {*begun, *others}))

    def _cannot_fit(self) -> bool:
        """Whether the first run shows that the old code's run can't end in time as well.

        The old code doesn't have the test files that are new, and is given a fifth less time than the new code took for the
        others: the second run is often a little quicker.
        """
        run = self.now[0]
        new_files = sum(e.get("took", 0) for i, e in run.results.items() if self.cmp.changed.get(_file(i)) == "A")
        return run.timed_out or (run.seconds - new_files) * 0.8 > self.deadline - time.monotonic()

    def _share_of_the_first_run(self) -> float:
        """How much of the time the new code's run may take.

        From 5/9 on ``_cannot_fit`` is true however the run ends: 0.8 x 5/9 is the 4/9 that is left then. Only tests in
        new files can change that, because the old code doesn't have them. How many tests are done by then is no reason to stop
        earlier: when a few slow tests come before a thousand quick ones, a suite that fits looks hopeless for a long time.
        """
        if self.group is not None:
            return 1 / 3
        return 2 / 3 if self.listing or "A" in self.cmp.changed.values() else 5 / 9

    def _that_fit(self, wanted: set[str]) -> set[str]:
        """Of a group's tests that need repeats, those that can be repeated in the time left: at least one, all if they fit.

        One confirmed break is enough for an answer. Tests that worked before and fail now go first, then the quickest.
        """
        firsts, pairs, parents = (self.before[0], self.now[0]), self._pairs(), self._parents()

        def took(i: str) -> float:
            return max(r.results.get(parents[i] or i, {}).get("took") or 0.0 for r in firsts)

        start = max(r.seconds - sum(e.get("took") or 0.0 for e in r.results.values()) for r in firsts)
        runs = 6 if self._maybe_hidden() else 4
        left = (self.deadline - time.monotonic()) / runs - start
        chosen: set[str] = set()
        for i in sorted(wanted, key=lambda i: (not (pairs[i][0][0] in _WORKED and pairs[i][1][0] in _FAILISH), took(i), i)):
            left -= took(i)
            if chosen and left < 0:
                break
            chosen.add(i)
        return chosen

    def run_all(self) -> None:
        """Both suites once, then the repeats."""
        what = "Finding the test files" if self.listing else "Running all tests" if self.group is None else "Running the most related tests"
        self.now = [self._run(self.new, None, what, share=self._share_of_the_first_run())]
        self.too_slow = self.group is None and not self.listing and self._cannot_fit()
        if self.too_slow or self.listing and not self.now[0].refused_to_start:
            self.before = [Run()]
            return
        done = self._drop_what_did_not_start() if self.group is not None and self.now[0].timed_out else ()
        self.before = [self._run(self.old, None, what, share=1.0 if self.group is None else 0.5, only=done)]
        if self.now[0].refused_to_start or self.before[0].refused_to_start:
            if not self.before[0].refused_to_start and self.before[0].items is not None:
                self._repeat(None, "The tests did not start; trying again")
            return
        if self.now[0].items is None or self.before[0].items is None:
            return
        self._try_old_tests()
        wanted = self._candidates()
        if not wanted:
            return
        if self.group is not None:
            # Only the tests in question, not their whole files. One that depends on the others gives another result then,
            # so it is never blamed.
            parents, there = self._parents(), {_file(i) for i in wanted}
            if there <= set(self.group):
                wanted = self._that_fit(wanted)
                there = {_file(i) for i in wanted}
                self._repeat([f for f in self.group if f in there], "Repeating failing tests",
                             tuple(sorted({(parents[i] or i) + "::" for i in wanted})))
            else:
                self._repeat(None, "Repeating failing tests")            # a whole folder of tests can't be loaded
            return
        files = sorted({_file(i) for i in wanted})
        first = (self.before[0], self.now[0], self.crossed[:1])
        self._repeat(files, "Repeating failing tests")
        # A test that acts differently in the shorter runs may depend on other tests: only whole-suite runs count then.
        pairs, parents = self._pairs(), self._parents()
        pairs = {i: (*pairs[i], self._old_test(i, parents[i])) for i in pairs}
        fresh = {i for i in self._candidates() - wanted if _file(i) in files}
        changed = {i for i in wanted | fresh if any(len(set(s) - {d.UNFINISHED}) > 1 for s in pairs[i])}
        if changed and not self.out_of_time:
            self.confirmed = {i: pairs[i] for i in wanted - changed}
            self.before, self.now, self.crossed = [first[0]], [first[1]], first[2]
            self._repeat(None, "Results differ, running all tests again")

    # -- turning runs into cases
    def _first(self, runs: list[Run], test_id: str, key: str) -> str:
        for r in runs:
            e = r.results.get(test_id) or r.loads.get(test_id) or r.bad_load(test_id)
            if e and e["state"] in (d.FAIL, d.BLOCKED) and e.get(key):
                return e[key]
        return ""

    def cases(self) -> list[d.Case]:
        """One case per test that could be compared; what could not goes into ``unfinished``."""
        if self.now[0].refused_to_start and self.before[0].items is not None:
            started = [d.FAIL if r.refused_to_start else d.UNFINISHED if r.items is None else d.PASS for r in self.now]
            old = [d.PASS if r.items is not None else d.UNFINISHED for r in self.before]
            return [d.Case(SUITE, tuple(old), tuple(started), _why_not_started(self.now[0].output), kind="suite")]
        parents, pairs = self._parents(), self._pairs()
        full_ids = {i for r in self.full for i in (r.items or set()) | r.results.keys() | r.loads.keys()}
        repeated = self._candidates() if len(self.now) == d.RUNS else set()
        files_only = len(self.now) == d.RUNS and any(r not in self.full for r in self.now)
        back = {p for p, kind in (self.files or {}).items() if kind == edits.BACK}
        cases, not_run, others = [], set(), tuple(sorted(back - set(self.cmp.moved.values())))
        for i, (b, n) in pairs.items():
            o = self._old_test(i, parents[i])
            if i in self.confirmed and d.UNFINISHED in b + n + o:
                b, n, o = self.confirmed[i]
            if i not in full_ids and i not in repeated:
                continue
            if files_only and i not in repeated:
                b, n, o = b[:1], n[:1], o[:1]            # not repeated: one run each, and nothing to blame
            if i in self.now[0].results or i in self.now[0].loads or n[0] != d.UNFINISHED:
                if b[0] == d.UNFINISHED and i not in repeated:
                    not_run.add(i)
                    continue
            elif n[0] == d.UNFINISHED:
                not_run.add(i)
                continue
            parent = parents[i]
            if parent and d.FAIL not in o:
                o = ()                                   # only the test around it says what happened to the old version
            if parent in pairs and not (_FAILISH & set(b + n)) and \
                    d.classify(*pairs[parent])[0] in (d.BROKEN, d.REMOVED):
                continue                                 # the test around this subtest already tells the story
            if any(r.bad_load(i) for r in self.now):
                continue                                 # listed once, as the file that can't be loaded
            is_file = any(i in r.loads and i not in (r.items or ()) for r in self.before + self.now)
            cases.append(d.Case(
                i, b, n, self._first(self.now, i, "message") or self._first(self.before, i, "message"),
                self._first(self.before, i, "error"), self._first(self.now, i, "error"),
                kind="file" if is_file else "test", parent=parent, old_test=o,
                old_message=self._first(self.crossed, i, "message"), edited_files=() if _file(i) in back else others))
        for c in cases:
            if c.kind == "file":
                worked = sum(1 for i, (b, _) in pairs.items() if i.startswith((c.id + "::", c.id + "/")) and b[0] in _WORKED)
                if worked and d.side(c.now) == "fail":
                    c.extra = f"{worked} test{'s' if worked != 1 else ''} in it worked before"
        self._doubts(cases)
        cases += self._edit_cases(pairs)
        if not_run and self.group is None:
            self.unfinished.append(f"{len(not_run)} test{'s' if len(not_run) != 1 else ''} did not get to run on both sides.")
        return cases

    def shared_files(self) -> tuple[str, ...]:
        """Changed files that belong to the tests but hold none now: helpers, settings, snapshots."""
        with_tests = {_file(i) for i in self.now[0].items or ()} | self.known
        return tuple(sorted(p for p, kind in (self.files or {}).items() if kind == edits.BACK and p not in {*with_tests, *self.cmp.moved.values()}))

    def _edit_cases(self, pairs: dict[str, tuple]) -> list[d.Case]:
        """What could not be asked at all: one entry for a file, or for all the old tests, not one per test."""
        def case(name: str, why: str, kind: str = "file") -> d.Case:
            return d.Case(name, (d.PASS,), (d.PASS,), kind=kind, old_test=(d.UNFINISHED,), old_message=why)

        cases = [case(p, "holds code and tests, so the old tests in it can't be run on your new code")
                 for p, kind in (self.files or {}).items() if kind == edits.BOTH and self.cmp.changed[p] == "M"]
        cases += [case(p, "is ignored by git, so what this change did to it can't be seen") for p in self.ignored]
        if not self.crossed:
            return cases
        run, why = self.crossed[0], self._crossed_failed()
        if why:
            return [*cases, case(SUITE, why, "suite")]
        if not run.complete and not (self.group is not None and self.now[0].timed_out):
            during = f" while running {run.last_started}" if run.last_started else ""
            self.unfinished.append(f"The old versions of your edited tests did not finish on your new code (stopped{during}).")
        unloaded = {}
        for i, (b, n) in pairs.items():
            bad = run.bad_load(i)
            if bad and not self.before[0].bad_load(i) and n[0] in _WORKED and b[0] in _WORKED | {d.FAIL, d.XFAIL}:
                unloaded[bad["id"]] = f"its old version can't be loaded on your new code: {bad['message']}"
        return cases + [case(i, why) for i, why in unloaded.items()]

    def _doubts(self, cases: list[d.Case]) -> None:
        """Mark tests that fail on both sides for a reason that may have nothing to do with the old code."""
        both = [c for c in cases if d.classify(c.before, c.now)[0] == d.ALREADY and d.side(c.before) == "fail"]
        if not both:
            return
        packages = pj.dependencies_changed(self.cmp)
        gone_missing = self.copies.left_out
        helped: set[str] = set()
        silent: set[str] = set()
        extra = [f for f in self.cmp.uncommitted if (self.cmp.top / f).is_file() and not pj.through_link(self.cmp.top, f)]
        if extra:
            run = self._run(self.old, sorted({_file(c.id) for c in both}), "Trying the old code with your new files", extra)
            states = {c.id: run.state(c.id, c.parent) for c in both}
            silent = {i for i, s in states.items() if s in (d.UNFINISHED, d.GONE)}
            helped = {i for i, s in states.items() if s not in (d.FAIL, d.BLOCKED)} - silent
            if self.group is None:
                self._note_time()
        for c in both:
            text = self._first(self.before, c.id, "text") + self._first(self.now, c.id, "text")
            skipped = next((s for s in self.copies.skipped if s.rstrip("/") in text), None)
            if packages:
                c.doubt = f"fails on both sides, but this change also edits the packages the project needs ({packages[0]})"
            elif c.id in helped:
                c.doubt = "fails on the old code only because files that were never committed are missing there"
            elif c.id in silent:
                c.doubt = "fails on both sides, and trying the old code with your new files gave no result"
            elif outside := self._missing_outside(text):
                c.doubt = f"fails on both sides, but it looks for {outside}, outside your project, which a copy can't reach that way"
            elif gone_missing:
                c.doubt = f"fails on both sides, but files were too big to copy ({gone_missing[0]})"
            elif skipped:
                c.doubt = f"fails on both sides, but it looks for {skipped}, which is not copied"

    def _missing_outside(self, text: str) -> str | None:
        """Something next to the project that a failing test looked for: the copy has other neighbours.

        Either a file the failure says it could not find, or a path it names that exists for the project, not the copy.
        """
        copy = re.compile(re.escape(str(self.old.area)) + r"/(?:old|new)\d+(?=/|$)")
        for line in text.splitlines():
            for path in re.findall(r"""['"]([^'"]+)['"]""", line):
                at = copy.match(path)
                if not at and not os.path.isabs(path) and not path.startswith(".."):
                    continue
                root = os.path.join(at.group() if at else str(self.old.area / "old1"), self.old.name)
                full = os.path.join(root, self.old.folder, path)
                inner = os.path.relpath(full, root)
                parts = inner.split("/")
                if parts[0] != ".." or set(parts) == {".."} or parts[1] in ("t", "cache"):
                    continue                              # in the copy, a folder around it, or the run's own temporary folder
                real = os.path.normpath(os.path.join(self.cmp.top, inner))
                if "No such file or directory" in line and (at or not os.path.isabs(path)) or os.path.lexists(real) and not os.path.lexists(full):
                    return real
        return None

    def _note_time(self) -> None:
        text = (f"Time ran out after {_minutes(self.settings.total_timeout)}. "
                "To allow more: blastradius check --total-timeout <seconds>")
        if self.out_of_time and text not in self.unfinished:
            self.unfinished.append(text)

    # -- what makes the comparison as a whole worthless or incomplete
    def judge(self) -> None:
        """Fill ``untrusted`` and ``unfinished`` from what the runs reported."""
        for label, runs in (("old", self.before), ("new", self.now)):
            found = [(kind, what) for r in runs for kind, what in r.outside]
            if found:
                kind, what = min(found, key=lambda f: ("code", "read", "child").index(f[0]))
                self.untrusted.append({
                    "code": f"The tests of the {label} code loaded {what}, which is not part of the {label} version",
                    "read": f"The tests of the {label} code read {what} from your real project",
                    "child": f"The tests of the {label} code try to start another Python that can't be watched ({what})",
                }[kind] + ", so old and new can't be told apart.")
        before, now = self.before[0], self.now[0]
        if before.refused_to_start:
            both = " or on the new code" if now.refused_to_start else ""
            self.untrusted.append(f"The tests can't start on the old code{both}: {_why_not_started(before.output)}")
            return
        if self.group is None:
            self.nothing_works()
            self._note_time()
        for label, r in (("new", now), ("old", before)):
            if self.group is not None and r.timed_out:
                continue                                 # the report counts what did not run
            if r.timed_out:
                during = f" while running {r.last_started}" if r.last_started else ""
                self.unfinished.append(f"The tests of the {label} code were stopped after "
                                       f"{_minutes(self.settings.timeout)}{during}.")
            elif not r.complete and not r.refused_to_start and r.exit_code is not None \
                    and (self.group is not None or not self.out_of_time):
                self.unfinished.append(f"The test run of the {label} code ended early.")
        def odd(r: Run) -> int | None:
            failed = any(e["state"] in _FAILISH for e in [*r.results.values(), *r.loads.values()])
            return None if r.exit_code in (0, 5) or r.exit_code == 1 and failed else r.exit_code
        if now.complete and before.complete and odd(now) is not None and odd(now) != odd(before):
            self.unfinished.append("pytest reported a problem on the new code that is not a failing test: "
                                   + _why_not_started(now.output))


    def nothing_works(self) -> None:
        """When no test passes on either side, a failure says nothing about the change."""
        before = self.before[0]
        states = [s for r in self.before + self.now for s in
                  [e["state"] for e in r.results.values()] + [e["state"] for e in r.loads.values() if e["state"] == d.FAIL]]
        if not _WORKED & set(states) and any(e["state"] == d.FAIL for e in [*before.results.values(), *before.loads.values()]):
            self.untrusted.append("Every test fails on both the old and the new code, so the tests probably can't run "
                                  "in a copy of your project.")


def _no_longer_runs(c: d.Case) -> bool:
    """Whether a test said something before this change, or at least existed, and is skipped, excused or gone now."""
    was, now = d.side(c.before), d.side(c.now)
    return now in (d.SKIP, d.XFAIL, d.GONE) and was not in (now, d.GONE, "unclear")


def test_edits(run: Check, decision: d.Decision, cases: list[d.Case]) -> list[dict[str, str]]:
    """For each edited file that belongs to the tests: did the edit hide something?"""
    found = []
    stopped = {_file(c.id) for c in cases if _no_longer_runs(c)}
    everything = any(c.kind == "suite" for c in decision.lists[d.EDIT_UNCLEAR]) or run.crossed and not run.crossed[0].complete
    shared, any_listed = run.shared_files(), decision.lists[d.EDITED] or decision.lists[d.EDIT_UNCLEAR]
    for path in pj.edited_tests(run.cmp, {_file(i) for r in run.full for i in r.items or ()} | run.linked):
        kind = (run.files or {}).get(path)
        if run.files is not None and kind is None:
            continue                                     # code with tests in it, and the tests in it are the same
        # A shared file may be the reason for any of the tests listed.
        lists = {k for k in (d.EDITED, d.EDIT_UNCLEAR) for c in decision.lists[k] if _file(c.id) == path or path in shared or path in c.edited_files}
        if run.untrusted:
            result, note = "not_checked", "could not be checked"
        elif kind == edits.CODE:
            result, note = "treated_as_code", "is not in a folder of tests, so its old version was not tried"
        elif d.EDITED in lists:
            result, note = "listed", "see above"
        elif run.cmp.changed[path] == "D" and d.EDIT_UNCLEAR not in lists:
            result, note = "deleted", "deleted by this change"
        elif d.EDIT_UNCLEAR in lists or everything:
            result, note = "cannot_tell", "can't tell whether this edit hid something"
        elif not run.crossed or run.group is not None and path in run.known and path not in run.group:
            result, note = "not_checked", "its old version was not tried"
        elif any_listed:
            # Its own tests are fine, but what it does while it loads may be the reason for the ones listed.
            result, note = "own_tests_pass", "its own tests also pass in their old version"
        elif path in stopped or stopped and path in shared:
            result, note = "own_tests_pass", "some of its tests no longer run; the ones that pass now also pass in their old version"
        elif run.group is not None and path in shared:
            result, note = "cannot_tell", "hid nothing in the tests that were run; the others may still depend on it"
        else:
            result, note = "hid_nothing", "hid nothing: no test that passes now fails in its old version"
        found.append({"file": path, "result": result, "note": note})
    return found


def _minutes(seconds: float) -> str:
    return f"{seconds:g} seconds" if seconds < 120 else f"{seconds / 60:g} minutes"


@dataclass
class Outcome:
    """Everything the report needs."""

    decision: d.Decision
    cmp: pj.Comparison | None = None
    python: str | None = None
    edits: list[dict[str, str]] = field(default_factory=list)
    notices: list[str] = field(default_factory=list)
    part: Part | None = None                 # set when only a part of the tests was run


def check(start: Path, base: str | None = None, python: str | None = None, settings: Settings | None = None) -> Outcome:
    """Compare the project's tests on the old and the new code.

    Raises:
        project.CannotCheck: When the question can't be answered; the message says why.
    """
    settings = settings or Settings()
    started = time.monotonic()
    cmp = pj.compare(start, base)
    try:
        pj.unsupported(cmp)
        folder = pj.project_folder(start, cmp.top)
        rel = folder.relative_to(cmp.top).as_posix()
        user = pj.find_python(cmp, folder, python)
    except pj.CannotCheck as exc:
        exc.notices = exc.notices or cmp.notices
        raise
    with work_area(cmp.top) as area:
        seen = pj.fingerprint(cmp.top)
        settings.progress("Copying your project")
        copies = pj.make_copies(cmp, area)
        cmp.moved = edits.moved_tests(cmp, copies)
        imports = pj.import_folders(cmp, copies, rel, user)
        names = user.names | pj.provided_names(copies.old, imports) | pj.provided_names(copies.new, imports)
        old, new = (Side(label, clean, area, cmp.top.name, rel, imports, names, cmp, user, label == "old")
                    for label, clean in (("old", copies.old), ("new", copies.new)))

        def edits_side(files: dict[str, str]) -> Side:
            edits.copy_with_old_tests(copies, files, area / "edits")
            return Side("edits", area / "edits", area, cmp.top.name, rel, imports, names, cmp, user)

        def make() -> Check:
            one = Check(cmp, old, new, settings, copies, edits_side)
            one.deadline = started + settings.total_timeout
            return one

        run, part = make(), None
        if settings.related is None:
            run.run_all()
        if settings.related is not None or run.too_slow:
            from src.check.part import run_related
            run, cases, part = run_related(make, run if run.too_slow else None, settings, cmp, copies, started + settings.total_timeout)
        else:
            run.judge()
            cases = run.cases() if not run.untrusted else []
        after = pj.fingerprint(cmp.top)
    moved = sorted(p for p in seen.keys() | after.keys() if seen.get(p) != after.get(p))
    if moved:
        run.untrusted.insert(0, f"Files in your project changed during the check ({moved[0]}"
                             + (f" and {len(moved) - 1} more" if len(moved) > 1 else "") + "). Run it again.")
    ran = {e["state"] for r in run.full for e in [*r.results.values(), *r.loads.values()] if e["state"] != d.SKIP
           and (e["state"] != d.PASS or e in r.results.values())}
    decision = d.decide(cases, cmp.short, untrusted=run.untrusted, unfinished=run.unfinished, tests_ran=bool(ran))
    if part and decision.verdict == d.COULD_NOT_CHECK and part.ran and decision.reasons == [part.reason()]:
        decision.reasons[0] += " Nothing that worked before is broken in those."
    blocked = sorted({p for r in run.before + run.now + run.crossed for p in r.blocked})
    notices = [*cmp.notices, *(f"{old} moved to {new}. Its tests are compared with the old ones." for new, old in sorted(cmp.moved.items()))]
    if rel != ".":
        notices.append(f"Only the tests of the folder {rel} were run. To check the whole project, run this in {cmp.top}.")
    if blocked:
        notices.append("A test tried to change your real project and was stopped: " + os.path.relpath(blocked[0], cmp.top))
    return Outcome(decision, cmp, user.path, test_edits(run, decision, cases), notices, part)
