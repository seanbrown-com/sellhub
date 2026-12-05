from base64 import b64encode
from decimal import Decimal, InvalidOperation
import re

from deploy.viewer_policy import craigslist_listing, craigslist_public_url
from django import forms
from django.contrib import messages
from django.db import IntegrityError, transaction
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_variables
from django.views.decorators.http import require_POST

from .drafts import CraigslistDetailsForm, craigslist_details
from .inventory import audit
from .models import BrowserWorkflowAccount, Channel, Item, ItemStatus, Listing, ListingDraft, ListingState, OperationKind, OperationState
from .operations import end_job, refresh_item
from .photo_manifest import file_payloads
from .providers.base import ProviderError
from .workflow_verification import POST_KEYS, UNRESOLVED_POST
from .workflow_viewer import ViewerError, craigslist_browser_enabled, craigslist_viewer_allowed, current_viewer, viewer_request


POST_KEY_PREFIX = POST_KEYS[Channel.CRAIGSLIST]


def pending_post(draft):
    return draft.item.operations.filter(key=f"{POST_KEY_PREFIX}{draft.pk}", state__in=UNRESOLVED_POST).first()


def can_clear_post(posting):
    return bool(posting and not posting.payload.get("remote_id") and not posting.payload.get("url")
                and (posting.state == OperationState.MANUAL or (
                    posting.state == OperationState.PENDING and posting.lease_until
                    and posting.lease_until <= timezone.now()
                )))


class PublicListingForm(forms.Form):
    url = forms.URLField(label="Public Craigslist listing URL", max_length=800, assume_scheme="https")


def approved_draft(request, pk):
    if not craigslist_browser_enabled():
        raise Http404
    return get_object_or_404(ListingDraft.objects.select_related("item"), pk=pk, item__owner=request.user,
                            channel=Channel.CRAIGSLIST, approved_at__isnull=False, listing__isnull=True)


def active_seller(request, action, *, lock=False):
    current = current_viewer(request, Channel.CRAIGSLIST)
    accounts = BrowserWorkflowAccount.objects.select_for_update() if lock else BrowserWorkflowAccount.objects
    account = accounts.filter(pk=current.get("account"), owner=request.user, marketplace=Channel.CRAIGSLIST).first()
    saved = getattr(account, "browser_session", None)
    if (not account or not craigslist_viewer_allowed(account, action) or not saved or not current.get("id")
            or saved.expires_at <= timezone.now() or not account.craigslist_identity
            or saved.remote_identity != account.craigslist_identity or current.get("profile") != saved.remote_identity):
        raise ProviderError("Open the Craigslist viewer and verify the seller session with permission for this action.")
    return account, current["id"]


def approved_values(draft, *, reconcile=False):
    item = draft.item
    values = draft.snapshot
    try:
        price = Decimal(values["price"])
    except (InvalidOperation, KeyError, TypeError):
        raise ProviderError("Review the approved Craigslist price again.") from None
    sold = reconcile and item.status in {ItemStatus.SOLD_PENDING, ItemStatus.SOLD_CLOSED}
    if (not draft.approved_at or not item.approved_at or (item.frozen and not sold) or draft.revision != item.revision
            or not item.floor or not price.is_finite() or price < item.floor
            or item.listings.filter(channel=Channel.CRAIGSLIST).exclude(state__in=Listing.CLOSED).exists()):
        raise ProviderError("Review the current Craigslist draft and check whether an open listing already exists.")
    price_text = f"{price:.0f}" if price == price.to_integral_value() else f"{price:.2f}"
    details = craigslist_details(item, values)
    details.pop("subarea")
    return {"title": values["title"], "description": values["body"].replace("\r\n", "\n"), "price": price_text,
            **details}


def draft_page(request, draft, account, details_form=None):
    from .listing_review import reviewing_draft

    details = craigslist_details(draft.item, draft.snapshot)
    posting = pending_post(draft)
    return render(request, "resale/craigslist_draft.html", {
        "draft": draft, "item": draft.item, "account": account,
        "url_form": PublicListingForm(initial={"url": posting.payload.get("url")} if posting else None),
        "post_pending": bool(posting),
        "in_listing_review": reviewing_draft(request, draft),
        "can_clear_post": bool(account and can_clear_post(posting) and posting.browser_account_id == account.pk),
        "details_form": details_form if details_form is not None else CraigslistDetailsForm(initial=details),
        "missing_details": [CraigslistDetailsForm.base_fields[field].label
                            for field in ("manufacturer", "model_number", "condition_code") if not details[field]],
        "photo_choices": enumerate(draft.snapshot.get("photo_ids", []), 1),
    })


@never_cache
def craigslist_draft(request, pk):
    draft = approved_draft(request, pk)
    try:
        account, _ = active_seller(request, "publish")
    except ProviderError:
        account = None
    return draft_page(request, draft, account)


@require_POST
@never_cache
@sensitive_variables("payload", "photos")
def craigslist_prepare(request, pk):
    draft = approved_draft(request, pk)
    try:
        account, key = active_seller(request, "publish")
        action = request.POST.get("action")
        if pending_post(draft):
            raise ProviderError("Verify the pending Craigslist post before preparing another listing.")
        if action in {"save_start", "save_fill"}:
            from .listing_review import reviewing_draft

            if reviewing_draft(request, draft):
                raise ProviderError("Edit the Craigslist preview on the item, then select Craigslist again.")
            form = CraigslistDetailsForm(request.POST)
            if action == "save_start":
                form.fields["zip_code"].required = True
            if not form.is_valid():
                return draft_page(request, draft, account, form)
            with transaction.atomic():
                item = Item.objects.select_for_update().get(pk=draft.item_id, owner=request.user)
                draft.refresh_from_db()
                draft.item = item
                approved_values(draft)
                draft.snapshot = {**draft.snapshot, **craigslist_details(item, form.cleaned_data)}
                draft.save(update_fields=["snapshot"])
            action = "start" if action == "save_start" else "fill"
        values = approved_values(draft)
        if action == "start":
            if not values["zip_code"]:
                raise ProviderError("Review the Craigslist posting details and save a ZIP code before preparing the browser.")
            viewer_request(key, "clstart", {"draft": draft.pk, "subarea": draft.snapshot.get("subarea", ""),
                                             "category": draft.snapshot["category"], "values": values})
            messages.success(request, "Craigslist posting details are ready. Open the viewer to check them and continue to the map.")
        elif action == "fill":
            viewer_request(key, "clfill", {"values": values, "reply_options": True, "draft": draft.pk,
                                          "subarea": draft.snapshot.get("subarea", ""), "category": draft.snapshot["category"]})
            messages.success(request, "Approved fields and reply options filled. Check location and continue in Craigslist.")
        elif action == "photos":
            manifest = draft.snapshot.get("photo_manifest")
            if not manifest:
                raise ProviderError("Approve the current Craigslist photo selection first.")
            photos = file_payloads(draft.item, draft.snapshot["photo_ids"], manifest)
            selection = request.POST.get("photo", "")
            if selection:
                if selection not in {str(index) for index in range(1, len(photos) + 1)}:
                    raise ProviderError("Choose one of the approved photos.")
                photos = [photos[int(selection) - 1]]
            payload = [{"name": photo["name"], "buffer": b64encode(photo["buffer"]).decode()} for photo in photos]
            viewer_request(key, "clphotos", {"photos": payload})
            messages.success(request, "Craigslist confirmed the image count. Check the cover and photo order before continuing.")
        else:
            raise ProviderError("Choose Prepare in the Craigslist browser, Fill approved fields, or Add approved photos.")
    except (ProviderError, ViewerError) as error:
        messages.error(request, str(error))
    return redirect("craigslist_draft", pk=pk)


def register_listing(request, draft, remote_id, url):
    if craigslist_public_url(url) != url:
        raise ProviderError("Enter a public Craigslist listing URL from your seller dashboard.")
    account, key = active_seller(request, "publish")
    values = approved_values(draft, reconcile=True)
    observed = viewer_request(key, "clverify", {"url": url, "title": values["title"], "price": values["price"]})
    read_id = observed.get("remote_id", "")
    if (not re.fullmatch(r"\d{5,20}", read_id) or (remote_id and remote_id != read_id)
            or observed != {"remote_id": read_id, "url": url, "state": "active"}):
        raise ProviderError("Sell Hub could not verify the exact public Craigslist listing.")
    remote_id = read_id
    with transaction.atomic():
        item = Item.objects.select_for_update().get(pk=draft.item_id, owner=request.user)
        current_account, _ = active_seller(request, "publish", lock=True)
        draft.refresh_from_db()
        draft.item = item
        posting = pending_post(draft)
        if posting and (posting.browser_account_id != account.pk
                        or posting.state not in {OperationState.PENDING, OperationState.MANUAL}
                        or posting.payload.get("remote_id", remote_id) != remote_id
                        or (not posting.payload.get("remote_id") and posting.payload.get("url", url) != url)):
            raise ProviderError("Verify the Craigslist listing associated with this seller and attempt.")
        if current_account.pk != account.pk or approved_values(draft, reconcile=True) != values:
            raise ProviderError("The approved draft or connected Craigslist account changed during verification.")
        listing = Listing.objects.create(
            item=item, channel=Channel.CRAIGSLIST, draft=draft, browser_account=account, price=Decimal(values["price"]),
            remote_id=remote_id, url=url, state=ListingState.ACTIVE, observed_state=ListingState.ACTIVE,
            verification_source="marketplace", last_verified_at=timezone.now(),
        )
        if item.status in {ItemStatus.SOLD_PENDING, ItemStatus.SOLD_CLOSED}:
            end_job(item, listing, item.sales.filter(canceled_at__isnull=True).first())
        if posting:
            posting.listing = listing
            posting.state = OperationState.VERIFIED
            posting.message = "Craigslist publication verified."
            posting.lease_until = None
            posting.next_at = None
            posting.save(update_fields=["listing", "state", "message", "lease_until", "next_at"])
        audit(item, "Craigslist publication verified", actor=request.user, source="marketplace", remote_id=remote_id)
        refresh_item(item)
    return listing


@require_POST
@never_cache
def craigslist_register(request, pk):
    draft = approved_draft(request, pk)
    if request.POST.get("action") == "clear":
        try:
            with transaction.atomic():
                Item.objects.select_for_update().get(pk=draft.item_id, owner=request.user)
                account, _ = active_seller(request, "publish", lock=True)
                posting = pending_post(draft)
                if (not can_clear_post(posting) or posting.browser_account_id != account.pk
                        or request.POST.get("checked") != "1"):
                    raise ProviderError("Check your Craigslist postings and confirm the attempt before clearing it.")
                posting.state = OperationState.CANCELED
                posting.message = "Seller checked Craigslist and cleared the pending attempt."
                posting.next_at = posting.lease_until = None
                posting.save(update_fields=["state", "message", "next_at", "lease_until"])
            messages.info(request, "The pending Craigslist attempt was cleared.")
        except ProviderError as error:
            messages.error(request, str(error))
        return redirect("craigslist_draft", pk=pk)
    form = PublicListingForm(request.POST)
    url = craigslist_public_url(form.cleaned_data["url"]) if form.is_valid() else ""
    if not url:
        messages.error(request, "Enter the full public Craigslist listing URL from your seller dashboard.")
        return redirect("craigslist_draft", pk=pk)
    try:
        remote_id = (craigslist_listing(url) or ("", ""))[0]
        register_listing(request, draft, remote_id, url)
        messages.success(request, "Craigslist publication verified and tracked.")
        return redirect("detail", item_id=draft.item_id)
    except (ProviderError, ViewerError) as error:
        messages.error(request, str(error))
    except IntegrityError:
        messages.error(request, "That Craigslist listing is already tracked.")
    return redirect("craigslist_draft", pk=pk)


@require_POST
@never_cache
def craigslist_end(request, pk):
    if not craigslist_browser_enabled():
        raise Http404
    listing = get_object_or_404(Listing, pk=pk, item__owner=request.user, channel=Channel.CRAIGSLIST,
                                browser_account__isnull=False)
    try:
        account, key = active_seller(request, "end")
        version = listing.version
        url, remote_id = listing.url, listing.remote_id
        if listing.browser_account_id != account.pk:
            raise ProviderError("Resume the Craigslist seller account linked to this listing.")
        observed = viewer_request(key, "clended", {"url": url, **({"remote_id": remote_id} if not craigslist_listing(url) else {})})
        if observed != {"remote_id": remote_id, "url": url, "state": "ended"}:
            raise ProviderError("Craigslist did not confirm removal of this exact listing.")
        with transaction.atomic():
            item = Item.objects.select_for_update().get(pk=listing.item_id, owner=request.user)
            current_account, _ = active_seller(request, "end", lock=True)
            listing = Listing.objects.select_for_update().get(pk=listing.pk)
            if (listing.browser_account_id != current_account.pk or listing.version != version
                    or (listing.url, listing.remote_id) != (url, remote_id)):
                raise ProviderError("The tracked Craigslist listing changed during verification. Reload and check again.")
            if listing.state not in Listing.CLOSED:
                listing.state = listing.observed_state = ListingState.ENDED
                listing.verification_source = "marketplace"
                listing.last_verified_at = timezone.now()
                listing.last_error = ""
                listing.version += 1
                listing.save()
                listing.operations.filter(kind=OperationKind.END).update(
                    state=OperationState.VERIFIED, next_at=None, message="Craigslist confirmed removal.",
                )
                audit(item, "Craigslist removal verified", actor=request.user, source="marketplace", remote_id=remote_id)
                refresh_item(item)
        messages.success(request, "Craigslist confirmed that the listing is unavailable.")
    except (ProviderError, ViewerError) as error:
        messages.error(request, str(error))
    return redirect("detail", item_id=listing.item_id)
