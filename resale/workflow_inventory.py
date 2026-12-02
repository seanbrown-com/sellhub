from .drafts import master
from .models import Item, ItemKind
from .photo_manifest import MAX_COUNT, approve_photos, file_payloads
from .providers.base import ProviderError


DEMO_CATEGORIES = {ItemKind.OTHER: "other", ItemKind.CLOTHING: "clothing", ItemKind.COMPONENT: "electronics",
                   ItemKind.GEAR: "gear"}


def inventory_snapshot(item):
    revision = item.approved_revisions.filter(revision=item.revision).first()
    if (not revision or not item.approved_at or item.frozen or not item.floor or not item.ask
            or item.ask < item.floor):
        raise ProviderError("Choose an item with approved facts, photos, and an asking price at or above its floor.")
    photos = [{"id": pk, "digest": digest} for pk, digest in item.photos.values_list("pk", "digest")]
    if not 1 <= len(photos) <= MAX_COUNT or [photo["id"] for photo in photos] != revision.owner_facts.get("photo_ids"):
        raise ProviderError("Confirm the current photo set before preparing a browser run.")
    condition = {"new": "new", "used": "used"}.get(item.condition.strip().lower(), "other")
    return {
        "item": str(item.pk), "revision": item.revision, "floor": str(item.floor), "photos": photos,
        "photo_manifest": approve_photos(item, [entry["id"] for entry in photos]),
        "fields": {
            "title": item.title, "description": master(item).replace("\r\n", "\n").replace("\r", "\n"),
            "price_usd": str(item.ask),
            "category_code": DEMO_CATEGORIES.get(item.category, "other"), "condition_code": condition,
        },
    }


def check_snapshot(owner_id, snapshot, *, lock=False):
    items = Item.objects.select_for_update() if lock else Item.objects
    item = items.filter(owner_id=owner_id, pk=snapshot["item"]).first()
    current = inventory_snapshot(item) if item else {}
    if "photo_manifest" not in snapshot:
        current.pop("photo_manifest", None)
    if current != snapshot:
        raise ProviderError("The approved inventory changed. Run a new browser test using the current item.")
    return item


def inventory_values(owner_id, snapshot):
    item = check_snapshot(owner_id, snapshot)
    values = {f"listing.{key}": value for key, value in snapshot["fields"].items()}
    digests = {entry["id"]: entry["digest"] for entry in snapshot["photos"]}
    values["listing.photo_files"] = file_payloads(
        item, list(digests), snapshot.get("photo_manifest"), expected_digests=digests,
    )
    return values
