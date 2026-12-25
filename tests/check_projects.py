"""Build small real git projects for the `blastradius check` tests (no mocks: real git, real pytest, real copies)."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import sysconfig
import venv
from pathlib import Path

FIXTURES = Path(__file__).parent / "fixtures" / "check"
EXAMPLE = FIXTURES / "example"
ROOT = Path(__file__).resolve().parents[1]


def git(repo: Path, *args: str) -> str:
    """Run git in a test project, as a made-up user and without the machine's own git settings."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull)
    p = subprocess.run(["git", "-C", str(repo), "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                        "-c", "protocol.file.allow=always", *args], capture_output=True, text=True, env=env)
    assert p.returncode == 0, p.stderr
    return p.stdout.strip()


def write(repo: Path, files: dict[str, str | None]) -> None:
    """Write files (None deletes one)."""
    for name, text in files.items():
        path = repo / name
        if text is None:
            path.unlink()
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")


def commit(repo: Path, message: str = "work") -> str:
    """Commit everything and return the commit id."""
    git(repo, "add", "--all")
    git(repo, "commit", "--quiet", "--allow-empty", "-m", message)
    return git(repo, "rev-parse", "HEAD")


def new_project(folder: Path, files: dict[str, str], branch: str = "main") -> Path:
    """A git project with one commit."""
    folder.mkdir(parents=True)
    git(folder, "init", "--quiet", f"--initial-branch={branch}")
    write(folder, {".gitignore": ".env\n.venv/\n__pycache__/\n*.egg-info/\n", **files})
    commit(folder, "first")
    return folder


def example(folder: Path) -> Path:
    """The checked-in example: `before/` in two commits, then `after/` and `.env` left uncommitted."""
    folder.mkdir(parents=True)
    git(folder, "init", "--quiet", "--initial-branch=main")
    shutil.copytree(EXAMPLE / "before", folder, dirs_exist_ok=True, ignore=shutil.ignore_patterns("__pycache__"))
    (folder / "gitignore.txt").rename(folder / ".gitignore")
    git(folder, "add", "pyproject.toml", ".gitignore")
    git(folder, "commit", "--quiet", "-m", "start")
    commit(folder, "the shop")
    shutil.copytree(EXAMPLE / "after", folder, dirs_exist_ok=True, ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copy(EXAMPLE / "local" / "env.txt", folder / ".env")
    return folder


def user_python(folder: Path, path_lines: tuple[str, ...] = ()) -> Path:
    """A virtualenv that stands in for the user's own Python: it sees this environment's pytest, nothing is installed."""
    venv.create(folder, with_pip=False, symlinks=True)
    site = next((folder / "lib").glob("python*")) / "site-packages"
    (site / "deps.pth").write_text("\n".join([sysconfig.get_paths()["purelib"], *path_lines]) + "\n")
    return folder / "bin" / "python"


def site_packages(python: Path) -> Path:
    """The site-packages folder of a virtualenv made by `user_python`."""
    return next((python.parent.parent / "lib").glob("python*")) / "site-packages"


def snapshot(repo: Path) -> dict:
    """Everything that must not change: every file's content and time, git status, HEAD, branches, worktrees, index."""
    files = {}
    if not repo.exists():
        return files
    for p in sorted(repo.rglob("*")):
        info = p.lstat()
        body = os.readlink(p) if p.is_symlink() else hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else ""
        files[p.relative_to(repo).as_posix()] = (body, info.st_mode, info.st_mtime_ns)
    return files


def run_check(repo: Path, *args: str, python: Path | str | None = None, tmp: Path | None = None,
              env: dict[str, str] | None = None, prelude: str = "", timeout: float = 170) -> tuple[int, dict, str]:
    """Run the command as a user would and return its exit code, JSON answer and stderr."""
    full = {k: v for k, v in os.environ.items() if k != "PYTEST_ADDOPTS"}
    full.update(env or {})
    if tmp is not None:
        tmp.mkdir(parents=True, exist_ok=True)
        full["TMPDIR"] = str(tmp)
    cmd = [str(Path(sys.executable).parent / "blastradius"), "check", "--json", *args]
    if prelude:
        cmd[:1] = [sys.executable, "-P", "-c", f"import sys; from src.check.cli import main; {prelude}; sys.exit(main())"]
    p = subprocess.run(cmd + (["--python", str(python)] if python else []), cwd=repo, capture_output=True, text=True,
                       env=full, timeout=timeout)
    return p.returncode, json.loads(p.stdout) if p.stdout.strip() else {}, p.stderr
