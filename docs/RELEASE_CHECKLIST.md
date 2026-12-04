# Release checklist

## Proxmox staging

- [ ] Choose a Proxmox CT or VM and DNS name. Install Sell Hub over HTTPS using the [guest runbook](DEPLOYMENT.md).
- [ ] From a client, sign in and upload a sample item photo. Verify owner access, a valid signed delivery link and rejection of an altered signature. For public hosting, repeat from outside the guest network.
- [ ] Restart worker and beat and confirm a job queued while both were down is recovered.
- [ ] Enable scheduled backups and verify a database and photo restore in a separate project.

## OfferUp browser pilot

- [ ] Use the authorized seller to verify the public profile, encrypted session recovery, and permitted sign-in flow through the private viewer.
- [ ] Use a specifically approved test item to check the live form, photo upload, owner submission, exact listing URL, seller identity and independent price readback. Reuse the saved field labels on a subsequent draft.
- [ ] Check live status and verify an approved price change and removal where the tracked page exposes seller and listing status. Test the manual closure path when marketplace evidence is unavailable.
- [ ] With separate inbox permission, confirm the desktop inbox exposes stable identifiers and timestamps. Import an authorized test conversation twice, then verify reconnect and pause behavior.

## OfferUp direct seller access

- [ ] With separate seller permission, verify direct selling and archived inventory reads against the same account in OfferUp. Sync an authorized inbox conversation twice and check deduplication and listing association.
- [ ] On an approved test listing, confirm **Mark sold on OfferUp** and **Archive on OfferUp** with fresh marketplace readback. Exercise direct archive from Sell Hub sale cleanup and verify that an uncertain result does not dispatch a second write.

## Craigslist browser

- [ ] In the authorized seller account, verify the seller and resume the saved session. Prepare an approved test item with the intended category, location, and cover photo. Publish in the viewer and verify the exact public link in Sell Hub.
- [ ] Remove that listing from the Craigslist account and verify its removal in Sell Hub. Check that a generic error or missing page leaves the listing unverified.

## Facebook OpenTabs

- [ ] In the authorized seller profile, link from the Selling tab, compare exact seller inventory IDs, and verify a different seller session is rejected.
- [ ] Publish a specifically approved local-pickup test item. Check the location and currency before submission, confirm buyer visibility, then explicitly approve deletion and verify its exact receipt and absence from Selling.

## Deferred credentialed marketplace checks

Resume these after more of the original specification is implemented. Keep them open until the provider has confirmed the real outcomes.

- [ ] **eBay sandbox.** With authorized sandbox seller credentials and policies, publish an approved listing, independently confirm it appears on eBay, mark the item sold in Sell Hub and independently verify the offer was withdrawn.
- [ ] **Reverb sandbox.** After eBay passes, repeat the same publish, sale and verified withdrawal flow with authorized Reverb sandbox credentials.
