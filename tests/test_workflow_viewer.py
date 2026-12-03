import asyncio
import json
import os
import secrets
import socket
import subprocess
import sys
import time
from base64 import b64decode
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from django.test import Client
from django.urls import reverse
from PIL import Image

from deploy.browser_egress import public_addresses
from deploy.viewer_policy import offerup_upload_host, offerup_url, profile_identity
from resale.models import BrowserPermissionAttestation, BrowserWorkflowAccount, BrowserWorkflowSession
from resale.workflow_sessions import storage_for


@pytest.fixture
def demo_viewer(settings):
    pytest.importorskip("playwright")
    settings.SECRET_KEY = "local-viewer-test-secret-used-only-for-a-demo-cookie"
    settings.BROWSER_WORKFLOW_DEMO_ENABLED = True
    settings.BROWSER_VIEWER_KEY = secrets.token_hex(32)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    settings.BROWSER_VIEWER_URL = f"http://127.0.0.1:{port}"
    process = subprocess.Popen(
        [sys.executable, "-m", "deploy.browser_viewer"],
        env={**os.environ, "SELLHUB_BROWSER_VIEWER_KEY": settings.BROWSER_VIEWER_KEY,
             "SELLHUB_VIEWER_HOST": "127.0.0.1", "SELLHUB_VIEWER_PORT": str(port)},
    )
    try:
        deadline = time.monotonic() + 15
        while True:
            try:
                if httpx.get(settings.BROWSER_VIEWER_URL + "/health", timeout=0.5).is_success:
                    break
            except httpx.HTTPError:
                pass
            if process.poll() is not None or time.monotonic() >= deadline:
                pytest.fail("Private demo viewer did not start.")
            time.sleep(0.1)
        yield settings.BROWSER_VIEWER_URL
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=10)


@pytest.mark.django_db
def test_interactive_browser_click_keyboard_and_session_capture(demo_viewer, owner, django_user_model):
    account = BrowserWorkflowAccount.objects.create(owner=owner, marketplace="demo_market", label="Demo seller")
    browser = Client(enforce_csrf_checks=True)
    browser.force_login(owner)
    root = reverse("interactive_viewer", args=[account.pk])
    browser.get(root)
    csrf = browser.cookies["csrftoken"].value
    open_url = reverse("open_viewer", args=[account.pk])
    assert browser.post(open_url).status_code == 403
    assert browser.post(open_url, HTTP_X_CSRFTOKEN=csrf).status_code == 302
    token = browser.session["browser_viewer"]["id"]
    assert httpx.post(f"{demo_viewer}/viewers/{token}/frame", json={}).status_code == 403
    frame = reverse("viewer_frame", args=[account.pk])
    view = browser.get(frame)
    assert view.status_code == 200 and view.content.startswith(b"\xff\xd8")
    assert "no-store" in view.headers["Cache-Control"]
    other = Client()
    other.force_login(django_user_model.objects.create_user("not-viewer-owner"))
    assert other.get(frame).status_code == 404
    control = reverse("viewer_control", args=[account.pk])
    assert browser.post(control, json.dumps({"action": "navigate", "url": "https://example.com"}),
                        content_type="application/json", HTTP_X_CSRFTOKEN=csrf).status_code == 400
    save = reverse("save_viewer", args=[account.pk])
    assert browser.post(save, HTTP_X_CSRFTOKEN=csrf).url == root
    assert not BrowserWorkflowSession.objects.exists()
    for action in ({"action": "key", "key": "Tab"}, {"action": "text", "text": "demo-seller"},
                   {"action": "key", "key": "Enter"}):
        result = browser.post(control, json.dumps(action), content_type="application/json", HTTP_X_CSRFTOKEN=csrf)
        assert result.status_code == 200 and result.content.startswith(b"\xff\xd8"), result.content[:400]
    assert browser.post(save, HTTP_X_CSRFTOKEN=csrf).url == reverse("browser_accounts")
    persistent = BrowserWorkflowSession.objects.get(account=account)
    assert "sellhub_demo_seller" not in persistent.encrypted_state
    assert storage_for(account, owner.pk, "publish")["cookies"][0]["name"] == "sellhub_demo_seller"
    assert browser.get(frame).status_code == 404


def test_offerup_origin_policy_rejects_account_lookalikes_and_private_destinations(monkeypatch):
    assert profile_identity("https://www.offerup.com/p/123/") == "https://offerup.com/p/123"
    for url in ("http://offerup.com/p/123", "https://offerup.com.attacker.example/p/123",
                "https://offerup.com@127.0.0.1/p/123", "https://offerup.com:8080/p/123",
                "https://localhost/p/123", "https://offerup.com/item/detail/123"):
        assert not profile_identity(url)
    assert not offerup_url("https://user@offerup.com")
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: [
        (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("127.0.0.1", 443)),
    ])
    with pytest.raises(OSError, match="Non-public"):
        public_addresses("offerup.com")


@pytest.mark.parametrize(("override", "host"), [
    ("", "ou-thumbor-images.s3.amazonaws.com"),
    ("photo-store.example.test", "photo-store.example.test"),
])
def test_offerup_upload_host_only_allows_scoped_photo_transfers(monkeypatch, override, host):
    pytest.importorskip("playwright.async_api")
    from deploy.browser_viewer import PhotoTransfer, Viewer

    url = f"https://{host}/asset?fixture-signature=secret"
    monkeypatch.setenv("SELLHUB_OFFERUP_UPLOAD_HOST", f"https://{host}/asset")
    assert not offerup_upload_host()
    monkeypatch.setenv("SELLHUB_OFFERUP_UPLOAD_HOST", override)
    assert offerup_upload_host() == host and not offerup_url(url)

    async def exercise():
        frame = SimpleNamespace(url="https://offerup.com/")
        page = SimpleNamespace(main_frame=frame)
        viewer = Viewer(Mock(), page, None, "https://offerup.com/p/123")
        viewer.verified = True

        async def allowed(target=url, method="PUT", headers=None, origin=frame, navigation=False):
            request = SimpleNamespace(
                url=target, method=method, frame=origin, is_navigation_request=lambda: navigation,
                headers={"content-type": "image/jpeg"} if headers is None else headers,
            )
            route = SimpleNamespace(request=request, continue_=AsyncMock(), abort=AsyncMock())
            await viewer.handle(route)
            return route.continue_.await_count == 1

        assert not await allowed()
        viewer.photo_transfer = PhotoTransfer(page)
        assert await allowed()
        assert await allowed(method="OPTIONS", headers={"access-control-request-method": "PUT"})
        assert not await allowed(method="GET")
        assert not await allowed(method="POST")
        assert not await allowed(headers={"content-type": "application/json"})
        assert not await allowed(target="https://other-bucket.s3.amazonaws.com/asset")
        assert not await allowed(target=f"https://{host}.unlisted.test/asset")
        assert not await allowed(target=f"http://{host}/asset")
        assert not await allowed(navigation=True)
        assert not await allowed(origin=SimpleNamespace(url="https://other.example.test/"))
        viewer.read_only = True
        assert not await allowed()
        viewer.read_only = False
        viewer.photo_transfer.until = time.monotonic() - 1
        assert not await allowed()

    asyncio.run(exercise())


def test_offerup_desktop_viewport_exposes_profile_menu(monkeypatch):
    playwright = pytest.importorskip("playwright.async_api")
    from deploy.browser_viewer import IDLE_SECONDS, Viewer, ViewerError, ViewerService
    from deploy.offerup_page import OfferUpPageError

    profile = "https://offerup.com/p/123"
    monkeypatch.setenv("OFFERUP_VIEWER_PROXY", "http://test-egress.invalid:3002")
    # The cache can include a matching public user even when the session belongs to someone else.
    cache = {
        "ROOT_QUERY": {},
        "User:123": {"__typename": "User", "id": 123},
        "User:456": {"__typename": "User", "id": 456},
        "User:999": {"__typename": "User", "id": 123},
    }

    async def serve_profile(viewer, route):
        if route.request.url == profile:
            await route.fulfill(content_type="text/html", body=(
                '<h1>Seller profile</h1><a href="/p/123">View Public Profile</a>'
            ))
            return
        if route.request.url == "https://offerup.com/accounts/settings":
            await route.fulfill(content_type="text/html", body="""
                <main>
                  <h1>Account Settings</h1>
                  <nav aria-label="Account settings">
                    <button onclick="window.open('/p/123')">View Public Profile</button>
                  </nav>
                </main>
            """)
            return
        if route.request.url == "https://offerup.com/accounts":
            await route.fulfill(content_type="text/html", body="<h1>Log in to access this page</h1>")
            return
        if route.request.url != "https://offerup.com/":
            await route.abort()
            return
        state = json.dumps({"props": {"pageProps": {"initialApolloState": cache}}})
        await route.fulfill(content_type="text/html", body=(
            f'<script id="__NEXT_DATA__" type="application/json">{state}</script>' + """
          <style>
            header { display: none; position: absolute; right: 16px; top: 16px; }
            @media (min-width: 1200px) { header { display: block; } }
          </style>
          <header>
            <button onclick="document.querySelector('nav').hidden = false">Profile menu</button>
            <nav hidden>
              <a href="/my-items">My items</a>
              <a href="/my-jobs">My jobs</a>
              <a href="/saved">Saved</a>
              <a href="/accounts/settings">Account settings</a>
              <button>Log out</button>
              <a href="/p/123" target="_blank" rel="noopener" hidden>View public profile</a>
            </nav>
          </header>
        """))

    async def exercise():
        async with playwright.async_playwright() as api:
            browser = await api.chromium.launch(executable_path=os.getenv("SELLHUB_BROWSER_PATH"))
            service = ViewerService(browser)
            await service.request("test-seller", "start", {"profile": profile})
            try:
                viewer = service.viewers["test-seller"]
                assert await service.request("test-seller", "sessionstatus", {}) == {"verified": False}
                with pytest.raises(OfferUpPageError, match="Verify this browser first") as blocked:
                    await viewer.command("pick", {"x": 10, "y": 10})
                assert blocked.value.code == "viewer_verification_required"
                menu = await viewer.page.get_by_role("button", name="Profile menu").bounding_box()
                assert menu and menu["x"] >= 1200
                with pytest.raises(ViewerError, match="could not confirm the signed-in OfferUp account"):
                    await viewer.command("verify", {})
                frame = await viewer.command("click", {"x": int(menu["x"]) + 1, "y": int(menu["y"]) + 1})
                with Image.open(BytesIO(b64decode(frame["image"]))) as screenshot:
                    assert screenshot.size == (1440, 900)
                with pytest.raises(ViewerError, match="within the browser"):
                    await viewer.command("click", {"x": 1440, "y": 16})

                with pytest.raises(ViewerError, match="could not confirm the signed-in OfferUp account"):
                    await viewer.command("verify", {})
                assert await service.request("test-seller", "sessionstatus", {}) == {"verified": False}

                await viewer.page.get_by_role("link", name="Account settings", exact=True).click()
                await viewer.page.wait_for_url("https://offerup.com/accounts/settings")
                assert await viewer.page.get_by_role("button", name="View Public Profile", exact=True).count() == 1
                cache["ROOT_QUERY"]["me"] = {"__ref": "User:123"}
                assert (await viewer.command("verify", {}))["identity"] == profile
                assert await service.request("test-seller", "sessionstatus", {}) == {"verified": True}
                assert viewer.context.pages == [viewer.main_tab]
                assert viewer.page.url == "https://offerup.com/accounts/settings"

                cache["ROOT_QUERY"]["me"] = {"__ref": "User:456"}
                with pytest.raises(ViewerError, match="differs from the profile registered"):
                    await viewer.command("verify", {})
                assert await service.request("test-seller", "sessionstatus", {}) == {"verified": False}
                cache["ROOT_QUERY"]["me"] = {"__ref": "User:999"}
                with pytest.raises(ViewerError, match="could not confirm the signed-in OfferUp account"):
                    await viewer.command("verify", {})

                await viewer.page.goto("https://offerup.com/accounts")
                with pytest.raises(ViewerError, match="Sign in to OfferUp"):
                    await viewer.command("verify", {})
                await viewer.command("home", {})
                cache["ROOT_QUERY"]["me"] = {"__ref": "User:123"}
                assert (await viewer.command("verify", {}))["identity"] == profile
                await viewer.page.get_by_role("button", name="Profile menu").click()

                option = viewer.page.get_by_text("View public profile", exact=True)
                await option.evaluate("node => node.hidden = false")
                link = await option.bounding_box()
                async with viewer.context.expect_page(timeout=5_000) as opened:
                    await viewer.command("click", {"x": int(link["x"]) + 1, "y": int(link["y"]) + 1})
                new_tab = await opened.value
                await new_tab.wait_for_load_state("domcontentloaded")
                await viewer.command("tab", {"name": "new"})
                assert viewer.page == new_tab and viewer.page.url == profile
                assert (await viewer.command("verify", {}))["identity"] == profile
                assert viewer.page == new_tab
                assert await service.request("test-seller", "sessionstatus", {}) == {"verified": True}

                option = viewer.main_tab.get_by_role("link", name="View public profile", exact=True)
                await option.evaluate("node => { node.setAttribute('role', 'menuitem'); node.href = '/p/456'; }")
                with pytest.raises(ViewerError, match="differs from the profile registered"):
                    await viewer.command("verify", {})
                assert await service.request("test-seller", "sessionstatus", {}) == {"verified": False}
                await viewer.main_tab.get_by_role("menuitem", name="View public profile", exact=True).evaluate(
                    "node => node.href = '/p/123'",
                )
                assert (await viewer.command("verify", {}))["identity"] == profile

                await viewer.main_tab.goto(profile)
                with pytest.raises(ViewerError, match="Return to OfferUp home or open Account Settings"):
                    await viewer.command("verify", {})
                assert await service.request("test-seller", "sessionstatus", {}) == {"verified": False}
                await viewer.command("home", {})
                assert viewer.page == viewer.main_tab and viewer.page.url == "https://offerup.com/"
                last_interaction = viewer.touched
                assert (await viewer.command("frame", {}))["image"]
                assert viewer.touched == last_interaction
                viewer.touched -= IDLE_SECONDS
                with pytest.raises(ViewerError, match="expired"):
                    await viewer.command("frame", {})
            finally:
                await service.request("test-seller", "close", {})
                await browser.close()

    monkeypatch.setattr(Viewer, "handle", serve_profile)
    asyncio.run(exercise())


@pytest.mark.django_db
def test_offerup_viewer_requires_current_attestation_and_matches_public_seller(owner, settings, monkeypatch):
    settings.SECRET_KEY = "local-viewer-test-secret-used-only-for-an-encryption-fixture"
    settings.BROWSER_VIEWER_URL = "http://private-viewer.invalid"
    settings.BROWSER_VIEWER_KEY = "test-viewer-key-for-permission-guards"
    settings.OFFERUP_VIEWER_ENABLED = True
    account = BrowserWorkflowAccount.objects.create(owner=owner, marketplace="offerup", label="OfferUp seller")
    browser = Client()
    browser.force_login(owner)
    open_url = reverse("open_viewer", args=[account.pk])
    profile = "https://offerup.com/p/123"
    assert browser.post(open_url, {"profile": profile}).status_code == 404
    grant = BrowserPermissionAttestation.objects.create(account=account, action="publish", granted=True, recorded_by=owner)
    calls = []
    observed = "https://offerup.com/p/456"
    runtime_verified = False

    def private_call(key, action, data=None):
        nonlocal runtime_verified
        calls.append((action, data))
        if action == "start":
            runtime_verified = False
        elif action == "verify":
            runtime_verified = observed == profile
        elif action == "sessionstatus":
            return {"verified": runtime_verified}
        return {"identity": observed, "storage": {"cookies": [], "origins": []}}

    monkeypatch.setattr("resale.workflow_viewer.viewer_request", private_call)
    browser.post(open_url, {"profile": profile})
    assert calls[-1] == ("start", {"profile": profile})
    root = reverse("interactive_viewer", args=[account.pk])
    assert browser.get(root).context["viewer_verified"] is False
    save = reverse("save_viewer", args=[account.pk])
    assert browser.post(save).url == root
    assert not BrowserWorkflowSession.objects.exists()
    observed = profile
    assert browser.post(save).url == reverse("interactive_viewer", args=[account.pk])
    assert BrowserWorkflowSession.objects.get(account=account).remote_identity == profile
    assert b"This OfferUp browser is verified" in browser.get(root).content
    account.refresh_from_db()
    assert account.offerup_profile == profile
    browser.post(open_url, {"resume": "yes"})
    assert calls[-1] == ("start", {"profile": profile, "storage": {"cookies": [], "origins": []}})
    resumed = browser.get(root)
    assert resumed.context["viewer_verified"] is False and b"Verify this browser session to enable the picker" in resumed.content
    browser.post(open_url, {"profile": "https://offerup.com/p/456"})
    assert browser.session["browser_viewer"]["profile"] == profile
    BrowserPermissionAttestation.objects.create(account=account, action="publish", granted=False,
                                                  recorded_by=grant.recorded_by)
    assert browser.post(open_url, {"profile": profile}).status_code == 404
