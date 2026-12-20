"""The group `hub settings` and the way the command uses the options of the settings file.

The commands run in a process of their own, so each one reads the file at its first use as `hub`
does. A few checks run `cli.main()` in this process, with a file given to `settings.configure()`.
"""

import os
import pathlib
import re
import stat
import subprocess
import sys

import pytest

from hubclient import cli
from hubclient.http import HttpClient
from hubclient.settings import settings
from hubclient.transport import ConnectionTransport
from tests.support.fake_hub import TOKEN, FakeHub

pytestmark = pytest.mark.unit

ROOT = pathlib.Path(__file__).resolve().parents[2]
FAKE = "FAKE-VALUE-123"
READY = {"progress": 100, "ready": True, "message": "Server is ready"}
STEP = {"progress": 10, "message": "Server requested"}
OPTION_LINE = re.compile(r"^([a-z_]+\.[a-z_]+) = (\S+)\s+\((.+)\)$")
NAMES = [
    "requests.connect_timeout",
    "requests.answer_timeout",
    "requests.close_timeout",
    "requests.slowest_upload",
    "requests.tries",
    "requests.pause",
    "connection.keepalive_idle",
    "connection.keepalive_interval",
    "connection.keepalive_count",
    "server.start_interval",
    "server.start_limit",
    "server.poll",
    "server.stop_limit",
    "server.progress_limit",
]


@pytest.fixture(scope="module")
def hub_service():
    service = FakeHub(prefix="/prefix")
    service.start()
    try:
        yield service
    finally:
        service.stop()


@pytest.fixture
def fake_hub(hub_service):
    hub_service.reset()
    return hub_service


class Context:
    """One folder of settings and one home folder, and the command run in a process."""

    def __init__(self, tmp_path, hub):
        self.tmp = tmp_path
        self.folder = tmp_path / "ctx-config"
        self.home = tmp_path / "ctx-home"
        self.home.mkdir()
        self.hub = hub

    @property
    def file(self):
        return self.folder / "config.toml"

    def write(self, text):
        self.folder.mkdir(exist_ok=True)
        self.file.write_text(text, encoding="utf-8")
        return str(self.file)

    def run(self, *arguments, env=None, stdin=None, cwd=None, hub=False):
        """Run `hub`; `hub=True` gives it the fake hub as the server. Return the process."""
        base = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith("HUB_CLI_") and key != "XDG_CONFIG_HOME"
        }
        base.update(
            HOME=str(self.home),
            HUB_CLI_CONFIG_DIR=str(self.folder),
            PYTHONPATH=str(ROOT),
            PYTHONDONTWRITEBYTECODE="1",
        )
        if hub:
            base.update(
                HUB_CLI_URL=self.hub.server_url, HUB_CLI_TOKEN=TOKEN, HUB_CLI_INSECURE_TLS="1"
            )
        for key, value in (env or {}).items():
            if value is None:
                base.pop(key, None)
            else:
                base[key] = value
        return subprocess.run(
            [sys.executable, "-c", "import sys; from hubclient import cli; sys.exit(cli.main())"]
            + list(arguments),
            capture_output=True,
            input=stdin,
            text=True,
            env=base,
            cwd=cwd or ROOT,
            timeout=8,
        )


@pytest.fixture
def ctx(tmp_path, fake_hub):
    return Context(tmp_path, fake_hub)


def lines(text):
    return text.splitlines()


# --- hub settings ls ---


def test_ls_prints_one_line_for_each_option_with_its_value_and_its_source(ctx):
    done = ctx.run("settings", "ls")
    assert (done.returncode, done.stderr) == (0, "")
    found = [OPTION_LINE.match(line) for line in lines(done.stdout)]
    assert all(found), done.stdout
    assert [match.group(1) for match in found] == NAMES
    assert {match.group(3) for match in found} == {"default"}
    values = {match.group(1): match.group(2) for match in found}
    assert values["requests.tries"] == "4"
    assert values["requests.answer_timeout"] == "60.0"
    assert values["requests.slowest_upload"] == "16384"
    assert values["server.progress_limit"] == "600.0"


def test_ls_needs_no_remote_and_no_token(ctx):
    done = ctx.run("settings", "ls", env={"HUB_CLI_URL": None, "HUB_CLI_TOKEN": None})
    assert done.returncode == 0
    assert not (ctx.folder / "remotes.json").exists()


def test_ls_gives_the_path_of_the_file_as_the_source_of_a_value_it_sets(ctx):
    path = ctx.write("[requests]\ntries = 2\n[server]\npoll = 0.5\n")
    done = ctx.run("settings", "ls")
    assert (done.returncode, done.stderr) == (0, "")
    found = {
        m.group(1): (m.group(2), m.group(3)) for m in map(OPTION_LINE.match, lines(done.stdout))
    }
    assert found["requests.tries"] == ("2", path)
    assert found["server.poll"] == ("0.5", path)
    assert found["requests.pause"][1] == "default"


def test_ls_does_not_read_a_file_of_the_current_folder(ctx, tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    (work / "config.toml").write_text("[requests]\ntries = 2\n", encoding="utf-8")
    done = ctx.run("settings", "ls", cwd=work)
    assert "requests.tries = 4" in done.stdout


# --- hub settings new ---


def test_new_makes_the_file_prints_its_path_and_makes_the_folder_with_mode_700(ctx):
    done = ctx.run("settings", "new")
    assert (done.returncode, done.stderr) == (0, "")
    assert lines(done.stdout) == [str(ctx.file)]
    assert ctx.file.is_file()
    assert stat.S_IMODE(os.stat(ctx.folder).st_mode) == 0o700
    text = ctx.file.read_text(encoding="utf-8")
    assert re.search(r"^# tries = 4$", text, re.MULTILINE)
    assert re.search(r"^\[requests\]$", text, re.MULTILINE)


def test_new_needs_no_remote_and_no_token_and_leaves_the_registry_alone(ctx):
    done = ctx.run("settings", "new", env={"HUB_CLI_URL": None, "HUB_CLI_TOKEN": None})
    assert done.returncode == 0
    assert not (ctx.folder / "remotes.json").exists()


def test_the_file_that_new_makes_changes_no_value(ctx):
    ctx.run("settings", "new")
    done = ctx.run("settings", "ls")
    assert done.returncode == 0
    assert {OPTION_LINE.match(line).group(3) for line in lines(done.stdout)} == {"default"}


def test_new_with_a_file_there_says_so_in_one_line_gives_1_and_changes_nothing(ctx):
    path = ctx.write("# mine\n")
    done = ctx.run("settings", "new")
    assert done.returncode == 1
    assert done.stdout == ""
    assert len(lines(done.stderr)) == 1
    assert lines(done.stderr)[0].startswith("hub: ")
    assert path in done.stderr
    assert "Traceback" not in done.stderr
    assert ctx.file.read_text(encoding="utf-8") == "# mine\n"


def test_new_makes_the_file_in_the_folder_of_the_registry_when_it_holds_it(ctx):
    ctx.folder.mkdir()
    (ctx.folder / "remotes.json").write_text("{}", encoding="utf-8")
    done = ctx.run("settings", "new")
    assert done.returncode == 0
    assert (ctx.folder / "remotes.json").read_text(encoding="utf-8") == "{}"
    assert ctx.file.is_file()


def test_the_folder_is_xdg_config_home_hub_client_without_the_variable(ctx, tmp_path):
    xdg = tmp_path / "xdg"
    done = ctx.run("settings", "new", env={"HUB_CLI_CONFIG_DIR": None, "XDG_CONFIG_HOME": str(xdg)})
    assert lines(done.stdout) == [str(xdg / "hub-client" / "config.toml")]


def test_the_folder_is_dot_config_hub_client_of_the_home_without_both_variables(ctx):
    done = ctx.run("settings", "new", env={"HUB_CLI_CONFIG_DIR": None})
    assert lines(done.stdout) == [str(ctx.home / ".config" / "hub-client" / "config.toml")]


# --- a wrong file ---

WRONG = {
    "not toml": "[requests\ntries = = 3\n",
    "unknown option": "[requests]\ntrys = 3\n",
    "out of range": "[requests]\ntries = 0\n",
    "a secret": f'[requests]\ntoken = "{FAKE}"\n',
}


@pytest.mark.parametrize("kind", list(WRONG))
@pytest.mark.parametrize("command", [("server", "ls"), ("server", "rm"), ("settings", "ls")])
def test_a_wrong_file_is_one_line_with_the_file_and_exit_2(ctx, kind, command):
    path = ctx.write(WRONG[kind])
    done = ctx.run(*command, hub=True)
    assert done.returncode == 2, done.stderr
    assert done.stdout == ""
    assert len(lines(done.stderr)) == 1
    assert lines(done.stderr)[0].startswith("hub: ")
    assert path in done.stderr
    assert FAKE not in done.stderr
    assert "Traceback" not in done.stderr


def test_a_wrong_file_stops_a_server_new_before_any_request(ctx, fake_hub):
    ctx.write(WRONG["out of range"])
    done = ctx.run("server", "new", "gpu", "lab:1", hub=True)
    assert done.returncode == 2
    assert fake_hub.seen() == []


def test_a_wrong_file_stops_remote_new_and_stores_nothing(ctx, fake_hub):
    ctx.write(WRONG["out of range"])
    done = ctx.run(
        "remote", "new", "lab", fake_hub.server_url, "--insecure-tls", stdin=TOKEN + "\n"
    )
    assert done.returncode == 2
    assert lines(done.stderr)[0].startswith("hub: ")
    assert not (ctx.folder / "remotes.json").exists()


def test_a_wrong_file_does_not_stop_remote_ls_or_the_help(ctx):
    ctx.write(WRONG["out of range"])
    assert ctx.run("remote", "ls").returncode == 0
    for arguments in (("--help",), ("server", "--help"), ("settings", "--help")):
        done = ctx.run(*arguments)
        assert done.returncode == 0, arguments
        assert "usage: hub" in done.stdout


def test_a_wrong_file_is_found_by_new_as_a_file_that_is_there(ctx):
    ctx.write(WRONG["not toml"])
    done = ctx.run("settings", "new")
    assert done.returncode == 1
    assert lines(done.stderr)[0].startswith("hub: ")


# --- the options reach the command ---


def test_the_answer_timeout_of_the_file_ends_a_silent_hub(ctx, fake_hub):
    ctx.write("[requests]\nanswer_timeout = 0.2\ntries = 1\npause = 0\n")
    fake_hub.hold("model")
    done = ctx.run("server", "ls", hub=True)
    assert done.returncode == 1
    assert "did not answer" in done.stderr


def test_the_request_timeout_variable_wins_over_the_file(ctx, fake_hub):
    ctx.write("[requests]\nanswer_timeout = 100\ntries = 1\npause = 0\n")
    fake_hub.hold("model")
    done = ctx.run("server", "ls", env={"HUB_CLI_REQUEST_TIMEOUT": "0.2"}, hub=True)
    assert done.returncode == 1
    assert "did not answer" in done.stderr


def test_the_tries_of_the_file_decide_how_many_lost_calls_the_command_survives(ctx, fake_hub):
    ctx.write("[requests]\ntries = 2\npause = 0\n")
    fake_hub.drop(2)
    assert ctx.run("server", "ls", hub=True).returncode == 1
    fake_hub.drop(2)
    ctx.write("[requests]\ntries = 3\npause = 0\n")
    done = ctx.run("server", "ls", hub=True)
    assert (done.returncode, done.stdout) == (0, "server stopped\n")


def test_the_start_interval_and_limit_of_the_file_stop_the_tries_after_a_500(ctx, fake_hub):
    ctx.write("[server]\nstart_interval = 0.01\nstart_limit = 0.1\n[requests]\npause = 0\n")
    fake_hub.script("start", *[(500, {"message": "spawn failed"})] * 300)
    done = ctx.run("server", "new", "gpu", "lab:1", hub=True)
    assert done.returncode == 1
    assert lines(done.stderr) == ["hub: http 500: spawn failed"]
    assert 3 <= len(fake_hub.seen("POST")) <= 40


def test_the_retry_variables_win_over_the_start_options_of_the_file(ctx, fake_hub):
    ctx.write("[server]\nstart_interval = 100\nstart_limit = 1000\n")
    fake_hub.script("start", *[(500, {"message": "spawn failed"})] * 300)
    env = {"HUB_CLI_RETRY_INTERVAL": "0.01", "HUB_CLI_RETRY_LIMIT": "0.1"}
    done = ctx.run("server", "new", "gpu", "lab:1", env=env, hub=True)
    assert done.returncode == 1
    assert lines(done.stderr) == ["hub: http 500: spawn failed"]


def stuck_stop(fake_hub):
    fake_hub.set_server()
    fake_hub.script("stop", 202)
    fake_hub.stop_pending_reads(10**6)


def test_the_poll_and_the_stop_limit_of_the_file_end_a_stop_that_never_comes(ctx, fake_hub):
    ctx.write("[server]\npoll = 0.05\nstop_limit = 0.3\n[requests]\npause = 0\n")
    stuck_stop(fake_hub)
    done = ctx.run("server", "rm", hub=True)
    assert done.returncode == 1
    assert lines(done.stderr) == ["hub: the server did not stop in time"]
    assert 3 <= len(fake_hub.seen("GET")) <= 12


def test_the_retry_variables_win_over_the_poll_and_the_stop_limit_of_the_file(ctx, fake_hub):
    ctx.write("[server]\npoll = 100\nstop_limit = 1000\n")
    stuck_stop(fake_hub)
    env = {"HUB_CLI_RETRY_INTERVAL": "0.01", "HUB_CLI_RETRY_LIMIT": "0.1"}
    done = ctx.run("server", "rm", env=env, hub=True)
    assert done.returncode == 1
    assert lines(done.stderr) == ["hub: the server did not stop in time"]


def test_the_progress_limit_of_the_file_ends_a_start_that_never_finishes(ctx, fake_hub):
    ctx.write("[server]\nprogress_limit = 0.3\n")
    fake_hub.script("start", 202)
    fake_hub.progress(STEP, end="hold")
    done = ctx.run("server", "new", "gpu", "lab:1", hub=True)
    assert done.returncode == 1
    assert lines(done.stderr) == ["hub: the server did not start in time"]


# --- the connect timeout and the limit on silence, seen from inside ---


@pytest.fixture
def inside(monkeypatch, fake_hub, tmp_path):
    """`cli.main()` in this process against the fake hub, with the file given to `configure()`."""
    monkeypatch.setenv("HUB_CLI_URL", fake_hub.server_url)
    monkeypatch.setenv("HUB_CLI_TOKEN", TOKEN)
    monkeypatch.setenv("HUB_CLI_INSECURE_TLS", "1")
    for name in ("HUB_CLI_REQUEST_TIMEOUT", "HUB_CLI_RETRY_INTERVAL", "HUB_CLI_RETRY_LIMIT"):
        monkeypatch.delenv(name, raising=False)

    def run(text):
        path = tmp_path / "inside.toml"
        path.write_text(text, encoding="utf-8")
        settings.configure(str(path))
        return cli.main(["server", "ls"])

    return run


def test_the_transport_of_the_command_gets_the_connect_timeout_of_the_file(inside, monkeypatch):
    made = []

    class Spy(ConnectionTransport):
        def __init__(self, *arguments, **options):
            super().__init__(*arguments, **options)
            made.append(self)

    monkeypatch.setattr(cli, "ConnectionTransport", Spy)
    assert inside("[requests]\nconnect_timeout = 7\n") == 0
    timeout = made[0].timeout
    assert (settings.get("requests.connect_timeout") if timeout is None else timeout) == 7


@pytest.mark.parametrize(
    ("variable", "answer_timeout", "limits"),
    [
        (None, "5", {None, 5}),
        ("3", "5", {None, 5}),
        ("7.5", "5", {7.5}),
    ],
)
def test_a_longer_request_timeout_also_lengthens_the_limit_on_silence(
    inside, monkeypatch, variable, answer_timeout, limits
):
    made = []

    class Spy(HttpClient):
        def __init__(self, *arguments, **options):
            made.append(options.get("idle_limit"))
            super().__init__(*arguments, **options)

    monkeypatch.setattr(cli, "HttpClient", Spy)
    if variable is not None:
        monkeypatch.setenv("HUB_CLI_REQUEST_TIMEOUT", variable)
    assert inside(f"[requests]\nanswer_timeout = {answer_timeout}\n") == 0
    assert made[0] in limits


# --- --mask shows the home folder as ~ in every path that is printed ---

CONFIG = "~/.config/hub-client/config.toml"
IN_HOME = {"HUB_CLI_CONFIG_DIR": None}


def write_in_home(ctx, text, name="config.toml"):
    folder = ctx.home / ".config" / "hub-client"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_text(text, encoding="utf-8")
    return str(folder / name)


def sources(done):
    return {m.group(1): m.group(3) for m in map(OPTION_LINE.match, lines(done.stdout))}


def test_mask_shows_the_home_folder_as_a_tilde_in_the_source_of_settings_ls(ctx):
    write_in_home(ctx, "[requests]\ntries = 2\n")
    done = ctx.run("--mask", "settings", "ls", env=IN_HOME)
    assert (done.returncode, done.stderr) == (0, "")
    assert sources(done)["requests.tries"] == CONFIG
    assert str(ctx.home) not in done.stdout


def test_without_mask_settings_ls_gives_the_whole_path(ctx):
    path = write_in_home(ctx, "[requests]\ntries = 2\n")
    done = ctx.run("settings", "ls", env=IN_HOME)
    assert sources(done)["requests.tries"] == path


def test_mask_shows_the_home_folder_as_a_tilde_in_the_path_of_settings_new(ctx):
    done = ctx.run("--mask", "settings", "new", env=IN_HOME)
    assert (done.returncode, done.stderr) == (0, "")
    assert lines(done.stdout) == [CONFIG]


def test_without_mask_settings_new_gives_the_whole_path(ctx):
    done = ctx.run("settings", "new", env=IN_HOME)
    assert lines(done.stdout) == [str(ctx.home / ".config" / "hub-client" / "config.toml")]


def test_mask_keeps_the_spaces_of_a_path_under_the_home_folder(ctx):
    folder = ctx.home / "two  spaces"
    done = ctx.run("--mask", "settings", "new", env={"HUB_CLI_CONFIG_DIR": str(folder)})
    assert done.stdout == "~/two  spaces/config.toml\n"


def test_mask_shows_the_home_folder_as_a_tilde_when_settings_new_finds_the_file(ctx):
    write_in_home(ctx, "# mine\n")
    done = ctx.run("--mask", "settings", "new", env=IN_HOME)
    assert done.returncode == 1
    assert lines(done.stderr) == [f"hub: {CONFIG} exists; it was not changed"]


@pytest.mark.parametrize("command", [("settings", "ls"), ("server", "ls")])
def test_mask_shows_the_home_folder_as_a_tilde_in_the_error_of_a_wrong_settings_file(ctx, command):
    path = write_in_home(ctx, WRONG["out of range"])
    done = ctx.run("--mask", *command, env=IN_HOME, hub=True)
    assert done.returncode == 2
    assert len(lines(done.stderr)) == 1
    assert lines(done.stderr)[0].startswith(f"hub: {CONFIG}: ")
    assert str(ctx.home) not in done.stderr
    plain = ctx.run(*command, env=IN_HOME, hub=True)
    assert path in plain.stderr


@pytest.mark.parametrize("command", [("remote", "ls"), ("server", "ls")])
def test_mask_shows_the_home_folder_as_a_tilde_in_the_errors_of_remotes_json(ctx, command):
    path = write_in_home(ctx, "{}", "remotes.json")
    os.chmod(path, 0o644)
    done = ctx.run("--mask", *command, env=IN_HOME)
    assert done.returncode == 2
    assert len(lines(done.stderr)) == 1
    assert "~/.config/hub-client/remotes.json" in done.stderr
    assert str(ctx.home) not in done.stderr
    plain = ctx.run(*command, env=IN_HOME)
    assert path in plain.stderr


# --- settings new when a file is in the place of the folder ---


@pytest.mark.parametrize("below", [False, True], ids=["the folder", "a folder below"])
def test_new_when_a_file_is_in_the_place_of_the_folder_says_so_in_one_line_and_gives_1(
    ctx, tmp_path, below
):
    plain = tmp_path / "a-file"
    plain.write_text("mine\n", encoding="utf-8")
    folder = plain / "inside" if below else plain
    done = ctx.run("settings", "new", env={"HUB_CLI_CONFIG_DIR": str(folder)})
    assert done.returncode == 1
    assert done.stdout == ""
    assert len(lines(done.stderr)) == 1
    assert lines(done.stderr)[0].startswith("hub: ")
    assert str(plain) in done.stderr
    assert "not changed" not in done.stderr
    assert "Traceback" not in done.stderr
    assert plain.read_text(encoding="utf-8") == "mine\n"


# --- parts that were right and that no check held ---


def test_a_wrong_file_is_found_before_the_token_is_asked(ctx, fake_hub):
    path = ctx.write(WRONG["out of range"])
    done = ctx.run("server", "ls", env={"HUB_CLI_TOKEN": None}, stdin="", hub=True)
    assert done.returncode == 2
    assert path in done.stderr
    assert "token is required" not in done.stderr
    assert fake_hub.seen() == []


def test_a_wrong_file_is_found_by_remote_new_before_the_token_is_asked(ctx, fake_hub):
    path = ctx.write(WRONG["out of range"])
    done = ctx.run("remote", "new", "lab", fake_hub.server_url, "--insecure-tls", stdin="")
    assert done.returncode == 2
    assert path in done.stderr
    assert "token is required" not in done.stderr


def store_a_remote(ctx, fake_hub):
    done = ctx.run(
        "remote", "new", "lab", fake_hub.server_url, "--insecure-tls", stdin=TOKEN + "\n"
    )
    assert (done.returncode, done.stderr) == (0, "")


def test_remote_set_reads_the_waits_only_when_it_talks_to_the_hub(ctx, fake_hub):
    store_a_remote(ctx, fake_hub)
    path = ctx.write(WRONG["out of range"])
    for arguments in (("--image", "lab:2"), ("--default",), ("--socks", "127.0.0.1:1080")):
        done = ctx.run("remote", "set", "lab", *arguments)
        assert (done.returncode, done.stderr) == (0, ""), arguments
    done = ctx.run("remote", "set", "lab", "--url", fake_hub.server_url)
    assert done.returncode == 2
    assert path in done.stderr
    done = ctx.run("remote", "set", "lab", "--token", stdin="")
    assert done.returncode == 2
    assert path in done.stderr
    assert "token is required" not in done.stderr


def test_a_path_with_two_spaces_is_printed_whole(ctx, tmp_path):
    folder = tmp_path / "two  spaces"
    env = {"HUB_CLI_CONFIG_DIR": str(folder)}
    done = ctx.run("settings", "new", env=env)
    assert done.stdout == f"{folder}/config.toml\n"
    (folder / "config.toml").write_text("[requests]\ntries = 2\n", encoding="utf-8")
    done = ctx.run("settings", "ls", env=env)
    assert sources(done)["requests.tries"] == f"{folder}/config.toml"
