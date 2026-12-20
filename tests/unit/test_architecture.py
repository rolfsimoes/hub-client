"""Architecture checks that prumo does not make: one place each (R04) and the package contract.

The tables are in `tests/architecture.toml`. The generic checks (owners, private names, internal
imports, restricted names) are in `tests/prumo/`. The package name is never hard-coded: it is
found from the imported package, so a rename needs no change here.

The package uses the standard library only. `__init__` imports nothing internal, so importing
`hubclient` loads no other module of the package.

Contract required of the package (besides the layering in the table):

- `transport`: `build_ssl_context(insecure)`, `ensure_transport(...)`; owns ssl and socket.
- `cli`: `main()` is the entry point of the `hub` command; owns argparse and getpass.
- `server`: the hub API of the user's server; imports `http` only.
- `mask`: pure text, imports nothing internal.
- `registry`: the local file of remotes; pure modules only, imports nothing internal, and is
  imported only by `cli`.
- `settings`: the options in a TOML file; owns `tomllib`, imports nothing internal, and is imported
  by `transport`, `http`, `server`, `auth` and `cli`. The rule of the folder of the files of the
  person and the defaults file are only in it.
"""

import ast
import pathlib
import sys
import tomllib

import pytest

import hubclient as package

pytestmark = pytest.mark.unit

PACKAGE_DIR = pathlib.Path(package.__file__).resolve().parent
TABLE_FILE = pathlib.Path(__file__).resolve().parents[1] / "architecture.toml"


def _modules():
    return sorted(p.stem for p in PACKAGE_DIR.glob("*.py"))


def _tree(name):
    path = PACKAGE_DIR / f"{name}.py"
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _imported_tops(name):
    """(top-level name, module text) of each absolute import of one module."""
    found = []
    for node in ast.walk(_tree(name)):
        if isinstance(node, ast.Import):
            found += [(a.name.split(".")[0], a.name) for a in node.names]
        elif isinstance(node, ast.ImportFrom) and not node.level:
            found.append((node.module.split(".")[0], node.module))
    return found


def test_http_request_line_is_serialised_only_in_http():
    others = []
    for name in _modules():
        if name == "http":
            continue
        for node in ast.walk(_tree(name)):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                if "HTTP/1.1" in node.value:
                    others.append(name)
    assert not others, f"{others} build an HTTP request line; call http.format_request_head"


def test_the_package_imports_only_the_standard_library():
    """Every top-level import, in every module, is the standard library."""
    stdlib = set(sys.stdlib_module_names)
    for name in _modules():
        for top, full in _imported_tops(name):
            assert top in stdlib, f"{name} imports {full}, which is not in the standard library"


def _is_default_transport_call(node):
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name | ast.Attribute)
        and getattr(node.func, "id", getattr(node.func, "attr", None)) == "ConnectionTransport"
    )


def test_default_transport_fallback_lives_only_in_transport():
    """transport owns choosing the default when no transport is given."""
    others = []
    for name in _modules():
        if name == "transport":
            continue
        for node in ast.walk(_tree(name)):
            branches = []
            if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.Or):
                branches = node.values
            elif isinstance(node, ast.IfExp):
                branches = [node.body, node.orelse]
            if any(_is_default_transport_call(branch) for branch in branches):
                others.append(f"{name}:{node.lineno}")
    assert not others, f"{others} fall back to a default transport; call transport.ensure_transport"


def _status_error_classes():
    """Modules defining a class named *StatusError/*HandshakeError with its own __init__."""
    found = {}
    for name in _modules():
        for node in ast.walk(_tree(name)):
            if not isinstance(node, ast.ClassDef):
                continue
            if not node.name.endswith(("StatusError", "HandshakeError")):
                continue
            if any(isinstance(n, ast.FunctionDef) and n.name == "__init__" for n in node.body):
                found.setdefault(name, []).append(node.name)
    return found


def test_status_carrying_exception_is_defined_only_in_http():
    assert _status_error_classes() == {"http": ["HttpStatusError"]}


def test_auth_imports_http_server_and_settings_only():
    table = tomllib.loads(TABLE_FILE.read_text(encoding="utf-8"))
    assert table["imports"]["auth"] == ["http", "server", "settings"]


def test_init_imports_nothing_internal():
    table = tomllib.loads(TABLE_FILE.read_text(encoding="utf-8"))
    assert table["imports"]["__init__"] == []


def _internal_imports(name):
    """The sibling modules one module imports (relative imports)."""
    found = set()
    for node in ast.walk(_tree(name)):
        if isinstance(node, ast.ImportFrom) and node.level:
            if node.module:
                found.add(node.module.split(".")[0])
            else:
                found.update(alias.name for alias in node.names)
    return found


def test_registry_is_imported_only_by_cli():
    importers = [name for name in _modules() if "registry" in _internal_imports(name)]
    assert importers == ["cli"]


def test_registry_imports_nothing_internal():
    assert _internal_imports("registry") == set()


def test_the_table_lists_registry_for_cli_only():
    table = tomllib.loads(TABLE_FILE.read_text(encoding="utf-8"))
    assert table["imports"]["registry"] == []
    assert "registry" in table["imports"]["cli"]
    others = [name for name, found in table["imports"].items() if "registry" in found]
    assert others == ["cli"]


def test_settings_owns_tomllib():
    table = tomllib.loads(TABLE_FILE.read_text(encoding="utf-8"))
    assert table["owners"]["tomllib"] == "settings"
    importers = [
        name for name in _modules() if "tomllib" in {top for top, _ in _imported_tops(name)}
    ]
    assert importers == ["settings"]


def test_settings_imports_nothing_internal():
    table = tomllib.loads(TABLE_FILE.read_text(encoding="utf-8"))
    assert table["imports"]["settings"] == []
    assert _internal_imports("settings") == set()


def test_settings_is_imported_by_every_module_that_needs_an_option_or_its_error():
    wanted = ["auth", "cli", "contents", "http", "server", "transport"]
    assert [name for name in _modules() if "settings" in _internal_imports(name)] == wanted
    table = tomllib.loads(TABLE_FILE.read_text(encoding="utf-8"))
    assert [name for name, found in table["imports"].items() if "settings" in found] == wanted


def test_registry_and_mask_do_not_import_settings():
    for name in ("registry", "mask"):
        assert "settings" not in _internal_imports(name)


def _strings(name):
    return {
        node.value
        for node in ast.walk(_tree(name))
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    }


def test_the_rule_of_the_folder_and_the_defaults_file_are_only_in_settings():
    own = {"XDG_CONFIG_HOME", "HUB_CLI_CONFIG_DIR", "config.toml", "defaults.toml", ".config"}
    others = [
        f"{name}: {text}"
        for name in _modules()
        if name != "settings"
        for text in sorted(_strings(name) & own)
    ]
    assert others == [], f"{others}: call the instance of settings"
    assert "XDG_CONFIG_HOME" in _strings("settings")
