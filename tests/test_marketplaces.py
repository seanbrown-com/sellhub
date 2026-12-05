from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from cryptography.fernet import Fernet
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from resale.channels import publish_environment
from resale.credentials import access_token, connect
from resale.drafts import DraftForm
from resale.inbox import rows, save_inbox
from resale.marketplace_config import application_credentials, save_application, select_environment
from resale.models import (
    Channel, Connection, Item, Listing, ListingDraft, ListingState, MarketplaceOAuthConfig,
    Operation, OperationKind, OperationState, Sale,
)
from resale.openai_config import configuration_for as openai_configuration_for
from resale.operations import approve_publish, mark_sold
from resale.pricing import collect, profile_for
from resale.providers.base import ProviderError
from resale.tasks import run_operation
from tests.test_workflow import priced, reviewed


pytestmark = pytest.mark.django_db


@pytest.fixture
def encryption(settings):
    settings.MARKETPLACE_KEYS = [Fernet.generate_key().decode()]


def direct_connection(item, channel):
    if channel in {Channel.EBAY, Channel.ETSY}:
        environment = "sandbox" if channel == Channel.EBAY else "production"
        save_application(item.owner_id, channel, environment, client_id="app-key", client_secret="app-secret")
    defaults = {"shop_slug": "test-music"} if channel == Channel.REVERB else {}
    return connect(item.owner, channel, "sandbox" if channel != Channel.ETSY else "production",
                   "123", {"access_token": "provider-secret"}, [], defaults)


def setup_direct(item, channel, encryption, **snapshot):
    direct_connection(item, channel)
    draft = ListingDraft.objects.create(item=item, channel=channel, revision=item.revision, snapshot={
        "title": "Cymbal", "body": "Condition confirmed by owner", "price": "150.00", "reviewed": True,
        "category": "12345", "condition_code": "USED_VERY_GOOD", "aspects": {"Brand": ["Zildjian"]},
        "location": "warehouse", "fulfillment": "111", "payment": "222", "return_policy": "333", "shipping_profile": "1",
        **snapshot,
    })
    approve_publish(item, {draft.pk})
    return item.listings.get(channel=channel), item.operations.get(kind=OperationKind.PUBLISH, listing__channel=channel)


def mocked_http(monkeypatch, handler):
    transport = httpx.MockTransport(handler)

    def send(method, url, **kwargs):
        with httpx.Client(transport=transport) as client:
            return client.request(method, url, **kwargs)

    monkeypatch.setattr("resale.providers.base.httpx.request", send)


def response(payload=None, status=200):
    return httpx.Response(status, json=payload) if payload is not None else httpx.Response(status)


def run(op, *, due=False):
    if due:
        Operation.objects.filter(pk=op.pk).update(next_at=timezone.now())
    run_operation.apply(args=[str(op.pk)], throw=True)
    op.refresh_from_db()


def test_protected_token_storage_and_key_rotation(owner, encryption, settings):
    row = connect(owner, Channel.EBAY, "sandbox", "seller-1", {"access_token": "provider-secret"}, [])
    assert "provider-secret" not in row.encrypted_credentials
    settings.MARKETPLACE_KEYS = [Fernet.generate_key().decode(), *settings.MARKETPLACE_KEYS]
    assert access_token(row) == "provider-secret"
    row.encrypted_credentials += "A" if "=" not in row.encrypted_credentials else ""
    row.encrypted_credentials = row.encrypted_credentials[:-12]
    row.save()
    with pytest.raises(ProviderError, match="encrypted credentials"):
        access_token(row)


def test_app_credentials_are_encrypted_and_scoped_to_owner(owner, django_user_model, encryption, settings):
    settings.EBAY_CLIENT_ID = "legacy-app-id"
    settings.EBAY_CLIENT_SECRET = "legacy-app-secret"
    settings.EBAY_RUNAME = "legacy-runame"
    url = reverse("save_ebay_settings")
    data = {
        "environment": "sandbox", "credentials_environment": "sandbox",
        "client_id": "sandbox-app", "client_secret": "sandbox-secret", "runame": "sandbox-runame",
    }
    assert Client().post(url, data).status_code == 302
    browser = Client(enforce_csrf_checks=True)
    browser.force_login(owner)
    assert browser.post(url, data).status_code == 403
    page = browser.get(reverse("connections"))
    assert b"legacy-app-id" not in page.content and b"Connect eBay" not in page.content
    data["csrfmiddlewaretoken"] = browser.cookies["csrftoken"].value
    page = browser.post(url, data, follow=True)
    assert b"Connect eBay" in page.content and b"sandbox-secret" not in page.content
    config = MarketplaceOAuthConfig.objects.get(owner=owner)
    assert config.encrypted_client_secret and "sandbox-secret" not in config.encrypted_client_secret
    browser.post(url, {**data, "client_secret": "", "runame": "updated-runame"})
    app = application_credentials(owner.pk, Channel.EBAY, "sandbox")
    assert app.runame == "updated-runame" and app.client_secret == "sandbox-secret"
    browser.post(url, {**data, "client_id": "new-app", "client_secret": ""})
    config.refresh_from_db()
    assert config.client_id == "sandbox-app"
    page = browser.post(url, {**data, "environment": "production"}, follow=True)
    assert b"Choose the environment again to load its credential fields." in page.content
    with pytest.raises(ProviderError, match="Save the eBay US app credentials"):
        application_credentials(owner.pk, Channel.EBAY, "production")
    assert publish_environment(Channel.EBAY, owner.pk) == "sandbox"

    production = {**data, "environment": "production", "credentials_environment": "production",
                  "client_id": "production-app", "runame": "production-runame"}
    page = browser.post(url, {**production, "client_secret": ""}, follow=True)
    assert b"Enter the secret for this app ID." in page.content
    assert publish_environment(Channel.EBAY, owner.pk) == "sandbox"
    page = browser.post(url, {**production, "client_secret": "production-secret"}, follow=True)
    assert b"eBay US settings saved for Production." in page.content
    assert b"production-secret" not in page.content and b"sandbox-secret" not in page.content
    assert publish_environment(Channel.EBAY, owner.pk) == "production"
    assert application_credentials(owner.pk, Channel.EBAY, "sandbox").client_secret == "sandbox-secret"
    assert application_credentials(owner.pk, Channel.EBAY, "production").client_secret == "production-secret"
    other = django_user_model.objects.create_user("other-owner")
    browser.force_login(other)
    page = browser.get(reverse("connections"))
    assert b"sandbox-app" not in page.content and b"production-app" not in page.content


@pytest.mark.parametrize("channel", [Channel.EBAY, Channel.ETSY])
def test_oauth_and_refresh_use_saved_app_credentials(channel, owner_client, owner, encryption, settings, monkeypatch):
    settings.PUBLIC_BASE_URL = "https://resale.example.com"
    app = {"client_id": "app-key", "client_secret": "app-secret", "runame": "app-runame"}
    if channel == Channel.EBAY:
        app_url = reverse("save_ebay_settings")
        data = {**app, "environment": "production", "credentials_environment": "production"}
    else:
        app_url = reverse("save_marketplace_oauth", args=[channel, "production"])
        data = app
    assert owner_client.post(app_url, data).status_code == 302
    start = owner_client.post(reverse("oauth_start", args=[channel]))
    callback = reverse("oauth_callback", args=[channel])
    redirect = urlsplit(start["Location"])
    params = parse_qs(redirect.query)
    expected_redirect = app["runame"] if channel == Channel.EBAY else settings.PUBLIC_BASE_URL + callback
    assert redirect.hostname == ("auth.ebay.com" if channel == Channel.EBAY else "www.etsy.com")
    assert params["client_id"] == ["app-key"] and params["redirect_uri"] == [expected_redirect]
    grants = []

    def handler(req):
        if req.method == "POST":
            fields = parse_qs(req.content.decode())
            grant = fields["grant_type"][0]
            grants.append(grant)
            if channel == Channel.EBAY:
                assert req.url.host == "api.ebay.com"
                assert req.headers["Authorization"] == "Basic YXBwLWtleTphcHAtc2VjcmV0"
            else:
                assert req.url.host == "api.etsy.com" and fields["client_id"] == ["app-key"]
                if grant == "authorization_code":
                    assert fields["code_verifier"] == [owner_verifier]
                    assert params["code_challenge_method"] == ["S256"]
            if grant == "authorization_code":
                assert fields["code"] == ["provider-code"] and fields["redirect_uri"] == [expected_redirect]
                return response({"access_token": "first-access", "refresh_token": "refresh-key", "expires_in": 3600})
            assert fields["refresh_token"] == ["refresh-key"]
            return response({"access_token": "refreshed-access", "expires_in": 3600})
        if channel == Channel.EBAY:
            assert req.url.host == "apiz.ebay.com"
            return response({"userId": "seller-1"})
        assert req.headers["x-api-key"] == "app-key:app-secret"
        if req.url.path.endswith("/users/me"):
            return response({"user_id": 9, "shop_id": 123})
        assert req.url.path.endswith("/shops/123")
        return response({"user_id": 9, "shop_id": 123, "currency_code": "USD"})

    owner_verifier = owner_client.session[f"oauth_{channel}"]["verifier"]
    mocked_http(monkeypatch, handler)
    result = owner_client.get(callback, {"state": params["state"][0], "code": "provider-code"}, follow=True)
    assert b"seller account connected." in result.content
    connection = Connection.objects.get(owner=owner, channel=channel)
    assert connection.oauth_client_id == "app-key" and connection.environment == "production"
    assert access_token(connection) == "first-access"
    connection.expires_at = timezone.now()
    connection.save(update_fields=["expires_at"])
    assert access_token(connection) == "refreshed-access"
    assert grants == ["authorization_code", "refresh_token"]
    owner_client.post(app_url, {**data, "client_id": "different-app"})
    connection.expires_at = timezone.now()
    connection.save(update_fields=["expires_at"])
    with pytest.raises(ProviderError, match="Reconnect the seller account"):
        access_token(connection)
    assert grants == ["authorization_code", "refresh_token"]


def test_environment_change_cancels_pending_oauth_and_is_owner_specific(owner_client, owner, django_user_model,
                                                                      encryption, monkeypatch):
    save_application(owner.pk, Channel.EBAY, "sandbox", client_id="sandbox-app", client_secret="sandbox-secret",
                     runame="sandbox-runame")
    start = owner_client.post(reverse("oauth_start", args=[Channel.EBAY]))
    state = parse_qs(urlsplit(start["Location"]).query)["state"][0]
    for channel in (Channel.EBAY, Channel.REVERB):
        owner_client.post(reverse("save_marketplace_environment", args=[channel]), {"environment": "production"})
        assert publish_environment(channel, owner.pk) == "production"
    other = django_user_model.objects.create_user("another-owner")
    assert publish_environment(Channel.EBAY, other.pk) == "sandbox"
    assert publish_environment(Channel.REVERB, other.pk) == "sandbox"
    mocked_http(monkeypatch, lambda req: pytest.fail("The expired environment was used for OAuth."))
    result = owner_client.get(reverse("oauth_callback", args=[Channel.EBAY]), {"state": state, "code": "old-code"}, follow=True)
    assert b"The marketplace environment changed." in result.content
    assert not Connection.objects.exists()


def test_browse_uses_the_owners_production_credentials(owner, encryption, settings, monkeypatch):
    settings.EBAY_ENABLE_BROWSE = True
    settings.OPENAI_API_KEY = ""
    save_application(owner.pk, Channel.EBAY, "production", client_id="app-key", client_secret="app-secret")
    profile = profile_for({"brand": "Test", "model": "Model 42"})

    def handler(req):
        assert req.url.host == "api.ebay.com"
        if req.url.path.endswith("/oauth2/token"):
            assert req.headers["Authorization"] == "Basic YXBwLWtleTphcHAtc2VjcmV0"
            return response({"access_token": "application-token"})
        assert req.url.path == "/buy/browse/v1/item_summary/search"
        assert req.headers["Authorization"] == "Bearer application-token"
        return response({"itemSummaries": []})

    mocked_http(monkeypatch, handler)
    assert not collect(profile, openai_configuration_for(owner))[2]
    select_environment(owner.pk, Channel.EBAY, "production")
    _, notes, completed = collect(profile, openai_configuration_for(owner))
    assert completed and "eBay Browse: 0 listing candidates." in notes


def test_etsy_form_rejects_ordinary_resale_and_made_to_order_vintage():
    form = {
        "title": "Cymbal", "body": "Used, unverified age", "price": "160", "category": "424",
        "shipping_profile": "30", "processing_profile": "40", "who_made": "someone_else", "when_made": "made_to_order",
    }
    assert "eligibility" in DraftForm("etsy", form).errors
    assert "when_made" in DraftForm("etsy", {**form, "eligibility": "vintage"}).errors
    assert DraftForm("etsy", {**form, "eligibility": "vintage", "when_made": "1980s"}).is_valid()


def test_publish_requires_approval_connection_attributes_and_floor(owner_client, priced, encryption):
    owner_client.post(reverse("generate", args=[priced.pk]))
    draft = priced.drafts.get(channel="ebay")
    owner_client.post(reverse("publish", args=[priced.pk]), {"draft": [draft.pk]})
    assert not Listing.objects.exists()
    save_application(priced.owner_id, Channel.EBAY, "sandbox", client_id="app-key", client_secret="app-secret")
    connect(priced.owner, Channel.EBAY, "sandbox", "seller-1", {"access_token": "sandbox-token"}, [])
    invalid = {"ebay-title": "Cymbal", "ebay-body": "Cymbal", "ebay-price": "150", "ebay-category": "12",
               "ebay-condition_code": "USED_GOOD", "ebay-location": "USA",
               "ebay-fulfillment": "31", "ebay-payment": "32", "ebay-return_policy": "33"}
    for changes in ({}, {"ebay-aspects": '{"Brand": ["Zildjian"]}', "ebay-price": "99"}):
        owner_client.post(reverse("edit_draft", args=[priced.pk, draft.pk]), {**invalid, **changes})
        owner_client.post(reverse("publish", args=[priced.pk]), {"draft": [draft.pk]})
        assert not Listing.objects.exists()
    owner_client.post(reverse("edit_draft", args=[priced.pk, draft.pk]), {**invalid, "ebay-aspects": '{"Brand": ["Zildjian"]}'})
    owner_client.post(reverse("publish", args=[priced.pk]), {"draft": [draft.pk]})
    assert Listing.objects.count() == 1


@pytest.mark.parametrize(("channel", "fields"), [
    (Channel.EBAY, {"condition_code": "USED_GOOD", "aspects": '{"Brand": ["Zildjian"]}', "location": "warehouse",
                    "fulfillment": "111", "payment": "222", "return_policy": "333"}),
    (Channel.REVERB, {"condition_code": "used-good", "shipping_profile": "1"}),
    (Channel.ETSY, {"shipping_profile": "1", "processing_profile": "2", "eligibility": "vintage",
                    "who_made": "someone_else", "when_made": "1990s"}),
])
def test_api_only_publishes_edited_copy_and_all_photos_without_review(owner_client, priced, encryption, channel, fields):
    connection = direct_connection(priced, channel)
    item_args = [priced.pk]
    details = {"title": "Marketplace title", "body": "Approved description", "price": "155", "category": "1234", **fields}
    owner_client.post(reverse("edit_listing_preview", args=[priced.pk, channel]), {
        f"{channel}-{name}": value for name, value in details.items()
    })
    selection = reverse("preview_selected", args=item_args)
    assert owner_client.post(selection, {"marketplace": channel}).url == reverse("detail", args=item_args)
    assert not priced.listings.exists()
    assert owner_client.post(selection, {"marketplace": channel, "intent": "publish"}).url == reverse("dashboard")
    listing = priced.listings.get()
    assert listing.connection == connection and listing.state == ListingState.PUBLISHING
    assert listing.draft.snapshot["title"] == details["title"] and listing.draft.snapshot["body"] == details["body"]
    assert listing.draft.snapshot["photo_ids"] == list(priced.photos.values_list("pk", flat=True))
    assert not listing.remote_id
    assert listing.operations.get(kind=OperationKind.PUBLISH).state == OperationState.QUEUED
    assert owner_client.get(reverse("listing_review", args=item_args)).url == reverse("detail", args=item_args)


def ebay_network(draft, *, before_publish=None, fail_end=False, sold_quantity=0):
    import json

    state = {"status": "UNPUBLISHED", "calls": []}

    def handler(req):
        method, path = req.method, req.url.path
        state["calls"].append((method, path))
        assert req.url.host == "api.sandbox.ebay.com"
        if path.endswith("/oauth2/token"):
            assert req.headers["Authorization"] == "Basic YXBwLWtleTphcHAtc2VjcmV0"
            return response({"access_token": "application-token"})
        if path.endswith("/offer"):
            if method == "GET":
                assert req.url.params["marketplace_id"] == "EBAY_US"
                return response({"offers": []})
            payload = json.loads(req.content)
            assert payload["pricingSummary"]["price"]["currency"] == "USD"
            assert payload["marketplaceId"] == "EBAY_US"
            return response({"offerId": "441"}, 201)
        if "/location/" in path:
            return response({"merchantLocationStatus": "ENABLED", "location": {"address": {"country": "US"}}})
        if "/sell/account/v1/" in path:
            return response({"marketplaceId": "EBAY_US"})
        if path.endswith("get_default_category_tree_id"):
            return response({"categoryTreeId": "0"})
        if path.endswith("get_item_aspects_for_category"):
            return response({"aspects": [{"localizedAspectName": "Brand", "aspectConstraint": {"aspectRequired": True}}]})
        if path.endswith("/get_item_condition_policies"):
            assert req.url.params["filter"] == "categoryIds:{12345}"
            return response({"itemConditionPolicies": [{"categoryId": "12345", "itemConditions": [{"conditionId": "4000"}]}]})
        if "/inventory_item/" in path:
            payload = json.loads(req.content)
            assert req.headers["Content-Language"] == "en-US"
            assert payload["condition"] == "USED_VERY_GOOD"
            assert payload["product"]["aspects"] == {"Brand": ["Zildjian"]}
            assert payload["product"]["imageUrls"][0].startswith("https://resale.example.com/delivery/photo/")
            return response(status=204)
        if path.endswith("/publish"):
            if before_publish:
                before_publish()
            state["status"] = "PUBLISHED"
            return response({"listingId": "54321"})
        if path.endswith("/withdraw"):
            if fail_end:
                raise httpx.ReadTimeout("no response")
            state["status"] = "UNPUBLISHED"
            return response({"listingId": "54321"})
        if path.endswith("/offer/441"):
            if state.get("unavailable"):
                return response({}, 404)
            body = {"offerId": "441", "sku": draft.snapshot["remote_sku"], "marketplaceId": "EBAY_US",
                    "status": state["status"]}
            if state["status"] == "PUBLISHED":
                body["listing"] = {"listingId": "54321", "listingStatus": "ACTIVE", "soldQuantity": sold_quantity}
            return response(body)
        pytest.fail(f"Unexpected eBay request {method} {path}")

    return handler, state


def test_ebay_us_publish_end_and_sale_freeze(priced, encryption, settings, monkeypatch):
    settings.PUBLIC_BASE_URL = "https://resale.example.com"
    listing, pub = setup_direct(priced, Channel.EBAY, encryption)
    handler, state = ebay_network(listing.draft)
    mocked_http(monkeypatch, handler)
    run(pub)
    listing.refresh_from_db()
    assert listing.state == ListingState.ACTIVE
    assert listing.url == "https://www.sandbox.ebay.com/itm/54321"
    assert pub.state == "verified"
    sale = mark_sold(priced)
    ending = sale.operations.get()
    run(ending)
    priced.refresh_from_db()
    listing.refresh_from_db()
    assert priced.status == "sold_closed"
    assert listing.state == ListingState.ENDED and listing.verification_source == "marketplace"
    assert [path for _, path in state["calls"] if path.endswith("/withdraw")] == ["/sell/inventory/v1/offer/441/withdraw"]


def test_timeout_end_retries_read_only_and_404_remains_unknown(priced, encryption, settings, monkeypatch):
    settings.PUBLIC_BASE_URL = "https://resale.example.com"
    listing, pub = setup_direct(priced, Channel.EBAY, encryption)
    handler, state = ebay_network(listing.draft, fail_end=True)
    mocked_http(monkeypatch, handler)
    run(pub)
    end = mark_sold(priced).operations.get()
    run(end)
    assert end.state == "pending_verification"
    state["unavailable"] = True
    for _ in range(5):
        run(end, due=True)
    assert end.state == "manual_action"
    assert sum(path.endswith("/withdraw") for _, path in state["calls"]) == 1
    priced.refresh_from_db()
    assert priced.status == "sold_pending_delist"


def test_inflight_publish_race_and_partial_sale_progress(owner_client, priced, encryption, settings, monkeypatch):
    settings.PUBLIC_BASE_URL = "https://resale.example.com"
    first, pub = setup_direct(priced, Channel.EBAY, encryption)
    second, queued = setup_direct(priced, Channel.REVERB, encryption)
    # A known but unreachable historical Reverb listing belongs in the checklist too.
    queued.delete()
    second.remote_id, second.state, second.url = "77", "unknown", "https://reverb.com/item/77-cymbal"
    second.save()
    owner_client.post(reverse("assisted", args=[priced.pk]), {
        "channel": "offerup", "price": "150", "url": "https://offerup.com/item/detail/9fe870f7-e049-4bb5-91cf-aab88b44de66",
    })

    def during_publish():
        current = Item.objects.get(pk=priced.pk)
        sale = mark_sold(current)
        eb_end = sale.operations.get(listing=first)
        run(eb_end)
        assert eb_end.state == "queued"

    handler, state = ebay_network(first.draft, before_publish=during_publish)

    def provider(req):
        if "reverb.com" in req.url.host:
            return response({}, 403)
        return handler(req)

    mocked_http(monkeypatch, provider)
    run(pub)
    sale = Sale.objects.get()
    run(sale.operations.get(listing=first), due=True)
    run(sale.operations.get(listing=second))
    html = owner_client.get(reverse("sale_progress", args=[sale.pk])).content
    assert b"End remaining listings" in html
    assert b"Manual action required" in html
    assert b"All tracked listings are closed" not in html
    assert sale.operations.count() == 3
    assert first.item_id == priced.pk


def test_queued_publish_canceled_by_sale(priced, encryption, monkeypatch):
    listing, op = setup_direct(priced, Channel.EBAY, encryption)
    mark_sold(priced)
    mocked_http(monkeypatch, lambda req: pytest.fail("A canceled publication reached a marketplace"))
    run(op)
    assert op.state == "canceled"
    listing.refresh_from_db()
    assert listing.state == "canceled"


def test_reverb_connection_from_settings(owner_client, owner, encryption, monkeypatch):
    owner_client.post(reverse("save_marketplace_environment", args=[Channel.REVERB]), {"environment": "production"})

    def handler(req):
        assert req.method == "GET" and req.url.host == "api.reverb.com"
        assert req.headers["Authorization"] == "Bearer provider-secret"
        if req.url.path == "/api/my/account":
            return response({"id": 999})
        if req.url.path == "/api/shop":
            return response({"id": 123, "slug": "test-music"})
        assert req.url.path == "/api/my/listings"
        return response({"listings": []})

    mocked_http(monkeypatch, handler)
    result = owner_client.post(reverse("reverb_connect"), {
        "shop_id": "123", "shop_slug": "test-music", "token": "provider-secret",
    }, follow=True)

    assert result.redirect_chain == [(reverse("connections"), 302)]
    assert b"Reverb seller shop verified and connected." in result.content
    connection = Connection.objects.get(owner=owner, channel=Channel.REVERB, enabled=True)
    assert connection.account == "123" and connection.environment == "production"
    assert access_token(connection) == "provider-secret"


def test_reverb_ownership_draft_publish_and_verified_end(priced, encryption, settings, monkeypatch):
    import json

    settings.PUBLIC_BASE_URL = "https://resale.example.com"
    listing, op = setup_direct(priced, Channel.REVERB, encryption, category="test-category",
                               condition_code="test-condition", shipping_profile="1")
    state = {"value": "", "creates": 0, "publishes": 0}
    sku = listing.draft.snapshot["remote_sku"]

    def handler(req):
        path = req.url.path
        assert req.url.host == "sandbox.reverb.com"
        if path.endswith("/my/account"):
            return response({"id": 999})
        if path.endswith("/shop"):
            return response({"id": 123, "slug": "test-music"})
        if path.endswith("/my/listings"):
            assert req.headers["Authorization"] == "Bearer provider-secret"
            assert req.url.params["sku"] == sku
            rows = [{"id": 88, "sku": sku}] if state["value"] else []
            return response({"listings": rows})
        if path.endswith("/categories/flat"):
            return response({"categories": [{"uuid": "test-category"}]})
        if path.endswith("/listing_conditions"):
            return response({"conditions": [{"uuid": "test-condition"}]})
        if path == "/api/listings":
            payload = json.loads(req.content)
            assert payload["publish"] is False and payload["sku"] == sku
            state["creates"] += 1
            state["value"] = "draft"
            return response({"id": 88}, 201)
        if req.method == "PUT":
            payload = json.loads(req.content)
            if payload.get("publish"):
                state["publishes"] += 1
                state["value"] = "live"
            else:
                assert payload == {"inventory": 0}
                state["value"] = "ended"
            return response()
        row = {"id": 88, "sku": sku, "shop_id": 123, "state": {"slug": state["value"]},
               "_links": {"web": {"href": "https://sandbox.reverb.com/item/88-cymbal"}}}
        return response(row)

    mocked_http(monkeypatch, handler)
    run(op)
    run(op, due=True)
    listing.refresh_from_db()
    assert listing.state == "active" and state["creates"] == state["publishes"] == 1
    select_environment(priced.owner_id, Channel.REVERB, "production")
    run(mark_sold(priced).operations.get())
    listing.refresh_from_db()
    assert listing.state == "ended"


def test_etsy_uploads_image_before_activation_and_independently_reads_end(priced, encryption, monkeypatch):
    listing, op = setup_direct(priced, Channel.ETSY, encryption, eligibility="vintage", who_made="someone_else",
                               when_made="1980s", shipping_profile="50", processing_profile="123")
    log = []
    state = "draft"

    def handler(req):
        nonlocal state
        assert req.headers["x-api-key"] == "app-key:app-secret"
        path = req.url.path
        log.append((req.method, path))
        if path.endswith("/shops/123"):
            return response({"shop_id": 123, "currency_code": "USD"})
        if path.endswith("/shops/123/listings"):
            assert b"when_made=1980s" in req.content and b"who_made=someone_else" in req.content
            return response({"listing_id": 55}, 201)
        if path.endswith("/images"):
            assert b"image/jpeg" in req.content
            return response({"listing_image_id": 100}, 201)
        if req.method == "PATCH":
            state = "inactive" if req.content == b"state=inactive" else "active"
            return response({"listing_id": 55})
        return response({"listing_id": 55, "shop_id": 123, "state": state, "url": "https://www.etsy.com/listing/55/cymbal"})

    mocked_http(monkeypatch, handler)
    run(op)
    listing.refresh_from_db()
    assert listing.state == "active"
    writes = [method for method, _ in log if method != "GET"]
    assert writes == ["POST", "POST", "PATCH"]
    run(mark_sold(priced).operations.get())
    listing.refresh_from_db()
    assert listing.state == "ended"


def test_inbox_parser_and_owner_bound_thread(owner_client, owner, encryption):
    connection = connect(owner, Channel.EBAY, "sandbox", "seller-1", {"access_token": "provider-secret"}, [])
    payload = b'<GetMyMessagesResponse xmlns="urn:ebay:apis:eBLBaseComponents"><Ack>Success</Ack><Messages><Message><MessageID>1</MessageID><Sender>member</Sender><Subject>RE: Cymbal</Subject><Text>&lt;b&gt;Still available?&lt;/b&gt;</Text><ReceiveDate>2025-01-02T00:00:00Z</ReceiveDate><Read>false</Read></Message></Messages></GetMyMessagesResponse>'
    save_inbox(connection, rows(payload))
    thread = connection.threads.get()
    assert thread.subject == "Cymbal" and thread.unread
    response = owner_client.get(reverse("thread", args=[thread.pk]))
    assert b"Still available?" in response.content
    with pytest.raises(ProviderError):
        rows(b'<!DOCTYPE x [<!ENTITY expansion "x">]><x>&expansion;</x>')


def test_positive_ebay_sold_quantity_freezes_and_enqueues_remaining(priced, encryption, settings, monkeypatch):
    settings.PUBLIC_BASE_URL = "https://resale.example.com"
    listing, published = setup_direct(priced, Channel.EBAY, encryption)
    Listing.objects.create(item=priced, channel="facebook", state="active", remote_id="77")
    handler, state = ebay_network(listing.draft, sold_quantity=1)
    mocked_http(monkeypatch, handler)
    run(published)
    listing.refresh_from_db()
    sale = Sale.objects.get(item=priced)
    assert listing.state == ListingState.SOLD
    assert sale.source == "poll" and sale.channel == Channel.EBAY
    assert sale.operations.get().listing.channel == "facebook"
    assert not any(path.endswith("/withdraw") for _, path in state["calls"])


def test_expired_publish_lease_reconciles_without_replaying_a_write(priced, encryption, monkeypatch):
    from datetime import timedelta

    listing, operation = setup_direct(priced, Channel.EBAY, encryption)
    listing.remote_id = "441"
    listing.save(update_fields=["remote_id"])
    operation.write_checkpoint = "ebay_publish"
    operation.state = "running"
    operation.lease_until = timezone.now() - timedelta(seconds=1)
    operation.save()
    handler, state = ebay_network(listing.draft)
    state["status"] = "PUBLISHED"
    mocked_http(monkeypatch, handler)
    run(operation)
    assert state["calls"] == [("GET", "/sell/inventory/v1/offer/441")]
    assert operation.state == "verified"
