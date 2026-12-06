# Vinted, Mercari, Poshmark and Depop

## Implementation delta

| Area | Existing Sell Hub implementation | Initial implementation |
| --- | --- | --- |
| Inventory and identity | `Item`, `ListingDraft`, `Listing`, approved revisions and per-marketplace fields | Reuse all four records. Guide the seller through condition, category, measurements and delivery without changing the canonical item. |
| Publication and reconciliation | `Operation`, audit events, sale state and manual ending jobs | Create an idempotent handoff before the seller leaves Sell Hub. Keep a pending listing until the seller confirms the exact public URL and price or confirms the attempt produced no listing. |
| Photos | `photo_manifest.approve_photos`, `file_payloads` and the signed-in asset download | Transfer approved JPEGs in inventory order to the selected marketplace file chooser. Review the marketplace's upload result. The original ZIP handoff is also available. |
| Browser and access | Self-hosted viewer and scoped account permissions | Open a private composer per seller and listing attempt. Use saved field labels or fill individual fields, then review and submit in the browser. |
| Deployment | Django, Celery, PostgreSQL and Docker Compose | Add the browser composer overlay to enable preparation. No schema migration or paid connector is needed. |

The local Sell Hub reference was read separately. The changes use the Django app's existing logic. No upstream source was copied.

## Marketplace readiness

| Channel | Available workflow | Automation boundary |
| --- | --- | --- |
| Vinted US | US-domain seller handoff with category, brand, size, color, condition and parcel notes. The composer redirects signed-out users to US English sign-in. The seller confirms the published URL. | The US terms restrict external tools unless authorized. The authenticated form and private-client compatibility still need a permitted seller trial. [US composer](https://www.vinted.com/items/new) · [US terms](https://www.vinted.com/terms-and-conditions) |
| Mercari US | Web seller handoff with the approved photos, condition and shipping notes. Seller can link an existing listing to a confirmed item. | The US policy restricts automated access and extraction. [Prohibited conduct](https://www.mercari.com/us/help_center/topics/listing/policies/prohibited-conduct/) · [Creating a listing](https://www.mercari.com/us/help_center/topics/listing/guides/creating-a-listing/) |
| Poshmark | Web seller handoff and individual listing registration. The seller can record sold or removed after checking the listing. | The terms restrict automated collection. Check Poshmark’s web eligibility in your account. [Terms](https://poshmark.com/terms) · [How to list](https://support.poshmark.com/s/article/894455911?language=en_US) |
| Depop | Web Selling Hub handoff and individual own-listing registration. The seller can report a sale or removal. | The terms restrict automated access and scraping. Use your own listing copy and photos. [Terms](https://depophelp.zendesk.com/hc/en-gb/articles/360001773148-Terms-of-Service) · [Listing on web](https://depophelp.zendesk.com/hc/en-gb/articles/8608273715217-Listing-on-web) |

## Source review

| Reference | License observed | Relevant code and limitation |
| --- | --- | --- |
| [vinted-mcp](https://github.com/figurophobia/vinted-mcp/tree/95233e41febe) | MIT | `vinted_mcp/client.py` separates photo IDs from draft and item writes. The client and automation tests cover internal endpoints. The interface does not establish Vinted US seller authorization. |
| [vinted-automation](https://github.com/StefanoPisciotta/vinted-automation/tree/c8d76ebf27c2) | MIT | `vinted_auto/vinted_uploader.py` leaves Publish to the seller and observes navigation. Its selectors and best-effort branches are reference material. |
| [mcp-mercari](https://github.com/markswendsen-code/mcp-mercari/tree/821cbd5b58b7) | No top-level license found | `src/index.ts` fills the form and stages photos, waits a fixed interval and hands over submission. The published source lacks live publication confirmation. |
| [Baum-Reseller](https://github.com/Bruiserbaum/Baum-Reseller/tree/410e35d97a14) | MIT | `app/services/mercari_service.py` and `poshmark_service.py` read seller listings and classify status. These are read references for future permitted work. |
| [resell-agent](https://github.com/wuisabel-gif/resell-agent/tree/fdf6fa4de70e) | MIT | `src/browser-automation.ts` configures upload and submission controls. Its generic flow provides no fixture or live proof for all four sites. |
| [Depop-to-Vinted-Web](https://github.com/ian-lee10/Depop-to-Vinted-Web/tree/22d126dc0ddd) | No top-level license found | `extension/depop.js` extracts listing material. It provides no verified publication or ending workflow. |
| [vinted-lister](https://github.com/mithawala/vinted-lister/tree/49f0a8ff6080) | No top-level license found | `vinted/client.py` and `vinted/lister.py` cover photo upload and item drafts over unofficial endpoints. |
| [resale-inventory](https://github.com/preston-bernstein/resale-inventory/tree/573cae85fc4c) | MIT | The four files in `lib/connectors` mark important selectors as best-effort. Use the interface and fixture ideas only. |
| [flea](https://github.com/raine/flea/tree/7edb922de772) | MIT | `extension/content.js` is a browser-side bridge. Its tests cover the bridge and CLI. US seller compatibility remains open. |
| [frogdrop](https://github.com/nowfrog/frogdrop/tree/b312a13b9043) | MIT | `renderer.js` and its IPC handlers manage Vinted draft content and local photos for assisted use. |

## Direct API investigation

The December 6 follow-up searched GitHub for publishing, inventory, and multi-marketplace projects and inspected 23 public source archives. The checks focused on executable create and upload methods, session requirements, documented test coverage, US compatibility, and the repository license.

| Marketplace | Findings |
| --- | --- |
| Vinted | [vinted-mcp](https://github.com/figurophobia/vinted-mcp/tree/95233e4) implements photo upload, draft and publication, update, pause, and delete. Its endpoint record comes from Spain, its test transport supplies Spanish fixture responses, and its standard transport impersonates Chrome to get through Cloudflare and DataDome. Its login helper can extract existing browser cookies. [vinted-lister](https://github.com/mithawala/vinted-lister/tree/49f0a8f) has similar transport and session dependencies. [andrijdavid/vinted-mcp](https://github.com/andrijdavid/vinted-mcp/tree/992d476), [vinted-mcp-cli](https://github.com/googlarz/vinted-mcp-cli/tree/a29215e), and [vinted-api-wrapper](https://github.com/Pawikoski/vinted-api-wrapper/tree/96f504c) supplied catalogue, seller, or read patterns. The official [Vinted Pro API](https://pro-docs.svc.vinted.com/) requires allowlisting. |
| Mercari US | [mercarius](https://github.com/marvinody/mercarius/tree/2f37821) implements public search and [Mercari-API](https://github.com/nicholasc861/Mercari-API/tree/e6d2094) provides item and seller reads. The Browserbase implementation and Baum-Reseller have browser preparation or inventory examples. None of these supplied a US direct publisher. Mercari offers a desktop [cross-listing importer](https://www.mercari.com/us/help_center/article/609/) for existing eBay, Poshmark and Depop listings, creating drafts for the seller to activate. |
| Poshmark | [phposh](https://github.com/michaelbutler/phposh/tree/6065450) has an MIT license and tests cookie-based inventory, order reads, and existing-item edits using recorded responses. It contains no new-listing and photo-upload pair. [joshdk/posh](https://github.com/joshdk/posh/tree/8754bd9) authenticates but lacks publishing. [kcinnick/posh](https://github.com/kcinnick/posh/tree/c6e372e) and [MB13534/poshmark](https://github.com/MB13534/poshmark/tree/8e11027) cover public reads or engagement actions. |
| Depop | [Depopped](https://github.com/akimbo7/Depopped/tree/6715536) includes a hardcoded listing mutation with a preexisting picture ID and imitates Depop's mobile client. [Depop-Python-Interface](https://github.com/githubalt/Depop-Python-Interface/tree/53e8ef7) has legacy mobile login, image upload, and product creation, with no observed license or runnable publisher fixtures. [auto-pop-monorepo](https://github.com/ruarim/auto-pop-monorepo/tree/981402a) contains reads and an existing-product refresh. [depopsy](https://github.com/zmrishh/depopsy/tree/8f9ca8b) analyzes JavaScript bundles and is unrelated to seller operations. The [official Selling API](https://partnerapi.depop.com/api-docs/concepts/authentication/) requires partner credentials. |

[Acculister](https://github.com/jennyvothreads/acculister/tree/d0d79f0) contains browser scripts. [crosslisting-website](https://github.com/kiriko00/crosslisting-website/tree/b519540) marks these integrations as planned, and [cross-list-app](https://github.com/lethaldosestudios/cross-list-app/tree/e5145eb) calls its own application backend. The latest archive of [resale-inventory](https://github.com/preston-bernstein/resale-inventory/tree/cf4fefe) still uses browser connectors and describes Depop seller selectors as guesses. None supplied a direct publisher for these four markets.

Single unauthenticated requests without browser impersonation returned these HTTP results:

| Probe | Result |
| --- | --- |
| Vinted US composer | 307 to signup |
| Vinted US internal current-user endpoint | 403 HTML |
| Mercari US composer | 403 plain text |
| Poshmark composer | 302 to login |
| Depop composer and legacy seller-info endpoint | Both 403 HTML |

All 42 upstream Vinted client and automation tests passed using the project's fake transport. Those tests cover ordered photo upload and publication payloads with mocked responses. The plain HTTP probes ran signed out. The investigation used no seller credentials, cookies, draft writes, live publication, or deletion.

## Try browser preparation

1. Deploy the new revision using the existing Compose configuration. Then append `deploy/compose.composers.yaml` to `COMPOSE_FILE` in the deployment's `.env`. Include `deploy/compose.viewer.yaml` once if the deployment does not already use the private viewer. Follow the [private viewer configuration](../BROWSER_WORKFLOWS.md) for its service key. Keep existing Compose files in their current order.
2. From the install directory, run `docker compose --env-file .env config --quiet` and `docker compose --env-file .env up -d --build --wait`.
3. Under **Settings → Browser-based integrations → Experimental browser preparation**, add a seller account for the marketplace and confirm permission to use browser preparation. **Listing Setup** saves the site's exact accessible labels for title, description and price. These can also be entered one at a time in the viewer.
4. In a confirmed item, select the marketplace and choose **Prepare browser listings**. Under **Marketplace listings**, open **Prepare in … browser**. Sign in in that viewer, then use **New listing** if the marketplace lands on a dashboard. The pilot uses a short-lived private browser and requires sign-in again after it expires. Keep the viewer open while working on the listing.
5. Use **Fill approved fields** with a saved mapping, or click a form field and choose its corresponding fill button. For photos, click the marketplace's **Add photos** control and then **Attach approved photos**. Inspect the marketplace's upload completion, order, category, condition, shipping, and any required fields. Press Publish in the marketplace only after review.
6. Return to the item and confirm the exact listing URL. The app records owner confirmation and keeps uncertain attempts pending. The manual handoff is available when a challenge, regional form, sign-in provider, single-file uploader, or required field needs a regular local browser. Automatic inventory import, remote status verification, inbox sync and delisting are not part of this pilot.

Run `pytest tests/test_seller_composers.py tests/test_guided_marketplaces.py` to test the browser integration and handoffs. The Chromium fixtures verify form scoping, challenge handling, saved labels, photo order and duplicate prevention. They exercise controlled pages and do not confirm marketplace acceptance. For rollback, remove the composer overlay from `COMPOSE_FILE` and use the standard deployment procedure. Existing listings and pending handoffs use the same records.

## Try the seller handoff

1. In an item with confirmed facts, pricing and photos, use **Edit preview** for any marketplace-specific changes. Select your destinations and choose **Start manual posting**. The button becomes **Publish and start manual posting** when you add API listings. If you select any browser listings, choose **Preview selected**, then **Publish**.
2. Each guided marketplace gets a pending card under **Marketplace listings**. Open its seller composer, copy the reviewed fields, and expand the photo ZIP to upload the numbered JPEGs.
3. Check the live listing in your seller account. Paste its public URL into Sell Hub and confirm the asking price. If the submission is uncertain, leave the attempt pending until you've checked your account. The active status is labeled as owner reported.
4. Use **Record marketplace status** on a linked listing. A seller-confirmed sale opens removal tasks for the other listings. Open an exact listing from its task and confirm removal only after checking its marketplace status.

Use `pytest tests/test_guided_marketplaces.py tests/test_workflow.py` for the Django regression tests. The tests cover approved copy and ordered photos, duplicate submissions, tenant boundaries, late confirmation after a sale and preservation of unknown outcomes. Test Vinted US and Mercari first with permitted accounts. Confirm each listing's URL and status in its seller account before enabling any further automated operation.
