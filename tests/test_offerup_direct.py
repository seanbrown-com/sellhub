import json

import httpx
import pytest
from django.urls import reverse
from django.utils import timezone

from resale.models import (
    BrowserPermissionAttestation, BrowserWorkflowAccount, Listing, ListingState, Message, Operation,
    OperationKind, OperationState, Sale, Thread,
)
from resale.operations import mark_sold
from resale.providers.base import ProviderError
from resale.providers.offerup import OfferUp, OfferUpAuthError
from resale.tasks import run_operation
from resale.workflow_sessions import save_session
from tests.test_workflow import priced, reviewed


SELLER = "https://offerup.com/p/123"
LISTING = "0243d320-9a18-4cc4-ba7a-77bf80b5bb29"
URL = "https://offerup.com/item/detail/" + LISTING
STORAGE = {"cookies": [
    {"name": "offerup_fixture", "value": "private-fixture", "domain": ".offerup.com", "path": "/"},
    {"name": "unrelated_fixture", "value": "never-forward", "domain": "example.test", "path": "/"},
]}


class ProviderFixture:
    def __init__(self):
        self.seller = 123
        self.listing_owner = 123
        self.state = "LISTED"
        self.is_archived = False
        self.lose_write_response = False
        self.calls = []

    def client(self):
        return OfferUp(STORAGE, SELLER, transport=httpx.MockTransport(self.respond))

    def respond(self, request):
        assert str(request.url) == "https://offerup.com/api/graphql"
        assert request.headers["cookie"] == "offerup_fixture=private-fixture"
        sent = json.loads(request.content)
        operation, variables = sent["operationName"], sent["variables"]
        self.calls.append(operation)
        assert request.headers["x-ou-operation-name"] == operation
        if operation == "GetUser":
            assert "Token" not in sent["query"]
            data = {"me": {"id": self.seller}}
        elif operation == "GetListingDetailByListingId":
            assert variables == {"listingId": LISTING}
            data = {"listing": {"id": 42, "listingId": LISTING, "state": self.state, "owner": {"id": self.listing_owner}}}
        elif operation == "GetMySellingListings":
            active = [] if self.is_archived else [{"id": 42, "title": "Fixture item", "state": self.state}]
            data = {"getMySellingItems": {"listings": active, "nextPageCursor": ""}}
        elif operation == "GetMyArchivedListings":
            items = [{"id": 42, "title": "Fixture item", "state": self.state}] if self.is_archived else []
            data = {"archivedItems": {"items": items, "total": len(items), "pageCurrent": variables["page"]}}
        elif operation == "MarkListingAsSold":
            assert variables == {"id": 42}
            self.state = "SOLD"
            if self.lose_write_response:
                raise httpx.ReadTimeout("fixture response lost", request=request)
            data = {"markSold": {"id": 42, "state": self.state}}
        elif operation == "ArchiveListing":
            assert variables == {"id": 42}
            self.is_archived = True
            data = {"archiveItem": True}
        elif operation == "GetChats":
            data = {"getChats": {"chats": [{"__typename": "Alert", "title": "Fixture buyer", "objectId": "discussion-1"}]}}
        else:
            assert operation == "GetChatDiscussion" and variables == {"input": {"discussionId": "discussion-1"}}
            data = {"chatDiscussion": {"discussion": {"id": "discussion-1", "listingId": LISTING, "sellerId": 123, "buyerId": 899,
                                                       "messages": [{"id": 27, "text": "Is it available?", "sendDateString": "2026-12-03T01:02:00Z"}]}}}
        return httpx.Response(200, json={"data": data})


def test_direct_api_scopes_cookies_identity_and_listing():
    remote = ProviderFixture()
    with remote.client() as client:
        assert client.inventory()["listings"][0]["id"] == 42
        assert client.listing(LISTING).numeric_id == 42
        assert client.inbox()[0]["listing_id"] == LISTING
        remote.listing_owner = 456
        with pytest.raises(ProviderError, match="did not match"):
            client.listing(LISTING)
    remote.seller = 456
    remote.calls.clear()
    with pytest.raises(OfferUpAuthError, match="does not match"):
        with remote.client():
            pytest.fail("another seller must never enter the direct client")
    assert remote.calls == ["GetUser"]


@pytest.fixture
def direct_setup(settings, owner, priced, monkeypatch):
    settings.SECRET_KEY = "private-offerup-direct-fixture-key"
    settings.OFFERUP_VIEWER_ENABLED = True
    settings.BROWSER_VIEWER_URL = "http://viewer.invalid/"
    settings.BROWSER_VIEWER_KEY = "private-offerup-direct-fixture-viewer-key"
    account = BrowserWorkflowAccount.objects.create(owner=owner, label="OfferUp direct", marketplace="offerup", offerup_profile=SELLER)
    save_session(account, STORAGE, remote_identity=SELLER)
    listing = Listing.objects.create(item=priced, channel="offerup", browser_account=account, remote_id=LISTING,
                                     url=URL, state=ListingState.ACTIVE, observed_state=ListingState.ACTIVE, price=priced.ask)
    remote = ProviderFixture()
    monkeypatch.setattr("resale.workflow_offerup_direct.OfferUp", lambda *_: remote.client())
    monkeypatch.setattr("resale.workflow_offerup_listing.notify_worker", lambda: None)
    monkeypatch.setattr("resale.workflow_inbox_views.notify_worker", lambda: None)
    monkeypatch.setattr("resale.tasks.notify_worker", lambda: None)
    return account, listing, remote


def grant(account, action):
    BrowserPermissionAttestation.objects.create(account=account, action=action, granted=True, recorded_by=account.owner)


@pytest.mark.django_db
def test_direct_inventory_and_inbox_use_verified_account(owner_client, direct_setup):
    account, listing, remote = direct_setup
    owner_client.force_login(account.owner)
    inventory = reverse("offerup_seller_inventory", args=[account.pk])
    assert owner_client.post(inventory).status_code == 302 and not remote.calls and not Operation.objects.exists()
    grant(account, "inventory")
    owner_client.post(inventory)
    op = account.operation_set.get(kind=OperationKind.OWNED_INVENTORY)
    run_operation(str(op.pk))
    op.refresh_from_db()
    assert op.state == OperationState.VERIFIED and op.payload["result"]["listings"][0]["title"] == "Fixture item"
    assert b"Fixture item" in owner_client.get(inventory).content

    grant(account, "inbox")
    url = reverse("offerup_inbox", args=[account.pk])
    owner_client.post(url, {"action": "direct"})
    assert account.inbox_config.mapping == {"method": "direct"}
    op = account.operation_set.get(kind=OperationKind.BROWSER_INBOX)
    run_operation(str(op.pk))
    op.refresh_from_db()
    assert op.state == OperationState.VERIFIED
    assert Thread.objects.get().listing == listing and Message.objects.get().body == "Is it available?"


@pytest.mark.django_db
def test_direct_mark_sold_recovers_with_readback_only_then_archives(owner_client, direct_setup):
    account, listing, remote = direct_setup
    owner_client.force_login(account.owner)
    grant(account, "mark_sold")
    grant(account, "archive")
    url = reverse("offerup_listing", args=[listing.pk])
    owner_client.post(url, {"action": "mark_sold"})
    assert not Operation.objects.exists()
    owner_client.post(url, {"action": "mark_sold", "confirm_change": "yes"})
    op = account.operation_set.get(kind=OperationKind.OFFERUP_ACTION)
    remote.lose_write_response = True
    run_operation(str(op.pk))
    op.refresh_from_db()
    assert op.state == OperationState.PENDING and op.write_checkpoint == "offerup_action_requested"
    assert not Sale.objects.exists()
    Operation.objects.filter(pk=op.pk).update(next_at=timezone.now())
    run_operation(str(op.pk))
    op.refresh_from_db()
    listing.refresh_from_db()
    assert op.state == OperationState.VERIFIED and listing.state == ListingState.SOLD
    assert remote.calls.count("MarkListingAsSold") == 1 and Sale.objects.filter(item=listing.item).exists()

    owner_client.post(url, {"action": "archive", "confirm_change": "yes"})
    archive = account.operation_set.get(kind=OperationKind.OFFERUP_ACTION, payload__action="archive")
    run_operation(str(archive.pk))
    archive.refresh_from_db()
    listing.refresh_from_db()
    assert archive.state == OperationState.VERIFIED and remote.is_archived
    assert listing.state == ListingState.SOLD and listing.observed_state == ListingState.ENDED


@pytest.mark.django_db
def test_sale_cleanup_archives_without_reporting_an_offerup_sale(direct_setup):
    account, listing, remote = direct_setup
    grant(account, "archive")
    mark_sold(listing.item, channel="ebay")
    op = listing.operations.get(kind=OperationKind.END)
    assert op.state == OperationState.QUEUED and op.payload["action"] == "archive"
    run_operation(str(op.pk))
    op.refresh_from_db()
    listing.refresh_from_db()
    assert op.state == OperationState.VERIFIED and listing.state == ListingState.ENDED
    assert "MarkListingAsSold" not in remote.calls and Sale.objects.get().channel == "ebay"


@pytest.mark.django_db
def test_explicit_archive_reconciles_an_uncertain_sale_cleanup(owner_client, direct_setup):
    account, listing, remote = direct_setup
    owner_client.force_login(account.owner)
    grant(account, "archive")
    mark_sold(listing.item, channel="ebay")
    cleanup = listing.operations.get(kind=OperationKind.END)
    cleanup.state = OperationState.MANUAL
    cleanup.write_checkpoint = "offerup_action_requested"
    cleanup.payload = {**cleanup.payload, "numeric_id": 42}
    cleanup.save(update_fields=["state", "write_checkpoint", "payload"])

    owner_client.post(reverse("offerup_listing", args=[listing.pk]), {"action": "archive", "confirm_change": "yes"})
    retry = listing.operations.get(kind=OperationKind.OFFERUP_ACTION)
    run_operation(str(retry.pk))
    retry.refresh_from_db()
    assert retry.state == OperationState.PENDING and "ArchiveListing" not in remote.calls

    remote.is_archived = True
    Operation.objects.filter(pk=retry.pk).update(next_at=timezone.now())
    run_operation(str(retry.pk))
    retry.refresh_from_db()
    cleanup.refresh_from_db()
    assert retry.state == cleanup.state == OperationState.VERIFIED and "ArchiveListing" not in remote.calls
