# Addendum baseline

Reviewed the December 1, 2026 Marketplace Integration Research & Reuse Addendum against Django and Playwright specifications supplied separately. Baseline Django revision is `247210f` on `main`, as requested by the owner. The separate local Sell Hub reference is revision `8566344` and is read-only.

| Prerequisite | Current entry and evidence |
|---|---|
| Intake, private photos and owner review | `resale.views` item routes, `resale.inventory`, `tests/test_photo_review.py` |
| Comparable pricing and owner approval | `resale.pricing`, `resale.drafts`, `tests/test_workflow.py` |
| Direct publish and assisted registration | `resale.operations`, `resale.tasks`, official adapters and `tests/test_marketplaces.py` |
| One-click sale and partial cleanup | `mark_sold`, `end_job`, `confirm_ended`, operation leases, PostgreSQL concurrency coverage |
| Versioned browser fixture | `resale.workflow_schema`, `resale.workflow_demo`, demo authorization and Playwright tests |
| Live seller pilot | OfferUp permission, private viewer, assisted writes and exact readback, plus read-only inbox mapping. Fixture coverage. Credentialed checks remain open. |
| Deployment | Prior isolated Compose smoke passed Django health, private viewer access and inbox scheduler configuration. Proxmox acceptance remains open. |

The baseline passed 80 tests on PostgreSQL/Chromium at the previous milestone. At the start gate, the local SQLite/Chromium suite passed 79 tests and skipped one PostgreSQL-only case. Django system and migration drift checks pass. See the [original test report](../TEST_REPORT.md), [port matrix](../SELLHUB_PORT_MATRIX.md), [workflow guide](../BROWSER_WORKFLOWS.md) and [release checklist](../RELEASE_CHECKLIST.md).

Protect private media, current approvals, pending jobs, adapter/API behavior, and assisted paths in subsequent changes. Credentialed write and inbox tests remain separate from CI. No supported local-fixture prerequisite requires rebuilding the original application.
