import os
from io import BytesIO

from django.conf import settings
from django.core.exceptions import ValidationError
from django.template.loader import render_to_string
from PIL import Image

from .providers.base import ProviderError
from .workflow_schema import DEMO_ORIGIN, DEMO_PATH, validate_document, workflow_digest


DEMO_URL = DEMO_ORIGIN + DEMO_PATH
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
        values["listing.photo_files"] = {"name": "demo-photo.png", "mimeType": "image/png", "buffer": image.getvalue()}
    return values


def find_locator(page, rule):
    strategy, value = rule["strategy"], rule["value"]
    if strategy == "label":
        return page.get_by_label(value, exact=True)
    if strategy == "role":
        return page.get_by_role(rule["role"], name=value, exact=True)
    return page.get_by_test_id(value)


def run_step(page, step, values):
    action = step["action"]
    if action == "navigate":
        page.goto(DEMO_URL, wait_until="domcontentloaded")
        return "Opened demo form."
    locator = find_locator(page, step["locator"])
    count = locator.count()
    if count == 0:
        raise DemoStepError("Locator found no elements.")
    if count != 1:
        raise DemoStepError("Locator matched more than one element.")
    if action == "set_files":
        if locator.get_attribute("type") != "file":
            raise DemoStepError("The locator must identify a file input.")
        locator.set_input_files(values[step["bind"]])
        return "Attached the synthetic PNG."
    if action == "click" and step["safety_class"] == "final_submit":
        if locator.get_attribute("type") != "submit":
            raise DemoStepError("The final locator must identify the demo submit button.")
        locator.wait_for(state="visible")
        for field, binding in DEMO_FIELDS.items():
            if page.locator(f'[name="{field}"]').input_value() != values[f"listing.{binding}"]:
                raise DemoStepError(f"The demo {field} did not match the selected fixture.")
        photos = page.get_by_test_id("photos").evaluate("(input) => input.files.length")
        if photos != 1:
            raise DemoStepError("The demo form needs its fixture image.")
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


def run_demo(version, fixture):
    if not settings.BROWSER_WORKFLOW_DEMO_ENABLED:
        raise ProviderError("Browser workflow testing is disabled on this installation.")
    try:
        document = validate_document(version.document)
    except ValidationError:
        raise ProviderError("The saved browser workflow no longer validates.") from None
    if version.digest != workflow_digest(document) or fixture not in DEMO_ITEMS:
        raise ProviderError("The workflow version or demo fixture could not be verified.")
    try:
        from playwright.sync_api import Error, sync_playwright
    except ImportError:
        raise ProviderError("Install the local Playwright development dependencies to run this test.") from None

    html = render_to_string("resale/workflow_demo.html")
    values = demo_values(fixture)
    blocked_requests = []

    def serve_demo(route):
        request = route.request
        if request.method == "GET" and request.url == DEMO_URL and request.resource_type == "document":
            route.fulfill(status=200, content_type="text/html; charset=utf-8", body=html)
        else:
            blocked_requests.append(True)
            route.abort()

    results = []
    browser_env = {key: os.environ[key] for key in ("PATH", "TMPDIR", "HOME", "LANG") if key in os.environ}
    browser_env["HOME"] = os.environ.get("TMPDIR", "/tmp")
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(executable_path=settings.BROWSER_WORKFLOW_CHROMIUM,
                                                  timeout=10_000, env=browser_env)
            context = browser.new_context(offline=True, accept_downloads=False, service_workers="block")
            context.route("**/*", serve_demo)
            page = context.new_page()
            page.set_default_timeout(1_500)
            for step in document["steps"]:
                action = step["action"]
                skipped = action == "verify" or step.get("safety_class") == "final_submit"
                try:
                    message = "Readback skipped after dry run." if action == "verify" else run_step(page, step, values)
                    if blocked_requests or page.url != DEMO_URL:
                        raise DemoStepError("The browser attempted navigation outside the demo form.")
                except (DemoStepError, Error) as error:
                    message = str(error) if isinstance(error, DemoStepError) else "Browser action did not complete."
                    results.append({"id": step["id"], "outcome": "Failed", "message": message})
                    return False, results
                results.append({"id": step["id"], "outcome": "Skipped" if skipped else "Passed", "message": message})
            context.close()
            browser.close()
    except Error:
        raise ProviderError("Chromium could not start. Check the local Playwright browser installation.") from None
    return True, results
