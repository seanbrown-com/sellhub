"""Constrained controls for the OfferUp pilot's owner-opened posting form."""
import re
from base64 import b64decode
from decimal import Decimal, InvalidOperation
from urllib.parse import urljoin, urlsplit
from uuid import UUID

from .viewer_policy import OFFERUP_HOME, offerup_url, profile_identity

PLACEHOLDER_PREFIX = "Placeholder: "
UNLABELED_PHOTO_INPUT = "Photo file input"
PHOTO_FILE_INPUTS = 'input[type="file"]:enabled:not([webkitdirectory])'
IMAGE_ACCEPT = '[accept*="image/" i], [accept*=".jpg" i], [accept*=".jpeg" i], [accept*=".png" i], [accept*=".webp" i]'
POSTING_CONTAINERS = 'form, dialog, [role="form"], [role="dialog"], main, [role="main"]'
LISTING_INPUTS = 'input:is(:not([type]), [type="text"], [type="number"], [type="tel"])'
LISTING_FIELDS = f':is({LISTING_INPUTS}, textarea):enabled:not([readonly])'
FIELD_NAMES = ("title", "description", "price")


class OfferUpPageError(Exception):
    def __init__(self, message, code="verification_failed"):
        super().__init__(message)
        self.code = code


async def check_page(page, response=None):
    if response is not None and response.status == 429:
        raise OfferUpPageError("OfferUp asked you to slow down. Wait before checking again.", "site_rate_limit")
    challenge = page.get_by_role("heading", name="Verify you are human", exact=True)
    if (response is not None and response.status == 403) or await challenge.count():
        raise OfferUpPageError("OfferUp requires your attention. Complete any account prompt in the viewer.",
                               "account_challenge")
    if (response is not None and response.status == 401) or urlsplit(page.url).path.rstrip("/") in {"/login", "/signin"}:
        raise OfferUpPageError("The OfferUp session needs sign-in. Reconnect the seller browser.", "auth_expired")


def listing_identity(url):
    if not offerup_url(url):
        return ""
    parts = urlsplit(url)
    path = parts.path.strip("/").split("/")
    if parts.hostname not in {"offerup.com", "www.offerup.com"} or len(path) != 3 or path[:2] != ["item", "detail"]:
        return ""
    try:
        return str(UUID(path[2])) if len(path[2]) == 36 else ""
    except ValueError:
        return ""


async def visible_control(locator, label):
    count = await locator.count()
    if count > 1:
        raise OfferUpPageError(f"More than one control matches {label}.", "selector_ambiguous")
    if not count or not await locator.is_visible():
        raise OfferUpPageError(f"Could not identify one visible {label} control.", "selector_missing")
    return locator


async def posting_form(page, labels=None):
    await check_page(page)
    if not offerup_url(page.url) or urlsplit(page.url).hostname not in {"offerup.com", "www.offerup.com"}:
        raise OfferUpPageError("Open the OfferUp posting form first.")

    scopes = page.locator(POSTING_CONTAINERS).filter(visible=True)
    if labels is None:
        scopes = scopes.filter(has=page.locator("textarea:visible")).filter(has=page.locator(PHOTO_FILE_INPUTS))
        scopes = scopes.filter(has=page.locator(LISTING_INPUTS).filter(visible=True))
    else:
        for key in FIELD_NAMES:
            scopes = scopes.filter(has=listing_field(page, labels[key]))
    # A dialog or main landmark can wrap the form. Match the innermost container.
    scopes = scopes.filter(has_not=scopes)
    count = await scopes.count()
    if count == 1:
        return scopes
    if count > 1:
        raise OfferUpPageError("More than one OfferUp form matches. Leave only the posting form open and try again.",
                               "selector_ambiguous")

    button = page.get_by_role("button", name=re.compile(r"^Post item$", re.IGNORECASE)).filter(visible=True)
    if await button.count() == 1:
        form = button.locator("xpath=ancestor::*[self::form or self::dialog or @role='dialog'][1]")
        return form if await form.count() == 1 else page
    raise OfferUpPageError(
        "Open the posting form in the OfferUp viewer and leave it open. Check that the title, description, and price "
        "fields are visible and their labels match the Sell Hub form.",
        "selector_missing",
    )


def posting_input(form, label):
    if label == UNLABELED_PHOTO_INPUT:
        return form.locator("input[type=file]")
    if label.startswith(PLACEHOLDER_PREFIX):
        return form.get_by_placeholder(label[len(PLACEHOLDER_PREFIX):], exact=True)
    return form.get_by_label(label, exact=True)


def listing_field(form, label):
    return posting_input(form, label).and_(form.locator(LISTING_FIELDS)).filter(visible=True)


async def photo_input(form, label):
    inputs = form.locator(PHOTO_FILE_INPUTS)
    automatic = not label or label == UNLABELED_PHOTO_INPUT
    if not automatic:
        inputs = inputs.and_(posting_input(form, label))
    count = await inputs.count()
    if count > 1:
        if automatic:
            images = inputs.and_(form.locator(IMAGE_ACCEPT))
            if await images.count() == 1:
                return images
        raise OfferUpPageError(
            "More than one OfferUp upload field matches. Enter the photo input label to choose the right one.",
            "selector_ambiguous",
        )
    if not count:
        raise OfferUpPageError(
            "Sell Hub could not find the photo input. Open the part of the OfferUp posting form that shows the photo button "
            "and try again. Clear the optional photo input label to use automatic detection.",
            "selector_missing",
        )
    return inputs


async def prepare_listing(page, values, labels, photos):
    form = await posting_form(page, labels)
    controls = {}
    for key in FIELD_NAMES:
        controls[key] = await visible_control(listing_field(form, labels[key]), key)
    upload = await photo_input(form, labels.get("photos"))
    if len(photos) > 1 and await upload.get_attribute("multiple") is None:
        raise OfferUpPageError(
            "This OfferUp field accepts one photo at a time. Select one photo in the listing preview and try again."
        )
    files = [{"name": photo["name"], "mimeType": "image/jpeg", "buffer": b64decode(photo["buffer"], validate=True)}
             for photo in photos]
    for key, control in controls.items():
        await control.fill(values[key])
        if await control.input_value() != values[key]:
            raise OfferUpPageError(f"The {key} field did not keep its approved value.")
    await upload.set_input_files(files)


async def refresh_listing(page, profile, remote_id, seller_label):
    await check_page(page)
    if not remote_id or listing_identity(page.url) != remote_id:
        raise OfferUpPageError("Open the exact OfferUp listing in the viewer.")
    response = await page.reload(wait_until="domcontentloaded", timeout=10_000)
    await check_page(page, response)
    if response is None or not response.ok or listing_identity(page.url) != remote_id:
        raise OfferUpPageError("OfferUp did not return that listing after reload.")
    seller = await visible_control(page.get_by_role("link", name=seller_label, exact=True), "seller profile")
    if profile_identity(urljoin(page.url, await seller.get_attribute("href") or "")) != profile:
        raise OfferUpPageError("The listing seller did not match the connected account.")


async def displayed_price(page, price_label):
    amount = await visible_control(page.get_by_label(price_label, exact=True), "price")
    try:
        price = Decimal((await amount.inner_text()).strip().removeprefix("$").replace(",", ""))
    except InvalidOperation:
        raise OfferUpPageError("The displayed OfferUp price could not be read.") from None
    if not price.is_finite() or price <= 0:
        raise OfferUpPageError("The displayed OfferUp price could not be read.")
    return price


async def verify_listing(page, profile, title, price, seller_label, price_label):
    remote_id = listing_identity(page.url)
    await refresh_listing(page, profile, remote_id, seller_label)
    await visible_control(page.get_by_role("heading", name=title, exact=True), "approved title")
    if await displayed_price(page, price_label) != Decimal(price):
        raise OfferUpPageError("The published OfferUp price did not match the approved draft.")
    return {"remote_id": remote_id, "url": OFFERUP_HOME + "item/detail/" + remote_id}


async def verify_status(page, profile, remote_id, seller_label, status_label, price_label=""):
    await refresh_listing(page, profile, remote_id, seller_label)
    control = await visible_control(page.get_by_label(status_label, exact=True), "listing status")
    state = {"available": "active", "active": "active", "sold": "sold", "archived": "ended",
             "expired": "expired", "removed": "removed", "suspended": "suspended"}.get(
        (await control.inner_text()).strip().casefold(),
    )
    if not state:
        raise OfferUpPageError("The listing does not display a recognizable status.")
    result = {"remote_id": remote_id, "state": state}
    if price_label and state == "active":
        result["price"] = str(await displayed_price(page, price_label))
    return result


async def pick_form_label(page, x, y):
    form = await posting_form(page)
    selected = await page.evaluate_handle("""([x, y]) => {
        const hit = document.elementFromPoint(x, y);
        let control = hit?.closest('input, textarea, select') || hit?.closest('label')?.control;
        const labelId = hit?.closest('[id]')?.id;
        if (!control && labelId) {
            const named = document.querySelectorAll('input[aria-labelledby], textarea[aria-labelledby], select[aria-labelledby]');
            const matching = [...named].filter(node => node.getAttribute('aria-labelledby').split(/\\s+/).includes(labelId));
            if (matching.length === 1) control = matching[0];
        }
        if (!control || !['text', 'number', 'tel', 'file', 'textarea', 'select-one'].includes(control.type) ||
            ['current-password', 'new-password', 'one-time-code', 'username'].includes(control.autocomplete)) {
            return null;
        }
        return control;
    }""", [x, y])
    try:
        control = selected.as_element()
        if control is not None:
            names, placeholder, is_file = await control.evaluate("""node => {
                const text = element => element?.textContent.trim() || '';
                const referenced = (node.getAttribute('aria-labelledby') || '').split(/\\s+/)
                    .map(id => text(document.getElementById(id))).filter(Boolean).join(' ');
                return [[referenced, node.getAttribute('aria-label'), [...node.labels].map(text).join(' ')],
                        node.getAttribute('placeholder'), node.type === 'file'];
            }""")
            candidates = [name and " ".join(name.split()) for name in names]
            if placeholder:
                candidates.append(PLACEHOLDER_PREFIX + placeholder.strip())
            if is_file:
                candidates.append(UNLABELED_PHOTO_INPUT)
            for name in candidates:
                if not name or not name.isprintable() or len(name) > 100:
                    continue
                locator = posting_input(form, name)
                if await locator.count() == 1 and await locator.evaluate("(node, selected) => node === selected", control):
                    return name
    finally:
        await selected.dispose()
    raise OfferUpPageError("Choose an input or its label inside the OfferUp posting form.", "selector_missing")
