# Development

```bash
git clone https://github.com/rolfsimoes/hub-client
cd hub-client
pip install -e ".[test]"
python3 -m pytest -q
```

The unit tests alone are faster. They include `ruff check` and `ruff format --check`:

```bash
python3 -m pytest -m unit -q
```

The integration tests use a local hub, a local Jupyter server and a local proxy. No test needs a real
hub.

The package uses only the standard library of Python. It has no runtime dependencies, and a change
must keep it that way.

The same checks run in `.github/workflows/check.yml` before every release.
