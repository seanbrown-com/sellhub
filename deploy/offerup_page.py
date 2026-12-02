"""Constrained controls for the OfferUp pilot's owner-opened posting form."""
from base64 import b64decode
from decimal import Decimal, InvalidOperation
from urllib.parse import urljoin, urlsplit
from uuid import UUID

from .viewer_policy import OFFERUP_HOME, offerup_url, profile_identity


class OfferUpPageError(Exception):
    pass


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
    if await locator.count() != 1 or not await locator.is_visible():
        raise OfferUpPageError(f"Could not identify one visible {label} control.")
    return locator


async def prepare_listing(page, values, labels, photos):
    if not offerup_url(page.url) or urlsplit(page.url).hostname not in {"offerup.com", "www.offerup.com"}:
        raise OfferUpPageError("Open the OfferUp posting form first.")
    await visible_control(page.get_by_role("button", name="Post item", exact=True), "Post item")
    controls = {}
    for key in ("title", "description", "price"):
        label = labels[key]
        controls[key] = await visible_control(page.get_by_label(label, exact=True), label)
    upload = page.get_by_label(labels["photos"], exact=True)
    if await upload.count() != 1 or await upload.get_attribute("type") != "file":
        raise OfferUpPageError("Could not identify one photo file input.")
    files = [{"name": photo["name"], "mimeType": "image/jpeg", "buffer": b64decode(photo["buffer"], validate=True)}
             for photo in photos]
    for key, control in controls.items():
        await control.fill(values[key])
        if await control.input_value() != values[key]:
            raise OfferUpPageError(f"The {labels[key]} field did not keep its approved value.")
    await upload.set_input_files(files)


async def verify_listing(page, profile, title, price, seller_label, price_label):
    remote_id = listing_identity(page.url)
    if not remote_id:
        raise OfferUpPageError("Open the OfferUp listing page after posting.")
    await page.reload(wait_until="domcontentloaded", timeout=10_000)
    if listing_identity(page.url) != remote_id:
        raise OfferUpPageError("OfferUp did not return the same listing after reload.")
    await visible_control(page.get_by_role("heading", name=title, exact=True), "approved title")
    seller = await visible_control(page.get_by_role("link", name=seller_label, exact=True), "seller profile")
    if profile_identity(urljoin(page.url, await seller.get_attribute("href") or "")) != profile:
        raise OfferUpPageError("The listing seller did not match the connected account.")
    amount = await visible_control(page.get_by_label(price_label, exact=True), "price")
    try:
        shown_price = Decimal((await amount.inner_text()).strip().removeprefix("$").replace(",", ""))
    except InvalidOperation:
        raise OfferUpPageError("The displayed OfferUp price could not be read.") from None
    if shown_price != Decimal(price):
        raise OfferUpPageError("The published OfferUp price did not match the approved draft.")
    return {"remote_id": remote_id, "url": OFFERUP_HOME + "item/detail/" + remote_id}
