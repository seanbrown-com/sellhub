from urllib.parse import urlsplit

from django.conf import settings
from django.core import signing
from django.urls import reverse

from .photo_manifest import file_payloads, selected_photos
from .providers.base import ProviderError

SALT = "sellhub.marketplace-photo.v1"
DELIVERY_AGE = 60 * 60 * 12


def marketplace_photos(draft, channel):
    ids = draft.snapshot["photo_ids"]
    selected_photos(draft.item, ids)
    if channel == "file":
        return [photo["buffer"] for photo in file_payloads(draft.item, ids, draft.snapshot.get("photo_manifest"))]
    parsed = urlsplit(settings.PUBLIC_BASE_URL)
    if parsed.scheme != "https" or not parsed.netloc or parsed.path or parsed.query or parsed.fragment:
        raise ProviderError("Set a public HTTPS URL for temporary marketplace photo delivery.")
    return [settings.PUBLIC_BASE_URL + reverse("shared_photo", args=[pk, signing.dumps({
        "photo": pk, "draft": draft.pk, "channel": channel,
    }, salt=SALT)]) for pk in ids]
