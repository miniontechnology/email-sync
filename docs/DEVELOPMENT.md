# Development

Email Sync requires Python 3.11 or newer.

## Set up with uv

Install uv, then from the repository root:

```sh
uv sync --extra dev
```

Run the application locally with a separate data directory and password:

```sh
EMAIL_SYNC_DATA_DIR=./data EMAIL_SYNC_PASSWORD=replace-this \
  uv run uvicorn emailsync.web.app:app --host 127.0.0.1 --port 8080
```

## Set up with pip

Create and activate a virtual environment, then install the project:

```sh
python -m venv .venv
. .venv/bin/activate
python -m pip install -e '.[dev]'
```

The runtime package can also be installed without development extras using `python -m pip install
.`.

## Checks

Run the unit tests and style checks with:

```sh
uv run pytest tests/unit -q
uv run ruff check .
uv run ruff format --check .
```

Integration tests use local Docker Compose services. Read
[`tests/integration/README.md`](../tests/integration/README.md) for required ports, setup, and
commands before running them.

For dedicated-account live-provider testing and the documented test-case catalogue, see
[`TESTING.md`](TESTING.md).
