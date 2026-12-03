import uuid
from datetime import timedelta
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone

from .channels import DIRECT, assisted_listing, publish_environment
from .drafts import DraftForm, eligibility
from .inventory import audit
from .marketplace_config import has_matching_application
from .models import (
    Channel, Connection, Item, ItemStatus, Listing, ListingDraft, ListingState, Operation,
    OperationKind, OperationState, Sale,
)
from .photo_manifest import approve_photos
from .providers.base import ProviderError

IN_PROGRESS = (OperationState.QUEUED, OperationState.RUNNING, OperationState.PENDING)
MAX_ATTEMPTS = 6
LEASE = timedelta(seconds=300)


def enqueue(owner, kind, key, *, item=None, listing=None, sale=None, workflow_version=None,
            browser_account=None, recording=None, payload=None, manual=False):
    return Operation.objects.get_or_create(key=key, defaults={
        "owner": owner, "kind": kind, "item": item, "listing": listing, "sale": sale,
        "workflow_version": workflow_version,
        "browser_account": browser_account, "recording": recording,
        "revision": item.revision if item else 0, "payload": payload or {},
        "state": OperationState.MANUAL if manual else OperationState.QUEUED,
        "next_at": None if manual else timezone.now(),
        "message": "Finish on the marketplace and confirm here." if manual else "",
    })[0]


def refresh_item(item):
    listings = item.listings.exclude(state__in=Listing.CLOSED)
    previous = item.status
    if previous in (ItemStatus.SOLD_PENDING, ItemStatus.SOLD_CLOSED):
        item.status = ItemStatus.SOLD_PENDING if listings.exists() else ItemStatus.SOLD_CLOSED
    elif previous != ItemStatus.ARCHIVED:
        states = set(listings.values_list("state", flat=True))
        if ListingState.ACTIVE in states:
            item.status = ItemStatus.ACTIVE
        elif ListingState.PUBLISHING in states or ListingState.PENDING in states:
            item.status = ItemStatus.PUBLISHING
        elif states:
            item.status = ItemStatus.ATTENTION
        elif item.drafts.filter(revision=item.revision).exists() and item.ask:
            item.status = ItemStatus.READY
        elif item.ask:
            item.status = ItemStatus.PRICED
        elif item.approved_at or item.analyses.filter(revision=item.revision).exists():
            item.status = ItemStatus.REVIEW
        else:
            item.status = ItemStatus.DRAFT
    if item.status != previous:
        item.version += 1
        item.save(update_fields=["status", "version", "updated_at"])
        audit(item, "Item status changed", source="system", previous=previous, current=item.status)


def approve_publish(item, draft_ids):
    if item.frozen or not item.approved_at or not item.floor or not item.ask:
        raise ValidationError("An unfrozen item with approved facts, ask and floor is required.")
    drafts = list(item.drafts.filter(pk__in=draft_ids, revision=item.revision))
    if not drafts or len(drafts) != len(draft_ids) or len({draft.channel for draft in drafts}) != len(drafts):
        raise ValidationError("Review one current preview for each selected marketplace.")
    connections = {row.channel: row for row in Connection.objects.filter(owner=item.owner, enabled=True)
                   if row.encrypted_credentials and row.region == "US"
                   and row.environment == publish_environment(row.channel, item.owner_id)
                   and has_matching_application(row)}
    photo_ids = list(item.photos.values_list("id", flat=True))
    for candidate in drafts:
        channel = candidate.channel
        if candidate.approved_at or item.listings.filter(channel=channel).exclude(state__in=Listing.CLOSED).exists():
            raise ValidationError(f"{Channel(channel).label} already has an approved or open listing.")
        if not eligibility(item, channel) or (channel in DIRECT and channel not in connections):
            raise ValidationError(f"{Channel(channel).label} is not eligible or connected.")
        if not candidate.snapshot.get("reviewed") or not DraftForm(channel, candidate.snapshot).is_valid():
            raise ValidationError(f"Save the reviewed {Channel(channel).label} preview before publishing.")
        price = candidate.snapshot.get("price")
        if not price or Decimal(price) < item.floor:
            raise ValidationError("Every marketplace price must meet the approved minimum.")
        if not photo_ids:
            raise ValidationError("At least one photo is required.")
    manifests = {}
    for draft in drafts:
        selected = draft.snapshot.get("selected_photo_ids", photo_ids)
        try:
            if not isinstance(selected, list):
                raise ProviderError("Select the photos again before approval.")
            manifests[draft.pk] = approve_photos(item, selected)
        except ProviderError as error:
            raise ValidationError(str(error)) from None
    for draft in drafts:
        channel = draft.channel
        manifest = manifests[draft.pk]
        draft.approved_at = timezone.now()
        draft.snapshot = {**draft.snapshot, "approved_floor": str(item.floor),
                          "photo_ids": [entry["id"] for entry in manifest["assets"]], "photo_manifest": manifest,
                          "remote_sku": f"SH-{item.id.hex}-{draft.pk}", "brand": item.facts.get("brand", ""),
                          "model": item.facts.get("model", ""), "color": item.facts.get("color", ""),
                          "condition_text": "\n".join(filter(None, (item.condition, item.condition_notes)))[:1000]}
        draft.save(update_fields=["approved_at", "snapshot"])
        if channel in DIRECT:
            listing = Listing.objects.create(item=item, channel=channel, connection=connections[channel],
                                             draft=draft, price=draft.snapshot["price"], state=ListingState.PUBLISHING)
            enqueue(item.owner, OperationKind.PUBLISH, f"publish:{listing.pk}", item=item, listing=listing)
        audit(item, "Listing preview approved", actor=item.owner, channel=channel, draft=draft.pk)
    refresh_item(item)


def register_assisted(item, channel, url, price):
    if item.frozen or not item.approved_at or item.floor is None or price < item.floor:
        raise ValidationError("Confirm the item and price floor before registering a listing.")
    remote_id, url = assisted_listing(channel, url)
    if item.listings.filter(channel=channel).exclude(state__in=Listing.CLOSED).exists():
        raise ValidationError("There is already an open listing for this channel.")
    draft = item.drafts.filter(channel=channel, approved_at__isnull=False, revision=item.revision,
                               listing__isnull=True).order_by("-pk").first()
    listing = Listing.objects.create(item=item, channel=channel, url=url, remote_id=remote_id, price=price, draft=draft,
                                     state=ListingState.ACTIVE, observed_state=ListingState.ACTIVE,
                                     verification_source="owner", last_verified_at=timezone.now())
    audit(item, "Assisted listing reported", actor=item.owner, channel=channel, listing=listing.pk)
    refresh_item(item)


def end_job(item, listing, sale=None):
    from .workflow_offerup_direct import archive_for_sale

    direct_offerup = archive_for_sale(listing) if listing.channel == Channel.OFFERUP else {}
    manual = not direct_offerup and (listing.channel not in DIRECT or not listing.connection_id)
    operation = enqueue(item.owner, OperationKind.END, f"end:{listing.pk}", item=item, listing=listing,
                        sale=sale, manual=manual, **direct_offerup)
    if sale and operation.sale_id != sale.pk:
        operation.sale = sale
        operation.save(update_fields=["sale"])
    if operation.state in IN_PROGRESS or operation.state == OperationState.MANUAL:
        listing.state = ListingState.MANUAL if operation.state == OperationState.MANUAL else ListingState.ENDING
        listing.save(update_fields=["state", "updated_at"])
    return operation


def mark_sold(item, channel="", price=None, *, source="owner", sold_listing=None):
    """The caller holds the item row lock."""
    if item.status == ItemStatus.ARCHIVED:
        raise ValidationError("Restore the archived item before marking it sold.")
    sale, created = Sale.objects.get_or_create(item=item, canceled_at__isnull=True, defaults={
        "source": source, "channel": channel, "price": price,
        "evidence": {"listing": sold_listing.pk} if sold_listing else {},
    })
    if not created:
        return sale
    item.status = ItemStatus.SOLD_PENDING
    item.version += 1
    item.save(update_fields=["status", "version", "updated_at"])
    audit(item, "Sale recorded and publication frozen", actor=item.owner if source == "owner" else None,
          source=source, channel=channel, batch=str(sale.pk))
    for listing in item.listings.exclude(state__in=Listing.CLOSED):
        publish = listing.operations.filter(kind=OperationKind.PUBLISH).first()
        if publish and publish.state == OperationState.QUEUED and not publish.write_checkpoint:
            publish.state, publish.next_at = OperationState.CANCELED, None
            publish.message = "Canceled because the item sold before publication started."
            publish.save(update_fields=["state", "message", "next_at"])
            listing.state = ListingState.CANCELED
            listing.save(update_fields=["state", "updated_at"])
        else:
            end_job(item, listing, sale)
    refresh_item(item)
    return sale


def confirm_ended(item, listing):
    if listing.state in Listing.CLOSED:
        return
    if listing.operations.filter(state__in=IN_PROGRESS, kind__in=[OperationKind.PUBLISH, OperationKind.END,
                                                                  OperationKind.SYNC]).exists():
        raise ValidationError("Wait for marketplace verification before recording manual completion.")
    if listing.state not in {ListingState.MANUAL, ListingState.UNKNOWN, ListingState.FAILED, ListingState.PENDING}:
        raise ValidationError("Request to end this listing before confirming manual completion.")
    listing.state = listing.observed_state = ListingState.ENDED
    listing.verification_source, listing.last_verified_at, listing.last_error = "owner", timezone.now(), ""
    listing.save()
    listing.operations.filter(kind=OperationKind.END).update(
        state=OperationState.VERIFIED, next_at=None, message="Owner confirmed removal on the marketplace.")
    audit(item, "Ending confirmed by owner", actor=item.owner, channel=listing.channel, listing=listing.pk)
    refresh_item(item)


def due(now):
    return (Q(state__in=[OperationState.QUEUED, OperationState.PENDING], next_at__lte=now)
            | Q(state=OperationState.RUNNING, lease_until__lte=now))


def locked(op_id):
    op = Operation.objects.filter(pk=op_id).values("item_id").first()
    if not op:
        return None, None
    item = Item.objects.select_for_update().filter(pk=op["item_id"]).first() if op["item_id"] else None
    return item, Operation.objects.select_for_update().filter(pk=op_id).first()


@transaction.atomic
def claim(op_id):
    item, op = locked(op_id)
    now = timezone.now()
    if op is None or not Operation.objects.filter(due(now), pk=op_id).exists():
        return None
    if op.kind == OperationKind.END and op.listing.state in Listing.CLOSED:
        op.state = OperationState.CANCELED if op.listing.state == ListingState.CANCELED else OperationState.VERIFIED
        op.message = "Listing was already resolved."
        op.next_at = op.lease = op.lease_until = None
        op.save(update_fields=["state", "message", "next_at", "lease", "lease_until"])
        return None
    if op.kind == OperationKind.END and op.listing.operations.filter(
            kind__in=[OperationKind.PUBLISH, OperationKind.SYNC, OperationKind.OFFERUP_ACTION],
            state__in=IN_PROGRESS).exists():
        op.next_at = now + timedelta(seconds=20)
        if op.state == OperationState.RUNNING:
            op.state = OperationState.QUEUED
        op.save(update_fields=["next_at", "state"])
        return None
    op.state = OperationState.RUNNING
    op.attempts += 1
    op.lease_until = now + LEASE
    op.lease = uuid.uuid4()
    op.save(update_fields=["state", "attempts", "lease_until", "lease"])
    return op


class Superseded(Exception):
    pass


class Freeze(Exception):
    pass


def assert_lease(current, claimed):
    if not current or current.lease != claimed.lease or current.state != OperationState.RUNNING:
        raise Superseded


@transaction.atomic
def guard(op, stage):
    item, current = locked(op.pk)
    assert_lease(current, op)
    listing = current.listing
    if not listing.connection.enabled:
        raise ProviderError("The original marketplace connection is disabled.")
    if op.kind == OperationKind.PUBLISH:
        if not item or item.frozen or item.revision != op.revision:
            raise Freeze
        if listing.connection.environment != publish_environment(listing.channel, listing.connection.owner_id):
            raise ProviderError("The configured marketplace environment changed after approval.")
        if not has_matching_application(listing.connection):
            raise ProviderError("Save the marketplace app credentials and reconnect the seller account in Settings.")
        if not listing.draft.approved_at or item.floor is None or listing.price < item.floor:
            raise ProviderError("The publication approval, minimum price or connection changed.")
    current.write_checkpoint = stage
    current.save(update_fields=["write_checkpoint"])
    op.write_checkpoint = stage


@transaction.atomic
def remember_id(op, remote_id):
    item, current = locked(op.pk)
    assert_lease(current, op)
    listing = Listing.objects.get(pk=current.listing_id)
    listing.remote_id = remote_id
    listing.save(update_fields=["remote_id", "updated_at"])
    op.listing.remote_id = remote_id


def delay(op):
    return timezone.now() + timedelta(seconds=min(15 * 2 ** (op.attempts - 1), 300))


@transaction.atomic
def finish(op, state, message="", observation=None, listing_state=None, *, result=None):
    item, current = locked(op.pk)
    assert_lease(current, op)
    current.state, current.message, current.lease, current.lease_until = state, message[:300], None, None
    current.next_at = delay(op) if state == OperationState.PENDING else None
    fields = ["state", "message", "lease", "lease_until", "next_at"]
    if result is not None:
        current.payload = {**current.payload, "result": result}
        fields.append("payload")
    current.save(update_fields=fields)
    if current.listing_id:
        listing = Listing.objects.get(pk=current.listing_id)
        if observation:
            if observation.remote_id:
                listing.remote_id = observation.remote_id
            if observation.url:
                listing.url = observation.url
            if observation.state != ListingState.UNKNOWN:
                listing.observed_state = observation.state
                listing.last_verified_at = timezone.now()
                listing.verification_source = "marketplace"
        if listing_state:
            listing.state = listing_state
        listing.version = F("version") + 1
        listing.last_error = current.message if state not in (OperationState.VERIFIED, OperationState.CANCELED) else ""
        listing.save()
        if observation and observation.state == ListingState.SOLD:
            mark_sold(item, channel=listing.channel, source="poll", sold_listing=listing)
        if item.status == ItemStatus.SOLD_PENDING and listing.state not in Listing.CLOSED and op.kind == OperationKind.PUBLISH:
            end_job(item, listing, item.sales.filter(canceled_at__isnull=True).first())
        audit(item, current.get_kind_display() + " " + current.get_state_display().lower(),
              source="marketplace", channel=listing.channel, listing=listing.pk, state=listing.state)
    if item:
        refresh_item(item)
