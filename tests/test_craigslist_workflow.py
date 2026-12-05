import asyncio
import os
from base64 import b64decode
from pathlib import Path
from urllib.parse import parse_qs

import pytest
from django.urls import reverse

from deploy.browser_egress import Relay
from deploy.craigslist_page import CraigslistPageError, add_photos, select_condition, seller_fingerprint
from deploy.viewer_policy import CRAIGSLIST_ACCOUNT, craigslist_listing
from resale.drafts import craigslist_details
from resale.models import BrowserPermissionAttestation, BrowserWorkflowAccount, Item, ItemStatus, Listing, ListingDraft, ListingState, Operation, OperationKind, OperationState
from resale.workflow_sessions import save_session
from resale.workflow_viewer import ViewerError
from tests.test_workflow import priced, reviewed


EMAIL = "seller@example.test"
IDENTITY = seller_fingerprint(EMAIL)
PUBLIC = "https://seattle.craigslist.org/see/ele/d/auburn-approved-item/1234567890.html"
REMOTE = "1234567890"


def classic_images_form(count=0, action=""):
    return f"""<p>Draft images <span class="imgcount">{count}</span></p>
        <form class="add" action="{action}" method="post" enctype="multipart/form-data">
          <input id="classic-file-input" name="file" type="file" multiple onchange="this.form.submit()">
        </form><a href="?modern=1">Use modern image uploader</a>
        <form action="preview" method="post"><button>done with images</button></form>"""


def test_craigslist_relay_and_listing_boundaries(monkeypatch):
    monkeypatch.setenv("SELLHUB_VIEWER_MARKETPLACE", "craigslist")
    assert Relay.allows("accounts.craigslist.org")
    assert Relay.allows("images.craigslist.org")
    assert not Relay.allows("offerup.com")
    assert not Relay.allows("craigslist.org.example.test")
    assert craigslist_listing(PUBLIC + "?updated=1#top") == (REMOTE, PUBLIC)
    for candidate in (PUBLIC.replace("seattle", "post"), PUBLIC.replace("https:", "http:"),
                      PUBLIC.replace(".org/", ".org.example.test/"), "https://accounts.craigslist.org/login/home"):
        assert craigslist_listing(candidate) is None


def test_craigslist_details_default_to_verified_facts_and_preserve_overrides():
    item = Item(facts={"brand": "Western Digital", "part_number": "WD4005FBX"}, condition="Used (Good)")
    details = craigslist_details(item, {"manufacturer": "", "model_number": "", "condition_code": ""})
    assert details["manufacturer"] == "Western Digital"
    assert details["model_number"] == "WD4005FBX"
    assert details["condition_code"] == "good"
    assert details["dimensions"] == ""
    details = craigslist_details(item, {"model_number": "Seller-approved model", "condition_code": "fair"})
    assert details["model_number"] == "Seller-approved model"
    assert details["condition_code"] == "fair"
    item.condition = "Used; no obvious external damage visible"
    assert craigslist_details(item, {})["condition_code"] == ""


def test_craigslist_condition_uses_the_visible_widget_and_confirms_the_submitted_value():
    api = pytest.importorskip("playwright.async_api")

    async def exercise():
        async with api.async_playwright() as playwright:
            browser = await playwright.chromium.launch(executable_path=os.getenv("SELLHUB_BROWSER_PATH"))
            page = await browser.new_page(offline=True)
            await page.set_content("""
                <label for="ui-id-1-button">
                  <span>condition</span><span hidden>• autofilled</span>
                  <select name="condition" id="ui-id-1" hidden>
                    <option value="">-</option><option value="20">like new</option><option value="40">good</option>
                  </select><span id="ui-id-1-button" role="combobox" tabindex="0" aria-owns="ui-id-1-menu">-</span>
                </label>
                <ul role="listbox"><li role="option">like new</li></ul>
                <ul id="ui-id-1-menu" role="listbox" hidden>
                  <li role="option" data-value="20">like new</li><li role="option" data-value="40">good</li>
                </ul>
                <script>
                  const control = document.getElementById("ui-id-1-button");
                  const menu = document.getElementById("ui-id-1-menu");
                  control.onclick = () => { menu.hidden = false; };
                  menu.onclick = ({ target }) => {
                    control.textContent = target.textContent;
                    if (target.dataset.value === "20") {
                      document.querySelector("select[name=condition]").value = target.dataset.value;
                    }
                    menu.hidden = true;
                  };
                </script>
            """)
            await select_condition(page, "like new")
            assert await page.locator("select[name=condition]").input_value() == "20"
            with pytest.raises(CraigslistPageError, match="did not select the approved condition"):
                await select_condition(page, "good")
            await browser.close()

    asyncio.run(exercise())


def test_craigslist_viewer_commands_against_local_browser_fixture():
    api = pytest.importorskip("playwright.async_api")
    from deploy.browser_viewer import Viewer, ViewerError as PrivateViewerError

    async def exercise():
        async with api.async_playwright() as playwright:
            browser = await playwright.chromium.launch(executable_path=os.getenv("SELLHUB_BROWSER_PATH"))
            context = await browser.new_context(offline=True)
            page = await context.new_page()
            viewer = Viewer(context, page, "", "", IDENTITY)
            seller = EMAIL
            linked_url = PUBLIC
            details_page = "https://post.craigslist.org/example/details"
            photos_page = "https://post.craigslist.org/example/images"
            preview_page = "https://post.craigslist.org/example/preview"
            done_page = "https://post.craigslist.org/example/done"
            form = '<input id="PostingTitle"><textarea id="PostingBody"></textarea><input id="price">'
            active = '<h1 class="postingtitle"><span id="titletextonly">Approved item</span> <span class="price">$150</span></h1>'
            def publish_form(position):
                return (f'<form id="publish_{position}" action="/example/done" method="post">'
                        '<input type="hidden" name="continue" value="yes">'
                        '<button name="go" value="Continue">publish</button></form>')

            preview = (publish_form("top") + active + '<div id="postingbody">Approved description</div>'
                       '<div id="thumbs"><img src="/imagepreview/one_50x50c.jpg"></div>'
                       '<div class="gallery"><img src="/imagepreview/one_600x450.jpg"></div>'
                       + publish_form("bottom"))
            status, listing = 200, active
            publishes = []
            uploads = []

            async def fixture(route):
                url = route.request.url
                if url == CRAIGSLIST_ACCOUNT:
                    body = f'<header>{seller}<a href="/logout">log out</a></header><a href="{linked_url}">Approved item</a>'
                elif url == done_page:
                    publishes.append(route.request.method)
                    body = f'<a href="{PUBLIC}">Approved item</a>'
                elif url == photos_page:
                    if route.request.method == "POST":
                        uploads.append(route.request.post_data_buffer)
                    body = classic_images_form(2 if uploads else 0)
                else:
                    body = {details_page: form, PUBLIC: listing, preview_page: preview}.get(url, "")
                await route.fulfill(status=status if url == PUBLIC else 200, content_type="text/html", body=body)

            await context.route("**/*", fixture)
            await page.goto(details_page)
            values = {"title": "Approved item", "description": "Approved description", "price": "150"}
            with pytest.raises(CraigslistPageError, match="Verify the Craigslist seller"):
                await viewer.command("clfill", {"values": values})
            assert (await viewer.command("verify", {}))["identity"] == IDENTITY
            await viewer.command("clfill", {"values": values})
            assert await page.locator("#PostingTitle").input_value() == values["title"]
            assert await page.locator("#PostingBody").input_value() == values["description"]
            assert await page.locator("#price").input_value() == "150"
            await page.goto(photos_page)
            photos = [{"name": "cover.jpg", "buffer": "AQID"}, {"name": "detail.jpg", "buffer": "BAUG"}]
            await viewer.command("clphotos", {"photos": photos})
            assert len(uploads) == 1 and await page.locator(".imgcount").inner_text() == "2"
            with pytest.raises(CraigslistPageError, match="already has images"):
                await add_photos(page, photos, require_empty=True)
            assert len(uploads) == 1
            verify = {"url": PUBLIC, "title": values["title"], "price": values["price"]}
            seller = "other@example.test"
            with pytest.raises(CraigslistPageError, match="expected seller email"):
                await viewer.command("clverify", verify)
            seller, linked_url = EMAIL, PUBLIC.replace(REMOTE, "9876543210")
            with pytest.raises(CraigslistPageError, match="missing from this Craigslist seller dashboard"):
                await viewer.command("clverify", verify)
            linked_url = PUBLIC
            with pytest.raises(CraigslistPageError, match="approved title and price"):
                await viewer.command("clverify", {**verify, "price": "175"})
            assert await viewer.command("clverify", verify) == {"state": "active", "remote_id": REMOTE, "url": PUBLIC}
            status, listing = 404, "<h1>Page not found</h1>"
            with pytest.raises(CraigslistPageError, match="did not confirm removal"):
                await viewer.command("clended", {"url": PUBLIC})
            status, listing = 410, "<h1>This posting has been deleted by its author.</h1>"
            assert await viewer.command("clended", {"url": PUBLIC}) == {"state": "ended", "remote_id": REMOTE, "url": PUBLIC}
            assert page.url == photos_page
            viewer.craigslist_preparation = ((42, "Tacoma / Pierce", "Electronics", page), details_page)
            capture = {"draft": 42, "values": values, "photo_count": 1}
            review = await viewer.command("capturereview", capture)
            assert not review["ready"]
            assert b64decode((await viewer.command("reviewimage", review))["image"]).startswith(b"\xff\xd8")
            with pytest.raises(PrivateViewerError, match="Complete the map and photo steps"):
                await viewer.command("clpublish", review)
            await page.goto(preview_page)
            review = await viewer.command("capturereview", capture)
            assert review["ready"]
            screenshot = await viewer.command("reviewimage", review)
            assert b64decode(screenshot["image"]).startswith(b"\xff\xd8")
            assert not publishes
            await page.locator("#postingbody").evaluate("(body) => body.style.color = 'red'")
            with pytest.raises(PrivateViewerError, match="marketplace preview changed"):
                await viewer.command("clpublish", review)
            assert not publishes
            hidden = page.locator("#publish_bottom input[name=continue]")
            await hidden.evaluate("(input) => input.value = 'no'")
            review = await viewer.command("capturereview", capture)
            assert not review["ready"] and "different Publish controls" in review["message"]
            await hidden.evaluate("(input) => input.value = 'yes'")
            review = await viewer.command("capturereview", capture)
            assert await viewer.command("clpublish", review) == {"remote_id": REMOTE, "url": PUBLIC}
            assert publishes == ["POST"]
            await browser.close()

    asyncio.run(exercise())


def test_craigslist_staging_resumes_the_same_draft_through_image_upload(monkeypatch):
    api = pytest.importorskip("playwright.async_api")
    from deploy.browser_viewer import Viewer

    base = "https://post.craigslist.org/staging/"
    photo_url = "https://images.craigslist.org/approved_300x300.jpg"
    opens, submissions = [], []
    upload_action = "other-draft"

    async def open_details(page, fingerprint, subarea, category):
        opens.append(category)
        await page.goto(base + "details")

    monkeypatch.setattr("deploy.browser_viewer.open_posting_form", open_details)
    pages = {
        CRAIGSLIST_ACCOUNT: f'<header>{EMAIL}<a href="/logout">log out</a></header>',
        base + "details": """<form action="map" method="post">
            <input id="PostingTitle"><textarea id="PostingBody"></textarea><input id="price">
            <input name="postal"><fieldset><legend>reply options</legend><span>CL mail relay</span>
              <label><input type="checkbox">CL chat</label></fieldset><button>continue</button></form>""",
        base + "map": """<div class="leaflet-container">Location preview</div><form action="photos" method="post">
            <input type="hidden" name="postal" value="98002"><label for="postal">ZIP code</label>
            <input id="postal" name="visible_postal" value="98002"><input type="submit" value="continue"></form>""",
        base + "photos": """<form class="add" method="post" enctype="multipart/form-data">
            <input id="classic-file-input" name="file" type="file" multiple></form>
            <a id="classic" href="?classic=1" hidden>Use classic image uploader</a>
            <form action="preview" method="post"><button>done with images</button></form>
            <script>setTimeout(() => {
                document.querySelector("form.add").remove();
                document.querySelector("#classic").hidden = false;
            }, 300);</script>""",
        base + "preview": f"""<h1 class="postingtitle"><span id="titletextonly">Approved item</span>
            <span class="price">$150</span></h1><div id="postingbody">Approved description</div>
            <div id="thumbs"><img src="{photo_url}"></div>
            <form action="publish" method="post"><button>publish</button></form>""",
    }

    async def fixture(route):
        url = route.request.url
        if url == photo_url:
            return await route.fulfill(path=Path(__file__).parent / "fixtures" / "cymbal.jpg", content_type="image/jpeg")
        if route.request.method == "POST":
            submissions.append(url)
        if url == base + "photos?classic=1":
            count = 1 if route.request.method == "POST" else 0
            return await route.fulfill(body=classic_images_form(count, upload_action),
                                       content_type="text/html")
        await route.fulfill(status=200 if url in pages else 404, body=pages.get(url, ""), content_type="text/html")

    async def exercise():
        nonlocal upload_action
        async with api.async_playwright() as playwright:
            browser = await playwright.chromium.launch(executable_path=os.getenv("SELLHUB_BROWSER_PATH"))
            context = await browser.new_context(offline=True)
            await context.route("**/*", fixture)
            page = await context.new_page()
            viewer = Viewer(context, page, "", "", IDENTITY)
            await viewer.command("verify", {})
            values = {"title": "Approved item", "description": "Approved description", "price": "150", "zip_code": "98391"}
            stage = {"draft": 42, "subarea": "Tacoma / Pierce", "category": "Electronics", "values": values,
                     "photos": [{"name": "approved.jpg", "buffer": "AQID"}]}
            with pytest.raises(CraigslistPageError, match="Confirm the map location"):
                await viewer.command("clstage", stage)
            assert page.url == base + "map"
            assert submissions == [base + "map"]
            await page.locator("#postal").fill("98391")
            with pytest.raises(CraigslistPageError, match="classic upload form for this draft"):
                await viewer.command("clstage", stage)
            assert page.url == base + "photos?classic=1"
            assert submissions == [base + "map", base + "photos"]
            upload_action = ""
            await page.reload()
            await viewer.command("clstage", stage)
            assert opens == ["Electronics"]
            assert submissions == [base + step for step in ("map", "photos", "photos?classic=1", "preview")]
            assert page.url == base + "preview"
            review = await viewer.command("capturereview", {"draft": 42, "values": values, "photo_count": 1})
            assert review["review"]
            await browser.close()

    asyncio.run(exercise())


@pytest.mark.parametrize("sale_fields", [
    ("make", "model_number", "size"),
    ("sale_manufacturer", "sale_model", "sale_size"),
], ids=["legacy-fields", "sale-attributes"])
def test_craigslist_preparation_selects_exact_wizard_options_and_fills_the_review_form(sale_fields, monkeypatch):
    api = pytest.importorskip("playwright.async_api")
    from deploy.browser_viewer import Viewer
    manufacturer, model, size = sale_fields

    async def advance(page, values, photos):
        assert await page.locator(f"#{manufacturer}").input_value() == values["manufacturer"]
        assert await page.locator(f"#{model}").input_value() == values["model_number"]

    monkeypatch.setattr("deploy.browser_viewer.advance_to_review", advance)

    async def exercise():
        async with api.async_playwright() as playwright:
            browser = await playwright.chromium.launch(executable_path=os.getenv("SELLHUB_BROWSER_PATH"))
            context = await browser.new_context(offline=True)
            page = await context.new_page()
            viewer = Viewer(context, page, "", "", IDENTITY)
            post = "https://post.craigslist.org/example/"
            submissions = []
            pages = {
                CRAIGSLIST_ACCOUNT: f'<header>{EMAIL}<a href="/logout">log out</a></header>'
                                    f'<a href="{post}area" target="_blank">make new post</a>',
                post + "area": '''<b>choose the location that fits best:</b>
                    <form action="type" method="post" onsubmit="event.preventDefault(); setTimeout(() => this.submit(), 350)">
                    <label><input name="area" type="radio" value="sea" checked>Seattle</label>
                    <label><input name="area" type="radio" value="tac">Tacoma / Pierce</label>
                    <input type="submit" value="continue"></form>''',
                post + "type": '''<div><b>what type of <span>posting</span> is this:</b> (see <a>prohibited</a>)</div>
                    <form action="category" method="post" onsubmit="event.preventDefault(); setTimeout(() => this.submit(), 350)">
                    <label><input name="type" type="radio" value="dealer" checked>for sale by dealer</label>
                    <label><input name="type" type="radio" value="owner">for sale by owner</label>
                    <button>continue</button></form>''',
                post + "category": '''<b>please choose a category:</b>
                    <form action="details" method="post" onsubmit="event.preventDefault(); setTimeout(() => this.submit(), 350)">
                    <label><input name="category" type="radio" value="parts" checked>computer parts</label>
                    <label><input name="category" type="radio" value="ele">electronics</label>
                    <button>continue</button></form>''',
                post + "details": f'''<form action="publish" method="post">
                    <input id="PostingTitle"><textarea id="PostingBody"></textarea><input id="price">
                    <label>ZIP code <input name="postal"></label>
                    <span>make / manufacturer</span><input name="{manufacturer}" id="{manufacturer}" hidden>
                    <span>model name / number</span><input name="{model}" id="{model}" hidden>
                    <script>setTimeout(() => {{
                        document.querySelector('#{manufacturer}').hidden = false;
                        document.querySelector('#{model}').hidden = false;
                    }}, 350)</script>
                    <span>size / dimensions</span><input name="{size}" id="{size}">
                    <label>condition <select name="condition"><option value="">-</option>
                        <option value="excellent">excellent</option><option value="good">good</option></select></label>
                    <fieldset><legend>reply options</legend>
                        <div>✓ CL mail relay <a href="/help">[?]</a></div>
                        <label><input type="checkbox" name="chat">CL chat <small>chat on the web</small></label>
                        <label><input type="checkbox" name="phone" checked>publish phone number</label>
                    </fieldset><button>continue</button></form>''',
            }

            async def fixture(route):
                request = route.request
                if request.method == "POST":
                    submissions.append((request.url, parse_qs(request.post_data)))
                await route.fulfill(status=200 if request.url in pages else 404, content_type="text/html; charset=utf-8",
                                    body=pages.get(request.url, ""))

            await context.route("**/*", fixture)
            await page.goto(CRAIGSLIST_ACCOUNT)
            await viewer.command("verify", {})
            values = {"title": "Approved disk", "description": "Approved description", "price": "100",
                      "zip_code": "98391", "manufacturer": "Western Digital", "model_number": "WD4005FZBX",
                      "condition_code": "good", "dimensions": ""}
            preparation = {"draft": 1, "subarea": "Tacoma / Pierce", "category": "Electronics", "values": values}
            await viewer.command("clstart", preparation)
            assert submissions == [(post + "type", {"area": ["tac"]}), (post + "category", {"type": ["owner"]}),
                                   (post + "details", {"category": ["ele"]})]
            assert page.url == post + "details"
            for selector, key in (("#PostingTitle", "title"), ("#PostingBody", "description"), ("#price", "price"),
                                  ("[name=postal]", "zip_code"), (f"#{manufacturer}", "manufacturer"),
                                  (f"#{model}", "model_number"), ("[name=condition]", "condition_code"),
                                  (f"#{size}", "dimensions")):
                assert await page.locator(selector).input_value() == values[key]
            assert await page.locator("[name=chat]").is_checked()
            assert not await page.locator("[name=phone]").is_checked()
            await page.locator("[name=condition]").evaluate('''field => {
                field.outerHTML = `<input role="combobox" aria-label="condition" readonly value="-"
                    onclick="setTimeout(() => document.getElementById('grades').hidden = false, 150)">
                    <div id="grades" role="listbox" hidden>
                    <button type="button" role="option"
                        onclick="document.querySelector('[role=combobox]').value = 'fair'; this.parentElement.hidden = true">Fair</button>
                    </div>`;
            }''')
            await viewer.command("clstage", {**preparation, "photos": [], "values": {
                **values, "manufacturer": "Western Digital Technologies", "dimensions": "10 x 8 x 2 in",
                "condition_code": "fair",
            }})
            assert await page.locator(f"#{manufacturer}").input_value() == "Western Digital Technologies"
            assert await page.locator(f"#{size}").input_value() == "10 x 8 x 2 in"
            assert await page.get_by_role("combobox", name="condition").input_value() == "fair"
            assert len(submissions) == 3
            with pytest.raises(CraigslistPageError, match="one exact match for Bellevue"):
                await viewer.command("clstart", {**preparation, "subarea": "Bellevue"})
            assert page.url == post + "area" and len(submissions) == 3
            await browser.close()

    asyncio.run(exercise())


@pytest.mark.django_db
def test_craigslist_keeps_publication_and_removal_unverified_when_readback_fails(owner_client, owner, priced,
                                                                               settings, monkeypatch):
    settings.CRAIGSLIST_VIEWER_ENABLED = True
    settings.BROWSER_VIEWER_URL = "http://viewer.test"
    settings.BROWSER_VIEWER_KEY = "b" * 32
    settings.SECRET_KEY = "test-only-local-encryption-key"
    owner_client.force_login(owner)
    account = BrowserWorkflowAccount.objects.create(owner=owner, marketplace="craigslist", label="Local seller")
    viewer = reverse("interactive_viewer", args=[account.pk])
    assert owner_client.get(viewer).status_code == 404
    permission = reverse("save_craigslist_permission", args=[account.pk])
    assert owner_client.post(permission, {"action": "publish", "confirm": "on"}).status_code == 302
    assert owner_client.post(permission, {"action": "end", "confirm": "on"}).status_code == 302

    calls = []

    def browser_request(key, action, data=None):
        calls.append((action, data))
        if action == "verify":
            return {"identity": IDENTITY, "storage": {"cookies": [{"value": "fixture-session"}]}}
        if action == "clverify":
            return {"state": "active", "remote_id": REMOTE, "url": PUBLIC}
        if action == "clended":
            raise ViewerError("Craigslist did not confirm removal")
        return {}

    monkeypatch.setattr("resale.workflow_viewer.viewer_request", browser_request)
    monkeypatch.setattr("resale.workflow_craigslist.viewer_request", browser_request)
    owner_client.post(reverse("open_viewer", args=[account.pk]), {"seller_email": EMAIL})
    assert calls[0] == ("start", {"craigslist_identity": IDENTITY})
    owner_client.post(reverse("save_viewer", args=[account.pk]))
    account.refresh_from_db()
    assert account.craigslist_identity == IDENTITY
    assert "fixture-session" not in account.browser_session.encrypted_state

    owner_client.post(reverse("generate", args=[priced.pk]))
    draft = ListingDraft.objects.get(item=priced, channel="craigslist")
    edit = reverse("edit_draft", args=[priced.pk, draft.pk])
    owner_client.post(edit, {"craigslist-title": "Approved item", "craigslist-body": "Approved description",
                            "craigslist-price": "150", "craigslist-local_market": "Auburn, WA",
                            "craigslist-category": "Electronics", "craigslist-shipping": "Local pickup"})
    owner_client.post(reverse("publish", args=[priced.pk]), {"draft": draft.pk})
    draft.refresh_from_db()
    assert draft.approved_at
    page = owner_client.get(reverse("craigslist_draft", args=[draft.pk]))
    assert b"Fill approved fields" in page.content
    assert b"Select Craigslist" in owner_client.get(reverse("detail", args=[priced.pk])).content
    prepare = reverse("craigslist_prepare", args=[draft.pk])
    owner_client.post(prepare, {"action": "start"})
    assert not any(action == "clstart" for action, _ in calls)
    draft.snapshot.update(subarea="Tacoma / Pierce", zip_code="98391")
    draft.save(update_fields=["snapshot"])
    response = owner_client.post(prepare, {"action": "start"}, follow=True)
    assert calls[-1][0] == "clstart"
    assert calls[-1][1]["values"]["manufacturer"] == "Zildjian"
    assert calls[-1][1]["values"]["model_number"] == "A Custom"
    assert not calls[-1][1]["values"]["condition_code"]
    assert b"Review these fields for your Craigslist listing when applicable. Craigslist condition" in response.content
    owner_client.post(prepare, {"action": "save_start", "subarea": "Tacoma / Pierce", "zip_code": "98391",
                                "manufacturer": "Western Digital", "model_number": "WD4005FZBX", "condition_code": "good"})
    assert calls[-1] == ("clstart", {"draft": draft.pk, "subarea": "Tacoma / Pierce", "category": "Electronics",
                                     "values": {"title": "Approved item", "description": "Approved description",
                                                "price": "150", "zip_code": "98391", "manufacturer": "Western Digital",
                                                "model_number": "WD4005FZBX", "dimensions": "", "condition_code": "good"}})
    owner_client.post(prepare, {"action": "start"})
    assert calls[-1] == calls[-2]
    owner_client.post(prepare, {"action": "photos"})
    assert calls[-1][0] == "clphotos" and calls[-1][1]["photos"][0]["name"] == "photo-01.jpg"

    register = reverse("craigslist_register", args=[draft.pk])
    owner_client.post(register, {"url": "https://post.craigslist.org/manage/123"})
    assert not Listing.objects.exists()
    assert calls[-1][0] == "clphotos"
    owner_client.post(register, {"url": PUBLIC})
    listing = Listing.objects.get(channel="craigslist")
    assert listing.state == ListingState.ACTIVE and listing.verification_source == "marketplace"
    sale = owner_client.post(reverse("mark_sold", args=[priced.pk]), {"channel": "craigslist", "price": "150"})
    assert b"Verify Craigslist removal" in owner_client.get(sale.url).content
    end = reverse("craigslist_end", args=[listing.pk])
    owner_client.post(end)
    listing.refresh_from_db()
    assert listing.state == ListingState.MANUAL
    monkeypatch.setattr("resale.workflow_craigslist.viewer_request", lambda *args: {
        "state": "ended", "remote_id": REMOTE, "url": PUBLIC,
    })
    owner_client.post(end)
    listing.refresh_from_db()
    assert listing.state == ListingState.ENDED and listing.verification_source == "marketplace"
    assert listing.operations.get(kind=OperationKind.END).state == OperationState.VERIFIED
    priced.refresh_from_db()
    assert priced.status == ItemStatus.SOLD_CLOSED


@pytest.mark.django_db
def test_selected_craigslist_requires_its_screenshot_and_verified_readback(owner, owner_client, priced, settings, monkeypatch):
    settings.SECRET_KEY = "private-craigslist-review-fixture-key-for-encrypted-sessions"
    owner_client.force_login(owner)
    settings.BROWSER_VIEWER_URL = "http://private-viewer.invalid"
    settings.BROWSER_VIEWER_KEY = "private-viewer-key-for-fixture-only"
    settings.CRAIGSLIST_VIEWER_ENABLED = True
    account = BrowserWorkflowAccount.objects.create(owner=owner, marketplace="craigslist", label="Seller",
        craigslist_identity=IDENTITY, listing_defaults={"category": "Electronics", "local_market": "Seattle",
                                                        "subarea": "Tacoma / Pierce", "zip_code": "98391"})
    BrowserPermissionAttestation.objects.create(account=account, action="publish", granted=True, recorded_by=owner)
    save_session(account, {"cookies": [], "origins": []}, remote_identity=IDENTITY)
    session = owner_client.session
    session["marketplace_viewers"] = {"craigslist": {"account": account.pk, "id": "fixture-viewer", "profile": IDENTITY}}
    session.save()
    calls = []
    stale = False

    def viewer(key, action, data=None):
        assert key == "fixture-viewer"
        calls.append(action)
        if action == "checkreview" and stale:
            raise ViewerError("The marketplace preview changed.")
        return {
            "capturereview": {"review": "fixture-review", "ready": True, "message": ""},
            "reviewimage": {"image": "/9j/"},
            "clpublish": {"remote_id": REMOTE, "url": PUBLIC},
            "clverify": {"remote_id": REMOTE, "url": PUBLIC, "state": "active"},
        }.get(action, {})

    monkeypatch.setattr("resale.listing_review.viewer_request", viewer)
    monkeypatch.setattr("resale.workflow_craigslist.viewer_request", viewer)
    monkeypatch.setattr("resale.tasks.notify_worker", lambda: None)
    item_arg = [priced.pk]
    assert owner_client.post(reverse("preview_selected", args=item_arg), {"marketplace": "craigslist"}).url.endswith("?prepare=1")
    draft = ListingDraft.objects.get(item=priced, channel="craigslist")
    assert draft.snapshot["photo_ids"] == list(priced.photos.values_list("pk", flat=True))
    assert draft.snapshot["manufacturer"] == "Zildjian"
    publish = reverse("publish_review", args=item_arg)
    owner_client.post(publish)
    assert not calls and not Listing.objects.exists()
    channel_args = [priced.pk, "craigslist"]
    popup = owner_client.get(reverse("listing_review", args=item_arg))
    assert reverse("interactive_viewer", args=[account.pk]).encode() in popup.content
    assert b"Refresh preview" in popup.content and b"Prepare and capture" not in popup.content
    refreshed = owner_client.post(reverse("capture_listing_review", args=channel_args), {"background": "1"}).json()
    assert refreshed["ready"] and refreshed["image"].endswith("?v=fixture-review")
    image = owner_client.get(reverse("listing_review_image", args=channel_args))
    assert image.content == b"\xff\xd8\xff" and "no-store" in image["Cache-Control"]
    stale = True
    owner_client.post(publish)
    assert "clpublish" not in calls and not Listing.objects.exists()
    stale = False
    assert owner_client.post(publish).url == reverse("dashboard")
    op = Operation.objects.get(kind="publish")
    assert op.next_at and not Listing.objects.exists()
    assert b"Verification of Craigslist post in progress" in owner_client.get(
        reverse("progress", args=item_arg),
    ).content
    from resale.tasks import run_operation

    def check_listing(key, action, data):
        assert action == "listingstatus" and data["identity"] == IDENTITY
        assert data["target"]["remote_id"] == REMOTE
        return {"remote_id": REMOTE, "url": PUBLIC, "state": "active"}

    monkeypatch.setattr("resale.workflow_verification.viewer_request", check_listing)
    run_operation.run(str(op.pk))
    listing = Listing.objects.get()
    assert listing.remote_id == REMOTE and listing.state == ListingState.ACTIVE
    assert listing.operations.get().state == OperationState.VERIFIED
    assert b'aria-label="Active marketplaces"' in owner_client.get(reverse("dashboard")).content
    owner_client.post(publish)
    assert calls.count("clpublish") == 1
