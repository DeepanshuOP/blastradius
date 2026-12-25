"""Run the tests on both sides, repeat what fails, and hand the results to ``decide``."""

from __future__ import annotations

import contextlib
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

from src.agents.testrun import pytest_command
from src.check import decide as d
from src.check import project as pj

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

    @property
    def complete(self) -> bool:
        """pytest reached its normal end and every test it found reported a result."""
        return self.ended and self.items is not None and self.items <= self.results.keys()

    @property
    def refused_to_start(self) -> bool:
        """pytest gave up by itself before it could run anything."""
        return self.items is None and not self.timed_out and self.exit_code is not None

    def bad_load(self, test_id: str) -> dict | None:
        """The failed load (of a file, class or folder) that hides this test, if any."""
        return next((e for i, e in self.loads.items() if e["state"] in (d.FAIL, d.BLOCKED) and i != test_id
                     and test_id.startswith((i + "::", i + "/"))), None)

    def state(self, test_id: str, parent: str | None = None) -> str:
        """The state of one test in this run."""
        if test_id in self.results:
            return self.results[test_id]["state"]
        if test_id in self.loads:
            return self.loads[test_id]["state"]
        if parent is not None and parent in self.results:
            return d.GONE
        if self.items is None or (parent or test_id) in self.items:
            return d.UNFINISHED
        bad = self.bad_load(test_id)
        if bad:
            return bad["state"]
        if any(e["state"] == d.SKIP and test_id.startswith((i + "::", i + "/")) for i, e in self.loads.items()):
            return d.SKIP
        return d.GONE


def read_events(path: Path, run: Run) -> None:
    """Fill ``run`` from the plugin's event file. A last line cut off by a kill is ignored."""
    child_blocked = False
    for line in path.read_text(encoding="utf-8").splitlines() if path.exists() else ():
        try:
            e = json.loads(line)
        except ValueError:
            continue
        kind = e["e"]
        if kind == "items":
            run.items = set(e["ids"])
        elif kind == "load":
            run.loads[e["id"]] = e
        elif kind == "start":
            run.last_started = e["id"]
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


class Side:
    """The old or the new code. Every run gets its own fresh copy."""

    def __init__(self, label: str, clean: Path, area: Path, name: str, folder: str, imports: list[str],
                 names: set[str], cmp: pj.Comparison, python: pj.UserPython) -> None:
        self.label, self.clean, self.area, self.name, self.folder = label, clean, area, name, folder
        self.imports, self.names, self.cmp, self.python = imports, names, cmp, python
        self.count = 0

    def _env(self, root: Path, here: Path) -> dict[str, str]:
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
            "changed": sorted(str(top / p) for p in self.cmp.changed), "installed": self.python.installed,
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
        if self.count > 1:
            # Python's own error text: pytest's takes ten times as long to write when hundreds of tests fail. Only a side's
            # first run needs that longer text (see _doubts); from repeats only the state and the message are used.
            cmd += ["--tb=native"]
        return cmd + ([os.path.relpath(f, self.folder) for f in files] if files is not None else [])

    def run(self, files: list[str] | None, timeout: float, extra: list[str] = ()) -> Run:
        """One pytest process in a fresh copy.

        Args:
            files: Test files relative to the project's top; None runs the whole suite.
            timeout: Seconds before the process and everything it started is killed.
            extra: Files of the new side to add to this copy where they do not exist.
        """
        if files is not None:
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
        run = Run()
        proc = None
        try:
            with open(here / "output", "wb") as out:
                proc = subprocess.Popen(self._command(here, files), cwd=cwd, env=self._env(root, here), stdout=out,
                                        stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, start_new_session=True)
                try:
                    run.exit_code = proc.wait(timeout)
                except subprocess.TimeoutExpired:
                    run.timed_out = True
        finally:
            if proc is not None:
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(proc.pid, signal.SIGKILL)         # and whatever the tests left running
                proc.wait()
        read_events(here / "events", run)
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

    def __init__(self, cmp: pj.Comparison, old: Side, new: Side, settings: Settings, copies: pj.Copies) -> None:
        self.cmp, self.old, self.new, self.settings, self.copies = cmp, old, new, settings, copies
        self.deadline = time.monotonic() + settings.total_timeout
        self.out_of_time = False
        self.before: list[Run] = []
        self.now: list[Run] = []
        self.full: list[Run] = []
        self.confirmed: dict[str, tuple] = {}       # clear answers from the shorter runs, kept if time runs out
        self.untrusted: list[str] = []
        self.unfinished: list[str] = []

    def _run(self, side: Side, files: list[str] | None, what: str, extra: list[str] = ()) -> Run:
        left = self.deadline - time.monotonic()
        if left <= 0:
            self.out_of_time = True
            return Run()
        self.settings.progress(f"{what} ({'old' if side is self.old else 'new'} code)")
        run = side.run(files, min(left, self.settings.timeout), extra)
        if run.timed_out and left < self.settings.timeout:
            self.out_of_time = True
        if files is None:
            self.full.append(run)
        return run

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
                if any(self._needs_repeats(x, y) for x, y in zip(b, n, strict=True))}

    def _repeat(self, files: list[str] | None, what: str) -> None:
        """Runs 2 and 3 of both sides, after new, old: old, new, new, old.

        Not strictly in turns: a test that flips every time it runs would then always pass on one side and always
        fail on the other, and look like a clean break.
        """
        for side, runs, k in ((self.old, self.before, 2), (self.new, self.now, 2), (self.new, self.now, 3),
                              (self.old, self.before, 3)):
            runs.append(self._run(side, files, f"{what}, {k} of 3"))

    def run_all(self) -> None:
        """Both suites once, then the repeats."""
        self.now = [self._run(self.new, None, "Running all tests")]
        self.before = [self._run(self.old, None, "Running all tests")]
        if self.now[0].refused_to_start or self.before[0].refused_to_start:
            if not self.before[0].refused_to_start and self.before[0].items is not None:
                self._repeat(None, "The tests did not start; trying again")
            return
        if self.now[0].items is None or self.before[0].items is None:
            return
        wanted = self._candidates()
        if not wanted:
            return
        files = sorted({_file(i) for i in wanted})
        first = (self.before[0], self.now[0])
        self._repeat(files, "Repeating failing tests")
        # A test that acts differently in the shorter runs may depend on other tests: only whole-suite runs count then.
        pairs = self._pairs()
        fresh = {i for i in self._candidates() - wanted if _file(i) in files}
        changed = {i for i in wanted | fresh if any(len(set(s) - {d.UNFINISHED}) > 1 for s in pairs[i])}
        if changed and not self.out_of_time:
            self.confirmed = {i: pairs[i] for i in wanted - changed}
            self.before, self.now = [first[0]], [first[1]]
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
        cases, not_run = [], set()
        for i, (b, n) in pairs.items():
            if i in self.confirmed and d.UNFINISHED in b + n:
                b, n = self.confirmed[i]
            if i not in full_ids and i not in repeated:
                continue
            if files_only and i not in repeated:
                b, n = b[:1], n[:1]                      # not repeated: one run each, and nothing to blame
            if i in self.now[0].results or i in self.now[0].loads or n[0] != d.UNFINISHED:
                if b[0] == d.UNFINISHED and i not in repeated:
                    not_run.add(i)
                    continue
            elif n[0] == d.UNFINISHED:
                not_run.add(i)
                continue
            parent = parents[i]
            if parent in pairs and not (_FAILISH & set(b + n)) and \
                    d.classify(*pairs[parent])[0] in (d.BROKEN, d.REMOVED):
                continue                                 # the test around this subtest already tells the story
            if any(r.bad_load(i) for r in self.now):
                continue                                 # listed once, as the file that can't be loaded
            is_file = any(i in r.loads and i not in (r.items or ()) for r in self.before + self.now)
            cases.append(d.Case(
                i, b, n, self._first(self.now, i, "message") or self._first(self.before, i, "message"),
                self._first(self.before, i, "error"), self._first(self.now, i, "error"),
                kind="file" if is_file else "test", parent=parent))
        for c in cases:
            if c.kind == "file":
                worked = sum(1 for i, (b, _) in pairs.items() if i.startswith((c.id + "::", c.id + "/")) and b[0] in _WORKED)
                if worked and d.side(c.now) == "fail":
                    c.extra = f"{worked} test{'s' if worked != 1 else ''} in it worked before"
        self._doubts(cases)
        if not_run:
            self.unfinished.append(f"{len(not_run)} test{'s' if len(not_run) != 1 else ''} did not get to run on both sides.")
        return cases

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
        states = [s for r in self.before + self.now for s in
                  [e["state"] for e in r.results.values()] + [e["state"] for e in r.loads.values() if e["state"] == d.FAIL]]
        if not _WORKED & set(states) and any(e["state"] == d.FAIL for e in [*before.results.values(), *before.loads.values()]):
            self.untrusted.append("Every test fails on both the old and the new code, so the tests probably can't run "
                                  "in a copy of your project.")
        self._note_time()
        for label, r in (("new", now), ("old", before)):
            if r.timed_out:
                during = f" while running {r.last_started}" if r.last_started else ""
                self.unfinished.append(f"The tests of the {label} code were stopped after "
                                       f"{_minutes(self.settings.timeout)}{during}.")
            elif not r.complete and not r.refused_to_start and not self.out_of_time:
                self.unfinished.append(f"The test run of the {label} code ended early.")
        def odd(r: Run) -> int | None:
            failed = any(e["state"] in _FAILISH for e in [*r.results.values(), *r.loads.values()])
            return None if r.exit_code in (0, 5) or r.exit_code == 1 and failed else r.exit_code
        if now.complete and before.complete and odd(now) is not None and odd(now) != odd(before):
            self.unfinished.append("pytest reported a problem on the new code that is not a failing test: "
                                   + _why_not_started(now.output))


def _minutes(seconds: float) -> str:
    return f"{seconds:g} seconds" if seconds < 120 else f"{seconds / 60:g} minutes"


@dataclass
class Outcome:
    """Everything the report needs."""

    decision: d.Decision
    cmp: pj.Comparison | None = None
    python: str | None = None
    edited: list[str] = field(default_factory=list)
    notices: list[str] = field(default_factory=list)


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
        imports = pj.import_folders(cmp, copies, rel, user)
        names = user.names | pj.provided_names(copies.old, imports) | pj.provided_names(copies.new, imports)
        old, new = (Side(label, clean, area, cmp.top.name, rel, imports, names, cmp, user)
                    for label, clean in (("old", copies.old), ("new", copies.new)))
        run = Check(cmp, old, new, settings, copies)
        run.deadline = started + settings.total_timeout
        run.run_all()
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
    collected = {_file(i) for r in run.full for i in r.items or ()}
    blocked = sorted({p for r in run.before + run.now for p in r.blocked})
    notices = list(cmp.notices)
    if rel != ".":
        notices.append(f"Only the tests of the folder {rel} were run. To check the whole project, run this in {cmp.top}.")
    if blocked:
        notices.append("A test tried to change your real project and was stopped: " + os.path.relpath(blocked[0], cmp.top))
    return Outcome(decision, cmp, user.path, pj.edited_tests(cmp, collected), notices)
