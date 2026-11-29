from urllib.parse import urlsplit

from django.conf import settings
from django.core import signing
from django.urls import reverse

from .models import Photo
from .providers.base import ProviderError

SALT = "sellhub.marketplace-photo.v1"
DELIVERY_AGE = 60 * 60 * 12


def marketplace_photos(draft, channel):
    ids = draft.snapshot["photo_ids"]
    photos = Photo.objects.filter(item=draft.item, pk__in=ids).in_bulk()
    if len(photos) != len(ids):
        raise ProviderError("An approved listing photo is unavailable.")
    if channel == "file":
        files = []
        for pk in ids:
            with photos[pk].image.open("rb") as handle:
                files.append(handle.read())
        return files
    parsed = urlsplit(settings.PUBLIC_BASE_URL)
    if parsed.scheme != "https" or not parsed.netloc or parsed.path or parsed.query or parsed.fragment:
        raise ProviderError("Set a public HTTPS URL for temporary marketplace photo delivery.")
    return [settings.PUBLIC_BASE_URL + reverse("shared_photo", args=[pk, signing.dumps({
        "photo": pk, "draft": draft.pk, "channel": channel,
    }, salt=SALT)]) for pk in ids]
