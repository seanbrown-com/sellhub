import asyncio
import json
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from django.test import Client
from django.urls import reverse

from deploy.browser_egress import Relay
from deploy.browser_viewer import ViewerError as BrowserError
from deploy.facebook_browser import FacebookBrowser, SavedSession
from deploy.viewer_policy import FACEBOOK_BRIDGE, FACEBOOK_SELLING
from resale.models import BrowserPermissionAttestation, BrowserWorkflowAccount, Channel
from resale.providers.facebook import Facebook, configured


SECRET = "private-fixture-key-for-facebook-guest-tests"
SELLER = "123456789"
COOKIE = {"domain": ".facebook.com", "path": "/", "secure": True, "httpOnly": True}
COOKIES = [{**COOKIE, "name": "c_user", "value": SELLER}, {**COOKIE, "name": "xs", "value": "fixture-secret"}]


def test_facebook_egress_allows_only_marketplace_origins(monkeypatch):
    monkeypatch.setenv("SELLHUB_VIEWER_MARKETPLACE", "facebook")
    assert Relay.allows("www.facebook.com")
    assert Relay.allows("upload.facebook.com")
    assert Relay.allows("static.xx.fbcdn.net")
    assert not Relay.allows("facebook.com.example.test")
    assert not Relay.allows("facebook-browser")
    assert not Relay.allows("127.0.0.1")


def test_browser_saves_encrypted_state_restores_and_scopes_remote_writes(tmp_path):
    async def exercise():
        cookies = []
        page = Mock(url=FACEBOOK_SELLING)
        page.is_closed.return_value = False

        async def goto(url, **kwargs):
            page.url = url

        page.goto = AsyncMock(side_effect=goto)
        page.screenshot = AsyncMock(return_value=b"fixture")
        context = Mock(cookies=AsyncMock(side_effect=lambda *args: cookies.copy()),
                       clear_cookies=AsyncMock(side_effect=cookies.clear), add_cookies=AsyncMock(side_effect=cookies.extend))
        bridge = Mock(post=AsyncMock(return_value=httpx.Response(200, json={"fixture": True})))
        store = SavedSession(tmp_path / "session", SECRET)
        service = FacebookBrowser(context, page, bridge, store)

        await service.request("first", "start", {"account": 3})
        assert await service.request("first", "frame", {}) == {"image": "Zml4dHVyZQ=="}
        with pytest.raises(BrowserError, match="save the Facebook seller session"):
            await service.call_tool("facebook-marketplace__my_listings", {"arguments": {}}, "")
        with pytest.raises(BrowserError, match="Sign in"):
            await service.request("first", "verify", {})
        cookies.extend(COOKIES)
        with pytest.raises(BrowserError, match="linked seller"):
            await service.request("first", "verify", {"seller": "999999999"})
        assert await service.request("first", "verify", {}) == {"seller": SELLER}
        encrypted = store.path.read_bytes()
        assert b"fixture-secret" not in encrypted and str(SELLER).encode() not in encrypted
        assert store.path.stat().st_mode & 0o777 == 0o600

        restarted = FacebookBrowser(context, page, bridge, SavedSession(store.path, SECRET))
        await restarted.restore()
        assert cookies == COOKIES and page.url == FACEBOOK_SELLING
        with pytest.raises(BrowserError, match="different account"):
            await restarted.request("other", "start", {"account": 4})
        for unexpected in ("", "999999999"):
            with pytest.raises(BrowserError, match="approved operation"):
                await restarted.call_tool("facebook-marketplace__create_listing", {"arguments": {}}, unexpected)
        bridge.post.assert_not_called()
        assert await restarted.call_tool("facebook-marketplace__my_listings", {"arguments": {}}, "") == (
            200, {"fixture": True},
        )
        await restarted.request("key", "reset", {"account": 4})
        assert store.read()["account"] == 3
        await restarted.request("key", "reset", {"account": 3})
        assert not store.path.exists() and not cookies
        with pytest.raises(BrowserError, match="sign in"):
            await restarted.call_tool("facebook-marketplace__my_listings", {"arguments": {}}, "")

    asyncio.run(exercise())


@pytest.fixture
def managed(settings):
    settings.FACEBOOK_MANAGED_BROWSER = True
    settings.FACEBOOK_OPENTABS_URL = FACEBOOK_BRIDGE
    settings.FACEBOOK_OPENTABS_TOKEN = SECRET
    settings.FACEBOOK_OPENTABS_OWNER = "owner"


def test_private_http_bridge_is_limited_to_the_compose_service(managed, settings):
    assert configured()
    settings.FACEBOOK_MANAGED_BROWSER = False
    assert not configured()
    settings.FACEBOOK_MANAGED_BROWSER = True
    settings.FACEBOOK_OPENTABS_URL = "http://facebook-browser.example:3001"
    assert not configured()


def test_managed_client_forwards_the_verified_seller_on_writes(managed):
    calls = []

    def handle(request):
        name = request.url.path.split("/")[2]
        calls.append((name, request.headers.get("X-SellHub-Facebook-Seller")))
        values = {
            "plugin_list_tabs": [{"tabs": [{"tabId": 1, "ready": True, "url": FACEBOOK_SELLING}]}],
            "facebook-marketplace__my_listings": {"listings": [{"id": "123456", "is_sold": False}]},
            "facebook-marketplace__get_listing": {"listing": {"id": "123456", "seller_id": SELLER}},
            "facebook-marketplace__create_listing": {"listing": {"id": "234567"}},
        }
        return httpx.Response(200, json={"structuredContent": values[name]})

    with Facebook(transport=httpx.MockTransport(handle)) as client:
        client.owned(SELLER)
        assert client.create({}) == "234567"
    assert calls[-1] == ("facebook-marketplace__create_listing", SELLER)
    assert all(not identity for _, identity in calls[:-1])


@pytest.mark.django_db
def test_managed_facebook_viewer_opens_saves_and_revokes(owner, owner_client, managed, monkeypatch, django_user_model):
    calls = []

    def bridge(key, action, data=None, *, facebook=False):
        assert facebook
        calls.append((action, data))
        return {"frame": {"image": "Zml4dHVyZQ=="}, "sessionstatus": {"verified": False},
                "verify": {"seller": SELLER}}.get(action, {})

    monkeypatch.setattr("resale.workflow_viewer.viewer_request", bridge)
    monkeypatch.setattr("resale.workflow_views.viewer_request", bridge)
    account = BrowserWorkflowAccount.objects.create(owner=owner, marketplace=Channel.FACEBOOK, label="Seller")
    view = reverse("interactive_viewer", args=[account.pk])
    assert owner_client.get(view).status_code == 404
    BrowserPermissionAttestation.objects.create(account=account, action="inventory", granted=True, recorded_by=owner)
    other = Client()
    other.force_login(django_user_model.objects.create_user("someone_else"))
    assert other.get(view).status_code == 404

    assert owner_client.post(reverse("open_viewer", args=[account.pk])).url == view
    assert calls[-1] == ("start", {"account": account.pk})
    assert b"Verify and save session" in owner_client.get(view).content
    assert owner_client.get(reverse("viewer_frame", args=[account.pk])).content == b"fixture"
    denied = owner_client.post(reverse("viewer_control", args=[account.pk]), json.dumps({"action": "navigate"}),
                               content_type="application/json")
    assert denied.status_code == 400
    assert owner_client.post(reverse("save_viewer", args=[account.pk])).url == reverse("facebook_inventory", args=[account.pk])
    assert calls[-1] == ("verify", {"seller": ""})
    assert owner_client.get(reverse("viewer_frame", args=[account.pk])).status_code == 404
    owner_client.post(reverse("revoke_browser_account", args=[account.pk]))
    assert calls[-1] == ("reset", {"account": account.pk})
    assert owner_client.get(view).status_code == 404
