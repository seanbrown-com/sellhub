import json
import os
import secrets
import socket
import subprocess
import sys
import time

import httpx
import pytest
from django.test import Client
from django.urls import reverse

from deploy.browser_egress import public_addresses
from deploy.viewer_policy import offerup_url, profile_identity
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

    def private_call(key, action, data=None):
        calls.append((action, data))
        return {"identity": observed, "storage": {"cookies": [], "origins": []}}

    monkeypatch.setattr("resale.workflow_viewer.viewer_request", private_call)
    browser.post(open_url, {"profile": profile})
    assert calls[-1] == ("start", {"profile": profile})
    save = reverse("save_viewer", args=[account.pk])
    assert browser.post(save).url == reverse("interactive_viewer", args=[account.pk])
    assert not BrowserWorkflowSession.objects.exists()
    observed = profile
    assert browser.post(save).url == reverse("interactive_viewer", args=[account.pk])
    assert BrowserWorkflowSession.objects.get(account=account).remote_identity == profile
    account.refresh_from_db()
    assert account.offerup_profile == profile
    browser.post(open_url, {"resume": "yes"})
    assert calls[-1] == ("start", {"profile": profile, "storage": {"cookies": [], "origins": []}})
    browser.post(open_url, {"profile": "https://offerup.com/p/456"})
    assert browser.session["browser_viewer"]["profile"] == profile
    BrowserPermissionAttestation.objects.create(account=account, action="publish", granted=False,
                                                  recorded_by=grant.recorded_by)
    assert browser.post(open_url, {"profile": profile}).status_code == 404
