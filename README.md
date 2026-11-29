# Sell Hub

A self-hosted Django inventory and resale manager. Start with photos, confirm item facts, review linked pricing evidence and publish approved listings. Mark an item sold once to start withdrawals and track the marketplace checks that remain.

- [Proxmox and Docker Compose setup](docs/DEPLOYMENT.md)
- [Marketplace setup and verification](docs/MARKETPLACES.md)
- [Sell Hub feature parity](docs/SELLHUB_PORT_MATRIX.md)
- [Reference code and versions](docs/REFERENCE_CODE_MAP.md)
- [Test and implementation report](docs/TEST_REPORT.md)

## Run locally

```sh
python3.13 -m venv .venv
. .venv/bin/activate
pip install -r requirements-dev.txt
python manage.py migrate
python manage.py createsuperuser
python manage.py collectstatic --noinput
CELERY_TASK_ALWAYS_EAGER=1 DJANGO_DEBUG=1 python manage.py runserver
```

Open http://localhost:8000 and sign in. SQLite and eager tasks are for local development. Compose runs PostgreSQL, Redis, a Celery worker and a scheduler. Production workers keep provider jobs and their evidence in PostgreSQL.

```sh
python -m playwright install chromium
pytest -q
```

The database concurrency test runs when `POSTGRES_HOST` is set. The marketplace tests use local HTTP fixtures. Use the marketplace setup guide to configure sandbox or live seller accounts.
