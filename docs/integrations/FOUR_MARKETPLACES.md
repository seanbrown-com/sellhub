# Vinted, Mercari, Poshmark and Depop

## Implementation delta

| Area | Existing Sell Hub implementation | Initial implementation |
| --- | --- | --- |
| Inventory and identity | `Item`, `ListingDraft`, `Listing`, approved revisions and per-marketplace fields | Reuse all four records. Guide the seller through condition, category, measurements and delivery without changing the canonical item. |
| Publication and reconciliation | `Operation`, audit events, sale state and manual ending jobs | Create an idempotent handoff before the seller leaves Sell Hub. Keep a pending listing until the seller confirms the exact public URL and price or confirms the attempt produced no listing. |
| Photos | `photo_manifest.approve_photos`, `file_payloads` and the signed-in asset download | Export the exact approved JPEGs in inventory order. The seller uploads the individual files on the marketplace and checks its photo order and completion. |
| Browser and access | Self-hosted viewer, encrypted sessions, scoped account permissions and a reusable fixture upload adapter | Use links to the official seller surfaces and keep all preparation, audit and reconciliation in Sell Hub. Leave authenticated automation unconfigured for these destinations. |
| Deployment | Django, Celery, PostgreSQL and Docker Compose | Normal upgrade. Existing sessions and listings retain their schema. No new service, migration, marketplace credential or paid connector is needed for the handoff. |

The Django checkout is the implementation repository. The local Sell Hub reference was read separately and has no ready connector for these four marketplaces. The changes use Sell Hub's existing logic. No upstream source was copied.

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

## Try the handoff

1. In an item with confirmed facts, pricing and photos, use **Edit preview** for any marketplace-specific changes. Select your destinations and choose **Start manual posting**. The button becomes **Publish and start manual posting** when you add API listings. If you select any browser listings, choose **Preview selected**, then **Publish**.
2. Each guided marketplace gets a pending card under **Marketplace listings**. Open its seller composer, copy the reviewed fields, and expand the photo ZIP to upload the numbered JPEGs.
3. Check the live listing in your seller account. Paste its public URL into Sell Hub and confirm the asking price. If the submission is uncertain, leave the attempt pending until you've checked your account. The active status is labeled as owner reported.
4. Use **Record marketplace status** on a linked listing. A seller-confirmed sale opens removal tasks for the other listings. Open an exact listing from its task and confirm removal only after checking its marketplace status.

Use `pytest tests/test_guided_marketplaces.py tests/test_workflow.py` for the Django regression tests. The tests cover approved copy and ordered photos, duplicate submissions, tenant boundaries, late confirmation after a sale and preservation of unknown outcomes. Existing browser fixture tests exercise upload completion independently. Real offer eligibility, browser form filling, remote inventory sync and marketplace verification are still open for each site. Test Vinted US and Mercari first with permitted accounts, then Poshmark reconciliation and Depop own-listing import. Test a real listing from each account and confirm its URL and status before enabling any permitted automated operation. For rollback, use the standard release procedure. An earlier release still exposes the underlying listing rows and manual ending records.
