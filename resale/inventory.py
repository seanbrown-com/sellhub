import hashlib
import io
import uuid
from contextlib import suppress

from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.db import transaction
from PIL import Image, ImageOps, UnidentifiedImageError
from pillow_heif import register_heif_opener

from .forms import FactsForm
from .models import AuditEvent, ItemStatus, Listing, OperationKind, OperationState, Photo
from .recognition import review_suggestions

register_heif_opener()
MAX_FILES = 8
MAX_UPLOAD = 16 * 1024 * 1024
MAX_PIXELS = 30_000_000


def review_values(item, proposal=None):
    values = {
        "version": item.version, **{key: getattr(item, key) for key in FactsForm.item_fields}, **item.facts,
        "tags": ", ".join(item.tags.values_list("name", flat=True)),
    }
    if not proposal or item.approved_at:
        return values
    mapping = {"manufacturer_part_number": "part_number", "item_kind": "category", "observed_condition": "condition"}
    for key in ("brand", "model", "variant", "size", "color", "barcode", "material", *mapping):
        field = mapping.get(key, key)
        if proposal.get(key) and (not values.get(field) or (field == "category" and not item.facts)):
            limit = getattr(FactsForm.base_fields[field], "max_length", None)
            values[field] = proposal[key][:limit]
    suggestions = review_suggestions(proposal)
    for key in ("title", "condition_notes", "description", "tags", "accessories"):
        if not values.get(key):
            values[key] = suggestions[key]
    return values


def audit(item, action, *, actor=None, source="owner", **details):
    AuditEvent.objects.create(item=item, actor=actor, source=source, action=action, details=details)


def check_edit(item, version=None):
    from .assisted_marketplaces import pending_handoffs
    from .workflow_verification import standalone_posts

    if item.frozen:
        raise ValidationError("This item is frozen.")
    if version is not None and item.version != version:
        raise ValidationError("This item changed. Reload before saving.")
    if item.operations.filter(kind=OperationKind.PUBLISH, state__in=[
        OperationState.QUEUED, OperationState.RUNNING, OperationState.PENDING,
    ]).exists():
        raise ValidationError("Wait for publication to finish before editing this item.")
    if standalone_posts().filter(item=item, state=OperationState.MANUAL).exists():
        raise ValidationError("Resolve the unverified marketplace post before editing the approved item.")
    if pending_handoffs(item).exists():
        raise ValidationError("Finish or clear the manual posting handoff before editing the approved item.")


def invalidate(item, *, review=False):
    item.revision += 1
    item.version += 1
    item.ask = None
    item.floor = None
    if review:
        item.approved_at = None
    if not item.listings.exclude(state__in=Listing.CLOSED).exists():
        item.status = ItemStatus.REVIEW if item.approved_at else ItemStatus.DRAFT


def normalize_photo(upload):
    if not 0 < upload.size <= MAX_UPLOAD:
        raise ValidationError("Each photo must be 16 MB or smaller.")
    try:
        with Image.open(upload, formats=["JPEG", "PNG", "WEBP", "HEIF"]) as image:
            if image.width * image.height > MAX_PIXELS or getattr(image, "n_frames", 1) != 1:
                raise ValidationError("Choose a single-frame photo with at most 30 megapixels.")
            corrected = ImageOps.exif_transpose(image).convert("RGB")
            corrected.thumbnail((2200, 2200))
            clean = Image.new("RGB", corrected.size)
            clean.paste(corrected)
            output = io.BytesIO()
            clean.save(output, format="JPEG", quality=88, optimize=True)
    except (UnidentifiedImageError, OSError, ValueError, SyntaxError, RuntimeError, Image.DecompressionBombError):
        raise ValidationError("Upload a readable JPEG, PNG, WebP or HEIC photo.") from None
    return output.getvalue()


def store_photos(item, files, purpose):
    if not files:
        raise ValidationError("Select at least one photo.")
    if item.photos.count() + len(files) > MAX_FILES:
        raise ValidationError("An item can have up to eight photos.")
    prepared = {}
    for file in files:
        data = normalize_photo(file)
        prepared[hashlib.sha256(data).hexdigest()] = (data, file)
    existing = set(item.photos.values_list("digest", flat=True))
    prepared = {digest: data for digest, data in prepared.items() if digest not in existing}
    if not prepared:
        raise ValidationError("These photos are already attached.")
    invalidate(item, review=True)
    item.save()
    position = (item.photos.order_by("-position").values_list("position", flat=True).first() or 0) + 1
    saved = []
    try:
        for digest, (data, original) in prepared.items():
            photo = Photo(item=item, digest=digest, position=position, purpose=purpose)
            photo.image.save(f"{uuid.uuid4().hex}.jpg", ContentFile(data), save=False)
            saved.append((photo.image.storage, photo.image.name))
            original.seek(0)
            photo.original.save(f"{uuid.uuid4().hex}.original", original, save=False)
            saved.append((photo.original.storage, photo.original.name))
            photo.save()
            position += 1
    except Exception:
        for storage, filename in saved:
            with suppress(OSError):
                storage.delete(filename)
        raise


def delete_photo_file(photo):
    files = [(field.storage, field.name) for field in (photo.image, photo.original) if field.name]

    def remove_file():
        for storage, filename in files:
            with suppress(OSError):
                storage.delete(filename)

    transaction.on_commit(remove_file)
