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

## Scope and rollout

The dry-run runner is available only in explicitly enabled local development. The importer and runner accept only the bundled demo marketplace. Chromium receives a synthetic form and fixture values, with page network requests blocked. Tests use the existing durable job records and do not access seller connections, inventory photos, saved sessions, or marketplace accounts.

The next phases add an isolated browser worker, an account-scoped authorization register, interactive sign-in and session revocation, then approval and verified publish/update/check/end with a fuller fake marketplace. Recorder streaming, redacted artifacts and real provider rollout follow those gates. Existing official API adapters and assisted workflows remain available through their current screens.

## Verification

Migration `0008_browser_workflow_dry_runs` adds the versioned drafts and connects them to existing operation records. The PostgreSQL and Chrome suite passed 58 tests, including validation, owner isolation, version history, and blocking a submit button labeled as a draft action. A separate Chrome walkthrough used the macOS development server, background job dispatch, and HTMX result polling.
