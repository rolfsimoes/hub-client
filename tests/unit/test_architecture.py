"""Module ownership: a module owns its elements; using them means calling
the module.

Every external dependency is owned by exactly one module of the package.
The rest of the package calls that module and never imports the external
thing itself. The package name is never hard-coded: it is found from the
imported package, so a rename needs no change here.

The package uses the standard library only. `__init__` imports nothing
internal, so importing `hubclient` loads no other module of the package.

Contract required of the package (besides the layering below):

- `transport`: `build_ssl_context(insecure)`, `ensure_transport(...)`; owns
  ssl and socket.
- `cli`: `main()` is the entry point of the `hub` command; owns argparse.
"""

import ast
import pathlib
import sys

import pytest

import hubclient as package

pytestmark = pytest.mark.unit

PACKAGE = package.__name__
PACKAGE_DIR = pathlib.Path(package.__file__).resolve().parent

PURE = {
    "__future__",
    "asyncio",
    "base64",
    "collections",
    "contextlib",
    "dataclasses",
    "datetime",
    "enum",
    "functools",
    "json",
    "logging",
    "os",
    "re",
    "stat",
    "struct",
    "sys",
    "time",
    "types",
    "typing",
    "urllib",
}

OWNERS = {
    "argparse": "cli",
    "ssl": "transport",
    "socket": "transport",
}

# Exact allowed internal imports. `__init__` stands for the package itself
# (`from . import Name`).
ALLOWED_INTERNAL = {
    "__init__": set(),
    "transport": set(),
    "http": {"transport"},
    "auth": {"http"},
    "contents": {"auth", "http", "transport"},
    "cli": set(),
}

# `os` calls that start or replace a process; no module makes them.
OS_FORBIDDEN = {"system", "fork", "popen"}
OS_FORBIDDEN_PREFIXES = ("exec", "spawn")

LOOP_ONLY_IN = {
    "open_connection": "transport",
    "start_tls": "transport",
    "create_connection": "transport",
}


def _modules():
    return sorted(p.stem for p in PACKAGE_DIR.glob("*.py"))


def _tree(name):
    path = PACKAGE_DIR / f"{name}.py"
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _internal_targets(node, modules):
    """Internal modules named by an ImportFrom with level 1."""
    if node.level != 1:
        return None
    if node.module:
        return {node.module.split(".")[0]}
    return {a.name if a.name in modules else "__init__" for a in node.names}


def _facts(name):
    """Collect imports and restricted attribute uses of one module."""
    modules = set(_modules())
    tree = _tree(name)
    externals = []  # (top-level name, full dotted name)
    internals = set()
    bad_internal = []
    private_imports = []
    aliases = {}  # local alias -> "os" | internal module
    attrs = []  # (base, attr)
    loop_attrs = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                externals.append((a.name.split(".")[0], a.name))
                if a.name == "os":
                    aliases[a.asname or a.name] = "os"
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                targets = _internal_targets(node, modules)
                if targets is None:
                    bad_internal.append(f"relative import level {node.level}")
                    continue
                for target in targets:
                    if target != "__init__" and target not in modules:
                        bad_internal.append(target)
                    internals.add(target)
                if node.module:
                    for a in node.names:
                        if a.name.startswith("_"):
                            private_imports.append(f"{node.module}.{a.name}")
                else:
                    for a in node.names:
                        if a.name in modules:
                            aliases[a.asname or a.name] = a.name
                        elif a.name.startswith("_"):
                            private_imports.append(a.name)
            else:
                top = (node.module or "").split(".")[0]
                externals.append((top, node.module or ""))
                if node.module == "os":
                    for a in node.names:
                        attrs.append(("os", a.name))
                if node.module == "urllib":
                    for a in node.names:
                        externals.append(("urllib", f"urllib.{a.name}"))
        elif isinstance(node, ast.Attribute):
            if isinstance(node.value, ast.Name):
                attrs.append((node.value.id, node.attr))
            loop_attrs.add(node.attr)
    return {
        "externals": externals,
        "internals": internals,
        "bad_internal": bad_internal,
        "private_imports": private_imports,
        "aliases": aliases,
        "attrs": attrs,
        "loop_attrs": loop_attrs,
    }


def _os_attrs(facts):
    """Names used from `os`, with local aliases and `from os import ...` resolved."""
    return [attr for base, attr in facts["attrs"] if facts["aliases"].get(base, base) == "os"]


FACTS = {name: _facts(name) for name in _modules()}


def test_package_has_the_expected_modules():
    expected = set(ALLOWED_INTERNAL) - {"__init__"}
    assert expected <= set(_modules()), sorted(expected - set(_modules()))
    assert set(_modules()) == set(ALLOWED_INTERNAL), sorted(set(_modules()) ^ set(ALLOWED_INTERNAL))


@pytest.mark.parametrize("name", _modules())
def test_internal_imports_are_relative_and_exist(name):
    facts = FACTS[name]
    assert not facts["bad_internal"], f"{name}: bad internal imports {facts['bad_internal']}"
    for top, full in facts["externals"]:
        assert top != PACKAGE, f"{name}: absolute import of the package itself ({full})"


@pytest.mark.parametrize("name", _modules())
def test_external_imports_are_pure_or_owned_by_this_module(name):
    for top, full in FACTS[name]["externals"]:
        if top == "urllib":
            assert full in ("urllib.parse", "urllib") or full.startswith("urllib.parse"), (
                f"{name} imports {full}; only urllib.parse is allowed"
            )
            continue
        if top in PURE:
            continue
        owner = OWNERS.get(top)
        assert owner is not None, f"{name} imports {full}, which has no owner nor is pure"
        assert owner == name, f"{name} imports {full}, owned by {owner}; call {owner}"


@pytest.mark.parametrize("name", _modules())
def test_loop_attributes_stay_with_their_owner(name):
    for attr in FACTS[name]["loop_attrs"]:
        owner = LOOP_ONLY_IN.get(attr)
        assert owner in (None, name), f"{name} uses .{attr}(), owned by {owner}"


@pytest.mark.parametrize("name", _modules())
def test_no_module_starts_or_replaces_a_process(name):
    for attr in _os_attrs(FACTS[name]):
        assert attr not in OS_FORBIDDEN, f"{name} uses os.{attr}"
        assert not attr.startswith(OS_FORBIDDEN_PREFIXES), f"{name} uses os.{attr}"


def test_every_owners_row_is_used_by_its_owner():
    """No stale OWNERS row."""
    stale = []
    for external, owner in OWNERS.items():
        used = any(top == external for top, _ in FACTS[owner]["externals"])
        if not used:
            stale.append(f"{owner} does not use {external}")
    assert not stale, stale


def test_internal_imports_stay_within_the_allowed_set():
    for name in _modules():
        extra = FACTS[name]["internals"] - ALLOWED_INTERNAL[name]
        assert not extra, f"{name} may not import {sorted(extra)}"


def test_internal_imports_are_exactly_the_allowed_set():
    for name in _modules():
        assert FACTS[name]["internals"] == ALLOWED_INTERNAL[name], name


def test_init_and_cli_import_nothing_internal():
    assert not FACTS["__init__"]["internals"]
    assert not FACTS["cli"]["internals"]


def test_only_cli_imports_argparse():
    users = [n for n in _modules() if any(top == "argparse" for top, _ in FACTS[n]["externals"])]
    assert users == ["cli"]


@pytest.mark.parametrize("name", _modules())
def test_no_private_names_cross_module_boundaries(name):
    facts = FACTS[name]
    assert not facts["private_imports"], f"{name} imports {facts['private_imports']}"
    for base, attr in facts["attrs"]:
        owner_module = facts["aliases"].get(base)
        if owner_module in ALLOWED_INTERNAL and attr.startswith("_") and not attr.startswith("__"):
            pytest.fail(f"{name} uses private {owner_module}.{attr}")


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
    """Every top-level import, in every module, is the standard library or the package."""
    stdlib = set(sys.stdlib_module_names)
    for name in _modules():
        for top, full in FACTS[name]["externals"]:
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


def test_auth_may_import_http_and_nothing_else():
    assert ALLOWED_INTERNAL["auth"] == {"http"}
    assert FACTS["auth"]["internals"] == {"http"}
