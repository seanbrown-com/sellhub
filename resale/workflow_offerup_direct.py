from uuid import uuid4

from django.conf import settings
from django.contrib import messages
from django.db import transaction
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_variables
from django.views.decorators.http import require_http_methods

from deploy.offerup_page import listing_identity
from deploy.viewer_policy import OFFERUP_HOME

from .models import BrowserWorkflowAccount, BrowserWorkflowSession, Channel, Listing, ListingState, Operation, OperationKind, OperationState
from .operations import IN_PROGRESS, MAX_ATTEMPTS, assert_lease, enqueue, finish, locked
from .providers.base import Observation, ProviderError
from .providers.offerup import OfferUp, OfferUpAuthError, numeric_id
from .workflow_capabilities import has_attestation
from .workflow_sessions import decrypt_session


def direct_offerup_session(account, action):
    if (not settings.OFFERUP_VIEWER_ENABLED or account.marketplace != Channel.OFFERUP or account.revoked_at
            or not has_attestation(account, action)):
        raise ProviderError("Record permission for this direct OfferUp action on the connected seller account.")
    session = BrowserWorkflowSession.objects.filter(
        account=account, expires_at__gt=timezone.now(), remote_identity=account.offerup_profile,
    ).exclude(remote_identity="").first()
    if not session:
        raise OfferUpAuthError("Reconnect and verify the OfferUp seller before using direct access.")
    return session


@sensitive_variables("session")
def direct_offerup(account, action):
    session = direct_offerup_session(account, action)
    return OfferUp(decrypt_session(account, session), session.remote_identity)


def archive_for_sale(listing):
    if listing.channel != Channel.OFFERUP or not listing.browser_account_id or not listing.remote_id:
        return {}
    account = listing.browser_account
    if account.owner_id != listing.item.owner_id or listing_identity(listing.url) != listing.remote_id:
        return {}
    if uncertain_actions(listing, account).exists():
        return {}
    try:
        direct_offerup_session(account, "archive")
    except ProviderError:
        return {}
    return {"browser_account": account, "payload": {"action": "archive", "profile": account.offerup_profile,
                                                   "remote_id": listing.remote_id}}


@never_cache
@require_http_methods(["GET", "POST"])
def seller_inventory(request, pk):
    from .tasks import notify_worker
    from .workflow_permission_views import owned_offerup_account

    account = owned_offerup_account(request, pk)
    if request.method == "POST":
        try:
            with transaction.atomic():
                account = owned_offerup_account(request, pk, lock=True)
                direct_offerup_session(account, "inventory")
                jobs = account.operation_set.filter(kind=OperationKind.OWNED_INVENTORY)
                if jobs.filter(state__in=IN_PROGRESS).exists():
                    messages.info(request, "An OfferUp inventory read is already queued.")
                else:
                    enqueue(request.user, OperationKind.OWNED_INVENTORY, f"offerup-inventory:{pk}:{uuid4().hex}",
                            browser_account=account, payload={"profile": account.offerup_profile})
                    notify_worker()
                    messages.info(request, "OfferUp inventory read queued.")
        except ProviderError as error:
            messages.error(request, str(error))
        return redirect("offerup_seller_inventory", pk=pk)
    permitted = settings.OFFERUP_VIEWER_ENABLED and has_attestation(account, "inventory")
    return render(request, "resale/offerup_seller_inventory.html", {
        "account": account, "permitted": permitted,
        "latest": account.operation_set.filter(kind=OperationKind.OWNED_INVENTORY).order_by("-created_at").first() if permitted else None,
    })


def read_seller_inventory(op):
    account = op.browser_account
    if not account or account.owner_id != op.owner_id or account.offerup_profile != op.payload.get("profile"):
        raise ProviderError("The originally approved OfferUp seller changed.")
    with direct_offerup(account, "inventory") as client:
        result = client.inventory()
    with transaction.atomic():
        _, current = locked(op.pk)
        assert_lease(current, op)
        account = BrowserWorkflowAccount.objects.select_for_update().get(pk=account.pk, owner_id=op.owner_id)
        direct_offerup_session(account, "inventory")
        if account.offerup_profile != op.payload["profile"]:
            raise ProviderError("The OfferUp seller changed during the inventory read.")
        return finish(op, OperationState.VERIFIED, "OfferUp seller inventory read completed.", result=result)


def queue_listing_action(owner, listing, action):
    account = BrowserWorkflowAccount.objects.select_for_update().get(pk=listing.browser_account_id, owner=owner)
    direct_offerup_session(account, action)
    if action == "mark_sold" and sold_elsewhere(listing):
        raise ProviderError("This item sold on another marketplace. Use Archive on OfferUp.")
    if not listing.remote_id or listing_identity(listing.url) != listing.remote_id:
        raise ProviderError("Register the exact OfferUp listing before changing it.")
    jobs = listing.operations.filter(kind__in=[OperationKind.OFFERUP_ACTION, OperationKind.END], browser_account=account)
    if jobs.filter(state__in=IN_PROGRESS).exists():
        return False
    prior = uncertain_actions(listing, account).first()
    if prior and (prior.payload.get("action") != action or prior.payload.get("remote_id") != listing.remote_id
                  or prior.payload.get("profile") != account.offerup_profile):
        raise ProviderError("Verify the previous OfferUp change before requesting a different action.")
    key = f"offerup-action:{listing.pk}:{action}"
    op = enqueue(owner, OperationKind.OFFERUP_ACTION, key, item=listing.item, listing=listing, browser_account=account,
                 payload={"action": action, "profile": account.offerup_profile, "remote_id": listing.remote_id})
    if op.state == OperationState.VERIFIED:
        return False
    if prior and op.pk != prior.pk and not op.write_checkpoint:
        op.write_checkpoint = prior.write_checkpoint
        op.payload = {**op.payload, "numeric_id": numeric_id(prior.payload.get("numeric_id"))}
        op.save(update_fields=["write_checkpoint", "payload"])
    if op.state in {OperationState.FAILED, OperationState.MANUAL, OperationState.CANCELED}:
        op.state, op.next_at, op.attempts = OperationState.QUEUED, timezone.now(), 0
        op.message = ""
        op.save(update_fields=["state", "next_at", "attempts", "message"])
    return True


def uncertain_actions(listing, account):
    return listing.operations.filter(
        browser_account=account, kind__in=(OperationKind.OFFERUP_ACTION, OperationKind.END), state=OperationState.MANUAL,
    ).exclude(write_checkpoint="").order_by("-created_at")


def sold_elsewhere(listing):
    return listing.item.sales.filter(canceled_at__isnull=True).exclude(channel__in=("", Channel.OFFERUP)).exists()


def checkpoint_listing_action(op, identifier):
    with transaction.atomic():
        _, current = locked(op.pk)
        assert_lease(current, op)
        account = BrowserWorkflowAccount.objects.select_for_update().get(pk=op.browser_account_id, owner_id=op.owner_id)
        listing = Listing.objects.select_for_update().get(pk=op.listing_id, browser_account=account, item_id=op.item_id)
        direct_offerup_session(account, op.payload["action"])
        if account.offerup_profile != op.payload["profile"] or listing.remote_id != op.payload["remote_id"]:
            raise ProviderError("The connected seller or listing changed before the OfferUp action.")
        if op.payload["action"] == "mark_sold" and sold_elsewhere(listing):
            raise ProviderError("This item sold on another marketplace. Use Archive on OfferUp.")
        if uncertain_actions(listing, account).exclude(pk=op.pk).exists():
            raise ProviderError("An earlier OfferUp change is still unverified. Check the listing before another write.")
        current.write_checkpoint = "offerup_action_requested"
        current.payload = {**current.payload, "numeric_id": identifier}
        current.save(update_fields=["write_checkpoint", "payload"])
        op.write_checkpoint, op.payload = current.write_checkpoint, current.payload


def verified_change(client, action, remote_id, identifier):
    if action == "archive":
        return ListingState.ENDED if client.archived(identifier) else None
    observation = client.listing(remote_id)
    if observation.numeric_id != identifier:
        raise ProviderError("OfferUp returned a different listing during readback.")
    return ListingState.SOLD if observation.state == "SOLD" else None


def run_listing_action(op):
    listing, account = op.listing, op.browser_account
    action, remote_id = op.payload.get("action"), op.payload.get("remote_id")
    try:
        if (action not in {"mark_sold", "archive"} or not listing or not account or account.owner_id != op.owner_id
                or listing.browser_account_id != account.pk or listing.item_id != op.item_id
                or listing.remote_id != remote_id or account.offerup_profile != op.payload.get("profile")):
            raise ProviderError("The original OfferUp seller and listing could not be verified.")
        with direct_offerup(account, action) as client:
            if op.write_checkpoint:
                identifier = numeric_id(op.payload.get("numeric_id"))
            else:
                owned = client.listing(remote_id)
                identifier = owned.numeric_id
                if action == "mark_sold" and owned.state == "SOLD":
                    return finish_listing_action(op, ListingState.SOLD)
                if action == "archive" and client.archived(identifier):
                    return finish_listing_action(op, ListingState.ENDED)
                if owned.state not in ({"LISTED", "ACTIVE"} if action == "mark_sold" else {"LISTED", "ACTIVE", "SOLD"}):
                    raise ProviderError("OfferUp did not report a state that permits this listing change.")
                checkpoint_listing_action(op, identifier)
                client.change(action, identifier)
            observed = verified_change(client, action, remote_id, identifier)
        if observed:
            return finish_listing_action(op, observed)
        raise ProviderError("OfferUp has not confirmed the listing change yet.", retryable=True)
    except ProviderError as error:
        if (error.retryable or op.write_checkpoint) and error.status not in {401, 403, 429} and op.attempts < MAX_ATTEMPTS:
            return finish(op, OperationState.PENDING, str(error))
        message = str(error)
        if op.write_checkpoint:
            message += " Check the listing in OfferUp. A further sync will only verify the existing attempt."
        manual_state = ListingState.MANUAL if op.kind == OperationKind.END and listing.state not in Listing.CLOSED else None
        return finish(op, OperationState.MANUAL, message, listing_state=manual_state)


def finish_listing_action(op, observed):
    with transaction.atomic():
        _, current = locked(op.pk)
        assert_lease(current, op)
        listing = Listing.objects.select_for_update().get(pk=op.listing_id)
        account = BrowserWorkflowAccount.objects.select_for_update().get(pk=op.browser_account_id, owner_id=op.owner_id)
        direct_offerup_session(account, op.payload["action"])
        if (listing.remote_id != op.payload["remote_id"] or listing.browser_account_id != account.pk
                or account.offerup_profile != op.payload["profile"]):
            raise ProviderError("The tracked OfferUp listing changed during readback.")
        state = ListingState.SOLD if listing.state == ListingState.SOLD else observed
        result = Observation(listing.remote_id, observed, listing.url)
        message = "OfferUp verified the sale." if observed == ListingState.SOLD else "OfferUp verified the archive."
        finish(op, OperationState.VERIFIED, message, observation=result, listing_state=state)
        listing.operations.filter(kind=OperationKind.END, state__in=(OperationState.MANUAL, OperationState.FAILED)).update(
            state=OperationState.VERIFIED, next_at=None, message=message,
        )
