# Contributing to Huginn

## Set up

You need Python 3.11.5 or newer and [uv](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/Null-Phnix/Huginn.git
cd Huginn
uv sync --locked --extra dev
uv run playwright install chromium
uv run huginn --version
```

StarSearch, the browser daemon, is not public yet. The tests do not need it:
they use a fake one.

## Run the checks

These are the checks CI runs, on Python 3.11 and 3.13:

```bash
uv run ruff check .
uv run pytest --timeout=30 -x -q --tb=short --ignore=tests/test_integration.py
uv run python scripts/generate_openapi.py
git diff --exit-code -- docs/openapi.json docs/openapi.yaml
```

Run `pytest` without a path. It then takes both `tests/` and `huginn/tests/`.
Tests marked `network` are left out. Run them with `uv run pytest -m network`.

One file: `uv run pytest tests/test_browser.py -v`

When you change an endpoint or a model, commit the two generated OpenAPI files
too.

## Change a dependency

Edit `pyproject.toml`, then run `uv lock` and commit `uv.lock`. CI and the
Docker image refuse a lock file that does not fit.

## Open a pull request

1. Fork the repository and make a branch from `main`.
2. Add or change tests for the code you touch.
3. Run the checks above.
4. Open the pull request against `main` and fill in the template.

Keep one concern to one pull request.

## Report a bug

Look through the [issues](https://github.com/Null-Phnix/Huginn/issues) first.
Then use the bug report template. Take keys, tokens and private addresses out of
what you paste.

## Code of conduct

This project follows the [Contributor Covenant](https://www.contributor-covenant.org/version/2/1/code_of_conduct/).
Report unacceptable behaviour to the maintainers through GitHub issues.
