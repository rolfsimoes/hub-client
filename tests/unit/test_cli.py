import os
import pathlib
import subprocess
import sys

import pytest

from hubclient import cli

pytestmark = pytest.mark.unit

ROOT = pathlib.Path(__file__).resolve().parents[2]


def _run(*arguments):
    path = os.pathsep.join(filter(None, [str(ROOT), os.environ.get("PYTHONPATH", "")]))
    env = {**os.environ, "PYTHONPATH": path}
    return subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; from hubclient import cli; sys.exit(cli.main())",
        ]
        + list(arguments),
        capture_output=True,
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
