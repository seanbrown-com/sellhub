# Reusable photo uploads

| Requirement | Implementation and evidence |
| --- | --- |
| One inventory intake | `resale/inventory.py` validates JPEG, PNG, WebP and HEIC and stores a normalized JPEG plus the original in private Django storage. Migration `0023` adds originals for new intake. Existing photos retain their normalized file. |
| Per-marketplace selections | Listing previews show selected and omitted counts and the cover. The form preserves inventory order after the cover. An approval pins ordered asset IDs, lengths, dimensions, MIME type, digests and policy revision in the existing draft snapshot. |
| Resolution and transfer | `resale/photo_manifest.py` checks item ownership through its scoped relation and verifies the approved hash and length through Django Storage. The Celery worker reads the existing media volume read-only. Chromium receives memory-bounded file payloads over the internal Playwright connection. No stage files are left on disk. |
| Recorder and editor | `upload_photos` binds `listing.approved_photos` and records a semantic action. Existing `set_files` versions use the same fixture completion validation. The editor saves new versions with input/chooser settings, constraints, completion test IDs and timeout. |
| Completion and publish gate | `resale/workflow_upload.py` applies format, dimension and size rules. Multipart intake at the bundled fixture checks exact file bytes, order and count. Positive per-file receipts must hold through the stability window. Preview, missing confirmation, rejection and partial acceptance cannot satisfy final validation. |
| Readback and reload | `resale/workflow_lifecycle.py` compares independently retrieved demo listing fields and persisted photo receipts. Migration `0022` adds receipts. A previous provider record with mismatched or absent receipts stops for reconciliation. |
| Owner recovery | Failed runs show attached and verified counts and a diagnostic code. Start a fresh, approved fixture run after resolving the issue. The worker never appends a full batch to media already present. |
| Live provider mapping | OfferUp uses the same asset resolver and private viewer transfer for assisted selection. A credentialed site signal is needed before calling it remotely uploaded. Existing eBay/Reverb signed delivery and Etsy API upload remain separate. |

## Try it

Use **Settings → Marketplace workflows** and import the bundled example or record a demo workflow. Expand **Upload photos** to edit the mode or limits. Choose a demo or approved inventory item and test **Delayed upload**, **Partial rejection**, **No confirmation**, or **Network interruption**. The run lists the real browser attachment and acknowledged counts from the fixture. Only a passing run can activate a version. Fixture approval then permits a demo listing, with a separate receipt comparison.

| Demo controls | Mode |
| --- | --- |
| Test ID `photos` | Batch file input |
| Test ID `hidden-photos` | Hidden batch input |
| Button `Add photos` | Batch file chooser |
| Button `Add one photo` | One file per chooser |

The configurable fixture maximum is 12. Sell Hub inventory supports up to eight images per item. The transport limits are 5 MiB per photo and 20 MiB per approved set. Raw originals follow the existing 16 MB intake limit and are included in private media backups. The worker processes normalized media only.

[Chromium fixture showing an acknowledged photo](screenshots/07-browser-upload-verified.png)

## Deployment and validation

Use the existing [browser Compose overlay](BROWSER_WORKFLOWS.md) and [guest runbook](DEPLOYMENT.md). Keep PostgreSQL and private media backups access-controlled. The bundled Compose deployment uses an internal network and the existing read-only media mount on the Celery worker. A separate host needs its own protected Playwright network and worker access to the configured storage backend. This deployment does not export Chromium or media access publicly.

The PostgreSQL and Chromium regression run passed 92 tests. The final scope, storage and editor checks passed another focused run of six tests. The disposable Compose stack accepted verified multipart media over its private browser connection before and after a Chromium worker restart.

Run `python manage.py check`, `python manage.py makemigrations --check --dry-run` and `python -m pytest -q` with PostgreSQL and the installed Playwright Chromium build. Targeted coverage includes `test_photo_manifest.py`, `test_workflow_upload.py`, `test_browser_workflows.py`, `test_photo_review.py` and the marketplace suites. Credentialed publisher and remote photo edit/reordering checks remain open in the [release checklist](RELEASE_CHECKLIST.md).

[Playwright file uploads](https://playwright.dev/python/docs/input#upload-files) · [Playwright file chooser](https://playwright.dev/python/docs/api/class-filechooser)
