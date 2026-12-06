# Marketplace capabilities

The Settings support screen resolves capabilities against the signed-in owner's account, selected environment, provider scopes and OfferUp attestations. Sandbox and production use separate accounts. No external reference client is deployed.

| Marketplace | US connection and method | Publish/change/status/end | Owned inventory and sales | Inbox |
| --- | --- | --- | --- | --- |
| eBay US | Official OAuth with selected API environment | Publish, exact offer readback and withdraw. Edit in seller dashboard. | Status for tracked offers, including explicit sold quantity. | Official read, exact tracked item association. |
| Reverb | Official shop token with selected API environment | Publish, exact SKU readback and withdrawal. Edit in seller dashboard. | Scope-gated seller inventory preview, bounded pagination. | Unavailable. |
| Etsy | Official OAuth for USD shop | Eligible publication, exact shop/listing readback and deactivation. Edit in seller dashboard. | Scope-gated active listings preview. | Unavailable. |
| OfferUp | Verified seller browser session and direct web-service pilot | Browser submission after owner review. Direct mark-sold and archive for tracked listings with separate grants and independent readback. | Direct read of selling and archived listings. | Direct text reads with a separate grant. Browser mapping available. |
| Facebook Marketplace | Permission-gated OpenTabs and assisted fallback | Review and queue local-pickup posts from the item, confirm buyer visibility, and request verified deletion. | Linked seller inventory and listing category catalog. | On marketplace. |
| Mercari US | Experimental browser preparation | Fill approved copy and attach photos in the private viewer. The seller reviews, publishes, and confirms the exact listing URL. | Owner links listings and records sales. | On marketplace. |
| Vinted US | Experimental browser preparation | Fill approved copy and attach photos in the private viewer. The seller reviews, publishes, and confirms the exact listing URL. | Owner links listings and records sales. | On marketplace. |
| Depop | Experimental browser preparation | Fill approved copy and attach photos in the private viewer. The seller reviews, publishes, and confirms the exact listing URL. | Owner links listings and records sales. | On marketplace. |
| Poshmark | Experimental browser preparation | Fill approved copy and attach photos in the private viewer. The seller reviews, publishes, and confirms the exact listing URL. | Owner links listings and records sales. | On marketplace. |
| Craigslist | Permission-gated Playwright and assisted fallback | Select the approved subarea, posting type, and category. Fill approved fields and set reply options. Owner reviews the map and photos and confirms publication or removal. Verify publication and removal for the tracked URL. | Unavailable. | Email and CL chat. |

Credentialed acceptance for new seller inventory reads is open. The preview is requested by the owner and stores a timestamped read-only result for up to 100 listings. Missing entries carry no sale or end semantics. Production reads require explicit pilot enablement through `SELLHUB_OWNED_INVENTORY_PILOT=1`. The scope checked is `read_listings` on Reverb and `listings_r` on Etsy. Replies require an independently supported and authorized connector and remain unavailable.


Browser photo support uses the [approved manifest and completion adapter](../PHOTO_UPLOAD_IMPLEMENTATION_MAP.md). Verified upload receipts are available on the bundled fixture. OfferUp photo selection remains assisted until its actual receipt and remote photo details can be verified.
