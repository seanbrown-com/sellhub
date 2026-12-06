from base64 import b64decode, b64encode
from datetime import timedelta

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST

from . import assisted_marketplaces, marketplace_config, workflow_craigslist, workflow_facebook, workflow_offerup
from .browser_settings import BROWSER_CHANNELS, composer_accounts, integration_accounts
from .channels import DIRECT, GUIDED, publish_environment
from .drafts import DraftForm, draft_digest, eligibility, preview
from .models import Channel, Connection, Item, Listing, ListingDraft, ListingState, Operation, OperationKind, OperationState
from .operations import approve_publish
from .photo_manifest import file_payloads
from .providers.base import ProviderError
from .providers.facebook import CONDITIONS as FACEBOOK_CONDITIONS, managed_browser
from .workflow_verification import POST_KEYS, UNRESOLVED_POST, schedule_after_submit
from .workflow_viewer import ViewerError, current_viewer, live_viewer_allowed, resume_saved_viewer, viewer_request


SESSION_KEY = "listing_review"
REVIEW_CHANNELS = (*BROWSER_CHANNELS, Channel.FACEBOOK)


def connections_for(owner):
    return {row.channel: row for row in Connection.objects.filter(owner=owner, enabled=True)
            if row.encrypted_credentials and row.region == "US" and row.channel in DIRECT
            and row.environment == publish_environment(row.channel, owner.pk) and marketplace_config.has_matching_application(row)}


def browser_sellers(request):
    accounts = {}
    for account in integration_accounts(request.user).select_related("browser_session"):
        session = getattr(account, "browser_session", None)
        if (not session or not session.remote_identity or session.expires_at <= timezone.now()
                or not live_viewer_allowed(account)):
            continue
        publishing_allowed = (workflow_offerup.offerup_viewer_allowed(account, "publish") if account.marketplace == Channel.OFFERUP
                              else workflow_craigslist.craigslist_viewer_allowed(account, "publish"))
        if publishing_allowed and (account.marketplace not in accounts
                                   or current_viewer(request, account.marketplace).get("account") == account.pk):
            accounts[account.marketplace] = account
    return accounts


def has_pending_post(item, channel):
    return channel in POST_KEYS and item.operations.filter(key__startswith=POST_KEYS[channel],
                                                          state__in=UNRESOLVED_POST).exists()


def publishing_accounts(request, connections):
    sellers = {**dict.fromkeys(GUIDED), **connections, **browser_sellers(request)}
    facebook = workflow_facebook.publishing_account(request.user)
    if facebook:
        sellers[Channel.FACEBOOK] = facebook
    return sellers


def rows_for(request, item, connections):
    sellers = publishing_accounts(request, connections)
    composers = {account.marketplace for account in composer_accounts(item.owner)}
    drafts = {draft.channel: draft for draft in item.drafts.filter(revision=item.revision).order_by("pk")}
    open_listings = {listing.channel: listing for listing in item.listings.exclude(state__in=Listing.CLOSED)}
    for channel in Channel:
        if channel not in sellers:
            continue
        connection = sellers[channel]
        initial = drafts[channel].snapshot if channel in drafts else draft_values(item, channel, connection)
        allowed = eligibility(item, channel) and channel not in open_listings and not has_pending_post(item, channel)
        if channel in GUIDED:
            account = "Browser preparation" if channel in composers else "Seller handoff"
            mode = "composer" if channel in composers else "manual"
        else:
            account = str(connection.account if channel in DIRECT else connection.label)
            mode = "api" if channel in DIRECT else "preview"
        yield {"channel": channel, "account": account,
               "environment": connection.environment if channel in DIRECT else "", "allowed": allowed, "mode": mode,
               "form": DraftForm(channel, prefix=channel, initial=initial), "current": open_listings.get(channel)}


def draft_values(item, channel, seller):
    if channel in GUIDED:
        defaults = {}
    elif channel in DIRECT:
        defaults = seller.defaults
    else:
        defaults = seller.listing_defaults
    return preview(item, channel, defaults)


def editable_draft(item, channel, seller):
    if item.frozen or not item.approved_at or not item.ask or not item.floor or not item.photos.exists():
        raise ValidationError("Confirm the item, asking price, minimum, and photos before preparing a listing.")
    if not eligibility(item, channel) or item.listings.filter(channel=channel).exclude(state__in=Listing.CLOSED).exists():
        raise ValidationError(f"Review eligibility or close the current {Channel(channel).label} listing first.")
    if has_pending_post(item, channel):
        raise ValidationError(f"Verify the pending {Channel(channel).label} attempt before preparing another listing.")
    draft = item.drafts.filter(channel=channel, revision=item.revision, listing__isnull=True).order_by("-pk").first()
    if draft:
        return draft
    previous = None
    if channel in GUIDED:
        previous = item.drafts.filter(channel=channel, revision=item.revision,
                                      listing__state=ListingState.CANCELED).order_by("-pk").first()
    return ListingDraft.objects.create(item=item, channel=channel, revision=item.revision,
                                       snapshot=previous.snapshot if previous else draft_values(item, channel, seller))


def validated_snapshot(form, floor):
    if not form.is_valid():
        errors = "; ".join(f"{form.fields[key].label or key}: {' '.join(values)}"
                           if key in form.fields else " ".join(values) for key, values in form.errors.items())
        raise ValidationError(errors)
    values = form.cleaned_data
    if values["price"] < floor:
        raise ValidationError("The marketplace price must meet the approved minimum.")
    return {**values, "price": str(values["price"]), "reviewed": True}


def edit_preview(request, item, channel):
    sellers = publishing_accounts(request, connections_for(item.owner))
    if channel not in sellers:
        raise ValidationError("Connect the marketplace before editing its preview.")
    draft = editable_draft(item, channel, sellers[channel])
    data = validated_snapshot(DraftForm(channel, request.POST, prefix=channel), item.floor)
    draft.snapshot = data
    draft.approved_at = None
    draft.save(update_fields=["snapshot", "approved_at"])
    return redirect(reverse("detail", args=[item.pk]) + "#previews")


def reviewing_draft(request, draft):
    return any(entry["draft"] == draft.pk and entry["digest"] == draft_digest(draft)
               for entry in request.session.get(SESSION_KEY, {}).get("entries", []))


def queue_api_publications(item, drafts):
    api_ids = [draft.pk for draft in drafts if draft.channel in DIRECT]
    if api_ids:
        approve_publish(item, api_ids)
    return bool(api_ids)


def start_manual_posting(item, drafts):
    guided_drafts = [draft for draft in drafts if draft.channel in GUIDED]
    for draft in guided_drafts:
        assisted_marketplaces.start_handoff(item, draft)
    return bool(guided_drafts)


def publication_result(request, item, api_queued, manual_started):
    if api_queued:
        messages.info(request, "API publication queued. Active marketplaces appear after verification.")
    if manual_started:
        return redirect(reverse("detail", args=[item.pk]) + "#channels")
    return redirect("dashboard")


def begin(request, item):
    chosen = set(request.POST.getlist("marketplace"))
    sellers = publishing_accounts(request, connections_for(item.owner))
    if not chosen or not chosen <= sellers.keys():
        raise ValidationError("Select at least one available marketplace.")
    needs_review = chosen.intersection(REVIEW_CHANNELS)
    if not needs_review and request.POST.get("intent") != "publish":
        raise ValidationError("Select the marketplaces and use the publishing button on the item page.")
    photo_ids = list(item.photos.values_list("pk", flat=True))
    drafts = []
    for channel in Channel:
        if channel not in chosen:
            continue
        draft = editable_draft(item, channel, sellers[channel])
        try:
            checked = validated_snapshot(DraftForm(channel, draft.snapshot), item.floor)
        except ValidationError as error:
            raise ValidationError(f"Edit the {channel.label} preview. {error.messages[0]}") from None
        if channel == Channel.FACEBOOK and not all(checked.get(key) for key in ("category", "condition_code", "location")):
            raise ValidationError("Edit the Facebook Marketplace preview and enter its category, condition, and location.")
        if channel == Channel.FACEBOOK:
            checked["shipping"] = "Local pickup"
        if draft.approved_at and (draft.snapshot.get("photo_ids") != photo_ids
                                  or draft.snapshot.get("approved_floor") != str(item.floor)):
            draft.approved_at = None
        draft.snapshot = {**draft.snapshot, **checked}
        draft.save(update_fields=["snapshot", "approved_at"])
        drafts.append(draft)
    drafts_to_approve = [draft.pk for draft in drafts if draft.channel not in DIRECT and not draft.approved_at]
    if drafts_to_approve:
        approve_publish(item, drafts_to_approve)
        for draft in drafts:
            draft.refresh_from_db()
    if not needs_review:
        api_queued = queue_api_publications(item, drafts)
        manual_started = start_manual_posting(item, drafts)
        if request.session.get(SESSION_KEY, {}).get("item") == str(item.pk):
            request.session.pop(SESSION_KEY)
        return publication_result(request, item, api_queued, manual_started)
    request.session[SESSION_KEY] = {"item": str(item.pk), "revision": item.revision, "photos": photo_ids, "entries": [
        {"draft": draft.pk, "channel": draft.channel, "seller": getattr(sellers[draft.channel], "pk", None),
         "digest": draft_digest(draft)}
        for draft in drafts
    ]}
    url = reverse("listing_review", args=[item.pk])
    return redirect(url + ("?prepare=1" if chosen.intersection(BROWSER_CHANNELS) else ""))


def selection(request, item):
    selected = request.session.get(SESSION_KEY, {})
    if selected.get("item") != str(item.pk) or selected.get("revision") != item.revision or item.frozen:
        raise ValidationError("Select marketplaces again after reviewing the current item.")
    if not any(entry["channel"] in REVIEW_CHANNELS for entry in selected["entries"]):
        raise ValidationError("Select the marketplaces and use the publishing button on the item page.")
    if list(item.photos.values_list("pk", flat=True)) != selected["photos"]:
        raise ValidationError("The item photos changed. Preview the selected marketplaces again.")
    drafts = item.drafts.in_bulk(entry["draft"] for entry in selected["entries"])
    for entry in selected["entries"]:
        draft = drafts.get(entry["draft"])
        if not draft or draft_digest(draft) != entry["digest"]:
            raise ValidationError("A marketplace draft changed. Preview the selected marketplaces again.")
        if draft.approved_at and draft.snapshot.get("approved_floor") != str(item.floor):
            raise ValidationError("The minimum price changed. Preview the selected marketplaces again.")
    return selected, drafts


def browser_session(request, entry):
    if entry["channel"] == Channel.OFFERUP:
        account, key = workflow_offerup.active_offerup_connection(request)
    else:
        account, key = workflow_craigslist.active_seller(request, "publish")
    if entry["seller"] != account.pk:
        raise ProviderError("Open the browser for the seller selected in this review.")
    return account, key


def review_ready(selected):
    return all(entry["channel"] not in BROWSER_CHANNELS or entry.get("ready") for entry in selected["entries"])


@never_cache
def review_page(request, item_id):
    item = get_object_or_404(Item, owner=request.user, pk=item_id)
    try:
        selected, drafts = selection(request, item)
    except ValidationError as error:
        messages.error(request, error.messages[0])
        return redirect("detail", item_id=item.pk)
    rows = []
    for entry in selected["entries"]:
        if entry["channel"] not in REVIEW_CHANNELS:
            continue
        draft = drafts[entry["draft"]]
        if entry["channel"] == Channel.FACEBOOK:
            entry = {**entry, "condition_label": dict(FACEBOOK_CONDITIONS).get(draft.snapshot.get("condition_code"))}
        rows.append((entry, draft))
    return render(request, "resale/listing_review.html", {
        "item": item, "rows": rows,
        "browser_channels": BROWSER_CHANNELS,
        "api_channels": [Channel(entry["channel"]).label for entry in selected["entries"] if entry["channel"] in DIRECT],
        "manual_channels": [Channel(entry["channel"]).label for entry in selected["entries"] if entry["channel"] in GUIDED],
        "facebook_managed_browser": managed_browser(),
        "ready": review_ready(selected),
        "auto_prepare": request.GET.get("prepare") == "1",
    })


def capture_data(request, draft, account, key, photo_count):
    if draft.channel == Channel.CRAIGSLIST:
        return {"draft": draft.pk, "values": workflow_craigslist.approved_values(draft), "photo_count": photo_count}
    prepared = workflow_offerup.prepared_for(request, draft, account)
    return {"token": prepared.get("token") if prepared.get("viewer") == key else None}


def prepare_for_review(request, draft, account, key, data):
    if draft.channel == Channel.CRAIGSLIST:
        if not data["values"]["zip_code"]:
            raise ProviderError("Enter a Craigslist ZIP code in Review & confirm or Listing Setup.")
        photos = file_payloads(draft.item, draft.snapshot["photo_ids"], draft.snapshot["photo_manifest"])
        viewer_request(key, "clstage", {**data, "subarea": draft.snapshot.get("subarea", ""),
                       "category": draft.snapshot["category"], "photos": [
                           {"name": photo["name"], "buffer": b64encode(photo["buffer"]).decode()} for photo in photos
                       ]})
        return
    if data.get("token"):
        return
    form = workflow_offerup.PrepareOfferUpForm({
        **{name: field.initial for name, field in workflow_offerup.FormLabels.base_fields.items() if field.initial},
        **account.offerup_form_labels.get("form", {}), **account.listing_defaults,
        **{name: draft.snapshot[name] for name in ("location", "location_zip") if draft.snapshot.get(name)},
    })
    if not form.is_valid():
        raise ProviderError("Save the OfferUp listing location and field labels in Listing Setup.")
    workflow_offerup.prepare_offerup(request, draft, form.cleaned_data, open_post=True)


@require_POST
@never_cache
def capture(request, item_id, channel):
    item = get_object_or_404(Item, owner=request.user, pk=item_id)
    prepare = request.POST.get("prepare") == "1"
    entry = None
    try:
        selected, drafts = selection(request, item)
        entry = next((row for row in selected["entries"] if row["channel"] == channel and channel in BROWSER_CHANNELS), None)
        if not entry:
            raise Http404
        if prepare:
            seller = browser_sellers(request).get(channel)
            if not seller or seller.pk != entry["seller"]:
                raise ProviderError("Reconnect the selected seller before preparing its preview.")
            resume_saved_viewer(request, seller)
        account, key = browser_session(request, entry)
        draft = drafts[entry["draft"]]
        photo_count = len(selected["photos"])
        data = capture_data(request, draft, account, key, photo_count)
        result = viewer_request(key, "capturereview", data)
        if prepare and not result["ready"]:
            problem = ""
            try:
                prepare_for_review(request, draft, account, key, data)
            except (ProviderError, ViewerError) as error:
                problem = str(error)
            result = viewer_request(key, "capturereview", capture_data(request, draft, account, key, photo_count))
            if problem and not result["ready"]:
                result["message"] = problem
        entry.update(review=result["review"], viewer=key, ready=result["ready"], message=result["message"])
        request.session[SESSION_KEY] = selected
    except (ValidationError, ProviderError, ViewerError) as error:
        problem = error.messages[0] if isinstance(error, ValidationError) else str(error)
        if entry is not None:
            entry.update(review="", ready=False, message=problem)
            request.session[SESSION_KEY] = selected
        elif request.POST.get("background") == "1":
            return JsonResponse({"image": "", "message": problem, "ready": False}, status=409)
        else:
            messages.error(request, problem)
    if request.POST.get("background") == "1":
        url = reverse("listing_review_image", args=[item.pk, channel])
        return JsonResponse({"image": url + "?v=" + entry["review"] if entry["review"] else "",
                             "message": entry["message"], "ready": review_ready(selected)})
    return redirect("listing_review", item_id=item.pk)

@never_cache
def image(request, item_id, channel):
    item = get_object_or_404(Item, owner=request.user, pk=item_id)
    try:
        selected, _ = selection(request, item)
        entry = next((row for row in selected["entries"] if row["channel"] == channel and row.get("review")), None)
        if not entry:
            raise Http404
        _, key = browser_session(request, entry)
        if key != entry.get("viewer"):
            raise Http404
        result = viewer_request(key, "reviewimage", {"review": entry["review"]})
    except (ProviderError, ValidationError, ViewerError):
        raise Http404 from None
    return HttpResponse(b64decode(result["image"]), content_type="image/jpeg")


def publish_craigslist(request, draft, entry, account, key):
    item = draft.item
    with transaction.atomic():
        item = Item.objects.select_for_update().get(owner=request.user, pk=item.pk)
        current_account, current_key = workflow_craigslist.active_seller(request, "publish", lock=True)
        if (current_account.pk, current_key) != (account.pk, key):
            raise ProviderError("The Craigslist seller session changed. Open its viewer and preview again.")
        draft.refresh_from_db()
        draft.item = item
        workflow_craigslist.approved_values(draft)
        if draft_digest(draft) != entry["digest"] or has_pending_post(item, Channel.CRAIGSLIST):
            raise ProviderError("Check the approved draft and any pending Craigslist attempt before submitting.")
        operation, _ = Operation.objects.update_or_create(key=f"{workflow_craigslist.POST_KEY_PREFIX}{draft.pk}", defaults={
            "owner": request.user, "item": item, "browser_account": account, "kind": OperationKind.PUBLISH,
            "revision": item.revision, "state": OperationState.PENDING, "next_at": timezone.now() + timedelta(seconds=40),
            "lease_until": timezone.now() + timedelta(seconds=40),
            "write_checkpoint": "craigslist_publish_requested", "message": "Craigslist verification queued.",
            "payload": {"profile": account.craigslist_identity, "submitted_at": timezone.now().isoformat()},
        })
    if Item.objects.filter(pk=item.pk, status__in=Item.FROZEN).exists():
        Operation.objects.filter(pk=operation.pk).update(state=OperationState.CANCELED, lease_until=None, next_at=None,
            write_checkpoint="", message="The item was frozen before the Craigslist post started.")
        raise ProviderError("The item was frozen before the Craigslist post started.")
    try:
        receipt = viewer_request(key, "clpublish", {"review": entry["review"]})
    except ViewerError:
        schedule_after_submit(operation)
        raise
    schedule_after_submit(operation, receipt)
    messages.info(request, "Craigslist submission started. Sell Hub will check Postings for the live listing.")


@require_POST
@never_cache
def publish(request, item_id):
    item = get_object_or_404(Item, owner=request.user, pk=item_id)
    try:
        selected, drafts = selection(request, item)
        api = connections_for(item.owner)
        browser = []
        facebook = None
        for entry in selected["entries"]:
            channel = entry["channel"]
            if channel in GUIDED:
                continue
            if channel in DIRECT:
                if channel not in api or api[channel].pk != entry["seller"]:
                    raise ValidationError("A seller connection changed. Preview the selected marketplaces again.")
                continue
            if channel == Channel.FACEBOOK:
                if request.POST.get("confirm_facebook") != "yes":
                    raise ValidationError("Confirm Facebook’s pickup location and USD currency before publishing.")
                facebook = entry
                continue
            account, key = browser_session(request, entry)
            if not entry.get("ready") or not entry.get("review") or entry.get("viewer") != key:
                raise ValidationError("Capture each browser marketplace preview before publishing.")
            viewer_request(key, "checkreview", {"review": entry["review"]})
            browser.append((entry, account, key))
        with transaction.atomic():
            item = Item.objects.select_for_update().get(owner=request.user, pk=item.pk)
            selected, drafts = selection(request, item)
            api_queued = queue_api_publications(item, drafts.values())
            if facebook:
                account = workflow_facebook.seller_accounts(request.user).select_for_update().filter(pk=facebook["seller"]).first()
                draft = drafts[facebook["draft"]]
                workflow_facebook.queue_publication(item, draft, account, draft.snapshot["condition_code"], draft.snapshot["location"])
            manual_started = start_manual_posting(item, drafts.values())
            if api_queued or facebook:
                from .tasks import notify_worker
                notify_worker()
        request.session.pop(SESSION_KEY, None)
        for entry, account, key in browser:
            draft = drafts[entry["draft"]]
            try:
                if entry["channel"] == Channel.OFFERUP:
                    workflow_offerup.submit_prepared_offerup(request, draft, review=entry["review"])
                else:
                    publish_craigslist(request, draft, entry, account, key)
            except (ProviderError, ViewerError, IntegrityError) as error:
                messages.error(request, f"{draft.get_channel_display()} needs review. {error}")
        if facebook:
            messages.info(request, "Facebook publication queued. Sell Hub will check the listing in Selling.")
        return publication_result(request, item, api_queued, manual_started)
    except (ValidationError, ProviderError, ViewerError, IntegrityError) as error:
        messages.error(request, error.messages[0] if isinstance(error, ValidationError) else
                       "A matching listing or attempt already exists." if isinstance(error, IntegrityError) else str(error))
        if request.session.get(SESSION_KEY):
            return redirect("listing_review", item_id=item.pk)
    return redirect("dashboard")
