# Sell Hub parity audit

Target: `seanbrown-com/sellhub` baseline `8e4abdc` (README, MIT license and gitignore only). Canonical read-only checkout: `Stathsh/sell-hub-public` at `8566344f3c852fd56dc6f0f0ad48fd3c500aee70`. The TypeScript tests were inspected without installing or running tooling in that checkout.

| Sell Hub source | Reference behavior and defects | Django target and intended coverage |
|---|---|---|
| `src/app/page.tsx`, `src/lib/dashboard.ts` | Counts inventory, active, sold, cost and potential revenue | Owner-scoped dashboard and aggregates |
| `src/components/ItemForm.tsx`, `src/lib/item-service.ts`, `src/lib/validation.ts`, `src/lib/sku.ts`, `src/db/items.ts`, `src/db/tags.ts`, `src/app/api/items/route.ts`, `src/app/api/items/[id]/route.ts` | CRUD, SKU suggestion, comma-separated tags, cost, ask, notes, arbitrary quantity and status | Photo-first CRUD, unique SKU per owner, single physical unit, managed listing and sale states |
| `src/app/inventory/page.tsx`, `src/components/InventoryTable.tsx` | Thumbnail, local title/tag search and status filter | Server-side search, status/category filters and HTMX partial |
| `src/app/inventory/[id]/page.tsx`, `src/components/MarketplacePanel.tsx` | Listing links and individual list/sync/end actions | Provider previews, approved snapshots, direct and assisted tracking with persisted verification |
| `src/db/photos.ts`, `src/lib/uploads.ts`, `src/app/api/photos/[id]/route.ts`, `src/app/api/items/[id]/photos/reorder/route.ts`, `src/app/api/uploads/[name]/route.ts` | Store, reorder, delete, serve public filenames | Validated normalized images, private reads, ordered photos and scoped delivery only for API integration |
| `src/db/schema.ts`, `src/db/types.ts`, `src/db/listings.ts`, `src/db/connections.ts`, `src/db/messages.ts` | SQLite records and migrations, singleton marketplace accounts | Django ORM, PostgreSQL constraints and owner-scoped records |
| `src/lib/auth.ts`, `src/lib/auth-guard.ts`, `src/lib/password.ts`, `src/middleware.ts`, `src/lib/crypto-box.ts` | Single app password, signed cookie, encrypted credentials | Django accounts, CSRF, HTTPS/session controls, encrypted provider tokens |
| `src/app/connections/page.tsx`, `src/app/api/oauth/[mp]/start/route.ts`, `src/app/api/oauth/[mp]/callback/route.ts`, `src/lib/oauth.ts`, `src/lib/connection-service.ts` | Connect/refresh/disconnect eBay and Etsy by OAuth, account registry, Facebook cookie import | Backend OAuth/PKCE where documented, PAT for Reverb, no browser cookie import |
| `src/lib/marketplaces/ebay.ts` | Inventory/offer publication; auto-created AU shipping policies, AUD, fabricated required aspects, fixed used condition; withdrawal/readback | Explicit US location/policies, approved category-specific values, validated remote state |
| `src/lib/marketplaces/etsy.ts` | Hard-codes maker, made-to-order and taxonomy; doesn't upload photos; treats unrecognized status as active | Verified shop, eligibility, photo upload, draft activation and explicit state mapping |
| `src/lib/marketplaces/facebook.ts`, `fb-worker/post.mjs`, `fb-worker/server.mjs`, `src/lib/facebook/import-service.ts` | Arbitrary page URL can yield a timestamp remote ID; status always active, ending is a no-op | Owner-assisted posting, exact listing URL, owner-reported completion |
| `src/lib/listing-service.ts`, `src/app/api/listings/[id]/end/route.ts`, `src/app/api/listings/[id]/sync/route.ts` | Immediate upsert on publish; end marks complete even with absent ID; sold sync does not withdraw other listings | Database-backed outbox and item-level freeze, verified remote operations and persistent manual checklist |
| `src/lib/inbox-service.ts`, `src/lib/inbox/ebay-inbox.ts`, `src/lib/inbox/facebook-inbox.ts`, `src/app/inbox/`, `fb-worker/inbox.mjs`, `fb-worker/thread.mjs` | eBay message headers then batched bodies; Facebook scraped inbox and history; no replies | eBay read-only where authorized, no scraping of Facebook messages |
| `Dockerfile`, `docker-compose.yml`, `README.md`, `docs/CONNECT-EBAY-ETSY.md` | Next.js, SQLite, persistent uploads, optional reverse proxy, Playwright worker | Django/Gunicorn, PostgreSQL, Redis, Celery, private media and backup |
| `tests/db/`, `tests/lib/`, `tests/fb-worker/`, `tests/smoke.test.ts` | Models, auth, photos, mocked adapters, inbox parser, Facebook row parsing, dashboard calculations | pytest-django and mocked HTTP contract coverage. Facebook parsing intentionally outside the supported workflow. |


## Implementation and verification

| Area | Django implementation | Status and coverage |
|---|---|---|
| Dashboard, search and inventory | `resale/views.py`, `resale/forms.py`, `templates/resale/dashboard.html`, `templates/resale/item_rows.html` | Ported. Owner-scoped dashboard and CSV, filters for title/SKU/tags/category/status. Browser/HX coverage. Drafts are deletable. Inventory with history is archived. |
| Item and photo management | `resale/models.py`, `resale/inventory.py`, `resale/media.py`, `templates/resale/detail.html` | Ported and hardened. Initial title/price are optional. One physical unit, encrypted marketplace credentials, photo validation, ordering, private access and time-limited API delivery. Upload, EXIF, ownership and signed delivery tests. |
| Seller connections | `resale/credentials.py`, `templates/resale/connections.html` | eBay and Etsy OAuth, Etsy PKCE, Reverb PAT with verified shop, account-specific encryption and disconnect. OAuth endpoint wiring and account setup require provider credentials for acceptance. Facebook cookie import omitted. |
| eBay and Etsy | `resale/providers/ebay.py`, `resale/providers/etsy.py`, `resale/drafts.py` | Implemented, HTTP fixtures verified. US policies, approved taxonomy, maker eligibility and photo order. The sandbox and production sellers still need end-to-end provider validation. |
| Reverb | `resale/providers/reverb.py` | New adapter. HTTP fixtures cover shop/SKU ownership, draft, activation and ending. Public research read-back verified separately. Seller writes require account-specific sandbox or live validation. |
| Facebook and other assisted channels | `resale/channels.py`, `resale/operations.py`, `templates/resale/previews.html` | Assisted. Strict item URL capture, ZIP photos/copy export and owner-confirmed ending. Facebook automation and cookie imports intentionally omitted. |
| Delisting and reconciliation | `resale/operations.py`, `resale/tasks.py`, `templates/resale/progress.html` | Implemented. Tested duplicate sale triggers on PostgreSQL, in-flight publication, independent checks, 404/timeout and manual correction. eBay sold-quantity and Reverb sold-state evidence can trigger the workflow on a status check. No background claim of complete marketplace coverage. |
| Buyer inbox | `resale/inbox.py`, `templates/resale/inbox.html` | Partial parity. eBay incoming messages use the Trading API and fixtures. Facebook history and all replies remain in the marketplace. |
| Recognition, approval and pricing | `resale/recognition.py`, `resale/pricing.py`, `resale/drafts.py`, `templates/resale/pricing.html` | Added. Photo evidence, human review, immutable approved facts, categorized prices, editable drafts and USD floor. Mocked structured AI and independently exercised public Reverb listing-state classification. |
| Deploy, export, backup | `compose.yaml`, `Dockerfile`, `deploy/backup.sh`, `docs/DEPLOYMENT.md` | Ported. PostgreSQL/Redis/Gunicorn/Celery startup and private media volume, CSV and coordinated media/database backup. No legacy database supplied. |

See [test report and remaining limits](TEST_REPORT.md).
