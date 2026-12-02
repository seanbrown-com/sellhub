from urllib.parse import parse_qs, urlsplit

from resale.models import ListingState

from .base import Observation, ProviderError, public_link, request, strict_id


def api_host(environment):
    return "https://sandbox.reverb.com" if environment == "sandbox" else "https://api.reverb.com"


class Reverb:
    def __init__(self, connection, token):
        self.host = api_host(connection.environment)
        self.shop_id = str(connection.account)
        self.shop_slug = connection.defaults.get("shop_slug", "")
        self.public_hosts = ({"sandbox.reverb.com"} if connection.environment == "sandbox"
                             else {"reverb.com", "www.reverb.com"})
        self.headers = {"Authorization": f"Bearer {token}", "Accept": "application/hal+json",
                        "Content-Type": "application/hal+json", "Accept-Version": "3.0"}

    def api(self, method, path, **kwargs):
        return request(method, f"{self.host}/api/{path}", headers=self.headers, **kwargs)

    def verify_shop(self):
        self.api("GET", "my/account")
        result = self.api("GET", "shop")
        shop = result.get("shop", result)
        slug = shop.get("slug") or shop.get("_links", {}).get("web", {}).get("href", "").rstrip("/").rsplit("/", 1)[-1]
        if str(shop.get("id")) != self.shop_id or slug != self.shop_slug:
            raise ProviderError("The Reverb token does not belong to the selected shop.")
        return shop

    def owned_pages(self, limit):
        self.verify_shop()
        for page in range(1, limit // 25 + 1):
            result = self.api("GET", "my/listings", params={"state": "all", "page": page, "per_page": 25})
            rows = result.get("listings")
            links = result.get("_links", {})
            if not isinstance(rows, list) or len(rows) > 25 or not isinstance(links, dict):
                raise ProviderError("Reverb returned an invalid inventory page.")
            next_link = links.get("next")
            if next_link:
                href = next_link.get("href") if isinstance(next_link, dict) else None
                url = urlsplit(href or "")
                if (f"{url.scheme}://{url.netloc}" != self.host or url.path != "/api/my/listings"
                        or parse_qs(url.query).get("page") != [str(page + 1)]):
                    raise ProviderError("Reverb inventory pagination could not be verified.")
            yield rows, bool(next_link)
            if not next_link:
                break

    def find(self, sku):
        result = self.api("GET", "my/listings", params={"sku": sku, "state": "all"})
        rows = result.get("listings")
        if not isinstance(rows, list) or result.get("_links", {}).get("next"):
            raise ProviderError("Reverb SKU lookup was incomplete.")
        matching = [row for row in rows if row.get("sku") == sku]
        if len(matching) > 1:
            raise ProviderError("More than one Reverb listing matched the SKU.")
        return strict_id(matching[0].get("id")) if matching else ""

    def create(self, data, guard, photos):
        self.verify_shop()
        if self.find(data["remote_sku"]):
            raise ProviderError("A Reverb listing already exists for this SKU. Check remote status.")
        categories = self.api("GET", "categories/flat").get("categories", [])
        conditions = self.api("GET", "listing_conditions").get("conditions", [])
        if (not any(row.get("uuid") == data["category"] for row in categories)
                or not any(row.get("uuid") == data["condition_code"] for row in conditions)):
            raise ProviderError("Choose a Reverb category and condition permitted for this account.")
        urls = photos("reverb")
        guard("reverb_draft")
        result = self.api("POST", "listings", json={
            "sku": data["remote_sku"], "title": data["title"], "description": data["body"],
            "make": data["brand"], "model": data["model"], "finish": data.get("color", ""),
            "categories": [{"uuid": data["category"]}], "condition": {"uuid": data["condition_code"]},
            "price": {"amount": data["price"], "currency": "USD"}, "photos": urls,
            "publish": False, "inventory": 1, "offers_enabled": False,
            "shipping_profile_id": data["shipping_profile"],
        })
        return strict_id(result.get("listing", result).get("id"))

    def prepare(self, remote_id, data, guard, photos):
        pass

    def activate(self, remote_id, data, guard):
        guard("reverb_publish")
        self.api("PUT", f"listings/{strict_id(remote_id)}", json={"publish": True})

    def read(self, remote_id, data):
        result = self.api("GET", f"listings/{strict_id(remote_id)}")
        row = result.get("listing", result)
        if (str(row.get("shop_id")) != self.shop_id or str(row.get("id")) != remote_id
                or row.get("sku") != data["remote_sku"] or self.find(data["remote_sku"]) != remote_id):
            raise ProviderError("Reverb listing ownership or SKU could not be verified.")
        value = row.get("state")
        state_key = value.get("slug") if isinstance(value, dict) else value
        url = public_link(row.get("_links", {}).get("web", {}).get("href"), self.public_hosts)
        if url and not url.split("?", 1)[0].split("/", 3)[-1].startswith("item/"):
            url = ""
        state = {
            "live": ListingState.ACTIVE if url else ListingState.UNKNOWN,
            "draft": ListingState.DRAFT, "sold": ListingState.SOLD,
            "ended": ListingState.ENDED,
        }.get(state_key, ListingState.UNKNOWN)
        return Observation(remote_id, state, url)

    def end(self, remote_id, data, guard):
        guard("reverb_inventory_zero")
        self.api("PUT", f"listings/{strict_id(remote_id)}", json={"inventory": 0})
