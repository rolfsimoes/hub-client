"""No IP addresses other than 127.0.0.1, provider tokens or user home paths in repository files."""

import pathlib
import re
import subprocess

import pytest

pytestmark = pytest.mark.unit

ROOT = pathlib.Path(__file__).resolve().parents[2]
IPV4 = re.compile(r"(?<![\w.])(\d{1,3}(?:\.\d{1,3}){3})(?![\w.])")
# Tokens of known providers (GitHub, PyPI).
# An absolute home directory of a user: a "home" or "Users" folder, then a name, then a slash.
# The pattern is built in two parts so that this file does not match itself.
HOME_PATH = re.compile("/(?:" + "home|Users" + ")/[^/\\s]+/")
SECRETS = re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}|github_pat_\w{20,}|pypi-[A-Za-z0-9_-]{20,}")


def _files():
    inside = subprocess.run(
        ["git", "rev-parse", "--is-inside-work-tree"],
        capture_output=True,
        cwd=ROOT,
        check=False,
        timeout=8,
    )
    if inside.returncode != 0:
        pytest.skip("not a git work tree; the file list comes from git")
    out = subprocess.run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
        capture_output=True,
        cwd=ROOT,
        check=True,
        timeout=8,
    ).stdout
    for name in out.split(b"\0"):
        path = ROOT / name.decode()
        if name and path.is_file():
            yield path


def _lines():
    for path in _files():
        data = path.read_bytes()
        if b"\0" in data:
            continue
        for number, line in enumerate(data.decode("utf-8", errors="replace").splitlines(), 1):
            yield f"{path.relative_to(ROOT)}:{number}", line


def test_no_ip_address_other_than_loopback():
    found = []
    for where, line in _lines():
        for match in IPV4.findall(line):
            octets = match.split(".")
            if all(int(part) <= 255 for part in octets) and match != "127.0.0.1":
                found.append(f"{where} {match}")
    assert not found, found


def test_no_provider_tokens():
    found = [where for where, line in _lines() if SECRETS.search(line)]
    assert not found, found


def test_no_absolute_home_path():
    found = [where for where, line in _lines() if HOME_PATH.search(line)]
    assert not found, found
