"""Bounded Playwright helpers for Craigslist's first-party seller pages."""
import json
import re
from base64 import b64decode
from datetime import datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from urllib.parse import urljoin, urlsplit

from .viewer_policy import CRAIGSLIST_ACCOUNT, craigslist_listing, craigslist_public_url, https_hostname


EMAIL = re.compile(r"[a-z0-9.!#$%&'*+/=?^_`{|}~-]+@[a-z0-9.-]+\.[a-z]{2,}", re.I)
ACCOUNT_HOST = "accounts.craigslist.org"
POST_HOST = "post.craigslist.org"
TITLE_INPUT = "#PostingTitle, input[name=PostingTitle]"
TITLE_LABEL = re.compile(r"^(?:posting )?title$", re.I)
CONDITION_SELECT = "select:is(#condition, [name=condition], [name$='[condition]'])"
OWNER_POSTING_TYPE = "for sale by owner"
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
    def __init__(self, message, code="verification_failed"):
        super().__init__(message)
        self.code = code


def label_pattern(label):
    words = [re.escape(word).replace("/", r"\/") for word in label.split()]
    return re.compile(r"^\s*" + r"\s+".join(words) + r"\s*$", re.I)


def seller_fingerprint(email):
    return sha256(email.strip().casefold().encode()).hexdigest()


async def dashboard(page, fingerprint):
    response = await page.goto(CRAIGSLIST_ACCOUNT, wait_until="domcontentloaded", timeout=8_000)
    actual = urlsplit(page.url)
    if response and response.status in {401, 403}:
        raise CraigslistPageError("Craigslist needs your attention. Sign in again in the browser viewer.", "auth_expired")
    if actual.hostname == ACCOUNT_HOST and actual.path.rstrip("/") == "/login":
        raise CraigslistPageError("Sign in again to Craigslist in the browser viewer.", "auth_expired")
    if (response is None or not response.ok or actual.hostname != ACCOUNT_HOST
            or actual.path.rstrip("/") != "/login/home"):
        raise CraigslistPageError("Open your Craigslist account dashboard and complete any sign-in prompts.")
    logout = page.locator("a[href*='/logout'], form[action*='/logout']").or_(
        page.get_by_role("button", name=re.compile(r"^log\s*out$", re.I)),
    )
    if not await logout.filter(visible=True).count():
        raise CraigslistPageError("Sign in to Craigslist before using the seller workflow.", "auth_expired")
    account_labels = page.locator("header, h1, h2, #accountEmail, .account-email, .account-info, a[href='/login/home']")
    candidates = set(EMAIL.findall("\n".join(await account_labels.evaluate_all(VISIBLE_TEXT_NODES))))
    if not candidates:
        # Older versions render the account address as plain text next to the sign-out control.
        controls = await logout.locator("..").evaluate_all(VISIBLE_TEXT_NODES)
        candidates = set(EMAIL.findall("\n".join(controls)))
    if {seller_fingerprint(email) for email in candidates} != {fingerprint}:
        raise CraigslistPageError("Craigslist's account page did not show the expected seller email.")


async def text_field(page, selector, label):
    from playwright.async_api import expect

    name = TITLE_LABEL if label == "posting title" else label_pattern(label)
    inputs = page.locator("textarea, input:is(:not([type]), [type=text], [type=number], [type=tel], [type=search])")
    field = page.locator(selector).or_(page.get_by_label(name)).and_(inputs).filter(visible=True)
    message = f"Craigslist did not show one editable {label} field. Check the posting form in the viewer."
    await wait_for_posting_control(field, message)
    if await field.count() != 1:
        raise CraigslistPageError(message)
    try:
        await expect(field).to_be_editable(timeout=2_000)
    except AssertionError:
        raise CraigslistPageError(message) from None
    return field


async def fill_details(page, values, *, reply_options=False):
    if https_hostname(page.url) != POST_HOST:
        raise CraigslistPageError("Open the Craigslist posting form in the viewer first.")
    fields = (
        ("title", TITLE_INPUT, "posting title"),
        ("description", "#PostingBody, textarea[name=PostingBody]", "description"),
        ("price", "#price, input[name=price]", "price"),
        ("zip_code", "#postal_code, input[name=postal], input[name=postal_code]", "ZIP code"),
        ("manufacturer", "input:is(#sale_manufacturer, [name=sale_manufacturer], [name$='[sale_manufacturer]'], "
                         "#manufacturer, #make, [name=manufacturer], [name=make])", "make / manufacturer"),
        ("model_number", "input:is(#sale_model, [name=sale_model], [name$='[sale_model]'], "
                         "#model, #model_number, [name=model], [name=model_number])", "model name / number"),
        ("dimensions", "input:is(#sale_size, [name=sale_size], [name$='[sale_size]'], #size, [name=size])", "size / dimensions"),
    )
    for key, selector, label in fields:
        value = values.get(key)
        if not value:
            continue
        field = await text_field(page, selector, label)
        await field.fill(value, timeout=2_000)
        if await field.input_value() != value:
            raise CraigslistPageError(f"Craigslist did not keep the approved {label}. Check the posting form in the viewer.")
    if values.get("condition_code"):
        await select_condition(page, values["condition_code"])
    if reply_options:
        await set_reply_options(page)


async def select_condition(page, condition):
    label = label_pattern("condition")
    # Craigslist replaces the native select with an unnamed jQuery UI combobox beside it.
    control = page.locator(f"{CONDITION_SELECT}, {CONDITION_SELECT} + [role=combobox]").or_(
        page.get_by_label(label).and_(page.locator("select, [role=combobox]")),
    ).or_(
        page.get_by_role("combobox", name=label),
    ).filter(visible=True)
    message = "Craigslist did not show one condition control. Choose the approved condition in the viewer."
    await wait_for_posting_control(control, message)
    if await control.count() != 1:
        raise CraigslistPageError(message)
    approved = label_pattern(condition)
    if await control.evaluate("element => element.tagName") == "SELECT":
        options = await control.locator("option").evaluate_all(
            "options => options.map(option => ({label: option.label, value: option.value, disabled: option.disabled}))",
        )
        matches = [option["value"] for option in options if not option["disabled"] and approved.fullmatch(option["label"])]
        if len(matches) == 1:
            await control.select_option(value=matches[0], timeout=2_000)
            if await control.input_value() == matches[0]:
                return
    else:
        await control.click(timeout=2_000)
        menu_id = await control.get_attribute("aria-controls") or await control.get_attribute("aria-owns")
        menu = page.locator(f"[id={json.dumps(menu_id)}]") if menu_id else page
        option = menu.get_by_role("option", name=approved).filter(visible=True)
        await wait_for_posting_control(option, "Craigslist did not offer the approved condition. Check it in the viewer.")
        if await option.count() == 1:
            await option.click(timeout=2_000)
            selected = await control.evaluate("element => element.value || element.innerText")
            backing = control.locator("xpath=preceding-sibling::*[1][self::select]").and_(page.locator(CONDITION_SELECT))
            submitted = await backing.evaluate("select => select.selectedOptions[0]?.label") if await backing.count() else selected
            if approved.fullmatch(selected or "") and approved.fullmatch(submitted or ""):
                return
    raise CraigslistPageError("Craigslist did not select the approved condition. Check it in the viewer.")


async def set_reply_options(page):
    group = page.get_by_role("group", name=label_pattern("reply options")).filter(visible=True)
    if await group.count() != 1:
        raise CraigslistPageError("Craigslist did not show the reply options. Check CL mail relay and CL chat in the viewer.")
    relay_label = re.compile(r"^\s*CL mail relay\b", re.I)
    relay = group.get_by_role("radio", name=relay_label).or_(group.get_by_role("checkbox", name=relay_label))
    count = await relay.count()
    if count == 1:
        if not await relay.is_checked():
            await relay.check(timeout=2_000)
    else:
        # Craigslist can show the signed-in mail relay as fixed text next to the contact options.
        fixed_pattern = re.compile(r"^\s*(?:[✓✔]\s*)?CL mail relay\s*(?:\[\?\])?\s*$", re.I)
        labels = await group.evaluate_all(VISIBLE_TEXT_NODES)
        if count or not any(fixed_pattern.fullmatch(label) for label in labels) or await group.get_by_role("radio").count():
            raise CraigslistPageError("Craigslist did not confirm CL mail relay. Check the reply options in the viewer.")
    chat = group.get_by_role("checkbox", name=re.compile(r"^CL chat\b", re.I))
    if await chat.count() != 1:
        raise CraigslistPageError("Craigslist did not show a CL chat checkbox. Check the reply options in the viewer.")
    await chat.check(timeout=2_000)
    public_contacts = group.get_by_role("checkbox", name=re.compile(r"^(?:publish phone number|(?:publish|show) (?:my |real )?email)\b", re.I))
    for control in await public_contacts.all():
        if await control.is_checked():
            await control.uncheck(timeout=2_000)


def posting_radio(page, label):
    return page.get_by_role("radio", name=label_pattern(label)).filter(visible=True)


async def wait_for_posting_control(control, message, *, state="visible"):
    from playwright.async_api import TimeoutError as PlaywrightTimeout

    try:
        await control.first.wait_for(state=state, timeout=6_000)
    except PlaywrightTimeout:
        raise CraigslistPageError(message) from None


async def posting_choice(page, label):
    option = posting_radio(page, label)
    message = f"Craigslist did not offer one exact match for {label}. Check the viewer."
    await wait_for_posting_control(option, message)
    if https_hostname(page.url) != POST_HOST or await option.count() != 1:
        raise CraigslistPageError(message)
    form = option.locator("xpath=ancestor::form[1]")
    button = form.get_by_role("button", name=label_pattern("continue")).filter(visible=True)
    if await form.count() != 1 or await button.count() != 1:
        raise CraigslistPageError(f"Craigslist did not show one Continue button for {label}. Check the viewer.")
    action = await button.get_attribute("formaction") or await form.get_attribute("action") or page.url
    if https_hostname(urljoin(page.url, action)) != POST_HOST:
        raise CraigslistPageError("Craigslist's posting form pointed outside its posting site.")
    await option.check(timeout=2_000)
    await button.click(timeout=4_000)
    await wait_for_posting_control(option, f"Craigslist did not advance after selecting {label}. Check the viewer.",
                                  state="hidden")


async def open_posting_form(page, fingerprint, subarea, category):
    await dashboard(page, fingerprint)
    link = page.get_by_role("link", name=label_pattern("make new post")).filter(visible=True)
    if await link.count() != 1:
        raise CraigslistPageError("Craigslist did not show one Make new post link on the seller dashboard.")
    href = await link.get_attribute("href")
    url = urljoin(page.url, href or "")
    if not href or https_hostname(url) not in {ACCOUNT_HOST, POST_HOST}:
        raise CraigslistPageError("Craigslist did not provide a posting link. Start the post in the viewer.")
    await page.goto(url, wait_until="domcontentloaded", timeout=5_000)
    area_prompt = page.get_by_text(re.compile(r"\bchoose the location that fits best\b", re.I)).filter(visible=True)
    area_step = area_prompt.or_(posting_radio(page, subarea)) if subarea else area_prompt
    await wait_for_posting_control(area_step.or_(posting_radio(page, OWNER_POSTING_TYPE)),
                                   "Craigslist did not show its location or posting type choices. Check the viewer.")
    if await area_step.count():
        if not subarea:
            raise CraigslistPageError("Craigslist asks for a subarea. Enter its exact label in Sell Hub or select it in the viewer.")
        await posting_choice(page, subarea)
    elif subarea:
        raise CraigslistPageError("Craigslist did not show the approved subarea step. Check the location in the viewer.")
    await posting_choice(page, OWNER_POSTING_TYPE)
    await posting_choice(page, category)
    await wait_for_posting_control(page.locator(TITLE_INPUT).or_(page.get_by_label(TITLE_LABEL)).filter(visible=True),
                                   "Craigslist did not show the posting form. Check the viewer.")
    if https_hostname(page.url) != POST_HOST:
        raise CraigslistPageError("Craigslist did not open the posting form. Check the viewer.")
    await text_field(page, TITLE_INPUT, "posting title")


def posting_images(page):
    return page.get_by_role("button", name=label_pattern("done with images")).filter(visible=True)


async def add_photos(page, photos, *, require_empty=False):
    from playwright.async_api import Error as PlaywrightError, expect

    draft_url = page.url
    if https_hostname(draft_url) != POST_HOST or not photos:
        raise CraigslistPageError("Continue to Craigslist's Add images page and leave it open in the viewer.")
    classic = page.get_by_role("link", name=label_pattern("use classic image uploader")).filter(visible=True)
    modern = page.get_by_role("link", name=label_pattern("use modern image uploader")).filter(visible=True)
    await wait_for_posting_control(classic.or_(modern), "Craigslist's image uploader did not initialize. Check the images page in the viewer.")
    if await classic.count() == 1 and not await modern.count():
        href = await classic.get_attribute("href")
        target = urljoin(draft_url, href or "")
        if (not href or https_hostname(target) != POST_HOST
                or urlsplit(target).path != urlsplit(draft_url).path):
            raise CraigslistPageError("Craigslist's upload mode link did not point to this draft.")
        try:
            await classic.click(timeout=4_000)
        except PlaywrightError:
            raise CraigslistPageError("Craigslist did not open the classic uploader. Check the images page in the viewer.") from None
        await wait_for_posting_control(modern, "Craigslist did not open the classic uploader. Check the images page in the viewer.")

    upload = page.locator("form.add input#classic-file-input[type=file][name=file]")
    if await upload.count() != 1:
        raise CraigslistPageError("Craigslist did not show the classic upload form for this draft.")
    submit = await upload.evaluate("input => ({ action: input.form.action, method: input.form.method, encoding: input.form.enctype })")
    action = submit.get("action", "")
    if (await modern.count() != 1 or https_hostname(page.url) != POST_HOST or https_hostname(action) != POST_HOST
            or urlsplit(action).path != urlsplit(draft_url).path or submit.get("method") != "post"
            or submit.get("encoding") != "multipart/form-data" or not await upload.is_enabled()):
        raise CraigslistPageError("Craigslist did not show the classic upload form for this draft.")
    if len(photos) > 1 and await upload.get_attribute("multiple") is None:
        raise CraigslistPageError("This Craigslist photo form accepts one file at a time. Select one photo and retry.")

    counter = page.locator(".imgcount").filter(visible=True)
    counts = await counter.all_inner_texts()
    if len(counts) != 1 or not counts[0].strip().isdecimal():
        raise CraigslistPageError("Craigslist's image count is unavailable. Check the images page in the viewer.")
    before = int(counts[0].strip())
    if require_empty and before:
        raise CraigslistPageError("This Craigslist draft already has images. Check them in the viewer before capturing the preview.")
    expected = before + len(photos)
    files = [
        {"name": photo["name"], "mimeType": "image/jpeg", "buffer": b64decode(photo["buffer"], validate=True)}
        for photo in photos
    ]
    try:
        await upload.set_input_files(files, timeout=4_000)
        await expect(counter).to_have_text(str(expected), timeout=15_000)
    except (PlaywrightError, AssertionError):
        counts = await counter.all_inner_texts() if not page.is_closed() else []
        if len(counts) == 1 and counts[0].strip().isdecimal():
            raise CraigslistPageError(
                f"Craigslist shows {counts[0].strip()} images. Sell Hub expected {expected}. Check the images page in the viewer."
            ) from None
        raise CraigslistPageError(f"Craigslist did not confirm the expected {expected} images. Check the images page in the viewer.") from None


def posting_map(page):
    return page.locator("#map, #cl-map, .leaflet-container, [aria-label='map' i]").filter(visible=True)


async def continue_review_step(page, name, destination, message):
    from playwright.async_api import TimeoutError as PlaywrightTimeout

    control = page.get_by_role("button", name=label_pattern(name)).filter(visible=True)
    await wait_for_posting_control(control, f"Use {name} in the Craigslist viewer to continue preparing this listing.")
    if await control.count() != 1 or https_hostname(page.url) != POST_HOST or not await control.is_enabled():
        raise CraigslistPageError(f"Use {name} in the Craigslist viewer to continue preparing this listing.")
    action = await control.get_attribute("formaction") or await control.evaluate("button => button.form?.action")
    if not action or https_hostname(urljoin(page.url, action)) != POST_HOST:
        raise CraigslistPageError("Check the next posting step in the Craigslist viewer.")
    try:
        await control.click(timeout=4_000)
    except PlaywrightTimeout:
        # A slow navigation can outlast the click timeout after Craigslist has accepted the form.
        pass
    await wait_for_posting_control(destination, message)
    if https_hostname(page.url) != POST_HOST:
        raise CraigslistPageError("Check the next posting step in the Craigslist viewer.")


async def advance_to_review(page, values, photos):
    images_step = posting_images(page)
    if not await images_step.count():
        map_control = posting_map(page)
        if not await map_control.count():
            await continue_review_step(page, "continue", map_control, "Craigslist did not open the map. Check the posting form in the viewer.")
        zip_code = values.get("zip_code", "")
        postal = page.locator("input:is([name=postal], [name=postal_code], #postal, #postal_code)").or_(
            page.get_by_label(label_pattern("ZIP code")).and_(page.locator("input")),
        ).filter(visible=True)
        if (https_hostname(page.url) != POST_HOST or not zip_code
                or await postal.count() != 1 or await postal.input_value() != zip_code):
            raise CraigslistPageError("Confirm the map location and approved ZIP code in the Craigslist viewer, then return to the item and choose Preview selected again.")
        await continue_review_step(page, "continue", images_step, "Craigslist did not open the images page. Check the map in the viewer.")
    await add_photos(page, photos, require_empty=True)
    preview = page.locator("#titletextonly").filter(visible=True)
    await continue_review_step(page, "done with images", preview,
                               "Craigslist did not open the final preview. Check the images page in the viewer.")


async def review_publish_button(page, values, photo_count):
    if https_hostname(page.url) != POST_HOST:
        raise CraigslistPageError("Open the final Craigslist posting preview in the viewer.")
    button = page.get_by_role("button", name=label_pattern("publish")).filter(visible=True)
    title = page.locator("#titletextonly").filter(visible=True)
    price = page.locator(".postingtitle .price").filter(visible=True)
    body = page.locator("#postingbody").filter(visible=True)
    count = await button.count()
    if not count or any(value != 1 for value in (await title.count(), await price.count(), await body.count())):
        raise CraigslistPageError("Complete the map and photo steps, then open the final Craigslist posting preview.")
    if count > 1:
        same_publication = count == 2 and await button.evaluate_all("""buttons => {
            const forms = buttons.map(button => button.form);
            if (!forms.some(form => form?.id === 'publish_top') || !forms.some(form => form?.id === 'publish_bottom'))
                return false;
            const signature = (button, form) => JSON.stringify([
                button.getAttribute('formaction') || form.action, button.getAttribute('formmethod') || form.method,
                button.getAttribute('formenctype') || form.enctype, button.getAttribute('formtarget') || form.target,
                Array.from(new FormData(form, button)).sort(),
            ]);
            return buttons.every(button => button.type === 'submit')
                && signature(buttons[0], forms[0]) === signature(buttons[1], forms[1]);
        }""")
        if not same_publication:
            raise CraigslistPageError("Craigslist showed different Publish controls. Check the final preview in the viewer.")
        button = page.locator("#publish_top").get_by_role("button", name=label_pattern("publish")).filter(visible=True)
    if not await button.is_enabled():
        raise CraigslistPageError("Complete the requirements on Craigslist's final preview.")
    submission = await button.evaluate("""button => ({
        action: button.getAttribute('formaction') || button.form?.action,
        method: button.getAttribute('formmethod') || button.form?.method,
    })""")
    if (not submission.get("action") or submission.get("method", "").lower() != "post"
            or https_hostname(urljoin(page.url, submission["action"])) != POST_HOST):
        raise CraigslistPageError("Craigslist did not show a valid Publish form for this preview.")
    observed_price = (await price.inner_text()).strip().replace(",", "")
    normalized_body = " ".join(values["description"].split())
    if (" ".join((await title.inner_text()).split()) != " ".join(values["title"].split())
            or not re.fullmatch(r"\$\d+(?:\.\d{1,2})?", observed_price)
            or Decimal(observed_price[1:]) != Decimal(values["price"])
            or normalized_body not in " ".join((await body.inner_text()).split())):
        raise CraigslistPageError("The Craigslist preview has different listing details. Review the approved fields again.")
    photos = await page.locator("#thumbs img, .gallery img, #iwi img, .slide img").evaluate_all(
        "images => images.map(image => image.currentSrc || image.src).filter(Boolean)",
    )
    distinct = {re.sub(r"_\d+x\d+c?(?=\.[a-z]+$)", "", urlsplit(url).path) for url in photos
                if https_hostname(url) == "images.craigslist.org"
                or (https_hostname(url) == POST_HOST and urlsplit(url).path.startswith("/imagepreview/"))}
    if photo_count < 1 or len(distinct) != photo_count:
        raise CraigslistPageError("Craigslist's final preview must show every approved photo before publishing.")
    return button


async def submit_review(page, values, photo_count):
    button = await review_publish_button(page, values, photo_count)
    await button.click(timeout=5_000)
    result = craigslist_listing(page.url)
    if result:
        return {"remote_id": result[0], "url": result[1]}
    url = craigslist_public_url(page.url)
    if url:
        return {"url": url}
    links = await page.locator("a[href]").evaluate_all("links => links.map(link => link.href)")
    matches = {target for link in links if (target := craigslist_public_url(link))}
    if len(matches) == 1:
        url = matches.pop()
        target = craigslist_listing(url)
        return {"remote_id": target[0], "url": url} if target else {"url": url}
    return {}


def normalized_copy(text):
    return " ".join(text.split())


async def posting_rows(page):
    return await page.locator("table.accthp_postings tbody tr:visible").evaluate_all("""rows =>
        rows.slice(0, 500).map(row => ({
            id: row.querySelector('td.postingID')?.innerText.trim(),
            status: row.querySelector('td.status')?.innerText.trim(),
            expires: row.querySelector('td.expdate')?.innerText.trim(),
            title: row.querySelector('td.title')?.innerText.trim(),
            url: row.querySelector('td.title a')?.href,
        }))
    """)


async def confirms_post_copy(page, row, expected):
    response = await page.goto(row["url"], wait_until="domcontentloaded", timeout=8_000)
    title = page.locator("#titletextonly:visible")
    price = page.locator(".postingtitle .price:visible")
    body = page.locator("#postingbody:visible")
    if (response is None or not response.ok or not craigslist_public_url(page.url)
            or any(count != 1 for count in (await title.count(), await price.count(), await body.count()))):
        return False
    ids = await page.locator(".postinginfo:visible").all_inner_texts()
    path_id = (craigslist_listing(page.url) or ("", ""))[0]
    if path_id != row["id"] and not any(text.strip().casefold() == f'post id: {row["id"]}' for text in ids):
        return False
    amount = (await price.inner_text()).strip().replace(",", "")
    if (normalized_copy(await title.inner_text()) != normalized_copy(expected["title"])
            or not re.fullmatch(r"\$\d+(?:\.\d{1,2})?", amount)
            or Decimal(amount[1:]) != Decimal(expected["price"])):
        return False
    if not expected.get("submitted_at"):
        return True
    # An older unrelated post with identical copy cannot resolve a receipt-less attempt.
    times = await page.locator(".postinginfo time[datetime]").evaluate_all(
        "times => times.map(time => time.getAttribute('datetime'))",
    )
    try:
        dates = [datetime.fromisoformat(value) for value in times]
        submitted = datetime.fromisoformat(expected["submitted_at"])
    except ValueError:
        return False
    public_body = await body.evaluate("""body => {
        const copy = body.cloneNode(true);
        copy.querySelectorAll('.print-information').forEach(el => el.remove());
        return copy.textContent;
    }""")
    return (submitted.utcoffset() is not None and bool(dates) and all(date.utcoffset() is not None for date in dates)
            and submitted - timedelta(minutes=2) <= min(dates) <= submitted + timedelta(days=2)
            and normalized_copy(public_body) == normalized_copy(expected["description"]))


async def posting_status(page, fingerprint, target):
    await dashboard(page, fingerprint)
    rows = [row for row in await posting_rows(page) if re.fullmatch(r"\d{5,20}", row.get("id", ""))]
    if target.get("remote_id"):
        rows = [row for row in rows if row["id"] == target["remote_id"]]
    elif target.get("url"):
        rows = [row for row in rows if craigslist_public_url(row.get("url", "")) == target["url"]]
    else:
        # Limit public reads to recent attempts with the same visible title and price.
        title = normalized_copy(target["title"])
        rows = [row for row in rows if row.get("title", "").startswith(title + " - $")]
        if len(rows) > 2:
            return {}
    matches = []
    for row in rows:
        status = row.get("status", "").casefold()
        expires = row.get("expires", "").strip().casefold()
        if status == "expired" or expires == "expired":
            state = "expired"
        elif status in {"deleted", "removed", "flagged"}:
            state = "removed"
        elif status == "active" and re.fullmatch(r"\d+\s+(?:days?|hours?|minutes?)|<\s*1\s+day", expires):
            state = "active"
        else:
            continue
        url = craigslist_public_url(row.get("url", "")) or target.get("url", "")
        if not url or (not target.get("remote_id") and not target.get("url") and state != "active"):
            continue
        if state == "active" and target.get("title") and not await confirms_post_copy(page, {**row, "url": url}, target):
            continue
        matches.append({"remote_id": row["id"], "url": url, "state": state})
    if len(matches) == 1:
        return matches[0]
    if not matches and target.get("remote_id") and craigslist_public_url(target.get("url", "")):
        # Older posts may drop out of the default Postings table.
        url = target["url"]
        response = await page.goto(url, wait_until="domcontentloaded", timeout=8_000)
        if (response and response.status in {200, 404, 410} and craigslist_public_url(page.url) == url
                and not await page.locator("#titletextonly").count()):
            for heading in await page.get_by_role("heading").all_inner_texts():
                if UNAVAILABLE.fullmatch(heading.strip()):
                    state = "expired" if "expired" in heading.casefold() else "removed"
                    return {"remote_id": target["remote_id"], "url": url, "state": state}
    return {}


async def verify_listing(dashboard_page, page, fingerprint, url, *, title=None, price=None, remote_id=""):
    target = craigslist_listing(url)
    canonical_url = craigslist_public_url(url)
    if not canonical_url:
        raise CraigslistPageError("Enter the full public Craigslist listing URL.")
    if not target and title is not None:
        observed = await posting_status(dashboard_page, fingerprint, {"url": canonical_url, "title": title, "price": price})
        if observed.get("state") == "active":
            return observed
        raise CraigslistPageError("The exact public listing link is missing from this Craigslist seller dashboard.")
    if target:
        remote_id = target[0]
    elif not re.fullmatch(r"\d{5,20}", remote_id):
        raise CraigslistPageError("The exact Craigslist posting ID is required.")
    await dashboard(dashboard_page, fingerprint)
    if title is not None:
        links = await dashboard_page.locator("a[href]").evaluate_all("links => links.map(link => link.href)")
        if not any(craigslist_listing(urljoin(dashboard_page.url, link)) == target for link in links):
            raise CraigslistPageError("The exact public listing link is missing from this Craigslist seller dashboard.")
    response = await page.goto(canonical_url, wait_until="domcontentloaded", timeout=8_000)
    if response is None or craigslist_public_url(page.url) != canonical_url:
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
