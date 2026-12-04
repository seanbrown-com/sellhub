from base64 import b64encode
from datetime import timedelta
from decimal import Decimal, InvalidOperation

from deploy.offerup_page import listing_identity, matches_location, normalize_location
from django import forms
from django.contrib import messages
from django.db import IntegrityError, transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_variables
from django.views.decorators.http import require_POST

from .drafts import draft_digest
from .inventory import audit
from .models import (
    BrowserWorkflowAccount, Channel, Item, ItemStatus, Listing, ListingDraft, ListingState, Operation, OperationKind,
    OperationState,
)
from .operations import end_job, refresh_item
from .providers.base import ProviderError
from .photo_manifest import file_payloads
from .workflow_inventory import inventory_snapshot
from .workflow_viewer import ViewerError, current_viewer, offerup_browser_enabled, offerup_viewer_allowed, viewer_request, viewer_session_status


POST_KEY_PREFIX = "offerup-browser-post:"


class FormLabels(forms.Form):
    title = forms.CharField(max_length=100, initial="Title", label="Title control label")
    description = forms.CharField(max_length=100, initial="Description", label="Description control label")
    price = forms.CharField(max_length=100, initial="Price", label="Price control label")
    photos = forms.CharField(
        max_length=100, required=False, label="Photo input label (optional)",
        help_text="Leave blank to detect the upload field automatically, including fields hidden behind a photo button.",
    )


class PrepareOfferUpForm(FormLabels):
    location = forms.CharField(max_length=100, label="Listing city and state", widget=forms.TextInput(attrs={
        "placeholder": "City, ST",
    }))
    location_zip = forms.RegexField(r"\A[0-9]{5}\Z", required=False, max_length=5, label="Location ZIP code (optional)",
                                    help_text="Use a ZIP code to refine OfferUp’s search results.")

    def clean_location(self):
        location = normalize_location(self.cleaned_data["location"])
        if not location:
            raise forms.ValidationError("Enter one city and two-letter state abbreviation, such as Austin, TX.")
        return location


class ReadbackLabels(forms.Form):
    seller_label = forms.CharField(max_length=100, label="Seller profile link text")
    price_label = forms.CharField(max_length=100, label="Published price control label")


def approved_offerup_draft(request, pk):
    return get_object_or_404(ListingDraft.objects.select_related("item"), pk=pk, item__owner=request.user,
                            channel=Channel.OFFERUP, approved_at__isnull=False, listing__isnull=True)


def active_offerup_connection(request, action="publish"):
    active = current_viewer(request, Channel.OFFERUP)
    account = BrowserWorkflowAccount.objects.filter(pk=active.get("account"), owner=request.user,
                                                     marketplace=Channel.OFFERUP).select_related("browser_session").first()
    session = getattr(account, "browser_session", None)
    if (not account or not offerup_viewer_allowed(account, action) or not session or session.expires_at <= timezone.now()
            or session.remote_identity != active.get("profile") or not active.get("id")):
        raise ProviderError("Open the OfferUp viewer and verify the seller session first.")
    return account, active["id"]


def checked_draft(draft, *, reconcile_post=False):
    item = draft.item
    data = draft.snapshot
    try:
        price = Decimal(data["price"])
    except (InvalidOperation, KeyError, TypeError):
        raise ProviderError("The approved OfferUp price is unavailable.") from None
    sold_during_post = reconcile_post and item.status in {ItemStatus.SOLD_PENDING, ItemStatus.SOLD_CLOSED}
    if (not item.approved_at or not draft.approved_at or (item.frozen and not sold_during_post) or draft.revision != item.revision or item.floor is None
            or not price.is_finite() or price < item.floor):
        raise ProviderError("Review the current item, OfferUp preview, and price floor again.")
    return {"title": data["title"], "description": data["body"].replace("\r\n", "\n"), "price": str(price)}


def draft_session_data(request, key, draft, account):
    data = request.session.get(key, {})
    if (data.get("draft") == draft.pk and data.get("account") == account.pk
            and data.get("profile") == account.browser_session.remote_identity):
        return data
    return {}


def prepared_for(request, draft, account):
    data = draft_session_data(request, "offerup_prepared", draft, account)
    return data if data.get("digest") == draft_digest(draft) else {}


def readback_defaults(account):
    if account is None:
        return {}
    return {**account.offerup_form_labels.get("readback", {}), **{
        key: account.listing_defaults[key] for key in ReadbackLabels.base_fields if account.listing_defaults.get(key)
    }}


def pending_post(draft):
    return draft.item.operations.filter(key=f"{POST_KEY_PREFIX}{draft.pk}", state=OperationState.PENDING).first()


def can_clear_post(posting):
    return (not posting.payload.get("remote_id")
            and (posting.lease_until is None or posting.lease_until <= timezone.now()))


@never_cache
def offerup_draft(request, pk):
    from .listing_review import reviewing_draft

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
    prepared = prepared_for(request, draft, account) if account else {}
    submitted = draft_session_data(request, "offerup_last_form", draft, account) if account else {}
    last_attempt = draft.item.operations.filter(key=f"{POST_KEY_PREFIX}{draft.pk}").first()
    posting = last_attempt if last_attempt and last_attempt.state == OperationState.PENDING else None
    attempted = {}
    if (last_attempt and account and last_attempt.browser_account_id == account.pk
            and last_attempt.payload.get("profile") == profile):
        attempted = last_attempt.payload
    initial_labels = submitted.get("form") or prepared.get("form") or attempted.get("form") or saved.get("form") or {}
    selection = submitted or prepared or attempted
    defaults = account.listing_defaults if account else {}
    initial = {**defaults, **initial_labels, **{
        key: selection.get(key) or draft.snapshot.get(key) or defaults.get(key)
        for key in ("location", "location_zip")
    }}
    return render(request, "resale/offerup_draft.html", {
        "draft": draft, "form": PrepareOfferUpForm(initial=initial),
        "readback_form": ReadbackLabels(initial=readback_defaults(account)),
        "prepared": bool(prepared), "post_pending": bool(posting),
        "post_attempt": posting.attempts if posting else None,
        "can_clear_post": bool(posting and account and posting.browser_account_id == account.pk and can_clear_post(posting)),
        "can_post": bool(prepared.get("token") and prepared.get("location")
                         and prepared.get("viewer") == current_viewer(request, Channel.OFFERUP).get("id") and not posting),
        "prepared_location": prepared.get("location"),
        "in_listing_review": reviewing_draft(request, draft),
        "viewer_pk": account.pk if account else None, "seller_accounts": seller_accounts,
    })


@sensitive_variables("photos", "values")
def prepare_offerup(request, draft, data, *, open_post=False):
    account, key = active_offerup_connection(request)
    if pending_post(draft):
        raise ProviderError("Check and verify the previous OfferUp post attempt before preparing this draft again.")
    values = checked_draft(draft)
    snapshot = inventory_snapshot(draft.item)
    digests = {photo["id"]: photo["digest"] for photo in snapshot["photos"]}
    ids = draft.snapshot["photo_ids"]
    if any(photo_id not in digests for photo_id in ids):
        raise ProviderError("The photos changed. Approve the OfferUp preview again.")
    photos = file_payloads(draft.item, ids, draft.snapshot.get("photo_manifest"), expected_digests=digests)
    labels = {key: data[key] for key in FormLabels.base_fields}
    location, zip_code = data["location"], data["location_zip"]
    draft_form = {"draft": draft.pk, "account": account.pk, "profile": account.browser_session.remote_identity,
                  "form": labels, "location": location, "location_zip": zip_code}
    request.session["offerup_last_form"] = draft_form
    if prepared_for(request, draft, account):
        request.session.pop("offerup_prepared", None)
    result = viewer_request(key, "prepare", {
        "values": values, "labels": labels, "location": location, "location_zip": zip_code,
        "photos": [{"name": photo["name"], "buffer": b64encode(photo["buffer"]).decode()} for photo in photos],
        **({"open_post": True} if open_post else {}),
    })
    if not matches_location(normalize_location(result.get("location")), location):
        raise ProviderError("Sell Hub could not confirm the prepared listing location. Check Location in the OfferUp viewer.")
    prepared = {**draft_form, "viewer": key, "token": result.get("token"), "digest": draft_digest(draft)}
    request.session["offerup_prepared"] = prepared
    return prepared


@require_POST
@never_cache
def prepare_offerup_draft(request, pk):
    draft = approved_offerup_draft(request, pk)
    form = PrepareOfferUpForm(request.POST)
    if not form.is_valid():
        messages.error(request, "Check the field labels, listing city and state, and optional five-digit ZIP code.")
        return redirect("offerup_draft", pk=pk)
    try:
        prepared = prepare_offerup(request, draft, form.cleaned_data)
        messages.success(request, f"OfferUp shows {prepared['location']} and the approved photo count. Review the draft before posting.")
    except (ProviderError, ViewerError) as error:
        messages.error(request, str(error))
    return redirect("offerup_draft", pk=pk)


@sensitive_variables("prepared")
def submit_prepared_offerup(request, draft, review=None):
    pk = draft.pk
    try:
        account, key = active_offerup_connection(request)
        prepared = prepared_for(request, draft, account)
        if (prepared.get("viewer") != key or not prepared.get("token") or not prepared.get("location")
                or not viewer_session_status(key)):
            raise ProviderError("Fill the approved draft in the current verified OfferUp viewer first.")
        with transaction.atomic():
            item = Item.objects.select_for_update().get(pk=draft.item_id, owner=request.user)
            account = BrowserWorkflowAccount.objects.select_for_update().get(pk=account.pk, owner=request.user)
            session = getattr(account, "browser_session", None)
            if (not offerup_viewer_allowed(account, "publish") or not session or session.expires_at <= timezone.now()
                    or session.remote_identity != prepared["profile"]):
                raise ProviderError("Verify the authorized OfferUp seller again before posting.")
            draft.refresh_from_db()
            draft.item = item
            checked_draft(draft)
            if (item.listings.filter(channel=Channel.OFFERUP).exclude(state__in=Listing.CLOSED).exists()
                    or item.operations.filter(key__startswith=POST_KEY_PREFIX, state=OperationState.PENDING).exists()):
                raise ProviderError("Check and verify the existing OfferUp listing or post attempt before posting again.")
            operation_key = f"{POST_KEY_PREFIX}{pk}"
            attempts = item.operations.filter(key=operation_key).values_list("attempts", flat=True).first() or 0
            operation, _ = Operation.objects.update_or_create(key=operation_key, defaults={
                "owner": request.user, "item": item, "browser_account": account, "kind": OperationKind.PUBLISH,
                "revision": draft.revision, "state": OperationState.PENDING, "next_at": None, "attempts": attempts + 1,
                "lease_until": timezone.now() + timedelta(seconds=40),
                "write_checkpoint": "offerup_browser_post_requested",
                "message": "Check the OfferUp listing and verify it before posting again.",
                "payload": {"profile": prepared["profile"], "form": prepared["form"], "location": prepared["location"],
                            "location_zip": prepared.get("location_zip", "")},
            })
            audit(item, "OfferUp post requested", actor=request.user, draft=pk)
    except ProviderError as error:
        messages.error(request, str(error))
        return False

    current = Operation.objects.filter(pk=operation.pk, state=OperationState.PENDING, attempts=operation.attempts)
    try:
        if Item.objects.filter(pk=draft.item_id, status__in=Item.FROZEN).exists():
            raise ViewerError("The item was frozen before the OfferUp post started.", code="post_not_attempted")
        result = viewer_request(key, "publish", {"token": prepared["token"], **({"review": review} if review else {})})
        remote_id = listing_identity(result.get("url", ""))
        if not remote_id or remote_id != result.get("remote_id"):
            raise ViewerError("OfferUp returned no confirmed listing page for this post attempt.")
        current.update(payload={**operation.payload, "remote_id": remote_id}, lease_until=None)
        if review:
            form = ReadbackLabels(readback_defaults(account))
            if form.is_valid():
                try:
                    register_listing(request, draft, form.cleaned_data)
                except (ProviderError, ViewerError, IntegrityError):
                    pass
                else:
                    messages.success(request, "OfferUp verified the published listing.")
                    return True
        messages.info(request, "OfferUp opened a listing page. Verify and register it below to add it to inventory.")
        return True
    except ViewerError as error:
        if error.code == "post_not_attempted":
            current.update(state=OperationState.FAILED, write_checkpoint="", message=str(error)[:300], lease_until=None)
        else:
            if error.code == "post_unverified":
                current.update(lease_until=None)
            messages.warning(request, "This post is unverified. Check your OfferUp listings before posting again.")
        messages.error(request, str(error))
        return False


@require_POST
@never_cache
def post_offerup_draft(request, pk):
    draft = approved_offerup_draft(request, pk)
    if request.POST.get("confirm_post") == "yes":
        submit_prepared_offerup(request, draft)
    else:
        messages.error(request, "Review the filled OfferUp listing and confirm it before posting.")
    return redirect("offerup_draft", pk=pk)


@require_POST
@never_cache
def clear_offerup_post(request, pk):
    draft = approved_offerup_draft(request, pk)
    if request.POST.get("confirmed_absent") != "yes":
        messages.error(request, "Check your OfferUp listings and confirm that this attempt produced no listing.")
        return redirect("offerup_draft", pk=pk)
    try:
        account, _ = active_offerup_connection(request)
        with transaction.atomic():
            item = Item.objects.select_for_update().get(pk=draft.item_id, owner=request.user)
            posting = item.operations.select_for_update().filter(
                key=f"{POST_KEY_PREFIX}{draft.pk}", state=OperationState.PENDING, browser_account=account,
            ).first()
            if (not posting or str(posting.attempts) != request.POST.get("attempt")
                    or posting.payload.get("profile") != account.browser_session.remote_identity
                    or not can_clear_post(posting)):
                raise ProviderError("This attempt cannot be cleared. Check OfferUp and verify any listing that was posted.")
            posting.state = OperationState.CANCELED
            posting.message = "The seller checked OfferUp and cleared the unverified attempt."
            posting.lease_until = None
            posting.save(update_fields=["state", "message", "lease_until"])
            audit(item, "OfferUp post attempt cleared", actor=request.user, draft=pk)
        request.session.pop("offerup_prepared", None)
        messages.success(request, "Post attempt cleared. Open a fresh Post an item dialog in the OfferUp viewer, then fill the approved draft.")
    except ProviderError as error:
        messages.error(request, str(error))
    return redirect("offerup_draft", pk=pk)


def register_listing(request, draft, labels):
    account, key = active_offerup_connection(request)
    prepared = prepared_for(request, draft, account)
    profile = account.browser_session.remote_identity
    posting = pending_post(draft)
    if posting and (posting.browser_account_id != account.pk or posting.payload.get("profile") != profile):
        raise ProviderError("Reconnect the OfferUp seller who attempted this post before verifying it.")
    if not prepared and not posting:
        raise ProviderError("Prepare this approved draft for the connected OfferUp seller first.")
    values = checked_draft(draft, reconcile_post=posting is not None)
    expected_id = posting.payload.get("remote_id") if posting else None
    if expected_id:
        viewer_request(key, "showlisting", {"remote_id": expected_id})
    result = viewer_request(key, "readback", {
        "title": values["title"], "price": values["price"], **labels,
    })
    remote_id = listing_identity(result.get("url", ""))
    if not remote_id or remote_id != result.get("remote_id") or (expected_id and remote_id != expected_id):
        raise ProviderError("OfferUp did not confirm a valid listing ID.")
    with transaction.atomic():
        item = Item.objects.select_for_update().get(pk=draft.item_id, owner=request.user)
        if posting:
            current = Operation.objects.select_for_update().get(pk=posting.pk)
            if (current.state != OperationState.PENDING or current.attempts != posting.attempts
                    or current.payload.get("remote_id", remote_id) != remote_id):
                raise ProviderError("The OfferUp post attempt changed. Reload before verifying the listing.")
        elif pending_post(draft):
            raise ProviderError("An OfferUp post attempt started. Reload to verify that attempt.")
        account = BrowserWorkflowAccount.objects.select_for_update().get(pk=account.pk, owner=request.user)
        session = getattr(account, "browser_session", None)
        if (not offerup_viewer_allowed(account, "publish") or not session or session.remote_identity != profile
                or session.expires_at <= timezone.now()):
            raise ProviderError("OfferUp publishing permission is no longer active.")
        draft.refresh_from_db()
        draft.item = item
        if checked_draft(draft, reconcile_post=posting is not None) != values or item.listings.filter(channel=Channel.OFFERUP).exclude(
            state__in=Listing.CLOSED,
        ).exists():
            raise ProviderError("This item already has an open OfferUp listing or its approved draft changed.")
        listing = Listing.objects.create(
            item=item, channel=Channel.OFFERUP, draft=draft, browser_account=account,
            remote_id=remote_id, url=result["url"], price=Decimal(values["price"]),
            state=ListingState.ACTIVE, observed_state=ListingState.ACTIVE,
            verification_source="marketplace", last_verified_at=timezone.now(),
        )
        account.offerup_form_labels = {
            "profile": profile, "form": posting.payload["form"] if posting else prepared["form"],
            "readback": labels,
        }
        account.save(update_fields=["offerup_form_labels"])
        if posting:
            Operation.objects.filter(pk=posting.pk).update(
                listing=listing, state=OperationState.VERIFIED, lease_until=None,
                message="OfferUp verified the published listing.",
            )
        if item.status in {ItemStatus.SOLD_PENDING, ItemStatus.SOLD_CLOSED}:
            sale = item.sales.filter(canceled_at__isnull=True).first()
            end_job(item, listing, sale)
        audit(item, "OfferUp publication verified", actor=request.user, source="marketplace", remote_id=remote_id)
        refresh_item(item)
    request.session.pop("offerup_prepared", None)
    return listing


@require_POST
@never_cache
def verify_offerup_draft(request, pk):
    draft = approved_offerup_draft(request, pk)
    form = ReadbackLabels(request.POST)
    if not form.is_valid():
        messages.error(request, "Identify the seller link and price on the posted listing page.")
        return redirect("offerup_draft", pk=pk)
    try:
        listing = register_listing(request, draft, form.cleaned_data)
        messages.success(request, "OfferUp verified the published listing.")
        if listing.state == ListingState.MANUAL:
            messages.warning(request, "This item has sold. Remove the OfferUp listing and verify the removal.")
        return redirect("detail", item_id=draft.item_id)
    except (ProviderError, ViewerError) as error:
        messages.error(request, str(error))
        messages.warning(request, "Publication is unverified. Check your OfferUp listings before posting again.")
    except IntegrityError:
        messages.error(request, "OfferUp listing already registered.")
    return redirect("offerup_draft", pk=pk)
