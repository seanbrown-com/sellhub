from decimal import Decimal, InvalidOperation
from urllib.parse import urlsplit

from django.db import transaction

from .credentials import access_token
from .models import Channel, Connection, Listing, OperationState
from .operations import assert_lease, finish, locked
from .provider_capabilities import UnsupportedOperation, owned_inventory_available
from .providers.base import ProviderError, public_link, strict_id
from .providers.etsy import Etsy
from .providers.reverb import Reverb


def amount_usd(value):
    if not isinstance(value, dict) or value.get("currency_code", value.get("currency")) != "USD":
        return None
    try:
        divisor = Decimal(str(value.get("divisor", 1)))
        if divisor <= 0:
            return None
        amount = Decimal(str(value.get("amount"))) / divisor
        if amount.is_finite() and 0 <= amount < Decimal("10000000000"):
            return format(amount, ".2f")
    except InvalidOperation:
        pass
    return None


def normalize(row, connection, client):
    if not isinstance(row, dict) or str(row.get("shop_id")) != connection.account:
        raise ProviderError("A seller inventory row could not be matched to the connected shop.")
    reverb = connection.channel == Channel.REVERB
    remote_id = strict_id(row.get("id" if reverb else "listing_id"))
    state = row.get("state")
    if isinstance(state, dict):
        state = state.get("slug")
    states = {"active": "Active", "live": "Active", "draft": "Draft", "sold": "Displayed as sold",
              "ended": "Ended", "inactive": "Inactive", "sold_out": "Sold out", "expired": "Expired"}
    href = row.get("_links", {}).get("web", {}).get("href") if reverb else row.get("url")
    url = public_link(href, client.public_hosts if reverb else {"etsy.com", "www.etsy.com"})
    if url:
        parts = urlsplit(url).path.strip("/").split("/")
        if reverb:
            url = url if len(parts) == 2 and parts[0] == "item" and parts[1].split("-")[0] == remote_id else ""
        elif len(parts) < 2 or parts[:2] != ["listing", remote_id]:
            url = ""
    return {"remote_id": remote_id, "state": states.get(state, "Unknown"), "url": url,
            "title": str(row.get("title") or "Untitled")[:200], "price": amount_usd(row.get("price"))}


def read_owned_inventory(op):
    data = Connection.objects.filter(pk=op.payload["connection"], owner_id=op.owner_id).first()
    if not data or not owned_inventory_available(data):
        raise UnsupportedOperation("Reconnect the original account and grant seller inventory access.")
    adapter = {Channel.ETSY: Etsy, Channel.REVERB: Reverb}[data.channel]
    client = adapter(data, access_token(data))
    observed = {}
    more = False
    for rows, more in client.owned_pages(100):
        for row in rows:
            item = normalize(row, data, client)
            identifier = item["remote_id"]
            if identifier in observed:
                raise ProviderError("Seller inventory contains duplicate IDs. Run a fresh read.")
            observed[identifier] = item
    with transaction.atomic():
        _, current = locked(op.pk)
        assert_lease(current, op)
        data = Connection.objects.select_for_update().get(pk=data.pk, owner_id=op.owner_id)
        if not owned_inventory_available(data):
            return finish(op, OperationState.CANCELED, "Seller inventory access changed during the read.")
        tracked = Listing.objects.filter(connection=data, item__owner_id=op.owner_id).exclude(remote_id="")
        for row in tracked:
            if result := observed.get(row.remote_id):
                result["item_id"] = str(row.item_id)
                result["price_changed"] = result["price"] is not None and Decimal(result["price"]) != row.price
        return finish(op, OperationState.VERIFIED, "Seller inventory read completed.", result={
            "listings": list(observed.values()), "limited": more, "account": data.account, "environment": data.environment,
        })
