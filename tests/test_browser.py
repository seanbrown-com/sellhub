import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from django.db import connections
from django.urls import reverse
from PIL import Image

from resale.credentials import connect
from resale.models import Item, Listing, OperationKind
from resale.tasks import run_operation
from tests.test_marketplaces import ebay_network, mocked_http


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
        page.get_by_label("I verified these facts and condition details").check()
        page.locator("#facts h2").evaluate("(el) => el.scrollIntoView({block: 'start'})")
        capture(page, "02-owner-confirmation")
        page.get_by_role("button", name="Confirm details").click()
        page.locator("#id_ask").fill("150")
        page.locator("#id_floor").fill("100")
        page.locator("#pricing h2").evaluate("(el) => el.scrollIntoView({block: 'start'})")
        capture(page, "03-pricing")
        page.get_by_role("button", name="Save USD ask and floor").click()
        page.get_by_role("button", name="Prepare marketplace previews").click()
        page.locator("#previews h2").evaluate("(el) => el.scrollIntoView({block: 'start'})")
        capture(page, "04-marketplaces")
        page.get_by_text("Register an assisted listing", exact=True).click()
        page.locator("#previews select[name=channel]").select_option("offerup")
        page.locator("#previews input[name=url]").fill("https://offerup.com/item/detail/9fe870f7-e049-4bb5-91cf-aab88b44de66")
        page.get_by_role("button", name="Register listing").click()
        page.get_by_text("Owner reported", exact=False).wait_for()

        ebay_card = page.locator(".market").filter(has=page.get_by_role("heading", name="eBay US", exact=True))
        ebay_card.get_by_text("Edit preview", exact=True).click()
        for key, value in {"category": "12345", "aspects": '{"Brand": ["Zildjian"]}', "location": "warehouse",
                           "fulfillment": "111", "payment": "222", "return_policy": "333"}.items():
            page.locator(f"#id_ebay-{key}").fill(value)
        page.locator("#id_ebay-condition_code").select_option("USED_VERY_GOOD")
        ebay_card.get_by_role("button", name="Save reviewed preview").click()
        page.get_by_label("Select eBay US").check()
        page.get_by_role("button", name="Publish selected").click()
        page.get_by_text("Publishing", exact=True).first.wait_for()
        executor.submit(database, process_publish).result(timeout=10)
        page.reload()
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
