"""Options in a TOML file of the person: times, tries and limits.

`Settings` is the mechanism, for any application. `settings` is its instance for this package, with
the options of `defaults.toml`. The file is read at the first use, never at import.
"""

import difflib
import importlib.resources
import math
import os
import re
import stat
import threading
import tomllib

_SECRETS = ("token", "password", "secret")
_EXPECTED = {
    bool: "true or false",
    str: "a text that is not empty",
    int: "a whole number",
    float: "a number",
}
_SHOWN = 40


class SettingsError(ValueError):
    """A wrong settings file; `str(error)` is one line and never holds the value of a secret."""


def _shown(value):
    """A value or a name of the file, in one line that is not long."""
    try:
        text = repr(value)
    except (ValueError, RecursionError):
        return "a value that is too long"
    return text if len(text) <= _SHOWN else text[: _SHOWN - 3] + "..."


def _finite(value):
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _hint(name, names):
    near = difflib.get_close_matches(name, names, n=1)
    return f"; did you mean {near[0]}?" if near else ""


def _open_at_once(path, flags):
    """Open with no wait: the open of a fifo waits for a writer."""
    return os.open(path, flags | os.O_NONBLOCK)


def _read(path):
    """Return the TOML of the file as data."""
    try:
        with open(path, "rb", opener=_open_at_once) as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                raise SettingsError("it is not a regular file")
            return tomllib.loads(handle.read().decode("utf-8-sig"))
    except (FileNotFoundError, SettingsError):
        raise
    except OSError as error:
        raise SettingsError(f"the file cannot be read: {error.strerror or error}") from None
    except UnicodeDecodeError:
        raise SettingsError("the file is not text in UTF-8") from None
    except tomllib.TOMLDecodeError as error:
        raise SettingsError(f"the file is not valid TOML: {error}") from None
    except (ValueError, RecursionError):
        raise SettingsError(
            "the file is not valid TOML: a number is too long or the brackets are too deep"
        ) from None


def _make_folder(folder):
    """Make the folder with mode 700. One that exists stays as it is."""
    try:
        os.makedirs(folder, mode=0o700, exist_ok=True)
    except (FileExistsError, NotADirectoryError):
        raise NotADirectoryError(
            f"{folder} must be a folder, but a file is in its place or above it"
        ) from None


def _refuse_secrets(data):
    """Raise when a key, at any depth, looks like a token, a password or a secret."""
    waiting = [data]
    while waiting:
        item = waiting.pop()
        if isinstance(item, dict):
            for key in item:
                if any(word in key.lower() for word in _SECRETS):
                    raise SettingsError(
                        f"the key {_shown(key)} looks like a token, a password or a secret, "
                        "which never goes in this file"
                    )
            waiting.extend(item.values())
        elif isinstance(item, list):
            waiting.extend(item)


class Settings:
    """The options of one application.

    `defaults` is the text of a TOML file with every option in a section, and a comment above each
    one. The type of a default is the type of the option; an option with a decimal default takes a
    whole number too. A number is above 0, unless `minimums` gives its least value, as in
    `{"requests.pause": 0}`.

    The file of the person is `config.toml` in the folder that the environment variable
    `folder_variable` names, else in the folder `app` of `$XDG_CONFIG_HOME` or `~/.config`.
    """

    def __init__(self, app, folder_variable, defaults, minimums=None):
        self._app = app
        self._folder_variable = folder_variable
        self._text = defaults
        self._defaults = {
            f"{section}.{key}": value
            for section, table in tomllib.loads(defaults).items()
            for key, value in table.items()
        }
        self._sections = list(dict.fromkeys(name.split(".")[0] for name in self._defaults))
        self._minimums = dict(minimums or {})
        self._lock = threading.Lock()
        # The values and their sources, or None before the first use.
        self._state = None

    def folder(self):
        """Return the folder of the files of the person. It may not exist."""
        named = os.environ.get(self._folder_variable)
        if named:
            return os.path.expanduser(named)
        base = os.environ.get("XDG_CONFIG_HOME") or os.path.join("~", ".config")
        return os.path.join(os.path.expanduser(base), self._app)

    def user_file(self):
        """Return the path of the file of the person. It may not exist."""
        return os.path.join(self.folder(), "config.toml")

    def names(self):
        """Return the names of the options, in the order of the defaults."""
        return list(self._defaults)

    def get(self, name):
        """Return the value of an option now, such as `get("requests.tries")`.

        An unknown name is a `KeyError`. A wrong file is a `SettingsError`.
        """
        return self._current()[0][name]

    def source(self, name):
        """Return the path of the file that sets the option, or "default"."""
        return self._current()[1][name]

    def configure(self, file=None):
        """Use this file in place of the file of the person, and read it now.

        With None, read the file of the person again. On an error nothing changes: a
        `FileNotFoundError` when the given file does not exist, a `SettingsError` when it is wrong.
        """
        with self._lock:
            self._state = self._load(file)

    def create(self):
        """Make the file of the person, with every option as a comment, and return its path.

        A folder that is missing is made with mode 700. A file that exists is a `FileExistsError`,
        and a file in the place of the folder is a `NotADirectoryError`.
        """
        path = self.user_file()
        _make_folder(os.path.dirname(path))
        text = re.sub(r"^(?=[\w-]+[ \t]*=)", "# ", self._text, flags=re.MULTILINE)
        with open(path, "x", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        return path

    def _current(self):
        with self._lock:
            if self._state is None:
                self._state = self._load(None)
            return self._state

    def _load(self, file):
        """Return the values and their sources, with the file or else the file of the person."""
        values, sources = dict(self._defaults), dict.fromkeys(self._defaults, "default")
        path = self.user_file() if file is None else os.path.expanduser(os.fspath(file))
        if file is None and self._out_of_reach(path):
            return values, sources
        try:
            found = self._options(_read(path))
        except FileNotFoundError:
            if file is None:
                return values, sources
            raise FileNotFoundError(f"the settings file {path} does not exist") from None
        except SettingsError as error:
            raise SettingsError(f"{path}: {error}") from None
        return values | found, sources | dict.fromkeys(found, path)

    def _out_of_reach(self, path):
        """True when the person named no folder and the usual one cannot be opened."""
        if os.environ.get(self._folder_variable):
            return False
        try:
            os.stat(path)
        except (NotADirectoryError, PermissionError):
            return True
        except OSError:
            pass  # `_read` gives the error
        return False

    def _options(self, data):
        """Return the options that the data sets, each one checked."""
        _refuse_secrets(data)
        found = {}
        for section, table in data.items():
            self._check_section(section, table)
            for key, value in table.items():
                name = f"{section}.{key}"
                self._check_option(name, value)
                found[name] = value
        return found

    def _check_section(self, section, table):
        if section in self._sections:
            if not isinstance(table, dict):
                raise SettingsError(f"{section} is a section: write [{section}]")
        elif isinstance(table, dict):
            hint = _hint(section, self._sections)
            raise SettingsError(f"there is no section {_shown(section)}{hint}")
        else:
            raise SettingsError(f"the option {_shown(section)} is not in a section")

    def _check_option(self, name, value):
        if name not in self._defaults:
            hint = _hint(name, self._defaults)
            raise SettingsError(f"there is no option {_shown(name)}{hint}")
        if not self._fits(name, value):
            raise SettingsError(
                f"{name} = {_shown(value)} is not valid: expected {self._expected(name)}"
            )

    def _fits(self, name, value):
        kind = type(self._defaults[name])
        if kind is bool:
            return isinstance(value, bool)
        if kind is str:
            return isinstance(value, str) and bool(value.strip())
        if isinstance(value, bool) or not isinstance(value, int if kind is int else int | float):
            return False
        if not _finite(value):
            return False
        return value >= self._minimums[name] if name in self._minimums else value > 0

    def _expected(self, name):
        kind = type(self._defaults[name])
        if kind in (bool, str):
            return _EXPECTED[kind]
        if name in self._minimums:
            return f"{_EXPECTED[kind]}, {self._minimums[name]} or more"
        return f"{_EXPECTED[kind]} above 0"


settings = Settings(
    "hub-client",
    "HUB_CLI_CONFIG_DIR",
    importlib.resources.files(__package__).joinpath("defaults.toml").read_text(encoding="utf-8"),
    minimums={"requests.pause": 0},
)
