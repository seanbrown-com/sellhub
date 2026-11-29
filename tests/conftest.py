from io import BytesIO

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from PIL import Image, TiffImagePlugin


@pytest.fixture(autouse=True)
def local_media(settings, tmp_path, monkeypatch):
    settings.MEDIA_ROOT = tmp_path / "media"
    monkeypatch.setattr("resale.views.notify_worker", lambda: None)


@pytest.fixture
def jpeg():
    def create(color="darkgoldenrod", *, geo=False):
        buffer = BytesIO()
        image = Image.new("RGB", (320, 240), color)
        options = {}
        if geo:
            exif = Image.Exif()
            exif[274] = 6
            exif[34853] = {1: "N", 2: tuple(TiffImagePlugin.IFDRational(value) for value in (40, 1, 2))}
            options["exif"] = exif
        image.save(buffer, format="JPEG", **options)
        return SimpleUploadedFile("sample.jpg", buffer.getvalue(), content_type="image/jpeg")

    return create


@pytest.fixture
def owner(django_user_model):
    return django_user_model.objects.create_user("owner", password="test-only-book-rose")


@pytest.fixture
def owner_client(client, owner):
    client.force_login(owner)
    return client
