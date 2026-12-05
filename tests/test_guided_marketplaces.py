from io import BytesIO
import zipfile

import pytest
from django.test import Client
from django.urls import reverse

from resale.channels import GUIDED
from resale.models import Channel, ItemStatus, ListingState, OperationKind, OperationState
from tests.test_workflow import confirm, priced, reviewed


PUBLIC_URLS = {
    Channel.VINTED: "https://www.vinted.com/items/987654321-item-title",
    Channel.MERCARI: "https://www.mercari.com/us/item/m987654321/",
    Channel.POSHMARK: "https://poshmark.com/listing/Item-name-1234567890abcdef12345678",
    Channel.DEPOP: "https://www.depop.com/products/testseller-item-name/",
}
pytestmark = pytest.mark.django_db


def start_handoff(client, item, channels):
    selection = reverse("preview_selected", args=[item.pk])
    review = reverse("listing_review", args=[item.pk])
    publish = reverse("publish_review", args=[item.pk])
    assert client.post(selection, {"marketplace": channels}).url == review
    page = client.get(review)
    assert page.status_code == 200 and b"Start manual posting" in page.content
    assert client.post(publish).url == reverse("detail", args=[item.pk]) + "#channels"


def save_listing(client, item, listing, **values):
    endpoint = reverse("listing_action", args=[item.pk, listing.pk])
    return client.post(endpoint, {"action": "guided_post", "outcome": "live", "confirm": "yes",
                                  "url": PUBLIC_URLS[listing.channel], **values})


@pytest.mark.parametrize("channel", GUIDED)
def test_guided_channels_prepare_then_wait_for_owner_evidence(owner_client, priced, channel, jpeg, django_user_model):
    owner_client.post(reverse("photos", args=[priced.pk]), {"photos": jpeg("purple")})
    priced.refresh_from_db()
    confirm(owner_client, priced)
    priced.refresh_from_db()
    owner_client.post(reverse("price", args=[priced.pk]), {
        "ask": "150", "floor": "100", "revision": priced.revision, "strategy": "manual",
    })
    approved = list(priced.photos.order_by("position", "pk"))
    start_handoff(owner_client, priced, [channel])
    listing = priced.listings.get(channel=channel)
    job = listing.operations.get(kind=OperationKind.PUBLISH)
    assert listing.state == ListingState.PENDING and not listing.remote_id
    assert job.state == OperationState.MANUAL and job.next_at is None
    progress = reverse("progress", args=[priced.pk])
    assert b"Manual posting" in owner_client.get(progress).content
    assert b'aria-label="Active marketplaces"' not in owner_client.get(reverse("dashboard")).content

    asset_url = reverse("assets", args=[priced.pk, listing.draft_id])
    with zipfile.ZipFile(BytesIO(b"".join(owner_client.get(asset_url).streaming_content))) as package:
        assert package.namelist() == ["listing.txt", "photo-01.jpg", "photo-02.jpg"]
        assert b"Brand: Zildjian" in package.read("listing.txt")
        for offset, photo in enumerate(approved, 1):
            with photo.image.open("rb") as expected:
                assert package.read(f"photo-{offset:02}.jpg") == expected.read()

    other = Client()
    other.force_login(django_user_model.objects.create_user("other-seller"))
    assert other.get(asset_url).status_code == 404
    assert save_listing(other, priced, listing).status_code == 404
    save_listing(owner_client, priced, listing, url="https://example.com/listing/123")
    save_listing(owner_client, priced, listing, confirm="")
    listing.refresh_from_db()
    assert not listing.remote_id and listing.state == ListingState.PENDING
    owner_client.post(reverse("preview_selected", args=[priced.pk]), {"marketplace": [channel]})
    assert priced.listings.filter(channel=channel).count() == 1
    save_listing(owner_client, priced, listing, url=PUBLIC_URLS[channel] + "?tracking=removed")
    save_listing(owner_client, priced, listing)
    listing.refresh_from_db()
    job.refresh_from_db()
    assert listing.url == PUBLIC_URLS[channel] and listing.state == ListingState.ACTIVE
    assert listing.verification_source == "owner" and job.state == OperationState.VERIFIED
    assert b'aria-label="Active marketplaces"' in owner_client.get(reverse("dashboard")).content


def test_late_confirmation_after_sale_keeps_manual_cleanup_open(owner_client, priced):
    start_handoff(owner_client, priced, [Channel.MERCARI, Channel.DEPOP])
    mercari = priced.listings.get(channel=Channel.MERCARI)
    depop = priced.listings.get(channel=Channel.DEPOP)
    save_listing(owner_client, priced, mercari)
    report = reverse("listing_action", args=[priced.pk, mercari.pk])
    owner_client.post(report, {"action": "guided_status", "outcome": "unknown", "confirm": "yes"})
    mercari.refresh_from_db()
    assert mercari.state == ListingState.ACTIVE and mercari.last_error
    assert not priced.sales.exists()
    owner_client.post(report, {"action": "guided_status", "outcome": "sold", "confirm": "yes"})
    priced.refresh_from_db()
    mercari.refresh_from_db()
    depop.refresh_from_db()
    assert mercari.state == ListingState.SOLD and priced.status == ItemStatus.SOLD_PENDING
    sale = priced.sales.get()
    assert sale.channel == Channel.MERCARI and sale.evidence["listing"] == mercari.pk
    assert depop.state == ListingState.MANUAL and not depop.remote_id
    assert depop.operations.get(kind=OperationKind.END).state == OperationState.MANUAL
    assert b"The item is no longer available" in owner_client.get(reverse("progress", args=[priced.pk])).content

    endpoint = reverse("listing_action", args=[priced.pk, depop.pk])
    owner_client.post(endpoint, {"action": "confirm", "confirm": "yes"})
    depop.refresh_from_db()
    assert depop.state == ListingState.MANUAL
    save_listing(owner_client, priced, depop, url="https://www.depop.com/products/create/")
    depop.refresh_from_db()
    assert not depop.remote_id
    save_listing(owner_client, priced, depop)
    depop.refresh_from_db()
    assert depop.state == ListingState.MANUAL and depop.observed_state == ListingState.ACTIVE
    assert depop.url == PUBLIC_URLS[Channel.DEPOP]
    owner_client.post(endpoint, {"action": "guided_status", "outcome": "ended", "confirm": "yes"})
    priced.refresh_from_db()
    depop.refresh_from_db()
    assert depop.state == ListingState.ENDED and depop.verification_source == "owner"
    assert priced.status == ItemStatus.SOLD_CLOSED


def test_cleared_post_can_be_reprepared_with_its_reviewed_copy(owner_client, priced):
    endpoint = reverse("edit_listing_preview", args=[priced.pk, Channel.VINTED])
    owner_client.post(endpoint, {
        "vinted-title": "Reviewed title", "vinted-body": "Seller verified details", "vinted-price": "150.00",
        "vinted-shipping": "Shipping", "vinted-color": "Silver",
    })
    assert priced.drafts.get(channel=Channel.VINTED).snapshot["color"] == "Silver"
    start_handoff(owner_client, priced, [Channel.VINTED])
    listing = priced.listings.get()
    assert listing.draft.snapshot["color"] == "Silver"
    save_listing(owner_client, priced, listing, outcome="clear")
    listing.refresh_from_db()
    assert listing.state == ListingState.CANCELED
    assert listing.operations.get().state == OperationState.CANCELED
    start_handoff(owner_client, priced, [Channel.VINTED])
    new = priced.listings.get(state=ListingState.PENDING)
    assert new.draft.snapshot["title"] == "Reviewed title" and new.draft.snapshot["color"] == "Silver"
    assert new.pk != listing.pk
