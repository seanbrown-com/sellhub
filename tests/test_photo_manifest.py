import pytest

from resale.photo_manifest import approve_photos, file_payloads
from resale.providers.base import ProviderError
from tests.test_workflow import priced, reviewed


@pytest.mark.django_db
def test_photo_manifest_scopes_assets_and_rejects_tampered_bytes(priced):
    photo = priced.photos.get()
    manifest = approve_photos(priced, [photo.pk])
    row = manifest["assets"][0]
    assert photo.original and photo.original.name.startswith("originals/")
    assert row["id"] == photo.pk and row["cover"] and row["position"] == 1
    assert row["width"] == 320 and row["mime"] == "image/jpeg"
    assert file_payloads(priced, [photo.pk], manifest)[0]["name"] == "photo-01.jpg"
    with pytest.raises(ProviderError, match="do not belong"):
        approve_photos(priced, [photo.pk + 1])
    with open(photo.image.path, "wb") as handle:
        handle.write(b"changed bytes")
    with pytest.raises(ProviderError, match="MEDIA_CHANGED_AFTER_APPROVAL"):
        file_payloads(priced, [photo.pk], manifest)


@pytest.mark.django_db
def test_asset_resolver_accepts_storage_without_a_filesystem_path(priced, monkeypatch):
    from django.core.files.base import ContentFile
    from django.core.files.storage import InMemoryStorage

    photo = priced.photos.get()
    with photo.image.open() as handle:
        buffer = handle.read()
    storage = InMemoryStorage()
    assert storage.save(photo.image.name, ContentFile(buffer)) == photo.image.name
    monkeypatch.setattr(photo._meta.get_field("image"), "storage", storage)
    manifest = approve_photos(priced, [photo.pk])
    assert file_payloads(priced, [photo.pk], manifest)[0]["buffer"] == buffer
