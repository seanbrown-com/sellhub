"""Seller-completed marketplace workflows using approved Sell Hub drafts."""

from django.core.exceptions import ValidationError
from django.utils import timezone

from .channels import ASSISTED, GUIDED, assisted_listing
from .drafts import GUIDED_FIELDS, guided_defaults
from .inventory import audit
from .models import Channel, ItemStatus, Listing, ListingState, OperationKind, OperationState
from .operations import IN_PROGRESS, confirm_ended, end_job, enqueue, mark_sold, refresh_item


HANDOFF = "guided-post:"
GUIDANCE = {
    Channel.VINTED: (
        "Choose the category, then check its brand, size, color and condition options.",
        "Choose the parcel size on Vinted.",
    ),
    Channel.MERCARI: (
        "Check the category, brand and condition on Mercari.",
        "Measure the packed item and select its shipping option.",
    ),
    Channel.POSHMARK: (
        "Check the category, size, brand and color on Poshmark.",
        "Enter the original price if known and review the listing price.",
    ),
    Channel.DEPOP: (
        "Check the category, brand, size and condition on Depop.",
        "Set shipping in the Selling Hub and review any required style or item attributes.",
    ),
}
TERMS = {
    Channel.VINTED: "https://www.vinted.com/terms-and-conditions",
    Channel.MERCARI: "https://www.mercari.com/us/help_center/topics/listing/policies/prohibited-conduct/",
    Channel.POSHMARK: "https://poshmark.com/terms",
    Channel.DEPOP: "https://depophelp.zendesk.com/hc/en-gb/articles/360001773148-Terms-of-Service",
}


def pending_handoffs(item):
    return item.operations.filter(kind=OperationKind.PUBLISH, key__startswith=HANDOFF, state=OperationState.MANUAL,
                                  listing__channel__in=GUIDED, listing__remote_id="")


def start_handoff(item, draft):
    """The caller holds the inventory item lock."""
    data = draft.snapshot
    if (draft.channel not in GUIDED or draft.item_id != item.pk or draft.revision != item.revision
            or item.frozen or not draft.approved_at or not data.get("photo_manifest")
            or not item.floor or data.get("approved_floor") != str(item.floor)):
        raise ValidationError("Review the current marketplace copy, photos and price floor again.")
    if item.listings.filter(channel=draft.channel).exclude(state__in=Listing.CLOSED).exists():
        raise ValidationError("Resolve the existing listing or posting handoff before starting another one.")
    listing = Listing.objects.create(item=item, draft=draft, channel=draft.channel, price=data["price"],
                                     state=ListingState.PENDING)
    enqueue(item.owner, OperationKind.PUBLISH, f"{HANDOFF}{listing.pk}", item=item, listing=listing,
            manual=True, payload={"draft": draft.pk})
    audit(item, "Manual posting prepared", actor=item.owner, channel=draft.channel, listing=listing.pk)
    refresh_item(item)


def attribute_rows(item, draft):
    fields = {"category": "Category", **GUIDED_FIELDS, "shipping": "Delivery"}
    values = {**guided_defaults(item), **draft.snapshot}
    return [(label, value) for key, label in fields.items() if (value := values.get(key))]


def handoff_details(listing):
    return {"draft": listing.draft, "url": ASSISTED[listing.channel][0],
            "attributes": attribute_rows(listing.item, listing.draft),
            "instructions": GUIDANCE[listing.channel]}


def complete_handoff(item, listing, job, outcome, url):
    if outcome == "clear":
        job.state, job.message = OperationState.CANCELED, "Owner checked the marketplace and reported no listing."
        listing.state = ListingState.CANCELED
        listing.operations.filter(kind=OperationKind.END, state=OperationState.MANUAL).update(
            state=OperationState.CANCELED, message="Owner confirmed that this attempt produced no listing.",
        )
    else:
        if outcome != "live":
            raise ValidationError("Confirm the result after checking your marketplace account.")
        if not 1 <= len(url) <= 800:
            raise ValidationError("Enter the full public listing URL from your marketplace account.")
        listing.remote_id, listing.url = assisted_listing(listing.channel, url)
        listing.state = listing.observed_state = ListingState.ACTIVE
        listing.verification_source, listing.last_verified_at = "owner", timezone.now()
        job.state, job.message = OperationState.VERIFIED, "Owner confirmed the listing is live."
    listing.version += 1
    listing.save()
    job.save(update_fields=["state", "message"])
    if outcome == "live" and item.status in {ItemStatus.SOLD_PENDING, ItemStatus.SOLD_CLOSED}:
        end_job(item, listing, item.sales.filter(canceled_at__isnull=True).first())
    audit(item, job.message, actor=item.owner, channel=listing.channel, listing=listing.pk)
    refresh_item(item)


def report_status(item, listing, status):
    if (listing.channel not in GUIDED or not listing.remote_id or not listing.url or listing.state in Listing.CLOSED
            or item.status == ItemStatus.ARCHIVED or listing.operations.filter(state__in=IN_PROGRESS).exists()):
        raise ValidationError("This listing is unavailable for a seller status report.")
    if status == "ended":
        if listing.state == ListingState.ACTIVE:
            end_job(item, listing, item.sales.filter(canceled_at__isnull=True).first())
        return confirm_ended(item, listing)
    if status == "unknown":
        listing.last_error = "Seller could not confirm the current marketplace status."
    else:
        if status not in {ListingState.ACTIVE, ListingState.SOLD}:
            raise ValidationError("Choose the status shown on the marketplace.")
        listing.observed_state = status
        listing.verification_source, listing.last_verified_at, listing.last_error = "owner", timezone.now(), ""
        if status == ListingState.SOLD:
            listing.state = ListingState.SOLD
            listing.operations.filter(kind=OperationKind.END, state=OperationState.MANUAL).update(
                state=OperationState.VERIFIED, message="Owner confirmed sale on the marketplace.",
            )
    listing.version += 1
    listing.save()
    audit(item, "Seller checked marketplace listing", actor=item.owner, channel=listing.channel, listing=listing.pk,
          status=status)
    if status == ListingState.SOLD:
        mark_sold(item, channel=listing.channel, sold_listing=listing)
    refresh_item(item)
