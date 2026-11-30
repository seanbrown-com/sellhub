# Release checklist

## Proxmox staging

- [ ] Choose a Proxmox CT or VM and DNS name. Install Sell Hub over HTTPS using the [guest runbook](DEPLOYMENT.md).
- [ ] From a client, sign in and upload a sample item photo. Verify owner access, a valid signed delivery link and rejection of an altered signature. For public hosting, repeat from outside the guest network.
- [ ] Restart worker and beat and confirm a job queued while both were down is recovered.
- [ ] Enable scheduled backups and verify a database and photo restore in a separate project.

## Deferred credentialed marketplace checks

Resume these after more of the original specification is implemented. Keep them open until the provider has confirmed the real outcomes.

- [ ] **eBay sandbox.** With authorized sandbox seller credentials and policies, publish an approved listing, independently confirm it appears on eBay, mark the item sold in Sell Hub and independently verify the offer was withdrawn.
- [ ] **Reverb sandbox.** After eBay passes, repeat the same publish, sale and verified withdrawal flow with authorized Reverb sandbox credentials.
