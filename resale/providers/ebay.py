from html import escape

from resale.marketplace_config import application_for_connection
from resale.models import ListingState

from .base import Observation, ProviderError, request, strict_id

CONDITION_IDS = {
    "NEW": "1000", "NEW_OTHER": "1500", "NEW_WITH_DEFECTS": "1750", "LIKE_NEW": "2750",
    "PRE_OWNED_EXCELLENT": "2990", "USED_EXCELLENT": "3000", "PRE_OWNED_FAIR": "3010",
    "USED_VERY_GOOD": "4000", "USED_GOOD": "5000", "USED_ACCEPTABLE": "6000",
    "FOR_PARTS_OR_NOT_WORKING": "7000",
}


def api_host(environment):
    return "https://api.sandbox.ebay.com" if environment == "sandbox" else "https://api.ebay.com"


class Ebay:
    def __init__(self, connection, token):
        self.connection = connection
        self.environment = connection.environment
        self.host = api_host(self.environment)
        self.site = "www.sandbox.ebay.com" if connection.environment == "sandbox" else "www.ebay.com"
        self.headers = {"Authorization": f"Bearer {token}", "Content-Language": "en-US",
                        "Accept-Language": "en-US", "X-EBAY-C-MARKETPLACE-ID": "EBAY_US"}

    def api(self, method, path, **kwargs):
        return request(method, self.host + path, headers=self.headers, **kwargs)

    def find(self, sku):
        try:
            result = self.api("GET", "/sell/inventory/v1/offer",
                              params={"sku": sku, "marketplace_id": "EBAY_US", "format": "FIXED_PRICE"})
        except ProviderError as error:
            if error.status == 404 and (not error.codes or set(error.codes) & {"25710", "25713"}):
                return ""
            raise
        offers = result.get("offers")
        if not isinstance(offers, list) or len(offers) > 1 or result.get("next"):
            raise ProviderError("eBay SKU lookup was ambiguous.")
        if not offers:
            return ""
        offer = offers[0]
        if offer.get("sku") != sku or offer.get("marketplaceId") != "EBAY_US":
            raise ProviderError("eBay offer did not match this SKU and region.")
        return strict_id(offer.get("offerId"))

    def create(self, data, guard, photos):
        sku = strict_id(data["remote_sku"])
        if self.find(sku):
            raise ProviderError("An offer already exists for this SKU. Check remote status.")
        location = self.api("GET", f"/sell/inventory/v1/location/{strict_id(data['location'])}")
        if (location.get("merchantLocationStatus") != "ENABLED"
                or (location.get("location") or {}).get("address", {}).get("country") != "US"):
            raise ProviderError("Select an enabled US merchant location.")
        for key, path in (("fulfillment", "fulfillment_policy"), ("payment", "payment_policy"),
                          ("return_policy", "return_policy")):
            rule = self.api("GET", f"/sell/account/v1/{path}/{strict_id(data[key])}")
            if rule.get("marketplaceId") != "EBAY_US":
                raise ProviderError("The selected eBay business policies must belong to eBay US.")
        category = strict_id(data["category"])
        app = application_for_connection(self.connection)
        app_headers = {"Authorization": f"Bearer {app_token(self.environment, app)}"}
        tree = request("GET", self.host + "/commerce/taxonomy/v1/get_default_category_tree_id",
                       headers=app_headers, params={"marketplace_id": "EBAY_US"})
        tree_id = strict_id(tree.get("categoryTreeId"))
        taxonomy = request("GET", self.host + f"/commerce/taxonomy/v1/category_tree/{tree_id}/get_item_aspects_for_category",
                           headers=app_headers, params={"category_id": category})
        aspects = taxonomy.get("aspects")
        if not isinstance(aspects, list):
            raise ProviderError("eBay required item specifics could not be verified.")
        missing = [row["localizedAspectName"] for row in aspects if row.get("aspectConstraint", {}).get("aspectRequired")
                   and not data["aspects"].get(row["localizedAspectName"])]
        if missing:
            raise ProviderError("Approve required eBay specifics: " + ", ".join(missing)[:190])
        for aspect in aspects:
            name = aspect["localizedAspectName"]
            if aspect.get("aspectConstraint", {}).get("aspectMode") == "SELECTION_ONLY" and name in data["aspects"]:
                choices = {value["localizedValue"] for value in aspect.get("aspectValues", [])}
                if choices and not set(data["aspects"][name]).issubset(choices):
                    raise ProviderError(f"Select an eBay-approved value for {name[:120]}.")
        metadata = request("GET", self.host + "/sell/metadata/v1/marketplace/EBAY_US/get_item_condition_policies",
                           headers=app_headers, params={"filter": f"categoryIds:{{{category}}}"})
        conditions = {str(row["conditionId"]): row for rule in metadata.get("itemConditionPolicies", [])
                      if str(rule.get("categoryId")) == category for row in rule.get("itemConditions", [])}
        selected = conditions.get(CONDITION_IDS[data["condition_code"]])
        if selected is None:
            raise ProviderError("The approved condition is unavailable in the selected eBay US category.")
        urls = photos("ebay")
        guard("ebay_inventory")
        self.api("PUT", f"/sell/inventory/v1/inventory_item/{sku}", json={
            "availability": {"shipToLocationAvailability": {"quantity": 1}},
            "condition": data["condition_code"],
            **({"conditionDescription": data["condition_text"]} if data.get("condition_text")
                and data["condition_code"] != "NEW" else {}),
            "product": {"title": data["title"], "description": data["body"], "aspects": data["aspects"],
                        "imageUrls": urls},
        })
        guard("ebay_offer")
        offer = self.api("POST", "/sell/inventory/v1/offer", json={
            "sku": sku, "marketplaceId": "EBAY_US", "format": "FIXED_PRICE", "availableQuantity": 1,
            "categoryId": category, "merchantLocationKey": data["location"],
            "listingDescription": escape(data["body"]).replace("\n", "<br>"),
            "listingPolicies": {"fulfillmentPolicyId": data["fulfillment"], "paymentPolicyId": data["payment"],
                                "returnPolicyId": data["return_policy"]},
            "pricingSummary": {"price": {"value": data["price"], "currency": "USD"}},
        })
        return strict_id(offer.get("offerId"))

    def prepare(self, remote_id, data, guard, photos):
        pass

    def activate(self, remote_id, data, guard):
        guard("ebay_publish")
        self.api("POST", f"/sell/inventory/v1/offer/{strict_id(remote_id)}/publish")

    def read(self, remote_id, data):
        result = self.api("GET", f"/sell/inventory/v1/offer/{strict_id(remote_id)}")
        if (str(result.get("offerId")) != remote_id or result.get("sku") != data["remote_sku"]
                or result.get("marketplaceId") != "EBAY_US"):
            raise ProviderError("eBay offer ownership or SKU could not be verified.")
        listing = result.get("listing") or {}
        listing_id = str(listing.get("listingId") or "")
        url = f"https://{self.site}/itm/{listing_id}" if listing_id.isdecimal() else ""
        status = result.get("status")
        remote_status = listing.get("listingStatus")
        sold_quantity = listing.get("soldQuantity")
        if status == "PUBLISHED" and url and type(sold_quantity) is int and sold_quantity >= 1:
            return Observation(remote_id, ListingState.SOLD, url)
        if status == "PUBLISHED" and remote_status == "ACTIVE" and url:
            return Observation(remote_id, ListingState.ACTIVE, url)
        if status == "UNPUBLISHED":
            return Observation(remote_id, ListingState.DRAFT, url)
        if status == "PUBLISHED" and remote_status == "ENDED" and url:
            return Observation(remote_id, ListingState.ENDED, url)
        return Observation(remote_id, url=url)

    def end(self, remote_id, data, guard):
        guard("ebay_withdraw")
        self.api("POST", f"/sell/inventory/v1/offer/{strict_id(remote_id)}/withdraw")


def app_token(environment, app):
    result = request("POST", api_host(environment) + "/identity/v1/oauth2/token",
                     auth=(app.client_id, app.client_secret),
                     data={"grant_type": "client_credentials", "scope": "https://api.ebay.com/oauth/api_scope"})
    token = result.get("access_token")
    if not token:
        raise ProviderError("eBay application token is unavailable.")
    return token
