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

Under **Browser accounts and demo listings**, add an account for **Demo marketplace**. Open a passed dry run, select that account, and approve **Publish demo listing**. The browser submits the fixture form. A separate read of the demo marketplace record checks the listing's ID, account, and submitted fields. The run records the verification result. Repeating approval for the same test and account reuses the same publication job.

Open **Demo listings**, then choose **End demo listing** on the intended record. The browser submits the exact listing ID, and the runner reads its persisted end state before displaying confirmation. These demo records are separate from inventory and real marketplace listings. Revoking a browser account blocks its queued actions.

## Scope and rollout

Browser runs are available only in explicitly enabled local development. The importer and runner accept only the bundled demo marketplace. Chromium receives synthetic forms and fixture values, with page network requests blocked. Real seller accounts can be registered by marketplace and label and are marked **Permission review required**. The register stores account metadata and revocation, with no credential or session storage in this milestone.

The next phases add an isolated browser worker, interactive sign-in and encrypted session storage, site- and action-specific permission evidence, and the recorder. Inbox sync has a separate read-only rollout with its own site/account permission, scheduling, and deduplication. Existing API adapters and assisted workflows remain available through their current screens.

## Verification

Migrations `0008_browser_workflow_dry_runs` and `0009_browser_accounts_demo_lifecycle` add versioned drafts, browser accounts, and demo records tied to existing operation jobs. The PostgreSQL and Chrome suite passed 60 tests, including draft validation, owner isolation, revocation, duplicate clicks, and recovery by reading an existing demo listing. A separate Chrome walkthrough used the macOS development server to register an account, run the test, approve publication, and verify removal through the UI.
