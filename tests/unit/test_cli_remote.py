"""The `remote` group of the `hub` command and the choice of the server, against the fake hub.

Pinned here (the plan leaves these open):

- `remote ls`: one line `remote NAME URL` per remote, sorted by name, with ` (default)` after
  the URL of the default; nothing and exit 0 when there is no remote.
- `remote get NAME`: `name:`, `url:`, `socks:` (`HOST:PORT` or `-`), `image:` (value or `-`),
  `insecure tls:` (`yes` or `no`), `default:` (`yes` or `no`) and `token: stored`.
- `remote new|set` print `remote NAME: stored`; `remote rm` prints `remote NAME: removed`.
- A bad name, URL, `--socks` value or option mix is exit 2 and nothing is stored. An unknown
  NAME is exit 2 for `get`, `set` and `rm`.
- A taken name in `remote new` is exit 1, checked before the token is asked.
- The registry file is JSON as in the plan: `version`, `default` (null when none), `remotes`.
"""

import io
import json
import os
import pathlib
import re
import stat
import subprocess
import sys

import pytest

from tests.support.fake_hub import LIMITED_TOKEN, TOKEN, FakeHub

pytestmark = pytest.mark.unit

ROOT = pathlib.Path(__file__).resolve().parents[2]
OTHER_TOKEN = "second-hub-token"
STALE = "stale-token-value"
READY = {"progress": 100, "ready": True, "message": "Server is ready"}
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


class Terminal(io.StringIO):
    def isatty(self):
        return True


# --- fixtures ---


@pytest.fixture(scope="module")
def hub_service():
    service = FakeHub(prefix="/prefix")
    service.start()
    try:
        yield service
    finally:
        service.stop()


@pytest.fixture(scope="module")
def other_service():
    service = FakeHub(prefix="/pfx2", user="second", token=OTHER_TOKEN)
    service.start()
    try:
        yield service
    finally:
        service.stop()


@pytest.fixture
def fake_hub(hub_service):
    hub_service.reset()
    return hub_service


@pytest.fixture
def other_hub(other_service):
    other_service.reset()
    return other_service


@pytest.fixture(autouse=True)
def clean_env(monkeypatch, tmp_path):
    """No test reads or writes the real config folder or the real HOME."""
    for name in VARIABLES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HUB_CLI_CONFIG_DIR", str(tmp_path / "config"))


@pytest.fixture
def config_dir(clean_env):
    return pathlib.Path(os.environ["HUB_CLI_CONFIG_DIR"])


@pytest.fixture
def env(monkeypatch, clean_env):
    monkeypatch.setenv("HUB_CLI_RETRY_INTERVAL", "0.01")
    monkeypatch.setenv("HUB_CLI_RETRY_LIMIT", "0.5")
    return monkeypatch


@pytest.fixture
def hub(env, capsys):
    """Run `hub` in this process: hub("remote", "ls") -> (status, stdout, stderr).

    `stdin` is one non-terminal input. `tokens` makes stdin a terminal; each hidden prompt
    answers with the next token. `hub.asked` holds the prompts of the last run.
    """

    def run(*arguments, stdin=None, tokens=None):
        run.asked = []
        if tokens is not None:
            queue = list(tokens)
            env.setattr(sys, "stdin", Terminal(""))
            env.setattr(
                "getpass.getpass", lambda prompt="": run.asked.append(prompt) or queue.pop(0)
            )
        else:
            env.setattr(sys, "stdin", io.StringIO(stdin or ""))
        try:
            status = cli_main(list(arguments))
        except SystemExit as exit_:
            status = exit_.code
        captured = capsys.readouterr()
        return (0 if status is None else status), captured.out, captured.err

    run.asked = []
    return run


def cli_main(arguments):
    from hubclient import cli

    return cli.main(arguments)


# --- helpers ---


def lines(text):
    return text.splitlines()


def remote_dict(url, token=TOKEN, **changes):
    values = {
        "url": url,
        "token": token,
        "socks_host": None,
        "socks_port": None,
        "image": None,
        "insecure_tls": True,
    }
    values.update(changes)
    return values


def write_registry(folder, remotes, default=None, mode=0o600):
    folder.mkdir(mode=0o700, exist_ok=True)
    path = folder / "remotes.json"
    path.write_text(
        json.dumps({"version": 1, "default": default, "remotes": remotes}), encoding="utf-8"
    )
    path.chmod(mode)
    return path


def read_registry(folder):
    return json.loads((folder / "remotes.json").read_text(encoding="utf-8"))


def file_mode(path):
    return stat.S_IMODE(path.stat().st_mode)


def two_remotes(folder, fake_hub, other_hub, default="alpha"):
    write_registry(
        folder,
        {
            "alpha": remote_dict(fake_hub.server_url, TOKEN),
            "beta": remote_dict(other_hub.server_url, OTHER_TOKEN),
        },
        default,
    )


def json_body(request):
    return json.loads(request.body)


# --- the grammar ---


def test_remote_help_names_the_verbs(capsys):
    with pytest.raises(SystemExit) as caught:
        cli_main(["remote", "--help"])

    assert caught.value.code == 0
    out = capsys.readouterr().out
    for verb in ["ls", "get", "new", "set", "rm"]:
        assert verb in out


def test_the_top_help_names_the_remote_group_and_the_remote_option(capsys):
    with pytest.raises(SystemExit):
        cli_main(["--help"])

    out = capsys.readouterr().out
    assert "remote" in out
    assert "--remote" in out
    assert "HUB_CLI_REMOTE" in out


def test_a_group_without_a_verb_is_a_usage_error(hub):
    status, out, err = hub("remote")

    assert status == 2
    assert out == ""
    assert "usage" in err


def test_get_set_and_rm_need_a_name(hub):
    assert hub("remote", "get")[0] == 2
    assert hub("remote", "set")[0] == 2
    assert hub("remote", "rm")[0] == 2


def test_new_needs_a_name_and_a_url(hub):
    assert hub("remote", "new")[0] == 2
    assert hub("remote", "new", "alpha")[0] == 2


def test_the_token_is_never_an_option_value(hub, fake_hub, config_dir):
    url = fake_hub.server_url

    assert hub("remote", "new", "alpha", url, "--insecure-tls", "--token", TOKEN)[0] == 2
    assert hub("remote", "new", "alpha", url, "--insecure-tls", f"--token={TOKEN}")[0] == 2
    assert not (config_dir / "remotes.json").exists()
    assert hub("remote", "new", "alpha", url, "--insecure-tls", stdin=TOKEN + "\n")[0] == 0
    assert hub("remote", "set", "alpha", "--token", TOKEN)[0] == 2
    assert hub("remote", "set", "alpha", f"--token={TOKEN}")[0] == 2
    assert hub("--token", TOKEN, "remote", "ls")[0] == 2
    assert hub("remote", "set", "alpha", "--image", "ok")[0] == 0


def test_the_help_shows_no_value_for_the_token_option(capsys):
    with pytest.raises(SystemExit):
        cli_main(["remote", "set", "--help"])

    out = capsys.readouterr().out
    assert "--token" in out
    assert not re.search(r"--token[ =][A-Za-z]", out)


def test_the_remote_option_goes_before_the_group(hub):
    assert hub("server", "--remote", "alpha", "ls")[0] == 2
    assert hub("server", "ls", "--remote", "alpha")[0] == 2


def test_mask_goes_before_the_group_for_remote_too(hub):
    assert hub("remote", "--mask", "ls")[0] == 2


# --- remote ls and get ---


def test_ls_with_no_remote_prints_nothing(hub):
    assert hub("remote", "ls") == (0, "", "")


def test_ls_lists_every_remote_and_marks_the_default(hub, config_dir, fake_hub, other_hub):
    two_remotes(config_dir, fake_hub, other_hub)

    status, out, err = hub("remote", "ls")

    assert (status, err) == (0, "")
    assert lines(out) == [
        f"remote alpha {fake_hub.server_url} (default)",
        f"remote beta {other_hub.server_url}",
    ]


def test_ls_with_no_default_marks_none(hub, config_dir, fake_hub, other_hub):
    two_remotes(config_dir, fake_hub, other_hub, default=None)

    _, out, _ = hub("remote", "ls")

    assert "(default)" not in out
    assert len(lines(out)) == 2


def test_get_shows_one_remote_and_never_the_token(hub, config_dir, fake_hub):
    write_registry(
        config_dir,
        {
            "alpha": remote_dict(
                fake_hub.server_url,
                socks_host="127.0.0.1",
                socks_port=1080,
                image="lab:1",
                insecure_tls=False,
            )
        },
        "alpha",
    )

    status, out, err = hub("remote", "get", "alpha")

    assert (status, err) == (0, "")
    assert lines(out) == [
        "name: alpha",
        f"url: {fake_hub.server_url}",
        "socks: 127.0.0.1:1080",
        "image: lab:1",
        "insecure tls: no",
        "default: yes",
        "token: stored",
    ]
    assert TOKEN not in out


def test_get_with_nothing_set_shows_dashes(hub, config_dir, fake_hub, other_hub):
    two_remotes(config_dir, fake_hub, other_hub)

    _, out, _ = hub("remote", "get", "beta")

    assert lines(out) == [
        "name: beta",
        f"url: {other_hub.server_url}",
        "socks: -",
        "image: -",
        "insecure tls: yes",
        "default: no",
        "token: stored",
    ]


@pytest.mark.parametrize("verb", ["get", "rm", "set"])
def test_an_unknown_name_is_exit_2(hub, config_dir, fake_hub, verb):
    write_registry(config_dir, {"alpha": remote_dict(fake_hub.server_url)}, "alpha")
    before = (config_dir / "remotes.json").read_bytes()

    status, out, err = hub("remote", verb, "nope")

    assert status == 2
    assert out == ""
    assert len(lines(err)) == 1
    assert "nope" in err
    assert (config_dir / "remotes.json").read_bytes() == before


def test_mask_hides_the_values_of_every_url_in_ls(hub, config_dir, fake_hub, other_hub):
    two_remotes(config_dir, fake_hub, other_hub)

    status, out, _ = hub("--mask", "remote", "ls")

    assert status == 0
    for value in ["tester", "second", "127.0.0.1", "prefix", "pfx2"]:
        assert value not in out
    assert "***" in out
    assert len(lines(out)) == 2
    assert "alpha" in out
    assert "beta" in out
    assert "(default)" in out


def test_mask_hides_the_url_in_get(hub, config_dir, fake_hub):
    write_registry(config_dir, {"alpha": remote_dict(fake_hub.server_url)}, "alpha")

    _, out, _ = hub("--mask", "remote", "get", "alpha")

    for value in ["tester", "127.0.0.1", "prefix"]:
        assert value not in out
    assert lines(out)[0] == "name: alpha"


# --- remote new ---


def test_new_asks_the_token_checks_it_and_stores(hub, config_dir, fake_hub):
    status, out, err = hub(
        "remote", "new", "alpha", fake_hub.server_url, "--insecure-tls", stdin=TOKEN + "\nignored\n"
    )

    assert (status, err) == (0, "")
    assert lines(out) == ["remote alpha: stored"]
    assert fake_hub.seen()[0].headers["Authorization"] == f"token {TOKEN}"
    assert fake_hub.seen("POST") == []
    stored = read_registry(config_dir)
    assert stored["version"] == 1
    assert stored["remotes"]["alpha"]["url"] == fake_hub.server_url
    assert stored["remotes"]["alpha"]["token"] == TOKEN
    assert stored["remotes"]["alpha"]["insecure_tls"] is True
    assert file_mode(config_dir / "remotes.json") == 0o600
    assert file_mode(config_dir) == 0o700


def test_new_on_a_terminal_asks_with_a_hidden_prompt(hub, config_dir, fake_hub):
    status, out, _ = hub(
        "remote", "new", "alpha", fake_hub.server_url, "--insecure-tls", tokens=[TOKEN]
    )

    assert status == 0
    assert len(hub.asked) == 1
    assert TOKEN not in out + "".join(hub.asked)
    assert read_registry(config_dir)["remotes"]["alpha"]["token"] == TOKEN


def test_the_first_remote_becomes_the_default_and_the_next_does_not(
    hub, config_dir, fake_hub, other_hub
):
    hub("remote", "new", "alpha", fake_hub.server_url, "--insecure-tls", stdin=TOKEN + "\n")
    hub("remote", "new", "beta", other_hub.server_url, "--insecure-tls", stdin=OTHER_TOKEN + "\n")

    stored = read_registry(config_dir)
    assert stored["default"] == "alpha"
    assert set(stored["remotes"]) == {"alpha", "beta"}
    assert lines(hub("remote", "ls")[1])[0].endswith("(default)")


def test_new_stores_the_options(hub, config_dir, fake_hub, fake_socks):
    fake_socks.reset()
    socks = f"{fake_socks.host}:{fake_socks.port}"

    status, _, err = hub(
        "remote",
        "new",
        "alpha",
        fake_hub.server_url,
        "--socks",
        socks,
        "--image",
        "lab:1",
        "--insecure-tls",
        stdin=TOKEN + "\n",
    )
    fake_socks.wait_idle()

    assert (status, err) == (0, "")
    stored = read_registry(config_dir)["remotes"]["alpha"]
    assert stored["socks_host"] == fake_socks.host
    assert stored["socks_port"] == fake_socks.port
    assert stored["image"] == "lab:1"
    assert stored["insecure_tls"] is True
    assert len(fake_socks.transcript) == 1


def test_new_without_the_options_stores_the_defaults(hub, config_dir, fake_hub, env):
    env.setenv("HUB_CLI_INSECURE_TLS", "1")

    status, _, _ = hub("remote", "new", "alpha", fake_hub.server_url, stdin=TOKEN + "\n")

    assert status == 0
    stored = read_registry(config_dir)["remotes"]["alpha"]
    assert stored["socks_host"] is None
    assert stored["socks_port"] is None
    assert stored["image"] is None
    assert stored["insecure_tls"] is False


@pytest.mark.parametrize("status", [401, 403])
def test_a_refused_token_is_exit_3_and_nothing_is_stored(hub, config_dir, fake_hub, status):
    fake_hub.script("model", status)
    fake_hub.script("user", status)  # the token check says the token is not valid

    code, out, err = hub(
        "remote", "new", "alpha", fake_hub.server_url, "--insecure-tls", stdin=TOKEN + "\n"
    )

    assert code == 3
    assert out == ""
    assert len(lines(err)) == 1
    assert err.startswith("hub: ")
    assert TOKEN not in err
    assert not (config_dir / "remotes.json").exists()


def test_a_wrong_token_is_exit_3_and_nothing_is_stored(hub, config_dir, fake_hub):
    code, out, err = hub(
        "remote", "new", "alpha", fake_hub.server_url, "--insecure-tls", stdin="wrong-token\n"
    )

    assert code == 3
    assert out == ""
    assert "wrong-token" not in err
    assert not (config_dir / "remotes.json").exists()


def test_a_hub_that_does_not_answer_is_exit_1_and_nothing_is_stored(hub, config_dir):
    status, out, err = hub(
        "remote",
        "new",
        "alpha",
        "https://127.0.0.1:1/user/tester/",
        "--insecure-tls",
        stdin=TOKEN + "\n",
    )

    assert status == 1
    assert out == ""
    assert len(lines(err)) == 1
    assert err.startswith("hub: ")
    assert not (config_dir / "remotes.json").exists()


def test_a_silent_hub_is_exit_1_and_nothing_is_stored(hub, env, config_dir, fake_hub):
    env.setenv("HUB_CLI_REQUEST_TIMEOUT", "0.1")
    fake_hub.hold("model")

    status, out, err = hub(
        "remote", "new", "alpha", fake_hub.server_url, "--insecure-tls", stdin=TOKEN + "\n"
    )

    assert status == 1
    assert out == ""
    assert "did not answer" in err
    assert not (config_dir / "remotes.json").exists()


def test_mask_hides_the_url_in_a_connection_error_of_new(hub, config_dir):
    status, out, err = hub(
        "--mask",
        "remote",
        "new",
        "alpha",
        "https://127.0.0.1:1/user/tester/",
        "--insecure-tls",
        stdin=TOKEN + "\n",
    )

    assert status == 1
    assert "127.0.0.1" not in out + err
    assert "tester" not in out + err


def test_a_taken_name_is_exit_1_and_names_remote_set(hub, config_dir, fake_hub, other_hub):
    write_registry(config_dir, {"alpha": remote_dict(fake_hub.server_url)}, "alpha")
    before = (config_dir / "remotes.json").read_bytes()

    status, out, err = hub(
        "remote", "new", "alpha", other_hub.server_url, "--insecure-tls", tokens=[OTHER_TOKEN]
    )

    assert status == 1
    assert out == ""
    assert len(lines(err)) == 1
    assert "remote set" in err
    assert hub.asked == []
    assert other_hub.seen() == []
    assert (config_dir / "remotes.json").read_bytes() == before


@pytest.mark.parametrize("name", ["Bad", "a b", "-a", "a/b", "a.b"])
def test_a_bad_name_is_exit_2_and_nothing_is_stored(hub, config_dir, fake_hub, name):
    status, out, err = hub(
        "remote", "new", name, fake_hub.server_url, "--insecure-tls", stdin=TOKEN + "\n"
    )

    assert status == 2
    assert out == ""
    assert len(lines(err)) == 1
    assert fake_hub.seen() == []
    assert not (config_dir / "remotes.json").exists()


def test_a_url_that_is_not_a_user_url_is_exit_2_and_nothing_is_stored(hub, config_dir, fake_hub):
    status, out, err = hub(
        "remote", "new", "alpha", fake_hub.hub_url, "--insecure-tls", stdin=TOKEN + "\n"
    )

    assert status == 2
    assert out == ""
    assert len(lines(err)) == 1
    assert fake_hub.seen() == []
    assert not (config_dir / "remotes.json").exists()


@pytest.mark.parametrize(
    "value", ["127.0.0.1", "127.0.0.1:x", ":1080", "127.0.0.1:0", "127.0.0.1:99999"]
)
def test_a_bad_socks_value_is_exit_2_and_nothing_is_stored(hub, config_dir, fake_hub, value):
    status, out, err = hub(
        "remote",
        "new",
        "alpha",
        fake_hub.server_url,
        "--insecure-tls",
        "--socks",
        value,
        stdin=TOKEN + "\n",
    )

    assert status == 2
    assert out == ""
    assert len(lines(err)) == 1
    assert not (config_dir / "remotes.json").exists()


@pytest.mark.parametrize("stdin", ["", "\n"])
def test_new_without_a_token_is_exit_2_and_nothing_is_stored(hub, config_dir, fake_hub, stdin):
    status, out, err = hub(
        "remote", "new", "alpha", fake_hub.server_url, "--insecure-tls", stdin=stdin
    )

    assert status == 2
    assert out == ""
    assert len(lines(err)) == 1
    assert "token" in err.lower()
    assert fake_hub.seen() == []
    assert not (config_dir / "remotes.json").exists()


def test_new_ignores_the_old_token_name(hub, env, config_dir, fake_hub):
    env.setenv("JUPYTER_TOKEN", TOKEN)

    status, _, err = hub("remote", "new", "alpha", fake_hub.server_url, "--insecure-tls", stdin="")

    assert status == 2
    assert "token" in err.lower()
    assert not (config_dir / "remotes.json").exists()


def test_the_hub_message_cannot_leak_the_token_through_new(hub, config_dir, fake_hub):
    fake_hub.script("model", (500, {"message": f"echo {TOKEN}"}))

    status, out, err = hub(
        "remote", "new", "alpha", fake_hub.server_url, "--insecure-tls", stdin=TOKEN + "\n"
    )

    assert status == 1
    assert TOKEN not in out + err
    assert not (config_dir / "remotes.json").exists()


# --- remote set ---


@pytest.fixture
def one(config_dir, fake_hub):
    write_registry(config_dir, {"alpha": remote_dict(fake_hub.server_url)}, "alpha")
    return config_dir


def test_set_url(hub, one, fake_hub):
    moved = fake_hub.server_url.rstrip("/")

    status, out, err = hub("remote", "set", "alpha", "--url", moved)

    assert (status, err) == (0, "")
    assert lines(out) == ["remote alpha: stored"]
    stored = read_registry(one)["remotes"]["alpha"]
    assert stored["url"] == moved
    assert stored["token"] == TOKEN
    assert file_mode(one / "remotes.json") == 0o600


def test_set_url_to_a_hub_that_refuses_the_stored_token_is_exit_3(hub, one, other_hub):
    before = (one / "remotes.json").read_bytes()

    status, out, err = hub("remote", "set", "alpha", "--url", other_hub.server_url)

    assert status == 3
    assert out == ""
    assert len(lines(err)) == 1
    assert TOKEN not in err
    assert (one / "remotes.json").read_bytes() == before


def test_set_url_with_a_new_token_stores_both(hub, one, other_hub):
    status, out, err = hub(
        "remote", "set", "alpha", "--url", other_hub.server_url, "--token", stdin=OTHER_TOKEN + "\n"
    )

    assert (status, err) == (0, "")
    assert lines(out) == ["remote alpha: stored"]
    stored = read_registry(one)["remotes"]["alpha"]
    assert stored["url"] == other_hub.server_url
    assert stored["token"] == OTHER_TOKEN
    assert file_mode(one / "remotes.json") == 0o600


def test_set_url_that_is_not_a_user_url_is_exit_2(hub, one, fake_hub):
    before = (one / "remotes.json").read_bytes()

    status, out, err = hub("remote", "set", "alpha", "--url", fake_hub.hub_url)

    assert status == 2
    assert len(lines(err)) == 1
    assert (one / "remotes.json").read_bytes() == before


def test_set_socks_then_no_socks(hub, one):
    assert hub("remote", "set", "alpha", "--socks", "127.0.0.1:1080")[0] == 0
    stored = read_registry(one)["remotes"]["alpha"]
    assert (stored["socks_host"], stored["socks_port"]) == ("127.0.0.1", 1080)

    status, out, _ = hub("remote", "set", "alpha", "--no-socks")

    assert (status, lines(out)) == (0, ["remote alpha: stored"])
    stored = read_registry(one)["remotes"]["alpha"]
    assert (stored["socks_host"], stored["socks_port"]) == (None, None)


def test_set_image(hub, one):
    assert hub("remote", "set", "alpha", "--image", "lab:2")[0] == 0

    assert read_registry(one)["remotes"]["alpha"]["image"] == "lab:2"


def test_set_secure_tls_then_insecure_tls(hub, one):
    assert hub("remote", "set", "alpha", "--secure-tls")[0] == 0
    assert read_registry(one)["remotes"]["alpha"]["insecure_tls"] is False

    assert hub("remote", "set", "alpha", "--insecure-tls")[0] == 0
    assert read_registry(one)["remotes"]["alpha"]["insecure_tls"] is True


def test_set_default(hub, config_dir, fake_hub, other_hub):
    two_remotes(config_dir, fake_hub, other_hub)

    status, out, _ = hub("remote", "set", "beta", "--default")

    assert (status, lines(out)) == (0, ["remote beta: stored"])
    assert read_registry(config_dir)["default"] == "beta"
    assert lines(hub("remote", "ls")[1])[1].endswith("(default)")


def test_set_changes_only_the_given_fields(hub, config_dir, fake_hub):
    write_registry(
        config_dir,
        {
            "alpha": remote_dict(
                fake_hub.server_url, socks_host="127.0.0.1", socks_port=1080, image="lab:1"
            )
        },
        "alpha",
    )

    assert hub("remote", "set", "alpha", "--image", "lab:2")[0] == 0

    stored = read_registry(config_dir)["remotes"]["alpha"]
    assert stored == remote_dict(
        fake_hub.server_url, socks_host="127.0.0.1", socks_port=1080, image="lab:2"
    )
    assert read_registry(config_dir)["default"] == "alpha"


@pytest.mark.parametrize(
    "options",
    [
        ["--socks", "127.0.0.1:1080", "--no-socks"],
        ["--insecure-tls", "--secure-tls"],
        ["--socks", "127.0.0.1"],
        ["--socks", "127.0.0.1:x"],
    ],
)
def test_set_with_a_bad_or_conflicting_option_is_exit_2_and_changes_nothing(hub, one, options):
    assert hub("remote", "set", "alpha", "--image", "control")[0] == 0
    before = (one / "remotes.json").read_bytes()

    status, out, _ = hub("remote", "set", "alpha", *options)

    assert status == 2
    assert out == ""
    assert (one / "remotes.json").read_bytes() == before
    assert read_registry(one)["remotes"]["alpha"]["image"] == "control"


def test_set_token_takes_no_value_and_asks_a_new_one_from_stdin(hub, config_dir, fake_hub):
    write_registry(config_dir, {"alpha": remote_dict(fake_hub.server_url, token=STALE)}, "alpha")

    status, out, err = hub("remote", "set", "alpha", "--token", stdin=TOKEN + "\n")

    assert (status, err) == (0, "")
    assert lines(out) == ["remote alpha: stored"]
    assert fake_hub.seen()[0].headers["Authorization"] == f"token {TOKEN}"
    assert read_registry(config_dir)["remotes"]["alpha"]["token"] == TOKEN
    assert file_mode(config_dir / "remotes.json") == 0o600


def test_set_token_on_a_terminal_uses_the_hidden_prompt(hub, config_dir, fake_hub):
    write_registry(config_dir, {"alpha": remote_dict(fake_hub.server_url, token=STALE)}, "alpha")

    status, out, _ = hub("remote", "set", "alpha", "--token", tokens=[TOKEN])

    assert status == 0
    assert len(hub.asked) == 1
    assert TOKEN not in out
    assert read_registry(config_dir)["remotes"]["alpha"]["token"] == TOKEN


def test_set_token_that_the_hub_refuses_is_exit_3_and_keeps_the_old_one(hub, config_dir, fake_hub):
    write_registry(config_dir, {"alpha": remote_dict(fake_hub.server_url, token=STALE)}, "alpha")
    before = (config_dir / "remotes.json").read_bytes()

    status, out, err = hub("remote", "set", "alpha", "--token", stdin="another-wrong\n")

    assert status == 3
    assert out == ""
    assert len(lines(err)) == 1
    assert "another-wrong" not in err
    assert (config_dir / "remotes.json").read_bytes() == before


def test_set_token_with_no_answer_from_the_hub_is_exit_1(hub, config_dir):
    write_registry(
        config_dir, {"alpha": remote_dict("https://127.0.0.1:1/user/tester/", token=STALE)}, "alpha"
    )
    before = (config_dir / "remotes.json").read_bytes()

    status, _, err = hub("remote", "set", "alpha", "--token", stdin=TOKEN + "\n")

    assert status == 1
    assert len(lines(err)) == 1
    assert (config_dir / "remotes.json").read_bytes() == before


# --- remote rm ---


def test_rm_removes_a_remote(hub, config_dir, fake_hub, other_hub):
    two_remotes(config_dir, fake_hub, other_hub)

    status, out, err = hub("remote", "rm", "beta")

    assert (status, err) == (0, "")
    assert lines(out) == ["remote beta: removed"]
    stored = read_registry(config_dir)
    assert set(stored["remotes"]) == {"alpha"}
    assert stored["default"] == "alpha"


def test_rm_of_the_default_leaves_no_default(hub, config_dir, fake_hub, other_hub):
    two_remotes(config_dir, fake_hub, other_hub)

    status, out, _ = hub("remote", "rm", "alpha")

    assert (status, lines(out)) == (0, ["remote alpha: removed"])
    stored = read_registry(config_dir)
    assert stored["default"] is None
    assert set(stored["remotes"]) == {"beta"}
    assert "default: no" in hub("remote", "get", "beta")[1]


def test_rm_of_the_last_remote_leaves_an_empty_registry(hub, one):
    assert hub("remote", "rm", "alpha")[0] == 0

    stored = read_registry(one)
    assert stored["remotes"] == {}
    assert stored["default"] is None
    assert hub("remote", "ls") == (0, "", "")


# --- which server a `server` command uses ---


def test_the_default_remote_is_used(hub, config_dir, fake_hub, other_hub):
    two_remotes(config_dir, fake_hub, other_hub)

    assert hub("server", "ls") == (0, "server stopped\n", "")

    assert fake_hub.seen()[0].headers["Authorization"] == f"token {TOKEN}"
    assert other_hub.seen() == []


def test_the_remote_option_picks_a_remote(hub, config_dir, fake_hub, other_hub):
    two_remotes(config_dir, fake_hub, other_hub)

    assert hub("--remote", "beta", "server", "ls")[0] == 0

    assert other_hub.seen()[0].headers["Authorization"] == f"token {OTHER_TOKEN}"
    assert fake_hub.seen() == []


def test_the_remote_option_works_with_mask(hub, config_dir, fake_hub, other_hub):
    two_remotes(config_dir, fake_hub, other_hub)

    assert hub("--mask", "--remote", "beta", "server", "ls")[0] == 0
    assert hub("--remote", "beta", "--mask", "server", "ls")[0] == 0

    assert len(other_hub.seen()) == 2


def test_the_remote_variable_picks_a_remote(hub, env, config_dir, fake_hub, other_hub):
    two_remotes(config_dir, fake_hub, other_hub)
    env.setenv("HUB_CLI_REMOTE", "beta")

    assert hub("server", "ls")[0] == 0

    assert len(other_hub.seen()) == 1
    assert fake_hub.seen() == []


def test_the_remote_option_wins_over_the_variable(hub, env, config_dir, fake_hub, other_hub):
    two_remotes(config_dir, fake_hub, other_hub, default="beta")
    env.setenv("HUB_CLI_REMOTE", "beta")

    assert hub("--remote", "alpha", "server", "ls")[0] == 0

    assert len(fake_hub.seen()) == 1
    assert other_hub.seen() == []


def test_the_remote_variable_wins_over_the_default(hub, env, config_dir, fake_hub, other_hub):
    two_remotes(config_dir, fake_hub, other_hub, default="alpha")
    env.setenv("HUB_CLI_REMOTE", "beta")

    assert hub("server", "ls")[0] == 0

    assert len(other_hub.seen()) == 1


def test_the_only_remote_is_used_when_there_is_no_default(hub, config_dir, other_hub):
    write_registry(config_dir, {"beta": remote_dict(other_hub.server_url, OTHER_TOKEN)}, None)

    assert hub("server", "ls")[0] == 0

    assert len(other_hub.seen()) == 1


def test_no_remote_is_exit_2_and_names_remote_new(hub, fake_hub):
    status, out, err = hub("server", "ls")

    assert status == 2
    assert out == ""
    assert len(lines(err)) == 1
    assert "hub remote new" in err
    assert fake_hub.seen() == []


def test_several_remotes_and_no_choice_is_exit_2(hub, config_dir, fake_hub, other_hub):
    two_remotes(config_dir, fake_hub, other_hub, default=None)

    status, out, err = hub("server", "ls")

    assert status == 2
    assert out == ""
    assert len(lines(err)) == 1
    assert err.startswith("hub: ")
    assert "remote" in err
    assert fake_hub.seen() == []
    assert other_hub.seen() == []


def test_an_unknown_remote_option_is_exit_2(hub, config_dir, fake_hub, other_hub):
    two_remotes(config_dir, fake_hub, other_hub)

    status, out, err = hub("--remote", "nope", "server", "ls")

    assert status == 2
    assert out == ""
    assert len(lines(err)) == 1
    assert "nope" in err
    assert fake_hub.seen() == []


def test_an_unknown_remote_variable_is_exit_2(hub, env, config_dir, fake_hub, other_hub):
    two_remotes(config_dir, fake_hub, other_hub)
    env.setenv("HUB_CLI_REMOTE", "nope")

    status, _, err = hub("server", "ls")

    assert status == 2
    assert "nope" in err
    assert fake_hub.seen() == []


def test_the_url_variable_ignores_the_registry_entirely(hub, env, config_dir, fake_hub):
    config_dir.mkdir(mode=0o700)
    (config_dir / "remotes.json").write_text("not json at all " + STALE, encoding="utf-8")
    (config_dir / "remotes.json").chmod(0o666)
    env.setenv("HUB_CLI_URL", fake_hub.server_url)
    env.setenv("HUB_CLI_TOKEN", TOKEN)
    env.setenv("HUB_CLI_INSECURE_TLS", "1")
    env.setenv("HUB_CLI_REMOTE", "nope")

    status, out, err = hub("server", "ls")

    assert (status, out, err) == (0, "server stopped\n", "")
    assert (config_dir / "remotes.json").read_text(encoding="utf-8").endswith(STALE)


def test_the_url_variable_takes_its_token_from_stdin_not_from_a_remote(
    hub, env, config_dir, fake_hub
):
    write_registry(config_dir, {"alpha": remote_dict(fake_hub.server_url, token=STALE)}, "alpha")
    env.setenv("HUB_CLI_URL", fake_hub.server_url)
    env.setenv("HUB_CLI_INSECURE_TLS", "1")

    status, _, _ = hub("server", "ls", stdin=TOKEN + "\n")

    assert status == 0
    assert {r.headers["Authorization"] for r in fake_hub.seen()} == {f"token {TOKEN}"}


# --- a variable wins over the remote ---


def test_the_token_variable_wins_over_the_remote_token(hub, env, config_dir, fake_hub):
    write_registry(config_dir, {"alpha": remote_dict(fake_hub.server_url, token=STALE)}, "alpha")
    env.setenv("HUB_CLI_TOKEN", TOKEN)

    status, _, _ = hub("server", "ls", tokens=[])

    assert status == 0
    assert {r.headers["Authorization"] for r in fake_hub.seen()} == {f"token {TOKEN}"}
    assert hub.asked == []
    assert read_registry(config_dir)["remotes"]["alpha"]["token"] == STALE


def test_a_refused_token_from_the_variable_is_exit_3_without_a_prompt(
    hub, env, config_dir, fake_hub
):
    write_registry(config_dir, {"alpha": remote_dict(fake_hub.server_url, token=TOKEN)}, "alpha")
    env.setenv("HUB_CLI_TOKEN", "wrong-env-token")

    status, out, err = hub("server", "ls", tokens=[TOKEN])

    assert status == 3
    assert out == ""
    assert lines(err) == ["hub: the hub refused the token"]
    assert hub.asked == []
    assert read_registry(config_dir)["remotes"]["alpha"]["token"] == TOKEN


def test_the_tls_variable_wins_over_the_remote(hub, env, config_dir, fake_hub):
    write_registry(
        config_dir, {"alpha": remote_dict(fake_hub.server_url, insecure_tls=False)}, "alpha"
    )

    status, out, err = hub("server", "ls")
    assert status == 1
    assert out == ""
    assert err.startswith("hub: ")

    env.setenv("HUB_CLI_INSECURE_TLS", "1")
    assert hub("server", "ls") == (0, "server stopped\n", "")


def test_the_remote_tls_setting_is_used(hub, config_dir, fake_hub):
    write_registry(
        config_dir, {"alpha": remote_dict(fake_hub.server_url, insecure_tls=True)}, "alpha"
    )

    assert hub("server", "ls") == (0, "server stopped\n", "")


def test_the_remote_socks_setting_is_used(hub, config_dir, fake_hub, fake_socks):
    fake_socks.reset()
    write_registry(
        config_dir,
        {
            "alpha": remote_dict(
                fake_hub.server_url, socks_host=fake_socks.host, socks_port=fake_socks.port
            )
        },
        "alpha",
    )

    assert hub("server", "ls")[0] == 0
    fake_socks.wait_idle()

    assert len(fake_socks.transcript) == 1
    assert fake_socks.transcript[0].port == fake_hub.port


def test_the_socks_variables_win_over_the_remote(hub, env, config_dir, fake_hub, fake_socks):
    fake_socks.reset()
    write_registry(
        config_dir,
        {"alpha": remote_dict(fake_hub.server_url, socks_host="127.0.0.1", socks_port=1)},
        "alpha",
    )
    env.setenv("HUB_CLI_SOCKS_HOST", fake_socks.host)
    env.setenv("HUB_CLI_SOCKS_PORT", str(fake_socks.port))

    assert hub("server", "ls")[0] == 0
    fake_socks.wait_idle()

    assert len(fake_socks.transcript) == 1


def test_the_image_order_is_argument_then_variable_then_remote(hub, env, config_dir, fake_hub):
    write_registry(
        config_dir, {"alpha": remote_dict(fake_hub.server_url, image="remote-image:1")}, "alpha"
    )
    fake_hub.progress(READY)

    assert hub("server", "new", "gpu")[0] == 0
    assert json_body(fake_hub.seen("POST")[-1])["image"] == "remote-image:1"

    env.setenv("HUB_CLI_IMAGE", "env-image:2")
    fake_hub.progress(READY)
    assert hub("server", "new", "gpu")[0] == 0
    assert json_body(fake_hub.seen("POST")[-1])["image"] == "env-image:2"

    fake_hub.progress(READY)
    assert hub("server", "new", "gpu", "arg-image:3")[0] == 0
    assert json_body(fake_hub.seen("POST")[-1])["image"] == "arg-image:3"


def test_set_takes_the_image_of_the_remote_too(hub, config_dir, fake_hub):
    write_registry(
        config_dir, {"alpha": remote_dict(fake_hub.server_url, image="remote-image:1")}, "alpha"
    )
    fake_hub.progress(READY)

    assert hub("server", "set", "gpu")[0] == 0
    assert json_body(fake_hub.seen("POST")[0])["image"] == "remote-image:1"


def test_no_image_anywhere_is_exit_2(hub, one, fake_hub):
    status, _, err = hub("server", "new", "gpu")

    assert status == 2
    assert "HUB_CLI_IMAGE" in err
    assert fake_hub.seen() == []


@pytest.mark.parametrize("verb", ["new", "set"])
def test_no_image_with_a_remote_names_remote_set_image(hub, one, fake_hub, verb):
    status, _, err = hub("server", verb, "gpu")

    assert status == 2
    assert len(lines(err)) == 1
    assert "HUB_CLI_IMAGE" in err
    assert "hub remote set alpha --image" in err
    assert fake_hub.seen() == []


def test_no_image_in_url_mode_keeps_naming_the_variable_only(hub, env, fake_hub):
    env.setenv("HUB_CLI_URL", fake_hub.server_url)
    env.setenv("HUB_CLI_TOKEN", TOKEN)
    env.setenv("HUB_CLI_INSECURE_TLS", "1")

    status, _, err = hub("server", "new", "gpu")

    assert status == 2
    assert "HUB_CLI_IMAGE" in err
    assert "hub remote set" not in err
    assert fake_hub.seen() == []


# --- --remote with HUB_CLI_URL ---


def test_the_remote_option_with_the_url_variable_is_exit_2(hub, env, config_dir, fake_hub):
    two_remotes_one = {"alpha": remote_dict(fake_hub.server_url)}
    write_registry(config_dir, two_remotes_one, "alpha")
    env.setenv("HUB_CLI_URL", fake_hub.server_url)
    env.setenv("HUB_CLI_TOKEN", TOKEN)
    env.setenv("HUB_CLI_INSECURE_TLS", "1")

    status, out, err = hub("--remote", "alpha", "server", "ls")

    assert status == 2
    assert out == ""
    assert len(lines(err)) == 1
    assert "--remote" in err
    assert "HUB_CLI_URL" in err
    assert fake_hub.seen() == []


def test_the_remote_variable_with_the_url_variable_is_ignored(hub, env, fake_hub):
    env.setenv("HUB_CLI_URL", fake_hub.server_url)
    env.setenv("HUB_CLI_TOKEN", TOKEN)
    env.setenv("HUB_CLI_INSECURE_TLS", "1")
    env.setenv("HUB_CLI_REMOTE", "alpha")

    assert hub("server", "ls") == (0, "server stopped\n", "")


# --- a refused token after a start or a stop was sent ---


def refused_after_send(hub, config_dir, fake_hub, args, tokens=None):
    write_registry(config_dir, {"alpha": remote_dict(fake_hub.server_url, image="lab:1")}, "alpha")
    result = hub(*args, tokens=tokens)
    status, out, err = result
    assert status == 3
    assert len(lines(err)) == 1
    assert "hub remote set alpha --token" in err
    assert hub.asked == []
    assert read_registry(config_dir)["remotes"]["alpha"]["token"] == TOKEN
    assert TOKEN not in out + err
    return result


@pytest.mark.parametrize("tokens", [None, [OTHER_TOKEN]])
def test_new_with_the_progress_refused_does_not_rerun(hub, config_dir, fake_hub, tokens):
    fake_hub.progress(status=401)
    fake_hub.script("user", 403)

    refused_after_send(hub, config_dir, fake_hub, ("server", "new", "gpu"), tokens)

    assert len(fake_hub.seen("POST")) == 1


@pytest.mark.parametrize("tokens", [None, [OTHER_TOKEN]])
def test_rm_with_the_poll_refused_does_not_rerun(hub, config_dir, fake_hub, tokens):
    fake_hub.set_server()
    fake_hub.script("stop", 202)
    fake_hub.stop_pending_reads(5)
    fake_hub.script("model", None, 401)
    fake_hub.script("user", 403)

    refused_after_send(hub, config_dir, fake_hub, ("server", "rm"), tokens)

    assert len(fake_hub.seen("DELETE")) == 1


@pytest.mark.parametrize("tokens", [None, [OTHER_TOKEN]])
def test_set_with_the_progress_refused_does_not_rerun(hub, config_dir, fake_hub, tokens):
    fake_hub.set_server()
    fake_hub.script("stop", 202)
    fake_hub.progress(status=401)
    fake_hub.script("user", 403)

    refused_after_send(hub, config_dir, fake_hub, ("server", "set", "gpu"), tokens)

    assert len(fake_hub.seen("DELETE")) == 1
    assert len(fake_hub.seen("POST")) == 1


# --- a valid token without permission ---


VALID_BUT_REFUSED = "hub: the token is valid, but the hub refused the request: http "


def stored_with(config_dir, fake_hub, token):
    write_registry(
        config_dir, {"alpha": remote_dict(fake_hub.server_url, token=token, image="lab:1")}, "alpha"
    )
    return (config_dir / "remotes.json").read_bytes()


def test_a_stored_token_refused_by_the_request_is_exit_1_and_nothing_is_asked(
    hub, config_dir, fake_hub
):
    before = stored_with(config_dir, fake_hub, LIMITED_TOKEN)

    status, out, err = hub("server", "ls", tokens=[TOKEN])

    assert status == 1
    assert out == ""
    assert len(lines(err)) == 1
    assert err.startswith(VALID_BUT_REFUSED)
    assert hub.asked == []
    assert (config_dir / "remotes.json").read_bytes() == before
    assert LIMITED_TOKEN not in out + err


def test_a_stored_token_refused_by_the_request_after_a_start_is_exit_1(hub, config_dir, fake_hub):
    before = stored_with(config_dir, fake_hub, TOKEN)
    fake_hub.progress(status=401)

    status, out, err = hub("server", "new", "gpu", tokens=[OTHER_TOKEN])

    assert status == 1
    assert len(lines(err)) == 1
    assert err.startswith(VALID_BUT_REFUSED)
    assert "remote set" not in err
    assert hub.asked == []
    assert (config_dir / "remotes.json").read_bytes() == before


def test_new_with_a_token_refused_by_the_request_is_exit_1_and_nothing_is_stored(
    hub, config_dir, fake_hub
):
    code, out, err = hub(
        "remote", "new", "alpha", fake_hub.server_url, "--insecure-tls", stdin=LIMITED_TOKEN + "\n"
    )

    assert code == 1
    assert out == ""
    assert len(lines(err)) == 1
    assert err.startswith(VALID_BUT_REFUSED)
    assert LIMITED_TOKEN not in err
    assert not (config_dir / "remotes.json").exists()


@pytest.mark.parametrize("status", [401, 403])
def test_new_with_a_scripted_refusal_and_a_valid_token_is_exit_1(hub, config_dir, fake_hub, status):
    fake_hub.script("model", status)

    code, out, err = hub(
        "remote", "new", "alpha", fake_hub.server_url, "--insecure-tls", stdin=TOKEN + "\n"
    )

    assert code == 1
    assert len(lines(err)) == 1
    assert err.startswith(VALID_BUT_REFUSED)
    assert str(status) in err
    assert not (config_dir / "remotes.json").exists()


def test_new_with_a_refusal_and_no_answer_to_the_check_is_exit_3(hub, config_dir, fake_hub):
    fake_hub.script("model", 403)
    fake_hub.script("user", 502)

    code, _, err = hub(
        "remote", "new", "alpha", fake_hub.server_url, "--insecure-tls", stdin=TOKEN + "\n"
    )

    assert code == 3
    assert not (config_dir / "remotes.json").exists()


def test_set_token_refused_by_the_request_is_exit_1_and_keeps_the_old_one(
    hub, config_dir, fake_hub
):
    before = stored_with(config_dir, fake_hub, STALE)

    status, out, err = hub("remote", "set", "alpha", "--token", stdin=LIMITED_TOKEN + "\n")

    assert status == 1
    assert out == ""
    assert len(lines(err)) == 1
    assert err.startswith(VALID_BUT_REFUSED)
    assert LIMITED_TOKEN not in err
    assert (config_dir / "remotes.json").read_bytes() == before


def test_set_url_with_a_stored_token_refused_by_the_request_is_exit_1(hub, config_dir, fake_hub):
    before = stored_with(config_dir, fake_hub, LIMITED_TOKEN)
    moved = fake_hub.server_url.rstrip("/")

    status, out, err = hub("remote", "set", "alpha", "--url", moved)

    assert status == 1
    assert err.startswith(VALID_BUT_REFUSED)
    assert (config_dir / "remotes.json").read_bytes() == before


# --- a refused token from the registry ---


@pytest.mark.parametrize("command", [["ls"], ["get"]])
def test_a_refused_registry_token_on_a_terminal_asks_again_and_goes_on(
    hub, config_dir, fake_hub, command
):
    write_registry(config_dir, {"alpha": remote_dict(fake_hub.server_url, token=STALE)}, "alpha")

    status, out, err = hub("server", *command, tokens=[TOKEN])

    assert status == 0
    assert out.startswith("server stopped") or out.startswith("state: stopped")
    assert lines(err) == ["hub: the hub refused the token of remote alpha"]
    assert len(hub.asked) == 1
    sent = [r.headers["Authorization"] for r in fake_hub.seen()]
    assert sent[0] == f"token {STALE}"
    assert sent[-1] == f"token {TOKEN}"
    assert f"token {TOKEN}" in sent[1:]
    stored = read_registry(config_dir)["remotes"]["alpha"]
    assert stored["token"] == TOKEN
    assert file_mode(config_dir / "remotes.json") == 0o600
    assert STALE not in out + err and TOKEN not in out + err


def test_a_refused_registry_token_on_a_terminal_goes_on_with_new(hub, config_dir, fake_hub):
    write_registry(
        config_dir,
        {"alpha": remote_dict(fake_hub.server_url, token=STALE, image="lab:1")},
        "alpha",
    )
    fake_hub.progress(READY)

    status, out, err = hub("server", "new", "gpu", tokens=[TOKEN])

    assert status == 0
    assert out.splitlines()[-1] == "server: ready"
    assert lines(err) == ["hub: the hub refused the token of remote alpha"]
    assert read_registry(config_dir)["remotes"]["alpha"]["token"] == TOKEN


def test_the_new_token_is_checked_and_a_wrong_one_is_not_stored(hub, config_dir, fake_hub):
    write_registry(config_dir, {"alpha": remote_dict(fake_hub.server_url, token=STALE)}, "alpha")

    status, out, err = hub("server", "ls", tokens=["still-wrong"])

    assert status == 3
    assert out == ""
    assert "still-wrong" not in err
    assert read_registry(config_dir)["remotes"]["alpha"]["token"] == STALE


def test_a_refused_registry_token_without_a_terminal_is_exit_3(hub, config_dir, fake_hub):
    write_registry(config_dir, {"alpha": remote_dict(fake_hub.server_url, token=STALE)}, "alpha")

    status, out, err = hub("server", "ls", stdin=TOKEN + "\n")

    assert status == 3
    assert out == ""
    assert len(lines(err)) == 1
    assert "hub remote set alpha --token" in err
    assert STALE not in err
    assert read_registry(config_dir)["remotes"]["alpha"]["token"] == STALE


def test_the_refused_line_names_the_chosen_remote(hub, config_dir, fake_hub, other_hub):
    write_registry(
        config_dir,
        {
            "alpha": remote_dict(fake_hub.server_url, TOKEN),
            "beta": remote_dict(other_hub.server_url, STALE),
        },
        "alpha",
    )

    status, _, err = hub("--remote", "beta", "server", "ls")

    assert status == 3
    assert "hub remote set beta --token" in err


# --- a registry file that is refused ---


@pytest.mark.parametrize("mode", [0o640, 0o604, 0o644, 0o666])
def test_a_loose_registry_is_exit_2_for_every_command(hub, config_dir, fake_hub, mode):
    path = write_registry(
        config_dir, {"alpha": remote_dict(fake_hub.server_url)}, "alpha", mode=mode
    )
    before = path.read_bytes()

    for command in (
        ["server", "ls"],
        ["remote", "ls"],
        ["remote", "get", "alpha"],
        ["remote", "rm", "alpha"],
        ["remote", "set", "alpha", "--image", "x"],
        ["remote", "new", "beta", fake_hub.server_url, "--insecure-tls"],
    ):
        status, out, err = hub(*command, stdin=TOKEN + "\n")
        assert status == 2, command
        assert out == ""
        assert len(lines(err)) == 1
        assert err.startswith("hub: ")
        assert TOKEN not in err

    assert fake_hub.seen() == []
    assert path.read_bytes() == before
    assert file_mode(path) == mode


def test_a_broken_registry_is_exit_2_with_one_line(hub, config_dir, fake_hub):
    write_registry(config_dir, {}, None).write_text("{" + TOKEN, encoding="utf-8")

    for command in (["server", "ls"], ["remote", "ls"]):
        status, out, err = hub(*command)
        assert status == 2
        assert out == ""
        assert len(lines(err)) == 1
        assert TOKEN not in err
    assert fake_hub.seen() == []


def test_a_registry_that_is_a_symlink_is_exit_2(hub, config_dir, fake_hub, tmp_path, monkeypatch):
    real = write_registry(tmp_path / "real", {"alpha": remote_dict(fake_hub.server_url)}, "alpha")
    config_dir.mkdir(mode=0o700)
    os.symlink(real, config_dir / "remotes.json")
    env_dir = tmp_path / "control"
    write_registry(env_dir, {"alpha": remote_dict(fake_hub.server_url)}, "alpha")
    monkeypatch.setenv("HUB_CLI_CONFIG_DIR", str(env_dir))
    assert hub("server", "ls")[0] == 0
    fake_hub.reset()
    monkeypatch.setenv("HUB_CLI_CONFIG_DIR", str(config_dir))

    status, out, err = hub("server", "ls")

    assert status == 2
    assert out == ""
    assert len(lines(err)) == 1
    assert fake_hub.seen() == []


# --- the token never shows ---


def test_the_token_never_appears_in_any_output(hub, config_dir, fake_hub, other_hub):
    fake_hub.set_server()
    fake_hub.progress(READY)
    seen = []
    runs = [
        ("remote", "new", "alpha", fake_hub.server_url, "--insecure-tls"),
        ("remote", "new", "beta", other_hub.server_url, "--insecure-tls"),
        ("remote", "ls"),
        ("remote", "get", "alpha"),
        ("--mask", "remote", "ls"),
        ("--mask", "remote", "get", "beta"),
        ("server", "ls"),
        ("--mask", "server", "get"),
        ("server", "new", "gpu", "lab:1"),
        ("server", "rm"),
        ("remote", "set", "alpha", "--image", "lab:1"),
        ("remote", "set", "alpha", "--default"),
        ("remote", "rm", "beta"),
    ]
    for command in runs:
        name = command[2] if len(command) > 2 else ""
        stdin = {"alpha": TOKEN, "beta": OTHER_TOKEN}.get(name, "") + "\n"
        _, out, err = hub(*command, stdin=stdin)
        seen += [out, err]
    _, out, err = hub("remote", "set", "alpha", "--token", stdin=TOKEN + "\n")
    seen += [out, err]
    all_text = "".join(seen)

    assert TOKEN not in all_text
    assert OTHER_TOKEN not in all_text


def test_a_stale_token_in_the_registry_never_shows(hub, config_dir, fake_hub):
    write_registry(config_dir, {"alpha": remote_dict(fake_hub.server_url, token=STALE)}, "alpha")
    seen = []
    for command in (["remote", "ls"], ["remote", "get", "alpha"], ["--mask", "server", "ls"]):
        status, out, err = hub(*command, tokens=[TOKEN])
        assert status == 0
        assert out != ""
        seen += [out, err]

    assert STALE not in "".join(seen)


# --- as a process ---


def _process(*arguments, stdin=None):
    path = os.pathsep.join(filter(None, [str(ROOT), os.environ.get("PYTHONPATH", "")]))
    env = {**os.environ, "PYTHONPATH": path, "HUB_CLI_RETRY_INTERVAL": "0.01"}
    return subprocess.run(
        [sys.executable, "-c", "import sys; from hubclient import cli; sys.exit(cli.main())"]
        + list(arguments),
        input=stdin,
        capture_output=True,
        text=True,
        env=env,
        cwd=ROOT,
        timeout=8,
    )


def test_new_then_ls_then_server_ls_as_a_process(config_dir, fake_hub):
    made = _process(
        "remote", "new", "alpha", fake_hub.server_url, "--insecure-tls", stdin=TOKEN + "\n"
    )
    listed = _process("remote", "ls")
    used = _process("--mask", "server", "ls")

    assert made.returncode == 0, made.stderr
    assert made.stdout == "remote alpha: stored\n"
    assert listed.stdout == f"remote alpha {fake_hub.server_url} (default)\n"
    assert (used.returncode, used.stdout) == (0, "server stopped\n")
    for done in (made, listed, used):
        assert TOKEN not in done.stdout + done.stderr
    assert file_mode(config_dir / "remotes.json") == 0o600
    assert file_mode(config_dir) == 0o700
    assert read_registry(config_dir)["remotes"]["alpha"]["token"] == TOKEN


def test_a_folder_in_the_place_of_the_registry_file_is_one_line_and_exit_2(hub, config_dir):
    (config_dir / "remotes.json").mkdir(parents=True)

    status, out, err = hub("remote", "ls")

    assert status == 2
    assert out == ""
    assert len(lines(err)) == 1
    assert lines(err)[0].endswith("remotes.json is not a regular file")
