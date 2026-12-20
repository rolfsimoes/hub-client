"""The local registry of remotes: the file `remotes.json` in the config folder.

The file holds each remote with its URL and token, in plain text, like `mc` and `~/.netrc`.
It is private to the user: the folder is 0700 and the file is 0600, and a file that is a
symlink, is owned by another user or has any group or other bit is refused.
"""

import json
import os
import re
import stat
from dataclasses import dataclass, field

FILE = "remotes.json"
VERSION = 1
_NAME = re.compile(r"[a-z0-9][a-z0-9_-]*")


class RegistryError(Exception):
    """A registry problem; `str(error)` is one line and never holds a token."""


@dataclass
class Remote:
    """One hub server: its user URL, its token and its connection settings."""

    url: str
    token: str
    socks_host: str | None = None
    socks_port: int | None = None
    image: str | None = None
    insecure_tls: bool = False


@dataclass
class Registry:
    """The remotes by name, and the name of the default one (or None)."""

    default: str | None = None
    remotes: dict = field(default_factory=dict)


def check_name(name):
    """Raise `RegistryError` unless `name` is `[a-z0-9][a-z0-9_-]*`."""
    if not isinstance(name, str) or not _NAME.fullmatch(name):
        raise RegistryError("a remote name uses a-z, 0-9, - and _, and starts with a-z or 0-9")


def _is(value, kind):
    """True when `value` has exactly this type (a bool is not an int)."""
    return type(value) is kind


def _remote(name, data):
    if not isinstance(data, dict):
        raise RegistryError(f"remote {name} is not an object")
    checks = {
        "url": (str,),
        "token": (str,),
        "socks_host": (str, type(None)),
        "socks_port": (int, type(None)),
        "image": (str, type(None)),
        "insecure_tls": (bool,),
    }
    values = {}
    for key, kinds in checks.items():
        if key not in data and key in ("url", "token"):
            raise RegistryError(f"remote {name} has no {key}")
        value = data.get(key, False if key == "insecure_tls" else None)
        if not any(_is(value, kind) for kind in kinds):
            raise RegistryError(f"remote {name}: {key} has a wrong type")
        values[key] = value
    return Remote(**values)


def _parse(raw):
    try:
        data = json.loads(raw)
    except ValueError:
        raise RegistryError("the registry file is not valid JSON") from None
    if not isinstance(data, dict):
        raise RegistryError("the registry file is not a JSON object")
    if not _is(data.get("version"), int) or data["version"] != VERSION:
        raise RegistryError(f"the registry file is not version {VERSION}")
    remotes = data.get("remotes")
    default = data.get("default")
    if not isinstance(remotes, dict):
        raise RegistryError("the registry file has no remotes object")
    if default is not None and (not isinstance(default, str) or default not in remotes):
        raise RegistryError("the default remote is not in the registry file")
    found = {}
    for name, item in remotes.items():
        check_name(name)
        found[name] = _remote(name, item)
    return Registry(default=default, remotes=found)


def _open_at_once(path, flags):
    """Open with no wait for a writer, and never through a symlink."""
    return os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK)


def _read(path):
    """Return the bytes of the private registry file, None when it is missing."""
    try:
        handle = open(path, "rb", opener=_open_at_once)
    except FileNotFoundError:
        return None
    except IsADirectoryError:
        raise RegistryError(f"the registry file {path} is not a regular file") from None
    except OSError:
        raise RegistryError(f"the registry file {path} cannot be opened (a symlink?)") from None
    with handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise RegistryError(f"the registry file {path} is not a regular file")
        if info.st_uid != os.geteuid():
            raise RegistryError(f"the registry file {path} is owned by another user")
        if info.st_mode & 0o077:
            raise RegistryError(f"the registry file {path} must not be open to group or others")
        return handle.read()


def load(folder):
    """Return the registry of `folder`; a missing file is an empty registry."""
    raw = _read(os.path.join(os.fspath(folder), FILE))
    return Registry() if raw is None else _parse(raw)


def _text(reg):
    if reg.default is not None and reg.default not in reg.remotes:
        raise RegistryError("the default remote is not in the registry")
    remotes = {}
    for name, remote in reg.remotes.items():
        check_name(name)
        remotes[name] = {
            "url": remote.url,
            "token": remote.token,
            "socks_host": remote.socks_host,
            "socks_port": remote.socks_port,
            "image": remote.image,
            "insecure_tls": remote.insecure_tls,
        }
    data = {"version": VERSION, "default": reg.default, "remotes": remotes}
    return json.dumps(data, indent=2) + "\n"


def _same(path, content):
    try:
        info = os.lstat(path)
        if not stat.S_ISREG(info.st_mode):
            return False
        with open(path, "rb") as handle:
            return handle.read() == content
    except OSError:
        return False


def save(folder, reg):
    """Write the registry to `folder` (made 0700) as a private file, through a rename."""
    content = _text(reg).encode("utf-8")
    folder = os.fspath(folder)
    path = os.path.join(folder, FILE)
    if _same(path, content):
        return
    if not os.path.isdir(folder):
        os.makedirs(folder, mode=0o700, exist_ok=True)
        os.chmod(folder, 0o700)
    else:
        if os.stat(folder).st_uid != os.geteuid():
            raise RegistryError(f"the registry folder {folder} is owned by another user")
        os.chmod(folder, 0o700)
    temp = os.path.join(folder, f".{FILE}.{os.getpid()}.{os.urandom(4).hex()}.tmp")
    fd = os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            os.fchmod(handle.fileno(), 0o600)
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
    except BaseException:
        try:
            os.unlink(temp)
        except OSError:
            pass
        raise
