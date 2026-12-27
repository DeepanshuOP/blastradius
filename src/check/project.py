"""The checked project: which commit to compare with, which Python to use, and private copies to run the tests in.

Nothing here writes to the project. Git is only read, with hooks, optional locks, the file-system monitor and lazy
fetching switched off. ``gitops.worktree`` is not used on purpose: it registers the worktree inside the user's ``.git``.
"""

from __future__ import annotations

import ast
import configparser
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import tomllib
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from src.agents.gitops import GitError
from src.agents.gitops import git as _raw_git
from src.agents.testrun import import_paths

SKIP_DIRS = {".git", "node_modules", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".tox", ".nox",
             ".hypothesis", ".cache"}
MAX_IGNORED_BYTES = 1_000_000_000
COMPILED = {".c", ".cc", ".cpp", ".cxx", ".h", ".hpp", ".pyx", ".pxd", ".rs", ".f", ".f90"}
LOCKS = {"poetry.lock", "uv.lock", "pdm.lock", "pixi.lock", "pylock.toml", "conda-lock.yml", "environment.yml", "environment.yaml",
         "setup.py"}


class CannotCheck(Exception):
    """The check cannot give an answer; the message says why in plain words."""

    def __init__(self, message: str, notices: list[str] | None = None) -> None:
        super().__init__(message)
        self.notices = notices or []


class NothingChanged(CannotCheck):
    """The code is the same as at the commit it would be compared with."""


def git_env() -> dict[str, str]:
    """This process's environment without anything that points git elsewhere or lets it write or fetch."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_NO_LAZY_FETCH="1", GIT_LFS_SKIP_SMUDGE="1")
    return env


def git(repo: Path, *args: str, check: bool = True, index: str | None = None) -> str:
    """``git`` in ``repo``, without hooks or the file-system monitor; ``index`` replaces the project's index file."""
    env = git_env()
    if index:
        env["GIT_INDEX_FILE"] = index
    return _raw_git(repo, "-c", "core.fsmonitor=false", "-c", f"core.hooksPath={os.devnull}", *args, check=check, env=env)


def _against_files(repo: Path, *args: str) -> str:
    """A git command that compares with the files on disk, run on a private copy of the index.

    ``git diff`` rewrites ``.git/index`` when file times look stale, whatever ``GIT_OPTIONAL_LOCKS`` says.
    """
    with tempfile.TemporaryDirectory(prefix="blastradius-index-") as tmp:
        real, private = Path(git(repo, "rev-parse", "--path-format=absolute", "--git-path", "index")), Path(tmp) / "index"
        if real.exists():
            shutil.copy2(real, private)
        return git(repo, *args, index=str(private))


# ---- what to compare --------------------------------------------------------------------------------------------
@dataclass
class Comparison:
    """The old commit, why it was picked, and what changed since."""

    top: Path                                   # git's top folder, resolved
    base: str
    why: str
    changed: dict[str, str] = field(default_factory=dict)    # path -> A | M | D
    uncommitted: list[str] = field(default_factory=list)     # new files that are in no commit yet (untracked or staged)
    notices: list[str] = field(default_factory=list)
    moved: dict[str, str] = field(default_factory=dict)      # new path -> old path of test files that only moved

    @property
    def short(self) -> str:
        """Short commit id shown to people."""
        return self.base[:7]


def _exists(repo: Path, ref: str) -> bool:
    return git(repo, "rev-parse", "--verify", "--quiet", ref + "^{commit}", check=False) != ""


def _main_name(repo: Path) -> str | None:
    """The main branch's name: origin/HEAD, then main, then master."""
    head = git(repo, "symbolic-ref", "--quiet", "refs/remotes/origin/HEAD", check=False)
    if head.startswith("refs/remotes/origin/"):
        return head[len("refs/remotes/origin/"):]
    return next((n for n in ("main", "master")
                 if _exists(repo, f"refs/heads/{n}") or _exists(repo, f"refs/remotes/origin/{n}")), None)


def _earlier_commits(repo: Path, name: str | None) -> list[str]:
    """A notice when commits before the last one are left out of the comparison and not known to be shared."""
    origin = f"refs/remotes/origin/{name}"
    if name and _exists(repo, origin):
        ahead = int(git(repo, "rev-list", "--count", f"{origin}..HEAD") or 0)
        if not ahead:
            return []
        fork = git(repo, "merge-base", origin, "HEAD", check=False)
        if fork:
            one = ahead == 1
            return [f"{ahead} commit{'' if one else 's'} not on origin/{name} yet {'is' if one else 'are'} not included, "
                    f"so a test {'it' if one else 'they'} broke shows as already broken.\n"
                    f"To include {'it' if one else 'them'}: blastradius check --base {fork[:7]}"]
    if not _exists(repo, "HEAD~1"):
        return []
    return ["Earlier commits are not included, so a test they broke shows as already broken.\n"
            "To include the last commit too: blastradius check --base HEAD~1"]


def compare(start: Path, base: str | None = None) -> Comparison:
    """Pick the old commit and list what changed since.

    Raises:
        CannotCheck: When there is nothing to compare, or no way to tell with what.
    """
    if shutil.which("git") is None:
        raise CannotCheck("Git is not installed.")
    top_text = git(start, "rev-parse", "--show-toplevel", check=False)
    if not top_text:
        raise CannotCheck("This folder is not a git project, so there is no earlier version to compare with.")
    top = Path(top_text).resolve()
    if not _exists(top, "HEAD"):
        raise CannotCheck("This project has no commits yet, so there is no earlier version to compare with.")
    branch = git(top, "symbolic-ref", "--quiet", "--short", "HEAD", check=False) or None
    dirty = _against_files(top, "status", "--porcelain", "--untracked-files=normal") != ""
    name = _main_name(top)
    notices: list[str] = []
    if base is not None:
        sha = "" if base.startswith("-") else git(top, "rev-parse", "--verify", "--quiet", base + "^{commit}", check=False)
        if not sha:
            raise CannotCheck(f"There is no commit called {base!r} in this project.")
        why = "the commit you named"
    elif (branch is not None and branch == name) or (branch is None and dirty):
        sha, why = git(top, "rev-parse", "HEAD"), "your last commit"
        notices = _earlier_commits(top, name if branch else None)
    elif name is None:
        raise CannotCheck("This project has no main or master branch, so it is unclear what to compare with. "
                          "Name a commit: blastradius check --base <commit>")
    else:
        forks = {f for ref in (f"refs/heads/{name}", f"refs/remotes/origin/{name}") if _exists(top, ref)
                 if (f := git(top, "merge-base", ref, "HEAD", check=False))}
        if not forks:
            raise CannotCheck(f"This branch shares no history with {name}. "
                              "Name a commit: blastradius check --base <commit>")
        sha = min(sorted(forks), key=lambda f: int(git(top, "rev-list", "--count", f"{f}..HEAD")))
        why = f"where your branch left {name}"
    out = Comparison(top, sha, why, notices=notices)
    parts = _against_files(top, "diff", "--name-status", "-z", "--no-renames", "--no-ext-diff", sha, "--").split("\0")
    for status, path in zip(parts[0::2], parts[1::2]):
        out.changed[path] = {"A": "A", "D": "D"}.get(status[:1], "M")
    out.uncommitted = _listed(top, "--others", "--exclude-standard")
    for path in out.uncommitted:
        out.changed[path] = "M" if out.changed.get(path) == "D" else "A"
    staged = _against_files(top, "diff", "--name-only", "-z", "--no-renames", "--no-ext-diff", "--diff-filter=A", "HEAD", "--")
    out.uncommitted = sorted({*out.uncommitted, *(p for p in staged.split("\0") if p)})
    if not out.changed:
        raise NothingChanged(f"Nothing has changed since commit {out.short} ({why}).", notices)
    return out


def _listed(repo: Path, *flags: str) -> list[str]:
    return [p for p in git(repo, "ls-files", "-z", *flags).split("\0") if p]


def old_text(cmp: Comparison, path: str) -> str | None:
    """A file as it was at the old commit; None when it was not there."""
    if not git(cmp.top, "ls-tree", "--name-only", cmp.base, "--", path):
        return None
    return git(cmp.top, "show", f"{cmp.base}:{path}")


def new_text(cmp: Comparison, path: str) -> str | None:
    try:
        return (cmp.top / path).read_text(encoding="utf-8")
    except OSError:
        return None


# ---- what kind of files changed ---------------------------------------------------------------------------------
def _cfg(text: str) -> configparser.ConfigParser:
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    parser.read_string(text)
    return parser


def _toml_dependencies(text: str) -> object:
    data = tomllib.loads(text)
    tool, project = data.get("tool", {}), data.get("project", {})
    poetry = tool.get("poetry", {})
    return [project.get(k) for k in ("dependencies", "optional-dependencies", "requires-python")] + [
        data.get("dependency-groups"), data.get("build-system"),
        {k: v for k, v in poetry.items() if "dependencies" in k or k in ("group", "extras")},
        {k: v for k, v in tool.get("uv", {}).items() if "dependencies" in k or k == "sources"},
        tool.get("pdm", {}).get("dev-dependencies"), tool.get("hatch", {}).get("envs")]


def _cfg_dependencies(text: str) -> object:
    parser = _cfg(text)
    options = dict(parser["options"]) if parser.has_section("options") else {}
    extras = dict(parser["options.extras_require"]) if parser.has_section("options.extras_require") else {}
    return [{k: options.get(k) for k in ("install_requires", "setup_requires", "tests_require", "python_requires")}, extras]


def _section(*names: str):
    def read(text: str) -> object:
        parser = _cfg(text)
        return [dict(parser[n]) if parser.has_section(n) else None for n in names]
    return read


def _differs(cmp: Comparison, path: str, read) -> bool:
    """Whether the part of a file that ``read`` picks out changed. An unreadable file counts as changed."""
    texts = old_text(cmp, path), new_text(cmp, path)
    try:
        old, new = (read(t or "") for t in texts)
    except (tomllib.TOMLDecodeError, configparser.Error):
        return True
    return old != new


def dependencies_changed(cmp: Comparison) -> list[str]:
    """Changed files that say which packages the project needs."""
    found = []
    for path in cmp.changed:
        p = PurePosixPath(path)
        if p.name == "pyproject.toml":
            hit = _differs(cmp, path, _toml_dependencies)
        elif p.name == "setup.cfg":
            hit = _differs(cmp, path, _cfg_dependencies)
        else:
            hit = (p.name in LOCKS or p.name.startswith("Pipfile")
                   or p.suffix in (".txt", ".in", ".lock") and (p.name.startswith("requirements") or p.parent.name == "requirements"))
        if hit:
            found.append(path)
    return sorted(found)


def is_test_file(path: str) -> bool:
    """A file pytest reads tests or fixtures from, by its usual names."""
    name = PurePosixPath(path).name
    return name == "conftest.py" or name.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py"))


# Files with pytest's settings, and how to read them; None: the whole file is settings.
PYTEST_SETTINGS = {"pytest.ini": None, ".pytest.ini": None, "pytest.toml": None, ".pytest.toml": None,
                   "pyproject.toml": lambda t: tomllib.loads(t).get("tool", {}).get("pytest"),
                   "setup.cfg": _section("tool:pytest"), "tox.ini": _section("pytest")}


# Names of folders that usually hold tests.
TESTS_FOLDER = re.compile(r"(.*[_-])?tests?([_-].*)?|testing|(unit|integration|functional|func|system|acceptance|regression|smoke|e2e)tests?")


def edited_tests(cmp: Comparison, collected: set[str]) -> list[str]:
    """Files that can make tests weaker and were changed or deleted, or are a new conftest.py or new pytest settings.

    Args:
        cmp: The comparison.
        collected: Files pytest found tests in, on either side (catches unusual names).
    """
    found = []
    for path, status in cmp.changed.items():
        p = PurePosixPath(path)
        if status == "A" and p.name != "conftest.py" and p.name not in PYTEST_SETTINGS or path in cmp.moved.values():
            continue
        if p.name in PYTEST_SETTINGS:
            read = PYTEST_SETTINGS[p.name]
            hit = read is None or _differs(cmp, path, read)
        else:
            hit = path in collected or is_test_file(path) or any(TESTS_FOLDER.fullmatch(d.lower()) for d in p.parts[:-1])
        if hit:
            found.append(path)
    return sorted(found)


def unsupported(cmp: Comparison) -> None:
    """Raise when the project uses something whose old version can't be rebuilt faithfully."""
    if any(git(cmp.top, "ls-tree", "--name-only", rev, "--", ".gitmodules") for rev in (cmp.base, "HEAD")) \
            or (cmp.top / ".gitmodules").exists():
        raise CannotCheck("This project uses git submodules, which are not supported yet.")
    for path in _listed(cmp.top, "--", ".gitattributes", "**/.gitattributes"):
        if "filter=" in ((new_text(cmp, path) or "") + (old_text(cmp, path) or "")):
            raise CannotCheck("This project uses Git LFS or another git filter, which is not supported yet.")
    compiled = sorted(p for p in cmp.changed if PurePosixPath(p).suffix.lower() in COMPILED)
    if compiled:
        raise CannotCheck(f"This change edits code that has to be compiled ({compiled[0]}), and BlastRadius can't "
                          "build the old and the new version.")


# ---- the folder pytest runs in ----------------------------------------------------------------------------------
def project_folder(start: Path, top: Path) -> Path:
    """The nearest folder from ``start`` up to ``top`` that has Python project or pytest settings; else ``top``."""
    folder = start.resolve()
    while folder != top and top in folder.parents:
        if any((folder / n).is_file() for n in ("pytest.ini", ".pytest.ini", "pyproject.toml", "setup.cfg", "setup.py",
                                                "tox.ini")):
            return folder
        folder = folder.parent
    return top


def _project_name(folder: Path) -> str | None:
    """The distribution name the project gives itself."""
    try:
        name = tomllib.loads((folder / "pyproject.toml").read_text(encoding="utf-8"))
        name = name.get("project", {}).get("name") or name.get("tool", {}).get("poetry", {}).get("name")
        if name:
            return name
    except (OSError, tomllib.TOMLDecodeError):
        pass
    try:
        name = _cfg((folder / "setup.cfg").read_text(encoding="utf-8")).get("metadata", "name", fallback=None)
        if name:
            return name
    except (OSError, configparser.Error):
        pass
    try:
        m = re.search(r"\bname\s*=\s*['\"]([\w.-]+)['\"]", (folder / "setup.py").read_text(encoding="utf-8"))
        return m.group(1) if m else None
    except OSError:
        return None


# ---- the user's Python ------------------------------------------------------------------------------------------
_PROBE = r"""
import json, os, re, sys
from importlib import metadata as md
want = re.sub(r"[-_.]+", "-", sys.argv[1]).lower()
out = {"version": list(sys.version_info[:2]), "prefix": sys.prefix, "path": [p for p in sys.path if p], "pytest": None,
       "plugins": [], "source": None, "names": [], "installed": False}
for d in md.distributions():
    n = re.sub(r"[-_.]+", "-", d.metadata["Name"] or "").lower()
    if n == "pytest": out["pytest"] = d.version
    if n in ("pytest-xdist", "pytest-cov"): out["plugins"].append(n)
    if want and n == want:
        out["installed"] = True
        url = json.loads(d.read_text("direct_url.json") or "{}")
        if url.get("dir_info", {}).get("editable") and url.get("url", "").startswith("file://"):
            from urllib.request import url2pathname
            out["source"] = url2pathname(url["url"][7:])
        out["names"] += (d.read_text("top_level.txt") or "").split()
        for f in d.files or []:
            top = f.parts[0]
            if len(f.parts) > 1 and f.name == "__init__.py" and len(f.parts) == 2: out["names"].append(top)
            if len(f.parts) == 1 and top.endswith(".py"):
                if top.startswith("__editable__"):
                    try: src = open(str(d.locate_file(f)), encoding="utf-8").read()
                    except OSError: src = ""
                    m = re.search(r"^MAPPING[^=]*= (\{.*?\})$", src, re.M)
                    out["mapping"] = m.group(1) if m else None
                else: out["names"].append(top[:-3])
print(json.dumps(out))
"""


@dataclass
class UserPython:
    """The interpreter the tests run with, and what it knows about the project."""

    path: str
    prefix: Path
    pytest: str
    plugins: list[str]
    sys_path: list[str]
    source: str | None = None         # where an editable install of the project points
    names: set[str] = field(default_factory=set)
    installed: bool = False           # the project itself is installed there, in any way


def _probe(python: str, name: str | None) -> dict | None:
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "PYTHONHOME", "__PYVENV_LAUNCHER__")}
    try:
        p = subprocess.run([python, "-B", "-c", _PROBE, name or ""], capture_output=True, text=True, timeout=60,
                           cwd=os.path.abspath(os.sep), env=env, stdin=subprocess.DEVNULL)
        return json.loads(p.stdout.strip().splitlines()[-1]) if p.returncode == 0 else None
    except (OSError, ValueError, IndexError, subprocess.TimeoutExpired):
        return None


def find_python(cmp: Comparison, folder: Path, named: str | None = None) -> UserPython:
    """The project's own Python: --python, the active virtualenv, the project's, conda, then PATH.

    BlastRadius's own Python is refused unless it is named with --python or is the project's own environment.
    """
    ours = Path(sys.prefix).resolve()
    main_checkout = Path(git(cmp.top, "rev-parse", "--path-format=absolute", "--git-common-dir")).resolve().parent
    homes = list(dict.fromkeys([folder, cmp.top, main_checkout]))
    tries: list[str] = []
    if named:
        found = shutil.which(os.path.expanduser(named))
        if not found:
            raise CannotCheck(f"There is no Python at {named}.")
        tries = [os.path.abspath(found)]
    else:
        envs = [os.environ.get("VIRTUAL_ENV")] + [str(h / d) for h in homes for d in (".venv", "venv", "env")]
        envs.append(os.environ.get("CONDA_PREFIX"))
        tries = [str(Path(e) / "bin" / "python") for e in envs if e]
        for d in os.environ.get("PATH", "").split(os.pathsep):
            tries += [os.path.join(d, n) for n in ("python3", "python")] if d else []
    refused = False
    for python in dict.fromkeys(tries):
        if not os.access(python, os.X_OK):
            continue
        info = _probe(python, _project_name(folder))
        if info is None:
            if named:
                raise CannotCheck(f"{named} did not start as a Python.")
            continue
        prefix = Path(info["prefix"]).resolve()
        if not named and prefix == ours and not any(h == prefix or h in prefix.parents for h in homes):
            refused = True
            continue
        if tuple(info["version"]) < (3, 8):
            raise CannotCheck(f"The project's Python ({python}) is older than 3.8, which is not supported.")
        if not info["pytest"]:
            raise CannotCheck(f"pytest is not installed in the project's Python ({python}). "
                              "Install it there, or name another one: blastradius check --python <path>")
        names = set(info["names"])
        if info.get("mapping"):
            try:
                names |= {k.partition(".")[0] for k in ast.literal_eval(info["mapping"])}
            except (ValueError, SyntaxError):
                pass
        source = str(Path(info["source"]).resolve()) if info["source"] else None
        return UserPython(python, prefix, info["pytest"], info["plugins"], info["path"], source,
                          {n for n in names if n.isidentifier()} - sys.stdlib_module_names, info["installed"] or
                          any(_inside(Path(p).resolve(), [cmp.top]) and not _inside(Path(p).resolve(), [prefix])
                              for p in info["path"]))
    raise CannotCheck("The only Python found is BlastRadius's own, not your project's. "
                      "Name yours: blastradius check --python <path>" if refused else
                      "No Python was found for this project. Name one: blastradius check --python <path>")


# ---- copies -----------------------------------------------------------------------------------------------------
def _inside(path: Path, roots: list[Path]) -> bool:
    return any(path == r or r in path.parents for r in roots)


def _is_env(folder: Path) -> bool:
    return (folder / "pyvenv.cfg").exists() or (folder / "conda-meta").is_dir()


def _skipped(folder: Path) -> bool:
    return folder.name in SKIP_DIRS or _is_env(folder)


@dataclass
class Copies:
    """Two clean copies to take each run's own copy from."""

    old: Path
    new: Path
    left_out: list[str] = field(default_factory=list)      # ignored files too big to copy
    ignored: list[str] = field(default_factory=list)       # files git ignores: the same ones on both sides
    skipped: list[str] = field(default_factory=list)       # folders never copied (virtualenvs, caches, node_modules)


def through_link(root: Path, path: str) -> bool:
    """Whether a folder on the way from ``root`` to ``path`` is a link, so that ``path`` really lies somewhere else."""
    return any((root / folder).is_symlink() for folder in PurePosixPath(path).parents)


def put(src: Path, side: Path, path: str) -> None:
    """Copy one file or link to ``path`` in the copy ``side``.

    A link or file that stands where ``path`` needs a folder is replaced. Writing through such a link would change files
    outside the copy, perhaps the user's own.
    """
    for folder in reversed(list(PurePosixPath(path).parents)[:-1]):
        if (side / folder).is_symlink() or (side / folder).is_file():
            (side / folder).unlink()
            break
    dst = side / path
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.is_symlink() or dst.exists():
        shutil.rmtree(dst) if dst.is_dir() and not dst.is_symlink() else dst.unlink()
    shutil.copy2(src, dst, follow_symlinks=False)


def _clone(top: Path, sha: str, dest: Path) -> None:
    # A shared clone reads the project's objects in place and writes only below ``dest``.
    p = subprocess.run(["git", "-c", "core.fsmonitor=false", "-c", f"core.hooksPath={os.devnull}", "clone", "--quiet",
                        "--shared", "--no-checkout", "--template=", str(top), str(dest)],
                       capture_output=True, text=True, env=git_env(), stdin=subprocess.DEVNULL)
    if p.returncode:
        raise GitError(p.stderr.strip())
    git(dest, "checkout", "--quiet", "--detach", sha)


def _ignored(top: Path, copies: Copies) -> tuple[list[str], list[str]]:
    """Files and empty folders git ignores, without virtualenvs, caches and nested repositories."""
    files, empty, total = [], [], 0
    for entry in _listed(top, "--others", "--ignored", "--exclude-standard", "--directory"):
        root = top / entry
        if not entry.endswith("/"):
            walk = [(str(root.parent), [], [root.name])]
        elif _skipped(root):
            copies.skipped.append(entry)
            continue
        else:
            walk = os.walk(root)
        for folder, dirs, names in walk:
            here = Path(folder)
            for d in list(dirs):
                if (here / d).is_symlink() and d not in SKIP_DIRS:
                    dirs.remove(d)
                    files.append((here / d).relative_to(top).as_posix())        # copy the link itself
                elif _skipped(here / d) or (here / d / ".git").exists():
                    dirs.remove(d)
                    copies.skipped.append((here / d).relative_to(top).as_posix() + "/")
            if entry.endswith("/") and not dirs and not names:
                empty.append(here.relative_to(top).as_posix())
            for n in names:
                p = here / n
                info = p.lstat()
                if n.endswith((".pyc", ".pyo")) or not (stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode)):
                    continue
                rel = p.relative_to(top).as_posix()
                total += info.st_size
                (copies.left_out if total > MAX_IGNORED_BYTES else files).append(rel)
    return files, empty


def _blocked(side: Path, path: str) -> bool:
    return through_link(side, path) or any((side / f).is_file() for f in PurePosixPath(path).parents)


def make_copies(cmp: Comparison, area: Path) -> Copies:
    """Build the old and the new version of the project under ``area``.

    Files git ignores (such as ``.env``) go into both, byte for byte and unread, because tests may need them.
    """
    copies = Copies(area / "old", area / "new")
    head = git(cmp.top, "rev-parse", "HEAD")
    _clone(cmp.top, cmp.base, copies.old)
    _clone(cmp.top, head, copies.new)
    # git's index still lists the files of a folder that was replaced by a link; they are gone, not behind the link.
    current = {p for p in _listed(cmp.top, "--cached", "--others", "--exclude-standard")
               if os.path.lexists(cmp.top / p) and not through_link(cmp.top, p)}
    for path in _listed(copies.new, "--cached"):
        there = copies.new / path
        became_folder = (there.is_symlink() or there.is_file()) and (cmp.top / path).is_dir() and not (cmp.top / path).is_symlink()
        if became_folder:
            current.discard(path)
        if path not in current:
            there.unlink(missing_ok=True)
    for path in sorted(current):
        src = cmp.top / path
        if src.is_dir() and not src.is_symlink():      # a repository inside the repository
            copies.skipped.append(path)
        elif not path.endswith((".pyc", ".pyo")):
            put(src, copies.new, path)
    copies.ignored, empty = _ignored(cmp.top, copies)
    for path in copies.ignored:
        for side in (copies.old, copies.new):
            if _blocked(side, path):                    # a file or link on this side where the other has a folder
                copies.left_out.append(path)
            elif not os.path.lexists(side / path):
                put(cmp.top / path, side, path)
    for path in empty:
        for side in (copies.old, copies.new):
            if not _blocked(side, path) and not os.path.lexists(side / path):
                (side / path).mkdir(parents=True)
    for side in (copies.old, copies.new):
        _anchor_links(side, cmp.top)
    return copies


def _anchor_links(side: Path, top: Path) -> None:
    """Make links mean in the copy what they mean in the project.

    A relative link that leads out of the project would lead nowhere from the copy, so it gets the full path. A link that
    names the project by its full path would lead back into the real one, so it is turned towards the copy.
    """
    for folder, dirs, names in os.walk(side):
        here = Path(folder)
        if here == side and ".git" in dirs:
            dirs.remove(".git")
        for link in (here / n for n in [*dirs, *names]):
            if not link.is_symlink():
                continue
            target = os.readlink(link)
            if os.path.isabs(target):
                full = Path(os.path.realpath(os.path.dirname(target))) / os.path.basename(target)
                if not _inside(full, [top]) or any(_skipped(f) for f in [full, *full.parents] if _inside(f, [top])):
                    continue
                new = os.path.relpath(side / full.relative_to(top), here)
            else:
                full = Path(os.path.normpath(top / here.relative_to(side) / target))
                if _inside(full, [top]):
                    continue
                new = str(full)
            link.unlink()
            link.symlink_to(new)


def fingerprint(top: Path) -> dict[str, tuple]:
    """Size, time and mode of every file of the project, without .git, virtualenvs and caches."""
    seen: dict[str, tuple] = {}
    for folder, dirs, names in os.walk(top):
        here = Path(folder)
        dirs[:] = [d for d in dirs if not _skipped(here / d)]
        for n in names:
            if n == ".git" or n.endswith((".pyc", ".pyo")):
                continue
            try:
                info = (here / n).lstat()
            except FileNotFoundError:
                continue
            seen[(here / n).relative_to(top).as_posix()] = (info.st_size, info.st_mtime_ns, info.st_mode)
    return seen


def import_folders(cmp: Comparison, copies: Copies, folder: str, python: UserPython) -> list[str]:
    """Folders (relative to the project's top) the project's code is imported from, first ones first.

    The folder pytest runs in, its ``src/`` in a ``src`` layout (old or new), and every folder of the project that the
    user's Python already has on its path through an editable install.
    """
    found = []
    for copy in (copies.new, copies.old):
        for path in map(Path, import_paths(copy / folder)):
            if path != copy / folder and (path / "__init__.py").exists():
                continue        # ``src`` is itself the package
            found.append(path.relative_to(copy).as_posix())
    for entry in python.sys_path:
        real = Path(entry).resolve()
        if _inside(real, [cmp.top]) and not _inside(real, [python.prefix]) and real.is_dir():
            found.append(real.relative_to(cmp.top).as_posix())
    # A folder with, say, its own types.py must not come before the standard library while Python starts. pytest still
    # finds the folder it runs in, and br_check_guard turns an editable install's folder towards the copy after the start.
    return [f for f in dict.fromkeys(found)
            if not any(_own_names(c / f) & sys.stdlib_module_names for c in (copies.new, copies.old))]


def _own_names(folder: Path) -> set[str]:
    """Import names of the modules and packages directly in ``folder``."""
    return {p.stem if p.suffix == ".py" else p.name for p in (folder.iterdir() if folder.is_dir() else ())
            if p.suffix == ".py" or (p / "__init__.py").exists()}


def provided_names(copy: Path, folders: list[str]) -> set[str]:
    """Top-level import names the project's own files provide."""
    names = set().union(*(_own_names(copy / f) for f in folders))
    return {n for n in names if n.isidentifier()} - sys.stdlib_module_names
