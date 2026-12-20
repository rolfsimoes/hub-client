import site
import sys

import pytest

from tests.support.fake_jupyter import FakeJupyterService
from tests.support.fake_socks5 import FakeSocks5Server


@pytest.fixture(scope="session")
def fake_jupyter():
    service = FakeJupyterService(base_path="/user/test")
    service.start()
    try:
        yield service
    finally:
        service.stop()


@pytest.fixture(scope="session")
def fake_socks():
    service = FakeSocks5Server()
    service.start()
    try:
        yield service
    finally:
        service.stop()


def _forget_settings():
    """Put the settings of the package back to the file of the isolated person (no file)."""
    module = sys.modules.get("hubclient.settings")
    if module is not None:
        try:
            module.settings.configure(None)
        except Exception:  # a test may have left a wrong file in the isolated folder
            pass


@pytest.fixture(autouse=True)
def isolated_person(monkeypatch, tmp_path):
    """No test reads or writes the real files of the person who runs the tests.

    HOME and the folder of the settings are in the temporary folder of the test, and
    XDG_CONFIG_HOME is not set. What a test changes in the settings of the package is put back.
    """
    home = tmp_path / "isolated-home"
    home.mkdir()
    # A child process, such as ruff, finds the packages of the user from the real home folder.
    monkeypatch.setenv("PYTHONUSERBASE", site.getuserbase())
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.setenv("HUB_CLI_CONFIG_DIR", str(tmp_path / "isolated-config"))
    _forget_settings()
    yield
    _forget_settings()


@pytest.fixture(autouse=True)
def reset_integration_scenario(request):
    if request.node.get_closest_marker("integration") is None:
        yield
        return
    fake_jupyter = request.getfixturevalue("fake_jupyter")
    fake_socks = request.getfixturevalue("fake_socks")
    fake_jupyter.reset()
    fake_socks.reset()
    fake_jupyter.wait_idle()
    yield
    fake_jupyter.wait_idle()
    fake_socks.wait_idle()
    assert fake_jupyter.pending_tasks == []
