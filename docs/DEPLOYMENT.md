# Deploy Sell Hub on Proxmox

The same installer runs inside a Proxmox container (CT) or VM. It asks for a DNS hostname, how to issue the TLS certificate, which ports to use, and whether to create the first owner account. It can install missing Docker prerequisites on Debian or Ubuntu. Other Linux guests can use their distribution's Docker Engine, Compose plugin, curl and OpenSSL.

## Prepare the guest

1. In Proxmox, download a Debian or Ubuntu container template and choose **Create CT**. Use an unprivileged CT, a bridged network with a fixed address or DHCP reservation, and enough storage for Docker images, item photos and backups. For a small staging guest, start with 2 vCPUs, 2–4 GB RAM and 25 GB of disk.
2. Enable **Nesting** and **keyctl** under the CT's **Options → Features** for Docker. If those settings change, stop and start the CT. Use a Debian or Ubuntu QEMU VM if the container's storage driver or security policy prevents Docker from running. To use a VM from the start, upload a Linux ISO, choose **Create VM**, install the guest OS and continue with the same commands below. [Proxmox container guide](https://pve.proxmox.com/pve-docs/chapter-pct.html), [Proxmox VM guide](https://pve.proxmox.com/pve-docs/chapter-qm.html)
3. Choose a hostname and set up its DNS before opening the site. In **internal** mode (the installer default), point a LAN DNS name such as `sellhub.home.arpa` at the guest and trust the Caddy CA on each client. In **public** mode, publish a DNS name that points to the guest's reachable address and allow incoming TCP 80 and 443 to Caddy. If a router forwards traffic, forward to the selected guest ports. Internal TLS works for staging on your network. Marketplace-hosted photo fetching requires a publicly reachable HTTPS URL trusted by the provider. [Caddy automatic HTTPS](https://caddyserver.com/docs/automatic-https)

Use the guest console or SSH. On a minimal Debian or Ubuntu image, install Git and the OS certificate store as root (or with `sudo`):

```sh
apt-get update
apt-get install -y git ca-certificates
```

## Install

Clone `main` into `/opt/sellhub` from a remote that has it, or transfer it as a Git bundle. Use an account that owns the checkout and can access the guest Docker daemon. When the branch is only on your Mac, create and copy a bundle from the local Sell Hub repository:

```sh
git bundle create /tmp/sellhub-staging.bundle main
scp /tmp/sellhub-staging.bundle YOUR_GUEST:/tmp/
```

Then run in the guest:

```sh
git clone -b main /tmp/sellhub-staging.bundle /opt/sellhub
cd /opt/sellhub
./deploy/install.sh
```

The script generates private `.env` settings and separate Django, database and connection-encryption secrets. It starts PostgreSQL, Redis, Django, Celery worker and beat, and Caddy. The migration service must finish before Django starts. Caddy listens on the chosen guest ports and redirects HTTP to HTTPS. Gunicorn stays on loopback port 8098, and PostgreSQL and Redis have no host ports. If port 8098 is occupied, set a free `WEB_PORT` in `.env` and rerun the installer without arguments. The hostname and ports already in `.env` are reused on reruns.

On a fresh Debian or Ubuntu guest, the installer offers to install Docker from the official signed package repository. If you run as a non-root user and package setup succeeds but Docker access fails, grant the deployment account access according to Docker's post-install instructions, log back in, and rerun the script. If Docker itself fails in a CT, inspect `systemctl status docker` and the CT feature settings before retrying. [Docker on Debian](https://docs.docker.com/engine/install/debian/), [Docker on Ubuntu](https://docs.docker.com/engine/install/ubuntu/), [Docker post-installation](https://docs.docker.com/engine/install/linux-postinstall/)

For unattended startup, pass the hostname and TLS mode. `--install-packages` permits package installation if needed. The example uses standard ports. Set `SELLHUB_HTTP_PORT` and `SELLHUB_HTTPS_PORT` before the first run to use different ports.

```sh
./deploy/install.sh --install-packages sellhub.home.arpa internal < /dev/null
docker compose exec web python manage.py createsuperuser
```

For **internal** TLS, copy the root certificate to the devices where you will open Sell Hub and import it into the appropriate trust store. Export the public certificate from the guest:

```sh
docker compose exec -T proxy cat /data/caddy/pki/authorities/local/root.crt > /tmp/sellhub-root.crt
```

The CA private key stays in Caddy's `tls` volume. Keep that volume on upgrade. For a fresh public deployment, check external reachability from a separate network before testing provider photo delivery. Both installer modes start with eBay and Reverb configured for sandbox and no provider credentials. Configure OpenAI in **Settings → OpenAI photo recognition**.

For an existing Compose installation with an operator-managed proxy, continue using its proxy and environment settings. To switch that deployment to the bundled Caddy config, keep the existing project name and secrets, configure `COMPOSE_FILE=compose.yaml:deploy/compose.https.yaml`, `SELLHUB_HOSTNAME`, `SELLHUB_HTTP_PORT`, `SELLHUB_HTTPS_PORT`, and `SELLHUB_TLS_DIRECTIVE` (`'tls internal'` or `''`) in `.env`, and update `PUBLIC_BASE_URL`, allowed hosts and trusted CSRF origins to match. Free the Caddy ports and run `./deploy/install.sh` without arguments.

To try browser workflows on the guest, enable the [optional isolated demo browser service](BROWSER_WORKFLOWS.md#run-the-demo-on-proxmox).

## Check staging on the guest

Use a browser on a client with the appropriate certificate trust. Sign in over HTTPS, make a disposable item, and upload and reopen a JPEG. Check `docker compose ps -a` and `docker compose exec web python manage.py check --deploy`. The migration service should have exited with code 0. HSTS subdomain coverage and preload are opt-in.

### Signed photo delivery

Use the ID displayed in the disposable item's URL. Create an approved preview only for the transport check, using a photo already uploaded to that item:

```sh
ITEM_ID=YOUR_DISPOSABLE_ITEM_UUID
docker compose exec -T -e PROBE_ITEM="$ITEM_ID" web python manage.py shell --verbosity 0 -c '
import os
from django.utils import timezone
from resale.media import marketplace_photos
from resale.models import Channel, Item, ListingDraft
item = Item.objects.get(pk=os.environ["PROBE_ITEM"])
photo = item.photos.first()
draft = ListingDraft.objects.create(item=item, channel=Channel.EBAY,
    revision=item.revision, snapshot={"photo_ids": [photo.pk]}, approved_at=timezone.now())
print(marketplace_photos(draft, Channel.EBAY)[0])
'
```

Open the signed URL in a private browser session. It should return a JPEG without signing in. Change one character near the end of the token and confirm a 404. The ordinary `/photos/<id>/` URL should require sign-in. For public TLS, repeat the signed URL check from another network. Delete the disposable item through Sell Hub after the backup and restore check. This probe makes no marketplace requests.

### Worker recovery

Stop worker and beat on staging and use an itemless analysis operation to exercise recovery without sending photos to a provider:

```sh
docker compose stop beat worker
JOB=$(docker compose exec -T web python manage.py shell --verbosity 0 -c '
from uuid import uuid4
from django.contrib.auth import get_user_model
from resale.models import OperationKind
from resale.operations import enqueue
owner = get_user_model().objects.filter(is_active=True).first()
print(enqueue(owner, OperationKind.ANALYZE, f"staging-recovery-{uuid4()}").pk)
')
docker compose start worker beat
```

After one or two scheduled dispatch intervals (15 seconds each), run:

```sh
docker compose exec -T -e PROBE_JOB="$JOB" web python manage.py shell --verbosity 0 -c '
import os
from resale.models import Operation
job = Operation.objects.get(pk=os.environ["PROBE_JOB"])
print(job.state, job.attempts, job.message)
'
```

Expect `canceled 1 Item changed before this job started.` That confirms beat found the persisted job and a restarted worker processed it. Run one beat service per deployment.

## Configure and drill backups

Run `./deploy/backup.sh /var/backups/sellhub` during a maintenance window. It pauses the active web and job services, saves and validates a PostgreSQL custom-format dump and photo archive, then resumes the services it paused. Each backup includes the source revision and checksums. Run the script with an account that can write to the backup destination.

Install the supplied systemd units as root to schedule the backup at 03:30 guest time. Update `WorkingDirectory` and `ExecStart` before installing if your checkout or backup path differs. You can adjust `OnCalendar` before enabling the timer.

```sh
install -m 0644 deploy/sellhub-backup.service deploy/sellhub-backup.timer /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now sellhub-backup.timer
systemctl list-timers sellhub-backup.timer
```

Keep protected off-guest copies of the backups and `.env`. The latter contains keys needed to recover encrypted AI and marketplace credentials. If using internal TLS, a guest or volume backup can also preserve the private Caddy CA and existing client trust. Keep access to that backup restricted.

Verify a restore in a fresh Compose project on the same guest or a test guest. Use a checkout at the backup's `REVISION`. The commands start only its database and use one-off Django containers. Choose an unused project name and set `BACKUP` to the specific timestamped backup directory:

```sh
BACKUP=/var/backups/sellhub/YOUR_BACKUP_DIRECTORY
(cd "$BACKUP" && sha256sum -c SHA256SUMS)
export COMPOSE_PROJECT_NAME=sellhub-restore-check
docker compose up -d --wait db
docker compose exec -T db sh -c 'pg_restore --exit-on-error --no-owner -U "$POSTGRES_USER" -d "$POSTGRES_DB"' < "$BACKUP/db.dump"
docker compose run --rm --no-deps -T web tar -C /srv/media -xzf - < "$BACKUP/media.tgz"
docker compose run --rm --no-deps -T web python manage.py check_media
```

Confirm that the staging item is in the restored database and `check_media` verifies its photo digest. Keep worker and beat off in the restore project. Restored pending operations can contain old publish or withdrawal requests. Exit the shell or `unset COMPOSE_PROJECT_NAME` before returning to the live Compose project.

## Upgrade

Choose a reviewed commit, tag, or remote branch that descends from the installed revision. The updater fetches from `origin` and resolves branch names like `main` to the corresponding `origin` branch when it exists. Use `refs/heads/main` for an explicit local branch or `refs/tags/<tag>` for an explicit tag. The updater takes a verified backup, switches to the chosen commit, builds images, runs migrations and checks the live HTTPS health endpoint. It preserves `.env` and persists database, media and TLS volumes. The app is down during the backup and rebuild, so allow a maintenance window.

```sh
cd /opt/sellhub
./deploy/upgrade.sh origin/main /var/backups/sellhub
```

With a bundle-based installation, create and transfer a fresh bundle as above. Fetch its branch in the guest and upgrade to the fetched commit:

```sh
git fetch /tmp/sellhub-staging.bundle refs/heads/main
./deploy/upgrade.sh --no-fetch FETCH_HEAD /var/backups/sellhub
```

A failure before migration startup attempts to resume the previous application containers. Once the new deployment starts, a failure pauses the app writers for recovery. Review `docker compose logs migrate web proxy` and the printed backup path. To retry a corrected configuration at the current checkout, run `./deploy/install.sh` without arguments. For a rollback across a migration, restore the pre-upgrade backup into an isolated project and verify it against the saved `REVISION` before switching traffic. If an interrupted maintenance command leaves the lock directory, check the PID in `.sellhub-maintenance-lock/pid` and that no maintenance process is still running before removing the stale lock.

Record the guest checks and the deferred marketplace tests in the [release checklist](RELEASE_CHECKLIST.md).


## Browser photo uploads

The [browser photo guide](PHOTO_UPLOAD_IMPLEMENTATION_MAP.md) uses the existing internal Compose browser network and media volume. Keep browser ports private. Original uploads and normalized JPEGs share private media storage. Size backups and guest disk for both, and verify a restore before changing storage backends. On the bundled deployment, no separate upload staging volume or public photo endpoint is needed for the browser fixture.
