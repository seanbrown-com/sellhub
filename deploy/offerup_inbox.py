"""Read the visible, owner-mapped OfferUp inbox in a read-only browser."""
import re
from datetime import datetime
from urllib.parse import urljoin, urlsplit

from .offerup_page import OfferUpPageError, check_page, visible_control
from .viewer_policy import offerup_url, profile_identity

MAX_THREADS = 8
MAX_MESSAGES = 40


def inbox_url(url):
    if not isinstance(url, str) or not offerup_url(url):
        return ""
    parts = urlsplit(url)
    if (parts.hostname not in {"offerup.com", "www.offerup.com"} or parts.query or parts.fragment
            or not re.fullmatch(r"/[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+){0,5}/?", parts.path)):
        return ""
    return url


def data_attribute(name):
    return isinstance(name, str) and bool(re.fullmatch(r"data-[a-z][a-z0-9-]{1,39}", name))


def stable_id(value):
    return isinstance(value, str) and bool(re.fullmatch(r"[A-Za-z0-9_-]{1,120}", value))


async def read_page(page, url):
    response = await page.goto(url, wait_until="domcontentloaded", timeout=3_500)
    await check_page(page, response)
    if response is None or not response.ok or page.url.rstrip("/") != url.rstrip("/"):
        raise OfferUpPageError("OfferUp did not return the mapped inbox page.", "inbox_mapping_changed")


async def extract_inbox(page, profile, mapping):
    index = inbox_url(mapping["inbox_url"])
    prefix_url = inbox_url(mapping["thread_url_prefix"])
    attrs = [mapping[name] for name in ("threads", "messages", "message_text")]
    if (not index or not prefix_url or urlsplit(index).hostname != urlsplit(prefix_url).hostname
            or not all(data_attribute(attr) for attr in attrs) or profile_identity(profile) != profile):
        raise OfferUpPageError("The inbox mapping is invalid.", "inbox_mapping_changed")

    await read_page(page, index)
    await visible_control(page.get_by_role("heading", name=mapping["heading"], exact=True), "inbox heading")
    header = page.get_by_role("banner")
    account = await visible_control(header.get_by_role("link", name=mapping["profile_label"], exact=True),
                                    "account profile link")
    if profile_identity(urljoin(index, await account.get_attribute("href") or "")) != profile:
        raise OfferUpPageError("The inbox account did not match the saved seller. Reconnect it.", "auth_expired")

    links = page.get_by_role("main").locator(f"a[{attrs[0]}]")
    count = await links.count()
    if count == 0:
        await visible_control(page.get_by_role("main").get_by_text(mapping["empty_text"], exact=True), "empty inbox")
        return []
    prefix = prefix_url.rstrip("/") + "/"
    targets = []
    ids = set()
    for offset in range(min(count, MAX_THREADS)):
        link = links.nth(offset)
        key = await link.get_attribute(attrs[0])
        url = inbox_url(urljoin(index, await link.get_attribute("href") or ""))
        title = (await link.inner_text()).strip()[:240]
        if not stable_id(key) or key in ids or not url.startswith(prefix) or not title:
            raise OfferUpPageError("A mapped inbox link did not identify a unique conversation.", "inbox_mapping_changed")
        ids.add(key)
        targets.append((key, url, title))

    conversations = []
    for key, url, title in targets:
        await read_page(page, url)
        rows = page.get_by_role("main").locator(f"[{attrs[1]}]")
        count = await rows.count()
        if not count:
            raise OfferUpPageError("A conversation did not have the mapped message rows.", "inbox_mapping_changed")
        messages = []
        ids = set()
        for offset in range(max(0, count - MAX_MESSAGES), count):
            row = rows.nth(offset)
            message_id = await row.get_attribute(attrs[1])
            body = await visible_control(row.locator(f"[{attrs[2]}]"), "message body")
            timestamp = row.locator("time[datetime]")
            sent_at = await timestamp.get_attribute("datetime", timeout=750) if await timestamp.count() == 1 else ""
            try:
                date = datetime.fromisoformat(sent_at or "")
            except ValueError:
                date = None
            if not stable_id(message_id) or message_id in ids or date is None or date.utcoffset() is None:
                raise OfferUpPageError("A message lacked a unique ID or timestamp.", "inbox_mapping_changed")
            ids.add(message_id)
            messages.append({"id": message_id, "body": (await body.inner_text())[:10000], "sent_at": date.isoformat()})
        conversations.append({"id": key, "subject": title, "messages": messages})
    return conversations
