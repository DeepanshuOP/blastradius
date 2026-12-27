"""The check when there is no time for the whole suite: the most related tests, in groups, on both sides (D-75).

Every group is a ``Check`` of its own, so each rule about repeats, edited tests and doubts is the one for the whole suite.
What did not run is counted and said, and keeps the verdict from being CHECKED.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field

from src.check import decide as d
from src.check import project as pj
from src.check import related
from src.check.runner import _FAILISH, Check, Run, Settings, _file


def how_much(tests: int, files: int, of: int) -> str:
    """How much ran, as the start of a sentence: for the report and for the plugin."""
    return f"Only {tests:,} test{' was' if tests == 1 else 's were'} run, from {files:,} of {of:,} test files"


@dataclass
class Part:
    """How much of the suite ran."""

    tests: int = 0                                       # tests that were compared: none when the comparison can't be trusted
    ran: int = 0                                         # test files that ran to their end on both sides
    of: int = 0                                          # test files there are, those this change deleted included
    files: list[str] = field(default_factory=list)       # test files that ran, some perhaps not to their end; most related first
    whole_suite_tried: bool = False
    hung: str = ""
    in_time: bool = False                                # the last group was not stopped by the clock

    def reason(self) -> str:
        """The sentence that keeps a part from looking like the whole."""
        if not self.tests and not (self.files and self.in_time):
            return "There was no time to run even one test on both the old and the new code." + self.hung
        return f"{how_much(self.tests, len(self.files), self.of)}, the ones most related to this change." + self.hung


def _join(runs: list[Run]) -> Run:
    """The runs of different groups as one."""
    one = Run(exit_code=0, items=set(), ended=True)
    for r in runs:
        one.items |= r.items or set()
        one.results |= r.results
        one.loads |= r.loads
        one.outside += r.outside
        one.blocked += r.blocked
        one.patterns = one.patterns or r.patterns
        one.ended &= r.complete
    return one


def _find(make: Callable[[], Check], whole: Check | None) -> Check:
    """Which files have tests now. The unfinished run of the whole suite knows, if it got that far."""
    if whole and whole.now[0].items is not None:
        return whole
    found = make()
    found.listing = True
    found.run_all()
    return found


def _hanging(check: Check) -> str:
    """A test that is still running long after it was done on the old code: not proof, but worth a sentence."""
    now, before = check.now[0], check.before[0]
    name = now.last_started
    took = before.results.get(name, {}).get("took") if name and now.timed_out else None
    if took is None or now.hung < 3 * took + 3:
        return ""
    return f" {name.rpartition('::')[2]} was stopped after {now.hung:.0f} seconds; on the old code it took {took:.0f}."


def run_related(make: Callable[[], Check], whole: Check | None, settings: Settings, cmp: pj.Comparison, copies: pj.Copies,
                deadline: float) -> tuple[Check, list[d.Case], Part | None]:
    """Run the most related tests until one is broken, those with a link to the change have run, or time is up.

    Args:
        make: Gives a new ``Check`` with the same two sides and the same deadline.
        whole: The run of the whole suite that turned out too slow; None when it was not tried.
        settings: The options of the check.
        cmp: What changed.
        copies: The old and the new code.
        deadline: When time is up.

    Returns:
        One check that stands for all groups, their cases, and how much ran; None when that was everything.
    """
    part = Part(whole_suite_tried=whole is not None)
    found = _find(make, whole)
    now = found.now[0]
    if now.refused_to_start:                             # the answer about the whole suite, without running it
        found.judge()
        part.in_time = True
        return found, found.cases() if not found.untrusted else [], part
    if now.items is None:
        out = whole or found
        out.judge()
        out.unfinished[:0] = [part.reason()]
        return out, [], part

    failed = {i if (copies.new / i).is_file() else _file(i) for i, e in [*now.results.items(), *now.loads.items()] if e["state"] in _FAILISH}
    files = {f for f in now.files | {_file(i) for i in now.items} | failed if (copies.new / f).is_file()}
    first = list(settings.related or [])
    moved = set(cmp.moved.values())
    if any(p not in files and p not in moved and (p in first or status != "A" and pj.is_test_file(p) and not p.endswith("conftest.py"))
           for p, status in cmp.changed.items()):
        old = make()                                     # a test file is gone: ask the old code
        old.listing = True
        files |= {f for f in old._run(old.old, None, "Finding the test files", share=1 / 3).files if f in cmp.changed}
    part.of = len(files)

    if not files:
        found.judge()
        return found, [], None                           # there are no tests at all

    ranked = [(f, True) for f in sorted(files, key=lambda f: (f not in failed, f))] if settings.order != "related" else related.order(files, cmp, copies, first, failed)
    queue = [f for f, link in ranked if link] or [f for f, _ in ranked[:related.BEST]]
    if settings.fill:
        queue += [f for f, _ in ranked if f not in queue]
    checks: list[Check] = []
    cases: list[d.Case] = []
    size = related.BEST
    while queue and time.monotonic() < deadline:
        check = make()
        asked = queue[:size]
        check.group, check.known = asked, files
        check.run_all()
        checks.append(check)
        check.judge()
        cases += (some := check.cases() if not check.untrusted else [])
        new, old = check.now[0], check.before[0]
        part.files += check.group                        # without the files that a cut-off run never got to
        part.hung = part.hung or _hanging(check)
        part.in_time = not (new.timed_out or old.timed_out or any(r.exit_code is None for r in (new, old)))
        both = {i for i in new.results.keys() & (new.items or set()) if i in old.results or old.items is not None and i not in old.items}
        part.tests += len(both)
        part.ran += len(set(check.group) - {_file(i) for r in (new, old) for i in (r.items or set()) - r.results.keys()}
                        - {_file(i) for i in (new.items or set()) - both})
        if check.untrusted or not check.group or any(d.classify(c.before, c.now)[0] in (d.BROKEN, d.REMOVED) for c in some):
            break
        queue = [f for f in queue if f not in check.group]
        size *= 2 if check.group == asked else 1

    if not checks:
        out = whole or found
        out.judge()
        out.unfinished[:0] = [part.reason()]
        return out, [], part
    one = make()
    one.before = [_join([c.before[0] for c in checks]), *(r for c in checks for r in c.before[1:])]
    one.now = [_join([c.now[0] for c in checks]), *(r for c in checks for r in c.now[1:])]
    tried = [c for c in checks if c.crossed]
    one.crossed = [_join([c.crossed[0] for c in tried]), *(r for c in tried for r in c.crossed[1:])] if tried else []
    one.full = [r for c in checks for r in c.full]
    one.linked = set().union(*(c.linked for c in checks))
    one.ignored = checks[0].ignored
    one.files = {p: kind for c in checks for p, kind in (c.files or {}).items()} if any(c.files is not None for c in checks) else None
    one.untrusted = list(dict.fromkeys(u for c in checks for u in c.untrusted))
    one.unfinished = list(dict.fromkeys(u for c in checks for u in c.unfinished))
    if not one.untrusted:
        one.nothing_works()
    if one.untrusted:
        part.tests, part.ran, part.files = 0, 0, []
    cases = list({(c.id, c.kind): c for c in cases}.values())        # an ignored or shared file is the same in every group
    complete = part.ran == part.of and part.files and one.now[0].ended and one.before[0].ended
    if complete and not one.untrusted:
        return one, cases, None
    one.group, one.known = part.files, files
    one.unfinished.insert(0, part.reason())
    return one, cases, part


__all__ = ["Part", "how_much", "run_related"]
