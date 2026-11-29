import re
from decimal import Decimal, InvalidOperation
from statistics import median
from urllib.parse import urlsplit

from django.conf import settings
from django.utils.dateparse import parse_datetime

from .models import ComparableKind
from .providers.base import ProviderError, public_link, request
from .providers.ebay import api_host as ebay_host, app_token
from .providers.reverb import api_host as reverb_host


def amount(value):
    try:
        value = Decimal(str(value))
        if value.is_finite() and 0 < value < 10 ** 10:
            return value.quantize(Decimal(".01"))
    except InvalidOperation:
        pass
    return None


def as_record(provider, source_id, url, title, money, currency, kind, *, condition="", listed=None):
    price = amount(money)
    if not price or not source_id or not title or not url or not re.fullmatch(r"[A-Z]{3}", str(currency)):
        return None
    return {"provider": provider, "source_id": str(source_id)[:140], "url": url, "title": title[:300],
            "amount": price, "currency": currency, "condition": str(condition)[:100], "kind": kind,
            "listed_at": parse_datetime(listed) if listed else None}


class ReverbPricing:
    name = "Reverb"

    def search(self, query):
        if settings.REVERB_ENV != "production":
            raise ProviderError("Reverb sandbox data is excluded from pricing.")
        for kind, extra in ((ComparableKind.ASK, {}), (ComparableKind.SOLD, {"show_only_sold": "true"})):
            response = request("GET", reverb_host("production") + "/api/listings",
                               headers={"Accept": "application/hal+json", "Accept-Version": "3.0"},
                               params={"query": query, "per_page": 25, **extra})
            rows = response.get("listings")
            if not isinstance(rows, list):
                raise ProviderError("Reverb research could not classify the response.")
            for row in rows:
                state = row.get("state") or {}
                state = state.get("slug") if isinstance(state, dict) else state
                if (kind == ComparableKind.ASK and state not in {"live", "active"}) or (
                        kind == ComparableKind.SOLD and state != "sold"):
                    continue
                price = row.get("price") or {}
                href = public_link(row.get("_links", {}).get("web", {}).get("href"), {"reverb.com", "www.reverb.com"})
                if not href or not urlsplit(href).path.startswith("/item/"):
                    continue
                record = as_record("reverb", row.get("id"), href, row.get("title"), price.get("amount"),
                                   price.get("currency"), kind, condition=(row.get("condition") or {}).get("display_name", ""))
                if record:
                    record["identity"] = {"brand": row.get("make"), "model": row.get("model")}
                    yield record


class EbayBrowsePricing:
    name = "eBay Browse"

    def search(self, query):
        if not settings.EBAY_ENABLE_BROWSE or settings.EBAY_ENV != "production":
            raise ProviderError("Production eBay Browse access is not enabled.")
        token = app_token("production")
        response = request("GET", ebay_host("production") + "/buy/browse/v1/item_summary/search",
                           headers={"Authorization": f"Bearer {token}", "X-EBAY-C-MARKETPLACE-ID": "EBAY_US"},
                           params={"q": query[:100], "limit": 25, "filter": "buyingOptions:{FIXED_PRICE}"})
        for row in response.get("itemSummaries", []):
            price = row.get("price") or {}
            href = public_link(row.get("itemWebUrl"), {"ebay.com", "www.ebay.com"})
            if not href or not urlsplit(href).path.startswith("/itm/"):
                continue
            record = as_record("ebay", row.get("legacyItemId") or row.get("itemId"), href,
                               row.get("title"), price.get("value"), price.get("currency"),
                               ComparableKind.ASK, condition=row.get("condition", ""), listed=row.get("itemCreationDate"))
            if record:
                yield record


def normalize(text):
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


def match(record, facts, condition):
    title = normalize(record["title"])
    expected = [normalize(facts.get(key, "")) for key in ("brand", "model", "part_number", "variant", "size")]
    if record["currency"] != "USD":
        return "Currency differs from USD. No conversion applied."
    if re.search(r"\b(lot|bundle|broken|parts only|for parts|not working)\b", title):
        return "Possible lot, bundle or nonworking item."
    if not all(expected[:2]) or any(val and f" {val} " not in f" {title} " for val in expected):
        return "Exact identity or variant could not be established from the source."
    if normalize(record["condition"]) != normalize(condition):
        return "Condition differs or could not be matched."
    return "Title and condition match. Review quantity, variant and accessories against the source."


def collect(item):
    criteria = [item.facts.get(key, "") for key in ("brand", "model", "part_number", "variant", "size")]
    query = " ".join(dict.fromkeys(part for part in criteria if part)) or item.title
    providers = [EbayBrowsePricing()]
    if item.category == "music_gear":
        providers.insert(0, ReverbPricing())
    records, notes = [], ["eBay sold transactions require separate approved data access."]
    for provider in providers:
        try:
            found = list(provider.search(query))
        except ProviderError as error:
            notes.append(f"{provider.name}: {error}")
            continue
        notes.append(f"{provider.name}: retrieved {len(found)} candidates. Owner review is required.")
        for record in found:
            record["match_reason"] = match(record, item.facts, item.condition)
            records.append(record)
    return records, notes


def update_evidence(snapshot):
    summaries = {}
    qs = snapshot.comparables.filter(included=True, reviewed=True, currency="USD").order_by("pk")
    order = {kind: rank for rank, kind in enumerate(
        (ComparableKind.SALE, ComparableKind.SOLD, ComparableKind.ASK, ComparableKind.MANUAL))}
    seen = set()
    groups = {kind: [] for kind in ComparableKind.values}
    for comp in sorted(qs, key=lambda comp: order[comp.kind]):
        parsed = urlsplit(comp.url)
        key = (parsed.hostname.removeprefix("www.") if parsed.hostname else "", parsed.path.rstrip("/"))
        if key in seen:
            continue
        seen.add(key)
        groups[comp.kind].append(comp.amount)
    for kind, prices in groups.items():
        if prices:
            prices.sort()
            summaries[kind] = {"count": len(prices), "low": str(prices[0]), "high": str(prices[-1]),
                               "median": str(median(prices).quantize(Decimal(".01")))}
    eligible = [kind for kind in (ComparableKind.SALE, ComparableKind.SOLD, ComparableKind.ASK)
                if summaries.get(kind, {}).get("count", 0) >= 2]
    if eligible:
        source = eligible[0]
        summary = summaries[source]
        summaries["strategies"] = {"source": source, "quick": summary["low"], "balanced": summary["median"],
                                    "patient": summary["high"]}
    snapshot.evidence = summaries
    snapshot.save(update_fields=["evidence", "updated_at"])
