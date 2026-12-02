from decimal import Decimal

import pytest
from django.urls import reverse

from resale.models import BrowserPermissionAttestation, BrowserWorkflowAccount, Listing, OperationKind, OperationState
from resale.workflow_sessions import save_session
from tests.test_offerup_publication import ITEM_URL, PROFILE
from tests.test_workflow import priced, reviewed


@pytest.mark.django_db
def test_offerup_edits_and_mark_sold_require_exact_readback(owner_client, owner, priced, settings, monkeypatch):
    settings.SECRET_KEY = "private-offerup-lifecycle-test-secret-for-encrypted-sessions"
    settings.BROWSER_VIEWER_URL = "http://private-viewer.invalid"
    settings.BROWSER_VIEWER_KEY = "viewer-secret-used-for-unit-tests-only"
    settings.OFFERUP_VIEWER_ENABLED = True
    owner_client.force_login(owner)
    account = BrowserWorkflowAccount.objects.create(owner=owner, marketplace="offerup", label="Seller")
    save_session(account, {"cookies": [], "origins": []}, remote_identity=PROFILE)
    session = owner_client.session
    session["browser_viewer"] = {"account": account.pk, "id": "private-viewer", "profile": PROFILE}
    session.save()
    listing = Listing.objects.create(item=priced, channel="offerup", browser_account=account,
                                     state="active", remote_id=ITEM_URL.split("/")[-1], url=ITEM_URL, price=95)
    page = reverse("offerup_listing", args=[listing.pk])
    form = {"seller_label": "Seller", "status_label": "Status", "price_label": "Price"}
    result = {"remote_id": listing.remote_id, "state": "active", "price": str(priced.ask)}
    calls = []

    def readback(key, action, data):
        calls.append((key, action, data))
        return result

    monkeypatch.setattr("resale.workflow_offerup_listing.viewer_request", readback)
    owner_client.post(page, {**form, "action": "update"})
    assert calls == []
    permit = reverse("save_offerup_permission", args=[account.pk])
    assert owner_client.post(permit, {"action": "update", "confirm": "on"}).status_code == 302
    result["price"] = "1"
    owner_client.post(page, {**form, "action": "update"})
    listing.refresh_from_db()
    assert listing.price == Decimal("95")
    result["price"] = str(priced.ask)
    response = owner_client.post(page, {**form, "action": "update"})
    assert response.url == reverse("detail", args=[priced.pk])
    listing.refresh_from_db()
    assert listing.price == priced.ask

    sold = owner_client.post(reverse("mark_sold", args=[priced.pk]), {})
    assert b"Verify in OfferUp browser" in owner_client.get(sold.url).content
    ending = listing.operations.get(kind=OperationKind.END)
    assert ending.state == OperationState.MANUAL
    BrowserPermissionAttestation.objects.create(account=account, action="end", granted=True, recorded_by=owner)
    owner_client.post(page, {**form, "action": "end"})
    ending.refresh_from_db()
    assert ending.state == OperationState.MANUAL
    result.update(remote_id="different-id", state="sold")
    owner_client.post(page, {**form, "action": "end"})
    ending.refresh_from_db()
    assert ending.state == OperationState.MANUAL
    result.update(remote_id=listing.remote_id)
    owner_client.post(page, {**form, "action": "end"})
    ending.refresh_from_db()
    listing.refresh_from_db()
    priced.refresh_from_db()
    assert ending.state == OperationState.VERIFIED and listing.state == "sold"
    assert listing.verification_source == "marketplace" and priced.status == "sold_closed"
