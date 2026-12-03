from decimal import Decimal, InvalidOperation

from django import forms
from django.contrib import messages
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from .inventory import audit
from .models import BrowserWorkflowAccount, Channel, Item, Listing, ListingState, OperationKind, OperationState
from .operations import refresh_item
from .providers.base import ProviderError
from .tasks import notify_worker
from .workflow_capabilities import has_attestation
from .workflow_offerup import active_offerup_connection
from .workflow_offerup_direct import queue_listing_action
from .workflow_viewer import ViewerError, offerup_viewer_allowed, viewer_request


class StatusForm(forms.Form):
    seller_label = forms.CharField(max_length=100, label="Seller profile link text")
    status_label = forms.CharField(max_length=100, label="Listing status control label")
    price_label = forms.CharField(max_length=100, required=False, label="Price control label (when verifying an edit)")


@never_cache
@require_http_methods(["GET", "POST"])
def offerup_listing(request, pk):
    listing = get_object_or_404(Listing.objects.select_related("item"), pk=pk, item__owner=request.user,
                                channel=Channel.OFFERUP, browser_account__isnull=False)
    if request.method == "GET":
        return render(request, "resale/offerup_listing.html", {
            "listing": listing, "form": StatusForm(),
            "direct_actions": {action for action in ("mark_sold", "archive")
                               if has_attestation(listing.browser_account, action)},
            "latest_action": listing.operations.filter(kind=OperationKind.OFFERUP_ACTION).order_by("-created_at").first(),
        })
    action = request.POST.get("action")
    if action in {"mark_sold", "archive"}:
        if request.POST.get("confirm_change") != "yes":
            messages.error(request, "Confirm the change to this OfferUp listing.")
            return redirect("offerup_listing", pk=pk)
        try:
            with transaction.atomic():
                item = Item.objects.select_for_update().get(pk=listing.item_id, owner=request.user)
                current = Listing.objects.select_for_update().get(pk=pk, item=item, browser_account=listing.browser_account)
                current.item = item
                if queue_listing_action(request.user, current, action):
                    notify_worker()
                    messages.info(request, "OfferUp listing change queued for verification.")
                else:
                    messages.info(request, "An OfferUp listing change is already queued or verified.")
        except ProviderError as error:
            messages.error(request, str(error))
        return redirect("offerup_listing", pk=pk)
    if action not in {"check", "update", "end", "open"}:
        messages.error(request, "Choose a listing action.")
        return redirect("offerup_listing", pk=pk)
    try:
        account, key = active_offerup_connection(request, None if action == "open" else action)
        if account.pk != listing.browser_account_id:
            raise ProviderError("Open the viewer for this listing’s seller.")
        if action == "open":
            viewer_request(key, "showlisting", {"remote_id": listing.remote_id})
            return redirect("interactive_viewer", pk=account.pk)
        form = StatusForm(request.POST)
        if not form.is_valid() or (action == "update" and not form.cleaned_data["price_label"]):
            return render(request, "resale/offerup_listing.html", {"listing": listing, "form": form}, status=400)
        expected_price = approved_edit_price(listing.item) if action == "update" else None
        data = {**form.cleaned_data, "remote_id": listing.remote_id}
        if action != "update":
            data.pop("price_label")
        result = viewer_request(key, "status", data)
        with transaction.atomic():
            item = Item.objects.select_for_update().get(pk=listing.item_id, owner=request.user)
            account = BrowserWorkflowAccount.objects.select_for_update().get(pk=account.pk, owner=request.user)
            current = Listing.objects.select_for_update().get(pk=pk, item=item, browser_account=account)
            if (not offerup_viewer_allowed(account, action) or current.remote_id != listing.remote_id
                    or current.updated_at != listing.updated_at):
                raise ProviderError("The listing or permission changed. Check the current listing again.")
            record_status(item, current, result, action, expected_price)
        messages.success(request, "OfferUp returned a verified listing status.")
        return redirect("detail", item_id=listing.item_id)
    except (ProviderError, ViewerError) as error:
        messages.error(request, str(error))
    return redirect("offerup_listing", pk=pk)


def approved_edit_price(item):
    if item.frozen or not item.approved_at or not item.ask or not item.floor or item.ask < item.floor:
        raise ProviderError("Confirm the item and approve an ask at or above its floor before verifying an edit.")
    return item.ask


def record_status(item, listing, result, action, expected_price):
    observed = result.get("state")
    if result.get("remote_id") != listing.remote_id or observed not in {
        "active", "sold", "ended", "expired", "removed", "suspended",
    }:
        raise ProviderError("OfferUp did not return an explicit state for this listing.")
    endings = {"sold", "ended", "expired", "removed"}
    if action == "end" and observed not in endings:
        raise ProviderError("OfferUp did not confirm this listing is closed. Cleanup is still open.")
    if action == "update":
        try:
            price = Decimal(result.get("price", ""))
        except (InvalidOperation, TypeError):
            raise ProviderError("OfferUp did not verify the edited price.") from None
        if (observed != "active" or listing.state != ListingState.ACTIVE
                or expected_price != approved_edit_price(item) or price != expected_price):
            raise ProviderError("The live listing must show the current approved ask.")
        previous_price = listing.price
        listing.price = price
        audit(item, "OfferUp price edit verified", source="marketplace", listing=listing.pk,
              previous_price=str(previous_price), price=str(price))
    if observed in endings:
        listing.state = ListingState.SOLD if observed == "sold" else ListingState.ENDED
        listing.operations.filter(kind=OperationKind.END, state__in=[
            OperationState.MANUAL, OperationState.PENDING, OperationState.FAILED,
        ]).update(state=OperationState.VERIFIED, next_at=None,
                  message="OfferUp verified the listing is closed.",
                  payload={"result": {"remote_id": listing.remote_id, "state": observed}})
    elif listing.state in Listing.CLOSED:
        raise ProviderError("OfferUp shows this closed record is available again. Review the listing before relisting.")
    elif observed == "suspended" and listing.state == ListingState.ACTIVE:
        listing.state = ListingState.UNKNOWN
    listing.observed_state = observed
    listing.last_verified_at = timezone.now()
    listing.verification_source = "marketplace"
    listing.last_error = ""
    listing.save()
    audit(item, "OfferUp listing status verified", source="marketplace", listing=listing.pk,
          remote_id=listing.remote_id, state=observed)
    refresh_item(item)
