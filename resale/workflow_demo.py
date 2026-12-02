import os
import re
from contextlib import contextmanager
from decimal import Decimal
from io import BytesIO
from urllib.parse import parse_qs

from django.conf import settings
from django.core.exceptions import ValidationError
from django.template.loader import render_to_string
from django.views.decorators.debug import sensitive_variables
from PIL import Image

from .providers.base import ProviderError
from .workflow_demo_media import DemoMedia, demo_media_id
from .workflow_schema import DEMO_ORIGIN, DEMO_PATH, validate_document, workflow_digest
from .workflow_sessions import demo_cookie, demo_identity_matches
from .workflow_upload import UploadError, default_upload, execute_upload


DEMO_URL = DEMO_ORIGIN + DEMO_PATH
PUBLISH_URL = DEMO_ORIGIN + "/sell/publish"
SIGNIN_URL = DEMO_ORIGIN + "/seller/sign-in"
IDENTITY_URL = DEMO_ORIGIN + "/seller/session"
VIEWPORT = {"width": 720, "height": 380}
DEMO_FIELDS = {"title": "title", "description": "description", "price": "price_usd", "category": "category_code",
               "condition": "condition_code"}
DEMO_ITEMS = {
    "cymbal": {"title": "Demo 18-inch crash cymbal", "description": "Used crash cymbal with a visible edge mark.",
               "price_usd": "90.00", "category_code": "gear", "condition_code": "used"},
    "gpu": {"title": "Demo RTX graphics card", "description": "Graphics card with owner-confirmed model.",
            "price_usd": "220.00", "category_code": "electronics", "condition_code": "used"},
    "clothing": {"title": "Demo medium denim jacket", "description": "Medium jacket with dimensions verified by owner.",
                 "price_usd": "38.00", "category_code": "clothing", "condition_code": "used"},
}


class DemoStepError(Exception):
    pass


def demo_values(fixture):
    values = {f"listing.{key}": value for key, value in DEMO_ITEMS[fixture].items()}
    with BytesIO() as image:
        Image.new("RGB", (240, 160), "#0b7061").save(image, "PNG")
        values["listing.photo_files"] = [{"name": "demo-photo.png", "mimeType": "image/png", "buffer": image.getvalue()}]
    return values


def applies_to_category(step, values):
    return "category" not in step or step["category"] == values["listing.category_code"]


def mapped_values(document, values):
    mapped = dict(values)
    for step in document["steps"]:
        if not applies_to_category(step, values) or step["action"] != "fill":
            continue
        binding = step["bind"]
        raw = values[binding]
        transform = step.get("transform")
        if transform == "trim":
            mapped[binding] = raw.strip()
        elif transform == "single_spaces":
            mapped[binding] = " ".join(raw.split())
        elif transform == "usd":
            number = Decimal(raw)
            if number != number.quantize(Decimal("0.01")):
                raise ProviderError("The price transform cannot round the approved ask.")
            mapped[binding] = format(number, ".2f")
    return mapped


def find_locator(page, rule):
    strategy, value = rule["strategy"], rule["value"]
    if strategy == "label":
        return page.get_by_label(value, exact=True)
    if strategy == "role":
        return page.get_by_role(rule["role"], name=value, exact=True)
    return page.get_by_test_id(value)


def viewport_bounds(locator):
    box = locator.bounding_box()
    if (box is None or box["x"] < 0 or box["y"] < 0 or box["x"] + box["width"] > VIEWPORT["width"]
            or box["y"] + box["height"] > VIEWPORT["height"]):
        return None
    return {
        "left": round(box["x"] * 100 / VIEWPORT["width"], 2),
        "top": round(box["y"] * 100 / VIEWPORT["height"], 2),
        "width": round(box["width"] * 100 / VIEWPORT["width"], 2),
        "height": round(box["height"] * 100 / VIEWPORT["height"], 2),
    }


def run_step(page, step, values, *, submit):
    action = step["action"]
    if action == "navigate":
        page.goto(DEMO_URL, wait_until="domcontentloaded")
        return "Opened demo form."
    locator = find_locator(page, step["locator"])
    if action in {"set_files", "upload_photos"}:
        step_config = default_upload(step["locator"]) if action == "set_files" else step
        receipt = execute_upload(page, locator, values["listing.photo_files"], step_config)
        values["_photo_receipt"] = receipt
        return f"Attached {receipt.count} photos. Upload completion verified in {receipt.elapsed_ms} ms."
    count = locator.count()
    if count == 0:
        raise DemoStepError("Locator found no elements.")
    if count != 1:
        raise DemoStepError("Locator matched more than one element.")
    if action == "click" and step["safety_class"] == "final_submit":
        if locator.get_attribute("type") != "submit":
            raise DemoStepError("The final locator must identify the demo submit button.")
        locator.wait_for(state="visible")
        for field, binding in DEMO_FIELDS.items():
            if page.locator(f'[name="{field}"]').input_value() != values[f"listing.{binding}"]:
                raise DemoStepError(f"The demo {field} did not match the selected fixture.")
        expected = tuple(demo_media_id(photo) for photo in values["listing.photo_files"])
        receipt = values.get("_photo_receipt")
        if (not receipt or receipt.media_ids != expected
                or page.locator('[name="photo_receipts"]').input_value() != ",".join(expected)
                or page.get_by_test_id("photo-upload-error").count()
                or page.get_by_test_id("photo-upload-busy").count()):
            raise DemoStepError("The demo form does not have a verified upload for each approved photo.")
        if submit:
            locator.click()
            return "Submitted fixture data to the demo marketplace."
        return "Demo fields and image verified. Final submit skipped."
    if action == "click":
        if locator.get_attribute("data-demo-draft-action") != "preview":
            raise DemoStepError("Only the demo preview control can be clicked during a dry run.")
        locator.click()
    elif action == "fill":
        if locator.get_attribute("data-demo-field") != "text":
            raise DemoStepError("The locator must identify a demo text field.")
        locator.fill(values[step["bind"]])
    elif action == "select_option":
        if locator.get_attribute("data-demo-field") != "choice":
            raise DemoStepError("The locator must identify a demo menu.")
        locator.select_option(values[step["bind"]])
    elif action == "assert_visible":
        locator.wait_for(state="visible")
    elif action == "assert_value" and locator.input_value() != values[step["bind"]]:
        raise DemoStepError("The form value did not match the selected fixture binding.")
    return "Passed."


@contextmanager
@sensitive_variables("storage_state")
def offline_browser(handler, *, storage_state=None):
    if not settings.BROWSER_WORKFLOW_DEMO_ENABLED:
        raise ProviderError("Browser workflow testing is disabled on this installation.")
    if settings.BROWSER_WORKFLOW_ISOLATED and not settings.BROWSER_WORKFLOW_WORKER_URL:
        raise ProviderError("The isolated browser worker is unavailable.")
    try:
        from playwright.sync_api import Error, sync_playwright
    except ImportError:
        raise ProviderError("Install the local Playwright development dependencies to run this test.") from None

    blocked_requests = []

    def serve_demo(route):
        if not handler(route):
            blocked_requests.append(True)
            route.abort()

    browser_env = {key: os.environ[key] for key in ("PATH", "TMPDIR", "HOME", "LANG") if key in os.environ}
    browser_env["HOME"] = os.environ.get("TMPDIR", "/tmp")
    try:
        with sync_playwright() as playwright:
            if settings.BROWSER_WORKFLOW_ISOLATED:
                try:
                    browser = playwright.chromium.connect(settings.BROWSER_WORKFLOW_WORKER_URL, timeout=10_000)
                except Error:
                    raise ProviderError("Could not connect to the isolated browser worker.") from None
            else:
                browser = playwright.chromium.launch(executable_path=settings.BROWSER_WORKFLOW_CHROMIUM,
                                                      timeout=10_000, env=browser_env)
            context = browser.new_context(
                offline=True, accept_downloads=False, service_workers="block",
                storage_state=storage_state, viewport=VIEWPORT,
            )
            try:
                context.route("**/*", serve_demo)
                page = context.new_page()
                page.set_default_timeout(1_500)
                yield page, blocked_requests, Error
            finally:
                context.close()
                browser.close()
    except Error:
        raise ProviderError("Chromium could not finish this demo run.") from None


@sensitive_variables("storage_state")
def run_demo(version, fixture=None, *, values=None, submit=False, account=None, storage_state=None,
             upload_scenario="ready"):
    try:
        document = validate_document(version.document)
    except ValidationError:
        raise ProviderError("The saved browser workflow no longer validates.") from None
    if version.digest != workflow_digest(document) or (values is None and fixture not in DEMO_ITEMS):
        raise ProviderError("The workflow version or demo input could not be verified.")

    html = render_to_string("resale/workflow_demo.html", {"upload_scenario": upload_scenario})
    if values is None:
        values = demo_values(fixture)
    values = mapped_values(document, values)
    posted_values = {field: [re.sub(r"\r\n|\r|\n", "\r\n", values[f"listing.{binding}"])]
                     for field, binding in DEMO_FIELDS.items()}
    media = DemoMedia(values["listing.photo_files"], upload_scenario)
    expected_ids = [demo_media_id(photo) for photo in values["listing.photo_files"]]
    posted_values["photo_receipts"] = [",".join(expected_ids)]
    posted = False

    def handle(route):
        nonlocal posted
        request = route.request
        if submit and (account is None or not demo_identity_matches(request.header_value("cookie"), account)):
            return False
        if request.method == "GET" and request.url == DEMO_URL and request.resource_type == "document":
            route.fulfill(status=200, content_type="text/html; charset=utf-8", body=html)
            return True
        if media.serve(route):
            return True
        if (submit and not posted and media.ids == expected_ids and request.method == "POST" and request.url == PUBLISH_URL
                and parse_qs(request.post_data or "", max_num_fields=len(DEMO_FIELDS) + 8) == posted_values):
            posted = True
            route.fulfill(status=200, content_type="text/html", body="<h1>Demo submission received</h1>")
            return True
        return False

    results = []
    with offline_browser(handle, storage_state=storage_state) as (page, blocked, browser_error):
        for step in document["steps"]:
            if not applies_to_category(step, values):
                results.append({"id": step["id"], "outcome": "Skipped", "message": "Category condition did not match."})
                continue
            action = step["action"]
            skipped = action == "verify" or (not submit and step.get("safety_class") == "final_submit")
            try:
                message = ("Readback deferred to the demo provider." if submit else "Readback skipped after dry run.")
                if action != "verify":
                    message = run_step(page, step, values, submit=submit)
                if blocked or page.url != (PUBLISH_URL if posted else DEMO_URL):
                    raise DemoStepError("The browser attempted navigation outside the demo workflow.")
                if action == "verify" and submit and not posted:
                    raise DemoStepError("The demo marketplace did not receive a matching submission.")
            except (DemoStepError, UploadError, browser_error) as error:
                message = str(error) if isinstance(error, (DemoStepError, UploadError)) else "Browser action did not complete."
                result = {"id": step["id"], "outcome": "Failed", "message": message}
                if isinstance(error, UploadError):
                    result["upload"] = {"code": error.code, "attached": error.attached, "verified": error.verified}
                results.append(result)
                return False, results
            result = {"id": step["id"], "outcome": "Skipped" if skipped else "Passed", "message": message}
            if action in {"upload_photos", "set_files"}:
                receipt = values["_photo_receipt"]
                result["upload"] = {"attached": receipt.count, "verified": receipt.count,
                                    "elapsed_ms": receipt.elapsed_ms, "media_ids": list(receipt.media_ids)}
            results.append(result)
    return True, results


@sensitive_variables("storage_state")
def submit_demo_end(listing, *, storage_state):
    url = DEMO_ORIGIN + f"/listings/{listing.pk}/end"
    account = listing.account
    html = render_to_string("resale/workflow_demo_end.html", {"listing": listing})
    posted = False

    def handle(route):
        nonlocal posted
        request = route.request
        if not demo_identity_matches(request.header_value("cookie"), account):
            return False
        if request.url == url and request.method == "GET":
            route.fulfill(status=200, content_type="text/html; charset=utf-8", body=html)
            return True
        if request.url == url and request.method == "POST" and not posted:
            if parse_qs(request.post_data or "", max_num_fields=2) == {"listing": [str(listing.pk)]}:
                posted = True
                route.fulfill(status=200, content_type="text/html", body="<h1>Demo ending received</h1>")
                return True
        return False

    with offline_browser(handle, storage_state=storage_state) as (page, blocked, browser_error):
        try:
            page.goto(url, wait_until="domcontentloaded")
            page.get_by_role("button", name="End demo listing", exact=True).click()
        except browser_error:
            raise ProviderError("The browser could not submit the demo ending.") from None
        if not posted or blocked or page.url != url:
            raise ProviderError("The demo marketplace could not confirm the ending request.")


def demo_sign_in(account, *, approve):
    html = render_to_string("resale/workflow_demo_signin.html")

    def handle(route):
        request = route.request
        if request.url == SIGNIN_URL and request.method == "GET":
            route.fulfill(status=200, content_type="text/html; charset=utf-8", body=html)
            return True
        if approve and request.url == SIGNIN_URL and request.method == "POST":
            route.fulfill(status=200, headers={"Set-Cookie": demo_cookie(account)},
                          content_type="text/html", body="<h1>Demo sign-in received</h1>")
            return True
        if (approve and request.url == IDENTITY_URL and request.method == "GET"
                and demo_identity_matches(request.header_value("cookie"), account)):
            route.fulfill(status=200, content_type="text/html", body="<h1>Demo seller verified</h1>")
            return True
        return False

    with offline_browser(handle) as (page, blocked, browser_error):
        try:
            page.goto(SIGNIN_URL, wait_until="domcontentloaded", timeout=8_000)
        except browser_error:
            raise ProviderError("The demo sign-in page could not be opened.") from None
        if approve:
            try:
                page.get_by_role("button", name="Continue as demo seller", exact=True).click(timeout=5_000)
                page.get_by_role("heading", name="Demo sign-in received", exact=True).wait_for(timeout=5_000)
            except browser_error:
                raise ProviderError("The demo marketplace did not confirm sign-in.") from None
            try:
                page.goto(IDENTITY_URL, wait_until="domcontentloaded", timeout=8_000)
            except browser_error:
                raise ProviderError("The demo seller session could not be verified.") from None
            if blocked or page.get_by_role("heading", name="Demo seller verified", exact=True).count() != 1:
                raise ProviderError("The demo seller session could not be verified.")
            return page.context.storage_state()
        if blocked or page.url != SIGNIN_URL:
            raise ProviderError("The demo browser preview could not be opened.")
        control = viewport_bounds(page.get_by_role("button", name="Continue as demo seller", exact=True))
        if control is None:
            raise ProviderError("The sign-in control could not be displayed in the preview.")
        return page.screenshot(type="png"), control
