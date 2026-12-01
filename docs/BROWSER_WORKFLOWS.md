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

Sign in, save the example workflow, choose a demo item, and click **Run dry test**. The runner fills the bundled demo form in a fresh Chromium context, attaches a synthetic PNG and checks the entered values. The run page shows each step and updates as the result is saved. The submit and verification steps are skipped.

To revise a locator, use **Import a revised workflow** and test the new version. Use Playwright Codegen on approved test pages to gather locator candidates, then translate the selected steps into the example JSON structure. [Playwright Codegen documentation](https://playwright.dev/python/docs/codegen)

## Test publication and ending

Under **Browser accounts and demo listings**, add an account for **Demo marketplace**. Click **Open demo browser** to load the Playwright preview in Sell Hub. Click **Continue as demo seller** to confirm sign-in. The runner independently checks the demo identity and saves the browser session encrypted for that account. Previews expire after five minutes, and demo sessions expire after two hours. Reopen the browser to connect again after expiry. [Playwright authentication state](https://playwright.dev/python/docs/auth)

Open a passed dry run, select the connected account, and approve **Publish demo listing**. A fresh browser restores the account session and submits the fixture form. A separate read of the demo marketplace record checks the listing's ID, account, and submitted fields. The run records the verification result. Repeating approval for the same test and account reuses the same publication job.

Open **Demo listings**, then choose **End demo listing** on the intended record. The browser restores the account session, submits the exact listing ID, and the runner reads its persisted end state before displaying confirmation. These demo records are separate from inventory and real marketplace listings. Revoking the browser account deletes its saved session, clears its preview, and blocks queued actions.

## Scope and rollout

Browser runs are available only in explicitly enabled local development. The importer and runner accept only the bundled demo marketplace. Chromium receives synthetic forms and fixture values, with page network requests blocked. Demo sign-in uses a fixed confirmation control and a browser preview. Real seller accounts can be registered by marketplace and label and are marked **Permission review required**.

The next phases add an isolated Proxmox browser worker, an interactive viewer for permitted seller sign-in, site- and action-specific permission evidence, and the recorder. Inbox sync has a separate read-only rollout with its own site/account permission, scheduling, and deduplication. Existing API adapters and assisted workflows remain available through their current screens.

## Verification

Migrations `0008_browser_workflow_dry_runs` through `0010_encrypted_demo_browser_sessions` add versioned drafts, browser accounts, demo listings, and encrypted browser sessions. The PostgreSQL and Chrome suite passed 61 tests, including account-bound encryption, expiry, revocation, duplicate clicks, and recovery by reading an existing demo listing. A separate Chrome walkthrough used the macOS development server to preview sign-in, confirm and reuse the browser session for publication and removal, and revoke the session through the UI.
