# Sell Hub

A self-hosted Django inventory and resale manager. Start with photos, confirm item facts, review linked pricing evidence and publish approved listings. Mark an item sold once to start withdrawals and track the marketplace checks that remain.

- [Proxmox and Docker Compose setup](docs/DEPLOYMENT.md)
- [Release checklist](docs/RELEASE_CHECKLIST.md)
- [Marketplace setup and verification](docs/MARKETPLACES.md)
- [Marketplace workflow builder and local dry runs](docs/BROWSER_WORKFLOWS.md)
- [Sell Hub feature parity](docs/SELLHUB_PORT_MATRIX.md)
- [Reference code and versions](docs/REFERENCE_CODE_MAP.md)
- [Test and implementation report](docs/TEST_REPORT.md)

## Run locally on macOS

With Python 3.13 installed (`brew install python@3.13` if needed), run this from the repository:

```sh
./dev
```

Create your local owner account when prompted, then open [Sell Hub on localhost](http://127.0.0.1:8000/). The script creates or reuses `.venv`, installs runtime dependencies, applies migrations, and starts Django with auto-reload. It uses SQLite and runs jobs in a background thread. Your database and photos persist between runs.

- If port 8000 is busy, use `SELLHUB_DEV_PORT=8001 ./dev`.
- For a Python installation outside your shell's path, use `SELLHUB_PYTHON=/path/to/python3.13 ./dev`.
- To turn on photo analysis, open **Settings → OpenAI photo recognition** and save an API key, model, and analysis limit. The launcher creates the local Django secret used to encrypt saved keys. A recognizable model or part number can trigger a separate comparable-price search after photo analysis.

Use [Docker Compose](docs/DEPLOYMENT.md) when you need PostgreSQL, Redis, worker retries, or the production deployment layout.

## Run tests

After the local environment has been set up:

```sh
.venv/bin/python -m pip install -r requirements-dev.txt
.venv/bin/python manage.py collectstatic --noinput
.venv/bin/python -m playwright install chromium
.venv/bin/python -m pytest -q
```

The database concurrency test runs when `POSTGRES_HOST` is set. The marketplace tests use local HTTP fixtures.
