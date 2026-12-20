import io
import json
import os
import pathlib
import re
import subprocess
import sys

import pytest

from hubclient import cli
from tests.support.fake_hub import ALREADY_RUNNING, LIMITED_TOKEN, NOT_RUNNING, TOKEN, FakeHub

pytestmark = pytest.mark.unit

ROOT = pathlib.Path(__file__).resolve().parents[2]


def _run(*arguments, environment=None, stdin=None):
    """Run the command in a process. The default environment is the clean one of the fixture."""
    path = os.pathsep.join(filter(None, [str(ROOT), os.environ.get("PYTHONPATH", "")]))
    env = {**(os.environ if environment is None else environment), "PYTHONPATH": path}
    return subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; from hubclient import cli; sys.exit(cli.main())",
        ]
        + list(arguments),
        capture_output=True,
        input=stdin,
        text=True,
        env=env,
        cwd=ROOT,
        timeout=8,
    )


def _main(arguments):
    """Run cli.main(); return its exit status (a SystemExit code or the return value)."""
    try:
        status = cli.main(arguments)
    except SystemExit as exit_:
        status = exit_.code
    return 0 if status is None else status


def test_help_exits_zero_and_names_the_command(capsys):
    assert _main(["--help"]) == 0
    assert "hub" in capsys.readouterr().out


def test_no_arguments_exits_with_an_error_and_usage_on_stderr(capsys):
    assert _main([]) != 0
    captured = capsys.readouterr()
    assert "usage: hub" in captured.err
    assert captured.out == ""


def test_unknown_option_is_an_error(capsys):
    assert _main(["--no-such-option"]) == 2


def test_hub_help_as_a_process():
    done = _run("--help")

    assert done.returncode == 0
    assert "usage: hub" in done.stdout


def test_hub_without_arguments_as_a_process():
    done = _run()

    assert done.returncode != 0
    assert "usage: hub" in done.stderr
    assert done.stdout == ""


# --- the server group, against the fake hub ---
#
# Environment pinned by these tests (hubterm conventions, plus two knobs for short waits):
#   HUB_CLI_URL, HUB_CLI_TOKEN, HUB_CLI_SOCKS_HOST, HUB_CLI_SOCKS_PORT,
#   HUB_CLI_INSECURE_TLS=1, HUB_CLI_IMAGE, HUB_CLI_REMOTE, HUB_CLI_CONFIG_DIR,
#   HUB_CLI_RETRY_INTERVAL (seconds: no-answer pause, 500 retry interval, rm poll interval),
#   HUB_CLI_RETRY_LIMIT (seconds: the 500 retry limit and the rm poll limit),
#   HUB_CLI_REQUEST_TIMEOUT (seconds: the deadline of each hub request).

VARIABLES = [
    "HUB_CLI_URL",
    "HUB_CLI_TOKEN",
    "HUB_CLI_SOCKS_HOST",
    "HUB_CLI_SOCKS_PORT",
    "HUB_CLI_INSECURE_TLS",
    "HUB_CLI_IMAGE",
    "HUB_CLI_REMOTE",
    "HUB_CLI_CONFIG_DIR",
    "HUB_CLI_RETRY_INTERVAL",
    "HUB_CLI_RETRY_LIMIT",
    "HUB_CLI_REQUEST_TIMEOUT",
    "XDG_CONFIG_HOME",
    "SSL_CERT_FILE",
]
# The names of the first version of the command. They are not read any more.
OLD_VARIABLES = [
    "JUPYTER_BASE_URL",
    "JUPYTER_TOKEN",
    "JUPYTER_SOCKS_HOST",
    "JUPYTER_SOCKS_PORT",
    "JUPYTER_INSECURE_TLS",
    "HUB_IMAGE",
    "HUB_REQUEST_TIMEOUT",
    "HUB_RETRY_INTERVAL",
    "HUB_RETRY_LIMIT",
]
# Built at run time: no address is written in a file.
IP = ".".join(["10", "1", "2", "3"])
HEX = "ab12cd34" * 4
READY = {"progress": 100, "ready": True, "message": "Server is ready"}
STEPS = [
    {"progress": 10, "message": "Server requested"},
    {"progress": 40, "message": "Pulling image"},
]
PROGRESS_LINE = re.compile(r"^\d+:\d{2} \d+% (.+)$")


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


@pytest.fixture(autouse=True)
def clean_env(monkeypatch, tmp_path):
    """No test reads or writes the real config folder or the real HOME."""
    for name in VARIABLES + OLD_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HUB_CLI_CONFIG_DIR", str(tmp_path / "config"))


@pytest.fixture
def env(monkeypatch, fake_hub):
    """The environment of a working command; the tests change single values."""
    monkeypatch.setenv("HUB_CLI_URL", fake_hub.server_url)
    monkeypatch.setenv("HUB_CLI_TOKEN", TOKEN)
    monkeypatch.setenv("HUB_CLI_INSECURE_TLS", "1")
    monkeypatch.setenv("HUB_CLI_RETRY_INTERVAL", "0.01")
    monkeypatch.setenv("HUB_CLI_RETRY_LIMIT", "0.5")
    return monkeypatch


@pytest.fixture
def hub(env, capsys):
    """Run `hub` in this process: hub("server", "ls") -> (status, stdout, stderr)."""

    def run(*arguments, stdin=None):
        if stdin is not None:
            env.setattr(sys, "stdin", io.StringIO(stdin))
        status = _main(list(arguments))
        captured = capsys.readouterr()
        return status, captured.out, captured.err

    return run


def lines(text):
    return text.splitlines()


def methods(fake_hub):
    return [r.method for r in fake_hub.seen()]


# --- the grammar ---


def test_a_group_without_a_verb_is_a_usage_error(hub):
    status, out, err = hub("server")

    assert status == 2
    assert out == ""
    assert "usage" in err


def test_an_unknown_group_is_a_usage_error(hub):
    assert hub("nothing", "ls")[0] == 2


def test_an_unknown_verb_is_a_usage_error(hub):
    assert hub("server", "start")[0] == 2


def test_help_names_the_group_and_the_mask(capsys):
    assert _main(["--help"]) == 0
    out = capsys.readouterr().out
    assert "server" in out
    assert "--mask" in out


def test_server_help_names_the_verbs(capsys):
    assert _main(["server", "--help"]) == 0
    out = capsys.readouterr().out
    for verb in ["ls", "get", "new", "set", "rm"]:
        assert verb in out


def test_mask_goes_before_the_group(hub):
    assert hub("server", "--mask", "ls")[0] == 2


def test_new_needs_a_profile(hub):
    assert hub("server", "new")[0] == 2


def test_the_token_is_not_an_option(hub):
    assert hub("--token", TOKEN, "server", "ls")[0] == 2
    assert hub("server", "ls", "--token", TOKEN)[0] == 2


# --- configuration and token ---


def test_missing_base_url_and_no_remote_is_one_line_and_exit_2(hub, env, fake_hub):
    env.delenv("HUB_CLI_URL")

    status, out, err = hub("server", "ls")

    assert status == 2
    assert out == ""
    assert len(lines(err)) == 1
    assert "hub remote new" in err
    assert fake_hub.seen() == []


def test_a_base_url_that_is_not_a_user_url_is_exit_2(hub, env, fake_hub):
    env.setenv("HUB_CLI_URL", fake_hub.hub_url)

    status, out, err = hub("server", "ls")

    assert status == 2
    assert len(lines(err)) == 1
    assert err.startswith("hub: ")
    assert "user URL" in err
    assert fake_hub.seen() == []


def test_token_from_the_environment(hub, fake_hub):
    assert hub("server", "ls")[0] == 0
    assert fake_hub.seen()[0].headers["Authorization"] == f"token {TOKEN}"


def test_token_from_one_line_of_stdin(hub, env, fake_hub):
    env.delenv("HUB_CLI_TOKEN")

    status, out, err = hub("server", "ls", stdin=TOKEN + "\nignored\n")

    assert status == 0
    assert out == "server stopped\n"
    assert fake_hub.seen()[0].headers["Authorization"] == f"token {TOKEN}"


def test_token_from_a_hidden_prompt_on_a_terminal(hub, env, fake_hub):
    class Terminal(io.StringIO):
        def isatty(self):
            return True

    env.delenv("HUB_CLI_TOKEN")
    env.setattr(sys, "stdin", Terminal(""))
    asked = []
    env.setattr("getpass.getpass", lambda prompt="": asked.append(prompt) or TOKEN)

    status, _, _ = hub("server", "ls")

    assert status == 0
    assert len(asked) == 1
    assert fake_hub.seen()[0].headers["Authorization"] == f"token {TOKEN}"


@pytest.mark.parametrize("stdin", ["", "\n"])
def test_no_token_is_exit_2(hub, env, fake_hub, stdin):
    env.delenv("HUB_CLI_TOKEN")

    status, out, err = hub("server", "ls", stdin=stdin)

    assert status == 2
    assert out == ""
    assert len(lines(err)) == 1
    assert "token" in err.lower()
    assert fake_hub.seen() == []


def test_the_token_never_appears_in_the_output(hub, fake_hub):
    fake_hub.set_server()
    fake_hub.progress(*STEPS, READY)
    fake_hub.script("start", ALREADY_RUNNING, (500, {"message": "x"}))
    seen = []
    for command in (["ls"], ["get"], ["new", "gpu", "lab:1"], ["rm"], ["rm"]):
        _, out, err = hub("server", *command)
        seen += [out, err]
    _, out, err = hub("--mask", "server", "ls")
    seen += [out, err]

    assert TOKEN not in "".join(seen)


def test_the_token_never_appears_in_a_wrong_token_error(hub, env):
    env.setenv("HUB_CLI_TOKEN", "wrong-token-value")

    status, out, err = hub("server", "ls")

    assert status == 3
    assert "wrong-token-value" not in out + err


# --- ls and get ---


def test_ls_when_stopped(hub):
    assert hub("server", "ls") == (0, "server stopped\n", "")


def test_ls_when_running(hub, fake_hub):
    fake_hub.set_server(profile="gpu", image="lab:1")

    status, out, err = hub("server", "ls")

    assert (status, err) == (0, "")
    assert len(lines(out)) == 1
    assert re.fullmatch(r"server running gpu lab:1 up \S+ idle \S+", out.strip())


@pytest.mark.parametrize(
    ("changes", "state"),
    [
        ({"ready": False, "pending": "spawn"}, "starting"),
        ({"ready": False, "pending": "stop"}, "stopping"),
    ],
)
def test_ls_shows_a_pending_state(hub, fake_hub, changes, state):
    fake_hub.set_server(**changes)

    _, out, _ = hub("server", "ls")

    assert out.startswith(f"server {state} gpu lab:1 up ")


def test_get_when_running(hub, fake_hub):
    fake_hub.set_server(profile="gpu", image="lab:1")

    status, out, err = hub("server", "get")

    assert (status, err) == (0, "")
    assert lines(out) == [
        "state: running",
        "profile: gpu",
        "image: lab:1",
        "started: 2026-01-02T03:04:05.000000Z",
        "last activity: 2026-01-02T03:10:05.000000Z",
        "url: /prefix/user/tester/",
    ]


def test_get_when_stopped(hub):
    assert hub("server", "get") == (0, "state: stopped\n", "")


def test_ls_and_get_only_read(hub, fake_hub):
    hub("server", "ls")
    hub("server", "get")

    assert methods(fake_hub) == ["GET", "GET"]


# --- new ---


def test_new_follows_the_progress_to_ready(hub, fake_hub):
    fake_hub.progress(*STEPS, READY)

    status, out, err = hub("server", "new", "gpu", "lab:1")

    assert (status, err) == (0, "")
    got = lines(out)
    assert got[-1] == "server: ready"
    for line, step in zip(got, STEPS, strict=False):
        found = PROGRESS_LINE.match(line)
        assert found and found.group(1) == step["message"]
        assert line.split()[1] == f"{step['progress']}%"
    assert json_body(fake_hub.seen("POST")[0]) == {"profile": "gpu", "image": "lab:1"}
    assert fake_hub.seen("POST")[0].headers["Content-Type"] == "application/json"


def json_body(request):
    return json.loads(request.body)


def test_a_progress_event_without_a_percent_keeps_the_last_one(hub, fake_hub):
    fake_hub.progress(STEPS[1], {"message": "Still pulling"}, READY)

    _, out, _ = hub("server", "new", "gpu", "lab:1")

    got = lines(out)
    assert got[0].split()[1] == "40%"
    assert got[1].split()[1] == "40%"


def test_new_with_chunk_borders_inside_the_lines(hub, fake_hub):
    fake_hub.progress(*STEPS, READY, split=6)

    status, out, _ = hub("server", "new", "gpu", "lab:1")

    assert status == 0
    assert lines(out)[-1] == "server: ready"


def test_new_201_is_ready_without_progress(hub, fake_hub):
    fake_hub.script("start", 201)

    status, out, _ = hub("server", "new", "gpu", "lab:1")

    assert (status, lines(out)) == (0, ["server: ready"])
    assert fake_hub.seen(suffix="/progress") == []


def test_new_takes_the_image_from_hub_image(hub, env, fake_hub):
    env.setenv("HUB_CLI_IMAGE", "env-image:2")
    fake_hub.progress(READY)

    assert hub("server", "new", "gpu")[0] == 0
    assert json_body(fake_hub.seen("POST")[0]) == {"profile": "gpu", "image": "env-image:2"}


def test_an_image_argument_overrides_hub_image(hub, env, fake_hub):
    env.setenv("HUB_CLI_IMAGE", "env-image:2")
    fake_hub.progress(READY)

    assert hub("server", "new", "gpu", "arg-image:3")[0] == 0
    assert json_body(fake_hub.seen("POST")[0]) == {"profile": "gpu", "image": "arg-image:3"}


def test_new_without_any_image_is_exit_2(hub, fake_hub):
    status, out, err = hub("server", "new", "gpu")

    assert status == 2
    assert out == ""
    assert len(lines(err)) == 1
    assert "HUB_CLI_IMAGE" in err
    assert fake_hub.seen() == []


def test_new_when_already_running_points_to_set(hub, fake_hub):
    fake_hub.script("start", ALREADY_RUNNING)

    status, out, err = hub("server", "new", "gpu", "lab:1")

    assert status == 1
    assert out == ""
    assert "server set" in err
    assert fake_hub.seen(suffix="/progress") == []


def test_new_other_400_is_an_http_error(hub, fake_hub):
    fake_hub.script("start", (400, {"message": "bad profile"}))

    status, out, err = hub("server", "new", "gpu", "lab:1")

    assert status == 1
    assert out == ""
    assert lines(err) == ["hub: http 400: bad profile"]


def test_new_retries_a_500_then_follows_the_progress(hub, fake_hub):
    fake_hub.script("start", (500, {"message": "spawn failed"}), 202)
    fake_hub.progress(READY)

    status, out, _ = hub("server", "new", "gpu", "lab:1")

    assert status == 0
    assert lines(out)[-1] == "server: ready"
    assert len(fake_hub.seen("POST")) == 2


def test_new_gives_up_after_the_500_retries(hub, env, fake_hub):
    env.setenv("HUB_CLI_RETRY_LIMIT", "0.1")
    fake_hub.script("start", *[(500, {"message": "spawn failed"})] * 300)

    status, out, err = hub("server", "new", "gpu", "lab:1")

    assert status == 1
    assert out == ""
    assert lines(err) == ["hub: http 500: spawn failed"]


def test_new_retries_a_call_without_answer(hub, fake_hub):
    fake_hub.drop(2)
    fake_hub.progress(READY)

    status, out, _ = hub("server", "new", "gpu", "lab:1")

    assert status == 0
    assert lines(out)[-1] == "server: ready"


def test_new_fails_after_four_calls_without_answer(hub, fake_hub):
    fake_hub.drop(4)

    status, out, err = hub("server", "new", "gpu", "lab:1")

    assert status == 1
    assert out == ""
    assert len(lines(err)) == 1
    assert err.startswith("hub: ")
    assert "Traceback" not in err


def test_a_failed_start_ends_with_the_failed_line(hub, fake_hub):
    fake_hub.progress(STEPS[0], {"failed": True, "message": "Spawn failed"})

    status, out, _ = hub("server", "new", "gpu", "lab:1")

    assert status == 1
    assert lines(out)[-1] == "server: start failed"
    assert "server: ready" not in out


def test_a_cut_progress_stream_is_a_failure(hub, fake_hub):
    fake_hub.progress(*STEPS, end="cut")

    status, out, err = hub("server", "new", "gpu", "lab:1")

    assert status == 1
    assert "server: ready" not in out
    assert err.startswith("hub: ")
    assert "Traceback" not in err


# --- set ---


def test_set_when_running_stops_then_starts(hub, fake_hub):
    fake_hub.set_server(profile="old", image="old:1")
    fake_hub.progress(*STEPS, READY)

    status, out, err = hub("server", "set", "gpu", "lab:1")

    got = lines(out)
    assert (status, err) == (0, "")
    assert got[0] == "server: stopped"
    assert got[-1] == "server: ready"
    assert len(fake_hub.seen("DELETE")) == 1
    assert len(fake_hub.seen("POST")) == 1
    order = methods(fake_hub)
    assert order.index("DELETE") < order.index("POST")
    assert json_body(fake_hub.seen("POST")[0]) == {"profile": "gpu", "image": "lab:1"}


def test_set_waits_for_a_slow_stop(hub, fake_hub):
    fake_hub.set_server()
    fake_hub.script("stop", 202)
    fake_hub.stop_pending_reads(3)
    fake_hub.progress(READY)

    status, out, _ = hub("server", "set", "gpu", "lab:1")

    assert status == 0
    assert lines(out)[0] == "server: stopped"
    assert lines(out)[-1] == "server: ready"


def test_set_when_stopped_only_starts(hub, fake_hub):
    fake_hub.progress(*STEPS, READY)

    status, out, _ = hub("server", "set", "gpu", "lab:1")

    assert status == 0
    assert "server: stopped" not in out
    assert lines(out)[-1] == "server: ready"
    assert fake_hub.seen("DELETE") == []


def test_set_with_hub_image(hub, env, fake_hub):
    env.setenv("HUB_CLI_IMAGE", "env-image:2")
    fake_hub.progress(READY)

    assert hub("server", "set", "gpu")[0] == 0
    assert json_body(fake_hub.seen("POST")[0])["image"] == "env-image:2"


def test_set_without_any_image_stops_nothing(hub, fake_hub):
    fake_hub.set_server()

    status, _, err = hub("server", "set", "gpu")

    assert status == 2
    assert "HUB_CLI_IMAGE" in err
    assert fake_hub.seen("DELETE") == []


# --- rm ---


def test_rm_204(hub, fake_hub):
    fake_hub.set_server()

    assert hub("server", "rm") == (0, "server: stopped\n", "")
    assert methods(fake_hub) == ["GET", "DELETE"]


def test_rm_202_polls_until_stopped(hub, fake_hub):
    fake_hub.set_server()
    fake_hub.script("stop", 202)
    fake_hub.stop_pending_reads(3)

    assert hub("server", "rm") == (0, "server: stopped\n", "")
    assert "DELETE" in methods(fake_hub)
    assert methods(fake_hub).count("GET") >= 3


def test_rm_that_never_stops_is_an_error(hub, env, fake_hub):
    env.setenv("HUB_CLI_RETRY_LIMIT", "0.1")
    fake_hub.set_server()
    fake_hub.script("stop", 202)
    fake_hub.stop_pending_reads(10**6)

    status, out, err = hub("server", "rm")

    assert status == 1
    assert "server: stopped" not in out
    assert len(lines(err)) == 1
    assert err.startswith("hub: ")


def test_rm_when_already_stopped_reads_the_model_and_sends_no_delete(hub, fake_hub):
    assert hub("server", "rm") == (0, "server: stopped\n", "")

    assert methods(fake_hub) == ["GET"]
    assert fake_hub.seen("DELETE") == []


def test_rm_error_from_the_delete(hub, fake_hub):
    fake_hub.set_server()
    fake_hub.script("stop", NOT_RUNNING)

    status, out, err = hub("server", "rm")

    assert status == 1
    assert out == ""
    assert lines(err) == [f"hub: http 404: {NOT_RUNNING[1]['message']}"]


def test_set_when_the_stop_times_out_sends_no_post(hub, env, fake_hub):
    env.setenv("HUB_CLI_RETRY_LIMIT", "0.1")
    fake_hub.set_server()
    fake_hub.script("stop", 202)
    fake_hub.stop_pending_reads(10**6)

    status, out, err = hub("server", "set", "gpu", "lab:1")

    assert status == 1
    assert lines(err) == ["hub: the server did not stop in time"]
    assert "server: ready" not in out
    assert fake_hub.seen("POST") == []


# --- errors ---


@pytest.mark.parametrize(
    ("command", "endpoint"),
    [
        (["ls"], "model"),
        (["get"], "model"),
        (["new", "gpu", "lab:1"], "start"),
        (["rm"], "stop"),
    ],
)
@pytest.mark.parametrize("status", [401, 403])
def test_a_refused_token_is_exit_3(hub, fake_hub, command, endpoint, status):
    fake_hub.set_server()
    fake_hub.script(endpoint, status)
    fake_hub.script("user", status)  # the token check says the token is not valid

    code, out, err = hub("server", *command)

    assert code == 3
    assert out == ""
    assert lines(err) == ["hub: the hub refused the token"]


COMMANDS = [
    (["ls"], "model"),
    (["get"], "model"),
    (["new", "gpu", "lab:1"], "start"),
    (["rm"], "stop"),
]


@pytest.mark.parametrize(("command", "endpoint"), COMMANDS)
@pytest.mark.parametrize("status", [401, 403])
def test_a_valid_token_refused_by_the_request_is_exit_1_with_one_line(
    hub, fake_hub, command, endpoint, status
):
    fake_hub.set_server()
    fake_hub.script(endpoint, status)

    code, out, err = hub("server", *command)

    assert code == 1
    assert out == ""
    assert lines(err) == [
        f"hub: the token is valid, but the hub refused the request: http {status}: "
        f"scripted {status}"
    ]
    assert TOKEN not in err
    checks = fake_hub.seen("GET", "/hub/api/user")
    assert len(checks) == 1
    assert checks[0].headers["Authorization"] == f"token {TOKEN}"


@pytest.mark.parametrize(("command", "endpoint"), COMMANDS)
def test_a_token_that_is_valid_only_for_the_check_is_refused_by_the_request(
    hub, env, fake_hub, command, endpoint
):
    fake_hub.set_server()
    env.setenv("HUB_CLI_TOKEN", LIMITED_TOKEN)

    code, out, err = hub("server", *command)

    assert code == 1
    assert lines(err) == [
        "hub: the token is valid, but the hub refused the request: http 403: Forbidden"
    ]
    assert LIMITED_TOKEN not in out + err


@pytest.mark.parametrize("status", [401, 403])
def test_a_refusal_with_no_answer_to_the_token_check_is_as_before(hub, fake_hub, status):
    fake_hub.script("model", status)
    fake_hub.script("user", 502)

    code, out, err = hub("server", "ls")

    assert code == 3
    assert out == ""
    assert lines(err) == ["hub: the hub refused the token"]


@pytest.mark.parametrize("answer", [(403, {"detail": "x"}), (200, {"kind": "user"})])
def test_a_token_check_that_proves_nothing_is_as_before(hub, fake_hub, answer):
    fake_hub.script("model", 403)
    fake_hub.script("user", answer)

    code, out, err = hub("server", "ls")

    assert code == 3
    assert lines(err) == ["hub: the hub refused the token"]


def test_a_refusal_after_a_start_with_a_valid_token_is_exit_1(hub, fake_hub):
    fake_hub.progress(status=401)

    code, out, err = hub("server", "new", "gpu", "lab:1")

    assert code == 1
    assert lines(err) == [
        "hub: the token is valid, but the hub refused the request: http 401: scripted 401"
    ]
    assert len(fake_hub.seen("POST")) == 1


def test_a_long_start_error_shows_no_part_of_the_token(hub, fake_hub):
    # The text is cut at 200 characters: the token lies across the cut.
    fake_hub.script("start", (400, {"message": "x" * 190 + TOKEN}))

    status, out, err = hub("server", "new", "gpu", "lab:1")

    assert status == 1
    assert TOKEN[:4] not in out + err
    assert lines(err) == ["hub: http 400: " + "x" * 190 + "***"]


def test_a_refused_start_with_no_message_ends_the_line_at_the_status(hub, fake_hub):
    fake_hub.script("start", (403, {"status": 403, "message": None}))

    status, out, err = hub("server", "new", "gpu", "lab:1")

    assert status == 1
    assert out == ""
    assert lines(err) == ["hub: the token is valid, but the hub refused the request: http 403"]


def test_the_message_of_the_hub_is_in_the_line_of_a_valid_token(hub, fake_hub):
    text = "auth has expired for tester, login again"
    fake_hub.script("model", (403, {"status": 403, "message": text}))

    code, out, err = hub("server", "ls")

    assert code == 1
    assert out == ""
    assert lines(err) == [
        f"hub: the token is valid, but the hub refused the request: http 403: {text}"
    ]


@pytest.mark.parametrize("status", [401, 403])
@pytest.mark.parametrize("body", [{}, {"message": None}, {"message": ""}])
def test_a_valid_token_and_no_message_ends_the_line_at_the_status(hub, fake_hub, status, body):
    fake_hub.script("model", (status, {"status": status, **body}))

    code, out, err = hub("server", "ls")

    assert code == 1
    assert lines(err) == [
        f"hub: the token is valid, but the hub refused the request: http {status}"
    ]


def test_the_line_of_a_valid_token_has_no_word_on_permission(hub, fake_hub):
    fake_hub.script("model", 403)

    assert "permission" not in hub("server", "ls")[2]


@pytest.mark.parametrize("answer", [(403, {"status": 403, "message": None}), 403])
def test_the_token_check_of_hub_6_3_and_of_older_hubs_both_refuse(hub, fake_hub, answer):
    fake_hub.script("model", 403)
    fake_hub.script("user", answer)

    code, out, err = hub("server", "ls")

    assert code == 3
    assert lines(err) == ["hub: the hub refused the token"]


def test_the_older_refusal_with_a_text_message_refuses_the_token(hub, fake_hub):
    fake_hub.script("model", 403)
    fake_hub.script("user", (403, {"status": 403, "message": "Forbidden"}))

    assert hub("server", "ls")[0] == 3


def test_a_gateway_refusal_of_the_token_check_proves_nothing(hub, fake_hub):
    fake_hub.script("model", 403)
    fake_hub.script("user", (403, {"message": "Forbidden"}))

    code, _, err = hub("server", "ls")

    assert code == 3
    assert lines(err) == ["hub: the hub refused the token"]


def test_the_request_timeout_also_limits_the_token_check(hub, env, fake_hub):
    import time

    env.setenv("HUB_CLI_REQUEST_TIMEOUT", "0.1")
    fake_hub.script("model", 403)
    fake_hub.hold("user")
    began = time.monotonic()

    code, out, err = hub("server", "ls")

    assert time.monotonic() - began < 3  # the fake hub holds the check for up to 5 seconds
    assert code == 3
    assert lines(err) == ["hub: the hub refused the token"]


def test_the_token_check_is_one_request_per_refusal(hub, fake_hub):
    fake_hub.script("model", 403)

    hub("server", "ls")

    assert [r.path for r in fake_hub.seen()][-1].endswith("/prefix/hub/api/user")
    assert len(fake_hub.seen()) == 2


def test_a_wrong_token_is_exit_3(hub, env):
    env.setenv("HUB_CLI_TOKEN", "some-other-token")

    status, _, err = hub("server", "ls")

    assert status == 3
    assert lines(err) == ["hub: the hub refused the token"]


def test_other_http_errors_are_exit_1_on_stderr(hub, fake_hub):
    fake_hub.script("model", 502)

    status, out, err = hub("server", "ls")

    assert status == 1
    assert out == ""
    assert lines(err) == ["hub: http 502: scripted 502"]


def test_an_unreachable_hub_is_one_line(hub, env):
    env.setenv("HUB_CLI_URL", "https://127.0.0.1:1/user/tester/")

    status, out, err = hub("server", "ls")

    assert status == 1
    assert out == ""
    assert len(lines(err)) == 1
    assert err.startswith("hub: ")


def test_an_untrusted_certificate_is_refused_without_the_insecure_switch(hub, env):
    env.delenv("HUB_CLI_INSECURE_TLS")

    status, out, err = hub("server", "ls")

    assert status == 1
    assert out == ""
    assert err.startswith("hub: ")
    assert "Traceback" not in err


def test_a_trusted_certificate_needs_no_insecure_switch(hub, env, fake_hub):
    env.delenv("HUB_CLI_INSECURE_TLS")
    env.setenv("SSL_CERT_FILE", str(fake_hub.ca_path))

    assert hub("server", "ls") == (0, "server stopped\n", "")


def test_the_command_goes_through_socks_when_set(hub, env, fake_hub, fake_socks):
    fake_socks.reset()
    env.setenv("HUB_CLI_SOCKS_HOST", fake_socks.host)
    env.setenv("HUB_CLI_SOCKS_PORT", str(fake_socks.port))

    assert hub("server", "ls")[0] == 0
    fake_socks.wait_idle()

    assert len(fake_socks.transcript) == 1
    assert fake_socks.transcript[0].port == fake_hub.port


# --- --mask ---


def test_mask_hides_site_values_in_progress_lines(hub, fake_hub):
    secret = f"tester at 127.0.0.1 under prefix mail a.b@mail.example.test ip {IP} hex {HEX}"
    fake_hub.progress({"progress": 20, "message": secret}, READY)

    status, out, err = hub("--mask", "server", "new", "gpu", "lab:1")

    assert (status, err) == (0, "")
    for value in ["tester", "127.0.0.1", "prefix", "mail.example.test", IP, HEX]:
        assert value not in out
    assert "***" in out
    assert lines(out)[-1] == "server: ready"


def test_without_mask_the_values_are_printed(hub, fake_hub):
    fake_hub.progress({"progress": 20, "message": f"for tester at {IP}"}, READY)

    _, out, _ = hub("server", "new", "gpu", "lab:1")

    assert "tester" in out
    assert IP in out


def test_mask_hides_site_values_in_errors(hub, env, fake_hub):
    env.setenv("HUB_CLI_RETRY_LIMIT", "0.05")
    fake_hub.script("start", *[(500, {"message": f"spawn failed for tester at {IP}"})] * 300)

    status, out, err = hub("--mask", "server", "new", "gpu", "lab:1")

    assert status == 1
    assert err.startswith("hub: http 500: ")
    assert "tester" not in err
    assert IP not in err
    assert "***" in err


def test_mask_hides_the_user_and_prefix_in_get(hub, fake_hub):
    fake_hub.set_server()

    _, out, _ = hub("--mask", "server", "get")

    assert "tester" not in out
    assert "prefix" not in out
    assert lines(out)[0] == "state: running"
    assert "url: /***/user/***/" in lines(out)


def test_mask_hides_values_in_the_rm_error(hub, fake_hub):
    fake_hub.set_server()
    fake_hub.script("stop", (404, {"message": "tester has no server"}))

    status, out, err = hub("--mask", "server", "rm")

    assert status == 1
    assert "tester" not in out + err
    assert lines(err) == ["hub: http 404: *** has no server"]


def test_mask_hides_the_host_in_a_connection_error(hub, env):
    env.setenv("HUB_CLI_URL", "https://127.0.0.1:1/user/tester/")

    status, out, err = hub("--mask", "server", "ls")

    assert status == 1
    assert "127.0.0.1" not in out + err
    assert "tester" not in out + err


# --- as a process ---


def test_the_token_from_a_pipe_on_stdin_as_a_process(env, fake_hub):
    path = os.pathsep.join(filter(None, [str(ROOT), os.environ.get("PYTHONPATH", "")]))
    environment = {**os.environ, "PYTHONPATH": path, "HUB_CLI_URL": fake_hub.server_url}
    environment.update(HUB_CLI_INSECURE_TLS="1", HUB_CLI_RETRY_INTERVAL="0.01")
    environment.pop("HUB_CLI_TOKEN", None)
    code = "import sys; from hubclient import cli; sys.exit(cli.main())"
    done = subprocess.run(
        [sys.executable, "-c", code, "server", "ls"],
        input=TOKEN + "\n",
        capture_output=True,
        text=True,
        env=environment,
        cwd=ROOT,
        timeout=8,
    )

    assert done.returncode == 0
    assert done.stdout == "server stopped\n"
    assert TOKEN not in done.stdout + done.stderr


# --- a hub that never answers ---


@pytest.mark.parametrize(
    ("endpoint", "command"),
    [("model", ["ls"]), ("model", ["get"]), ("start", ["new", "gpu", "lab:1"]), ("model", ["rm"])],
)
def test_a_silent_hub_ends_in_one_line_and_exit_1(hub, env, fake_hub, endpoint, command):
    env.setenv("HUB_CLI_REQUEST_TIMEOUT", "0.1")
    fake_hub.hold(endpoint)

    status, out, err = hub("server", *command)

    assert status == 1
    assert out == ""
    assert len(lines(err)) == 1
    assert err.startswith("hub: ")
    assert "did not answer" in err
    assert "Traceback" not in err
    assert len(fake_hub.seen()) == 4


def test_a_silent_stop_ends_in_one_line_and_exit_1(hub, env, fake_hub):
    env.setenv("HUB_CLI_REQUEST_TIMEOUT", "0.1")
    fake_hub.set_server()
    fake_hub.hold("stop")

    status, out, err = hub("server", "rm")

    assert status == 1
    assert "did not answer" in err
    assert len(lines(err)) == 1


def test_a_silent_progress_ends_in_one_line_and_exit_1(hub, env, fake_hub):
    env.setenv("HUB_CLI_REQUEST_TIMEOUT", "0.1")
    fake_hub.hold("progress")

    status, out, err = hub("server", "new", "gpu", "lab:1")

    assert status == 1
    assert len(lines(err)) == 1
    assert err.startswith("hub: ")
    assert "did not answer" in err


def test_a_request_timeout_that_is_not_a_number_is_exit_2(hub, env):
    env.setenv("HUB_CLI_REQUEST_TIMEOUT", "soon")

    status, _, err = hub("server", "ls")

    assert status == 2
    assert len(lines(err)) == 1
    assert "HUB_CLI_REQUEST_TIMEOUT" in err


# --- the waits reach the progress call ---


def test_the_cli_gives_the_retry_interval_and_the_timeout_to_progress(hub, env, fake_hub):
    from hubclient import server

    env.setenv("HUB_CLI_REQUEST_TIMEOUT", "7.5")
    seen = []
    real = server.progress

    def spy(*args, **kwargs):
        seen.append(kwargs)
        return real(*args, **kwargs)

    env.setattr(server, "progress", spy)
    fake_hub.progress(READY)

    assert hub("server", "new", "gpu", "lab:1")[0] == 0

    assert seen[0]["pause"] == 0.01  # HUB_CLI_RETRY_INTERVAL
    assert seen[0]["timeout"] == 7.5


# --- --mask on more lines ---

IMAGE = "registry.example.test/team/lab:1"


def test_mask_hides_values_in_ls(hub, fake_hub):
    fake_hub.set_server(profile="tester-gpu", image=IMAGE)

    status, out, _ = hub("--mask", "server", "ls")

    assert status == 0
    assert "tester" not in out
    assert "registry.example.test" not in out
    assert out.startswith("server running ***-gpu ***/team/lab:1 up ")


def test_mask_hides_values_around_start_failed(hub, fake_hub):
    fake_hub.progress(
        {"progress": 5, "message": f"asking {IP} for tester"},
        {"failed": True, "message": f"tester failed on {IP} {HEX}"},
    )

    status, out, err = hub("--mask", "server", "new", "gpu", "lab:1")

    assert status == 1
    assert lines(out)[-1] == "server: start failed"
    for value in ["tester", IP, HEX]:
        assert value not in out + err
    assert "***" in out


def test_mask_on_a_progress_stream_that_ended_early(hub, fake_hub):
    fake_hub.progress({"progress": 5, "message": f"asking {IP} for tester"}, end="cut")

    status, out, err = hub("--mask", "server", "new", "gpu", "lab:1")

    assert status == 1
    assert "tester" not in out + err
    assert IP not in out + err
    assert "***" in out
    assert lines(err) == ["hub: the progress stream ended early"]


def test_ls_through_socks_prints_no_eof_warning_on_stderr(env, fake_hub, fake_socks):
    fake_socks.reset()
    fake_hub.set_server()
    env.setenv("HUB_CLI_SOCKS_HOST", fake_socks.host)
    env.setenv("HUB_CLI_SOCKS_PORT", str(fake_socks.port))

    result = _run("server", "ls")
    fake_socks.wait_idle()

    assert result.returncode == 0
    assert "eof_received" not in result.stderr
    assert len(fake_socks.transcript) >= 1


# --- the old names are not read ---


def test_the_old_token_name_is_ignored(hub, env, fake_hub):
    env.delenv("HUB_CLI_TOKEN")
    env.setenv("JUPYTER_TOKEN", TOKEN)

    status, out, err = hub("server", "ls", stdin="")

    assert status == 2
    assert out == ""
    assert "token" in err.lower()
    assert fake_hub.seen() == []


def test_the_old_token_name_does_not_replace_a_line_of_stdin(hub, env, fake_hub):
    env.delenv("HUB_CLI_TOKEN")
    env.setenv("JUPYTER_TOKEN", "old-value-not-used")

    status, _, _ = hub("server", "ls", stdin=TOKEN + "\n")

    assert status == 0
    assert fake_hub.seen()[0].headers["Authorization"] == f"token {TOKEN}"


def test_the_old_url_name_is_ignored(hub, env, fake_hub):
    env.delenv("HUB_CLI_URL")
    env.setenv("JUPYTER_BASE_URL", fake_hub.server_url)

    status, out, err = hub("server", "ls")

    assert status == 2
    assert out == ""
    assert "hub remote new" in err
    assert fake_hub.seen() == []


def test_the_old_image_name_is_ignored(hub, env, fake_hub):
    env.setenv("HUB_IMAGE", "old-image:1")

    status, _, err = hub("server", "new", "gpu")

    assert status == 2
    assert "HUB_CLI_IMAGE" in err
    assert fake_hub.seen() == []


def test_the_old_tls_name_is_ignored(hub, env):
    env.delenv("HUB_CLI_INSECURE_TLS")
    env.setenv("JUPYTER_INSECURE_TLS", "1")

    status, out, err = hub("server", "ls")

    assert status == 1
    assert out == ""
    assert err.startswith("hub: ")


def test_the_old_socks_names_are_ignored(hub, env, fake_hub):
    env.setenv("JUPYTER_SOCKS_HOST", "127.0.0.1")
    env.setenv("JUPYTER_SOCKS_PORT", "1")

    assert hub("server", "ls") == (0, "server stopped\n", "")


def test_the_old_request_timeout_name_is_ignored(hub, env):
    env.setenv("HUB_REQUEST_TIMEOUT", "soon")

    assert hub("server", "ls")[0] == 0


# --- the config folder: no test reaches the real one ---


def _plain_environment(fake_hub, **extra):
    """An environment for a process: no HUB_CLI_CONFIG_DIR, no XDG_CONFIG_HOME, no old name."""
    drop = set(VARIABLES) | set(OLD_VARIABLES)
    environment = {k: v for k, v in os.environ.items() if k not in drop}
    environment.update(HUB_CLI_INSECURE_TLS="1", HUB_CLI_RETRY_INTERVAL="0.01")
    environment.update(extra)
    return environment


def test_the_fixture_points_the_config_folder_and_home_at_temporary_folders(tmp_path):
    assert os.environ["HUB_CLI_CONFIG_DIR"] == str(tmp_path / "config")
    assert os.environ["HOME"] == str(tmp_path / "home")
    assert "XDG_CONFIG_HOME" not in os.environ


def test_the_default_config_folder_is_under_home(env, fake_hub, tmp_path):
    home = tmp_path / "guard-home"
    home.mkdir()
    environment = _plain_environment(fake_hub, HOME=str(home))

    done = _run(
        "remote",
        "new",
        "guard",
        fake_hub.server_url,
        "--insecure-tls",
        environment=environment,
        stdin=TOKEN + "\n",
    )

    assert done.returncode == 0, done.stderr
    stored = home / ".config" / "hub-client" / "remotes.json"
    assert stored.is_file()
    assert (stored.stat().st_mode & 0o777) == 0o600
    assert not (tmp_path / "config").exists()
    assert not (tmp_path / "home").exists()
    assert TOKEN not in done.stdout + done.stderr


def test_xdg_config_home_is_honored_when_the_folder_is_not_set(env, fake_hub, tmp_path):
    home = tmp_path / "guard-home"
    xdg = tmp_path / "guard-xdg"
    home.mkdir()
    xdg.mkdir()
    environment = _plain_environment(fake_hub, HOME=str(home), XDG_CONFIG_HOME=str(xdg))

    done = _run(
        "remote",
        "new",
        "guard",
        fake_hub.server_url,
        "--insecure-tls",
        environment=environment,
        stdin=TOKEN + "\n",
    )

    assert done.returncode == 0, done.stderr
    assert (xdg / "hub-client" / "remotes.json").is_file()
    assert not (home / ".config").exists()


def test_the_config_dir_variable_wins_over_xdg_and_home(env, fake_hub, tmp_path):
    home = tmp_path / "guard-home"
    home.mkdir()
    folder = tmp_path / "chosen"
    environment = _plain_environment(
        fake_hub,
        HOME=str(home),
        XDG_CONFIG_HOME=str(tmp_path / "guard-xdg"),
        HUB_CLI_CONFIG_DIR=str(folder),
    )

    done = _run(
        "remote",
        "new",
        "guard",
        fake_hub.server_url,
        "--insecure-tls",
        environment=environment,
        stdin=TOKEN + "\n",
    )

    assert done.returncode == 0, done.stderr
    assert (folder / "remotes.json").is_file()
    assert not (home / ".config").exists()
    assert not (tmp_path / "guard-xdg").exists()
