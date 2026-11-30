import io
import zipfile
from decimal import Decimal

import pytest
from django.core import signing
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from PIL import Image

from resale.media import SALT, marketplace_photos
from resale.models import Analysis, Item, ItemStatus, Listing, ListingDraft, Operation, PriceSnapshot
from resale.recognition import sanitize
from resale.tasks import run_operation


pytestmark = pytest.mark.django_db


def confirm(client, item, **overrides):
    return client.post(reverse("confirm_details", args=[item.pk]), {
        "version": item.version, "sku": item.sku, "title": "Zildjian A Custom cymbal",
        "category": "music_gear", "condition": "Very Good", "brand": "Zildjian", "model": "A Custom",
        "size": "18 inch", "tested": "untested", "confirmed": "on", "tags": "Gear, cymbals", **overrides,
    })


@pytest.fixture
def reviewed(owner_client, jpeg):
    response = owner_client.post(reverse("new_item"), {"photos": jpeg()})
    assert response.status_code == 302
    item = Item.objects.get()
    confirm(owner_client, item)
    item.refresh_from_db()
    assert item.approved_at
    return item


@pytest.fixture
def priced(owner_client, reviewed):
    response = owner_client.post(reverse("price", args=[reviewed.pk]),
                                 {"ask": "150", "floor": "100", "revision": reviewed.revision, "strategy": "manual"})
    assert response.status_code == 302
    reviewed.refresh_from_db()
    assert reviewed.floor == Decimal("100")
    return reviewed


def test_upload_rejects_invalid_and_strips_metadata(owner_client, client, owner, django_user_model, jpeg):
    bad = SimpleUploadedFile("wrong.jpg", b"nothing here", content_type="image/jpeg")
    assert owner_client.post(reverse("new_item"), {"photos": bad}).status_code == 200
    assert not Item.objects.exists()
    owner_client.post(reverse("new_item"), {"photos": jpeg(geo=True)})
    item = Item.objects.get()
    photo = item.photos.get()
    with photo.image.open() as handle, Image.open(handle) as result:
        assert not result.getexif()
        assert result.size == (240, 320)
    assert owner_client.get(reverse("photo", args=[photo.pk])).status_code == 200
    client.force_login(django_user_model.objects.create_user("someone-else"))
    assert client.get(reverse("photo", args=[photo.pk])).status_code == 404
    assert client.get(reverse("detail", args=[item.pk])).status_code == 404
    assert client.post(reverse("mark_sold", args=[item.pk])).status_code == 404


def test_signed_delivery_requires_approved_marketplace_draft(priced, settings, client):
    settings.PUBLIC_BASE_URL = "https://resale.example.com"
    photo = priced.photos.get()
    draft = ListingDraft.objects.create(item=priced, channel="ebay", revision=priced.revision,
                                        approved_at=priced.approved_at, snapshot={"photo_ids": [photo.pk]})
    url = marketplace_photos(draft, "ebay")[0].removeprefix(settings.PUBLIC_BASE_URL)
    response = client.get(url)
    assert response.status_code == 200
    assert response["Cache-Control"] == "private, no-store"
    bad_token = signing.dumps({"photo": photo.pk, "channel": "facebook", "draft": draft.pk}, salt=SALT)
    assert client.get(reverse("shared_photo", args=[photo.pk, bad_token])).status_code == 404
    assert client.get(url.replace(f"/{photo.pk}/", f"/{photo.pk + 1}/")).status_code == 404


def test_login_and_csrf(owner, priced):
    from django.test import Client

    browser = Client(enforce_csrf_checks=True)
    assert browser.get(reverse("dashboard")).status_code == 302
    browser.get(reverse("login"))
    csrf = browser.cookies["csrftoken"].value
    assert browser.post(reverse("login"), {"username": owner.username, "password": "test-only-book-rose",
                                           "csrfmiddlewaretoken": csrf}).status_code == 302
    assert browser.post(reverse("mark_sold", args=[priced.pk])).status_code == 403
    assert browser.get(reverse("mark_sold", args=[priced.pk])).status_code == 405


def test_invalidating_revision_never_reuses_prices_or_drafts(owner_client, priced):
    owner_client.post(reverse("generate", args=[priced.pk]))
    start = priced.revision
    priced.refresh_from_db()
    assert priced.drafts.filter(revision=start).exists()
    confirm(owner_client, priced, model="A Custom Projection")
    priced.refresh_from_db()
    assert priced.revision > start and priced.ask is None and priced.floor is None
    assert priced.price_snapshots.filter(revision=start).exists()
    assert not priced.drafts.filter(revision=priced.revision).exists()
    assert b"Projection" in owner_client.get(reverse("detail", args=[priced.pk])).content


def test_ai_keeps_low_confidence_model_unknown_and_never_auto_approves(owner_client, owner, jpeg, settings, monkeypatch):
    settings.OPENAI_API_KEY = "unit-test"
    owner_client.post(reverse("new_item"), {"photos": jpeg()})
    item = Item.objects.get()
    photo = item.photos.get()
    proposal = sanitize({"item_kind": "music_gear", "brand": "Zildjian", "model": "Wrong model", "working_status": "tested",
                         "evidence": [{"field": "brand", "photo_id": photo.pk, "observation": "logo", "confidence": .93},
                                      {"field": "model", "photo_id": photo.pk, "observation": "blurred", "confidence": .33},
                                      {"field": "variant", "photo_id": 999, "observation": "missing", "confidence": 1}]},
                        {photo.pk})
    monkeypatch.setattr("resale.tasks.identify", lambda photos, **kwargs: (proposal, [photo.digest]))
    owner_client.post(reverse("analyze", args=[item.pk]))
    run_operation.apply(args=[str(Operation.objects.get().pk)])
    item.refresh_from_db()
    assert item.status == ItemStatus.REVIEW and not item.approved_at and not item.facts
    assert Analysis.objects.get().proposal["model"] is None
    assert "working_status" in proposal["unknown_fields"]
    response = owner_client.get(reverse("detail", args=[item.pk]))
    assert b"needs verification" in response.content
    assert b"Wrong model" not in response.content


def test_pricing_separates_owner_sold_display_and_asking(owner_client, reviewed):
    def add(title, price, kind, suffix):
        owner_client.post(reverse("add_comparable", args=[reviewed.pk]), {
            "title": title, "amount": price, "kind": kind, "url": f"https://www.ebay.com/itm/{suffix}", "currency": "USD",
        })
        comp = reviewed.price_snapshots.get().comparables.get(title=title)
        owner_client.post(reverse("review_comparable", args=[reviewed.pk, comp.pk]), {"decision": "include"})

    add("Displayed sold cymbal", "177", "sold_display", 1)
    add("Active cymbal one", "130", "active_ask", 2)
    assert "strategies" not in reviewed.price_snapshots.get().evidence
    add("Active cymbal two", "160", "active_ask", 3)
    evidence = reviewed.price_snapshots.get().evidence
    assert evidence["sold_display"]["count"] == 1
    assert evidence["strategies"] == {"source": "active_ask", "quick": "130.00", "balanced": "145.00", "patient": "160.00"}
    html = owner_client.get(reverse("detail", args=[reviewed.pk])).content
    assert b"Active asking price" in html and b"Displayed as sold" in html
    assert b"Completed-sale evidence is limited" in html


def test_assisted_requires_exact_url_and_floor_then_manual_end(owner_client, priced):
    owner_client.post(reverse("generate", args=[priced.pk]))
    draft = priced.drafts.get(channel="facebook")
    owner_client.post(reverse("edit_draft", args=[priced.pk, draft.pk]), {
        "facebook-title": "Zildjian", "facebook-body": "Untested", "facebook-price": "140",
        "facebook-shipping": "Local pickup",
    })
    owner_client.post(reverse("publish", args=[priced.pk]), {"draft": [draft.pk]})
    zipped = owner_client.get(reverse("assets", args=[priced.pk, draft.pk]))
    with zipfile.ZipFile(io.BytesIO(b"".join(zipped.streaming_content))) as package:
        assert package.namelist() == ["listing.txt", "photo-1.jpg"]
    for link, price in [("https://www.facebook.com/marketplace/create/item", "110"),
                        ("https://www.facebook.com.evil.example/marketplace/item/100", "130"),
                        ("https://www.facebook.com/marketplace/item/100", "99")]:
        owner_client.post(reverse("assisted", args=[priced.pk]), {"channel": "facebook", "url": link, "price": price})
        assert not Listing.objects.exists()
    owner_client.post(reverse("assisted", args=[priced.pk]), {
        "channel": "facebook", "url": "https://www.facebook.com/marketplace/item/12345/?tracking=1", "price": "140",
    })
    listing = Listing.objects.get()
    assert listing.verification_source == "owner" and "?" not in listing.url
    response = owner_client.post(reverse("mark_sold", args=[priced.pk]), HTTP_ACCEPT="application/json")
    assert response.status_code == 202
    assert owner_client.post(reverse("mark_sold", args=[priced.pk]), HTTP_ACCEPT="application/json").json() == response.json()
    listing.refresh_from_db()
    assert listing.state == "requires_manual_action"
    assert owner_client.get(reverse("sale_progress", args=[response.json()["batch"]])).status_code == 200
    owner_client.post(reverse("listing_action", args=[priced.pk, listing.pk]), {"action": "confirm", "confirm": "yes"})
    priced.refresh_from_db()
    listing.refresh_from_db()
    assert priced.status == ItemStatus.SOLD_CLOSED
    assert listing.verification_source == "owner" and listing.state == "ended"


def test_inventory_filter_returns_partial_with_additional_owners_hidden(owner_client, owner, django_user_model, priced):
    outsider = django_user_model.objects.create_user("outsider")
    Item.objects.create(owner=outsider, title="Zildjian confidential")
    body = owner_client.get(reverse("dashboard"), {"q": "cymbals"}, HTTP_HX_REQUEST="true").content
    assert b"Zildjian A Custom" in body and b"confidential" not in body and b"<!doctype" not in body
    assert priced.price_snapshots.get() == PriceSnapshot.objects.get()
