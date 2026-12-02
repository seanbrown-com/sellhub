import asyncio
import os
from datetime import timedelta

import pytest
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from deploy.offerup_inbox import extract_inbox
from deploy.offerup_page import OfferUpPageError
from resale.models import BrowserInboxConfig, BrowserPermissionAttestation, BrowserWorkflowAccount, Operation, Thread
from resale.tasks import run_operation, schedule_browser_inboxes
from resale.workflow_sessions import save_session
from tests.test_offerup_publication import PROFILE


INBOX = "https://offerup.com/inbox"
MAPPING = {
    "inbox_url": INBOX, "thread_url_prefix": INBOX, "heading": "Messages", "profile_label": "Seller profile",
    "empty_text": "No messages", "threads": "data-thread-id", "messages": "data-message-id",
    "message_text": "data-body-text",
}


def test_offerup_inbox_extraction_in_offline_chromium():
    api = pytest.importorskip("playwright.async_api")

    async def check():
        async with api.async_playwright() as tools:
            browser = await tools.chromium.launch(executable_path=os.getenv("SELLHUB_BROWSER_PATH"))
            context = await browser.new_context(offline=True, service_workers="block")
            page = await context.new_page()
            seen = []

            async def route(handler):
                request = handler.request
                seen.append((request.method, request.url))
                if request.url == INBOX:
                    body = ('<header><a href="/p/123">Seller profile</a></header><main><h1>Messages</h1>'
                            '<a data-thread-id="c1" href="/inbox/c1">Fixture item</a></main>')
                elif request.url == INBOX + "/c1":
                    body = ('<main><article data-message-id="m1">'
                            '<time datetime="2026-11-23T11:00:00Z">Earlier</time>'
                            '<p data-body-text>Still available?</p></article></main>')
                else:
                    return await handler.abort()
                await handler.fulfill(content_type="text/html", body=body)

            await context.route("**/*", route)
            result = await extract_inbox(page, PROFILE, MAPPING)
            assert result == [{"id": "c1", "subject": "Fixture item", "messages": [{
                "id": "m1", "body": "Still available?", "sent_at": "2026-11-23T11:00:00+00:00",
            }]}]
            assert seen == [("GET", INBOX), ("GET", INBOX + "/c1")]
            with pytest.raises(OfferUpPageError, match="did not match"):
                await extract_inbox(page, "https://offerup.com/p/456", MAPPING)
            await browser.close()

    asyncio.run(check())


@pytest.mark.django_db
def test_offerup_inbox_schedules_reads_deduplicates_and_pauses_after_auth_error(
    owner_client, owner, settings, monkeypatch, django_user_model,
):
    settings.SECRET_KEY = "private-offerup-inbox-test-secret-for-encrypted-sessions"
    settings.BROWSER_VIEWER_URL = "http://private-viewer.invalid"
    settings.BROWSER_VIEWER_KEY = "viewer-secret-used-for-unit-tests-only"
    settings.OFFERUP_VIEWER_ENABLED = True
    owner_client.force_login(owner)
    monkeypatch.setattr("resale.workflow_inbox_views.notify_worker", lambda: None)
    account = BrowserWorkflowAccount.objects.create(owner=owner, marketplace="offerup", label="Seller")
    path = reverse("offerup_inbox", args=[account.pk])
    assert b"Record read permission" in owner_client.get(path).content
    data = {**MAPPING, "action": "save"}
    assert owner_client.post(path, data).status_code == 302
    assert not BrowserInboxConfig.objects.exists()
    BrowserPermissionAttestation.objects.create(account=account, action="inbox", granted=True, recorded_by=owner)
    state = {"cookies": [], "origins": []}
    save_session(account, state, remote_identity=PROFILE)
    assert owner_client.post(path, {**data, "threads": "*"}).status_code == 400
    assert owner_client.post(path, data).status_code == 302
    config = BrowserInboxConfig.objects.get(account=account)
    assert config.profile == PROFILE and Operation.objects.count() == 1

    def read_inbox(key, action, request):
        assert action == "inbox" and request["storage"] == state and request["profile"] == PROFILE
        return {"conversations": [{"id": "c1", "subject": "Fixture item", "messages": [{
            "id": "m1", "body": "<img src=x> Still available?", "sent_at": "2026-11-23T11:00:00Z",
        }]}]}

    monkeypatch.setattr("resale.workflow_inbox.viewer_request", read_inbox)
    first = Operation.objects.get()
    run_operation.apply(args=[str(first.pk)], throw=True)
    first.refresh_from_db()
    config.refresh_from_db()
    assert first.state == "verified" and config.state == "synced"
    assert "conversations" not in first.payload
    assert config.last_synced_at and config.next_sync_at > config.last_synced_at
    thread = Thread.objects.get(browser_account=account)
    assert thread.messages.count() == 1
    conversation = reverse("thread", args=[thread.pk])
    assert b"&lt;img src=x&gt;" in owner_client.get(conversation).content

    outsider = Client()
    outsider.force_login(django_user_model.objects.create_user("other-inbox-owner"))
    assert outsider.get(conversation).status_code == 404
    assert outsider.get(path).status_code == 404

    past = timezone.now() - timedelta(minutes=32)
    Operation.objects.filter(pk=first.pk).update(created_at=past)
    BrowserInboxConfig.objects.filter(pk=config.pk).update(next_sync_at=past)
    schedule_browser_inboxes.apply(throw=True)
    schedule_browser_inboxes.apply(throw=True)
    second = Operation.objects.exclude(pk=first.pk).get()
    run_operation.apply(args=[str(second.pk)], throw=True)
    assert thread.messages.count() == 1
    account.browser_session.delete()
    Operation.objects.filter(pk=second.pk).update(created_at=past)
    BrowserInboxConfig.objects.filter(pk=config.pk).update(next_sync_at=past)
    schedule_browser_inboxes.apply(throw=True)
    config.refresh_from_db()
    assert config.state == "paused" and config.next_sync_at is None and "Reconnect" in config.notice
    assert Operation.objects.count() == 2
