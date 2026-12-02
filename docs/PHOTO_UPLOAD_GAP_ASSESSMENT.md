# Photo upload gap assessment

Addendum 2 extends the existing Sell Hub app after the marketplace source audit. Inventory ingestion already accepts JPEG, PNG, WebP and HEIC, corrects orientation, removes metadata and stores a private normalized JPEG. Original device bytes are not stored by the current intake design. Inventory review already controls order and revision.

The current worker mounts Django media read-only. Browser containers use private Compose networking and receive bounded file payloads. This design can use both filesystem and streaming Django storage through the same FileField interface. It does not require a public photo URL, an inventory volume mounted in Chromium, or new temporary image directories.

The prior demo and OfferUp workflows selected files, with no evidence that a provider accepted them. The new action needs a pinned manifest and a positive completion signal. OfferUp actual completion signals and limits still require a credentialed check. Existing eBay/Reverb signed delivery and Etsy API photo uploads remain separate provider-specific paths.
