"""The class `hubclient.settings.Settings` with an app of the test, and the instance of the package.

The class is built once here and hub-terminal uses it for its own options. The way the modules use
each option is in `test_options.py`; the command is in `test_cli_settings.py`.
"""

import importlib.resources
import json
import os
import pathlib
import re
import stat
import subprocess
import sys
import threading
import tomllib
import zipfile

import pytest

from hubclient import settings as settings_module
from hubclient.settings import Settings, SettingsError, settings

pytestmark = pytest.mark.unit

ROOT = pathlib.Path(__file__).resolve().parents[2]

DEFAULTS = """\
# Settings of the test app.
#
# Each option is here with the value that the app uses when the option is not set.

[requests]

# Seconds to wait for an answer.
# A number above 0.
wait = 30.0

# How many times to try.
# A whole number, 1 or more.
tries = 3

# Seconds to wait between two tries.
# A number, 0 or more.
pause = 2.0

[files]

# The name of the folder of the pieces.
# A text that is not empty.
name = "pieces"

# Whether the pieces are kept.
keep = false
"""

# name, default, kind
OPTIONS = [
    ("requests.wait", 30.0, "number"),
    ("requests.tries", 3, "whole"),
    ("requests.pause", 2.0, "number"),
    ("files.name", "pieces", "text"),
    ("files.keep", False, "bool"),
]
MINIMUMS = {"requests.pause": 0}
APP = "demo-app"
VARIABLE = "DEMO_APP_DIR"
FAKE = "FAKE-VALUE-123"

# name: values accepted, values refused (in TOML)
RULES = {
    "requests.wait": (
        ["0.001", "5", "1e9"],
        ["0", "-1", "nan", "inf", "-inf", "true", '"5"', "[5]"],
    ),
    "requests.tries": (["1", "7"], ["0", "-1", "2.5", "true", '"5"', "nan", "[5]"]),
    "requests.pause": (["0", "0.0", "2.5"], ["-1", "-0.5", "nan", "-inf", "true", '"5"']),
    "files.name": (['"x"', '"a/b"'], ['""', "5", "true", "2.5", '["x"]']),
    "files.keep": (["true", "false"], ["1", "0", '"yes"', "2.5"]),
}


class Kit:
    """An app of the test with its own folders, away from the home folder of the person."""

    def __init__(self, tmp_path, monkeypatch):
        self.tmp = tmp_path
        self.monkeypatch = monkeypatch
        self.home = tmp_path / "home"
        self.xdg = tmp_path / "xdg"
        self.home.mkdir()
        self.xdg.mkdir()
        monkeypatch.setenv("HOME", str(self.home))
        monkeypatch.setenv("XDG_CONFIG_HOME", str(self.xdg))
        monkeypatch.delenv(VARIABLE, raising=False)
        self.settings = self.make()

    def make(self, app=APP, variable=VARIABLE, defaults=DEFAULTS, **options):
        return Settings(app, variable, defaults, **({"minimums": MINIMUMS} | options))

    def write(self, text, name="options.toml"):
        path = self.tmp / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="")
        return str(path)

    def use(self, text, name="options.toml"):
        path = self.write(text, name)
        self.settings.configure(path)
        return path

    def user_file(self):
        return self.xdg / APP / "config.toml"

    def write_user_file(self, text):
        path = self.user_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return str(path)

    def fails(self, text, *needles, name="options.toml"):
        """The file is refused with a one line SettingsError that names the file."""
        path = self.write(text, name)
        with pytest.raises(SettingsError) as caught:
            self.settings.configure(path)
        message = str(caught.value)
        assert path in message
        assert "\n" not in message.strip()
        for needle in needles:
            assert needle in message
        return path, message


@pytest.fixture
def kit(tmp_path, monkeypatch):
    return Kit(tmp_path, monkeypatch)


def option_file(name, value):
    section, key = name.split(".")
    return f"[{section}]\n{key} = {value}\n"


def run_python(code, env_changes=None, cwd=None, path=ROOT):
    env = {**os.environ, "PYTHONPATH": str(path), "PYTHONDONTWRITEBYTECODE": "1"}
    env.update(env_changes or {})
    return subprocess.run(
        [sys.executable, "-c", code],
        env=env,
        cwd=cwd or ROOT,
        capture_output=True,
        text=True,
        timeout=8,
    )


# --- the error is a ValueError ---


def test_a_settings_error_is_a_value_error():
    assert issubclass(SettingsError, ValueError)


# --- where the files are ---


def test_the_folder_is_the_variable_when_it_is_set(kit):
    kit.monkeypatch.setenv(VARIABLE, str(kit.tmp / "chosen"))
    assert os.fspath(kit.settings.folder()) == str(kit.tmp / "chosen")
    assert os.fspath(kit.settings.user_file()) == str(kit.tmp / "chosen" / "config.toml")


def test_the_home_sign_in_the_variable_is_the_home_folder(kit):
    kit.monkeypatch.setenv(VARIABLE, os.path.join("~", "mine"))
    assert os.fspath(kit.settings.folder()) == str(kit.home / "mine")


def test_without_the_variable_the_folder_is_in_xdg_config_home(kit):
    assert os.fspath(kit.settings.folder()) == str(kit.xdg / APP)
    assert os.fspath(kit.settings.user_file()) == str(kit.user_file())


def test_an_empty_variable_is_as_not_set(kit):
    kit.monkeypatch.setenv(VARIABLE, "")
    assert os.fspath(kit.settings.folder()) == str(kit.xdg / APP)


def test_without_xdg_config_home_the_folder_is_in_dot_config_of_the_home(kit):
    kit.monkeypatch.delenv("XDG_CONFIG_HOME")
    assert os.fspath(kit.settings.folder()) == str(kit.home / ".config" / APP)


def test_an_empty_xdg_config_home_is_as_not_set(kit):
    kit.monkeypatch.setenv("XDG_CONFIG_HOME", "")
    assert os.fspath(kit.settings.folder()) == str(kit.home / ".config" / APP)


def test_two_apps_have_two_folders_and_the_variable_of_one_is_not_the_other(kit):
    other = kit.make(app="other-app", variable="OTHER_APP_DIR")
    kit.monkeypatch.setenv(VARIABLE, str(kit.tmp / "chosen"))
    assert os.fspath(other.folder()) == str(kit.xdg / "other-app")


def test_the_folder_and_the_file_are_not_made_by_asking_for_them(kit):
    kit.settings.folder()
    kit.settings.user_file()
    assert os.listdir(kit.xdg) == []
    assert os.listdir(kit.home) == []


def test_a_config_toml_of_the_current_folder_is_never_read(kit):
    work = kit.tmp / "work"
    work.mkdir()
    (work / "config.toml").write_text("[requests]\ntries = 9\n", encoding="utf-8")
    kit.monkeypatch.chdir(work)
    kit.settings.configure(None)
    assert kit.settings.get("requests.tries") == 3
    assert kit.settings.source("requests.tries") == "default"


# --- reading ---


def test_with_no_file_every_value_is_the_default_and_its_source_is_default(kit):
    for name, default, _ in OPTIONS:
        assert kit.settings.get(name) == default
        assert kit.settings.source(name) == "default"


def test_the_types_of_the_values_are_those_of_the_defaults(kit):
    assert type(kit.settings.get("requests.wait")) is float
    assert type(kit.settings.get("requests.tries")) is int
    assert type(kit.settings.get("files.name")) is str
    assert type(kit.settings.get("files.keep")) is bool


def test_names_are_the_options_in_the_order_of_the_defaults(kit):
    assert list(kit.settings.names()) == [name for name, _, _ in OPTIONS]


def test_an_unknown_name_is_a_key_error(kit):
    for name in ("nothing", "requests.nothing", "nothing.tries", "", "requests"):
        for function in (kit.settings.get, kit.settings.source):
            with pytest.raises(KeyError):
                function(name)


def test_a_file_changes_only_what_it_has(kit):
    path = kit.use("[requests]\ntries = 5\n")
    assert kit.settings.get("requests.tries") == 5
    assert kit.settings.source("requests.tries") == path
    for name, default, _ in OPTIONS:
        if name != "requests.tries":
            assert kit.settings.get(name) == default
            assert kit.settings.source(name) == "default"


def test_a_whole_number_is_accepted_where_the_default_is_a_decimal(kit):
    kit.use("[requests]\nwait = 7\n")
    assert kit.settings.get("requests.wait") == 7


def test_an_empty_file_and_a_file_of_comments_change_nothing(kit):
    for text in ("", "\n\n", "# only a comment\n", "[requests]\n[files]\n"):
        kit.use(text)
        assert all(kit.settings.get(n) == d for n, d, _ in OPTIONS)
        assert all(kit.settings.source(n) == "default" for n, _, _ in OPTIONS)


def test_a_file_with_a_bom_and_a_text_value_with_accents_is_read(kit):
    path = kit.write("")
    pathlib.Path(path).write_bytes('\ufeff[files]\nname = "caf\u00e9"\n'.encode())
    kit.settings.configure(path)
    assert kit.settings.get("files.name") == "caf\u00e9"


def test_the_file_of_the_person_is_read_at_the_first_use_and_only_once(kit):
    fresh = kit.make()
    path = kit.write_user_file("[requests]\ntries = 2\n")
    assert fresh.get("requests.tries") == 2
    kit.write_user_file("[requests]\ntries = 6\n")
    assert fresh.get("requests.tries") == 2
    assert fresh.source("requests.tries") == path


def test_a_wrong_file_of_the_person_is_no_error_before_the_first_use(kit):
    kit.write_user_file("[requests\ntries = = 2\n")
    fresh = kit.make()
    with pytest.raises(SettingsError):
        fresh.get("requests.tries")


def test_configure_none_reads_the_file_of_the_person_again(kit):
    path = kit.write_user_file("[requests]\ntries = 2\n")
    kit.settings.configure(None)
    assert kit.settings.get("requests.tries") == 2
    kit.write_user_file("[requests]\ntries = 4\n")
    kit.settings.configure(None)
    assert kit.settings.get("requests.tries") == 4
    assert kit.settings.source("requests.tries") == path
    os.remove(path)
    kit.settings.configure(None)
    assert kit.settings.get("requests.tries") == 3


def test_configure_with_a_file_wins_over_the_file_of_the_person_until_none(kit):
    kit.write_user_file("[requests]\ntries = 2\n")
    kit.use("[requests]\ntries = 5\n")
    assert kit.settings.get("requests.tries") == 5
    kit.settings.configure(None)
    assert kit.settings.get("requests.tries") == 2


def test_the_files_are_not_merged(kit):
    kit.write_user_file("[requests]\ntries = 2\n")
    kit.use("[requests]\nwait = 9\n")
    assert kit.settings.get("requests.tries") == 3
    assert kit.settings.get("requests.wait") == 9


def test_a_file_given_to_configure_is_read_now_and_not_again(kit):
    path = kit.use("[requests]\ntries = 4\n")
    kit.write("[requests]\ntries = 6\n")
    assert kit.settings.get("requests.tries") == 4
    assert kit.settings.source("requests.tries") == path


def test_the_home_sign_in_a_path_given_to_configure_is_the_home_folder(kit):
    (kit.home / "mine.toml").write_text("[requests]\ntries = 4\n", encoding="utf-8")
    kit.settings.configure(os.path.join("~", "mine.toml"))
    assert kit.settings.get("requests.tries") == 4


def test_configure_gives_nothing_back(kit):
    assert kit.settings.configure(kit.write("")) is None
    assert kit.settings.configure(None) is None


def test_a_wrong_file_given_to_configure_leaves_the_settings_as_they_were(kit):
    good = kit.use("[requests]\ntries = 4\n")
    kit.fails("[requests]\ntries = 0\n", name="bad.toml")
    assert kit.settings.get("requests.tries") == 4
    assert kit.settings.source("requests.tries") == good


def test_a_wrong_file_of_the_person_found_by_configure_none_leaves_the_settings(kit):
    good = kit.use("[requests]\ntries = 4\n")
    kit.write_user_file("[requests]\ntries = 0\n")
    with pytest.raises(SettingsError):
        kit.settings.configure(None)
    assert kit.settings.get("requests.tries") == 4
    assert kit.settings.source("requests.tries") == good


def test_the_variable_that_names_a_folder_with_no_file_is_no_error(kit):
    folder = kit.tmp / "there"
    folder.mkdir()
    (folder / "remotes.json").write_text("{}", encoding="utf-8")
    kit.monkeypatch.setenv(VARIABLE, str(folder))
    kit.settings.configure(None)
    assert kit.settings.get("requests.tries") == 3
    assert kit.settings.source("requests.tries") == "default"


def test_the_variable_that_names_a_folder_that_does_not_exist_is_no_error(kit):
    kit.monkeypatch.setenv(VARIABLE, str(kit.tmp / "never-made"))
    kit.settings.configure(None)
    assert kit.settings.source("requests.tries") == "default"
    assert not (kit.tmp / "never-made").exists()


def test_the_variable_folder_gives_the_file_of_the_person(kit):
    folder = kit.tmp / "there"
    folder.mkdir()
    (folder / "config.toml").write_text("[requests]\ntries = 2\n", encoding="utf-8")
    kit.monkeypatch.setenv(VARIABLE, str(folder))
    kit.settings.configure(None)
    assert kit.settings.get("requests.tries") == 2
    assert kit.settings.source("requests.tries") == str(folder / "config.toml")


def test_a_file_in_the_place_of_the_folder_is_no_file_when_the_person_named_nothing(kit):
    kit.monkeypatch.setenv("XDG_CONFIG_HOME", kit.write("x", "plain"))
    kit.settings.configure(None)
    assert kit.settings.source("requests.tries") == "default"


def test_a_file_in_the_place_of_the_folder_is_an_error_when_the_variable_names_it(kit):
    plain = kit.write("x", "plain")
    kit.monkeypatch.setenv(VARIABLE, plain)
    with pytest.raises(SettingsError) as caught:
        kit.settings.configure(None)
    assert plain in str(caught.value)


@pytest.mark.skipif(os.geteuid() == 0, reason="root opens every folder")
def test_a_folder_that_cannot_be_opened_is_no_file_when_the_person_named_nothing(kit):
    os.chmod(kit.xdg, 0)
    try:
        kit.settings.configure(None)
        assert kit.settings.source("requests.tries") == "default"
    finally:
        os.chmod(kit.xdg, 0o755)


@pytest.mark.skipif(os.geteuid() == 0, reason="root opens every folder")
def test_a_folder_that_cannot_be_opened_is_an_error_when_the_variable_names_it(kit):
    locked = kit.tmp / "locked"
    (locked / "inside").mkdir(parents=True)
    kit.monkeypatch.setenv(VARIABLE, str(locked / "inside"))
    os.chmod(locked, 0)
    try:
        with pytest.raises(SettingsError) as caught:
            kit.settings.configure(None)
        assert str(locked) in str(caught.value)
        assert "\n" not in str(caught.value).strip()
    finally:
        os.chmod(locked, 0o755)


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads every file")
def test_a_file_that_is_there_and_cannot_be_read_is_an_error_with_its_path(kit):
    path = kit.write_user_file("[requests]\ntries = 2\n")
    os.chmod(path, 0)
    with pytest.raises(SettingsError) as caught:
        kit.settings.configure(None)
    assert path in str(caught.value)
    os.chmod(path, 0o644)


def test_the_settings_of_two_instances_do_not_meet(kit):
    other = kit.make(app="other-app", variable="OTHER_APP_DIR")
    kit.use("[requests]\ntries = 5\n")
    assert other.get("requests.tries") == 3
    assert kit.settings.get("requests.tries") == 5


# --- a file of the person that is not a regular file ---


def one_line_error(error, path):
    message = str(error)
    assert path in message
    assert "\n" not in message.strip()


def configure_without_hanging(function, fifo):
    """Run `function` in a thread. A read that waits for a writer is freed and reported."""
    outcome = []

    def run():
        try:
            function()
        except BaseException as error:
            outcome.append(error)
        else:
            outcome.append(None)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(2)
    hung = thread.is_alive()
    if hung:
        # Open the other end, so that the thread ends.
        fd = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
        os.close(fd)
        thread.join(2)
    assert not hung, "the read of a fifo waits for a writer"
    return outcome[0]


def test_a_fifo_given_to_configure_is_a_one_line_error_and_does_not_hang(kit):
    fifo = str(kit.tmp / "fifo.toml")
    os.mkfifo(fifo)
    error = configure_without_hanging(lambda: kit.settings.configure(fifo), fifo)
    assert isinstance(error, SettingsError), error
    one_line_error(error, fifo)


def test_a_fifo_as_the_file_of_the_person_is_a_one_line_error_and_does_not_hang(kit):
    fifo = str(kit.user_file())
    kit.user_file().parent.mkdir(parents=True)
    os.mkfifo(fifo)
    error = configure_without_hanging(lambda: kit.settings.get("requests.tries"), fifo)
    assert isinstance(error, SettingsError), error
    one_line_error(error, fifo)


@pytest.mark.skipif(not os.path.exists("/dev/null"), reason="the system has no /dev/null")
def test_a_device_is_a_one_line_error(kit):
    with pytest.raises(SettingsError) as caught:
        kit.settings.configure("/dev/null")
    one_line_error(caught.value, "/dev/null")


def test_a_folder_is_a_one_line_error(kit):
    folder = kit.tmp / "a-folder.toml"
    folder.mkdir()
    with pytest.raises(SettingsError) as caught:
        kit.settings.configure(str(folder))
    one_line_error(caught.value, str(folder))


def test_a_folder_as_the_file_of_the_person_is_a_one_line_error(kit):
    kit.user_file().mkdir(parents=True)
    with pytest.raises(SettingsError) as caught:
        kit.settings.configure(None)
    one_line_error(caught.value, str(kit.user_file()))


def test_a_symbolic_link_to_a_regular_file_is_read(kit):
    real = kit.write("[requests]\ntries = 5\n", "real.toml")
    link = kit.tmp / "link.toml"
    link.symlink_to(real)
    kit.settings.configure(str(link))
    assert kit.settings.get("requests.tries") == 5
    assert kit.settings.source("requests.tries") == str(link)


def test_a_symbolic_link_as_the_file_of_the_person_is_read(kit):
    real = kit.write("[requests]\ntries = 6\n", "real.toml")
    kit.user_file().parent.mkdir(parents=True)
    kit.user_file().symlink_to(real)
    kit.settings.configure(None)
    assert kit.settings.get("requests.tries") == 6


def test_a_symbolic_link_to_a_fifo_is_a_one_line_error_and_does_not_hang(kit):
    fifo = str(kit.tmp / "fifo.toml")
    os.mkfifo(fifo)
    link = kit.tmp / "link.toml"
    link.symlink_to(fifo)
    error = configure_without_hanging(lambda: kit.settings.configure(str(link)), fifo)
    assert isinstance(error, SettingsError), error


# --- the first read by several threads ---


def test_the_first_read_by_several_threads_happens_once_and_none_sees_half_a_state(
    kit, monkeypatch
):
    fresh = kit.make()
    path = kit.write_user_file('[requests]\ntries = 2\n[files]\nname = "x"\n')
    reads = []
    real = settings_module._read

    def slow(file):
        reads.append(file)
        threading.Event().wait(0.2)
        return real(file)

    monkeypatch.setattr(settings_module, "_read", slow)
    start = threading.Barrier(6)
    seen = []

    def ask():
        start.wait()
        seen.append(
            (
                fresh.get("requests.tries"),
                fresh.source("requests.tries"),
                fresh.get("files.name"),
                fresh.source("files.name"),
            )
        )

    threads = [threading.Thread(target=ask) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(5)
    assert not any(thread.is_alive() for thread in threads)
    assert len(reads) == 1
    assert seen == [(2, path, "x", path)] * 6


# --- what a value must be ---


@pytest.mark.parametrize("name", list(RULES))
def test_the_values_that_an_option_accepts_are_taken(kit, name):
    for value in RULES[name][0]:
        kit.use(option_file(name, value))
        assert kit.settings.get(name) == tomllib.loads(f"x = {value}")["x"]
        assert kit.settings.source(name) != "default"


@pytest.mark.parametrize("name", list(RULES))
def test_the_values_that_an_option_refuses_are_an_error_with_the_file_and_the_name(kit, name):
    for value in RULES[name][1]:
        kit.fails(option_file(name, value), name)


def test_the_value_of_a_refused_option_is_not_a_secret_but_a_long_one_is_cut(kit):
    _, message = kit.fails("[files]\nname = " + "9" * 3000 + "\n", "files.name")
    assert len(message) < 600


def test_a_bool_is_not_a_number(kit):
    kit.fails("[requests]\nwait = true\n", "requests.wait")
    kit.fails("[requests]\ntries = false\n", "requests.tries")


def test_a_decimal_is_not_accepted_where_the_default_is_whole(kit):
    kit.fails("[requests]\ntries = 2.5\n", "requests.tries")


def test_not_a_number_and_infinite_are_refused(kit):
    for value in ("nan", "inf", "-inf", "+inf"):
        kit.fails(f"[requests]\nwait = {value}\n", "requests.wait")
        kit.fails(f"[requests]\npause = {value}\n", "requests.pause")


def test_the_minimum_table_gives_0_for_the_pause_and_above_0_for_the_others(kit):
    kit.use("[requests]\npause = 0\n")
    assert kit.settings.get("requests.pause") == 0
    kit.fails("[requests]\nwait = 0\n", "requests.wait")
    kit.fails("[requests]\ntries = 0\n", "requests.tries")


def test_without_a_minimum_table_every_number_is_above_0(kit):
    plain = Settings(APP, VARIABLE, DEFAULTS)
    with pytest.raises(SettingsError):
        plain.configure(kit.write("[requests]\npause = 0\n"))


def test_a_number_too_long_and_brackets_too_deep_are_one_line_errors(kit):
    kit.fails("[requests]\ntries = " + "9" * 5000 + "\n")
    kit.fails("a = " + "[" * 100000 + "\n")
    kit.fails("[files]\nname = 0x" + "f" * 9000 + "\n")


def test_a_file_that_is_not_toml_is_one_line_with_the_file(kit):
    _, message = kit.fails("[requests]\ntries = 3\n[requests\n")
    assert "TOML" in message


def test_a_file_that_is_not_utf_8_is_one_line_with_the_file(kit):
    path = kit.write("")
    pathlib.Path(path).write_bytes(b"\xff\xfe\x00\x00 not toml")
    with pytest.raises(SettingsError) as caught:
        kit.settings.configure(path)
    assert path in str(caught.value)
    assert "\n" not in str(caught.value).strip()


def test_an_unknown_option_names_the_nearest_option(kit):
    kit.fails("[requests]\ntrys = 3\n", "requests.trys", "requests.tries")


def test_an_unknown_option_with_no_near_name_is_an_error(kit):
    kit.fails("[requests]\nqqqqqqqqqq = 3\n", "requests.qqqqqqqqqq")


def test_an_unknown_section_names_the_nearest_section(kit):
    kit.fails("[request]\ntries = 3\n", "request", "requests")


def test_a_section_that_is_a_value_is_an_error(kit):
    kit.fails("requests = 3\n", "requests")


def test_an_option_out_of_its_section_is_an_error(kit):
    kit.fails("tries = 3\n", "tries")
    kit.fails('[files]\n[requests]\nname = "x"\n', "name")


def test_an_option_of_another_section_is_an_error(kit):
    kit.fails("[files]\ntries = 3\n", "files.tries")


# --- a token never goes in the file ---


@pytest.mark.parametrize(
    ("text", "key"),
    [
        (f'token = "{FAKE}"\n', "token"),
        (f'[requests]\ntoken = "{FAKE}"\n', "token"),
        (f'[requests]\naccess_token = "{FAKE}"\n', "access_token"),
        (f'[files]\nPassword = "{FAKE}"\n', "Password"),
        (f'client_secret = "{FAKE}"\n', "client_secret"),
        (f'[a.b.c]\ntoken = "{FAKE}"\n', "token"),
        (f'x = {{ deep = {{ my_token = "{FAKE}" }} }}\n', "my_token"),
        (f'[[services]]\nname = "a"\nsecret = "{FAKE}"\n', "secret"),
        ("token = 123456789\n", "token"),
    ],
)
def test_a_key_that_looks_like_a_secret_is_refused_and_its_value_is_not_shown(kit, text, key):
    _, message = kit.fails(text, key)
    assert FAKE not in message
    assert "123456789" not in message


def test_a_refused_secret_gives_nothing_of_the_file(kit):
    good = kit.use("[requests]\ntries = 4\n")
    kit.fails(f'[requests]\ntries = 2\n[files]\ntoken = "{FAKE}"\n', name="secret.toml")
    assert kit.settings.get("requests.tries") == 4
    assert kit.settings.source("requests.tries") == good


# --- create ---


def test_create_makes_the_file_of_the_person_and_gives_its_path(kit):
    path = kit.settings.create()
    assert os.fspath(path) == str(kit.user_file())
    assert kit.user_file().is_file()


def test_create_makes_the_folder_with_mode_700(kit):
    kit.settings.create()
    assert stat.S_IMODE(os.stat(kit.user_file().parent).st_mode) == 0o700


def test_create_makes_the_folder_of_the_variable_with_mode_700(kit):
    folder = kit.tmp / "a" / "b"
    kit.monkeypatch.setenv(VARIABLE, str(folder))
    assert os.fspath(kit.settings.create()) == str(folder / "config.toml")
    assert stat.S_IMODE(os.stat(folder).st_mode) == 0o700


def test_create_has_every_option_once_as_a_comment_and_keeps_the_explanations(kit):
    kit.settings.create()
    text = kit.user_file().read_text(encoding="utf-8")
    lines = text.splitlines()
    for section in ("requests", "files"):
        assert f"[{section}]" in lines
    for name, _, _ in OPTIONS:
        key = name.split(".")[1]
        found = [line for line in lines if re.match(rf"^#\s*{key}\s*=\s*\S", line)]
        assert len(found) == 1, name
        assert not [line for line in lines if re.match(rf"^{key}\s*=", line)]
    explaining = [
        line
        for line in DEFAULTS.splitlines()
        if line.startswith("#") and not re.match(r"^#\s*\w+\s*=", line)
    ]
    assert explaining
    assert all(line in lines for line in explaining)


def test_the_file_made_changes_nothing_as_it_is(kit):
    kit.settings.create()
    data = tomllib.loads(kit.user_file().read_text(encoding="utf-8"))
    assert all(table == {} for table in data.values())
    kit.settings.configure(None)
    for name, default, _ in OPTIONS:
        assert kit.settings.get(name) == default
        assert kit.settings.source(name) == "default"


@pytest.mark.parametrize("name", [name for name, _, _ in OPTIONS])
def test_each_option_works_when_its_comment_mark_is_taken_away(kit, name):
    kit.settings.create()
    key = name.split(".")[1]
    text = kit.user_file().read_text(encoding="utf-8")
    changed, count = re.subn(rf"^#[ \t]?({key}[ \t]*=)", r"\1", text, count=1, flags=re.MULTILINE)
    assert count == 1
    path = kit.write(changed, "uncommented.toml")
    kit.settings.configure(path)
    assert kit.settings.get(name) == dict((n, d) for n, d, _ in OPTIONS)[name]
    assert kit.settings.source(name) == path


def test_a_file_that_exists_is_never_changed(kit):
    path = kit.write_user_file("# mine\n")
    with pytest.raises(FileExistsError):
        kit.settings.create()
    assert pathlib.Path(path).read_text(encoding="utf-8") == "# mine\n"


def test_create_twice_keeps_the_first_file(kit):
    kit.settings.create()
    before = kit.user_file().read_bytes()
    with pytest.raises(FileExistsError):
        kit.settings.create()
    assert kit.user_file().read_bytes() == before


def test_create_writes_nothing_in_the_home_folder(kit):
    kit.settings.create()
    assert os.listdir(kit.home) == []


# --- the instance of the package ---

PACKAGE_OPTIONS = [
    ("requests.connect_timeout", 15.0),
    ("requests.answer_timeout", 60.0),
    ("requests.close_timeout", 1.0),
    ("requests.slowest_upload", 16384),
    ("requests.tries", 4),
    ("requests.pause", 2.0),
    ("connection.keepalive_idle", 60),
    ("connection.keepalive_interval", 15),
    ("connection.keepalive_count", 4),
    ("server.start_interval", 15.0),
    ("server.start_limit", 150.0),
    ("server.poll", 2.0),
    ("server.stop_limit", 300.0),
    ("server.progress_limit", 600.0),
]


def package_text():
    return importlib.resources.files("hubclient").joinpath("defaults.toml").read_text("utf-8")


def test_the_defaults_file_is_found_through_the_loader_of_the_package():
    resource = importlib.resources.files("hubclient").joinpath("defaults.toml")
    assert resource.is_file()


def test_the_package_has_the_options_of_the_table_with_the_values_of_today():
    assert set(settings.names()) == {name for name, _ in PACKAGE_OPTIONS}
    for name, default in PACKAGE_OPTIONS:
        assert settings.get(name) == default
        assert type(settings.get(name)) is type(default)
        assert settings.source(name) == "default"


def test_the_names_are_in_the_order_of_the_defaults_file():
    data = tomllib.loads(package_text())
    wanted = [f"{section}.{key}" for section, table in data.items() for key in table]
    assert list(settings.names()) == wanted


def test_the_defaults_file_has_only_options_in_sections_and_none_with_a_secret_name():
    data = tomllib.loads(package_text())
    assert all(isinstance(table, dict) for table in data.values())
    assert not [key for table in data.values() for key in table if "token" in key]


def test_each_option_has_a_comment_with_its_unit_and_its_range():
    lines = package_text().splitlines()
    found = 0
    for number, line in enumerate(lines):
        match = re.match(r"^(\w+)\s*=", line)
        if not match:
            continue
        found += 1
        block = []
        index = number - 1
        while index >= 0 and lines[index].startswith("#"):
            block.append(lines[index])
            index -= 1
        text = " ".join(block).lower()
        assert block, f"no comment above {match.group(1)}"
        assert re.search(r"second|byte|whole number", text), match.group(1)
        assert re.search(r"above \d|\d+ or more", text), match.group(1)
    assert found == len(PACKAGE_OPTIONS)


def test_the_pause_may_be_0_and_every_other_number_is_above_0(tmp_path):
    path = tmp_path / "pause.toml"
    path.write_text("[requests]\npause = 0\n", encoding="utf-8")
    settings.configure(str(path))
    assert settings.get("requests.pause") == 0
    for name, _ in PACKAGE_OPTIONS:
        section, key = name.split(".")
        for value in ("0", "-1", "nan"):
            if name == "requests.pause" and value == "0":
                continue
            path.write_text(f"[{section}]\n{key} = {value}\n", encoding="utf-8")
            with pytest.raises(SettingsError) as caught:
                settings.configure(str(path))
            assert name in str(caught.value)


def test_the_whole_options_refuse_a_decimal_and_the_decimal_options_take_a_whole_number(tmp_path):
    path = tmp_path / "kinds.toml"
    for name in ("requests.tries", "requests.slowest_upload", "connection.keepalive_idle"):
        section, key = name.split(".")
        path.write_text(f"[{section}]\n{key} = 2.5\n", encoding="utf-8")
        with pytest.raises(SettingsError):
            settings.configure(str(path))
    path.write_text("[server]\npoll = 3\n", encoding="utf-8")
    settings.configure(str(path))
    assert settings.get("server.poll") == 3


def test_the_instance_takes_its_folder_from_hub_cli_config_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("HUB_CLI_CONFIG_DIR", str(tmp_path / "chosen"))
    assert os.fspath(settings.folder()) == str(tmp_path / "chosen")
    assert os.fspath(settings.user_file()) == str(tmp_path / "chosen" / "config.toml")


def test_the_instance_without_the_variable_uses_the_folder_hub_client(tmp_path, monkeypatch):
    monkeypatch.delenv("HUB_CLI_CONFIG_DIR")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    assert os.fspath(settings.folder()) == str(tmp_path / "xdg" / "hub-client")
    monkeypatch.delenv("XDG_CONFIG_HOME")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    assert os.fspath(settings.folder()) == str(tmp_path / "home" / ".config" / "hub-client")


def test_the_instance_reads_the_file_of_the_folder_of_the_registry(tmp_path, monkeypatch):
    folder = tmp_path / "chosen"
    folder.mkdir()
    (folder / "remotes.json").write_text(json.dumps({"version": 1}), encoding="utf-8")
    (folder / "config.toml").write_text("[requests]\ntries = 2\n", encoding="utf-8")
    monkeypatch.setenv("HUB_CLI_CONFIG_DIR", str(folder))
    settings.configure(None)
    assert settings.get("requests.tries") == 2
    assert settings.source("requests.tries") == str(folder / "config.toml")


# --- import, first use and the zip ---


def test_importing_the_package_modules_reads_no_file_even_when_it_is_wrong(tmp_path):
    folder = tmp_path / "config"
    folder.mkdir()
    (folder / "config.toml").write_text("[requests\ntries = = 3\n", encoding="utf-8")
    code = "import hubclient.cli, hubclient.contents, hubclient.settings"
    result = run_python(code, {"HUB_CLI_CONFIG_DIR": str(folder)})
    assert (result.returncode, result.stderr) == (0, "")


def test_the_wrong_file_is_an_error_at_the_first_get(tmp_path):
    folder = tmp_path / "config"
    folder.mkdir()
    (folder / "config.toml").write_text("[requests]\ntries = 0\n", encoding="utf-8")
    code = (
        "from hubclient.settings import settings, SettingsError\n"
        "try:\n"
        "    settings.get('requests.tries')\n"
        "except SettingsError as error:\n"
        "    print('SettingsError', error)\n"
    )
    result = run_python(code, {"HUB_CLI_CONFIG_DIR": str(folder)})
    assert result.returncode == 0, result.stderr
    assert "SettingsError" in result.stdout
    assert str(folder / "config.toml") in result.stdout


def test_the_file_is_read_at_the_first_get_and_only_once(tmp_path):
    folder = tmp_path / "config"
    folder.mkdir()
    code = (
        "import os\n"
        "from hubclient.settings import settings\n"
        "path = os.path.join(os.environ['HUB_CLI_CONFIG_DIR'], 'config.toml')\n"
        "open(path, 'w').write('[requests]\\ntries = 7\\n')\n"
        "first = settings.get('requests.tries')\n"
        "open(path, 'w').write('[requests]\\ntries = 9\\n')\n"
        "print(first, settings.get('requests.tries'), settings.source('requests.tries') == path)\n"
    )
    result = run_python(code, {"HUB_CLI_CONFIG_DIR": str(folder)})
    assert result.returncode == 0, result.stderr
    assert result.stdout.split() == ["7", "7", "True"]


def test_settings_imports_no_other_module_of_the_package():
    code = (
        "import sys\n"
        "import hubclient.settings\n"
        "others = [n for n in sys.modules if n.startswith('hubclient.')]\n"
        "print(sorted(others))\n"
    )
    result = run_python(code)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "['hubclient.settings']"


def test_the_package_works_from_a_zip(tmp_path):
    archive = tmp_path / "hubclient.zip"
    with zipfile.ZipFile(archive, "w") as handle:
        for file in (ROOT / "hubclient").iterdir():
            if file.is_file() and file.suffix in (".py", ".toml"):
                handle.write(file, f"hubclient/{file.name}")
    made = tmp_path / "made"
    code = (
        "import hubclient.settings as s\n"
        "print('.zip' in s.__file__, s.settings.get('requests.tries'))\n"
        "s.settings.create()\n"
    )
    result = run_python(code, {"HUB_CLI_CONFIG_DIR": str(made)}, cwd=tmp_path, path=archive)
    assert (result.stdout.strip(), result.stderr) == ("True 4", "")
    assert re.search(r"^# tries = 4$", (made / "config.toml").read_text("utf-8"), re.MULTILINE)
