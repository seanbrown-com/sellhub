from resale.marketplace_config import application_for_connection
from resale.models import ListingState

from .base import Observation, ProviderError, public_link, request, strict_id

BASE = "https://api.etsy.com/v3/application"


def app_header(app):
    return {"x-api-key": f"{app.client_id}:{app.client_secret}"}


class Etsy:
    def __init__(self, connection, token, *, application=None):
        app = application or application_for_connection(connection)
        self.headers = {**app_header(app), "Authorization": f"Bearer {token}"}
        self.shop_id = strict_id(connection.account)

    def api(self, method, path, **kwargs):
        return request(method, BASE + path, headers=self.headers, **kwargs)

    def shop(self):
        shop = self.api("GET", f"/shops/{self.shop_id}")
        if str(shop.get("shop_id")) != self.shop_id or shop.get("currency_code") != "USD":
            raise ProviderError("Select an Etsy shop with USD as its shop currency.")
        return shop

    def find(self, sku):
        # Draft creation has no atomic SKU field. An ambiguous create requires seller review.
        return ""

    def create(self, data, guard, photos):
        self.shop()
        guard("etsy_draft")
        body = {
            "quantity": 1, "title": data["title"], "description": data["body"], "price": data["price"],
            "who_made": data["who_made"], "when_made": data["when_made"], "taxonomy_id": data["category"],
            "is_supply": str(data["eligibility"] == "supply").lower(), "type": "physical",
            "shipping_profile_id": data["shipping_profile"], "readiness_state_id": data["processing_profile"],
        }
        if data.get("production_partner"):
            body["production_partner_ids"] = data["production_partner"]
        result = self.api("POST", f"/shops/{self.shop_id}/listings", data=body)
        return strict_id(result.get("listing_id"))

    def prepare(self, remote_id, data, guard, photos):
        for rank, photo in enumerate(photos("file"), start=1):
            guard(f"etsy_photo_{rank}")
            result = self.api("POST", f"/shops/{self.shop_id}/listings/{strict_id(remote_id)}/images",
                              files={"image": ("listing.jpg", photo, "image/jpeg")}, data={"rank": str(rank)})
            strict_id(result.get("listing_image_id"))

    def activate(self, remote_id, data, guard):
        guard("etsy_publish")
        self.api("PATCH", f"/shops/{self.shop_id}/listings/{strict_id(remote_id)}", data={"state": "active"})

    def read(self, remote_id, data):
        row = self.api("GET", f"/listings/{strict_id(remote_id)}")
        if str(row.get("listing_id")) != remote_id or str(row.get("shop_id")) != self.shop_id:
            raise ProviderError("Etsy listing ownership could not be verified.")
        url = public_link(row.get("url"), {"www.etsy.com", "etsy.com"})
        if url and f"/listing/{remote_id}" not in url.split("?", 1)[0]:
            url = ""
        state = {
            "active": ListingState.ACTIVE if url else ListingState.UNKNOWN,
            "published": ListingState.ACTIVE if url else ListingState.UNKNOWN,
            "inactive": ListingState.ENDED, "deactivated": ListingState.ENDED,
            "expired": ListingState.ENDED, "sold_out": ListingState.ENDED, "edit": ListingState.ENDED, "draft": ListingState.DRAFT,
        }.get(row.get("state"), ListingState.UNKNOWN)
        return Observation(remote_id, state, url)

    def end(self, remote_id, data, guard):
        guard("etsy_deactivate")
        self.api("PATCH", f"/shops/{self.shop_id}/listings/{strict_id(remote_id)}", data={"state": "inactive"})
