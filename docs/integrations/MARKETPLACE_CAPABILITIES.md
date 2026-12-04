# Marketplace capabilities

The Settings support screen resolves capabilities against the signed-in owner's account, selected environment, provider scopes and OfferUp attestations. Sandbox and production use separate accounts. No external reference client is deployed.

| Marketplace | US connection and method | Publish/change/status/end | Owned inventory and sales | Inbox |
| --- | --- | --- | --- | --- |
| eBay US | Official OAuth with selected API environment | Publish, exact offer readback and withdraw. Edit in seller dashboard. | Status for tracked offers, including explicit sold quantity. | Official read, exact tracked item association. |
| Reverb | Official shop token with selected API environment | Publish, exact SKU readback and withdrawal. Edit in seller dashboard. | Scope-gated seller inventory preview, bounded pagination. | Unavailable. |
| Etsy | Official OAuth for USD shop | Eligible publication, exact shop/listing readback and deactivation. Edit in seller dashboard. | Scope-gated active listings preview. | Unavailable. |
| OfferUp | Verified seller browser session and direct web-service pilot | Browser submission after owner review. Direct mark-sold and archive for tracked listings with separate grants and independent readback. | Direct read of selling and archived listings. | Direct text reads with a separate grant. Browser mapping available. |
| Facebook Marketplace | Permission-gated OpenTabs and assisted fallback | Queue approved local-pickup posts, link exact listings, confirm visibility, and request verified deletion. | Seller inventory preview and listing IDs. | On marketplace. |
| Mercari US | Assisted | Review, publish on site, register URL, owner confirms removal. | Unavailable. | On marketplace. |
| Vinted | Assisted | Review, publish on site, register URL, owner confirms removal. | Unavailable. | On marketplace. |
| Depop | Assisted | Review, publish on site, register URL, owner confirms removal. | Unavailable pending approved partner access. | On marketplace. |
| Poshmark | Assisted | Review, publish on site, register URL, owner confirms removal. | Unavailable. | On marketplace. |
| Craigslist | Permission-gated Playwright and assisted fallback | Fill approved fields and attach approved photos in a verified seller browser. Owner chooses location and confirms publication or removal. Verify publication against the seller dashboard and public page. Verify an explicit removal notice for the tracked URL. | Unavailable. | Email. |

Credentialed acceptance for new seller inventory reads is open. The preview is requested by the owner and stores a timestamped read-only result for up to 100 listings. Missing entries carry no sale or end semantics. Production reads require explicit pilot enablement through `SELLHUB_OWNED_INVENTORY_PILOT=1`. The scope checked is `read_listings` on Reverb and `listings_r` on Etsy. Replies require an independently supported and authorized connector and remain unavailable.


Browser photo support uses the [approved manifest and completion adapter](../PHOTO_UPLOAD_IMPLEMENTATION_MAP.md). Verified upload receipts are available on the bundled fixture. OfferUp photo selection remains assisted until its actual receipt and remote photo details can be verified.
