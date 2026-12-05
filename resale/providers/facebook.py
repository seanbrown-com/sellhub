"""Client for the OpenTabs Facebook Marketplace plugin's published tool contract."""
import json
import re
from decimal import Decimal
from urllib.parse import urlsplit

import httpx
from deploy.viewer_policy import FACEBOOK_BRIDGE, FACEBOOK_SELLING
from django.conf import settings
from django.views.decorators.debug import sensitive_variables

from .base import ProviderError


PLUGIN = "facebook-marketplace"
SELLING = FACEBOOK_SELLING
ITEM_URL = "https://www.facebook.com/marketplace/item/{}/"
CONDITIONS = (("NEW", "New"), ("USED_LIKE_NEW", "Used · Like new"),
              ("USED_GOOD", "Used · Good"), ("USED_FAIR", "Used · Fair"))


def managed_browser():
    return settings.FACEBOOK_MANAGED_BROWSER and settings.FACEBOOK_OPENTABS_URL.rstrip("/") == FACEBOOK_BRIDGE


def configured():
    try:
        url = urlsplit(settings.FACEBOOK_OPENTABS_URL)
        secure = managed_browser() or url.scheme == "https" or (
            url.scheme == "http" and url.hostname in {"localhost", "127.0.0.1", "::1"}
        )
        valid_port = url.port is None or url.port > 0
        return bool(secure and valid_port and url.hostname and url.username is None and url.password is None
                    and not (url.query or url.fragment)
                    and url.path in ("", "/") and len(settings.FACEBOOK_OPENTABS_TOKEN) >= 32
                    and settings.FACEBOOK_OPENTABS_OWNER)
    except ValueError:
        return False


def available_for(user):
    return configured() and user.get_username() == settings.FACEBOOK_OPENTABS_OWNER


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r"[1-9][0-9]{4,31}", value):
        raise ProviderError("OpenTabs did not return a valid Facebook identifier.")
    return value


def amount(value):
    if not isinstance(value, str) or not re.fullmatch(r"\d{1,10}(?:\.\d{1,2})?", value):
        raise ProviderError("OpenTabs did not return a usable Facebook price.")
    return Decimal(value)


class Facebook:
    def __init__(self, transport=None):
        if not configured():
            raise ProviderError("Configure the private OpenTabs server before connecting Facebook.")
        self.http = httpx.Client(base_url=settings.FACEBOOK_OPENTABS_URL, trust_env=False, transport=transport,
                                 headers={"Authorization": f"Bearer {settings.FACEBOOK_OPENTABS_TOKEN}"},
                                 timeout=httpx.Timeout(12, connect=3))
        self.tab = None
        self.seller = ""

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.http.close()

    @sensitive_variables("args", "response", "result", "blocks")
    def _call(self, name, args, *, timeout=12):
        try:
            response = self.http.post(f"/tools/{name}/call", json={"arguments": args}, headers={
                "X-SellHub-Facebook-Seller": self.seller,
            } if managed_browser() and self.seller else None,
                                      timeout=httpx.Timeout(timeout, connect=3))
            result = response.json()
        except (httpx.HTTPError, ValueError):
            raise ProviderError("OpenTabs could not be reached or did not return a result.", retryable=True) from None
        if not response.is_success or not isinstance(result, dict) or result.get("isError"):
            if managed_browser() and response.status_code == 409 and isinstance(result, dict) and result.get("error"):
                raise ProviderError(str(result["error"])[:240], status=409, retryable=True)
            raise ProviderError("OpenTabs rejected the Facebook request. Check the browser tab and plugin permissions.",
                                status=response.status_code, retryable=response.status_code in {429, 502, 503, 504})
        if "structuredContent" in result:
            return result["structuredContent"]
        blocks = result.get("content")
        if isinstance(blocks, list) and len(blocks) == 1 and isinstance(blocks[0], dict) and blocks[0].get("type") == "text":
            try:
                return json.loads(blocks[0]["text"])
            except (KeyError, TypeError, ValueError):
                pass
        raise ProviderError("OpenTabs returned an unreadable Facebook tool result.")

    def _select_tab(self):
        groups = self._call("plugin_list_tabs", {"plugin": PLUGIN})
        if not isinstance(groups, list) or len(groups) != 1 or not isinstance(groups[0], dict):
            raise ProviderError("Install the Facebook Marketplace plugin in OpenTabs and open its seller page.")
        tabs = groups[0].get("tabs")
        candidates = []
        # Reject ambiguous tab IDs, including collisions across browser profiles.
        if isinstance(tabs, list):
            for tab in tabs:
                if isinstance(tab, dict) and type(tab.get("tabId")) is int and tab["tabId"] > 0 and tab.get("ready") is True:
                    url = str(tab.get("url", "")).split("?", 1)[0].rstrip("/")
                    if url == SELLING:
                        candidates.append(tab["tabId"])
        if len(candidates) != 1 or sum(isinstance(tab, dict) and tab.get("tabId") == candidates[0] for tab in tabs) != 1:
            raise ProviderError("Open one ready Facebook Marketplace Selling tab in your dedicated OpenTabs profile.")
        self.tab = candidates[0]

    def _tool(self, name, args, *, timeout=12):
        return self._call(f"{PLUGIN}__{name}", {**args, "tabId": self.tab}, timeout=timeout)

    def inventory(self):
        if self.tab is None:
            self._select_tab()
        result = self._tool("my_listings", {}, timeout=26)
        rows = result.get("listings") if isinstance(result, dict) else None
        if not isinstance(rows, list) or len(rows) > 1000:
            raise ProviderError("OpenTabs did not return a usable Facebook seller inventory.")
        items = {}
        for row in rows:
            if not isinstance(row, dict) or type(row.get("is_sold")) is not bool:
                raise ProviderError("OpenTabs returned an invalid Facebook seller inventory row.")
            remote_id = identifier(row.get("id"))
            if remote_id in items:
                raise ProviderError("OpenTabs returned duplicate Facebook listing IDs.")
            items[remote_id] = row
        return items

    def detail(self, remote_id):
        result = self._tool("get_listing", {"listing_id": identifier(remote_id)})
        row = result.get("listing") if isinstance(result, dict) else None
        if not isinstance(row, dict) or row.get("id") != remote_id:
            raise ProviderError("OpenTabs did not return the exact Facebook listing.")
        identifier(row.get("seller_id"))
        return row

    def owned(self, seller_id, remote_id=None):
        rows = self.inventory()
        anchor = remote_id or next(iter(rows), None)
        if anchor is None or anchor not in rows:
            raise ProviderError("The seller inventory needs an existing listing to verify ownership in OpenTabs.")
        detail = self.detail(anchor)
        if detail["seller_id"] != seller_id:
            raise ProviderError("The Facebook seller in the OpenTabs browser differs from the linked seller.")
        self.seller = seller_id
        return rows, detail

    def selling_status(self, remote_id, title):
        remote_id = identifier(remote_id)
        path = f"/marketplace/item/{remote_id}"
        exact = f':is(a[href$="{path}"], a[href*="{path}/"], a[href*="{path}?"])'
        selector = (f':is(article, li, tr, [role="article"], [role="row"], [role="listitem"])'
                    f':not([hidden], [aria-hidden="true"], [hidden] *, [aria-hidden="true"] *):has({exact})'
                    f':not(:has(a[href*="/marketplace/item/"]:not({exact})))')
        result = self._call("browser_get_tab_content", {"tabId": self.tab, "selector": selector, "maxLength": 2000})
        if (not isinstance(result, dict) or str(result.get("url", "")).split("?", 1)[0].rstrip("/") != SELLING
                or not isinstance(result.get("content"), str) or len(result["content"]) >= 2000):
            return ""
        lines = {" ".join(line.casefold().split()) for line in result["content"].splitlines() if line.strip()}
        normalized_title = " ".join(title.casefold().split())
        if normalized_title not in lines:
            return ""
        lines.discard(normalized_title)
        negative = {"pending", "under review", "in review", "draft", "hidden", "not approved", "unavailable",
                    "sold", "expired", "archived", "removed"}
        states = {line.split(" · ", 1)[0] for line in lines}
        status = states & negative
        if len(status) == 1 and (closed := next(iter(status))) in {"sold", "expired", "archived", "removed"}:
            return "ended" if closed == "archived" else closed
        if not status and states & {"active", "available"} and not any(
            re.search(r"\b(under review|in review|not approved|unavailable)\b", line) for line in lines
        ):
            return "active"
        return ""

    def categories(self):
        if self.tab is None:
            self._select_tab()
        result = self._tool("list_categories", {})
        groups = result.get("categories") if isinstance(result, dict) else None
        if not isinstance(groups, list) or not groups or len(groups) > 100:
            raise ProviderError("OpenTabs did not return a usable Facebook category catalog.")
        rows = []
        for group in groups:
            children = group.get("subcategories") if isinstance(group, dict) else None
            label = group.get("name") if isinstance(group, dict) else None
            if not isinstance(label, str) or not label.strip() or not isinstance(children, list) or len(children) > 100:
                raise ProviderError("OpenTabs returned an invalid Facebook category group.")
            for category in children or [group]:
                if not isinstance(category, dict) or not isinstance(category.get("name"), str) or not category["name"].strip():
                    raise ProviderError("OpenTabs returned an invalid Facebook category.")
                name = category["name"].strip()
                rows.append({"id": identifier(category.get("id")),
                             "label": (f"{label.strip()} / {name}" if children else name)[:200]})
        return rows

    @sensitive_variables("payload")
    def create(self, payload):
        result = self._tool("create_listing", payload, timeout=110)
        row = result.get("listing") if isinstance(result, dict) else None
        if not isinstance(row, dict):
            raise ProviderError("OpenTabs did not return a new Facebook listing ID.")
        return identifier(row.get("id"))

    def delete(self, remote_id):
        result = self._tool("delete_listing", {"listing_id": identifier(remote_id)}, timeout=28)
        if not isinstance(result, dict) or result.get("deleted_id") != remote_id:
            raise ProviderError("OpenTabs did not return a deletion receipt for the exact Facebook listing.")
