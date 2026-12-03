# Marketplace workflow builder

Open **Settings → Marketplace workflows** to inspect the example, import validated JSON, change field bindings, and save a new version. Previous versions remain available, and each test run references the version it used.

## Run a test locally

After setting up the app with `./dev`, install the development dependencies and Playwright Chromium:

```sh
.venv/bin/python -m pip install -r requirements-dev.txt
.venv/bin/python -m playwright install chromium
SELLHUB_BROWSER_WORKFLOW_DEMO=1 ./dev
```

On a Mac with a compatible Chrome installation, set `SELLHUB_BROWSER_PATH='/Applications/Google Chrome.app/Contents/MacOS/Google Chrome'` before running `./dev` to use that browser.

Sign in, save the example workflow, and select either a demo item or a priced, approved inventory item before clicking **Run dry test**. The runner fills the bundled demo form, sends the selected photos to its multipart fixture, and verifies accepted photo receipts. Expand **Upload photos** to change limits, input mode and positive completion indicators. Use the photo scenario menu to exercise delayed and incomplete uploads. [Photo upload implementation](PHOTO_UPLOAD_IMPLEMENTATION_MAP.md) Inventory runs pin the current facts, ask, floor, photo order, and checksums. If the approved inventory changes before the run, start a new test. The submit and verification steps are skipped during dry runs.

In **Field mappings**, you can limit a step to a category and normalize approved text or price formatting. Alternate category steps can target different controls. Dry runs still compare the final form to the selected item's values and count its attached photos.

To revise a locator, use **Import a revised workflow** and test the new version. Use Playwright Codegen on approved test pages to gather locator candidates, then translate the selected steps into the example JSON structure. [Playwright Codegen documentation](https://playwright.dev/python/docs/codegen)

## Record a workflow in Sell Hub

1. Connect a demo seller under **Browser accounts and demo listings**. Choose a demo item and click **Record demo workflow**.
2. Click the fields in the listing preview. Each click applies a fixture value and captures the corresponding field binding. Use **Preview** if you want it included. Captured steps appear in the order you chose.
3. Click **Publish** in the preview after capturing all fields. The recorder checks the filled form and records the publish step without submitting. Name the workflow and click **Save recorded draft**.
4. Review the recorded bindings and run a dry test with a different demo item. The draft uses that item's values. You can also revise the draft through the workflow editor.

Recordings expire after 20 minutes. Saving a draft clears its preview frames. The recorder stores an ordered list of supported controls and bindings, independent of the demo values shown in the preview. Celery Beat purges expired browser previews and session state every five minutes. Use **Discard preview** to cancel a pending demo sign-in, or revoke the account to clear its session and previews.

## Test publication and ending

Under **Browser accounts and demo listings**, add an account for **Demo marketplace**. Click **Open demo browser** to load the Playwright preview in Sell Hub. Click **Continue as demo seller** inside the preview to confirm sign-in. The runner independently checks the demo identity and saves the browser session encrypted for that account. Previews expire after five minutes, and demo sessions expire after two hours. Reopen the browser to connect again after expiry. [Playwright authentication state](https://playwright.dev/python/docs/auth)

Open a passed dry run and click **Activate tested version**. Select the connected account and approve **Publish demo listing**. A fresh browser restores the account session and submits the fixture form. A separate read of the demo marketplace record checks the listing's ID, account, and submitted fields. The run records the verification result. Repeating approval for the same test and account reuses the same publication job.

To roll back, open an earlier tested version in **Versions** and use **Roll back to version**. New publication jobs use the active version. Existing jobs retain the exact version and approval selected when they were queued.

Open **Demo listings**, then choose **End demo listing** on the intended record. The browser restores the account session, submits the exact listing ID, and the runner reads its persisted end state before displaying confirmation. These demo records are separate from inventory and real marketplace listings. Revoking the browser account deletes its saved session, clears its preview, and blocks queued actions.

## Run the demo on Proxmox

Upgrade Sell Hub to a revision containing `deploy/compose.browser.yaml` before changing `.env`. Append that file to the existing `COMPOSE_FILE` value. Keep the current port and proxy settings.

| Deployment | `COMPOSE_FILE` |
| --- | --- |
| External Nginx Proxy Manager | `compose.yaml:deploy/compose.browser.yaml` |
| Bundled Caddy | `compose.yaml:deploy/compose.https.yaml:deploy/compose.browser.yaml` |

From the deployed checkout, start the updated stack and check the browser service:

```sh
docker compose up -d --build --wait
docker compose ps browser-worker
```

Sign in to Sell Hub over HTTPS and follow the demo flow above. The application worker connects to Chromium through a private Docker network. The browser container runs as a non-root user and has no published port, app secrets, inventory volume, or database connection. The client and server use matching Playwright versions. [Playwright in Docker](https://playwright.dev/python/docs/docker)

## Scope and rollout

Browser runs are available in opted-in local development and Docker Compose deployments. The importer and runner accept the bundled demo marketplace. Chromium receives synthetic forms and fixture values, with page network requests blocked. The demo recorder supports the listing form and restores progress from the captured steps for each frame. Real seller accounts can be registered by marketplace and label and are marked **Permission review required**.

### OfferUp pilot

Register the intended OfferUp seller under **Browser accounts**. Open **OfferUp permissions** and record the actions covered by the account holder’s grant. Verify the seller session once for publishing and direct seller access. The browser handles listing creation. The direct adapter uses OfferUp’s authenticated web service for inventory, inbox, and listing actions with the same encrypted session.

Approve an OfferUp preview, choose **Prepare in OfferUp browser**, and click **Post** inside the verified seller’s viewer. Leave the posting form open. Set the title, description, and price labels and leave the optional photo label blank. Enter the intended listing city and state, with a ZIP code if needed to refine the search. **Fill approved fields and add photos** enters the approved copy, uses OfferUp’s location picker, and waits for the form to show the approved photo count. If OfferUp shows several matching locations or the city cannot be confirmed, use **Location → Edit** in the viewer, choose the location and click **Apply**, then fill the draft again. Review the photos, category, condition, and location before clicking **Post on OfferUp** in Sell Hub. It checks the intended city, approved fields, and photo count before clicking **Post item** once. You can also submit in the viewer yourself. [OfferUp desktop posting instructions](https://help.offerup.com/hc/en-us/articles/360031987592-Post-an-item-to-sell)

Use **Verify and register listing** with the visible seller link text and price label. Sell Hub reloads the listing and checks its identity, seller, title, and price before adding it to inventory. If the viewer expires, resume or reconnect the same seller and verify the existing listing. An uncertain submission stays pending and blocks another automatic post. If the seller’s OfferUp listings confirm that the attempt produced no listing, choose **Clear attempt**. Open a fresh **Post an item** dialog in the viewer and fill the draft using the previous field labels. Photo acceptance on the live marketplace still needs a credentialed check.

If OfferUp displays **Upload failed**, the thumbnails and photo count show files in the form, and the post remains unverified. When an automated action encounters a failed photo request, Sell Hub reports its hostname and whether the browser blocked it or the server rejected it. The default photo upload host is `ou-thumbor-images.s3.amazonaws.com`. The viewer allows photo PUT requests and their preflights to this exact host from the verified OfferUp posting page. If OfferUp moves uploads to a different verified hostname, set `SELLHUB_OFFERUP_UPLOAD_HOST` in the deployment `.env` to that hostname and run `docker compose up -d --force-recreate browser-viewer offerup-egress` from the deployed checkout. Share the hostname and error status when troubleshooting. Signed URLs and credentials stay in the private viewer.

### OfferUp listing cleanup and price changes

From **Browser accounts → Seller inventory**, use **Refresh seller inventory** to read the connected seller’s selling and archived listings. The preview includes up to 100 rows from each view. Missing rows carry no sale or removal status.

Open a tracked listing in Sell Hub and choose **Mark sold on OfferUp** after an OfferUp sale, or **Archive on OfferUp** to remove the listing. Each action requires its own permission and owner confirmation. Sell Hub checks the seller and resolves the public listing UUID to the numeric ID returned by OfferUp. It records a sale after a fresh listing read reports sold, and verifies an archive by reading the matching item in the seller’s archive. When an authorized archive session is available, Sell Hub’s existing sale cleanup queues an archive for open OfferUp listings. Uncertain writes stay pending for readback, and manual completion remains available after permission or session errors. [OfferUp listing changes](https://help.offerup.com/hc/en-us/articles/360032335951-Update-an-item-listing)

For a price change, approve the new ask in inventory, edit the existing OfferUp listing, and use **Verify price edit**. The stored price changes after the listing displays the same ask. The status, edit, and removal checks each use the corresponding account permission.

### Interactive seller browser

Append `deploy/compose.viewer.yaml:deploy/compose.offerup.yaml` to the existing browser-enabled `COMPOSE_FILE` on the deployed checkout. Set `SELLHUB_BROWSER_VIEWER_KEY` to a private value generated with `openssl rand -hex 32`, then rebuild the Compose stack. The viewer and OfferUp egress relay use private networks and publish no ports.

On an attested OfferUp account, open **Interactive OfferUp browser** and enter its public profile URL. Sign in by email and complete any prompts yourself. On OfferUp home or **Account Settings**, click **Verify and save session** in Sell Hub. Sell Hub checks an available **View Public Profile** link or reads the signed-in account ID from a freshly loaded OfferUp home page in the same browser session. It compares the result with the registered profile before encrypting the session. The relay accepts public HTTPS destinations on OfferUp's domain. [OfferUp desktop sign-in](https://help.offerup.com/hc/en-us/articles/360032336011-Log-in-and-out-of-your-account), [OfferUp account settings](https://help.offerup.com/hc/en-us/articles/360032335991-Update-your-account-info)

The OfferUp viewer uses a desktop viewport. To read small controls on a narrower screen, click **Full size** and scroll across the preview.

While the Sell Hub viewer tab is visible, the preview refreshes about once a second so menus and dialogs can finish animating. The refresh captures the existing browser page and leaves the session's idle timeout in effect.

When OfferUp opens a second tab, click **New tab** to see it inside the viewer. You can leave **View Public Profile** unopened during verification.

After **Restart browser** or **Resume saved session**, verify the open browser again. The picker becomes available when the viewer reports **This OfferUp browser is verified**.

Open the OfferUp posting form, click **Pick form label**, then click an input or its label in the preview. Copy the label shown above the preview into the draft preparation form. The picker collects no input values. When OfferUp requests login or shows a challenge, return to the viewer. Rate-limited checks wait before you can use that viewer again. After an uncertain post, first check your OfferUp listings and use the readback form.

The private viewer uses short-lived browser contexts. Clicks and keystrokes travel through authenticated Sell Hub endpoints, and the text field is cleared after sending. The viewer does not store screenshots, typed text, or credentials. Credentialed OfferUp verification is pending.

### Read-only OfferUp inbox

1. Record **Read inbox** permission for the intended account and verify its seller browser session. Open **OfferUp inbox setup** from **Browser accounts**.
2. Select **Use direct inbox sync**. Successful reads appear in **Buyer inbox** and repeat every 30 minutes with Celery Beat. Each refresh reads up to eight conversations and up to 40 text messages per conversation. Imports are deduplicated by seller, conversation, and message.
3. Use **Set up browser inbox mapping** when you need to switch to the viewer. Open **Inbox → View All Messages** in OfferUp and map the inbox and conversation controls. The worker reads rows with a stable ID and timezone-bearing timestamp. [OfferUp messaging instructions](https://help.offerup.com/hc/en-us/articles/360032336111-How-to-use-messaging)
4. If the session expires, reconnect the seller and select **Sync now**. Use **Pause sync** to stop future imports. Send replies in OfferUp.

Direct reads use the encrypted seller session even when the interactive viewer is closed. The saved state expires after two hours. Local fixtures cover the direct and browser paths. Credentialed checks for the direct routes are on the [release checklist](RELEASE_CHECKLIST.md). Inbox permission is independent of publishing permission.

## Verification

Migrations `0008_browser_workflow_dry_runs` through `0019_remember_offerup_form_labels` cover the demo builder, workflow activation, viewer identities, OfferUp listing verification and browser inbox. The PostgreSQL and Chromium regression suite passed 80 tests. Disposable Compose runs verified recording, replay, isolated browser networking, and demo publication and ending with approved inventory and its photo. The latest run also verified OfferUp attestation with live browser actions gated. Proxmox guest and live OfferUp verification are pending.
