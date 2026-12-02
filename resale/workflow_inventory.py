from hashlib import sha256

from .drafts import master
from .models import Item, ItemKind
from .providers.base import ProviderError


DEMO_CATEGORIES = {ItemKind.OTHER: "other", ItemKind.CLOTHING: "clothing", ItemKind.COMPONENT: "electronics",
                   ItemKind.GEAR: "gear"}
MAX_PHOTO_BYTES = 5 * 1024 * 1024
MAX_TOTAL_BYTES = 20 * 1024 * 1024


def inventory_snapshot(item):
    revision = item.approved_revisions.filter(revision=item.revision).first()
    if (not revision or not item.approved_at or item.frozen or not item.floor or not item.ask
            or item.ask < item.floor):
        raise ProviderError("Choose an item with approved facts, photos, and an asking price at or above its floor.")
    photos = [{"id": pk, "digest": digest} for pk, digest in item.photos.values_list("pk", "digest")]
    if not 1 <= len(photos) <= 8 or [photo["id"] for photo in photos] != revision.owner_facts.get("photo_ids"):
        raise ProviderError("Confirm the current photo set before preparing a browser run.")
    condition = {"new": "new", "used": "used"}.get(item.condition.strip().lower(), "other")
    return {
        "item": str(item.pk), "revision": item.revision, "floor": str(item.floor), "photos": photos,
        "fields": {
            "title": item.title, "description": master(item).replace("\r\n", "\n").replace("\r", "\n"),
            "price_usd": str(item.ask),
            "category_code": DEMO_CATEGORIES.get(item.category, "other"), "condition_code": condition,
        },
    }


def check_snapshot(owner_id, snapshot, *, lock=False):
    items = Item.objects.select_for_update() if lock else Item.objects
    item = items.filter(owner_id=owner_id, pk=snapshot["item"]).first()
    if not item or inventory_snapshot(item) != snapshot:
        raise ProviderError("The approved inventory changed. Run a new browser test using the current item.")
    return item


def inventory_values(owner_id, snapshot):
    item = check_snapshot(owner_id, snapshot)
    values = {f"listing.{key}": value for key, value in snapshot["fields"].items()}
    photos = item.photos.in_bulk([entry["id"] for entry in snapshot["photos"]])
    files = []
    total = 0
    for approved in snapshot["photos"]:
        photo = photos.get(approved["id"])
        if photo is None:
            raise ProviderError("An approved inventory photo is missing.")
        try:
            with photo.image.open("rb") as handle:
                buffer = handle.read(MAX_PHOTO_BYTES + 1)
        except OSError:
            raise ProviderError("An approved inventory photo could not be read.") from None
        total += len(buffer)
        if len(buffer) > MAX_PHOTO_BYTES or total > MAX_TOTAL_BYTES:
            raise ProviderError("The approved photos exceed the browser upload limit.")
        if sha256(buffer).hexdigest() != approved["digest"]:
            raise ProviderError("An approved inventory photo no longer matches its checksum.")
        files.append({"name": f"photo-{photo.pk}.jpg", "mimeType": "image/jpeg", "buffer": buffer})
    values["listing.photo_files"] = files
    return values
