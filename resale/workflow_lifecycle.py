from base64 import b64encode

from django.db import transaction
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables

from .models import BrowserWorkflowAccount, DemoMarketplaceListing, Operation, OperationKind, OperationState, WorkflowActivation
from .operations import assert_lease, finish, locked
from .providers.base import ProviderError
from .workflow_capabilities import require_capability
from .workflow_demo import DEMO_ITEMS, demo_sign_in, demo_values, mapped_values, run_demo, submit_demo_end
from .workflow_demo_media import demo_media_id
from .workflow_inventory import check_snapshot, inventory_values
from .workflow_sessions import save_session, storage_for, view_expires_at


def sign_in_view(op):
    return Operation.objects.filter(pk=op.payload.get("view"), kind=OperationKind.DEMO_OPEN,
                                    state=OperationState.VERIFIED, browser_account_id=op.browser_account_id,
                                    owner_id=op.owner_id, payload__result__isnull=False).first()


@sensitive_variables("data")
def connect_demo(op):
    account = op.browser_account
    require_capability(account, op.owner_id, "connect")
    approve = op.kind == OperationKind.DEMO_LOGIN
    if approve:
        view = sign_in_view(op)
        if not view or view_expires_at(view) <= timezone.now():
            raise ProviderError("Reopen the demo browser before continuing sign-in.")
    elif view_expires_at(op) <= timezone.now():
        raise ProviderError("The demo browser preview expired. Open it again.")
    data = demo_sign_in(account, approve=approve)
    with transaction.atomic():
        account = BrowserWorkflowAccount.objects.select_for_update().get(pk=account.pk)
        _, current = locked(op.pk)
        assert_lease(current, op)
        require_capability(account, op.owner_id, "connect")
        if approve:
            view.refresh_from_db()
            if "result" not in view.payload or view_expires_at(view) <= timezone.now():
                raise ProviderError("Reopen the demo browser before continuing sign-in.")
            save_session(account, data)
            view.payload = {}
            view.save(update_fields=["payload"])
            return finish(op, OperationState.VERIFIED, "Demo seller session verified and saved.")
        preview, control = data
        return finish(op, OperationState.VERIFIED, "Click Continue as demo seller in the browser preview.",
                      result={"preview": b64encode(preview).decode(), "control": control})


@transaction.atomic
def write_demo_result(op, action, *, fields=None, listing_id=None, photo_receipts=None):
    if action == "publish" and (inventory := op.payload.get("inventory")):
        check_snapshot(op.owner_id, inventory, lock=True)
    _, current = locked(op.pk)
    assert_lease(current, op)
    account = BrowserWorkflowAccount.objects.select_for_update().get(pk=current.browser_account_id)
    require_capability(account, op.owner_id, action)
    if action == "publish":
        listing, _ = DemoMarketplaceListing.objects.get_or_create(
            publish_operation=current, defaults={
                "account": account, "title": fields["title"], "fields": fields, "photo_receipts": photo_receipts,
            },
        )
    else:
        listing = DemoMarketplaceListing.objects.get(pk=listing_id, account=account)
        if listing.ended_at is None:
            listing.ended_at = timezone.now()
            listing.save(update_fields=["ended_at"])
    return listing.pk


@sensitive_variables("state")
def publish_demo(op):
    state = storage_for(op.browser_account, op.owner_id, "publish")
    version = op.workflow_version
    fixture = op.payload.get("fixture")
    snapshot = op.payload.get("inventory")
    if not version or version.definition.owner_id != op.owner_id or (not snapshot and fixture not in DEMO_ITEMS):
        raise ProviderError("The demo submission could not be authorized.")
    test = Operation.objects.filter(pk=op.payload.get("test"), owner_id=op.owner_id, workflow_version=version,
                                    kind=OperationKind.WORKFLOW_TEST, state=OperationState.VERIFIED).first()
    if not test or test.payload.get("inventory") != snapshot or test.payload.get("fixture") != fixture:
        raise ProviderError("Pass the demo dry run for this item and version before submitting.")
    # Previously queued demo jobs predate activation. New jobs pin the approval that was active at submission.
    if "activation" in op.payload and not WorkflowActivation.objects.filter(
        pk=op.payload["activation"], definition=version.definition, test_run__workflow_version=version,
        test_run__owner_id=op.owner_id, test_run__kind=OperationKind.WORKFLOW_TEST,
        test_run__state=OperationState.VERIFIED,
    ).exists():
        raise ProviderError("The pinned workflow approval could not be verified.")
    approved = snapshot["fields"] if snapshot else DEMO_ITEMS[fixture]
    mapped = mapped_values(version.document, {f"listing.{name}": value for name, value in approved.items()})
    fields = {name: mapped[f"listing.{name}"] for name in approved}
    owned_listing = DemoMarketplaceListing.objects.filter(account=op.browser_account, publish_operation=op)
    values = inventory_values(op.owner_id, snapshot) if snapshot else demo_values(fixture)
    expected_photos = [demo_media_id(file) for file in values["listing.photo_files"]]
    results = []
    if not owned_listing.exists():
        passed, results = run_demo(version, fixture, values=values, submit=True,
                                   account=op.browser_account, storage_state=state)
        if not passed:
            return finish(op, OperationState.FAILED, "Demo publication stopped at a failed step.", result=results)
        evidence = next((step["upload"]["media_ids"] for step in results if "upload" in step), [])
        if evidence != expected_photos:
            return finish(op, OperationState.MANUAL, "The accepted demo photos could not be matched.")
        write_demo_result(op, "publish", fields=fields, photo_receipts=evidence)
    listing = owned_listing.first()
    if not listing or listing.fields != fields:
        raise ProviderError("The persisted demo listing could not be verified.")
    if listing.photo_receipts != expected_photos:
        return finish(op, OperationState.MANUAL, "REMOTE_PHOTO_MISMATCH · The demo listing photos could not be verified.")
    proof = {"id": "readback", "outcome": "Passed",
             "message": f"Verified demo listing {listing.pk} and its {len(expected_photos)} photos."}
    if results:
        # Replace the deferred verification step with evidence from a separate read.
        proof["id"] = results[-1]["id"]
        results[-1] = proof
    else:
        results = [proof]
    return finish(op, OperationState.VERIFIED, "Demo listing created and verified.", result=results)


@sensitive_variables("state")
def end_demo(op):
    state = storage_for(op.browser_account, op.owner_id, "end")
    listing = DemoMarketplaceListing.objects.filter(pk=op.payload.get("listing_id"), account=op.browser_account).first()
    if not listing:
        raise ProviderError("The demo listing does not belong to this browser account.")
    if listing.ended_at is None:
        submit_demo_end(listing, storage_state=state)
        write_demo_result(op, "end", listing_id=listing.pk)
    if not DemoMarketplaceListing.objects.filter(pk=listing.pk, account=op.browser_account,
                                                 ended_at__isnull=False).exists():
        raise ProviderError("The persisted demo ending could not be verified.")
    return finish(op, OperationState.VERIFIED, "Demo ending verified.", result=[
        {"id": "readback", "outcome": "Passed", "message": f"Verified demo listing {listing.pk} is ended."},
    ])
