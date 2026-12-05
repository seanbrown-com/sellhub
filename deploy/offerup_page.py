"""Constrained controls for the OfferUp pilot's owner-opened posting form."""
import asyncio
import re
from base64 import b64decode
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from urllib.parse import urljoin, urlsplit
from uuid import UUID

from .viewer_policy import OFFERUP_HOME, offerup_url, profile_identity

PLACEHOLDER_PREFIX = "Placeholder: "
UNLABELED_PHOTO_INPUT = "Photo file input"
PHOTO_FILE_INPUTS = 'input[type="file"]:enabled:not([webkitdirectory])'
IMAGE_ACCEPT = '[accept*="image/" i], [accept*=".jpg" i], [accept*=".jpeg" i], [accept*=".png" i], [accept*=".webp" i]'
POSTING_CONTAINERS = 'form, dialog, [role="form"], [role="dialog"], main, [role="main"]'
POST_FORM_TITLE = re.compile(r"^Post an item$", re.IGNORECASE)
LISTING_INPUTS = 'input:is(:not([type]), [type="text"], [type="number"], [type="tel"])'
LISTING_FIELDS = f':is({LISTING_INPUTS}, textarea):enabled:not([readonly])'
FIELD_NAMES = ("title", "description", "price")
PHOTO_COUNT = re.compile(r"\b(\d+)\s*/\s*\d+\s+photos?\b", re.IGNORECASE)
ADD_PHOTOS = re.compile(r"^Add photos?$", re.IGNORECASE)
POST_ITEM = re.compile(r"^Post item$", re.IGNORECASE)
POST_LOCATION_FIELD = "PostItemForm.LocationField"
ZIP_CODE = re.compile(r"[0-9]{5}")
USD_PRICE = re.compile(r"\$?\s*(?:(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)(?:\.[0-9]*)?|\.[0-9]+)")
PHOTO_CONFIRM_TIMEOUT = 10_000
UPLOAD_FAILURE = re.compile(r"^Some media failed to upload(?:\. Please try again)?\.?$", re.IGNORECASE)
UPLOAD_ERROR_MESSAGE = "OfferUp reported that some photos failed to upload. Review the photo error in the viewer."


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


async def signed_in_profile(page):
    response = await page.goto(OFFERUP_HOME, wait_until="domcontentloaded", timeout=8_000)
    await check_page(page, response)
    if response is None or not response.ok or page.url.rstrip("/") not in {
        OFFERUP_HOME.rstrip("/"), "https://www.offerup.com",
    }:
        raise OfferUpPageError("OfferUp did not return its home page for account verification.", "account_profile")
    profile_id = await page.evaluate("""() => {
        const scripts = document.querySelectorAll('script#__NEXT_DATA__[type="application/json"]');
        if (scripts.length !== 1) return '';
        let data;
        try {
            data = JSON.parse(scripts[0].textContent);
        } catch {
            return '';
        }
        const state = data?.props?.pageProps?.initialApolloState;
        const ref = state?.ROOT_QUERY?.me?.__ref;
        if (typeof ref !== 'string' || !/^User:[0-9]{1,32}$/.test(ref)) return '';
        const user = state[ref];
        if (user?.__typename !== 'User') return '';
        const id = Number.isSafeInteger(user.id) ? String(user.id) : user.id;
        return typeof id === 'string' && `User:${id}` === ref ? id : '';
    }""")
    if not profile_id:
        raise OfferUpPageError("Sell Hub could not confirm the signed-in OfferUp account. Sign in and try again.",
                               "account_profile")
    return OFFERUP_HOME + "p/" + profile_id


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
    photo_control = page.locator(PHOTO_FILE_INPUTS).or_(add_photos_control(page))
    if labels is None:
        scopes = scopes.filter(has=page.locator("textarea:visible")).filter(has=photo_control)
        scopes = scopes.filter(has=page.locator(LISTING_INPUTS).filter(visible=True))
    else:
        for key in FIELD_NAMES:
            scopes = scopes.filter(has=listing_field(page, labels[key]))
        with_photos = scopes.filter(has=photo_control)
        if await with_photos.count():
            scopes = with_photos
    # A dialog or main landmark can wrap the form. Match the innermost container.
    scopes = scopes.filter(has_not=scopes)
    count = await scopes.count()
    if count == 1:
        return scopes
    if count > 1:
        raise OfferUpPageError("More than one OfferUp form matches. Leave only the posting form open and try again.",
                               "selector_ambiguous")

    dialog = page.get_by_role("dialog", name=POST_FORM_TITLE).or_(
        page.locator('dialog, [role="dialog"]').filter(has=page.get_by_text(POST_FORM_TITLE).filter(visible=True)),
    ).filter(visible=True)
    if await dialog.count() == 1:
        return dialog

    button = page.get_by_role("button", name=POST_ITEM).filter(visible=True)
    if await button.count() == 1:
        form = button.locator("xpath=ancestor::*[self::form or self::dialog or @role='dialog'][1]")
        return form if await form.count() == 1 else page
    raise OfferUpPageError(
        "Open the posting form in the OfferUp viewer. Click Post on OfferUp home and leave the Post an item dialog "
        "open in the selected viewer tab.",
        "selector_missing",
    )


def posting_input(form, label):
    if label == UNLABELED_PHOTO_INPUT:
        return form.locator("input[type=file]")
    if label.startswith(PLACEHOLDER_PREFIX):
        return form.get_by_placeholder(label[len(PLACEHOLDER_PREFIX):], exact=True)
    return form.get_by_label(label, exact=True)


def listing_field(form, label):
    field = posting_input(form, label)
    if label == "Description":
        field = field.or_(form.get_by_label("Description (Optional)", exact=True))
    return field.and_(form.locator(LISTING_FIELDS)).filter(visible=True)


async def listing_controls(form, labels):
    controls = {}
    for key in FIELD_NAMES:
        control = listing_field(form, labels[key])
        count = await control.count()
        if count != 1:
            raise OfferUpPageError(
                f'Sell Hub needs one visible {key} field for “{labels[key]}”. Use Pick form label in the OfferUp viewer.',
                "selector_ambiguous" if count > 1 else "selector_missing",
            )
        controls[key] = control
    return controls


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


async def photo_target(page, form, label):
    from playwright.async_api import Error as PlaywrightError

    if not label or label == UNLABELED_PHOTO_INPUT or ADD_PHOTOS.fullmatch(label):
        label = None
        button = add_photos_control(form)
        if await button.count() == 1 and not await button.evaluate("node => node.type === 'submit' && Boolean(node.form)"):
            try:
                async with page.expect_file_chooser(timeout=4_000) as event:
                    await button.click(timeout=4_000)
                chooser = await event.value
                return chooser.set_files, chooser.is_multiple()
            except PlaywrightError:
                # Some layouts expose an input that can accept files directly.
                pass
    upload = await photo_input(form, label)
    return upload.set_input_files, await upload.get_attribute("multiple") is not None


def add_photos_control(scope):
    return scope.get_by_role("button", name=ADD_PHOTOS).or_(
        scope.locator("label[for]").filter(has_text=ADD_PHOTOS),
    ).filter(visible=True)


async def photo_scope(page, form):
    if form is page:
        return page.locator("body")
    dialog = form.locator("xpath=ancestor-or-self::*[self::dialog or @role='dialog'][1]")
    return dialog if await dialog.count() == 1 else form


async def visible_photo_counts(scope):
    return PHOTO_COUNT.findall(await scope.inner_text(timeout=3_000))


def upload_failure(page):
    return page.get_by_text(UPLOAD_FAILURE).filter(visible=True).first


async def check_upload_failure(page):
    if await upload_failure(page).is_visible():
        raise OfferUpPageError(UPLOAD_ERROR_MESSAGE, "photo_upload_failed")


async def wait_for_photos(page, scope, expected):
    from playwright.async_api import expect

    counter = re.compile(rf"\b{expected}\s*/\s*\d+\s+photos?\b", re.IGNORECASE)
    message = "OfferUp did not show all approved photos. Check the posting form for an upload error before trying again."
    try:
        await expect(scope).to_contain_text(counter, use_inner_text=True, timeout=PHOTO_CONFIRM_TIMEOUT)
    except AssertionError:
        await check_upload_failure(page)
        raise OfferUpPageError(message, "photo_count_unverified") from None
    await check_upload_failure(page)
    if await visible_photo_counts(scope) != [str(expected)]:
        raise OfferUpPageError(message, "photo_count_unverified")


def parse_usd_price(value):
    value = value.strip()
    if not USD_PRICE.fullmatch(value):
        return None
    amount = Decimal(value.removeprefix("$").strip().replace(",", ""))
    return amount if amount > 0 else None


async def check_price(control, approved):
    await control.blur(timeout=2_000)
    actual = parse_usd_price(await control.input_value(timeout=2_000))
    expected = Decimal(approved)
    if actual != expected:
        observed = f"shows ${actual:f}" if actual is not None else "does not show a valid price"
        raise OfferUpPageError(f"OfferUp {observed}. The approved price is ${expected:.2f}.")


def normalize_location(value):
    if not isinstance(value, str) or not value.isprintable():
        return ""
    city, separator, state = value.rpartition(",")
    city, state = " ".join(city.split()), state.strip().upper()
    if not separator or not city or "," in city or not re.fullmatch(r"[A-Z]{2}", state):
        return ""
    return f"{city}, {state}"


async def posting_location(row):
    text = " ".join((await row.inner_text(timeout=2_000)).split())
    text = re.sub(r"^Location\s+|\s+(?:Edit|Set location)$", "", text, flags=re.IGNORECASE)
    return normalize_location(text)


def matches_location(observed, expected):
    return bool(observed and observed.casefold() == expected.casefold())


async def check_posting_location(scope, expected):
    row = await visible_control(scope.get_by_test_id(POST_LOCATION_FIELD).filter(visible=True), "listing location")
    location = await posting_location(row)
    if not matches_location(location, expected):
        displayed = f"shows {location}" if location else "has no confirmed city"
        raise OfferUpPageError(f"OfferUp {displayed}. Set Location to {expected} in the posting form.")


def location_suggestion(location, zip_code):
    city, state = location.rsplit(", ", 1)
    name = r"\s+".join(re.escape(word) for word in city.split())
    postal = re.escape(zip_code) if zip_code else r"[0-9]{5}(?:-[0-9]{4})?"
    suffix = rf"{postal}|USA?|United States(?: of America)?"
    return re.compile(rf"^\s*(?:{postal}[,\s]+)?{name}[,\s]+{state}(?:[,\s]+(?:{suffix}))*\s*$", re.IGNORECASE)


async def apply_posting_location(page, scope, location, zip_code):
    from playwright.async_api import Error as PlaywrightError, expect

    row = await visible_control(scope.get_by_test_id(POST_LOCATION_FIELD).filter(visible=True), "listing location")
    if matches_location(await posting_location(row), location):
        return
    edit = await visible_control(row.get_by_role("button", name=re.compile(r"^(Edit|Set location)$", re.IGNORECASE)),
                                 "location editor")
    picker = page.get_by_role("dialog", name="Set my location", exact=True).filter(visible=True)
    try:
        await edit.click(timeout=3_000)
        search = picker.get_by_role("combobox", name="Search by city, state, or zip code", exact=True)
        await search.fill(zip_code or location, timeout=4_000)
        option = picker.get_by_role("option", name=location_suggestion(location, zip_code)).filter(visible=True)
        await option.first.wait_for(timeout=5_000)
        if await option.count() != 1:
            raise OfferUpPageError(f"OfferUp shows several matches for {location}. Choose one in the viewer or enter a ZIP code.",
                                   "location_ambiguous")
        await option.click(timeout=3_000)
        await expect(search).to_have_value(re.compile(rf"^{re.escape(location)}$", re.IGNORECASE), timeout=5_000)
        await picker.get_by_role("button", name="Apply", exact=True).click(timeout=5_000)
        await picker.wait_for(state="hidden", timeout=4_000)
    except (PlaywrightError, AssertionError):
        raise OfferUpPageError(f"OfferUp could not apply {location}. Check the location picker and try a ZIP code "
                               "or select the location in the viewer.", "location_unverified") from None
    await check_posting_location(scope, location)


async def prepare_listing(page, values, labels, photos, location, zip_code=""):
    from playwright.async_api import Error as PlaywrightError

    location = normalize_location(location)
    if not location or (zip_code and not ZIP_CODE.fullmatch(zip_code)):
        raise OfferUpPageError("Enter the listing city and state and, optionally, a five-digit ZIP code.")
    await check_upload_failure(page)
    form = await posting_form(page, labels)
    scope = await photo_scope(page, form)
    controls = await listing_controls(form, labels)
    counts = await visible_photo_counts(scope)
    if len(counts) != 1:
        raise OfferUpPageError("Open the OfferUp posting form with its photo count visible before filling the approved draft.")
    if int(counts[0]):
        raise OfferUpPageError("OfferUp already shows photos in this form. Clear them before filling the approved draft again.")
    if not photos:
        raise OfferUpPageError("Select and approve at least one photo in the Sell Hub listing preview.")
    files = [{"name": photo["name"], "mimeType": "image/jpeg", "buffer": b64decode(photo["buffer"], validate=True)}
             for photo in photos]
    for key, control in controls.items():
        await control.fill(values[key])
        if key == "price":
            await check_price(control, values[key])
        elif await control.input_value() != values[key]:
            raise OfferUpPageError(f"The {key} field did not keep its approved value.")
    await apply_posting_location(page, scope, location, zip_code)
    set_files, multiple = await photo_target(page, scope, labels.get("photos"))
    if len(files) > 1 and not multiple:
        raise OfferUpPageError(
            "This OfferUp field accepts one photo at a time. Select one photo in the listing preview and try again."
        )
    try:
        await set_files(files, timeout=8_000)
    except PlaywrightError:
        raise OfferUpPageError("OfferUp’s photo control could not accept the approved files. Check the form and try again.",
                               "photo_selection_failed") from None
    await wait_for_photos(page, scope, len(files))
    await check_posting_location(scope, location)
    return location


async def open_posting_dialog(page, labels):
    try:
        await posting_form(page, labels)
        return
    except OfferUpPageError:
        await check_page(page)
    name = re.compile(r"^(?:\+\s*)?post(?: an item)?$", re.I)
    control = page.get_by_role("button", name=name).or_(page.get_by_role("link", name=name)).filter(visible=True)
    opener = await visible_control(control, "Post")
    await opener.click(timeout=4_000)


async def check_post_button(page, values, labels, photo_count, location):
    await check_upload_failure(page)
    form = await posting_form(page, labels)
    for key, field in (await listing_controls(form, labels)).items():
        if key == "price":
            await check_price(field, values[key])
        elif await field.input_value(timeout=2_000) != values[key]:
            raise OfferUpPageError(f"The OfferUp {key} differs from the approved draft. Fill the approved fields again.")
    scope = await photo_scope(page, form)
    await check_posting_location(scope, location)
    button = scope.get_by_role("button", name=POST_ITEM).filter(visible=True)
    displayed = await visible_photo_counts(scope)
    if len(displayed) != 1 or int(displayed[0]) != photo_count or photo_count < 1:
        raise OfferUpPageError("Check that OfferUp shows the approved photo count before using Post on OfferUp.")
    button = await visible_control(button, "Post item")
    if not await button.is_enabled(timeout=2_000):
        raise OfferUpPageError("OfferUp's Post item button is disabled. Complete the required fields in the viewer.")
    return button


async def post_result(page):
    checks = (
        asyncio.create_task(page.wait_for_url(lambda url: bool(listing_identity(url)),
                                             wait_until="domcontentloaded", timeout=9_000)),
        asyncio.create_task(upload_failure(page).wait_for(state="visible", timeout=9_000)),
    )
    try:
        await asyncio.wait(checks, return_when=asyncio.FIRST_COMPLETED)
        if await upload_failure(page).is_visible():
            raise OfferUpPageError(UPLOAD_ERROR_MESSAGE, "post_unverified")
        return listing_identity(page.url)
    finally:
        for check in checks:
            check.cancel()
        await asyncio.gather(*checks, return_exceptions=True)


async def submit_listing(page, values, labels, photo_count, location):
    from playwright.async_api import Error as PlaywrightError

    try:
        if listing_identity(page.url):
            raise OfferUpPageError("The viewer is already on an OfferUp listing. Verify that listing first.")
        location = normalize_location(location)
        if not location:
            raise OfferUpPageError("Prepare the draft with its listing city and state before posting.")
        button = await check_post_button(page, values, labels, photo_count, location)
    except OfferUpPageError as error:
        raise OfferUpPageError(str(error), "post_not_attempted") from None
    except PlaywrightError:
        raise OfferUpPageError("The OfferUp form changed during the check. Open the form and try again.",
                               "post_not_attempted") from None
    try:
        await button.click(timeout=5_000)
        remote_id = await post_result(page)
        if remote_id:
            return {"remote_id": remote_id, "url": OFFERUP_HOME + "item/detail/" + remote_id}
    except PlaywrightError:
        pass
    raise OfferUpPageError("OfferUp did not return a listing page after the post attempt. Check your OfferUp listings.",
                           "post_unverified")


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
    price = parse_usd_price(await amount.inner_text())
    if price is None:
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


async def my_items_status(page, profile, target):
    from playwright.async_api import TimeoutError as PlaywrightTimeout

    if await signed_in_profile(page) != profile:
        raise OfferUpPageError("The signed-in OfferUp account differs from the seller that published this listing.")
    name = re.compile(r"^my items$", re.I)
    my_items = page.get_by_role("link", name=name).or_(page.get_by_role("menuitem", name=name)).filter(visible=True)
    if not await my_items.count():
        menu = page.get_by_role("button", name=re.compile(r"^(?:my )?(?:profile|account|user)(?: menu)?$", re.I))
        menu = menu.filter(visible=True).or_(
            page.locator('header button[aria-haspopup="menu"]:visible, [role="banner"] button[aria-haspopup="menu"]:visible'),
        )
        if await menu.count() == 1:
            await menu.click(timeout=2_000)
    try:
        await my_items.first.wait_for(timeout=5_000)
    except PlaywrightTimeout:
        raise OfferUpPageError("OfferUp did not show the My items link in this seller session.") from None
    destinations = {url for url in await my_items.evaluate_all("links => links.map(link => link.href || '')")
                    if offerup_url(url)}
    if len(destinations) != 1:
        raise OfferUpPageError("OfferUp did not show one My items destination.")
    response = await page.goto(destinations.pop(), wait_until="domcontentloaded", timeout=8_000)
    await check_page(page, response)
    if response is None or not response.ok:
        raise OfferUpPageError("OfferUp did not load the seller's My items page.")
    remote_id = target.get("remote_id", "")
    url = OFFERUP_HOME + "item/detail/" + remote_id
    if remote_id and listing_identity(url) != remote_id:
        return {}
    if not remote_id and not target.get("submitted_at"):
        return {}
    cards = page.locator(f'a[href*="/item/detail/{remote_id}"]:visible')
    try:
        await cards.first.wait_for(timeout=5_000)
    except PlaywrightTimeout:
        return {}
    scopes = await cards.evaluate_all("""(links, id) => {
        const visible = el => el.checkVisibility({checkOpacity: true, checkVisibilityCSS: true});
        const itemId = link => {
            const url = new URL(link.href);
            return ['offerup.com', 'www.offerup.com'].includes(url.hostname)
                ? url.pathname.match(/^\\/item\\/detail\\/([a-f0-9-]{36})\\/?$/i)?.[1]?.toLowerCase() : null;
        };
        const states = /^(active|sold|archived|expired|removed|suspended|pending|under review)$/i;
        const price = /^\\$\\s*[\\d,]+(?:\\.\\d{1,2})?$/;
        const matches = new Map();
        for (const link of links.slice(0, 150)) {
            const currentId = itemId(link);
            if (!currentId || (id && currentId !== id)) continue;
            for (let scope = link, depth = 0; scope && depth < 7; scope = scope.parentElement, depth++) {
                if (scope.matches('main, [role="main"], body, nav, [role="list"]')) break;
                if ([...scope.querySelectorAll('a[href*="/item/detail/"]')].some(other => itemId(other) && itemId(other) !== currentId))
                    break;
                const leaves = [...scope.querySelectorAll('*')].filter(el => !el.childElementCount && visible(el));
                const prices = leaves.filter(el => price.test(el.innerText?.trim() || ''));
                const labels = leaves.filter(el => states.test(el.innerText?.trim() || '')
                    && !el.closest('button, [role="button"], [role="tab"], select, h1, h2, h3, h4, [role="heading"]'));
                if (prices.length === 1 && labels.length === 1
                    && (prices[0].parentElement.contains(labels[0]) || labels[0].parentElement.contains(prices[0])
                        || prices[0].parentElement.parentElement === labels[0].parentElement.parentElement)) {
                    matches.set(scope, {id: currentId, status: labels[0].innerText.toLowerCase().trim(),
                        price: prices[0].innerText.trim(),
                        text: scope.innerText.split('\\n').map(text => text.trim()).filter(Boolean)});
                    break;
                }
            }
        }
        return [...matches.values()];
    }""", remote_id)
    matches = []
    for card in scopes:
        state = {"active": "active", "sold": "sold", "archived": "ended", "expired": "expired",
                 "removed": "removed", "suspended": "suspended"}.get(card["status"])
        if not state or (target.get("title") and (
            target["title"] not in card["text"] or parse_usd_price(card["price"]) != Decimal(target["price"])
        )):
            continue
        matches.append({"remote_id": card["id"], "url": OFFERUP_HOME + "item/detail/" + card["id"], "state": state})
    if len(matches) != 1:
        return {}
    result = matches[0]
    if not remote_id and (result["state"] != "active" or not await confirms_recent_post(page, profile, result, target)):
        return {}
    return result


async def confirms_recent_post(page, profile, result, target):
    """Recover a lost receipt only from a recent, exact public post under this seller."""
    response = await page.goto(result["url"], wait_until="domcontentloaded", timeout=8_000)
    await check_page(page, response)
    if response is None or not response.ok or listing_identity(page.url) != result["remote_id"]:
        return False
    title = page.get_by_role("heading", name=target["title"], exact=True).filter(visible=True)
    if await title.count() != 1:
        return False
    seller_links = await page.locator('a[href*="/p/"]:visible').evaluate_all("links => links.map(link => link.href)")
    if profile not in {profile_identity(link) for link in seller_links}:
        return False
    description = " ".join(target["description"].split())
    if not description or await page.get_by_text(description, exact=True).filter(visible=True).count() != 1:
        return False
    try:
        submitted = datetime.fromisoformat(target["submitted_at"])
    except ValueError:
        return False
    if submitted.utcoffset() is None:
        return False
    posted = page.get_by_text(re.compile(r"^Posted (?:just now|(?:about )?\d+ (?:minutes?|hours?) ago) in ", re.I)).filter(visible=True)
    if await posted.count() != 1:
        return False
    recency = re.search(r"(\d+) (minutes?|hours?) ago", await posted.inner_text(), re.I)
    unit = timedelta(hours=1) if recency and recency[2].lower().startswith("hour") else timedelta(minutes=1)
    now = datetime.now(timezone.utc)
    # The web date is rounded. The entire plausible interval has to follow this attempt.
    earliest = now - unit * (int(recency[1]) + 1 if recency else 1)
    return submitted - timedelta(minutes=2) <= earliest <= submitted + timedelta(days=2)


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
