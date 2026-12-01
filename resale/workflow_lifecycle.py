from django.db import transaction
from django.utils import timezone

from .models import BrowserWorkflowAccount, DemoMarketplaceListing, Operation, OperationKind, OperationState
from .operations import assert_lease, finish, locked
from .providers.base import ProviderError
from .workflow_capabilities import require_capability
from .workflow_demo import DEMO_ITEMS, run_demo, submit_demo_end


@transaction.atomic
def write_demo_result(op, action, *, fields=None, listing_id=None):
    _, current = locked(op.pk)
    assert_lease(current, op)
    account = BrowserWorkflowAccount.objects.select_for_update().get(pk=current.browser_account_id)
    require_capability(account, op.owner_id, action)
    if action == "publish":
        listing, _ = DemoMarketplaceListing.objects.get_or_create(
            publish_operation=current, defaults={"account": account, "title": fields["title"], "fields": fields},
        )
    else:
        listing = DemoMarketplaceListing.objects.get(pk=listing_id, account=account)
        if listing.ended_at is None:
            listing.ended_at = timezone.now()
            listing.save(update_fields=["ended_at"])
    return listing.pk


def publish_demo(op):
    require_capability(op.browser_account, op.owner_id, "publish")
    version = op.workflow_version
    fixture = op.payload.get("fixture")
    if not version or version.definition.owner_id != op.owner_id or fixture not in DEMO_ITEMS:
        raise ProviderError("The demo submission could not be authorized.")
    if not Operation.objects.filter(pk=op.payload.get("test"), owner_id=op.owner_id, workflow_version=version,
                                    kind=OperationKind.WORKFLOW_TEST, state=OperationState.VERIFIED,
                                    payload__fixture=fixture).exists():
        raise ProviderError("Pass the demo dry run for this item and version before submitting.")
    fields = DEMO_ITEMS[fixture]
    owned_listing = DemoMarketplaceListing.objects.filter(account=op.browser_account, publish_operation=op)
    results = []
    if not owned_listing.exists():
        passed, results = run_demo(version, fixture, submit=True)
        if not passed:
            return finish(op, OperationState.FAILED, "Demo publication stopped at a failed step.", result=results)
        write_demo_result(op, "publish", fields=fields)
    listing = owned_listing.first()
    if not listing or listing.fields != fields:
        raise ProviderError("The persisted demo listing could not be verified.")
    proof = {"id": "readback", "outcome": "Passed", "message": f"Verified demo listing {listing.pk}."}
    if results:
        # Replace the deferred verification step with evidence from a separate read.
        proof["id"] = results[-1]["id"]
        results[-1] = proof
    else:
        results = [proof]
    return finish(op, OperationState.VERIFIED, "Demo listing created and verified.", result=results)


def end_demo(op):
    require_capability(op.browser_account, op.owner_id, "end")
    listing = DemoMarketplaceListing.objects.filter(pk=op.payload.get("listing_id"), account=op.browser_account).first()
    if not listing:
        raise ProviderError("The demo listing does not belong to this browser account.")
    if listing.ended_at is None:
        submit_demo_end(listing)
        write_demo_result(op, "end", listing_id=listing.pk)
    if not DemoMarketplaceListing.objects.filter(pk=listing.pk, account=op.browser_account,
                                                 ended_at__isnull=False).exists():
        raise ProviderError("The persisted demo ending could not be verified.")
    return finish(op, OperationState.VERIFIED, "Demo ending verified.", result=[
        {"id": "readback", "outcome": "Passed", "message": f"Verified demo listing {listing.pk} is ended."},
    ])
