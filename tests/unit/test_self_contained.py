import pathlib
import subprocess

import pytest

pytestmark = pytest.mark.unit

ROOT = pathlib.Path(__file__).resolve().parents[2]
SKIPPED_FOLDERS = {".git", "__pycache__", ".pytest_cache", ".ruff_cache", ".venv", "node_modules"}
# The names are built from parts, so this file does not hold them.
FORBIDDEN = [
    "AGENTS" + ".md",
    "CLAUDE" + ".md",
    "llms" + ".txt",
    "sync-fork" + ".yml",
    "upstream-pr" + ".yml",
    "mirror" + ".yml",
]
# Files of the fork flow that the public copy leaves out; they name the files above.
FLOW_FILES = {".github/dependabot.yml"}


def _tracked():
    try:
        inside = subprocess.run(
            ["git", "rev-parse", "--is-inside-work-tree"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        if inside.returncode == 0 and inside.stdout.strip() == "true":
            listing = subprocess.run(
                ["git", "ls-files", "-z"],
                cwd=ROOT,
                capture_output=True,
                text=True,
                check=True,
            )
            names = [name for name in listing.stdout.split("\0") if name]
            return [ROOT / name for name in names if (ROOT / name).is_file()]
    except (OSError, subprocess.CalledProcessError):
        pass
    return [
        path
        for path in ROOT.rglob("*")
        if path.is_file() and not SKIPPED_FOLDERS & set(path.relative_to(ROOT).parts)
    ]


def test_no_file_names_the_agent_files_or_the_fork_workflows():
    me = pathlib.Path(__file__).resolve()
    found = []
    for path in _tracked():
        if path.resolve() == me or path.name in FORBIDDEN:
            continue
        if path.relative_to(ROOT).as_posix() in FLOW_FILES:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        for name in FORBIDDEN:
            if name in text:
                found.append(f"{path.relative_to(ROOT)}: {name}")
    assert found == []
