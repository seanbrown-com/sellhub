"""Bounded Playwright helpers for Craigslist's first-party seller pages."""
import re
from base64 import b64decode
from decimal import Decimal
from hashlib import sha256
from urllib.parse import urljoin, urlsplit

from .viewer_policy import CRAIGSLIST_ACCOUNT, craigslist_listing


EMAIL = re.compile(r"[a-z0-9.!#$%&'*+/=?^_`{|}~-]+@[a-z0-9.-]+\.[a-z]{2,}", re.I)
ACCOUNT_HOST = "accounts.craigslist.org"
POST_HOST = "post.craigslist.org"
UNAVAILABLE = re.compile(
    r"(?:this posting has (?:expired|been (?:deleted by its author|removed|flagged for removal)))[.!]?", re.I,
)
VISIBLE_TEXT_NODES = """elements => elements.flatMap(element => {
    const text = [];
    const nodes = document.createTreeWalker(element, NodeFilter.SHOW_TEXT);
    while (nodes.nextNode()) {
        const node = nodes.currentNode;
        if (node.parentElement.checkVisibility()) text.push(node.textContent);
    }
    return text;
})"""


class CraigslistPageError(Exception):
    pass


def seller_fingerprint(email):
    return sha256(email.strip().casefold().encode()).hexdigest()


async def dashboard(page, fingerprint):
    response = await page.goto(CRAIGSLIST_ACCOUNT, wait_until="domcontentloaded", timeout=8_000)
    actual = urlsplit(page.url)
    if (response is None or not response.ok or actual.hostname != ACCOUNT_HOST
            or actual.path.rstrip("/") != "/login/home"):
        raise CraigslistPageError("Open your Craigslist account dashboard and complete any sign-in prompts.")
    logout = page.locator("a[href*='/logout'], form[action*='/logout']").or_(
        page.get_by_role("button", name=re.compile(r"^log\s*out$", re.I)),
    )
    if not await logout.filter(visible=True).count():
        raise CraigslistPageError("Sign in to Craigslist before using the seller workflow.")
    account_labels = page.locator("header, h1, h2, #accountEmail, .account-email, .account-info")
    candidates = set(EMAIL.findall("\n".join(await account_labels.evaluate_all(VISIBLE_TEXT_NODES))))
    if not candidates:
        # Older versions render the account address as plain text next to the sign-out control.
        controls = await logout.locator("..").evaluate_all(VISIBLE_TEXT_NODES)
        candidates = set(EMAIL.findall("\n".join(controls)))
    if {seller_fingerprint(email) for email in candidates} != {fingerprint}:
        raise CraigslistPageError("Craigslist's account page did not show the expected seller email.")


async def text_field(page, selector, label):
    field = page.locator(selector)
    if not await field.count():
        field = page.get_by_label(label)
    if await field.count() != 1 or not await field.is_visible() or not await field.is_editable():
        raise CraigslistPageError("Open the Craigslist posting details page with the title, description, and price fields.")
    return field


async def fill_details(page, values):
    if urlsplit(page.url).hostname != POST_HOST:
        raise CraigslistPageError("Open the Craigslist posting form in the viewer first.")
    title = await text_field(page, "#PostingTitle, input[name=PostingTitle]", re.compile(r"posting title|^title$", re.I))
    body = await text_field(page, "#PostingBody, textarea[name=PostingBody]", re.compile(r"description", re.I))
    price = await text_field(page, "#price, input[name=price]", re.compile(r"price", re.I))
    for field, value in ((title, values["title"]), (body, values["description"]), (price, values["price"])):
        await field.fill(value, timeout=2_000)
        if await field.input_value() != value:
            raise CraigslistPageError("A posting field did not keep its approved value. Check the values in the viewer.")


async def add_photos(page, photos):
    upload = page.locator("input[type=file]")
    if (urlsplit(page.url).hostname != POST_HOST or await upload.count() != 1
            or not await upload.is_enabled()):
        raise CraigslistPageError("Continue to Craigslist's Add images page and leave it open in the viewer.")
    if len(photos) > 1 and await upload.get_attribute("multiple") is None:
        raise CraigslistPageError("This Craigslist photo form accepts one file at a time. Select one photo and retry.")
    await upload.set_input_files([
        {"name": photo["name"], "mimeType": "image/jpeg", "buffer": b64decode(photo["buffer"], validate=True)}
        for photo in photos
    ], timeout=4_000)


async def verify_listing(dashboard_page, page, fingerprint, url, *, title=None, price=None):
    target = craigslist_listing(url)
    if not target:
        raise CraigslistPageError("Enter the full public Craigslist listing URL.")
    remote_id, canonical_url = target
    await dashboard(dashboard_page, fingerprint)
    if title is not None:
        links = await dashboard_page.locator("a[href]").evaluate_all("links => links.map(link => link.href)")
        if not any(craigslist_listing(urljoin(dashboard_page.url, link)) == target for link in links):
            raise CraigslistPageError("The exact public listing link is missing from this Craigslist seller dashboard.")
    response = await page.goto(canonical_url, wait_until="domcontentloaded", timeout=8_000)
    if response is None or craigslist_listing(page.url) != target:
        raise CraigslistPageError("Craigslist did not load the exact public listing URL.")
    title_field = page.locator("#titletextonly")
    if title is None:
        if response.status in {200, 404, 410} and not await title_field.count():
            for heading in await page.get_by_role("heading").all_inner_texts():
                if UNAVAILABLE.fullmatch(heading.strip()):
                    return {"remote_id": remote_id, "url": canonical_url, "state": "ended"}
        raise CraigslistPageError("Craigslist did not confirm removal of this exact listing.")
    price_field = page.locator(".postingtitle .price")
    if response.ok and await title_field.count() == 1 and await price_field.count() == 1:
        observed_title = " ".join((await title_field.inner_text()).split())
        observed_price = (await price_field.inner_text()).strip().replace(",", "")
        if (observed_title == " ".join(title.split()) and re.fullmatch(r"\$\d+(?:\.\d{1,2})?", observed_price)
                and Decimal(observed_price[1:]) == Decimal(price)):
            return {"remote_id": remote_id, "url": canonical_url, "state": "active"}
    raise CraigslistPageError("The public Craigslist page does not show the approved title and price yet.")
