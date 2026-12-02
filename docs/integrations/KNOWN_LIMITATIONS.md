# Integration limits and release gates

- Credentialed official API and OfferUp acceptance remains on the [release checklist](../RELEASE_CHECKLIST.md).
- Etsy's seller-wide read covers active listings. Reverb reads up to the first 100 returned entries in the authorized seller inventory. Both check the account and display discrepancies for owner review.
- The inbox supports existing reads. Reply sending, outbound approval automation, partner API access and unofficial clients require verified access and account-scoped provider contracts.
- Missing pages, ambiguous writes and unsupported providers retain the existing pending or assisted cleanup paths.
- Install or upgrade with the [guest runbook](../DEPLOYMENT.md). Reuse the existing encrypted credentials, private viewer network and worker. Reverb Sandbox inventory previews require a matching token scope. To opt into credentialed production preview testing for Reverb or Etsy, set `SELLHUB_OWNED_INVENTORY_PILOT=1` and recreate the web/worker services.
