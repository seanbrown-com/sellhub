from base64 import b64encode
from decimal import Decimal, InvalidOperation

from deploy.offerup_page import listing_identity
from django import forms
from django.contrib import messages
from django.db import IntegrityError, transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_variables
from django.views.decorators.http import require_POST

from .inventory import audit
from .models import BrowserWorkflowAccount, Channel, Item, Listing, ListingDraft, ListingState
from .operations import refresh_item
from .providers.base import ProviderError
from .photo_manifest import file_payloads
from .workflow_inventory import inventory_snapshot
from .workflow_viewer import ViewerError, offerup_browser_enabled, offerup_viewer_allowed, viewer_request, viewer_session_status


class FormLabels(forms.Form):
    title = forms.CharField(max_length=100, initial="Title", label="Title control label")
    description = forms.CharField(max_length=100, initial="Description", label="Description control label")
    price = forms.CharField(max_length=100, initial="Price", label="Price control label")
    photos = forms.CharField(
        max_length=100, required=False, label="Photo input label (optional)",
        help_text="Leave blank to detect the upload field automatically, including fields hidden behind a photo button.",
    )


class ReadbackLabels(forms.Form):
    seller_label = forms.CharField(max_length=100, label="Seller profile link text")
    price_label = forms.CharField(max_length=100, label="Published price control label")


def approved_offerup_draft(request, pk):
    return get_object_or_404(ListingDraft.objects.select_related("item"), pk=pk, item__owner=request.user,
                            channel=Channel.OFFERUP, approved_at__isnull=False, listing__isnull=True)


def active_offerup_connection(request, action="publish"):
    active = request.session.get("browser_viewer", {})
    account = BrowserWorkflowAccount.objects.filter(pk=active.get("account"), owner=request.user,
                                                     marketplace=Channel.OFFERUP).select_related("browser_session").first()
    session = getattr(account, "browser_session", None)
    if (not account or not offerup_viewer_allowed(account, action) or not session or session.expires_at <= timezone.now()
            or session.remote_identity != active.get("profile") or not active.get("id")):
        raise ProviderError("Open the OfferUp viewer and verify the seller session first.")
    return account, active["id"]


def checked_draft(draft):
    item = draft.item
    data = draft.snapshot
    try:
        price = Decimal(data["price"])
    except (InvalidOperation, KeyError, TypeError):
        raise ProviderError("The approved OfferUp price is unavailable.") from None
    if (not item.approved_at or item.frozen or draft.revision != item.revision or item.floor is None
            or not price.is_finite() or price < item.floor):
        raise ProviderError("Review the current item, OfferUp preview, and price floor again.")
    return {"title": data["title"], "description": data["body"].replace("\r\n", "\n"), "price": str(price)}


@never_cache
def offerup_draft(request, pk):
    draft = approved_offerup_draft(request, pk)
    try:
        account, key = active_offerup_connection(request)
    except ProviderError:
        account = None
    else:
        if not viewer_session_status(key):
            account = None
    seller_accounts = []
    if not account and offerup_browser_enabled():
        registered = BrowserWorkflowAccount.objects.filter(
            owner=request.user, marketplace=Channel.OFFERUP, revoked_at__isnull=True,
        ).order_by("label")
        seller_accounts = [seller for seller in registered if offerup_viewer_allowed(seller, "publish")]
    saved = account.offerup_form_labels if account else {}
    profile = account.browser_session.remote_identity if account else None
    if saved.get("profile") != profile:
        saved = {}
    prepared = request.session.get("offerup_prepared", {})
    return render(request, "resale/offerup_draft.html", {
        "draft": draft, "form": FormLabels(initial=saved.get("form")),
        "readback_form": ReadbackLabels(initial=saved.get("readback")),
        "prepared": bool(account and prepared.get("draft") == draft.pk
                         and prepared.get("account") == account.pk and prepared.get("profile") == profile),
        "viewer_pk": account.pk if account else None, "seller_accounts": seller_accounts,
    })


@require_POST
@never_cache
@sensitive_variables("photos", "values")
def prepare_offerup_draft(request, pk):
    draft = approved_offerup_draft(request, pk)
    form = FormLabels(request.POST)
    if not form.is_valid():
        messages.error(request, "Enter the title, description, and price labels from the open OfferUp posting form.")
        return redirect("offerup_draft", pk=pk)
    try:
        account, key = active_offerup_connection(request)
        values = checked_draft(draft)
        snapshot = inventory_snapshot(draft.item)
        digests = {photo["id"]: photo["digest"] for photo in snapshot["photos"]}
        ids = draft.snapshot["photo_ids"]
        if any(photo_id not in digests for photo_id in ids):
            raise ProviderError("The photos changed. Approve the OfferUp preview again.")
        photos = file_payloads(draft.item, ids, draft.snapshot.get("photo_manifest"), expected_digests=digests)
        viewer_request(key, "prepare", {"values": values, "labels": form.cleaned_data, "photos": [
            {"name": photo["name"], "buffer": b64encode(photo["buffer"]).decode()} for photo in photos
        ]})
        request.session["offerup_prepared"] = {
            "draft": pk, "account": account.pk, "profile": account.browser_session.remote_identity,
            "form": form.cleaned_data,
        }
        messages.success(request, "The approved fields were filled and photo files selected. Review them in OfferUp before posting.")
    except (ProviderError, ViewerError) as error:
        messages.error(request, str(error))
    return redirect("offerup_draft", pk=pk)


@require_POST
@never_cache
def verify_offerup_draft(request, pk):
    draft = approved_offerup_draft(request, pk)
    form = ReadbackLabels(request.POST)
    if not form.is_valid():
        messages.error(request, "Identify the seller link and price on the posted listing page.")
        return redirect("offerup_draft", pk=pk)
    try:
        account, key = active_offerup_connection(request)
        prepared = request.session.get("offerup_prepared", {})
        profile = account.browser_session.remote_identity
        if (prepared.get("draft") != pk or prepared.get("account") != account.pk
                or prepared.get("profile") != profile):
            raise ProviderError("Prepare this approved draft for the connected OfferUp seller first.")
        values = checked_draft(draft)
        result = viewer_request(key, "readback", {
            "title": values["title"], "price": values["price"], **form.cleaned_data,
        })
        remote_id = listing_identity(result.get("url", ""))
        if not remote_id or remote_id != result.get("remote_id"):
            raise ProviderError("OfferUp did not confirm a valid listing ID.")
        with transaction.atomic():
            item = Item.objects.select_for_update().get(pk=draft.item_id, owner=request.user)
            account = BrowserWorkflowAccount.objects.select_for_update().get(pk=account.pk, owner=request.user)
            session = getattr(account, "browser_session", None)
            if (not offerup_viewer_allowed(account, "publish") or not session or session.remote_identity != profile
                    or session.expires_at <= timezone.now()):
                raise ProviderError("OfferUp publishing permission is no longer active.")
            draft.refresh_from_db()
            draft.item = item
            if checked_draft(draft) != values or item.listings.filter(channel=Channel.OFFERUP).exclude(
                state__in=Listing.CLOSED,
            ).exists():
                raise ProviderError("This item already has an open OfferUp listing or its approved draft changed.")
            Listing.objects.create(
                item=item, channel=Channel.OFFERUP, draft=draft, browser_account=account,
                remote_id=remote_id, url=result["url"], price=Decimal(values["price"]),
                state=ListingState.ACTIVE, observed_state=ListingState.ACTIVE,
                verification_source="marketplace", last_verified_at=timezone.now(),
            )
            account.offerup_form_labels = {
                "profile": profile, "form": prepared["form"], "readback": form.cleaned_data,
            }
            account.save(update_fields=["offerup_form_labels"])
            audit(item, "OfferUp publication verified", actor=request.user, source="marketplace", remote_id=remote_id)
            refresh_item(item)
        request.session.pop("offerup_prepared", None)
        messages.success(request, "OfferUp verified the published listing.")
        return redirect("detail", item_id=item.pk)
    except (ProviderError, ViewerError) as error:
        messages.error(request, str(error))
        messages.warning(request, "Publication is unverified. Check your OfferUp listings before posting again.")
    except IntegrityError:
        messages.error(request, "OfferUp listing already registered.")
    return redirect("offerup_draft", pk=pk)
