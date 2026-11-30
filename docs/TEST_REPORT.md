# Implementation and test report

Development branch: `codex/django-resale-manager`. All authored code, migrations, tests, and commits are in the Django repository. The local Sell Hub reference remained on its original branch and commit. [Source and license map](REFERENCE_CODE_MAP.md)

## Milestones

1. Audited the Next.js frontend, API routes, SQLite schema, authentication, adapters, worker and test assertions. Created the Django settings, versioned schema and deployment baseline.
2. Implemented inventory and secured photo storage, owner verification and history, comparable research, channel previews, marketplace connections, read-only eBay messaging, durable publishing and one-click delisting.
3. Exercised the phone flow, database concurrency, API response failures and the Compose stack. Added backup and restore tooling, deployment instructions, provenance, and screenshots.

## Verification

| Test surface | Mode | Result |
|---|---|---|
| Django and PostgreSQL | Local PostgreSQL 14, pytest-django | 23 tests passed, including concurrent sale registration, re-entrant operations, private media, CSRF, and revision invalidation. |
| Photo wizard | Chrome and WebKit with a 430 × 932 touch viewport, real CC0 upload, local Django server | Both browsers passed the flow. Coverage included sign-in, upload, owner review, manual USD pricing, per-channel preview approval, assisted registration, eBay fixture publication, sale/delisting, and HTMX inventory filtering. |
| Direct providers | HTTP fixtures for eBay, Reverb, Etsy | US inventory/offer validation, shop/SKU checks, Etsy photo upload, independent activation/read-back, ending, retry after uncertain responses, and recovery after a worker lease expires. |
| Public pricing | Live, unauthenticated Reverb GETs | Generic cymbal searches returned HTTP 200 and exposed distinct `live` and `sold` listing states. No marketplace writes or accounts were involved. |
| Vision | Structured local fixture and real upload in browser | Low-confidence identity stayed unknown and required owner review. No live OpenAI request was exercised. |
| Compose | Isolated Docker project with PostgreSQL 17, Redis, Gunicorn, worker and beat | Clean migration, healthy web/database/broker, and a stored job picked up by the live worker. |
| Backup and restore | Isolated Compose services and a separate restore database | Database and media checksums matched, the restored probe item was present and one restored photo matched its stored SHA-256 digest. |
| Proxmox deployment tools | Isolated Docker Desktop projects with Caddy internal TLS and PostgreSQL 17 | Verified installer prompts and owner creation, HTTPS, signed photo delivery, worker recovery, backup restore, and a Git-bundle upgrade that preserved settings, TLS trust, inventory and photos. The public TLS configuration passed validation. Guest and public DNS verification remain open in the [release checklist](RELEASE_CHECKLIST.md). |
| Provider sandbox and live seller writes | No credentials or seller authorization | Pending. No actual listings were published or withdrawn. The browser screenshots exercise the sandbox configuration with local HTTP fixtures. |

## Screenshots

Screenshots show local test data. The eBay marketplace response and OfferUp registration are test fixtures.

- [Photo upload](screenshots/01-photo-upload.png)
- [Owner confirmation](screenshots/02-owner-confirmation.png)
- [Comparable pricing](screenshots/03-pricing.png)
- [Marketplace previews](screenshots/04-marketplaces.png)
- [Partial delisting](screenshots/05-delisting.png)
- [Inventory](screenshots/06-inventory.png)

## Remaining limits

| Area | Current boundary |
|---|---|
| eBay, Reverb and Etsy seller writes | Local contract coverage. Credentialed sandbox and production validation remain pending. eBay requires a US location and business policies already configured in Seller Hub. The listing provider can require extra category-specific details where the current editor has no fields. |
| Inbox | eBay incoming messages only where seller permissions allow. Facebook keeps its own inbox. |
| Sale detection | Owner action starts ending jobs. Explicit status checks can identify verified eBay and Reverb sales. Signed webhooks and continuous provider polling are absent. |
| Pricing | Reverb shows linked displayed prices for sold listings. eBay verified sold comparables require separately authorized data. Net proceeds, FX and fee estimates are unavailable. |
| Channel settings | Assisted posting uses the destination site and an owner-entered listing URL. Vinted Pro, Meta partner access and consumer browser automation are excluded. |
| Vision | OpenAI configuration and live model behavior need owner validation. Descriptions are deterministic and use approved facts. |
| Deployment | The installer supports public and internal TLS. Verification of the Proxmox guest, DNS and systemd timer is still pending. HSTS subdomain coverage and browser preload stay opt-in. |
| Legacy data | The initial database is empty. A Sell Hub SQLite data export was outside the supplied materials. |
