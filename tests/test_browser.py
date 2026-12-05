import os
from base64 import b64encode
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event

import pytest
from cryptography.fernet import Fernet
from django.db import connections
from django.urls import reverse
from PIL import Image

from resale.credentials import connect
from resale.marketplace_config import save_application
from resale.models import BrowserWorkflowAccount, Item, Listing, OperationKind
from resale.tasks import run_operation
from tests.test_marketplaces import ebay_network, mocked_http
from tests.test_workflow import priced, reviewed


@pytest.mark.django_db(transaction=True)
def test_browser_marketplace_reviews_refresh_in_place_and_open_larger_previews(live_server, owner, priced, monkeypatch):
    playwright = pytest.importorskip("playwright.sync_api")
    accounts = {
        channel: BrowserWorkflowAccount.objects.create(owner=owner, marketplace=channel, label=channel,
            listing_defaults={"category": "Electronics", "local_market": "Seattle", "zip_code": "98391"})
        for channel in ("craigslist", "offerup")
    }
    ready = dict.fromkeys(accounts, False)
    captures = dict.fromkeys(accounts, 0)
    screenshot = b64encode((Path(__file__).parent / "fixtures" / "cymbal.jpg").read_bytes()).decode()

    def viewer(channel, action, data):
        if action == "reviewimage":
            return {"image": screenshot}
        assert action == "capturereview"
        captures[channel] += 1
        return {"review": f"{channel}-{captures[channel]}", "ready": ready[channel],
                "message": "" if ready[channel] else "Finish preparing the listing in the seller browser."}

    monkeypatch.setattr("resale.listing_review.browser_sellers", lambda request: accounts)
    monkeypatch.setattr("resale.listing_review.browser_session", lambda request, entry: (accounts[entry["channel"]], entry["channel"]))
    monkeypatch.setattr("resale.listing_review.resume_saved_viewer", lambda *args: None)
    monkeypatch.setattr("resale.listing_review.prepare_for_review", lambda *args: None)
    monkeypatch.setattr("resale.listing_review.viewer_request", viewer)

    with playwright.sync_playwright() as tools:
        browser = tools.chromium.launch(executable_path=os.getenv("SELLHUB_BROWSER_PATH"))
        page = browser.new_page()
        page.goto(live_server.url + reverse("login"))
        page.get_by_label("Username").fill(owner.username)
        page.get_by_label("Password").fill("test-only-book-rose")
        page.get_by_role("button", name="Sign in").click()
        page.goto(live_server.url + reverse("detail", args=[priced.pk]))
        for label in ("Craigslist", "OfferUp"):
            page.get_by_label(f"Select {label}").check()
        page.get_by_role("button", name="Preview selected").click()
        review = page.get_by_role("dialog", name="Review selected listings")
        publish = review.get_by_role("button", name="Publish", exact=True)
        playwright.expect(publish).to_be_disabled()
        page.evaluate("document.body.dataset.stayedOnReview = 'yes'")

        for label, channel in (("Craigslist", "craigslist"), ("OfferUp", "offerup")):
            row = review.get_by_role("article").filter(has=page.get_by_role("heading", name=label, exact=True))
            viewer_link = row.get_by_role("link", name="Interactive browser", exact=True)
            playwright.expect(viewer_link).to_have_attribute("href", reverse("interactive_viewer", args=[accounts[channel].pk]))
            playwright.expect(viewer_link).to_have_attribute("target", "_blank")
            refresh = row.get_by_role("button", name="Refresh preview", exact=True)
            thumbnail = row.get_by_role("button", name=f"Enlarge {label} preview")
            playwright.expect(thumbnail).to_be_visible()
            playwright.expect(refresh).to_be_enabled()
            previous_src = thumbnail.get_by_role("img").get_attribute("src")
            ready[channel] = True
            refresh.click()
            playwright.expect(thumbnail.get_by_role("img")).not_to_have_attribute("src", previous_src)
            thumbnail.click()
            enlarged = page.get_by_role("dialog", name=f"{label} preview", exact=True)
            playwright.expect(enlarged.get_by_role("img")).to_be_visible()
            enlarged.get_by_role("button", name="Close", exact=True).click()
            playwright.expect(enlarged).to_be_hidden()
            playwright.expect(review).to_be_visible()
            assert page.evaluate("document.body.dataset.stayedOnReview") == "yes"
        playwright.expect(publish).to_be_enabled()
        browser.close()


@pytest.mark.django_db(transaction=True)
def test_ebay_settings_switch_the_single_credential_form(live_server, owner, settings):
    playwright = pytest.importorskip("playwright.sync_api")
    settings.MARKETPLACE_KEYS = [Fernet.generate_key().decode()]
    for environment in ("sandbox", "production"):
        save_application(owner.pk, "ebay", environment, client_id=f"{environment}-app",
                         client_secret=f"{environment}-secret", runame=f"{environment}-runame")

    with playwright.sync_playwright() as tools:
        engine = getattr(tools, os.getenv("SELLHUB_BROWSER", "chromium"))
        browser = engine.launch(executable_path=os.getenv("SELLHUB_BROWSER_PATH"))
        page = browser.new_page()
        page.goto(live_server.url + reverse("login"))
        page.get_by_label("Username").fill(owner.username)
        page.get_by_label("Password").fill("test-only-book-rose")
        page.get_by_role("button", name="Sign in").click()
        page.get_by_role("link", name="Settings", exact=True).click()

        ebay = page.locator("#ebay")
        environment = ebay.get_by_label("Environment")
        client_id = ebay.get_by_label("App ID (Client ID)")
        runame = ebay.get_by_label("RuName")
        secret = ebay.get_by_label("Cert ID (Client Secret)")
        connect_button = ebay.get_by_role("button", name="Connect eBay")
        save_button = ebay.get_by_role("button", name="Save eBay settings")
        playwright.expect(client_id).to_have_count(1)
        playwright.expect(ebay.locator("h3 + p")).to_have_text("Seller OAuth")
        playwright.expect(page.locator("#reverb h3 + p")).to_have_text("Personal access token")
        playwright.expect(environment).to_have_value("sandbox")
        playwright.expect(client_id).to_have_value("sandbox-app")
        playwright.expect(connect_button).to_be_visible()

        secret.fill("unsaved-secret")
        environment.select_option("production")
        playwright.expect(client_id).to_have_value("production-app")
        playwright.expect(runame).to_have_value("production-runame")
        playwright.expect(secret).to_have_value("")
        playwright.expect(connect_button).to_be_hidden()
        save_button.click()
        playwright.expect(page.get_by_text("eBay US settings saved for Production.")).to_be_visible()
        playwright.expect(environment).to_have_value("production")
        playwright.expect(connect_button).to_be_visible()

        environment.select_option("sandbox")
        playwright.expect(client_id).to_have_value("sandbox-app")
        playwright.expect(runame).to_have_value("sandbox-runame")
        save_button.click()
        playwright.expect(page.get_by_text("eBay US settings saved for Sandbox.")).to_be_visible()
        playwright.expect(environment).to_have_value("sandbox")
        playwright.expect(connect_button).to_be_visible()
        browser.close()


@pytest.mark.django_db(transaction=True)
def test_phone_photo_to_assisted_and_mock_ebay_sale(live_server, owner, settings, monkeypatch):
    playwright = pytest.importorskip("playwright.sync_api")
    engine = os.getenv("SELLHUB_BROWSER", "chromium")
    executable = os.getenv("SELLHUB_BROWSER_PATH")
    settings.PUBLIC_BASE_URL = "https://resale.example.com"
    settings.MARKETPLACE_KEYS = [Fernet.generate_key().decode()]
    photo = Path(__file__).parent / "fixtures" / "cymbal.jpg"
    screenshots = os.getenv("SELLHUB_SCREENSHOTS")

    def capture(page, name):
        if screenshots:
            output = Path(screenshots) / f"{name}.png"
            page.screenshot(path=output, full_page=False)
            with Image.open(output) as saved:
                assert saved.width >= 390 and saved.height >= 800

    save_application(owner.pk, "ebay", "sandbox", client_id="app-key", client_secret="app-secret")
    connect(owner, "ebay", "sandbox", "browser-test", {"access_token": "fixture-token"}, [])

    def database(fn):
        try:
            return fn()
        finally:
            connections.close_all()

    def process_publish():
        ebay = Listing.objects.select_related("draft").get(channel="ebay")
        published = ebay.operations.get(kind=OperationKind.PUBLISH)
        handler, _ = ebay_network(ebay.draft)
        mocked_http(monkeypatch, handler)
        run_operation.apply(args=[str(published.pk)], throw=True)

    def process_end():
        job = Item.objects.get().operations.get(kind=OperationKind.END, listing__channel="ebay")
        run_operation.apply(args=[str(job.pk)], throw=True)

    with ThreadPoolExecutor(max_workers=1) as executor, playwright.sync_playwright() as tools:
        engine_api = getattr(tools, engine)
        browser = engine_api.launch(executable_path=executable)
        page = browser.new_page(viewport={"width": 430, "height": 932}, is_mobile=True, has_touch=True)
        page.set_default_timeout(10000)
        page.goto(live_server.url + reverse("login"))
        page.get_by_label("Username").fill(owner.username)
        page.get_by_label("Password").fill("test-only-book-rose")
        page.get_by_role("button", name="Sign in").click()
        page.get_by_role("link", name="Add item", exact=True).click()
        page.get_by_label("Choose photos").set_input_files(photo)
        page.get_by_text("1 photo selected").wait_for()
        capture(page, "01-photo-upload")
        page.get_by_role("button", name="Create draft").click()
        page.get_by_alt_text("Item photo 1 · Other").wait_for()
        page.locator("#id_title").fill("Zildjian cymbal · browser test")
        page.locator("#id_category").select_option("music_gear")
        page.locator("#id_brand").fill("Zildjian")
        page.locator("#id_model").fill("Avedis")
        page.locator("#id_condition").fill("Used")
        page.locator("#id_tested").select_option("untested")
        page.locator("#facts h2").evaluate("(el) => el.scrollIntoView({block: 'start'})")
        capture(page, "02-owner-confirmation")
        page.get_by_role("button", name="Confirm details").click()
        playwright.expect(page.locator("#facts #id_title")).to_be_disabled()
        playwright.expect(page.locator("#facts").get_by_role("link", name="Edit", exact=True)).to_be_visible()
        page.locator("#id_ask").fill("150")
        page.locator("#id_floor").fill("100")
        page.locator("#pricing h2").evaluate("(el) => el.scrollIntoView({block: 'start'})")
        capture(page, "03-pricing")
        page.get_by_role("button", name="Save USD ask and floor").click()
        page.get_by_role("heading", name="Publish listings", exact=True).evaluate("(el) => el.scrollIntoView({block: 'start'})")
        capture(page, "04-marketplaces")
        page.get_by_text("Register an assisted listing", exact=True).click()
        page.locator("#previews select[name=channel]").select_option("offerup")
        page.locator("#previews input[name=url]").fill("https://offerup.com/item/detail/9fe870f7-e049-4bb5-91cf-aab88b44de66")
        page.get_by_role("button", name="Register listing").click()
        page.get_by_text("Owner reported", exact=False).wait_for()

        detail_path = page.url
        page.locator(".marketplace-row").filter(has_text="eBay US").get_by_text("Edit preview", exact=True).click()
        for key, value in {"category": "12345", "aspects": '{"Brand": ["Zildjian"]}', "location": "warehouse",
                           "fulfillment": "111", "payment": "222", "return_policy": "333"}.items():
            page.locator(f"#id_ebay-{key}").fill(value)
        page.locator("#id_ebay-condition_code").select_option("USED_VERY_GOOD")
        page.get_by_role("button", name="Save preview").click()
        page.get_by_label("Select Vinted", exact=True).check()
        playwright.expect(page.get_by_role("button", name="Start manual posting", exact=True)).to_be_enabled()
        page.get_by_label("Select eBay US").check()
        playwright.expect(page.get_by_role("button", name="Publish and start manual posting", exact=True)).to_be_enabled()
        page.get_by_label("Select Vinted", exact=True).uncheck()
        assert executor.submit(database, lambda: not Listing.objects.filter(channel="ebay").exists()).result(timeout=5)
        page.get_by_role("button", name="Publish selected", exact=True).click()
        page.wait_for_url(live_server.url + reverse("dashboard"))
        page.get_by_role("list", name="Publishing marketplaces").get_by_text("eBay US · Publishing").wait_for()
        executor.submit(database, process_publish).result(timeout=10)
        playwright.expect(page.get_by_role("list", name="Active marketplaces").get_by_role("link", name="eBay US")).to_be_visible(timeout=10000)
        page.goto(detail_path)
        page.get_by_text("Marketplace read-back", exact=False).wait_for()
        page.get_by_role("button", name="Mark sold & end listings").click()
        page.get_by_role("heading", name="End remaining listings").wait_for()
        executor.submit(database, process_end).result(timeout=10)
        page.locator("article.listing").filter(has_text="eBay US").get_by_text("Ended", exact=True).wait_for(timeout=8000)
        page.get_by_text("Manual action required", exact=True).first.wait_for()
        capture(page, "05-delisting")
        assert "All tracked listings are closed" not in page.content()
        page.get_by_label("I checked the marketplace and it’s unavailable to buyers.").check()
        page.get_by_role("button", name="Confirm ended").click()
        page.get_by_text("All tracked listings are closed.").wait_for()
        assert executor.submit(database, lambda: Listing.objects.filter(state="ended").count()).result(timeout=5) == 2

        page.get_by_role("link", name="Inventory", exact=True).first.click()
        page.get_by_label("Search").fill("Zildjian")
        page.get_by_role("button", name="Filter").click()
        page.wait_for_url("**/?q=Zildjian*")
        assert page.get_by_text("Zildjian cymbal · browser test").is_visible()
        assert page.evaluate("document.documentElement.scrollWidth === window.innerWidth")
        capture(page, "06-inventory")
        browser.close()


@pytest.mark.django_db(transaction=True)
def test_photo_analysis_and_price_results_refresh_without_manual_reload(live_server, owner, settings, monkeypatch):
    from resale.tasks import dispatch_due, local_dispatcher, notify_worker
    from tests.test_photo_review import hard_drive_proposal, web_result

    playwright = pytest.importorskip("playwright.sync_api")
    settings.OPENAI_API_KEY = "browser-vision-fixture"
    settings.CELERY_TASK_ALWAYS_EAGER = True
    photo_finished, search_finished = Event(), Event()

    def identify(*args, **kwargs):
        assert photo_finished.wait(timeout=15), "Photo analysis blocked navigation to its job page."
        return hard_drive_proposal(), []

    def search(*args, **kwargs):
        assert search_finished.wait(timeout=15), "Price search blocked navigation to the review."
        return web_result()

    monkeypatch.setattr("resale.tasks.identify", identify)
    monkeypatch.setattr("resale.providers.comparable_web.request", search)
    monkeypatch.setattr("resale.views.notify_worker", notify_worker)
    # Run the real local dispatch path without relying on the global Celery app's cached eager setting.
    monkeypatch.setattr(dispatch_due, "delay", dispatch_due.apply)
    monkeypatch.setattr(run_operation, "delay", lambda op_id: run_operation.apply(args=[op_id], throw=True))

    try:
        with playwright.sync_playwright() as tools:
            engine = getattr(tools, os.getenv("SELLHUB_BROWSER", "chromium"))
            browser = engine.launch(executable_path=os.getenv("SELLHUB_BROWSER_PATH"))
            page = browser.new_page(viewport={"width": 430, "height": 932}, is_mobile=True, has_touch=True)
            page.set_default_timeout(12000)
            page.goto(live_server.url + reverse("login"))
            page.get_by_label("Username").fill(owner.username)
            page.get_by_label("Password").fill("test-only-book-rose")
            page.get_by_role("button", name="Sign in").click()
            page.get_by_role("link", name="Add item", exact=True).click()
            page.get_by_label("Choose photos").set_input_files(Path(__file__).parent / "fixtures" / "cymbal.jpg")
            page.get_by_role("button", name="Create draft").click()
            page.get_by_role("button", name="Analyze photos").click()
            page.get_by_role("heading", name="Photo analysis").wait_for()
            page.get_by_role("link", name="Check progress").wait_for()

            photo_finished.set()
            page.wait_for_url("**/items/*/#facts")
            assert "WD10EZEX" in page.locator("#id_title").input_value()
            page.get_by_text("Searching for comparable listings.", exact=False).wait_for()

            search_finished.set()
            page.get_by_text("Preliminary range from 2 listings.", exact=False).wait_for()
            assert "$19.99–$27.50 USD" in page.locator("#pricing").inner_text()
            assert page.locator("#id_cost").input_value() == ""
            browser.close()
    finally:
        photo_finished.set()
        search_finished.set()
        local_dispatcher.submit(lambda: None).result(timeout=15)
