# hub-client

A small client for the JupyterHub and Jupyter Server APIs, with the `hub` command.

## Install

```bash
pip install hub-client
```

Python 3.11 or newer is needed.

## Status

Early. The API client layer is in place. The command grammar comes later, so `hub` has no
subcommands yet.

## Rule

The package uses the Python standard library only. It has no runtime dependencies.

## Development

```bash
pip install -e ".[test]"
python3 -m pytest -q
```

Unit tests only: `python3 -m pytest -m unit -q`. They include `ruff check` and
`ruff format --check`.

The same checks run in `.github/workflows/check.yml` before every release.
