import csv
import hashlib
import io
import zipfile
from datetime import datetime, time, timedelta, timezone as utc
from functools import wraps

from django import forms
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.views import LoginView
from django.core import signing
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.db.models import Prefetch, Q, Sum
from django.http import FileResponse, Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.crypto import salted_hmac
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters, sensitive_variables
from django.views.decorators.http import require_POST

from . import assisted_marketplaces, credentials, listing_review, marketplace_config, openai_config
from .browser_settings import BROWSER_CHANNELS, browser_integrations, composer_accounts, facebook_integration
from .channels import ASSISTED, DIRECT, GUIDED, publish_environment, seller_dashboard
from .drafts import DraftForm, eligibility, item_marketplace_form, make_drafts
from .forms import (
    AssistedForm, ComparableForm, EbaySettingsForm, FactsForm, MarketplaceEnvironmentForm, MarketplaceOAuthForm,
    OpenAIConfigForm, OpenAIKeyForm, PhotoMetaForm, PriceForm, SaleForm,
)
from .inventory import audit, check_edit, delete_photo_file, invalidate, review_values, store_photos
from .media import DELIVERY_AGE, SALT
from .photo_manifest import file_payloads, read_photo
from .models import (
    BrowserInboxConfig, BrowserWorkflowAccount, Channel, Comparable, ComparableKind, Connection, Item, ItemKind, ItemRevision, ItemStatus, Listing, ListingDraft, ListingState,
    LoginWindow, Operation, OperationKind, OperationState, Photo, PriceSnapshot, Sale, SellerEnvironment, Tag, Thread,
)
from .operations import IN_PROGRESS, approve_publish, confirm_ended, end_job, enqueue, mark_sold, refresh_item, register_assisted
from .pricing import (
    ACTIVE_LOW_STRATEGY, has_photo_identity, initialize_listing_prices, profile_for, provisional_ranges, update_evidence,
)
from .provider_capabilities import capability_rows, owned_inventory_available
from .providers.base import ProviderError
from .providers.facebook import available_for as facebook_opentabs_available
from .recognition import review_suggestions
from .tasks import notify_worker
from .workflow_craigslist import pending_post as pending_craigslist_post
from .workflow_offerup import pending_post
from .workflow_verification import MANAGED, POST_KEYS, UNRESOLVED_POST, queue_check, standalone_posts
from .workflow_viewer import composer_browser_enabled, craigslist_browser_enabled, offerup_browser_enabled


def item_channel_forms(item, data=None):
    return [(channel, item_marketplace_form(channel, item, data))
            for channel in Channel if channel in DIRECT or channel in (*BROWSER_CHANNELS, Channel.FACEBOOK, *GUIDED)]


class OwnerLogin(LoginView):
    template_name = "registration/login.html"

    def post(self, request, *args, **kwargs):
        now = timezone.now()
        addr = request.META.get("REMOTE_ADDR", "")
        username = request.POST.get("username", "").strip().lower()[:150]
        keys = [
            (salted_hmac("sellhub.login.ip", addr, algorithm="sha256").hexdigest(), 30),
            (salted_hmac("sellhub.login.owner", username, algorithm="sha256").hexdigest(), 8),
        ]
        LoginWindow.objects.filter(expires_at__lt=now - timedelta(days=1)).delete()
        with transaction.atomic():
            windows = []
            for key, limit in sorted(keys):
                row, _ = LoginWindow.objects.select_for_update().get_or_create(pk=key,
                                                                               defaults={"expires_at": now})
                if row.expires_at <= now:
                    row.attempts, row.expires_at = 0, now + timedelta(minutes=10)
                if row.attempts >= limit:
                    return HttpResponse("Too many sign-in attempts. Try again in ten minutes.", status=429)
                windows.append(row)
            for row in windows:
                row.attempts += 1
                row.save()
        response = super().post(request, *args, **kwargs)
        if response.status_code == 302:
            LoginWindow.objects.filter(pk=keys[1][0]).delete()
        return response


def owned(request, item_id, *, lock=False):
    qs = Item.objects.select_for_update() if lock else Item.objects
    return get_object_or_404(qs, pk=item_id, owner=request.user)


def form_values(form):
    if not form.is_valid():
        raise ValidationError([f"{form.fields[field].label or field.replace('_', ' ').title()}: {message}"
                               if field in form.fields else message
                               for field, errors in form.errors.items() for message in errors])
    return form.cleaned_data


def item_action(fn):
    @wraps(fn)
    @require_POST
    def view(request, item_id, **kwargs):
        try:
            with transaction.atomic():
                item = owned(request, item_id, lock=True)
                target = fn(request, item, **kwargs)
                notify_worker()
        except ValidationError as error:
            for message in error.messages:
                messages.error(request, message)
        except IntegrityError:
            messages.error(request, "A matching SKU, listing, or operation already exists.")
        else:
            if target is not None:
                return target
        return redirect("detail", item_id=item_id)

    return view


def dashboard(request):
    all_items = Item.objects.filter(owner=request.user)
    stats = {
        "total": all_items.count(), "active": all_items.filter(status=ItemStatus.ACTIVE).count(),
        "sold": all_items.filter(status__in=[ItemStatus.SOLD_CLOSED, ItemStatus.SOLD_PENDING]).count(),
        "cost": all_items.aggregate(value=Sum("cost"))["value"],
        "revenue": all_items.filter(status=ItemStatus.ACTIVE).aggregate(value=Sum("ask"))["value"],
    }
    items = all_items.prefetch_related("photos", "tags", Prefetch("listings", queryset=Listing.objects.select_related("connection")))
    q = request.GET.get("q", "").strip()[:120]
    status, category = request.GET.get("status", ""), request.GET.get("category", "")
    if q:
        items = items.filter(Q(title__icontains=q) | Q(sku__icontains=q) | Q(tags__name__icontains=q)).distinct()
    if status in ItemStatus.values:
        items = items.filter(status=status)
    if category in ItemKind.values:
        items = items.filter(category=category)
    marketplace = request.GET.get("marketplace", "")
    if marketplace in Channel.values:
        items = items.filter(listings__channel=marketplace).distinct()
    page = Paginator(items, 30).get_page(request.GET.get("page"))
    publishing = False
    for item in page:
        listing_rows = list(item.listings.all())
        item.publishing_marketplaces = [listing for listing in listing_rows if listing.state == ListingState.PUBLISHING]
        publishing = publishing or bool(item.publishing_marketplaces)
        item.active_marketplaces = [listing for listing in listing_rows if listing.state == ListingState.ACTIVE
                                    and listing.verification_source in {"marketplace", "owner"} and listing.remote_id]
        item.previous_marketplaces = [listing for listing in listing_rows if listing.state in {ListingState.ENDED, ListingState.SOLD}
                                      and listing.verification_source in {"marketplace", "owner"} and listing.remote_id]
    context = {"stats": stats, "page": page, "q": q, "marketplace": marketplace, "marketplace_choices": Channel.choices,
               "publishing": publishing,
               "status": status, "category": category, "statuses": ItemStatus.choices, "categories": ItemKind.choices}
    template = "resale/item_rows.html" if request.headers.get("HX-Request") else "resale/dashboard.html"
    return render(request, template, context)


def new_item(request):
    if request.method == "POST":
        try:
            with transaction.atomic():
                item = Item.objects.create(owner=request.user)
                if request.FILES:
                    store_photos(item, request.FILES.getlist("photos"), Photo.Purpose.OTHER)
                audit(item, "Draft created", actor=request.user)
        except ValidationError as error:
            for message in error.messages:
                messages.error(request, message)
        else:
            return redirect("detail", item_id=item.pk)
    return render(request, "resale/new.html")


def current_analysis(item):
    return item.analyses.filter(revision=item.revision).order_by("-pk").first()


def pricing_context(item, analysis):
    profile = profile_for(review_values(item, analysis.proposal if analysis else None))
    snapshot = item.price_snapshots.filter(revision=item.revision).first()
    if snapshot and snapshot.research_profile and snapshot.research_profile != profile:
        snapshot = None
    research = item.operations.filter(kind=OperationKind.RESEARCH, revision=item.revision).order_by("-created_at").first()
    buckets = [(kind, label, snapshot.comparables.filter(kind=kind).order_by("-retrieved_at"),
                snapshot.evidence.get(kind)) for kind, label in ComparableKind.choices] if snapshot else []
    strategy = snapshot.strategy if snapshot else ""
    automatic_price = snapshot.ask if strategy == ACTIVE_LOW_STRATEGY else None
    return {
        "item": item, "pricing_visible": bool(item.approved_at or analysis),
        "can_research": bool(item.approved_at or (analysis and has_photo_identity(profile))),
        "research_job": research, "research_working": bool(research and research.state in IN_PROGRESS),
        "snapshot": snapshot, "buckets": buckets, "provisional_ranges": provisional_ranges(snapshot),
        "automatic_price": automatic_price,
        "price_form": PriceForm(initial={"revision": item.revision, "ask": item.ask, "floor": item.floor,
            "strategy": strategy if strategy and strategy != ACTIVE_LOW_STRATEGY else "manual"}),
        "comp_form": ComparableForm(),
    }


def detail(request, item_id):
    item = owned(request, item_id)
    analysis = current_analysis(item)
    if item.approved_at and not analysis:
        approved = item.approved_revisions.filter(revision=item.revision).select_related("analysis").first()
        analysis = approved.analysis if approved else None
    connections = listing_review.connections_for(request.user)
    drafts = {draft.channel: draft for draft in item.drafts.filter(revision=item.revision).order_by("pk")}
    assisted = AssistedForm(initial={"price": item.ask})
    assisted.fields["channel"].choices = [(channel, Channel(channel).label) for channel in ASSISTED]
    ai_config = openai_config.configuration_for(request.user)
    proposal = analysis.proposal if analysis else None
    offerup_draft = drafts.get(Channel.OFFERUP)
    craigslist_draft = drafts.get(Channel.CRAIGSLIST)
    facts_form = FactsForm(initial=review_values(item, proposal))
    facts_editing = not item.frozen and (not item.approved_at or request.GET.get("edit") == "details")
    channel_forms = item_channel_forms(item)
    if not facts_editing:
        for form in (facts_form, *(form for _, form in channel_forms)):
            for field in form.fields.values():
                field.disabled = True
    return render(request, "resale/detail.html", {
        "analysis": analysis, "facts_form": facts_form, "facts_editing": facts_editing, "channel_forms": channel_forms,
        "unknown_labels": review_suggestions(proposal)["unknown_labels"] if proposal else [],
        "photo_form": PhotoMetaForm(), "sale_form": SaleForm(), "assisted_form": assisted,
        "listing_rows": list(listing_review.rows_for(request, item, connections))
        if item.approved_at and item.ask and not item.frozen else [],
        "offerup_browser_enabled": offerup_browser_enabled(),
        "offerup_pending_draft": offerup_draft if offerup_draft and pending_post(offerup_draft) else None,
        "craigslist_pending_draft": craigslist_draft if craigslist_draft and pending_craigslist_post(craigslist_draft) else None,
        "ai_enabled": openai_config.has_api_key(ai_config) and ai_config.daily_limit > 0,
        **pricing_context(item, analysis),
        **progress_context(item),
    })


@item_action
def photos(request, item):
    check_edit(item)
    data = form_values(PhotoMetaForm(request.POST))
    store_photos(item, request.FILES.getlist("photos"), data["purpose"] or Photo.Purpose.OTHER)
    audit(item, "Photos added", actor=request.user, revision=item.revision)


@item_action
def photo_action(request, item, photo_id):
    check_edit(item)
    photo = get_object_or_404(item.photos, pk=photo_id)
    action = request.POST.get("action")
    if action == "remove":
        delete_photo_file(photo)
        photo.delete()
    elif action in {"up", "down"}:
        photos_list = list(item.photos.all())
        index = photos_list.index(photo)
        target = index + (-1 if action == "up" else 1)
        if not 0 <= target < len(photos_list):
            return
        photos_list[index], photos_list[target] = photos_list[target], photos_list[index]
        for position, row in enumerate(photos_list, start=1):
            row.position = position
        Photo.objects.bulk_update(photos_list, ["position"])
    else:
        raise ValidationError("Choose a photo action.")
    invalidate(item, review=True)
    item.save()
    audit(item, "Photo order or attachments changed", actor=request.user, revision=item.revision)


def photo_response(photo, *, download=False):
    try:
        handle = photo.image.open("rb")
    except OSError:
        raise Http404 from None
    response = FileResponse(handle, content_type="image/jpeg", as_attachment=download, filename=f"photo-{photo.pk}.jpg")
    response["Cache-Control"] = "private, no-store"
    return response


def photo(request, photo_id):
    row = get_object_or_404(Photo, pk=photo_id, item__owner=request.user)
    return photo_response(row, download=request.GET.get("download") == "1")


def shared_photo(request, photo_id, token):
    try:
        grant = signing.loads(token, salt=SALT, max_age=DELIVERY_AGE)
    except signing.BadSignature:
        raise Http404 from None
    if grant.get("photo") != photo_id or grant.get("channel") not in {Channel.EBAY, Channel.REVERB}:
        raise Http404
    draft = get_object_or_404(ListingDraft, pk=grant.get("draft"), channel=grant["channel"], approved_at__isnull=False)
    if photo_id not in draft.snapshot.get("photo_ids", []):
        raise Http404
    photo = get_object_or_404(Photo, pk=photo_id, item=draft.item)
    if manifest := draft.snapshot.get("photo_manifest"):
        approved = next((entry for entry in manifest["assets"] if entry["id"] == photo_id), None)
        if not approved:
            raise Http404
        try:
            content = read_photo(photo, approved["digest"])
        except ProviderError:
            raise Http404 from None
        if len(content) != approved["bytes"]:
            raise Http404
        return FileResponse(io.BytesIO(content), content_type="image/jpeg", headers={"Cache-Control": "private, no-store"})
    return photo_response(photo)


@item_action
def confirm_details(request, item):
    data = form_values(FactsForm(request.POST))
    check_edit(item, data["version"])
    if Item.objects.filter(owner=item.owner, sku=data["sku"]).exclude(pk=item.pk).exists():
        raise ValidationError("This SKU already exists.")
    analysis = current_analysis(item)
    if not analysis and item.approved_at:
        prior = item.approved_revisions.filter(revision=item.revision).first()
        analysis = prior.analysis if prior else None
    previous_revision = item.revision
    previous_snapshot = item.price_snapshots.filter(revision=previous_revision).first() if not item.approved_at else None
    previous = {key: getattr(item, key) for key in FactsForm.item_fields}
    facts = {key: data[key] for key in FactsForm.fact_fields if data[key]}
    marketplace_fields = item.marketplace_fields
    if request.POST.get("marketplace_fields") == "1":
        marketplace_fields = {channel: {key: value for key, value in form_values(form).items() if value}
                              for channel, form in item_channel_forms(item, request.POST)}
        marketplace_fields = {channel: values for channel, values in marketplace_fields.items() if values}
    for key in FactsForm.item_fields:
        setattr(item, key, data[key])
    facts_changed = not item.approved_at or item.facts != facts or any(previous[key] != data[key]
        for key in ("title", "category", "condition", "condition_notes", "description", "sku"))
    changed = facts_changed or item.marketplace_fields != marketplace_fields
    prior_prices = (item.ask, item.floor)
    item.facts = facts
    item.marketplace_fields = marketplace_fields
    item.approved_at = timezone.now()
    if changed:
        invalidate(item)
        if not facts_changed:
            item.ask, item.floor = prior_prices
            item.price_snapshots.filter(revision=previous_revision).update(revision=item.revision)
            item.operations.filter(kind=OperationKind.RESEARCH, revision=previous_revision).update(revision=item.revision)
    else:
        item.version += 1
    item.save()
    item.tags.set([Tag.objects.get_or_create(owner=item.owner, name=tag)[0] for tag in data["tags"]])
    if changed:
        ItemRevision.objects.create(item=item, revision=item.revision, analysis=analysis, owner_facts={
            "title": item.title, "category": item.get_category_display(), "condition": item.condition,
            "condition_notes": item.condition_notes, "description": item.description, "attributes": item.facts,
            "marketplace_fields": item.marketplace_fields,
            "photo_ids": list(item.photos.values_list("pk", flat=True)),
        })
        if not facts_changed:
            refresh_item(item)
        elif analysis:
            profile = profile_for({**data, **facts})
            carried = item.operations.filter(kind=OperationKind.RESEARCH, revision=previous_revision,
                                             state__in=IN_PROGRESS, payload__profile=profile).update(revision=item.revision)
            if previous_snapshot and previous_snapshot.research_profile == profile:
                previous_snapshot.revision = item.revision
                previous_snapshot.save(update_fields=["revision"])
                initialize_listing_prices(item, previous_snapshot, previous_snapshot.comparables.order_by("pk"))
                refresh_item(item)
            elif not carried and has_photo_identity(profile):
                enqueue(item.owner, OperationKind.RESEARCH, f"confirmed-prices:{item.pk}:{item.revision}",
                        item=item, payload={"profile": profile})
    audit(item, "Item facts confirmed", actor=request.user, revision=item.revision)


@item_action
def analyze(request, item):
    check_edit(item)
    if not item.photos.exists():
        raise ValidationError("Add a photo to start analysis.")
    type(item.owner).objects.select_for_update().get(pk=item.owner_id)
    config = openai_config.configuration_for(item.owner)
    if not openai_config.has_api_key(config):
        raise ValidationError("Add an OpenAI API key in Settings to analyze photos.")
    if config.daily_limit <= 0:
        raise ValidationError("OpenAI photo analysis is paused in Settings.")
    existing = item.operations.filter(kind=OperationKind.ANALYZE, revision=item.revision,
                                      state__in=IN_PROGRESS).order_by("-created_at").first()
    if existing:
        return redirect("job", operation_id=existing.pk)
    count = Operation.objects.filter(owner=item.owner, kind=OperationKind.ANALYZE,
                                     created_at__gte=timezone.now() - timedelta(days=1)).count()
    if count >= config.daily_limit:
        raise ValidationError("The 24-hour photo analysis limit has been reached.")
    op = enqueue(item.owner, OperationKind.ANALYZE, f"analyze:{item.pk}:{count}:{timezone.now().timestamp()}", item=item)
    return redirect("job", operation_id=op.pk)


@item_action
def research(request, item):
    check_edit(item)
    analysis = current_analysis(item)
    profile = profile_for(review_values(item, analysis.proposal if analysis else None))
    if not item.approved_at and (not analysis or not has_photo_identity(profile)):
        raise ValidationError("Confirm the model or part number before searching for prices.")
    research_jobs = item.operations.filter(kind=OperationKind.RESEARCH, revision=item.revision)
    existing = research_jobs.filter(state__in=IN_PROGRESS).order_by("-created_at").first()
    if existing:
        return redirect("job", operation_id=existing.pk)
    if research_jobs.filter(created_at__gte=timezone.now() - timedelta(minutes=1)).exists():
        raise ValidationError("Wait a minute before requesting research again.")
    op = enqueue(item.owner, OperationKind.RESEARCH, f"research:{item.pk}:{timezone.now().timestamp()}",
                 item=item, payload={"profile": profile})
    return redirect("job", operation_id=op.pk)


@item_action
def add_comparable(request, item):
    check_edit(item)
    if not item.approved_at:
        raise ValidationError("Confirm item details first.")
    values = form_values(ComparableForm(request.POST))
    snapshot, _ = PriceSnapshot.objects.get_or_create(item=item, revision=item.revision)
    url = values["url"]
    if not url.lower().startswith("https://"):
        raise ValidationError("Enter an HTTPS link to the source.")
    day = values.pop("listed_date")
    values["listed_at"] = datetime.combine(day, time.min, tzinfo=utc.utc) if day else None
    values["currency"] = values["currency"].upper()
    Comparable.objects.create(snapshot=snapshot, provider="owner", source_id=hashlib.sha256(url.encode()).hexdigest(), **values)


@item_action
def review_comparable(request, item, comp_id):
    check_edit(item)
    comparison = get_object_or_404(Comparable, pk=comp_id, snapshot__item=item, snapshot__revision=item.revision)
    decision = request.POST.get("decision")
    if decision not in {"exclude", "include"} or (decision == "include" and comparison.currency != "USD"):
        raise ValidationError("Only USD evidence can be included.")
    comparison.included = decision == "include"
    comparison.reviewed = True
    comparison.save(update_fields=["included", "reviewed"])
    update_evidence(comparison.snapshot)


@item_action
def price(request, item):
    data = form_values(PriceForm(request.POST))
    check_edit(item)
    if not item.approved_at or data["revision"] != item.revision:
        raise ValidationError("These prices apply to a stale item revision. Reload and review the current facts.")
    if item.listings.exclude(state__in=Listing.CLOSED).filter(price__lt=data["floor"]).exists():
        raise ValidationError("End any open listing below the new floor before saving it.")
    snapshot, _ = PriceSnapshot.objects.get_or_create(item=item, revision=item.revision)
    if data["strategy"] != "manual" and not snapshot.evidence.get("strategies"):
        raise ValidationError("Include at least two reviewed sources of the same price type for a strategy.")
    snapshot.ask, snapshot.floor, snapshot.strategy = data["ask"], data["floor"], data["strategy"]
    snapshot.save()
    item.ask, item.floor = snapshot.ask, snapshot.floor
    item.version += 1
    item.save(update_fields=["ask", "floor", "version", "updated_at"])
    item.drafts.filter(approved_at__isnull=True).delete()
    refresh_item(item)
    audit(item, "Ask and floor confirmed", actor=request.user, revision=item.revision)


@item_action
def generate(request, item):
    check_edit(item)
    defaults = {row.channel: row.defaults for row in Connection.objects.filter(owner=item.owner, enabled=True)}
    make_drafts(item, defaults)
    refresh_item(item)


@item_action
def edit_draft(request, item, draft_id):
    check_edit(item)
    draft = get_object_or_404(item.drafts, pk=draft_id, revision=item.revision, approved_at__isnull=True)
    data = form_values(DraftForm(draft.channel, request.POST, prefix=draft.channel))
    if not item.floor or data["price"] < item.floor:
        raise ValidationError("The channel price must meet the approved minimum.")
    if request.POST.get("photo_controls") == "yes":
        try:
            chosen = {int(value) for value in request.POST.getlist("photo_id")}
            cover = int(request.POST.get("cover_id", ""))
        except ValueError:
            raise ValidationError("Choose a cover from the selected photos.") from None
        ordered = list(item.photos.filter(pk__in=chosen).values_list("pk", flat=True))
        if len(ordered) != len(chosen) or cover not in ordered:
            raise ValidationError("Choose a cover from the selected photos for this item.")
        data["selected_photo_ids"] = [cover, *(pk for pk in ordered if pk != cover)]
    draft.snapshot = {**draft.snapshot, **data, "price": str(data["price"]), "reviewed": True}
    draft.save(update_fields=["snapshot"])


@item_action
def publish_selected(request, item):
    try:
        ids = {int(value) for value in request.POST.getlist("draft")}
    except ValueError:
        raise ValidationError("Invalid preview selection.") from None
    approve_publish(item, ids)
    messages.info(request, "Selected previews approved. Direct publication jobs are tracked below.")


@item_action
def edit_listing_preview(request, item, channel):
    return listing_review.edit_preview(request, item, channel)


@item_action
def preview_selected(request, item):
    return listing_review.begin(request, item)


@item_action
def assisted(request, item):
    data = form_values(AssistedForm(request.POST))
    register_assisted(item, data["channel"], data["url"], data["price"])


@item_action
def sold(request, item):
    data = form_values(SaleForm(request.POST))
    sale = mark_sold(item, data["channel"], data["price"])
    if "application/json" in request.headers.get("Accept", ""):
        return JsonResponse({"batch": str(sale.pk)}, status=202)
    return redirect("sale_progress", sale_id=sale.pk)


@item_action
def relist(request, item):
    if item.status != ItemStatus.SOLD_CLOSED or request.POST.get("approve") != "yes":
        raise ValidationError("Close or confirm all endings before approving a canceled-sale relist.")
    if any(listing_review.has_pending_post(item, channel) for channel in BROWSER_CHANNELS):
        raise ValidationError("Resolve pending marketplace posts before starting a new listing cycle.")
    item.sales.filter(canceled_at__isnull=True).update(canceled_at=timezone.now())
    item.status = ItemStatus.REVIEW
    invalidate(item, review=True)
    item.save()
    audit(item, "Canceled sale and approved a new listing cycle", actor=request.user, revision=item.revision)


@item_action
def archive(request, item):
    if item.status == ItemStatus.ARCHIVED:
        item.status = ItemStatus.DRAFT
        refresh_item(item)
    else:
        check_edit(item)
        if item.listings.exclude(state__in=Listing.CLOSED).exists():
            raise ValidationError("End open listings before archiving.")
        item.status = ItemStatus.ARCHIVED
    item.version += 1
    item.save()
    audit(item, "Archive state changed", actor=request.user, state=item.status)


@item_action
def delete_draft(request, item):
    if request.POST.get("confirm") != "yes":
        raise ValidationError("Confirm permanent deletion of this draft.")
    if item.listings.exists() or item.sales.exists() or item.approved_at:
        raise ValidationError("Only unapproved drafts without listing or sale history can be deleted.")
    for row in item.photos.all():
        delete_photo_file(row)
    item.delete()
    return redirect("dashboard")


@item_action
def listing_action(request, item, listing_id):
    listing = get_object_or_404(item.listings, pk=listing_id)
    action = request.POST.get("action")
    if action in {"guided_post", "guided_status"}:
        if request.POST.get("confirm") != "yes":
            raise ValidationError("Check the exact listing on the marketplace and confirm the result.")
        if action == "guided_post":
            job = assisted_marketplaces.pending_handoffs(item).filter(listing=listing).first()
            if not job:
                raise ValidationError("This posting handoff has already been resolved.")
            assisted_marketplaces.complete_handoff(item, listing, job, request.POST.get("outcome"),
                                                  request.POST.get("url", "").strip())
        else:
            assisted_marketplaces.report_status(item, listing, request.POST.get("outcome"))
        return redirect(reverse("detail", args=[item.pk]) + "#channels")
    if action == "confirm":
        if assisted_marketplaces.pending_handoffs(item).filter(listing=listing).exists():
            raise ValidationError("Resolve the manual posting handoff before confirming removal.")
        if request.POST.get("confirm") != "yes":
            raise ValidationError("Confirm you removed or closed the listing on the marketplace.")
        confirm_ended(item, listing)
    elif action == "end" and listing.state not in Listing.CLOSED:
        if listing.operations.filter(kind__in=[OperationKind.PUBLISH, OperationKind.SYNC], state__in=IN_PROGRESS).exists():
            raise ValidationError("Wait for the current listing job to finish.")
        end_job(item, listing)
        refresh_item(item)
    elif action == "sync" and listing.connection_id and listing.state not in Listing.CLOSED:
        if listing.operations.filter(state__in=IN_PROGRESS).exists():
            raise ValidationError("Verification is already scheduled.")
        enqueue(item.owner, OperationKind.SYNC, f"sync:{listing.pk}:{timezone.now().timestamp()}",
                item=item, listing=listing)
    elif action == "sync" and listing.channel in MANAGED and listing.browser_account_id:
        if not queue_check(listing):
            raise ValidationError("A new verification check is unavailable or already scheduled.")
    else:
        raise ValidationError("This listing action is unavailable.")


@item_action
def retry_browser_post(request, item, operation_id):
    attempt = get_object_or_404(standalone_posts(), pk=operation_id, item=item, owner=request.user)
    if attempt.state == OperationState.MANUAL:
        Operation.objects.filter(pk=attempt.pk, state=OperationState.MANUAL).update(
            state=OperationState.PENDING, next_at=timezone.now(), attempts=0, lease_until=None,
            message="Marketplace verification queued.",
        )


def progress_context(item):
    listings = list(item.listings.select_related("connection", "browser_account", "draft", "item"))
    handoffs = set(assisted_marketplaces.pending_handoffs(item).values_list("listing_id", flat=True))
    composers = composer_accounts(item.owner) if handoffs and not item.frozen else []
    checks = item.operations.filter(browser_account__marketplace__in=MANAGED,
                                    kind__in=[OperationKind.PUBLISH, OperationKind.SYNC]).select_related("browser_account")
    checks = list(checks.filter(state__in=UNRESOLVED_POST).order_by("-created_at"))
    standalone = []
    for op in checks:
        channel = op.browser_account.marketplace
        if not op.listing_id and channel in POST_KEYS and op.key.startswith(POST_KEYS[channel]):
            draft_id = op.key.removeprefix(POST_KEYS[channel])
            if draft_id.isdigit():
                fallback = "offerup_draft" if channel == Channel.OFFERUP else "craigslist_draft"
                standalone.append({"operation": op, "label": Channel(channel).label, "draft_id": draft_id,
                                   "view": fallback, "working": op.state in IN_PROGRESS})
    for listing in listings:
        listing.manage_url = seller_dashboard(listing)
        listing.guided_handoff = assisted_marketplaces.handoff_details(listing) if listing.pk in handoffs else None
        listing.composers = [account for account in composers if account.marketplace == listing.channel]
        listing.guided_status = listing.channel in GUIDED and listing.remote_id and listing.state not in Listing.CLOSED
        listing.browser_check = next((op for op in checks if op.listing_id == listing.pk and op.state in IN_PROGRESS), None)
        listing.can_check_browser = (listing.channel in MANAGED and listing.browser_account_id and listing.remote_id
                                     and listing.state in {ListingState.ACTIVE, ListingState.PENDING})
    return {"item": item, "listings": listings,
            "browser_post_checks": standalone,
            "facebook_opentabs_configured": facebook_opentabs_available(item.owner),
            "craigslist_browser_enabled": craigslist_browser_enabled(),
            "working": item.operations.filter(state__in=IN_PROGRESS).exists(),
            "recent_jobs": item.operations.order_by("-created_at")[:8]}


def progress(request, item_id):
    return render(request, "resale/progress.html", progress_context(owned(request, item_id)))


def sale_progress(request, sale_id):
    sale = get_object_or_404(Sale.objects.select_related("item"), pk=sale_id, item__owner=request.user)
    return render(request, "resale/sale.html", {"sale": sale, **progress_context(sale.item)})


def job(request, operation_id):
    operation = get_object_or_404(Operation, pk=operation_id, owner=request.user)
    if operation.item_id and operation.state == OperationState.VERIFIED:
        anchors = {OperationKind.ANALYZE: "facts", OperationKind.RESEARCH: "pricing"}
        anchor = anchors.get(operation.kind)
        if anchor:
            target = reverse("detail", args=[operation.item_id]) + "#" + anchor
            if request.headers.get("HX-Request"):
                return HttpResponse(headers={"HX-Redirect": target})
            return redirect(target)
    return render(request, "resale/job_status.html" if request.headers.get("HX-Request") else "resale/job.html",
                  {"op": operation, "working": operation.state in IN_PROGRESS})


def pricing_panel(request, item_id):
    item = owned(request, item_id)
    return render(request, "resale/pricing.html", pricing_context(item, current_analysis(item)))


def activity(request, item_id):
    item = owned(request, item_id)
    return render(request, "resale/activity.html", {"item": item, "events": item.activity.order_by("-at")[:100], "revisions": item.approved_revisions.all()[:30]})


def assets(request, item_id, draft_id):
    item = owned(request, item_id)
    draft = get_object_or_404(item.drafts, pk=draft_id, approved_at__isnull=False, channel__in=ASSISTED)
    output = io.BytesIO()
    data = draft.snapshot
    with zipfile.ZipFile(output, "w") as package:
        attributes = (assisted_marketplaces.attribute_rows(item, draft) if draft.channel in GUIDED
                      else [("Category", data["category"]), ("Delivery", data["shipping"])])
        package.writestr("listing.txt", "\n".join([data["title"], "", data["body"], "", f"Price: USD {data['price']}",
                                                  *(f"{label}: {value}" for label, value in attributes),
                                                  *([f"Local market: {data['local_market']}"] if data.get("local_market") else [])]))
        try:
            files = file_payloads(item, data["photo_ids"], data.get("photo_manifest"))
        except ProviderError as error:
            raise Http404(str(error)) from None
        for index, photo in enumerate(files, start=1):
            name = photo["name"] if draft.channel in GUIDED else f"photo-{index}.jpg"
            package.writestr(name, photo["buffer"])
    output.seek(0)
    return FileResponse(output, as_attachment=True, filename=f"{item.sku}-{draft.channel}.zip")


def export_inventory(request):
    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = 'attachment; filename="sellhub-inventory.csv"'
    writer = csv.writer(response)
    writer.writerow(["sku", "title", "category", "condition", "state", "ask_usd", "floor_usd", "cost_usd", "tags"])

    def safe(value):
        if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
            return "'" + value
        return value

    for item in Item.objects.filter(owner=request.user).prefetch_related("tags").iterator(chunk_size=200):
        writer.writerow(map(safe, (item.sku, item.title, item.category, item.condition, item.status, item.ask, item.floor,
                                   item.cost, ", ".join(tag.name for tag in item.tags.all()))))
    return response


class ReverbConnectionForm(forms.Form):
    shop_id = forms.RegexField(r"^\d+$", max_length=40, label="Expected shop ID")
    shop_slug = forms.RegexField(r"^[a-z0-9-]+$", max_length=120, label="Expected shop URL slug")
    token = forms.CharField(widget=forms.PasswordInput, max_length=1024, label="Personal access token")


class DefaultsForm(forms.Form):
    def __init__(self, channel, *args, **kwargs):
        super().__init__(*args, **kwargs)
        fields = {
            Channel.EBAY: {"location": "US merchant location key", "fulfillment": "Fulfillment policy ID",
                           "payment": "Payment policy ID", "return_policy": "Return policy ID"},
            Channel.REVERB: {"shipping_profile": "Shipping profile ID"},
            Channel.ETSY: {"shipping_profile": "Shipping profile ID", "processing_profile": "Processing profile ID"},
        }
        for key, label in fields[channel].items():
            self.fields[key] = forms.RegexField(r"^[A-Za-z0-9_-]+$", max_length=100, required=False, label=label)


def oauth_panel(owner_id, channel, environment):
    config = marketplace_config.configuration_for(owner_id, channel, environment)
    callback = credentials.oauth_callback_url(channel)
    saved = bool(config.client_id and config.encrypted_client_secret)
    return {
        "channel": channel, "environment": environment,
        "form": MarketplaceOAuthForm(channel, initial={"client_id": config.client_id, "runame": config.runame},
                                     auto_id=f"id_{channel}_{environment}_%s"),
        "saved": saved, "callback": callback,
        "ready": saved and bool(config.runame if channel == Channel.EBAY else callback),
    }


@never_cache
def marketplace_support(request):
    owner_id = request.user.pk
    accounts = Connection.objects.filter(owner_id=owner_id)
    browser_accounts = BrowserWorkflowAccount.objects.filter(owner_id=owner_id)
    return render(request, "resale/marketplace_support.html", {
        "marketplaces": list(capability_rows(owner_id, accounts, browser_accounts)),
    })


@require_POST
def refresh_owned_inventory(request, connection_id):
    with transaction.atomic():
        connection = get_object_or_404(Connection.objects.select_for_update(), pk=connection_id, owner=request.user)
        if not owned_inventory_available(connection):
            messages.error(request, "Connect a supported seller account with inventory read permission.")
            return redirect("connections")
        recent = Operation.objects.filter(owner=request.user, kind=OperationKind.OWNED_INVENTORY,
                                          payload__connection=connection.pk).filter(
            Q(state__in=IN_PROGRESS) | Q(created_at__gte=timezone.now() - timedelta(minutes=1)),
        ).first()
        if recent is None:
            recent = enqueue(request.user, OperationKind.OWNED_INVENTORY,
                             f"owned-inventory:{connection.pk}:{timezone.now().timestamp()}",
                             payload={"connection": connection.pk})
            notify_worker()
    return redirect("job", operation_id=recent.pk)


def connections(request):
    rows = Connection.objects.filter(owner=request.user)
    ai_config = openai_config.configuration_for(request.user)
    ai_key_saved = openai_config.has_api_key(ai_config)
    ai_form = OpenAIConfigForm(initial={"model": ai_config.model, "daily_limit": ai_config.daily_limit})
    ai_form.fields["model"].widget.choices = [("", "Select a model"), (ai_config.model, ai_config.model)]
    if not ai_key_saved:
        ai_form.fields["api_key"].help_text = ""
    owner_id = request.user.pk
    ebay_env = publish_environment(Channel.EBAY, owner_id)
    reverb_env = publish_environment(Channel.REVERB, owner_id)
    ebay_keysets = {}
    for environment in SellerEnvironment.values:
        config = marketplace_config.configuration_for(owner_id, Channel.EBAY, environment)
        ebay_keysets[environment] = {
            "client_id": config.client_id, "runame": config.runame,
            "saved": bool(config.client_id and config.encrypted_client_secret),
        }
    ebay_app = ebay_keysets[ebay_env]
    return render(request, "resale/connections.html", {
        "connections": [(row, DefaultsForm(row.channel, initial=row.defaults), owned_inventory_available(row)) for row in rows],
        "browser_integrations": browser_integrations(request.user),
        "facebook_integration": facebook_integration(request.user),
        "composer_browser_enabled": composer_browser_enabled(),
        "composer_accounts": composer_accounts(request.user),
        "guided_integrations": [(channel, ASSISTED[channel][0], assisted_marketplaces.TERMS[channel]) for channel in GUIDED],
        "pending_integrations": [channel for channel in Channel
                                 if channel not in DIRECT and channel not in (*BROWSER_CHANNELS, Channel.FACEBOOK, *GUIDED)],
        "ebay_app": ebay_app, "ebay_env": ebay_env, "ebay_keysets": ebay_keysets,
        "ebay_callback": credentials.oauth_callback_url(Channel.EBAY),
        "ebay_form": EbaySettingsForm(initial={
            "environment": ebay_env, "credentials_environment": ebay_env,
            "client_id": ebay_app["client_id"], "runame": ebay_app["runame"],
        }, auto_id="id_ebay_%s"),
        "etsy_app": oauth_panel(owner_id, Channel.ETSY, SellerEnvironment.PRODUCTION),
        "reverb_form": ReverbConnectionForm(),
        "reverb_environment_form": MarketplaceEnvironmentForm(initial={"environment": reverb_env}, auto_id="id_reverb_%s"),
        "openai_form": ai_form,
        "openai_key_saved": ai_key_saved,
        "openai_environment_key": openai_config.using_environment_key(ai_config),
        "openai_paused": ai_config.daily_limit <= 0,
    })


@require_POST
@sensitive_post_parameters("client_secret")
@sensitive_variables("values")
def save_ebay_settings(request):
    try:
        values = form_values(EbaySettingsForm(request.POST))
        environment = values.pop("environment")
        values.pop("credentials_environment")
        with transaction.atomic():
            marketplace_config.save_application(request.user.pk, Channel.EBAY, environment, **values)
            marketplace_config.select_environment(request.user.pk, Channel.EBAY, environment)
        messages.success(request, f"eBay US settings saved for {SellerEnvironment(environment).label}.")
    except ValidationError as error:
        for message in error.messages:
            messages.error(request, message)
    except ProviderError as error:
        messages.error(request, str(error))
    return redirect(reverse("connections") + "#ebay")


@require_POST
@sensitive_post_parameters("client_secret")
@sensitive_variables("values")
def save_marketplace_oauth(request, channel, environment):
    if (channel not in {Channel.EBAY, Channel.ETSY} or environment not in SellerEnvironment.values
            or (channel == Channel.ETSY and environment != SellerEnvironment.PRODUCTION)):
        raise Http404
    try:
        values = form_values(MarketplaceOAuthForm(channel, request.POST))
        marketplace_config.save_application(request.user.pk, channel, environment, **values)
        messages.success(request, f"{Channel(channel).label} {environment} app credentials saved.")
    except ValidationError as error:
        for message in error.messages:
            messages.error(request, message)
    except ProviderError as error:
        messages.error(request, str(error))
    return redirect(reverse("connections") + f"#{channel}")


@require_POST
def save_marketplace_environment(request, channel):
    if channel not in {Channel.EBAY, Channel.REVERB}:
        raise Http404
    try:
        values = form_values(MarketplaceEnvironmentForm(request.POST))
        marketplace_config.select_environment(request.user.pk, channel, values["environment"])
        messages.success(request, f"{Channel(channel).label} now uses {SellerEnvironment(values['environment']).label}.")
    except ValidationError as error:
        for message in error.messages:
            messages.error(request, message)
    return redirect(reverse("connections") + f"#{channel}")


@require_POST
@never_cache
@sensitive_post_parameters("api_key")
@sensitive_variables("api_key")
def verify_openai(request):
    try:
        api_key = form_values(OpenAIKeyForm(request.POST))["api_key"]
        models, verification = openai_config.verify_key(request.user, api_key)
    except ValidationError as error:
        return JsonResponse({"error": " ".join(error.messages)}, status=400)
    except ProviderError as error:
        return JsonResponse({"error": str(error)}, status=error.status or 400)
    return JsonResponse({"models": models, "verification": verification})


@require_POST
@sensitive_post_parameters("api_key")
@sensitive_variables("values")
def save_openai(request):
    try:
        if request.POST.get("action") == "remove":
            openai_config.save_configuration(request.user, remove_key=True)
            messages.success(request, "OpenAI API key removed.")
        else:
            values = form_values(OpenAIConfigForm(request.POST))
            openai_config.save_configuration(request.user, **values)
            messages.success(request, "OpenAI settings saved.")
    except ValidationError as error:
        for message in error.messages:
            messages.error(request, message)
    except ProviderError as error:
        messages.error(request, str(error))
    return redirect(reverse("connections") + "#openai")


@require_POST
def oauth_start(request, channel):
    if channel not in {Channel.EBAY, Channel.ETSY}:
        raise Http404
    try:
        return redirect(credentials.authorize(request, channel))
    except ProviderError as error:
        messages.error(request, str(error))
        return redirect("connections")


def oauth_callback(request, channel):
    if channel not in {Channel.EBAY, Channel.ETSY}:
        raise Http404
    try:
        connection = credentials.complete(request, channel)
    except ProviderError as error:
        messages.error(request, str(error))
    else:
        messages.success(request, f"{connection.get_channel_display()} seller account connected.")
    return redirect("connections")


@require_POST
def reverb_connect(request):
    try:
        data = form_values(ReverbConnectionForm(request.POST))
        credentials.connect_reverb(request.user, data["token"], data["shop_id"], data["shop_slug"])
    except ValidationError as error:
        for message in error.messages:
            messages.error(request, message)
    except ProviderError as error:
        messages.error(request, str(error))
    else:
        messages.success(request, "Reverb seller shop verified and connected.")
    return redirect("connections")


@require_POST
def connection_action(request, connection_id):
    try:
        with transaction.atomic():
            row = get_object_or_404(Connection.objects.select_for_update(), pk=connection_id, owner=request.user)
            if request.POST.get("action") == "disconnect":
                busy = Operation.objects.filter(listing__connection=row, state__in=IN_PROGRESS).exists()
                if busy:
                    raise ValidationError("Wait for pending marketplace jobs before disconnecting.")
                row.enabled = False
                row.encrypted_credentials = ""
                row.expires_at = None
                row.save(update_fields=["enabled", "encrypted_credentials", "expires_at"])
                messages.success(request, "Disconnected. Tracked listings remain in the inventory.")
            else:
                data = form_values(DefaultsForm(row.channel, request.POST))
                row.defaults = {**row.defaults, **data}
                row.save(update_fields=["defaults"])
                messages.success(request, "Saved defaults for new listing previews.")
    except ValidationError as error:
        for message in error.messages:
            messages.error(request, message)
    return redirect("connections")


@never_cache
def inbox(request, thread_id=None):
    owned_threads = Thread.objects.filter(Q(connection__owner=request.user) | Q(browser_account__owner=request.user))
    threads = owned_threads.select_related("connection", "browser_account")[:100]
    thread = get_object_or_404(owned_threads, pk=thread_id) if thread_id else None
    last = Operation.objects.filter(owner=request.user, kind=OperationKind.INBOX).order_by("-created_at").first()
    browser_inboxes = BrowserInboxConfig.objects.filter(account__owner=request.user).select_related("account")
    return render(request, "resale/inbox.html", {"threads": threads, "thread": thread, "last": last,
                                                "browser_inboxes": browser_inboxes})


@require_POST
def refresh_inbox(request):
    environment = publish_environment(Channel.EBAY, request.user.pk)
    connection = Connection.objects.filter(owner=request.user, channel=Channel.EBAY, enabled=True,
                                           environment=environment).first()
    if not connection:
        messages.error(request, "Connect the original eBay seller account first.")
        return redirect("inbox")
    with transaction.atomic():
        connection = Connection.objects.select_for_update().get(pk=connection.pk)
        if not Operation.objects.filter(owner=request.user, kind=OperationKind.INBOX,
                                        created_at__gte=timezone.now() - timedelta(minutes=1)).exists():
            op = enqueue(request.user, OperationKind.INBOX,
                         f"inbox:{connection.pk}:{timezone.now().timestamp()}", payload={"connection": connection.pk})
            notify_worker()
            return redirect("job", operation_id=op.pk)
    messages.info(request, "Wait a minute between inbox syncs.")
    return redirect("inbox")
