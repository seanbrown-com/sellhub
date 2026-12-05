import asyncio
import json
import os

import pytest
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from deploy.offerup_page import OfferUpPageError, pick_form_label, prepare_listing, submit_listing, verify_listing, verify_status
from resale.models import BrowserPermissionAttestation, BrowserWorkflowAccount, Listing, ListingDraft, Operation, OperationState
from resale.operations import mark_sold
from resale.workflow_viewer import ViewerError
from resale.workflow_sessions import save_session
from tests.test_workflow import priced, reviewed


PROFILE = "https://offerup.com/p/123"
ITEM_URL = "https://offerup.com/item/detail/0243d320-9a18-4cc4-ba7a-77bf80b5bb29"
POSTING_CITY = "Auburn, WA"


def test_offerup_form_preparer_and_readback_against_controlled_page():
    api = pytest.importorskip("playwright.async_api")

    async def test():
        async with api.async_playwright() as tools:
            browser = await tools.chromium.launch(executable_path=os.getenv("SELLHUB_BROWSER_PATH"))
            context = await browser.new_context(offline=True, service_workers="block")
            page = await context.new_page()
            form = """
            <main>
              <label>Title <input id="background-title"></label>
              <div role="dialog">
                <h2>Post an item</h2>
                <p id="photo-count">0 / 12 Photos</p>
                <form method="post">
                  <span id="title-caption">Title</span><input id="title" aria-labelledby="title-caption">
                  <textarea placeholder="Describe your item"></textarea>
                  <label>Price <input type="tel" oninput="this.value = '$' + this.value"></label>
                  <label for="photos" style="display:block;width:50px;height:20px;background:grey"></label>
                  <input type="file" id="photos" hidden
                         onchange="document.getElementById('photo-count').textContent = this.files.length + ' / 12 Photos'">
                  <div data-testid="PostItemForm.LocationField"><label>Location</label><p>Auburn, WA</p></div>
                  <button hidden>Post item</button><button>Continue</button>
                </form>
              </div>
            </main>
            """
            item = """<h1>Approved title</h1><p aria-label="Listing price">$125.00</p><a href="/p/123">Seller</a>
            <p aria-label="Availability">Archived</p>"""
            posts = []
            status = 200

            async def route(handler):
                if handler.request.method != "GET":
                    posts.append(handler.request.url)
                    await handler.abort()
                else:
                    await handler.fulfill(status=status, content_type="text/html",
                                          body=item if handler.request.url == ITEM_URL else form)

            await context.route("**/*", route)
            await page.goto("https://offerup.com/")
            for selector, label in [
                ("#title", "Title"), ("#title-caption", "Title"), ("textarea", "Placeholder: Describe your item"),
                ('label[for="photos"]', "Photo file input"),
            ]:
                box = await page.locator(selector).bounding_box()
                assert await pick_form_label(page, box["x"] + 3, box["y"] + 3) == label
            outside = await page.locator("#background-title").bounding_box()
            with pytest.raises(OfferUpPageError, match="inside the OfferUp posting form"):
                await pick_form_label(page, outside["x"] + 3, outside["y"] + 3)
            await prepare_listing(page, {"title": "Approved title", "description": "Approved copy", "price": "125.00"},
                                  {"title": "Title", "description": "Placeholder: Describe your item", "price": "Price",
                                   "photos": "Photo file input"},
                                  [{"name": "sample.jpg", "buffer": "AQID"}], POSTING_CITY)
            assert await page.locator("#photos").evaluate("(input) => input.files.length") == 1
            assert await page.locator("#background-title").input_value() == ""
            assert await page.get_by_label("Price").input_value() == "$125.00"
            await page.locator("#photos").set_input_files([])

            await page.locator("form").evaluate("""form => {
                const input = form.querySelector('#photos');
                input.accept = '.jpeg, image/png';
                input.multiple = true;
                form.insertAdjacentHTML('afterbegin', '<input type="file" id="videos" accept="video/*" hidden>');
            }""")
            fields = {"title": "Title", "description": "Placeholder: Describe your item", "price": "Price"}
            values = {"title": "Approved title", "description": "Approved copy", "price": "125.00"}
            files = [{"name": "approved-1.jpg", "buffer": "AQID"}, {"name": "approved-2.jpg", "buffer": "BAUG"}]
            with pytest.raises(OfferUpPageError, match="one visible description field for “Old description”"):
                await prepare_listing(page, values, {**fields, "description": "Old description"}, files, POSTING_CITY)
            assert await page.locator("#photo-count").inner_text() == "0 / 12 Photos"
            await prepare_listing(page, values, fields, files, POSTING_CITY)
            assert await page.locator("#photos").evaluate("input => [...input.files].map(file => file.name)") == [
                "approved-1.jpg", "approved-2.jpg",
            ]
            assert await page.locator("#videos").evaluate("input => input.files.length") == 0
            await page.locator("#photos").set_input_files([])
            await page.locator("main").evaluate("""main => main.insertAdjacentHTML('beforeend', `
                <form id="second-form">
                  <label>Title <input></label><textarea placeholder="Describe your item"></textarea>
                  <label>Price <input></label><input type="file" hidden>
                </form>
            `)""")
            with pytest.raises(OfferUpPageError, match="More than one OfferUp form matches"):
                await prepare_listing(page, values, fields, files, POSTING_CITY)
            await page.locator("#second-form").evaluate("form => form.remove()")
            await page.locator("#videos").evaluate("input => input.accept = 'image/*'")
            with pytest.raises(OfferUpPageError, match="More than one OfferUp upload field matches"):
                await prepare_listing(page, values, fields, files, POSTING_CITY)
            await page.locator("#photos").evaluate("input => { input.multiple = false; input.ariaLabel = 'Photos'; }")
            with pytest.raises(OfferUpPageError, match="accepts one photo at a time"):
                await prepare_listing(page, values, {**fields, "photos": "Photos"}, files, POSTING_CITY)
            await prepare_listing(page, values, {**fields, "photos": "Photos"}, files[:1], POSTING_CITY)
            assert await page.locator("#photos").evaluate("input => input.files.length") == 1
            assert not posts
            await page.goto(ITEM_URL)
            with pytest.raises(OfferUpPageError, match="Open the posting form in the OfferUp viewer"):
                await prepare_listing(page, values, fields, files, POSTING_CITY)
            assert (await verify_listing(page, PROFILE, "Approved title", "125", "Seller", "Listing price"))["url"] == ITEM_URL
            with pytest.raises(OfferUpPageError, match="seller"):
                await verify_listing(page, "https://offerup.com/p/456", "Approved title", "125", "Seller", "Listing price")
            with pytest.raises(OfferUpPageError, match="price"):
                await verify_listing(page, PROFILE, "Approved title", "100", "Seller", "Listing price")
            verified = await verify_status(page, PROFILE, ITEM_URL.split("/")[-1], "Seller", "Availability")
            assert verified["state"] == "ended"
            for status, code in [(429, "site_rate_limit"), (401, "auth_expired"), (403, "account_challenge")]:
                with pytest.raises(OfferUpPageError) as raised:
                    await verify_listing(page, PROFILE, "Approved title", "125", "Seller", "Listing price")
                assert raised.value.code == code
            await browser.close()

    asyncio.run(test())


def test_offerup_chooser_and_confirmed_submit(monkeypatch):
    api = pytest.importorskip("playwright.async_api")
    from deploy.browser_viewer import Viewer

    monkeypatch.setattr("deploy.offerup_page.PHOTO_CONFIRM_TIMEOUT", 2_000)

    async def test():
        async with api.async_playwright() as tools:
            browser = await tools.chromium.launch(executable_path=os.getenv("SELLHUB_BROWSER_PATH"))
            context = await browser.new_context(offline=True, service_workers="block")
            page = await context.new_page()
            submissions = []
            uploads = []
            signed_in_id = 123
            upload_status = 201
            form = """
              <div role="dialog" aria-label="Post an item">
                <form id="post" method="post" action="/post-test">
                  <p id="count">0 / 12 Photos</p>
                  <button type="button" onclick="selectPhotos()">Add photos</button>
                  <input type="file" id="unused" accept="image/*" hidden>
                  <label>Title <input name="title"></label>
                  <label>Description (Optional) <textarea name="description"></textarea></label>
                  <label>Price <input name="price" onblur="formatPrice(this)"></label>
                  <div data-testid="PostItemForm.LocationField">
                    <label>Location</label><p id="listing-city">Bellevue, WA</p>
                    <button type="button" onclick="openLocation()">Edit</button>
                    <input type="hidden" id="submitted-location" name="location" value="Bellevue, WA">
                  </div>
                </form>
                <button form="post" type="submit">Post item</button>
              </div>
              <dialog id="location-picker" aria-label="Set my location">
                <input id="location-search" role="combobox" aria-label="Search by city, state, or zip code"
                       oninput="showLocations(this.value)">
                <div id="location-options" role="listbox" hidden>
                  <button type="button" role="option" onclick="selectLocation('Bellevue, WA')">Bellevue, WA</button>
                  <button type="button" role="option" onclick="selectLocation('Auburn, WA')">98002 Auburn, WA</button>
                  <button type="button" role="option" onclick="selectLocation('Bonney Lake, WA')">Bonney Lake WA, USA</button>
                </div>
                <button type="button" onclick="applyLocation()">Apply</button>
              </dialog>
              <script>
                function openLocation() {
                  document.querySelector('#location-picker').showModal();
                }
                function showLocations(query) {
                  window.lastLocationQuery = query;
                  document.querySelector('#location-options').hidden = false;
                }
                function selectLocation(location) {
                  document.querySelector('#location-search').value = location;
                  document.querySelector('#location-options').hidden = true;
                }
                function applyLocation() {
                  const location = document.querySelector('#location-search').value;
                  document.querySelector('#listing-city').textContent = location;
                  document.querySelector('#submitted-location').value = location;
                  document.querySelector('#location-picker').close();
                }
                function formatPrice(input) {
                  const amount = Number(input.value.replace(/[$,]/g, ''));
                  input.value = new Intl.NumberFormat('en-US', {style: 'currency', currency: 'USD'}).format(amount);
                }
                function selectPhotos() {
                  const input = document.createElement('input');
                  input.type = 'file';
                  input.multiple = true;
                  input.hidden = true;
                  document.body.append(input);
                  input.addEventListener('change', async () => {
                    const response = await fetch('/photo-test', {method: 'POST', body: input.files[0]});
                    if (response.ok) document.querySelector('#count').textContent = input.files.length + ' / 12 Photos';
                  });
                  input.click();
                }
              </script>
            """

            async def route(handler):
                if handler.request.method == "POST" and handler.request.url.endswith("/photo-test"):
                    assert not viewer.read_only
                    uploads.append(handler.request.post_data_buffer)
                    await handler.fulfill(status=upload_status)
                elif handler.request.method == "POST":
                    submissions.append(handler.request.post_data)
                    await handler.fulfill(status=303, headers={"Location": ITEM_URL})
                else:
                    ref = f"User:{signed_in_id}"
                    state = {"ROOT_QUERY": {"me": {"__ref": ref}}, ref: {"__typename": "User", "id": signed_in_id}}
                    data = json.dumps({"props": {"pageProps": {"initialApolloState": state}}})
                    signed_in_form = form + f'<script id="__NEXT_DATA__" type="application/json">{data}</script>'
                    await handler.fulfill(content_type="text/html", body=signed_in_form if handler.request.url.endswith("/") else "Posted")

            await context.route("**/*", route)
            await page.goto("https://offerup.com/")
            values = {"title": "Approved title", "description": "Approved copy", "price": "1125.50"}
            labels = {"title": "Title", "description": "Description", "price": "Price"}
            photos = [{"name": "approved.jpg", "buffer": "AQID"}]
            viewer = Viewer(context, page, None, PROFILE)
            viewer.verified = True
            price = page.get_by_label("Price")
            data = {"values": values, "labels": labels, "photos": photos, "location": POSTING_CITY, "location_zip": "98002"}
            await price.evaluate("node => node.onblur = () => { node.value = '$50.00'; }")
            with pytest.raises(OfferUpPageError, match=r"OfferUp shows \$50\.00"):
                await viewer.command("prepare", data)
            assert not uploads and await page.locator("body > input[type=file]").count() == 0
            await page.reload()
            upload_status = 415
            with pytest.raises(OfferUpPageError, match="did not show all approved photos") as not_confirmed:
                await viewer.command("prepare", data)
            assert not_confirmed.value.code == "photo_count_unverified"
            assert uploads == [b"\x01\x02\x03"] and not submissions and viewer.prepared is None
            assert await page.evaluate("window.lastLocationQuery") == "98002"
            assert await page.locator("#listing-city").inner_text() == POSTING_CITY
            assert await page.get_by_text("0 / 12 Photos", exact=True).is_visible()
            await page.reload()
            upload_status = 201
            uploads.clear()
            location = "Bonney Lake, WA"
            prepared = await viewer.command("prepare", {**data, "location": location, "location_zip": ""})
            token = prepared["token"]
            assert prepared["location"] == location and await page.evaluate("window.lastLocationQuery") == location
            assert await page.locator("#listing-city").inner_text() == location
            assert await price.input_value() == "$1,125.50"
            assert await page.get_by_text("1 / 12 Photos", exact=True).is_visible()
            assert await page.locator("#unused").evaluate("input => input.files.length") == 0
            assert uploads == [b"\x01\x02\x03"]
            assert not submissions
            with pytest.raises(OfferUpPageError, match="already shows photos"):
                await prepare_listing(page, values, labels, photos, location)
            with pytest.raises(OfferUpPageError, match="approved photo count") as excluded:
                await submit_listing(page, values, labels, 2, location)
            assert excluded.value.code == "post_not_attempted" and not submissions
            await page.get_by_label("Title").fill("Changed title")
            with pytest.raises(OfferUpPageError, match="differs from the approved draft"):
                await submit_listing(page, values, labels, 1, location)
            assert not submissions
            await page.get_by_label("Title").fill(values["title"])
            await price.fill("1125.05")
            with pytest.raises(OfferUpPageError, match=r"OfferUp shows \$1125\.05\. The approved price is \$1125\.50"):
                await viewer.command("publish", {"token": token})
            assert await price.input_value() == "$1,125.05" and not submissions
            await price.fill(values["price"])
            await price.blur()
            city = page.locator("#listing-city")
            await city.evaluate("node => node.textContent = 'Bellevue, WA'")
            with pytest.raises(OfferUpPageError, match="OfferUp shows Bellevue, WA") as wrong_city:
                await viewer.command("publish", {"token": token})
            assert wrong_city.value.code == "post_not_attempted" and not submissions
            await city.evaluate("(node, location) => node.textContent = location", location)
            signed_in_id = 456
            with pytest.raises(OfferUpPageError, match="signed-in OfferUp seller changed"):
                await viewer.command("publish", {"token": token})
            assert not submissions
            signed_in_id = 123
            await viewer.command("verify", {})
            assert (await viewer.command("publish", {"token": token}))["url"] == ITEM_URL
            with pytest.raises(OfferUpPageError, match="Fill the approved draft"):
                await viewer.command("publish", {"token": token})
            assert len(submissions) == 1 and "title=Approved+title" in submissions[0]
            assert "location=Bonney+Lake%2C+WA" in submissions[0]
            await browser.close()

    asyncio.run(test())


@pytest.mark.parametrize("blocked", [True, False])
def test_offerup_reports_photo_failure_even_with_thumbnails_shown(blocked, monkeypatch):
    api = pytest.importorskip("playwright.async_api")
    from deploy.browser_viewer import Viewer

    monkeypatch.delenv("SELLHUB_OFFERUP_UPLOAD_HOST", raising=False)
    host = "media.example.test" if blocked else "upload.offerup.com"
    form = """
      <dialog open>
        <form>
          <p>3 / 12 Photos</p>
          <label>Title <input value="Approved title"></label>
          <label for="description">Description</label><textarea id="description">Approved copy</textarea>
          <label>Price <input value="$100"></label>
          <div data-testid="PostItemForm.LocationField"><label>Location</label><p>Auburn, WA</p></div>
          <button type="button" onclick="tryPosting()">Post item</button>
        </form>
      </dialog>
      <script>
        async function tryPosting() {
          try {
            const response = await fetch('https://UPLOAD_HOST/photo?signature=fixture-secret', {
              method: 'PUT', body: 'approved photo', headers: {'Content-Type': 'image/jpeg'},
            });
            if (response.ok) return;
          } catch (_) {}
          document.body.insertAdjacentHTML('beforeend', '<dialog open><h2>Upload failed</h2>' +
            '<p>Some media failed to upload. Please try again.</p></dialog>');
        }
      </script>
    """.replace("UPLOAD_HOST", host)

    async def exercise():
        async with api.async_playwright() as tools:
            browser = await tools.chromium.launch(executable_path=os.getenv("SELLHUB_BROWSER_PATH"))
            context = await browser.new_context(offline=True, service_workers="block")
            page = await context.new_page()
            viewer = Viewer(context, page, None, PROFILE)
            viewer.verified = True
            await context.route("https://offerup.com/", lambda route: route.fulfill(content_type="text/html", body=form))
            if blocked:
                await context.route(f"https://{host}/**", viewer.handle)
            else:
                await context.route(f"https://{host}/**", lambda route: route.fulfill(status=403, headers={
                    "access-control-allow-origin": "https://offerup.com",
                }))
            await page.goto("https://offerup.com/")
            values = {"title": "Approved title", "description": "Approved copy", "price": "100.00"}
            labels = {"title": "Title", "description": "Description", "price": "Price"}
            with pytest.raises(OfferUpPageError, match="some photos failed to upload") as failed:
                await viewer.with_photo_transfer(submit_listing, values, labels, 3, POSTING_CITY)
            assert failed.value.code == "post_unverified" and host in str(failed.value)
            expected = "was blocked by the Sell Hub viewer" if blocked else "returned HTTP 403"
            assert expected in str(failed.value) and "fixture-secret" not in str(failed.value)
            with pytest.raises(OfferUpPageError, match="some photos failed") as already_failed:
                await submit_listing(page, values, labels, 3, POSTING_CITY)
            assert already_failed.value.code == "post_not_attempted"
            await browser.close()

    asyncio.run(exercise())


@pytest.mark.django_db
@pytest.mark.parametrize("sold_during_post", [False, True])
def test_offerup_registration_requires_approved_draft_and_provider_evidence(
    owner_client, owner, priced, settings, monkeypatch, sold_during_post,
):
    settings.SECRET_KEY = "private-offerup-pilot-test-secret-for-encrypted-sessions"
    settings.BROWSER_VIEWER_URL = "http://private-viewer.invalid"
    settings.BROWSER_VIEWER_KEY = "viewer-secret-used-for-unit-tests-only"
    settings.OFFERUP_VIEWER_ENABLED = True
    owner_client.force_login(owner)
    account = BrowserWorkflowAccount.objects.create(owner=owner, marketplace="offerup", label="Seller")
    BrowserPermissionAttestation.objects.create(account=account, action="publish", granted=True, recorded_by=owner)
    save_session(account, {"cookies": [], "origins": []}, remote_identity=PROFILE)
    draft = ListingDraft.objects.create(item=priced, channel="offerup", revision=priced.revision,
                                        approved_at=timezone.now(), snapshot={
        "title": "Approved title", "body": "Approved copy", "price": "125.00",
        "photo_ids": list(priced.photos.values_list("pk", flat=True)),
    })
    item_url = reverse("detail", args=[priced.pk])
    draft_url = reverse("offerup_draft", args=[draft.pk])
    assert b"Select OfferUp" in owner_client.get(item_url).content
    draft_page = owner_client.get(draft_url).content
    assert reverse("interactive_viewer", args=[account.pk]).encode() in draft_page
    assert b"Fill approved fields" not in draft_page

    session = owner_client.session
    session["browser_viewer"] = {"account": account.pk, "id": "private-viewer", "profile": PROFILE}
    session.save()
    verified = False
    monkeypatch.setattr("resale.workflow_offerup.viewer_session_status", lambda key: verified)
    assert b"Fill approved fields" not in owner_client.get(draft_url).content
    verified = True
    draft_page = owner_client.get(draft_url).content
    assert b"Fill approved fields" in draft_page and b"Photo input label (optional)" in draft_page
    calls = []
    evidence = {"url": "https://example.org/fake", "remote_id": "fake"}
    post_error = ""
    prepare_error = False

    def viewer(key, action, data):
        calls.append((key, action, data))
        if action == "prepare":
            if prepare_error:
                raise ViewerError("Fixture did not match a field label.")
            return {"token": "viewer-preparation-token", "location": data["location"]}
        if action == "publish" and post_error:
            raise ViewerError("Fixture post diagnostic", code=post_error)
        return evidence

    monkeypatch.setattr("resale.workflow_offerup.viewer_request", viewer)
    verify = reverse("verify_offerup_draft", args=[draft.pk])
    readback = {"seller_label": "Seller", "price_label": "Listing price"}
    assert owner_client.post(verify, readback).status_code == 302 and not calls
    prepare = reverse("prepare_offerup_draft", args=[draft.pk])
    fields = {"title": "Title", "description": "Description", "price": "Price"}
    assert owner_client.post(prepare, fields).status_code == 302 and not calls
    assert owner_client.post(prepare, {**fields, "location": "Auburn, wa"}).status_code == 302
    assert calls[-1][1] == "prepare" and calls[-1][2]["labels"]["photos"] == ""
    assert calls[-1][2]["location"] == POSTING_CITY
    labels = {**fields, "description": "Placeholder: Describe the item", "photos": "Photos",
              "location": POSTING_CITY, "location_zip": "98002"}
    assert owner_client.post(prepare, labels).status_code == 302
    assert calls[-1][1] == "prepare" and calls[-1][2]["values"]["price"] == "125.00"
    assert len(calls[-1][2]["photos"]) == 1
    owner_client.post(verify, readback)
    assert not Listing.objects.exists()
    publish = reverse("post_offerup_draft", args=[draft.pk])
    assert b"Post on OfferUp" in owner_client.get(draft_url).content
    owner_client.post(publish)
    assert not any(action == "publish" for _, action, _ in calls)
    post_error = "post_not_attempted"
    owner_client.post(publish, {"confirm_post": "yes"})
    assert Operation.objects.get().state == OperationState.FAILED
    post_error = "post_unverified"
    owner_client.post(publish, {"confirm_post": "yes"})
    assert Operation.objects.get().state == OperationState.PENDING
    clear_post = reverse("clear_offerup_post", args=[draft.pk])
    owner_client.post(clear_post)
    assert Operation.objects.get().state == OperationState.PENDING
    owner_client.post(clear_post, {"confirmed_absent": "yes", "attempt": Operation.objects.get().attempts})
    assert Operation.objects.get().state == OperationState.CANCELED
    session = owner_client.session
    session.pop("offerup_last_form")
    session.save()
    retry = owner_client.get(draft_url)
    assert retry.context["form"]["description"].value() == labels["description"]
    assert retry.context["form"]["photos"].value() == labels["photos"]
    assert retry.context["form"]["location"].value() == POSTING_CITY
    assert retry.context["form"]["location_zip"].value() == "98002"
    assert not retry.context["can_post"]
    prepare_error = True
    owner_client.post(prepare, {**labels, "description": "A corrected label"})
    retry = owner_client.get(draft_url)
    assert retry.context["form"]["description"].value() == "A corrected label" and not retry.context["can_post"]
    prepare_error = False
    owner_client.post(prepare, labels)
    post_error = ""
    evidence = {"url": ITEM_URL, "remote_id": ITEM_URL.split("/")[-1]}
    owner_client.post(publish, {"confirm_post": "yes"})
    assert calls[-1] == ("private-viewer", "publish", {"token": "viewer-preparation-token"})
    assert Operation.objects.get().state == OperationState.PENDING and not Listing.objects.exists()
    owner_client.post(publish, {"confirm_post": "yes"})
    assert sum(action == "publish" for _, action, _ in calls) == 3
    owner_client.post(clear_post, {"confirmed_absent": "yes", "attempt": Operation.objects.get().attempts})
    assert Operation.objects.get().state == OperationState.PENDING
    if sold_during_post:
        mark_sold(priced)
        assert b"Verification of OfferUp post in progress" in owner_client.get(item_url).content
    session = owner_client.session
    session["browser_viewer"] = {"account": account.pk, "id": "resumed-viewer", "profile": PROFILE}
    session.pop("offerup_prepared")
    session.save()
    assert owner_client.post(verify, readback).url == reverse("detail", args=[priced.pk])
    account.refresh_from_db()
    assert account.offerup_form_labels["form"]["photos"] == "Photos"
    listing = Listing.objects.get()
    operation = Operation.objects.get(kind="publish")
    assert operation.state == OperationState.VERIFIED and operation.listing == listing
    assert operation.payload["location"] == POSTING_CITY
    assert listing.browser_account == account and listing.verification_source == "marketplace"
    assert listing.url == ITEM_URL and owner_client.post(verify, readback).status_code == 404
    item_page = owner_client.get(item_url).content
    assert draft_url.encode() not in item_page
    if sold_during_post:
        assert listing.state == "requires_manual_action"
        assert Operation.objects.get(kind="end").listing == listing
    else:
        assert b"View tracked OfferUp listing" in item_page
