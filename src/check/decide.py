"""The rules: test results in, plain answers out. Pure functions, no files, no processes.

Every test has the states of its runs on the old code and on the new code. ``classify`` maps any combination to one
result; whatever the table does not name is ``cannot_tell``, never dropped. ``classify_edit`` then looks at tests that
pass now and asks whether their old version passes on the new code as well. Both tables are written out by hand in
``tests/fixtures/check/`` (``decide_table.json``, ``edited_table.json``).
"""

from __future__ import annotations

from dataclasses import dataclass, field

RUNS = 3  # how often a failing test runs on each side before anything is blamed

# States of one test in one run.
PASS, FAIL, SKIP, XFAIL, XPASS, GONE = "pass", "fail", "skip", "xfail", "xpass", "gone"
RERUN = "rerun"            # passed only after a rerun plugin tried again
BLOCKED = "blocked"        # failed after BlastRadius stopped it from writing to the real project
UNFINISHED = "unfinished"  # the run stopped before this test reported a result
STATES = (PASS, FAIL, SKIP, XFAIL, XPASS, GONE, RERUN, BLOCKED, UNFINISHED)

# Results.
BROKEN, ALREADY, UNRELIABLE, REMOVED = "broken", "already_broken", "unreliable", "removed_or_skipped"
CANNOT_TELL, FIXED, OK = "cannot_tell", "fixed", "-"
EDITED, EDIT_UNCLEAR = "passes_only_because_edited", "edit_cannot_tell"
LISTS = (BROKEN, ALREADY, UNRELIABLE, REMOVED, CANNOT_TELL, FIXED, EDITED, EDIT_UNCLEAR)

# Verdicts and their exit codes. 1 and 2 are left out: Python uses them for a crash and for bad arguments.
CHECKED, NOT_READY, NO_TESTS, COULD_NOT_CHECK = "CHECKED", "NOT_READY", "NO_TESTS", "COULD_NOT_CHECK"
NEEDS_A_LOOK = "NEEDS_A_LOOK"
EXIT_CODES = {CHECKED: 0, NOT_READY: 3, NO_TESTS: 4, COULD_NOT_CHECK: 5, NEEDS_A_LOOK: 6}

_NOW = ("pass", "fail", "mixed", "skip", "xfail", "gone", "unclear")
_TABLE = {
    "pass": (OK, BROKEN, UNRELIABLE, REMOVED, REMOVED, REMOVED, CANNOT_TELL),
    "fail": (FIXED, ALREADY, UNRELIABLE, ALREADY, ALREADY, ALREADY, CANNOT_TELL),
    "mixed": (OK, UNRELIABLE, UNRELIABLE, UNRELIABLE, UNRELIABLE, UNRELIABLE, CANNOT_TELL),
    "skip": (OK, BROKEN, UNRELIABLE, OK, OK, OK, CANNOT_TELL),
    "xfail": (FIXED, ALREADY, UNRELIABLE, OK, OK, OK, CANNOT_TELL),
    "gone": (OK, BROKEN, UNRELIABLE, OK, OK, CANNOT_TELL, CANNOT_TELL),
    "unclear": (OK, CANNOT_TELL, CANNOT_TELL, CANNOT_TELL, CANNOT_TELL, CANNOT_TELL, CANNOT_TELL),
}
# Unreliable tests this change may have made unreliable, or worse: the verdict cannot be CHECKED.
_MAY_BE_THE_CHANGE = {("pass", "mixed"), ("mixed", "fail"), ("skip", "mixed"), ("gone", "mixed")}


def side(states: tuple[str, ...]) -> str:
    """How one side's runs read together: pass, fail, mixed, skip, xfail, gone or unclear."""
    seen = {PASS if s == XPASS else s for s in states}
    if len(seen) == 1:
        only = next(iter(seen))
        if only in (PASS, FAIL, SKIP, XFAIL, GONE):
            return only
    if RERUN in seen and seen <= {PASS, FAIL, RERUN} or seen == {PASS, FAIL}:
        return "mixed"
    return "unclear"


def classify(before: tuple[str, ...], now: tuple[str, ...]) -> tuple[str, bool]:
    """The result of one test, and whether it keeps the verdict from being CHECKED without being a confirmed break.

    Args:
        before: States on the old code, one per run.
        now: States on the new code, one per run.
    """
    b, n = side(before), side(now)
    result = _TABLE[b][_NOW.index(n)]
    if result in (BROKEN, ALREADY, UNRELIABLE, REMOVED) and min(len(before), len(now)) < RUNS:
        result = CANNOT_TELL  # nobody is blamed on fewer than three runs
    return result, result == CANNOT_TELL or (result == UNRELIABLE and (b, n) in _MAY_BE_THE_CHANGE)


def classify_edit(before: tuple[str, ...], now: tuple[str, ...], old_test: tuple[str, ...]) -> str:
    """Whether a test that passes now does so only because it was edited.

    Args:
        before: States of the old test on the old code.
        now: States of the new test on the new code.
        old_test: States of the old test on the new code; empty when that was not tried.
    """
    b, fails = side(before), old_test and side(old_test) in (FAIL, XFAIL)
    if not old_test or side(now) != PASS or side(old_test) == PASS:
        return OK
    if b in (SKIP, GONE) and side(old_test) in (SKIP, GONE, "unclear"):
        return OK                                     # it never said anything, and says nothing now
    if b not in (PASS, FAIL, XFAIL, SKIP, GONE):
        return EDIT_UNCLEAR if fails else OK          # unsteady before; now it never passes
    return EDITED if fails and min(len(before), len(now), len(old_test)) >= RUNS else EDIT_UNCLEAR


@dataclass
class Case:
    """One test (or a test file that has to load, or the whole suite) with its runs on both sides."""

    id: str
    before: tuple[str, ...]
    now: tuple[str, ...]
    message: str = ""
    error_before: str = ""
    error_now: str = ""
    kind: str = "test"            # test | file | suite
    parent: str | None = None     # the test a subtest belongs to
    doubt: str = ""               # why "failing on both sides" proves nothing here; empty when it does
    extra: str = ""               # added to the note, e.g. how many tests a file that does not load holds
    name: str = ""
    note: str = ""
    result: str = OK
    old_test: tuple[str, ...] = ()    # the old version of the test on the new code
    old_message: str = ""             # what it said there
    edited_files: tuple[str, ...] = ()      # the edited files that make the difference, when the test's own file is not one


@dataclass
class Decision:
    """The verdict and everything behind it."""

    verdict: str
    lists: dict[str, list[Case]]
    reasons: list[str] = field(default_factory=list)

    @property
    def exit_code(self) -> int:
        """Process exit code of the verdict."""
        return EXIT_CODES[self.verdict]


def _times(states: tuple[str, ...]) -> str:
    return f"{sum(s in (FAIL, RERUN) for s in states)} of {len(states)}"


def _note(c: Case, blocks: bool, commit: str) -> str:
    b, n = side(c.before), side(c.now)
    if c.result == BROKEN:
        if c.kind == "file":
            text = "loaded before, can't be loaded now" if b == "pass" else "new test file, can't be loaded"
        elif c.kind == "suite":
            text = "started before, can't start now"
        else:
            text = {"pass": "worked before, fails now", "gone": "new test, fails now",
                    "skip": "was skipped before, fails now"}[b]
    elif c.result == ALREADY:
        text = f"was failing at commit {commit}" if c.kind != "file" else f"could not be loaded at commit {commit}"
        if b == "xfail":
            text += " (it was marked as expected to fail)"
        if n == "skip":
            text += ", now skipped"
        elif n == "xfail":
            text += ", now marked as expected to fail"
        elif n == "gone":
            text += ", now removed"
        elif c.error_before and c.error_now and c.error_before != c.error_now:
            text += f", but with a different error now ({c.error_now})"
    elif c.result == REMOVED:
        text = {"skip": "ran before, now skipped", "xfail": "ran before, now marked as expected to fail",
                "gone": "ran before, now removed"}[n]
    elif c.result == UNRELIABLE:
        text = "passes and fails on the same code"
        if blocks and b in ("pass", "mixed"):
            text += f" (failed {_times(c.before)} times before, {_times(c.now)} now; this change may be the cause)"
        elif blocks:
            text += " (new test)" if b == "gone" else " (was skipped before)"
        elif n in ("skip", "xfail", "gone"):
            text += {"skip": ", now skipped", "xfail": ", now marked as expected to fail", "gone": ", now removed"}[n]
    elif c.result == CANNOT_TELL:
        if c.doubt:
            text = c.doubt
        elif BLOCKED in c.before + c.now:
            text = "tried to change files in your real project, was stopped, and then failed"
        elif UNFINISHED in c.before + c.now:
            text = "did not finish every time it was run"
        elif GONE in c.before + c.now and "[" in c.id:
            text = "its name changes from run to run, so old and new can't be matched"
        elif min(len(c.before), len(c.now)) < RUNS:
            text = "could not be run three times on both sides"
        else:
            text = "gave a different kind of result from run to run"
    else:
        text = f"was failing at commit {commit}, passes now" if c.result == FIXED else ""
    return text + (f"; {c.extra}" if c.extra else "")


def join(names: list[str]) -> str:
    """Names as words; from seven on only the first five and how many more."""
    if len(names) > 6:
        names = [*names[:5], f"{len(names) - 5} more"]
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def _edit_note(c: Case) -> str:
    o = side(c.old_test)
    if c.kind == "suite":
        return f"with their old files, they could not be run on your new code: {c.old_message}"
    if c.kind == "file" and c.result == EDIT_UNCLEAR:
        return c.old_message
    if c.result == EDITED:
        text = f"fails on your new code with the change to {join(list(c.edited_files))} undone" if c.edited_files else "the old version fails on your new code"
        text += ", as it did before" if side(c.before) in (FAIL, XFAIL) else ""
        return text + (f": {c.old_message}" if c.old_message else "")
    if BLOCKED in c.old_test:
        why = "tried to change files in your real project and was stopped"
    elif UNFINISHED in c.old_test or min(len(c.before), len(c.now), len(c.old_test)) < RUNS and o in (FAIL, XFAIL):
        why = "could not be run three times on your new code"
    elif side(c.before) not in (PASS, FAIL, XFAIL, SKIP, GONE):
        why = "gave no steady answer before, and always fails on your new code"
    else:
        why = {SKIP: "was skipped on your new code", GONE: "was not found on your new code"}.get(o, "passes and fails on your new code")
    return f"the old version {why}"


def decide(cases: list[Case], commit: str, *, untrusted: list[str] = (), unfinished: list[str] = (),
           tests_ran: bool = True) -> Decision:
    """Sort the cases into lists and pick the verdict.

    Args:
        cases: Every test seen on either side.
        commit: Short id of the commit the old side was built from.
        untrusted: Reasons the comparison as a whole proves nothing. They beat everything, and no list is given.
        unfinished: Reasons something could not be compared. A confirmed break still counts.
        tests_ran: False when no test ran on either side (none found, or every one skipped).
    """
    lists: dict[str, list[Case]] = {k: [] for k in LISTS}
    if untrusted:
        return Decision(COULD_NOT_CHECK, lists, list(untrusted))
    blocked_verdict = False
    for c in sorted(cases, key=lambda c: c.id):
        c.result, blocks = classify(c.before, c.now)
        if c.result == ALREADY and c.doubt:
            c.result, blocks = CANNOT_TELL, True
        edit = classify_edit(c.before, c.now, c.old_test) if c.result in (OK, FIXED) else OK
        if edit != OK:
            c.result, c.message = edit, c.old_message
        c.note = _note(c, blocks, commit) if edit == OK else _edit_note(c)
        blocked_verdict |= blocks
        if c.result != OK:
            lists[c.result].append(c)
    reasons = list(unfinished)
    if lists[CANNOT_TELL]:
        reasons.append("Some tests gave no clear answer.")
    if any(classify(c.before, c.now)[1] for c in lists[UNRELIABLE]):
        reasons.append("An unreliable test may have been affected by this change.")
    if lists[BROKEN] or lists[REMOVED]:
        verdict = NOT_READY
    elif lists[EDITED] or lists[EDIT_UNCLEAR]:
        verdict = NEEDS_A_LOOK
    elif reasons or blocked_verdict:
        verdict = COULD_NOT_CHECK
    elif not tests_ran:
        verdict = NO_TESTS
    else:
        verdict = CHECKED
    return Decision(verdict, lists, reasons)
