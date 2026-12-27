"""Plain words for people, JSON for agents."""

from __future__ import annotations

from collections import Counter

from src.check import decide as d
from src.check.runner import SUITE, Outcome

SHOWN = 20        # names per section before "and N more"; --json always has all of them
_TITLES = {d.BROKEN: "BROKEN BY THIS CHANGE", d.ALREADY: "ALREADY BROKEN", d.UNRELIABLE: "UNRELIABLE",
           d.REMOVED: "TESTS REMOVED OR SKIPPED", d.CANNOT_TELL: "COULD NOT TELL",
           d.EDITED: "PASSES ONLY BECAUSE THE TEST WAS EDITED", d.EDIT_UNCLEAR: "CAN'T TELL WHETHER THE EDIT HID A BREAK"}


def name_cases(decision: d.Decision) -> None:
    """Give every listed case the shortest name that is unique, and fold tests whose name changes every run."""
    folded: dict[str, d.Case] = {}
    keep = []
    for c in decision.lists[d.CANNOT_TELL]:
        if "changes from run to run" in c.note:
            c.id = c.id.partition("[")[0] + "[...]"
            if c.id in folded:
                continue
            folded[c.id] = c
        keep.append(c)
    decision.lists[d.CANNOT_TELL] = keep
    cases = [c for group in decision.lists.values() for c in group]
    options = {id(c): _names(c) for c in cases}
    taken = [Counter(names) for names in zip(*options.values())]
    for c in cases:
        mine = options[id(c)]
        c.name = next((name for name, count in zip(mine, taken) if count[name] == 1), c.id)
    for group in decision.lists.values():
        group.sort(key=lambda c: (c.name, c.id))


def _names(c: d.Case) -> tuple[str, ...]:
    """Shortest first: the function, with its class, with its file's name, the full id."""
    if c.kind != "test":
        return (c.id,) * 4
    head, bracket, tail = c.id.partition("[")
    parts = head.split("::")
    return parts[-1] + bracket + tail, "::".join(parts[1:]) + bracket + tail, c.id.rpartition("/")[2] if "/" not in tail else c.id, c.id


def _still_failing(cases: list[d.Case]) -> str:
    """How many of the tests that failed before fail now too; those removed or skipped since, and subtests, are not counted."""
    kinds = Counter("test file" if c.kind == "file" else "test" for c in cases
                    if d.side(c.now) == "fail" and c.parent is None)
    if not kinds:
        return ""
    parts = [f"{n} {kind}{'s' if n > 1 else ''}" for kind, n in sorted(kinds.items())]
    was, fail = ("was", "fails") if sum(kinds.values()) == 1 else ("were", "fail")
    return f" {' and '.join(parts)} {was} already failing there and still {fail}."


def summary(outcome: Outcome) -> str:
    """The one sentence after the verdict."""
    dec = outcome.decision
    if dec.verdict == d.NOT_READY:
        fix, back = ([c.name for c in dec.lists[k]] for k in (d.BROKEN, d.REMOVED))
        parts = [f"Fix {d.join(fix)}"] if fix else []
        if back:
            parts.append(("restore " if fix else "Restore ") + d.join(back))
        return (", and " if len(fix) > 1 or len(back) > 1 else " and ").join(parts) + "."
    if dec.verdict == d.NEEDS_A_LOOK:
        names = list(dict.fromkeys(name for k in (d.EDITED, d.EDIT_UNCLEAR) for c in dec.lists[k]
                                   for name in c.edited_files or ["the edited tests" if c.kind == "suite" else c.name]))
        many = len(names) > 1 or names[0] == "the edited tests"
        return f"Someone should confirm that {d.join(names)} {'were' if many else 'was'} meant to change."
    if dec.verdict == d.COULD_NOT_CHECK:
        return dec.reasons[0] if dec.reasons else "There was no clear answer."
    if dec.verdict == d.NO_TESTS:
        return "No tests ran, so nothing was checked."
    return f"Nothing that worked at commit {outcome.cmp.short} is broken." + _still_failing(dec.lists[d.ALREADY])


def as_text(outcome: Outcome) -> str:
    """The report people read."""
    dec, cmp = outcome.decision, outcome.cmp
    lines = []
    if cmp:
        n = len(cmp.changed)
        lines += [f"BlastRadius   {n} file{'s' if n != 1 else ''} changed",
                  f"Compared with commit {cmp.short} ({cmp.why})", ""]
    else:
        lines += ["BlastRadius", ""]
    width = max([len(c.name) for k in _TITLES for c in dec.lists[k][:SHOWN]] or [0])
    for key, title in _TITLES.items():
        cases = dec.lists[key]
        if cases:
            lines.append(f"{title} ({len(cases)})")
            lines += [f"  {c.name:<{min(width, 60)}}   {c.note}" for c in cases[:SHOWN]]
            if len(cases) > SHOWN:
                lines.append(f"  and {len(cases) - SHOWN} more (see --json)")
    if outcome.edits:
        lines.append(f"TESTS EDITED BY THIS CHANGE ({len(outcome.edits)})")
        width = max(len(e["file"]) for e in outcome.edits[:SHOWN])
        lines += [f"  {e['file']:<{min(width, 60)}}   {e['note']}" for e in outcome.edits[:SHOWN]]
        if len(outcome.edits) > SHOWN:
            lines.append(f"  and {len(outcome.edits) - SHOWN} more (see --json)")
    more = dec.reasons[1:] if dec.verdict == d.COULD_NOT_CHECK else dec.reasons
    if outcome.notices or more:
        lines.append("NOTE")
        lines += ["  " + ln for text in [*more, *outcome.notices] for ln in text.splitlines()]
    lines.append(f"Verdict: {dec.verdict.replace('_', ' ')}. {summary(outcome)}")
    return "\n".join(lines)


SCHEMA = 2
# Every word that can stand in before[], now[] and old_test_now[], one word per run. A new word needs a new schema number.
OUTCOMES = {
    d.PASS: "the test passed",
    d.FAIL: "the test failed, or its file or the whole test suite could not be loaded",
    d.SKIP: "the test was skipped",
    d.XFAIL: "the test failed, and is marked as expected to fail",
    d.XPASS: "the test passed, although it is marked as expected to fail",
    d.GONE: "the test does not exist in this version",
    d.RERUN: "the test gave different results when it was run again within one run, for example by a rerun plugin",
    d.BLOCKED: "the test failed after BlastRadius stopped it from changing the real project",
    d.UNFINISHED: "the run ended before this test gave a result",
}


def as_json(outcome: Outcome) -> dict:
    """The report agents read (schema 2). The words in ``before`` and ``now`` are those of ``OUTCOMES``.

    Raises:
        ValueError: A test has an outcome that the schema does not know.
    """
    dec, cmp, part = outcome.decision, outcome.cmp, outcome.part
    unknown = {word for k in d.LISTS for c in dec.lists[k] for word in (*c.before, *c.now, *c.old_test)} - OUTCOMES.keys()
    if unknown:
        raise ValueError(f"outcomes that are not part of schema {SCHEMA}: {', '.join(sorted(unknown))}")
    return {
        "schema": SCHEMA, "verdict": dec.verdict, "exit_code": dec.exit_code, "summary": summary(outcome),
        "compared_with": {"commit": cmp.base, "why": cmp.why} if cmp else None,
        "project": str(cmp.top) if cmp else None, "python": outcome.python,
        "changed_files": sorted(cmp.changed) if cmp else [],
        **{k: [{"id": c.id, "name": c.name, "before": list(c.before), "now": list(c.now),
                "old_test_now": list(c.old_test), "message": c.message, "note": c.note} for c in dec.lists[k]] for k in d.LISTS},
        "edited_tests": [e["file"] for e in outcome.edits], "test_edits": outcome.edits,
        "moved_tests": [{"from": old, "to": new} for new, old in sorted(cmp.moved.items())] if cmp else [], "notices": outcome.notices, "reasons": dec.reasons,
        # Only there when some of the tests did not run; the verdict is never CHECKED then.
        **({"part": {"tests": part.tests, "ran": part.ran, "of": part.of, "files": part.files, "hanging": part.hung.strip(), "out_of_time": not part.in_time,
                      "whole_suite_tried": part.whole_suite_tried}} if part else {}),
    }


__all__ = ["OUTCOMES", "SUITE", "as_json", "as_text", "name_cases", "summary"]
