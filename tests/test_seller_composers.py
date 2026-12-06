import asyncio
import os
from base64 import b64decode, b64encode
from pathlib import Path

import pytest
from django.test import Client
from django.urls import reverse

from deploy.browser_egress import Relay
from deploy.seller_composer import ComposerError, SellerComposer
from deploy.viewer_policy import SELLER_COMPOSERS
from resale.channels import GUIDED
from resale.models import BrowserWorkflowAccount, ListingState, OperationKind, OperationState
from tests.test_guided_marketplaces import start_handoff
from tests.test_workflow import priced, reviewed


@pytest.mark.django_db
@pytest.mark.parametrize("channel", GUIDED)
def test_composer_viewer_uses_only_the_selected_approved_listing(owner_client, priced, channel, settings, monkeypatch):
    settings.BROWSER_VIEWER_URL = "http://private-viewer.invalid"
    settings.BROWSER_VIEWER_KEY = "composer-test-key-with-at-least-32-characters"
    settings.COMPOSER_VIEWER_ENABLED = True
    setup = reverse("add_browser_account")
    params = {"marketplace": channel, "label": "My seller", "settings": "1"}
    owner_client.post(setup, params)
    assert not BrowserWorkflowAccount.objects.exists()
    owner_client.post(setup, {**params, "composer_permission": "on"})
    account = BrowserWorkflowAccount.objects.get()
    editor = reverse("browser_listing_setup", args=[account.pk])
    labels = {"title": "Title", "body": "Description", "price": "Price"}
    assert owner_client.post(editor, labels).url == editor
    assert b'data-marketplace-mode="composer"' in owner_client.get(reverse("detail", args=[priced.pk])).content
    start_handoff(owner_client, priced, [channel])
    listing = priced.listings.get()
    args = [account.pk]
    suffix = f"?listing={listing.pk}"
    browser = reverse("interactive_viewer", args=args) + suffix
    start = reverse("open_viewer", args=args) + suffix
    control = reverse("viewer_control", args=args)
    calls = []

    def viewer(key, action, payload=None):
        calls.append((key, action, payload))
        return {"image": "/9j/", "verified": False}

    monkeypatch.setattr("resale.workflow_viewer.viewer_request", viewer)
    assert browser.encode() in owner_client.get(reverse("progress", args=[priced.pk])).content
    assert owner_client.post(start).url == browser
    assert calls[-1][1:] == ("start", {"composer": channel})
    markup = owner_client.get(browser).content
    assert b"Attach approved photos" in markup and b"Verify and save session" not in markup
    assert Client().post(start).status_code == 302

    body = {"action": "composerfill", "field": "title", "value": "Unapproved client input"}
    assert owner_client.post(control, body, content_type="application/json").status_code == 404
    assert owner_client.post(control + suffix, body, content_type="application/json").status_code == 200
    assert calls[-1][1:] == ("composerfill", {"field": "title", "value": listing.draft.snapshot["title"]})
    fill_mapped = {"action": "composerfill", "field": "mapped"}
    assert owner_client.post(control + suffix, fill_mapped, content_type="application/json").status_code == 200
    assert calls[-1][2]["fields"] == {field: {"label": label, "value": listing.draft.snapshot[field]}
                                     for field, label in labels.items()}
    assert owner_client.post(control + suffix, {"action": "composerphotos"}, content_type="application/json").status_code == 200
    photos = calls[-1][2]["photos"]
    assert [photo["name"] for photo in photos] == ["photo-01.jpg"]
    assert b64decode(photos[0]["buffer"]).startswith(b"\xff\xd8\xff")
    listing.refresh_from_db()
    assert listing.state == ListingState.PENDING and not listing.remote_id
    assert listing.operations.get(kind=OperationKind.PUBLISH).state == OperationState.MANUAL
    owner_client.post(reverse("revoke_browser_account", args=args), {"settings": "1"})
    assert calls[-1][1] == "close"
    assert owner_client.get(browser).status_code == 404


@pytest.mark.parametrize("channel", GUIDED)
def test_local_composer_requires_matching_form_and_transfers_ordered_photos(channel, monkeypatch):
    playwright = pytest.importorskip("playwright.async_api")
    monkeypatch.setenv("SELLHUB_VIEWER_MARKETPLACE", channel)
    assert Relay.allows(SELLER_COMPOSERS[channel].split("/")[2])
    assert not Relay.allows("api.depop.com" if channel != "depop" else "www.vinted.com")
    assert not Relay.allows("localhost")
    assert not Relay.allows("vinted.com.example.test")

    async def scenario():
        async with playwright.async_playwright() as runner:
            browser = await runner.chromium.launch(executable_path=os.getenv("SELLHUB_BROWSER_PATH"))
            page = await browser.new_page()
            composer = SellerComposer(channel)
            composer.bind(page)
            markup = """<label>Title <input></label><label>Description <textarea></textarea></label>
            <label>Price <input type="number"></label><label>Photo files <input type="file" multiple></label>
            <button onclick="document.querySelector('[type=file]').click()">Add photos</button>
            <label>Password <input type="password"></label>
            <button onclick="window.posted=true">Publish</button>"""
            await page.route("**/*", lambda route: route.fulfill(body=markup, content_type="text/html"))
            url = SELLER_COMPOSERS[channel]
            await page.goto(url + "?fixture=1")
            await page.get_by_label("Title").focus()
            with pytest.raises(ComposerError, match="security prompt"):
                await composer.fill(page, "title", "Approved title")
            await page.get_by_label("Password").evaluate("(element) => element.remove()")
            await composer.fill(page, "title", "Approved title")
            fields = {"title": {"label": "Title", "value": "Mapped title"},
                      "body": {"label": "Description", "value": "One line\nAnother line"},
                      "price": {"label": "Price", "value": "75.00"}}
            with pytest.raises(ComposerError, match="price field"):
                await composer.fill_mapped(page, {**fields, "price": {"label": "Unknown", "value": "75.00"}})
            assert await page.get_by_label("Title").input_value() == "Approved title"
            await composer.fill_mapped(page, fields)
            assert await page.get_by_label("Title").input_value() == "Mapped title"
            assert await page.get_by_label("Description").input_value() == "One line\nAnother line"
            image = Path(__file__).with_name("fixtures") / "cymbal.jpg"
            photos = [{"name": f"photo-{i:02}.jpg", "buffer": b64encode(image.read_bytes()).decode()} for i in (1, 2)]
            with pytest.raises(ComposerError, match="Add photos"):
                await composer.upload(page, photos)
            async with page.expect_file_chooser():
                await page.get_by_role("button", name="Add photos").click()
            await composer.upload(page, photos)
            names = await page.get_by_label("Photo files").evaluate("(input) => Array.from(input.files, f => f.name)")
            assert names == ["photo-01.jpg", "photo-02.jpg"]
            assert await page.evaluate("Boolean(window.posted)") is False
            with pytest.raises(ComposerError, match="already started"):
                await composer.upload(page, photos)
            origin = url.split("/", 3)[:3]
            await page.goto("/".join(origin) + "/login")
            with pytest.raises(ComposerError, match="new listing form"):
                await composer.fill(page, "title", "Another title")
            await browser.close()

    asyncio.run(scenario())
