"""Build the installable Claude Code plugin (D-74): ``python scripts/build_claude_plugin.py [folder]``.

The plugin is written in ``integrations/claude-code/``, the check it runs in ``src/check/``. People install it from a
small repository of its own; this script makes that repository's content, by default in ``dist/claude-code-plugin``.
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# All the check needs. Everything here uses only Python's standard library.
CODE = ("src/check", "src/agents/__init__.py", "src/agents/gitops.py", "src/agents/testrun.py")


def build(out: Path) -> Path:
    """Write the plugin to ``out``. An earlier build there is replaced, except its ``.git``.

    Raises:
        SystemExit: When ``out`` holds something that is not an earlier build.
    """
    if out.exists():
        if any(out.iterdir()) and "blastradius" not in _text(out / ".claude-plugin" / "plugin.json"):
            raise SystemExit(f"{out} is not an earlier build of the plugin, so it is left alone.")
        for old in out.iterdir():
            if old.name != ".git":
                shutil.rmtree(old) if old.is_dir() and not old.is_symlink() else old.unlink()
    skip = shutil.ignore_patterns("__pycache__")
    shutil.copytree(ROOT / "integrations" / "claude-code", out, dirs_exist_ok=True, ignore=skip)
    shutil.copy(ROOT / "LICENSE", out)
    for name in CODE:
        src, dst = ROOT / name, out / "lib" / name
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(src, dst, ignore=skip) if src.is_dir() else shutil.copy(src, dst)
    return out


def _text(file: Path) -> str:
    return file.read_text(encoding="utf-8") if file.is_file() else ""


if __name__ == "__main__":
    folder = build(Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "dist" / "claude-code-plugin")
    size = sum(f.stat().st_size for f in folder.rglob("*") if f.is_file() and ".git" not in f.relative_to(folder).parts)
    print(f"{folder}: {size / 1000:.0f} kB")
