import re
from decimal import Decimal, InvalidOperation
from statistics import median
from urllib.parse import urlsplit

from django.conf import settings
from django.utils.dateparse import parse_datetime

from .channels import publish_environment
from .inventory import audit
from .marketplace_config import application_credentials
from .models import Channel, ComparableKind, ItemKind, Listing, SellerEnvironment
from .openai_config import api_key_for, has_api_key
from .providers import comparable_web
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

    def __init__(self, owner_id):
        self.owner_id = owner_id

    def search(self, query):
        if publish_environment(Channel.REVERB, self.owner_id) != SellerEnvironment.PRODUCTION:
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

    def __init__(self, owner_id):
        self.owner_id = owner_id

    def search(self, query):
        if not settings.EBAY_ENABLE_BROWSE or publish_environment(Channel.EBAY, self.owner_id) != SellerEnvironment.PRODUCTION:
            raise ProviderError("Production eBay Browse access is not enabled.")
        app = application_credentials(self.owner_id, Channel.EBAY, "production")
        token = app_token("production", app)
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


IDENTITY_FIELDS = ("brand", "model", "part_number", "variant", "size")
PRICE_LABELS = {ComparableKind.SALE: "Confirmed sales", ComparableKind.SOLD: "Displayed sold prices",
                ComparableKind.ASK: "Active asking prices"}
ACTIVE_LOW_STRATEGY = "active_low"
NONCOMPARABLE = re.compile(r"\b(lot|bundle|broken|parts only|for parts|not working|untested)\b")


def profile_for(values):
    facts = {key: values[key] for key in IDENTITY_FIELDS if values.get(key)}
    return {"category": values.get("category") or ItemKind.OTHER, "condition": values.get("condition") or "",
            "facts": facts, "title": values.get("title", "") if not (facts.get("model") or facts.get("part_number")) else ""}


def has_photo_identity(profile):
    facts = profile["facts"]
    return bool(facts.get("part_number") or (facts.get("brand") and facts.get("model")))


def normalize(text):
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


def contains(text, part):
    return f" {normalize(part)} " in f" {normalize(text)} "


def identity_match(title, currency, facts):
    if currency != "USD":
        return "Currency differs from USD. No conversion applied."
    if NONCOMPARABLE.search(normalize(title)):
        return "Possible lot, bundle, or item without verified working condition."
    identifiers = [facts.get(key) for key in ("model", "part_number") if facts.get(key)]
    if not identifiers or not any(contains(title, value) for value in identifiers):
        return "Exact model or part number could not be matched."
    # For complex variant strings, require visible capacity if a capacity is known.
    variant = facts.get("variant", "")
    capacity = storage_capacities(variant)
    recorded_capacity = {value.replace(" ", "") for value in capacity}
    title_capacity = {value.replace(" ", "") for value in storage_capacities(title)}
    if not recorded_capacity.issubset(title_capacity):
        return "Storage capacity could not be matched."
    if not capacity and variant and not contains(title, variant):
        return "Exact variant could not be matched."
    if facts.get("size") and not contains(title, facts["size"]):
        return "Exact size could not be matched."
    return ""


def storage_capacities(text):
    return re.findall(r"\b\d+(?:\.\d+)?\s*(?:tb|gb|mb)\b(?!\s*/\s*s\b)", text.lower())


def match(record, facts, condition):
    reason = identity_match(record["title"], record["currency"], facts)
    if reason:
        return reason
    if not condition or normalize(record["condition"]) != normalize(condition):
        return "Model matches. Compare condition and what's included before using this price."
    return "Model and condition match. Review quantity and what's included."


def collect(profile, config=None):
    facts = profile["facts"]
    model, part_number = facts.get("model", ""), facts.get("part_number", "")
    variant = facts.get("variant", "")
    criteria = [facts.get("brand", ""), model]
    if part_number and (not model or not contains(part_number, model)):
        criteria.append(part_number)
    criteria.extend([" ".join(storage_capacities(variant)) or variant, facts.get("size", "")])
    query = " ".join(dict.fromkeys(part for part in criteria if part)) or profile["title"]
    providers = []
    owner_id = config.owner_id if config else None
    if profile["category"] == ItemKind.GEAR:
        providers.append(ReverbPricing(owner_id))
    if settings.EBAY_ENABLE_BROWSE and publish_environment(Channel.EBAY, owner_id) == SellerEnvironment.PRODUCTION:
        providers.append(EbayBrowsePricing(owner_id))
    records, notes, completed = [], [], False
    for provider in providers:
        try:
            found = list(provider.search(query))
        except ProviderError as error:
            notes.append(f"{provider.name}: {error}")
            continue
        notes.append(f"{provider.name}: {len(found)} listing candidates.")
        records.extend(found)
        completed = True
    if config and has_api_key(config) and config.daily_limit > 0:
        try:
            found = comparable_web.search(query, profile["condition"], api_key=api_key_for(config), model=config.model)
        except ProviderError as error:
            notes.append(str(error))
        else:
            completed = True
            existing = {listing_key(record["url"]) for record in records}
            web_count = 0
            for source_id, url, title, price, condition in found:
                if listing_key(url) in existing:
                    continue
                record = as_record("OpenAI Web Search", source_id, url, title, price, "USD",
                                   ComparableKind.ASK, condition=condition)
                if record:
                    records.append(record)
                    web_count += 1
            notes.append(f"OpenAI Web Search: {web_count} linked asking-price candidates. Check the source for current prices.")
    elif not providers:
        notes.append("Add an OpenAI API key in Settings to search public listings, or add a comparable manually.")
    if completed and not records:
        notes.append("No usable comparable prices were found for this search.")
    for record in records:
        record["match_reason"] = match(record, facts, profile["condition"])
    return records, notes, completed


def listing_key(url):
    source = comparable_web.listing_source(url)
    if source:
        return source[0]
    parsed = urlsplit(url)
    return (parsed.hostname or "").removeprefix("www."), parsed.path.rstrip("/")


def matching_prices(snapshot, comparables, kinds):
    groups = {kind: {} for kind in kinds}
    facts = snapshot.research_profile["facts"]
    for comp in comparables:
        if (comp.kind in groups and comp.amount > 0 and comp.provider != "owner"
                and (not comp.reviewed or comp.included) and not NONCOMPARABLE.search(normalize(comp.condition))
                and not identity_match(comp.title, comp.currency, facts)):
            groups[comp.kind].setdefault(listing_key(comp.url), comp.amount)
    return groups


def provisional_ranges(snapshot):
    if not snapshot or not snapshot.research_profile:
        return []
    groups = matching_prices(snapshot, snapshot.comparables.order_by("pk"), PRICE_LABELS)
    return [{"label": PRICE_LABELS[kind], "count": len(prices), "low": min(prices.values()), "high": max(prices.values())}
            for kind, prices in groups.items() if len(prices) >= 2]


def initialize_listing_prices(item, snapshot, comparables):
    """Set initial prices under the item lock. Unconfirmed items keep the proposed prices on their snapshot."""
    if (item.frozen or item.revision != snapshot.revision or not snapshot.research_profile
            or item.ask is not None or item.floor is not None
            or item.listings.exclude(state__in=Listing.CLOSED).exists()):
        return
    if snapshot.strategy == ACTIVE_LOW_STRATEGY:
        if not item.approved_at or not snapshot.ask or snapshot.ask != snapshot.floor:
            return
    else:
        if snapshot.ask is not None or snapshot.floor is not None:
            return
        asks = matching_prices(snapshot, comparables, [ComparableKind.ASK])[ComparableKind.ASK]
        if not asks:
            return
        snapshot.ask = snapshot.floor = min(asks.values())
        snapshot.strategy = ACTIVE_LOW_STRATEGY
        snapshot.save(update_fields=["ask", "floor", "strategy", "updated_at"])
    if item.approved_at:
        item.ask, item.floor = snapshot.ask, snapshot.floor
        item.version += 1
        item.save(update_fields=["ask", "floor", "version", "updated_at"])
        audit(item, "Ask and floor set from active asking prices", source="system", price=str(item.ask),
              revision=item.revision)


def update_evidence(snapshot):
    summaries = {}
    qs = snapshot.comparables.filter(included=True, reviewed=True, currency="USD").order_by("pk")
    order = {kind: rank for rank, kind in enumerate(
        (ComparableKind.SALE, ComparableKind.SOLD, ComparableKind.ASK, ComparableKind.MANUAL))}
    seen = set()
    groups = {kind: [] for kind in ComparableKind.values}
    for comp in sorted(qs, key=lambda comp: order[comp.kind]):
        key = listing_key(comp.url)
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
