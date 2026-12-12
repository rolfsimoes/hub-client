"""The local registry of remotes: the file `remotes.json` in the config folder.

API pinned here:

- `registry.load(folder) -> Registry`; a missing file is an empty registry; nothing is written.
- `registry.save(folder, reg)`; makes the folder (0700) and writes the file (0600) atomically.
- `registry.check_name(name)`; raises `RegistryError` for a name outside `[a-z0-9][a-z0-9_-]*`.
- `RegistryError(Exception)`: `str(error)` is the one line to print.
- `Registry(default=None, remotes={})` and
  `Remote(url, token, socks_host=None, socks_port=None, image=None, insecure_tls=False)`.
  Both compare by value.
- The module calls `os.replace` as an attribute of `os`, so a test can replace it.
"""

import json
import os
import stat

import pytest

from hubclient import registry

Registry = registry.Registry
RegistryError = registry.RegistryError
Remote = registry.Remote

pytestmark = pytest.mark.unit

TOKEN = "reg-test-token-1"
URL = "https://127.0.0.1:8000/user/tester/"


def _remote(**changes):
    values = {"url": URL, "token": TOKEN}
    values.update(changes)
    return Remote(**values)


def _full():
    return Registry(
        default="alpha",
        remotes={
            "alpha": _remote(),
            "beta": _remote(
                url="https://127.0.0.1:9000/user/second/",
                token="reg-test-token-2",
                socks_host="127.0.0.1",
                socks_port=1080,
                image="lab:1",
                insecure_tls=True,
            ),
        },
    )


@pytest.fixture
def folder(tmp_path):
    return tmp_path / "cfg"


@pytest.fixture
def loose_umask():
    old = os.umask(0)
    try:
        yield
    finally:
        os.umask(old)


def _write(folder, text, mode=0o600):
    folder.mkdir(mode=0o700, exist_ok=True)
    path = folder / "remotes.json"
    path.write_text(text, encoding="utf-8")
    path.chmod(mode)
    return path


def _valid_text():
    remote = {
        "url": URL,
        "token": TOKEN,
        "socks_host": None,
        "socks_port": None,
        "image": None,
        "insecure_tls": False,
    }
    return json.dumps({"version": 1, "default": "alpha", "remotes": {"alpha": remote}})


# --- load ---


def test_a_missing_file_loads_as_an_empty_registry(folder):
    loaded = registry.load(folder)

    assert loaded == Registry()
    assert loaded.default is None
    assert loaded.remotes == {}


def test_load_writes_nothing(folder):
    registry.load(folder)

    assert not folder.exists()


def test_a_saved_registry_loads_back_equal(folder):
    registry.save(folder, _full())

    assert registry.load(folder) == _full()


def test_load_reads_the_documented_file_format(folder):
    _write(folder, _valid_text())

    loaded = registry.load(folder)

    assert loaded.default == "alpha"
    assert loaded.remotes == {"alpha": _remote()}


def test_a_remote_has_the_documented_defaults():
    remote = Remote(url=URL, token=TOKEN)

    assert remote.socks_host is None
    assert remote.socks_port is None
    assert remote.image is None
    assert remote.insecure_tls is False


# --- save: modes, content, atomic write ---


def test_save_makes_the_folder_0700_and_the_file_0600_with_a_loose_umask(folder, loose_umask):
    registry.save(folder, _full())

    assert stat.S_IMODE(folder.stat().st_mode) == 0o700
    assert stat.S_IMODE((folder / "remotes.json").stat().st_mode) == 0o600


def test_save_makes_missing_parent_folders_private(tmp_path, loose_umask):
    nested = tmp_path / "a" / "b" / "cfg"

    registry.save(nested, _full())

    assert stat.S_IMODE(nested.stat().st_mode) == 0o700
    assert stat.S_IMODE((nested / "remotes.json").stat().st_mode) == 0o600


def test_a_second_save_keeps_the_file_0600(folder, loose_umask):
    registry.save(folder, _full())
    registry.save(folder, Registry())

    assert stat.S_IMODE((folder / "remotes.json").stat().st_mode) == 0o600


def test_the_file_is_json_with_version_1(folder):
    registry.save(folder, _full())

    data = json.loads((folder / "remotes.json").read_text(encoding="utf-8"))

    assert data["version"] == 1
    assert data["default"] == "alpha"
    assert set(data["remotes"]) == {"alpha", "beta"}
    assert data["remotes"]["beta"] == {
        "url": "https://127.0.0.1:9000/user/second/",
        "token": "reg-test-token-2",
        "socks_host": "127.0.0.1",
        "socks_port": 1080,
        "image": "lab:1",
        "insecure_tls": True,
    }


def test_an_empty_registry_has_no_default_in_the_file(folder):
    registry.save(folder, Registry())

    data = json.loads((folder / "remotes.json").read_text(encoding="utf-8"))

    assert data["version"] == 1
    assert data["default"] is None
    assert data["remotes"] == {}


def test_save_leaves_no_temporary_file(folder):
    registry.save(folder, _full())
    registry.save(folder, Registry(default="alpha", remotes={"alpha": _remote()}))

    assert sorted(path.name for path in folder.iterdir()) == ["remotes.json"]


def test_the_temporary_file_is_0600_before_the_rename(folder, loose_umask, monkeypatch):
    seen = []
    real = os.replace

    def spy(source, target, *args, **kwargs):
        seen.append(stat.S_IMODE(os.stat(source).st_mode))
        return real(source, target, *args, **kwargs)

    monkeypatch.setattr(os, "replace", spy)

    registry.save(folder, _full())

    assert seen == [0o600]


def test_a_failed_write_keeps_the_old_file_and_leaves_no_temporary_file(folder, monkeypatch):
    registry.save(folder, _full())
    before = (folder / "remotes.json").read_bytes()

    def broken(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", broken)

    with pytest.raises((OSError, RegistryError)):
        registry.save(folder, Registry())

    assert (folder / "remotes.json").read_bytes() == before
    assert sorted(path.name for path in folder.iterdir()) == ["remotes.json"]


def test_a_save_that_changes_nothing_leaves_the_mtime(folder):
    registry.save(folder, _full())
    path = folder / "remotes.json"
    os.utime(path, ns=(1_000_000_000_000_000_000, 1_000_000_000_000_000_000))

    registry.save(folder, _full())

    assert path.stat().st_mtime_ns == 1_000_000_000_000_000_000


def test_a_save_that_changes_something_replaces_the_file(folder):
    registry.save(folder, _full())
    path = folder / "remotes.json"
    os.utime(path, ns=(1_000_000_000_000_000_000, 1_000_000_000_000_000_000))
    changed = _full()
    changed.default = "beta"

    registry.save(folder, changed)

    assert path.stat().st_mtime_ns != 1_000_000_000_000_000_000
    assert registry.load(folder).default == "beta"


# --- load: refusals ---


def test_a_file_that_is_not_json_is_refused(folder):
    _write(folder, '{"version": 1, "remotes": {"a": {"token": "' + TOKEN)

    with pytest.raises(RegistryError) as caught:
        registry.load(folder)

    assert "\n" not in str(caught.value)
    assert TOKEN not in str(caught.value)


@pytest.mark.parametrize("version", [0, 2, "1", None])
def test_another_version_is_refused(folder, version):
    data = json.loads(_valid_text())
    data["version"] = version
    _write(folder, json.dumps(data))

    with pytest.raises(RegistryError):
        registry.load(folder)


def test_a_file_without_a_version_is_refused(folder):
    _write(folder, json.dumps({"default": None, "remotes": {}}))

    with pytest.raises(RegistryError):
        registry.load(folder)


@pytest.mark.parametrize("text", ["[]", "null", '"x"', "7"])
def test_a_file_that_is_not_an_object_is_refused(folder, text):
    _write(folder, text)

    with pytest.raises(RegistryError):
        registry.load(folder)


@pytest.mark.parametrize(
    "change",
    [
        lambda data: data.update(remotes=[]),
        lambda data: data["remotes"]["alpha"].pop("url"),
        lambda data: data["remotes"]["alpha"].pop("token"),
        lambda data: data["remotes"]["alpha"].update(url=7),
        lambda data: data["remotes"]["alpha"].update(socks_port="1080"),
        lambda data: data["remotes"]["alpha"].update(insecure_tls="yes"),
        lambda data: data["remotes"].update(Bad_Name=data["remotes"]["alpha"]),
    ],
)
def test_a_bad_shape_is_refused(folder, change):
    data = json.loads(_valid_text())
    change(data)
    _write(folder, json.dumps(data))

    with pytest.raises(RegistryError) as caught:
        registry.load(folder)

    assert "\n" not in str(caught.value)
    assert TOKEN not in str(caught.value)


@pytest.mark.parametrize("mode", [0o640, 0o604, 0o660, 0o606, 0o644, 0o666, 0o620, 0o602])
def test_a_file_with_a_group_or_other_bit_is_refused(folder, mode):
    _write(folder, _valid_text(), mode=mode)

    with pytest.raises(RegistryError) as caught:
        registry.load(folder)

    assert "\n" not in str(caught.value)
    assert TOKEN not in str(caught.value)


@pytest.mark.parametrize("mode", [0o600, 0o400])
def test_a_private_file_is_accepted(folder, mode):
    _write(folder, _valid_text(), mode=mode)

    assert registry.load(folder).default == "alpha"


def test_a_symlink_is_refused_even_when_its_target_is_private(folder, tmp_path):
    target = tmp_path / "elsewhere.json"
    target.write_text(_valid_text(), encoding="utf-8")
    target.chmod(0o600)
    folder.mkdir(mode=0o700)
    os.symlink(target, folder / "remotes.json")

    with pytest.raises(RegistryError):
        registry.load(folder)


def test_a_file_owned_by_another_user_is_refused(folder, monkeypatch):
    path = _write(folder, _valid_text())
    other = path.stat().st_uid + 1
    monkeypatch.setattr(os, "geteuid", lambda: other)
    monkeypatch.setattr(os, "getuid", lambda: other)

    with pytest.raises(RegistryError) as caught:
        registry.load(folder)

    assert "\n" not in str(caught.value)


def test_a_fifo_is_refused_and_does_not_hang(folder):
    folder.mkdir(mode=0o700)
    os.mkfifo(folder / "remotes.json", 0o600)

    with pytest.raises(RegistryError) as caught:
        registry.load(folder)

    assert "\n" not in str(caught.value)


def test_a_refused_file_is_left_as_it_was(folder):
    path = _write(folder, _valid_text(), mode=0o644)

    with pytest.raises(RegistryError):
        registry.load(folder)

    assert stat.S_IMODE(path.stat().st_mode) == 0o644
    assert path.read_text(encoding="utf-8") == _valid_text()


# --- save: the folder ---


def test_save_sets_an_existing_loose_folder_to_0700(folder):
    folder.mkdir(mode=0o755)
    folder.chmod(0o755)

    registry.save(folder, _full())

    assert stat.S_IMODE(folder.stat().st_mode) == 0o700
    assert registry.load(folder) == _full()


def test_save_refuses_a_folder_owned_by_another_user(folder, monkeypatch):
    folder.mkdir(mode=0o700)
    other = folder.stat().st_uid + 1
    monkeypatch.setattr(os, "geteuid", lambda: other)
    monkeypatch.setattr(os, "getuid", lambda: other)

    with pytest.raises(RegistryError) as caught:
        registry.save(folder, _full())

    assert "\n" not in str(caught.value)
    assert os.listdir(folder) == []


# --- save: refusals ---


def test_save_refuses_a_remote_name_outside_the_rule(folder):
    bad = Registry(default=None, remotes={"Bad Name": _remote()})

    with pytest.raises(RegistryError):
        registry.save(folder, bad)

    assert not (folder / "remotes.json").exists()


# --- names ---


@pytest.mark.parametrize("name", ["a", "a1", "0x", "a-b_c", "hub-2", "9", "z" * 40])
def test_a_good_name_is_accepted(name):
    registry.check_name(name)


@pytest.mark.parametrize(
    "name",
    ["", "-a", "_a", "A", "aB", "a b", "a/b", "a.b", "a:b", "é", "a\n", "\na", "../a", " a"],
)
def test_a_bad_name_is_refused_with_one_line(name):
    with pytest.raises(RegistryError) as caught:
        registry.check_name(name)

    assert "\n" not in str(caught.value)
    assert str(caught.value)


def test_registry_error_is_an_exception_with_a_message():
    assert issubclass(RegistryError, Exception)
    assert str(RegistryError("one line")) == "one line"
