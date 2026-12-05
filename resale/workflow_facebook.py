from base64 import b64encode
from uuid import uuid4

from django import forms
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_variables
from django.views.decorators.http import require_http_methods

from .channels import assisted_listing
from .inventory import audit
from .models import BrowserWorkflowAccount, Channel, Item, ItemStatus, Listing, ListingDraft, ListingState, OperationKind, OperationState
from .operations import IN_PROGRESS, assert_lease, end_job, enqueue, finish, locked, refresh_item, remember_id
from .photo_manifest import file_payloads
from .providers.base import Observation, ProviderError
from .providers.facebook import CONDITIONS, ITEM_URL, Facebook, amount, available_for, identifier, managed_browser
from .workflow_capabilities import has_attestation
from .workflow_verification import persist_check, retry_or_review


class PublishForm(forms.Form):
    account = forms.ModelChoiceField(queryset=BrowserWorkflowAccount.objects.none(), label="Facebook seller")
    condition = forms.ChoiceField(choices=CONDITIONS)
    location = forms.CharField(max_length=100, label="Facebook listing location (city and state)")
    confirm = forms.BooleanField(label="I checked the location and USD currency in Facebook and approve publishing for local pickup")


def seller_accounts(owner):
    return BrowserWorkflowAccount.objects.filter(owner=owner, marketplace=Channel.FACEBOOK, revoked_at__isnull=True)


def publishing_account(owner):
    if not available_for(owner):
        return None
    accounts = [account for account in seller_accounts(owner).exclude(facebook_seller_id="")
                if permitted(account, "inventory") and permitted(account, "publish")]
    return accounts[0] if len(accounts) == 1 else None


def permitted(account, action):
    return bool(account and available_for(account.owner) and account.marketplace == Channel.FACEBOOK and not account.revoked_at
                and has_attestation(account, action))


def require_seller(account, action):
    if not permitted(account, "inventory") or not permitted(account, action) or not account.facebook_seller_id:
        raise ProviderError("Link the Facebook seller and record permissions in Settings under Browser-based integrations.")
    return account.facebook_seller_id


def owned_account(request, pk):
    if not available_for(request.user):
        raise Http404
    return get_object_or_404(seller_accounts(request.user), pk=pk)


@never_cache
@require_http_methods(["GET", "POST"])
def seller_inventory(request, pk):
    from .tasks import notify_worker

    account = owned_account(request, pk)
    can_read = permitted(account, "inventory")
    inventory_jobs = account.operation_set.filter(kind=OperationKind.OWNED_INVENTORY).order_by("-created_at")
    catalogs = inventory_jobs.filter(key__startswith="facebook-catalog:")
    runs = inventory_jobs.exclude(key__startswith="facebook-catalog:")
    if request.method == "GET":
        return render(request, "resale/facebook_seller.html", {"account": account, "permitted": can_read,
            "managed_browser": managed_browser(),
            "latest": runs.first() if can_read else None, "catalog": catalogs.first() if can_read else None})
    try:
        if not can_read:
            raise ProviderError("Record permission to read this Facebook seller inventory.")
        with transaction.atomic():
            account = seller_accounts(request.user).select_for_update().get(pk=account.pk)
            if not permitted(account, "inventory"):
                raise ProviderError("Facebook inventory permission is no longer active.")
            catalog = request.POST.get("action") == "categories"
            if catalog:
                require_seller(account, "inventory")
            if not inventory_jobs.filter(state__in=IN_PROGRESS).exists():
                kind = "catalog" if catalog else "inventory"
                enqueue(request.user, OperationKind.OWNED_INVENTORY, f"facebook-{kind}:{pk}:{uuid4().hex}",
                        browser_account=account, payload={"seller_id": account.facebook_seller_id, "catalog": catalog})
                notify_worker()
                messages.info(request, "Facebook category lookup queued." if catalog else "Facebook seller inventory read queued.")
    except ProviderError as error:
        messages.error(request, str(error))
    return redirect("facebook_inventory", pk=pk)


def inventory_read(op):
    account = op.browser_account
    if not account or account.owner_id != op.owner_id or not permitted(account, "inventory"):
        raise ProviderError("Facebook seller inventory permission is unavailable.")
    with Facebook() as client:
        if op.payload.get("catalog"):
            seller = require_seller(account, "inventory")
            if op.payload.get("seller_id") != seller:
                raise ProviderError("The linked Facebook seller changed before category lookup.")
            client.owned(seller)
            categories = client.categories()
            with transaction.atomic():
                _, current = locked(op.pk)
                assert_lease(current, op)
                account = BrowserWorkflowAccount.objects.select_for_update().get(pk=account.pk, owner_id=op.owner_id)
                if require_seller(account, "inventory") != seller:
                    raise ProviderError("The linked Facebook seller changed during category lookup.")
                finish(op, OperationState.VERIFIED, "Facebook returned the listing category catalog.",
                       result={"categories": categories})
            return
        rows = client.inventory()
        anchor = next(iter(rows), None)
        if not anchor:
            raise ProviderError("Keep an existing listing on the Facebook Selling page to verify the seller.")
        seller = client.detail(anchor)["seller_id"]
    with transaction.atomic():
        _, current = locked(op.pk)
        assert_lease(current, op)
        account = BrowserWorkflowAccount.objects.select_for_update().get(pk=account.pk, owner_id=op.owner_id)
        if (not permitted(account, "inventory") or account.facebook_seller_id not in ("", seller)
                or op.payload.get("seller_id") not in ("", seller)):
            raise ProviderError("The Facebook browser seller or inventory permission changed.")
        if not account.facebook_seller_id:
            account.facebook_seller_id = seller
            account.save(update_fields=["facebook_seller_id"])
        tracked = dict(Listing.objects.filter(item__owner_id=op.owner_id, channel=Channel.FACEBOOK,
                                              remote_id__in=rows).values_list("remote_id", "item_id"))
        finish(op, OperationState.VERIFIED, "Facebook verified the seller and returned inventory.", result={
            "seller_name": str(rows[anchor].get("seller_name") or "")[:100],
            "listings": [{"remote_id": pk, "url": ITEM_URL.format(pk), "title": str(row.get("title") or "")[:200],
                          "price": str(row.get("price") or "")[:40], "location": str(row.get("location") or "")[:100],
                          "category": str(row.get("category_id") or "")[:40], "sold": row["is_sold"],
                          "item_id": str(tracked[pk]) if pk in tracked else ""} for pk, row in rows.items()][:100],
        })


def approved_copy(item, draft):
    if (not draft.approved_at or not item.approved_at or item.frozen or item.revision != draft.revision
            or item.floor is None or not draft.snapshot.get("photo_manifest")):
        raise ProviderError("Approve a current Facebook preview, price floor, and photo selection first.")
    data = draft.snapshot
    price = amount(data["price"])
    if price < item.floor:
        raise ProviderError("The approved Facebook price is below the item floor.")
    return {"title": data["title"], "description": data["body"], "price": str(price),
            "category_id": identifier(data.get("category")), "delivery_types": ["IN_PERSON"]}


def queue_publication(item, draft, account, condition, location):
    """Call with the inventory item and selected seller locked."""
    seller = require_seller(account, "publish")
    if account.owner_id != item.owner_id or draft.item_id != item.pk or draft.channel != Channel.FACEBOOK:
        raise ProviderError("Review the Facebook seller and listing before publishing.")
    copy = approved_copy(item, draft)
    if condition not in dict(CONDITIONS) or not location:
        raise ProviderError("Choose the Facebook condition and confirm the listing location.")
    if Listing.objects.filter(draft=draft).exists() or item.listings.filter(channel=Channel.FACEBOOK).exclude(
        state__in=Listing.CLOSED,
    ).exists():
        raise ProviderError("This item already has a Facebook listing or a publication attempt.")
    listing = Listing.objects.create(item=item, draft=draft, channel=Channel.FACEBOOK, browser_account=account,
                                     state=ListingState.PUBLISHING, price=amount(copy["price"]))
    enqueue(item.owner, OperationKind.PUBLISH, f"publish:{listing.pk}", item=item, listing=listing, browser_account=account,
            payload={"seller_id": seller, "condition": condition, "location": location})
    refresh_item(item)


@never_cache
@require_http_methods(["GET", "POST"])
def draft_page(request, pk):
    from .tasks import notify_worker

    if not available_for(request.user):
        raise Http404
    draft = get_object_or_404(ListingDraft.objects.select_related("item"), pk=pk, channel=Channel.FACEBOOK,
                             approved_at__isnull=False, item__owner=request.user)
    form = PublishForm(request.POST if request.method == "POST" else None)
    form.fields["account"].queryset = seller_accounts(request.user).exclude(facebook_seller_id="")
    if request.method == "POST" and form.is_valid():
        try:
            with transaction.atomic():
                item = Item.objects.select_for_update().get(pk=draft.item_id)
                account = seller_accounts(request.user).select_for_update().get(pk=form.cleaned_data["account"].pk)
                draft.refresh_from_db()
                queue_publication(item, draft, account, form.cleaned_data["condition"], form.cleaned_data["location"])
                notify_worker()
            return redirect("detail", item_id=item.pk)
        except (ProviderError, IntegrityError) as error:
            form.add_error(None, str(error) if isinstance(error, ProviderError) else "A Facebook listing already exists.")
    seller = publishing_account(request.user) if managed_browser() else None
    return render(request, "resale/facebook_draft.html", {"draft": draft, "form": form, "viewer_account": seller})


def guard_write(op, action, stage):
    with transaction.atomic():
        item, current = locked(op.pk)
        assert_lease(current, op)
        listing = current.listing
        account = BrowserWorkflowAccount.objects.select_for_update().get(pk=current.browser_account_id, owner_id=op.owner_id)
        if (current.write_checkpoint or listing.channel != Channel.FACEBOOK
                or listing.browser_account_id != account.pk or require_seller(account, action) != op.payload["seller_id"]):
            raise ProviderError("The Facebook seller or listing changed before the write.")
        if action == "publish":
            approved_copy(item, listing.draft)
        current.write_checkpoint = op.write_checkpoint = stage
        current.save(update_fields=["write_checkpoint"])


@sensitive_variables("photos", "payload")
def run_publish(op):
    listing, account = op.listing, op.browser_account
    seller = require_seller(account, "publish")
    if seller != op.payload["seller_id"] or account.owner_id != op.owner_id:
        raise ProviderError("The linked Facebook seller changed after approval.")
    with Facebook() as client:
        if not op.write_checkpoint:
            payload = approved_copy(listing.item, listing.draft)
            snapshot = listing.draft.snapshot
            photos = file_payloads(listing.item, snapshot["photo_ids"], snapshot["photo_manifest"])
            client.owned(seller)
            guard_write(op, "publish", "facebook_create_requested")
            payload.update(condition=op.payload["condition"], photos=[
                {"filename": photo["name"], "mime": photo["mimeType"], "data": b64encode(photo["buffer"]).decode()}
                for photo in photos
            ])
            remember_id(op, client.create(payload))
        if not listing.remote_id:
            return finish(op, OperationState.MANUAL, "Facebook publication is uncertain. Check Selling before trying again.",
                          listing_state=ListingState.PENDING)
        observed = selling_observation(op, client=client)
        if observed:
            return persist_check(op, account, observed)
    return retry_or_review(op, "Facebook has not confirmed the exact listing is active in Selling.")


def selling_observation(op, *, client=None):
    listing, account = op.listing, op.browser_account
    publishing = op.kind == OperationKind.PUBLISH
    seller = require_seller(account, "publish" if publishing else "inventory")
    if account.owner_id != op.owner_id or (publishing and seller != op.payload.get("seller_id")):
        raise ProviderError("The linked Facebook seller has changed.")
    if client is None:
        with Facebook() as client:
            return selling_observation(op, client=client)
    remote_id = identifier(listing.remote_id)
    inventory, row = client.owned(seller, remote_id)
    state = (ListingState.SOLD if inventory[remote_id].get("is_sold") is True
             else client.selling_status(remote_id, row.get("title") or ""))
    if state == ListingState.ACTIVE and (publishing or listing.state == ListingState.PENDING):
        publish = op if publishing else listing.operations.filter(kind=OperationKind.PUBLISH).first()
        location = publish.payload.get("location", "") if publish else ""
        if (not listing.draft_id or row.get("title") != listing.draft.snapshot["title"]
                or amount(row.get("price_amount")) != listing.price
                or (location and str(row.get("location", "")).strip().casefold() != location.strip().casefold())):
            raise ProviderError("Facebook returned different details for the approved listing. Review it in Selling.")
    return Observation(remote_id, state, ITEM_URL.format(remote_id)) if state else None


def run_end(op):
    listing, account = op.listing, op.browser_account
    seller = require_seller(account, "end")
    remote_id = identifier(listing.remote_id)
    if (seller != op.payload["seller_id"] or account.owner_id != op.owner_id
            or remote_id != op.payload.get("remote_id") or not listing.url):
        raise ProviderError("The Facebook seller or tracked listing changed before removal.")
    with Facebook() as client:
        if not op.write_checkpoint:
            client.owned(seller, remote_id)
            guard_write(op, "end", "facebook_delete_requested")
            client.delete(remote_id)
            with transaction.atomic():
                _, current = locked(op.pk)
                assert_lease(current, op)
                current.payload = op.payload = {**op.payload, "deleted_id": remote_id}
                current.save(update_fields=["payload"])
        if op.payload.get("deleted_id") != remote_id:
            return finish(op, OperationState.MANUAL, "Facebook did not provide a deletion receipt. Check the listing yourself.",
                          listing_state=ListingState.MANUAL)
        if remote_id in client.inventory():
            raise ProviderError("Facebook still shows the listing in Selling after deletion.", retryable=True)
    finish(op, OperationState.VERIFIED, "Facebook confirmed deletion and the listing is absent from Selling.",
           observation=Observation(remote_id, ListingState.ENDED, ITEM_URL.format(remote_id)), listing_state=ListingState.ENDED)


class ConfirmListingForm(forms.Form):
    account = forms.ModelChoiceField(queryset=BrowserWorkflowAccount.objects.none(), label="Facebook seller")
    url = forms.URLField(label="Public Facebook item URL", max_length=800, assume_scheme="https")
    confirm = forms.BooleanField(label="I checked that this exact listing is visible to buyers with the intended details")


def confirm_listing(request, listing, form):
    seller_account = form.cleaned_data["account"]
    seller = require_seller(seller_account, "inventory")
    remote_id, url = assisted_listing(Channel.FACEBOOK, form.cleaned_data["url"])
    if ((listing.remote_id and listing.remote_id != remote_id)
            or (listing.browser_account_id and listing.browser_account_id != seller_account.pk)):
        raise ProviderError("Use the Facebook seller and exact listing already linked to this item.")
    with Facebook() as client:
        _, row = client.owned(seller, remote_id)
    with transaction.atomic():
        item = Item.objects.select_for_update().get(pk=listing.item_id)
        current = Listing.objects.select_for_update().get(pk=listing.pk)
        account = seller_accounts(request.user).select_for_update().get(pk=seller_account.pk)
        if (require_seller(account, "inventory") != seller or current.version != listing.version
                or current.state in Listing.CLOSED or item.status == ItemStatus.ARCHIVED
                or current.operations.filter(state__in=IN_PROGRESS).exists()):
            raise ProviderError("The Facebook listing changed or has a job in progress. Reload and check again.")
        publish = current.operations.filter(kind=OperationKind.PUBLISH).first()
        if (row.get("is_sold") is not False or amount(row.get("price_amount")) != current.price
                or (current.draft_id and row.get("title") != current.draft.snapshot.get("title"))
                or (publish and str(row.get("location", "")).strip().casefold() != publish.payload["location"].strip().casefold())):
            raise ProviderError("Facebook did not show the expected title, price, and location on an unsold listing.")
        current.browser_account, current.remote_id, current.url = account, remote_id, url
        current.state = current.observed_state = ListingState.ACTIVE
        current.verification_source, current.last_verified_at, current.last_error = "owner", timezone.now(), ""
        current.version += 1
        current.save()
        if publish:
            current.operations.filter(pk=publish.pk).update(state=OperationState.VERIFIED,
                                                             message="Owner confirmed the Facebook listing is visible to buyers.")
        if item.frozen:
            end_job(item, current, item.sales.filter(canceled_at__isnull=True).first())
        audit(item, "Facebook listing confirmed by owner", actor=request.user, channel=Channel.FACEBOOK, listing=current.pk)
        refresh_item(item)


def request_deletion(request, listing):
    if request.POST.get("confirm_delete") != "yes":
        raise ProviderError("Confirm permanent deletion of this exact Facebook listing.")
    with transaction.atomic():
        item = Item.objects.select_for_update().get(pk=listing.item_id)
        listing = Listing.objects.select_for_update().get(pk=listing.pk)
        if not listing.browser_account_id or listing.state in Listing.CLOSED:
            raise ProviderError("Link an open Facebook listing to your seller before deleting it.")
        account = seller_accounts(request.user).select_for_update().get(pk=listing.browser_account_id)
        seller = require_seller(account, "end")
        remote_id, _ = assisted_listing(Channel.FACEBOOK, listing.url)
        if remote_id != listing.remote_id or listing.operations.filter(state__in=IN_PROGRESS).exists():
            raise ProviderError("Check the exact Facebook listing and wait for any current job to finish.")
        job = end_job(item, listing, item.sales.filter(canceled_at__isnull=True).first())
        if job.write_checkpoint:
            raise ProviderError("An earlier Facebook deletion is unverified. Check the listing in Facebook before proceeding.")
        job.browser_account, job.payload = account, {"seller_id": seller, "remote_id": remote_id}
        job.state, job.attempts, job.next_at, job.message = OperationState.QUEUED, 0, timezone.now(), ""
        job.save(update_fields=["browser_account", "payload", "state", "attempts", "next_at", "message"])
        listing.state = ListingState.ENDING
        listing.save(update_fields=["state", "updated_at"])
        refresh_item(item)


@never_cache
@require_http_methods(["GET", "POST"])
def listing_page(request, pk):
    from .tasks import notify_worker

    if not available_for(request.user):
        raise Http404
    listing = get_object_or_404(Listing.objects.select_related("item", "browser_account"), pk=pk,
                               item__owner=request.user, channel=Channel.FACEBOOK)
    confirm = ConfirmListingForm(request.POST if request.POST.get("action") == "confirm" else None,
                                 initial={"url": listing.url, "account": listing.browser_account_id})
    confirm.fields["account"].queryset = seller_accounts(request.user).exclude(facebook_seller_id="")
    if request.method == "POST":
        try:
            if request.POST.get("action") == "delete":
                request_deletion(request, listing)
                notify_worker()
                messages.info(request, "Facebook deletion queued.")
                return redirect("detail", item_id=listing.item_id)
            if confirm.is_valid():
                confirm_listing(request, listing, confirm)
                messages.success(request, "Facebook listing linked and visibility recorded.")
                return redirect("detail", item_id=listing.item_id)
        except (ProviderError, ValidationError, IntegrityError) as error:
            message = "That Facebook listing is already tracked." if isinstance(error, IntegrityError) else str(error)
            messages.error(request, message)
    return render(request, "resale/facebook_listing.html", {"listing": listing, "confirm_form": confirm,
                                                              "can_delete": permitted(listing.browser_account, "end")})
