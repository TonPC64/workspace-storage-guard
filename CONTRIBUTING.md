# Contributing

Install [uv](https://docs.astral.sh/uv/getting-started/installation/), Git, Cargo, and `lsof`. From the repository root, run the same Python checks used by CI:

```sh
uvx --from ruff==0.14.14 ruff check .
uv run --no-project --python 3.10 --with-requirements requirements-mcp.txt python -m unittest -v
```

You can replace `3.10` with another supported Python version. CI runs the tests on macOS and Linux with Python 3.10 and 3.14, and checks Python code with Ruff. Pull requests and pushes to `main` run these checks automatically.

Tests use temporary workspaces. For manual cleanup tests, use a temporary workspace and review its allowlists before running the guard. Keep local paths, credentials, and private data out of contributions.
