import json

import httpx
import pytest
from cryptography.fernet import Fernet
from django.urls import reverse
from django.utils import timezone

from resale.credentials import connect
from resale.models import BrowserWorkflowAccount, Listing, ListingDraft, ListingState, Operation, OperationKind, OperationState
from resale.providers.base import ProviderError
from resale.providers.facebook import Facebook, ITEM_URL, SELLING
from resale.tasks import run_operation
from tests.test_workflow import priced, reviewed


ANCHOR, NEW, SELLER = "123456789", "987654321", "555555555"


class OpenTabsFixture:
    def __init__(self):
        self.calls = []
        self.seller = SELLER
        self.created = False
        self.deleted = False
        self.ambiguous = False
        self.create_timeout = False
        self.delete_timeout = False
        self.selling_status = "Under review"

    def handler(self, request):
        assert request.headers["authorization"] == "Bearer " + "a" * 64
        name = request.url.path.split("/")[2]
        args = json.loads(request.content)["arguments"]
        self.calls.append((name, args))
        if name == "plugin_list_tabs":
            assert args == {"plugin": "facebook-marketplace"}
            tab = {"tabId": 7, "url": SELLING, "ready": True}
            result = [{"tabs": [tab, {**tab, "tabId": 8}] if self.ambiguous else [tab]}]
        elif name == "browser_get_tab_content":
            assert args["tabId"] == 7 and f"/marketplace/item/{NEW}/" in args["selector"]
            result = {"url": SELLING, "content": f"Approved item\n$150\n{self.selling_status}"}
        else:
            assert args["tabId"] == 7
            assert name.startswith("facebook-marketplace__")
            if name.endswith("__my_listings"):
                ids = [ANCHOR, NEW] if self.created and not self.deleted else [ANCHOR]
                result = {"listings": [self.row(remote_id) for remote_id in ids]}
            elif name.endswith("__get_listing"):
                result = {"listing": self.row(args["listing_id"])}
            elif name.endswith("__list_categories"):
                result = {"categories": [{"id": "135790", "name": "Electronics",
                                          "subcategories": [{"id": "246810", "name": "Computer Parts"}]}],
                          "virtual_categories": []}
            elif name.endswith("__create_listing"):
                assert args["category_id"] == "246810"
                assert args["delivery_types"] == ["IN_PERSON"]
                assert args["photos"][0]["filename"] == "photo-01.jpg"
                self.created = True
                if self.create_timeout:
                    raise httpx.ReadTimeout("test lost response", request=request)
                result = {"listing": self.row(NEW)}
            elif name.endswith("__delete_listing"):
                assert args["listing_id"] == NEW
                self.deleted = True
                if self.delete_timeout:
                    raise httpx.ReadTimeout("test lost response", request=request)
                result = {"deleted_id": NEW, "remaining_count": 1}
            else:
                pytest.fail(f"Unexpected tool {name}")
        return httpx.Response(200, json={"content": [{"type": "text", "text": json.dumps(result)}]})

    def row(self, remote_id):
        return {"id": remote_id, "seller_id": self.seller, "seller_name": "Test seller", "title": "Approved item",
                "is_sold": False, "price": "$150", "price_amount": "150", "location": "Auburn, WA", "category_id": "246810"}


@pytest.fixture
def bridge(settings, monkeypatch):
    settings.FACEBOOK_OPENTABS_URL = "https://private-opentabs.example.test"
    settings.FACEBOOK_OPENTABS_TOKEN = "a" * 64
    settings.FACEBOOK_OPENTABS_OWNER = "owner"
    fixture = OpenTabsFixture()
    monkeypatch.setattr("resale.workflow_facebook.Facebook", lambda: Facebook(httpx.MockTransport(fixture.handler)))
    monkeypatch.setattr("resale.tasks.notify_worker", lambda: None)
    return fixture


def test_opentabs_refuses_ambiguous_tabs_and_wrong_facebook_seller(bridge):
    with Facebook(httpx.MockTransport(bridge.handler)) as client:
        bridge.ambiguous = True
        with pytest.raises(ProviderError, match="one ready"):
            client.inventory()
        bridge.ambiguous = False
        with pytest.raises(ProviderError, match="differs from the linked seller"):
            client.owned("7777777")


@pytest.fixture
def linked_seller(owner_client, owner, bridge):
    account = BrowserWorkflowAccount.objects.create(owner=owner, marketplace="facebook", label="My seller")
    endpoint = reverse("facebook_inventory", args=[account.pk])
    assert b"Record inventory read permission" in owner_client.get(endpoint).content
    owner_client.post(endpoint)
    assert not account.operation_set.exists()
    for action in ("inventory", "publish", "end"):
        owner_client.post(reverse("save_facebook_permission", args=[account.pk]), {"action": action, "confirm": "on"})
    owner_client.post(endpoint)
    job = account.operation_set.get(kind=OperationKind.OWNED_INVENTORY)
    run_operation.run(str(job.pk))
    job.refresh_from_db()
    account.refresh_from_db()
    assert job.state == OperationState.VERIFIED and account.facebook_seller_id == SELLER
    assert b"Test seller" in owner_client.get(endpoint).content
    return account


def queue_publication(owner_client, item, account):
    owner_client.post(reverse("generate", args=[item.pk]))
    draft = ListingDraft.objects.get(item=item, channel="facebook")
    owner_client.post(reverse("edit_draft", args=[item.pk, draft.pk]), {
        "facebook-title": "Approved item", "facebook-body": "Approved description", "facebook-price": "150",
        "facebook-category": "246810", "facebook-shipping": "Local pickup",
    })
    owner_client.post(reverse("publish", args=[item.pk]), {"draft": draft.pk})
    endpoint = reverse("facebook_draft", args=[draft.pk])
    params = {"account": account.pk, "condition": "USED_GOOD", "location": "Auburn, WA", "confirm": "on"}
    assert owner_client.post(endpoint, params).status_code == 302
    owner_client.post(endpoint, params)
    return Operation.objects.get(item=item, kind=OperationKind.PUBLISH)


@pytest.mark.django_db
def test_facebook_runs_from_settings_and_selected_listing_review(owner_client, priced, linked_seller, bridge):
    inventory = reverse("facebook_inventory", args=[linked_seller.pk])
    setup = reverse("browser_listing_setup", args=[linked_seller.pk])
    settings_page = owner_client.get(reverse("connections")).content
    assert inventory.encode() in settings_page and setup.encode() in settings_page
    owner_client.post(inventory, {"action": "categories"})
    catalog = linked_seller.operation_set.get(key__startswith="facebook-catalog:")
    run_operation.run(str(catalog.pk))
    assert b"Electronics / Computer Parts" in owner_client.get(inventory).content
    defaults = {"category": "246810", "condition_code": "USED_GOOD", "location": "Auburn, WA"}
    assert owner_client.post(setup, defaults).url == setup
    item_args = [priced.pk]
    assert b"Select Facebook Marketplace" in owner_client.get(reverse("detail", args=item_args)).content
    editor = reverse("edit_listing_preview", args=[priced.pk, "facebook"])
    edit = {"title": "Approved item", "body": "Approved description", "price": "150", **defaults}
    owner_client.post(editor, {f"facebook-{name}": value for name, value in edit.items()})
    review = reverse("listing_review", args=item_args)
    assert owner_client.post(reverse("preview_selected", args=item_args), {"marketplace": "facebook"}).url == review
    popup = owner_client.get(review).content
    assert b"Auburn, WA" in popup and b"confirm_facebook" in popup and b"listing-review/facebook/image/" not in popup
    publish = reverse("publish_review", args=item_args)
    assert owner_client.post(publish).url == review
    assert not Listing.objects.filter(item=priced).exists()
    assert owner_client.post(publish, {"confirm_facebook": "yes"}).url == reverse("dashboard")
    job = Operation.objects.get(item=priced, kind=OperationKind.PUBLISH)
    assert job.payload == {"seller_id": SELLER, "condition": "USED_GOOD", "location": "Auburn, WA"}
    assert not bridge.created
    run_operation.run(str(job.pk))
    listing = Listing.objects.get(item=priced, channel="facebook")
    assert listing.state == ListingState.PENDING
    assert b'aria-label="Active marketplaces"' not in owner_client.get(reverse("dashboard")).content
    assert b"Verification of Facebook Marketplace post in progress" in owner_client.get(
        reverse("progress", args=item_args),
    ).content
    bridge.selling_status = "Active"
    Operation.objects.filter(pk=job.pk).update(next_at=timezone.now())
    run_operation.run(str(job.pk))
    listing.refresh_from_db()
    assert listing.state == ListingState.ACTIVE and listing.verification_source == "marketplace"
    assert sum(name.endswith("__create_listing") for name, _ in bridge.calls) == 1
    assert b'aria-label="Active marketplaces"' in owner_client.get(reverse("dashboard")).content


@pytest.mark.django_db
def test_mixed_selection_reviews_only_the_browser_listing(owner_client, priced, linked_seller, settings):
    settings.MARKETPLACE_KEYS = [Fernet.generate_key().decode()]
    connect(priced.owner, "reverb", "sandbox", "123", {"access_token": "test-token"}, [], {"shop_slug": "test-music"})
    defaults = {"category": "246810", "condition_code": "USED_GOOD", "location": "Auburn, WA"}
    owner_client.post(reverse("browser_listing_setup", args=[linked_seller.pk]), defaults)
    owner_client.post(reverse("edit_listing_preview", args=[priced.pk, "reverb"]), {
        "reverb-title": "Reverb-specific copy", "reverb-body": "Approved description", "reverb-price": "155",
        "reverb-category": "1234", "reverb-condition_code": "used-good", "reverb-shipping_profile": "1",
    })
    item_args = [priced.pk]
    review = reverse("listing_review", args=item_args)
    selection = {"marketplace": ["facebook", "reverb", "depop"], "intent": "preview"}
    assert owner_client.post(reverse("preview_selected", args=item_args), selection).url == review
    popup = owner_client.get(review).content
    assert b"Auburn, WA" in popup
    assert b"Publish also queues Reverb" in popup and b"Reverb-specific copy" not in popup
    assert b"Publish also starts manual posting for Depop" in popup
    publish = reverse("publish_review", args=item_args)
    assert owner_client.post(publish).url == review
    assert not priced.operations.filter(kind=OperationKind.PUBLISH).exists()
    assert owner_client.post(publish, {"confirm_facebook": "yes"}).url == reverse("detail", args=item_args) + "#channels"
    assert priced.operations.filter(kind=OperationKind.PUBLISH, browser_account=linked_seller).exists()
    assert priced.operations.get(kind=OperationKind.PUBLISH, listing__channel="reverb").state == OperationState.QUEUED
    assert priced.operations.get(kind=OperationKind.PUBLISH, listing__channel="depop").state == OperationState.MANUAL


@pytest.mark.django_db
@pytest.mark.parametrize("lose_delete_receipt", [False, True])
def test_opentabs_publish_confirmation_and_delete_are_exact(owner_client, priced, linked_seller, bridge, lose_delete_receipt):
    job = queue_publication(owner_client, priced, linked_seller)
    run_operation.run(str(job.pk))
    Operation.objects.filter(pk=job.pk).update(next_at=timezone.now(), attempts=5)
    run_operation.run(str(job.pk))
    job.refresh_from_db()
    listing = Listing.objects.get(item=priced, channel="facebook")
    assert job.state == OperationState.MANUAL
    assert listing.remote_id == NEW and listing.state == ListingState.PENDING and not listing.verification_source
    url = reverse("facebook_listing", args=[listing.pk])
    owner_client.post(url, {"account": linked_seller.pk, "url": ITEM_URL.format(NEW), "confirm": "on", "action": "confirm"})
    listing.refresh_from_db()
    assert listing.state == ListingState.ACTIVE and listing.verification_source == "owner"

    owner_client.post(url, {"action": "delete"})
    assert not Operation.objects.filter(listing=listing, kind=OperationKind.END).exists()
    bridge.delete_timeout = lose_delete_receipt
    owner_client.post(url, {"action": "delete", "confirm_delete": "yes"})
    end = Operation.objects.get(listing=listing, kind=OperationKind.END)
    run_operation.run(str(end.pk))
    if lose_delete_receipt:
        Operation.objects.filter(pk=end.pk).update(next_at=timezone.now())
        run_operation.run(str(end.pk))
        listing.refresh_from_db()
        assert listing.state == ListingState.MANUAL and listing.verification_source == "owner"
    else:
        listing.refresh_from_db()
        assert listing.state == ListingState.ENDED and listing.verification_source == "marketplace"
    assert sum(name.endswith("__delete_listing") for name, _ in bridge.calls) == 1


@pytest.mark.django_db
def test_opentabs_never_replays_uncertain_publication(owner_client, priced, linked_seller, bridge):
    job = queue_publication(owner_client, priced, linked_seller)
    bridge.create_timeout = True
    run_operation.run(str(job.pk))
    Operation.objects.filter(pk=job.pk).update(next_at=timezone.now())
    run_operation.run(str(job.pk))
    job.refresh_from_db()
    assert job.state == OperationState.MANUAL
    assert not job.listing.remote_id and job.listing.state == ListingState.PENDING
    assert sum(name.endswith("__create_listing") for name, _ in bridge.calls) == 1
