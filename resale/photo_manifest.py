from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path

from django.core.exceptions import SuspiciousFileOperation
from django.core.files.storage import FileSystemStorage

from PIL import Image

from .providers.base import ProviderError


MAX_PHOTO_BYTES = 5 * 1024 * 1024
MAX_TOTAL_BYTES = 20 * 1024 * 1024
MAX_COUNT = 8
POLICY_VERSION = 1


def photo_digest(entries):
    encoded = json.dumps(entries, sort_keys=True, separators=(",", ":")).encode()
    return sha256(encoded).hexdigest()


def read_photo(photo, digest):
    try:
        storage = photo.image.storage
        if isinstance(storage, FileSystemStorage):
            root = Path(storage.location).resolve()
            relative = Path(storage.path(photo.image.name)).relative_to(storage.location)
            path = root / relative
            if path.resolve(strict=True) != path:
                raise SuspiciousFileOperation("Unexpected photo symlink")
        with photo.image.open("rb") as handle:
            buffer = handle.read(MAX_PHOTO_BYTES + 1)
    except (OSError, ValueError, SuspiciousFileOperation):
        raise ProviderError("MEDIA_NOT_FOUND · An approved photo could not be read.") from None
    if not buffer or len(buffer) > MAX_PHOTO_BYTES:
        raise ProviderError("PHOTO_TOO_LARGE · An approved photo exceeds the upload limit.")
    if sha256(buffer).hexdigest() != digest or photo.digest != digest:
        raise ProviderError("MEDIA_CHANGED_AFTER_APPROVAL · Review the current photo before proceeding.")
    return buffer


def selected_photos(item, ids):
    if (not isinstance(ids, list) or not 1 <= len(ids) <= MAX_COUNT
            or any(type(pk) is not int for pk in ids) or len(set(ids)) != len(ids)):
        raise ProviderError("NO_APPROVED_PHOTOS · Select between one and eight distinct item photos.")
    photos = item.photos.in_bulk(ids)
    if len(photos) != len(ids):
        raise ProviderError("MEDIA_NOT_FOUND · One or more selected photos do not belong to this item.")
    return [photos[pk] for pk in ids]


def approve_photos(item, ids):
    entries = []
    for index, photo in enumerate(selected_photos(item, ids), start=1):
        buffer = read_photo(photo, photo.digest)
        try:
            with Image.open(BytesIO(buffer), formats=["JPEG"]) as image:
                width, height = image.size
                image.verify()
        except (OSError, SyntaxError, ValueError):
            raise ProviderError("IMAGE_INVALID · Choose a readable normalized photo.") from None
        entries.append({
            "id": photo.pk, "digest": photo.digest, "bytes": len(buffer), "width": width, "height": height,
            "name": f"photo-{index:02}.jpg", "mime": "image/jpeg", "position": index, "cover": index == 1,
        })
    if sum(entry["bytes"] for entry in entries) > MAX_TOTAL_BYTES:
        raise ProviderError("PHOTO_TOO_LARGE · The approved selection exceeds the upload budget.")
    return {"version": POLICY_VERSION, "assets": entries, "digest": photo_digest(entries)}


def file_payloads(item, ids, manifest=None, *, expected_digests=None):
    photos = selected_photos(item, ids)
    entries = manifest["assets"] if manifest else None
    if manifest and (manifest["version"] != POLICY_VERSION or manifest["digest"] != photo_digest(entries)
                     or [entry["id"] for entry in entries] != ids):
        raise ProviderError("WORKFLOW_CHANGED · Reapprove the exact photo selection.")
    total = 0
    files = []
    for index, photo in enumerate(photos):
        approved = entries[index] if entries else None
        digest = approved["digest"] if approved else (expected_digests or {}).get(photo.pk, photo.digest)
        buffer = read_photo(photo, digest)
        total += len(buffer)
        if total > MAX_TOTAL_BYTES or (approved and len(buffer) != approved["bytes"]):
            raise ProviderError("MEDIA_CHANGED_AFTER_APPROVAL · The approved byte lengths no longer match.")
        files.append({"name": approved["name"] if approved else f"photo-{photo.pk}.jpg",
                      "mimeType": "image/jpeg", "buffer": buffer})
    return files
