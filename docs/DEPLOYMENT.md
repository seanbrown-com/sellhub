# Deploy in Proxmox

Run Docker Compose inside a Linux VM or a container already configured for Docker. The stock configuration publishes only Gunicorn on a loopback port. Put an HTTPS reverse proxy on the same host, or bind to a protected LAN interface and restrict access to the proxy. PostgreSQL and Redis have no host ports.

1. Copy `.env.example` to `.env` and set ownership and mode `0600`. Set `DJANGO_SECRET_KEY` to at least 50 random characters and give PostgreSQL a separate strong password. Set the public HTTPS origin in `PUBLIC_BASE_URL`, `DJANGO_ALLOWED_HOSTS` and `DJANGO_CSRF_TRUSTED_ORIGINS`.
2. Generate `MARKETPLACE_ENCRYPTION_KEYS` with `python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())'` in a development virtualenv. Encrypt and keep a backup of deployment secrets separately from database/media backups. To rotate the Fernet key, prepend the new key and reconnect providers before removing the previous key. Django session and photo signing keys are separate.
3. Route HTTPS to `127.0.0.1:8098` on the Compose host. Replace incoming `X-Forwarded-Proto` with the proxy's actual scheme and pass the original valid Host. Allow up to 130 MB for requests with eight 16 MB images. Keep access logs free of query strings, redirect codes and signed photo delivery paths. Add a short `client_body_timeout` and upload rate limits upstream if exposed publicly.
4. Run `docker compose up -d --build --wait`, then `docker compose exec web python manage.py createsuperuser`. Sign in using the configured HTTPS hostname.
5. Verify `docker compose ps -a`, `curl -fsS http://localhost:8098/healthz/`, and `docker compose exec web python manage.py check --deploy`. Django HSTS starts at one day. Subdomain coverage and preload are explicit opt-ins and will be reported by the Django deployment check until enabled. Keep Gunicorn behind the proxy.
6. Configure providers and AI using [Marketplace setup](MARKETPLACES.md). Leave eBay in sandbox while validating the account, policies, photo delivery and read-back.

Static assets are built into the image. The media volume contains normalized JPEGs served through owner-scoped views or expiring marketplace delivery links. The reverse proxy must route signed photo requests to Django. Celery beat recovers persisted queued, pending and expired-lease operations after a restart. Run one beat service. An interrupted external write is reconciled by reading the provider rather than issuing the same write again.

## Back up and test a restore

Run `./deploy/backup.sh /var/backups/sellhub` from the Compose directory during a maintenance window. It pauses the web and worker services, captures a PostgreSQL custom-format dump and compressed media archive, verifies both archives can be read, writes checksums and restarts the services. The supplied systemd service and timer schedule the script at 03:30 host time. If the repository path differs from `/opt/sellhub`, update both paths in the service unit before installing it. Backups contain private data and encrypted credentials. Configure protected off-host storage and retention for the backup directory.

For a restore drill, start a separate Compose project with a separate port and volumes. Keep the restored worker and beat stopped so restored pending jobs cannot reach a marketplace. Create a new database, restore into that database, extract the media archive into the test media volume and verify it against the restored database. With `TEST_DB` set to the empty test database, `BACKUP` the saved directory and the shell already targeting the isolated Compose project:

```sh
(cd "$BACKUP" && sha256sum -c SHA256SUMS)
docker compose exec -T db sh -c 'pg_restore --exit-on-error --no-owner -U "$POSTGRES_USER" -d "$1"' sh "$TEST_DB" < "$BACKUP/db.dump"
docker compose run --rm --no-deps -T web tar -C /srv/media -xzf - < "$BACKUP/media.tgz"
docker compose run --rm --no-deps -e POSTGRES_DB="$TEST_DB" web python manage.py check_media
```

Check that an expected item, its photos and the last operation are present. Before a production cutover, check any recovered pending publication against the seller dashboards and verify that connection encryption keys are available. A restored database can contain old instructions to publish or withdraw.
