"""Direct OfferUp seller operations using the owner's verified Sell Hub session."""

import json
import re
from dataclasses import dataclass

import httpx
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.views.decorators.debug import sensitive_variables

from deploy.offerup_inbox import MAX_MESSAGES, MAX_THREADS, stable_id
from deploy.offerup_page import listing_identity
from deploy.viewer_policy import OFFERUP_HOME, profile_identity

from .base import ProviderError


ORIGIN = OFFERUP_HOME.rstrip("/")
GRAPHQL = "api/graphql"
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
INVENTORY_LIMIT = 100

# Minimal selections from the web client contracts recorded in the source audit.
QUERIES = {
    "GetUser": "query GetUser { me { id } }",
    "GetMySellingListings": """query GetMySellingListings($cursor: String, $limit: Int) {
        getMySellingItems: fetchMyOfferSellingData(data: {
            limit: $limit, nextPageCursor: $cursor, sellFasterSimplificationVariant: "control"
        }) { nextPageCursor listings { id title state } }
    }""",
    "GetMyArchivedListings": """query GetMyArchivedListings($page: Int!) {
        archivedItems(pageIndex: $page, buyingScreen: false) { total pageCurrent items { id title state } }
    }""",
    "GetListingDetailByListingId": """query GetListingDetailByListingId($listingId: ID!) {
        listing(listingId: $listingId) { id listingId state owner { id } }
    }""",
    "GetChats": """query GetChats {
        getChats: alertsWithAds(type: INBOX) { chats: alertsWithAds { __typename ... on Alert { title objectId } } }
    }""",
    "GetChatDiscussion": """query GetChatDiscussion($input: ChatDiscussionInput!) {
        chatDiscussion(input: $input) { discussion { id listingId sellerId buyerId messages { id text sendDateString } } }
    }""",
    "MarkListingAsSold": """mutation MarkListingAsSold($id: Int!) {
        markSold(listingId: $id) { id state }
    }""",
    "ArchiveListing": """mutation ArchiveListing($id: Int!) {
        archiveItem(data: {itemId: $id, action: ARCHIVE})
    }""",
}


class OfferUpAuthError(ProviderError):
    pass


def numeric_id(value):
    if type(value) in (str, int) and re.fullmatch(r"[1-9][0-9]{0,9}", str(value)):
        number = int(value)
        if number <= 2_147_483_647:
            return number
    raise ProviderError("OfferUp did not return a valid numeric item identifier.")


def object_field(data, key):
    value = data.get(key) if isinstance(data, dict) else None
    if not isinstance(value, dict):
        raise ProviderError("OfferUp returned an unexpected response.")
    return value


def list_field(data, key):
    value = data.get(key) if isinstance(data, dict) else None
    if not isinstance(value, list) or any(not isinstance(row, dict) for row in value):
        raise ProviderError("OfferUp returned an unexpected list response.")
    return value


@sensitive_variables("storage", "cookies", "row")
def offerup_cookies(storage):
    cookies = httpx.Cookies()
    for row in storage.get("cookies", []):
        if not isinstance(row, dict) or row.get("domain") not in {"offerup.com", ".offerup.com"}:
            continue
        name, value, path = (row.get(key) for key in ("name", "value", "path"))
        if (not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_!#$%&'*+.^`|~-]{1,160}", name)
                or not isinstance(value, str) or not re.fullmatch(r"[\x21\x23-\x2b\x2d-\x3a\x3c-\x5b\x5d-\x7e]*", value)
                or not isinstance(path, str) or not path.startswith("/")):
            continue
        expiry = row.get("expires", -1)
        if isinstance(expiry, (int, float)) and expiry > 0 and expiry <= timezone.now().timestamp():
            continue
        cookies.set(name, value, domain=row["domain"], path=path)
    return cookies


@dataclass(frozen=True)
class SellerListing:
    numeric_id: int
    state: str


class OfferUp:
    @sensitive_variables("storage")
    def __init__(self, storage, profile, *, transport=None):
        if not profile or profile_identity(profile) != profile:
            raise OfferUpAuthError("Verify the OfferUp seller account again.")
        self.profile = profile
        self.seller_id = numeric_id(profile.rsplit("/", 1)[1])
        self.verified = False
        self.http = httpx.Client(
            base_url=OFFERUP_HOME, cookies=offerup_cookies(storage), trust_env=False, follow_redirects=False,
            timeout=httpx.Timeout(12, connect=5), transport=transport,
            headers={"Origin": ORIGIN, "Accept": "application/json"},
        )

    def __enter__(self):
        try:
            me = self.query("GetUser").get("me")
            if not isinstance(me, dict) or str(me.get("id")) != str(self.seller_id):
                raise OfferUpAuthError("The direct OfferUp session does not match the verified seller. Reconnect it.")
        except Exception:
            self.http.close()
            raise
        self.verified = True
        return self

    def __exit__(self, *_exc):
        self.verified = False
        self.http.close()

    @sensitive_variables("response", "content", "body")
    def query(self, operation, variables=None):
        if operation != "GetUser" and not self.verified:
            raise OfferUpAuthError("Verify the OfferUp seller before using direct access.")
        try:
            with self.http.stream("POST", GRAPHQL, headers={"x-ou-operation-name": operation}, json={
                "operationName": operation, "query": QUERIES[operation], "variables": variables or {},
            }) as response:
                if response.status_code in {401, 403}:
                    raise OfferUpAuthError("OfferUp rejected the direct session. Reconnect the seller or use the browser.",
                                           status=response.status_code)
                if response.status_code == 429:
                    raise ProviderError("OfferUp asked Sell Hub to wait before trying again.", status=429)
                if response.status_code != 200:
                    raise ProviderError(f"OfferUp direct access returned HTTP {response.status_code}.",
                                        status=response.status_code, retryable=response.status_code >= 500)
                content = bytearray()
                for chunk in response.iter_bytes():
                    content.extend(chunk)
                    if len(content) > MAX_RESPONSE_BYTES:
                        raise ProviderError("The OfferUp response exceeded the supported size.")
        except httpx.RequestError:
            raise ProviderError("The direct OfferUp request could not finish.", retryable=True) from None
        try:
            body = json.loads(content)
        except (ValueError, UnicodeError):
            raise ProviderError("OfferUp returned an unreadable response.") from None
        if not isinstance(body, dict) or body.get("errors"):
            raise ProviderError("OfferUp rejected the direct operation. Review the seller connection.")
        return object_field(body, "data")

    def listing(self, remote_id):
        url = OFFERUP_HOME + "item/detail/" + remote_id
        if not remote_id or listing_identity(url) != remote_id:
            raise ProviderError("A canonical OfferUp listing ID is required.")
        row = object_field(self.query("GetListingDetailByListingId", {"listingId": remote_id}), "listing")
        if (row.get("listingId") != remote_id
                or str(object_field(row, "owner").get("id")) != str(self.seller_id)):
            raise ProviderError("The OfferUp listing did not match this seller and listing ID.")
        state = row.get("state")
        return SellerListing(numeric_id(row.get("id")), state if isinstance(state, str) else "")

    def owned_pages(self, *, archived):
        remaining, page, cursor = INVENTORY_LIMIT, 1, ""
        seen_cursors = set()
        while remaining:
            if archived:
                result = object_field(self.query("GetMyArchivedListings", {"page": page}), "archivedItems")
                rows = list_field(result, "items")
                total = result.get("total")
                if result.get("pageCurrent") != page or type(total) is not int or total < len(rows):
                    raise ProviderError("OfferUp did not confirm the archive page.")
                more = INVENTORY_LIMIT - remaining + len(rows) < total
                page += 1
            else:
                result = object_field(self.query("GetMySellingListings", {"cursor": cursor, "limit": min(remaining, 20)}),
                                      "getMySellingItems")
                rows = list_field(result, "listings")
                cursor = result.get("nextPageCursor") or ""
                if not isinstance(cursor, str) or len(cursor) > 512 or (cursor and cursor in seen_cursors):
                    raise ProviderError("OfferUp returned an invalid inventory page cursor.")
                seen_cursors.add(cursor)
                more = bool(cursor)
            if more and not rows:
                raise ProviderError("OfferUp returned an incomplete inventory page.")
            yield rows[:remaining], more or len(rows) > remaining
            remaining -= len(rows[:remaining])
            if not more:
                break

    def inventory(self):
        rows = {}
        limited = False
        for archived in (False, True):
            for page, more in self.owned_pages(archived=archived):
                for row in page:
                    identifier = numeric_id(row.get("id"))
                    title = row.get("title")
                    state = row.get("state")
                    if identifier in rows or not isinstance(title, str) or not title.strip():
                        raise ProviderError("OfferUp returned a duplicate or invalid seller inventory row.")
                    rows[identifier] = {
                        "id": identifier, "title": title.strip()[:200], "archived": archived,
                        "state": str(state or "")[:32], "url": OFFERUP_HOME + f"item/detail/{identifier}",
                    }
            limited |= more
        return {"listings": list(rows.values()), "limited": limited}

    def archived(self, identifier):
        return any(numeric_id(row.get("id")) == identifier
                   for page, _ in self.owned_pages(archived=True) for row in page)

    def change(self, action, identifier):
        operation = {"mark_sold": "MarkListingAsSold", "archive": "ArchiveListing"}[action]
        self.query(operation, {"id": numeric_id(identifier)})

    @sensitive_variables("alerts", "result", "discussion", "messages", "entry")
    def inbox(self):
        alerts = list_field(object_field(self.query("GetChats"), "getChats"), "chats")
        records, seen = [], set()
        for alert in alerts:
            if alert.get("__typename") != "Alert":
                continue
            identifier = str(alert.get("objectId") or "")
            if not stable_id(identifier):
                raise ProviderError("OfferUp returned an inbox alert with an unsupported conversation ID.")
            if identifier in seen:
                continue
            seen.add(identifier)
            result = self.query("GetChatDiscussion", {"input": {"discussionId": identifier}})
            discussion = object_field(object_field(result, "chatDiscussion"), "discussion")
            if (str(discussion.get("id")) != identifier or str(self.seller_id) not in {
                str(discussion.get("sellerId")), str(discussion.get("buyerId")),
            }):
                raise ProviderError("An OfferUp conversation did not belong to the verified account.")
            messages = []
            for entry in list_field(discussion, "messages")[-MAX_MESSAGES:]:
                body = entry.get("text")
                if not isinstance(body, str) or not body.strip():
                    continue
                remote_id = str(entry.get("id") or "")
                try:
                    sent = parse_datetime(entry.get("sendDateString") or "")
                except (TypeError, ValueError):
                    sent = None
                if not stable_id(remote_id) or sent is None or timezone.is_naive(sent):
                    raise ProviderError("An OfferUp message had no usable ID or timestamp.")
                messages.append({"id": remote_id, "body": body[:10000], "sent_at": sent.isoformat()})
            if messages:
                subject = str(alert.get("title") or "OfferUp conversation")[:240]
                listing = discussion.get("listingId")
                public_id = listing_identity(OFFERUP_HOME + "item/detail/" + listing) if isinstance(listing, str) else ""
                records.append({"id": identifier, "subject": subject, "messages": messages, "listing_id": public_id})
            if len(seen) >= MAX_THREADS:
                break
        return records
