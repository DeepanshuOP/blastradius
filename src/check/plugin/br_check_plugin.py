"""pytest plugin of ``blastradius check`` (standard library only; it runs inside the checked project's own Python).

It writes one JSON line per event to the file named by ``BR_CHECK``'s ``events`` key: one result per test over setup,
call and teardown, subtests on their own, and whether a rerun was needed. Refusing writes to the real project and
noticing code loaded from the wrong place is the work of ``br_check_guard``, which child processes load too.

Must stay valid on Python 3.8 and on old pytest versions.
"""

import os
from time import monotonic as _clock      # kept before a test can replace it

import br_check_guard as guard
import pytest

_ROOT, _emit, MARK = guard.ROOT, guard.emit, guard.MARK
_now = {"id": None, "phase": None, "blocked": False, "sticky": False}
_test = {}


def _refused():
    if _now["phase"] != "call":
        _now["sticky"] = True            # a shared fixture or an import: later failures may come from this too
    _now["blocked"] = True


guard.on_refuse[0] = _refused


# ---- results ----------------------------------------------------------------------------------------------------
_rootdir = [None]


def _same_everywhere(name):
    """A name without this run's temporary folders, which would give the test another name in every run."""
    return name.replace(_ROOT, "<project>").replace(os.path.dirname(_ROOT), "<temporary>")


def _id(nodeid):
    """The test's id with its file relative to the copy, so both sides agree even if pytest's root folder moved."""
    path, sep, rest = nodeid.partition("::")
    full = os.path.normpath(os.path.join(_rootdir[0] or _ROOT, path))
    return os.path.relpath(full, _ROOT).replace(os.sep, "/") + sep + _same_everywhere(rest)


def _describe(report):
    longrepr = getattr(report, "longrepr", None)
    if longrepr is None:
        return "", ""
    text = str(longrepr)
    crash = getattr(getattr(longrepr, "reprcrash", None), "message", None)
    if crash is None:
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        errors = [ln[1:].strip() for ln in lines if ln.startswith("E ")]
        crash = (errors or lines or [""])[-1 if errors else 0]
    return (crash.strip().splitlines() or [""])[0][:300].replace(_ROOT, "<project>"), text[-6000:]


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config):
    # --sw stops at the first failure even with an empty cache; the other cache flags are harmless then.
    for name in ("stepwise", "stepwise_skip", "stepwise_reset"):
        if getattr(config.option, name, None):
            setattr(config.option, name, False)
    _rootdir[0] = os.path.realpath(str(getattr(config, "rootpath", None) or config.rootdir))


def pytest_collectreport(report):
    if not report.nodeid:
        return
    message, text = _describe(report) if report.outcome != "passed" else ("", "")
    outcome = {"passed": "pass", "skipped": "skip"}.get(report.outcome, "fail")
    if outcome == "fail" and (MARK in text or _now["sticky"]):
        outcome = "blocked"
    _emit(e="load", id=_id(report.nodeid), state=outcome, message=message, text=text,
          error=message.partition(":")[0] if outcome == "fail" else "")


_files = []


def _has_tests(node):
    """With --doctest-modules every file of code is asked for examples; one without any is not a file with tests."""
    if "Doctest" not in type(node).__name__:
        return True
    try:
        with open(os.path.join(_ROOT, _id(node.nodeid)), encoding="utf-8", errors="replace") as f:
            return ">>>" in f.read()
    except OSError:
        return True


@pytest.hookimpl(hookwrapper=True)
def pytest_collect_file():
    """When only the files are wanted: pytest finds them by the project's own rules, and none is loaded, which is slow."""
    outcome = yield
    if guard.LISTING:
        found = outcome.get_result()
        _files.extend(_id(n.nodeid) for n in (found if isinstance(found, list) else [found]) if n is not None and _has_tests(n))
        outcome.force_result([])


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(items):
    if guard.ONLY:
        items[:] = [i for i in items if (_id(i.nodeid) + "::").startswith(guard.ONLY)]


def pytest_collection_finish(session):
    if guard.LISTING:
        _emit(e="files", files=sorted(set(_files)))
    _emit(e="items", ids=[_id(i.nodeid) for i in session.items], patterns=list(session.config.getini("python_files")))


def pytest_runtest_logstart(nodeid, location):
    _now.update(id=_id(nodeid), phase="setup", blocked=False)
    _test.clear()
    _test.update(attempts=0, reran=False, states=[], subs={}, message="", text="", error="", began=_clock())
    _emit(e="start", id=_now["id"], at=_test["began"])


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_setup(item):
    _now["phase"] = "setup"


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_call(item):
    _now["phase"] = "call"


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_teardown(item):
    _now["phase"] = "teardown"


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    if call.excinfo is not None:
        try:
            outcome.get_result()._br_error = call.excinfo.typename
        except Exception:                 # another plugin's report type; the error name is only a detail
            pass


def _state(report):
    if report.outcome == "failed":
        if str(getattr(report, "longrepr", "")).startswith("[XPASS(strict)]"):
            return "xpass"
        return "fail"
    if report.outcome == "skipped":
        return "xfail" if hasattr(report, "wasxfail") else "skip"
    if report.outcome == "passed":
        return "xpass" if hasattr(report, "wasxfail") and report.when == "call" else "pass"
    return "rerun"                        # pytest-rerunfailures says "rerun", pytest-retry says "retried"


def _subtest_name(report):
    context = getattr(report, "context", None)
    if context is None or "subtest" not in type(report).__name__.lower():
        return None
    kwargs = getattr(context, "kwargs", None) or {}
    parts = ["[%s]" % context.msg] if getattr(context, "msg", None) else []
    if kwargs:
        parts.append("(%s)" % ", ".join("%s=%s" % kv for kv in kwargs.items()))
    return _same_everywhere(" ".join(parts)) or "(subtest)"


def _fail_state(text):
    return "blocked" if _now["blocked"] or _now["sticky"] or MARK in text else "fail"


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_logreport(report):
    if not _test:
        return
    state = _state(report)
    message, text = _describe(report) if state in ("fail", "rerun") else ("", "")
    sub = _subtest_name(report)
    if sub is not None:
        name, n = sub, 1
        while name in _test["subs"]:
            n += 1
            name = "%s #%d" % (sub, n)
        _test["subs"][name] = [_fail_state(text) if state == "fail" else state, message, text]
        return
    if report.when == "setup":
        if _test["attempts"]:
            _test["reran"] = True
        _test.update(attempts=_test["attempts"] + 1, states=[])
    if state == "rerun":
        _test["reran"] = True
        _test["subs"] = {}
        return
    _test["states"].append(state)
    if state == "fail" and not _test["message"]:
        _test.update(message=message, text=text, error=getattr(report, "_br_error", ""))


@pytest.hookimpl(trylast=True)
def pytest_runtest_logfinish(nodeid, location):
    if not _test:
        return
    states = _test["states"]
    final = next((s for s in ("fail", "xfail", "skip", "xpass", "pass") if s in states), None)
    if final is None:
        return                            # no result reported: the parent sees a test that never finished
    # pytest fails a test whose subtests failed, but only marks its report after this plugin has seen it.
    bad = [s for s, _, _ in _test["subs"].values() if s in ("fail", "blocked")]
    if final == "fail":
        final = _fail_state(_test["text"])
    elif bad and final == "pass":
        final = "fail" if "fail" in bad else "blocked"
        _test["message"] = "%d of its subtests failed" % len(bad)
        _test["text"] = "\n".join(t for _, _, t in _test["subs"].values() if t)
    elif _test["reran"]:
        final = "rerun"
    for name, (state, message, text) in _test["subs"].items():
        _emit(e="done", id="%s %s" % (_now["id"], name), state=state, message=message, text=text, error="",
              parent=_now["id"])
    _emit(e="done", id=_now["id"], state=final, message=_test["message"], text=_test["text"], error=_test["error"],
          parent=None, took=_clock() - _test["began"])
    _test.clear()
    _now.update(id=None, phase=None, blocked=False)


@pytest.hookimpl(trylast=True)
def pytest_sessionfinish(session, exitstatus):
    guard.check_modules()
    _emit(e="end", exit=int(exitstatus))
