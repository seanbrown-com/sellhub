from dataclasses import dataclass

from django.conf import settings

from .channels import DIRECT, GUIDED, publish_environment
from .marketplace_config import has_matching_application
from .models import Channel, SellerEnvironment
from .providers.base import ProviderError
from .providers.facebook import available_for as facebook_opentabs_available
from .workflow_capabilities import has_attestation
from .workflow_viewer import composer_viewer_allowed, craigslist_browser_enabled, craigslist_viewer_allowed


OWNED_SCOPES = {Channel.REVERB: "read_listings", Channel.ETSY: "listings_r"}
ACTIONS = ("Publish", "Edit", "Status", "End", "Owned listings", "Sales", "Read inbox", "Send reply")


class UnsupportedOperation(ProviderError):
    pass


def owned_inventory_available(connection):
    required = OWNED_SCOPES.get(connection.channel)
    return bool(required and required in connection.scopes.split() and connection.enabled
                and connection.encrypted_credentials and connection.region == "US"
                and (connection.environment == SellerEnvironment.SANDBOX or settings.OWNED_INVENTORY_PILOT)
                and connection.environment == publish_environment(connection.channel, connection.owner_id)
                and has_matching_application(connection))


@dataclass(frozen=True)
class MarketplaceCapabilities:
    marketplace: str
    method: str
    account: str
    environment: str
    actions: tuple
    evidence: str

    @property
    def action_states(self):
        return zip(ACTIONS, self.actions, strict=True)


def capability_rows(owner_id, connections, browsers):
    by_channel = {row.channel: row for row in connections if row.enabled}
    for channel in Channel:
        row = by_channel.get(channel)
        if channel in DIRECT:
            connected = bool(row and row.encrypted_credentials and row.region == "US"
                             and row.environment == publish_environment(channel, owner_id)
                             and has_matching_application(row))
            ready = "Connected" if connected else "Connect account"
            owned = ("Read available" if connected and owned_inventory_available(row) else "Scope or connection required"
                     ) if channel in OWNED_SCOPES else "Unavailable"
            if (channel in OWNED_SCOPES and connected and row.environment == SellerEnvironment.PRODUCTION
                    and not settings.OWNED_INVENTORY_PILOT):
                owned = "Production pilot disabled"
            yield MarketplaceCapabilities(channel.label, "Official API", row.account if row else "",
                                          row.environment if row else "",
                                          (ready, "Seller dashboard", ready, ready, owned,
                                           "Tracked offers" if channel == Channel.EBAY else "Unavailable",
                                           ready if channel == Channel.EBAY else "Unavailable", "Unavailable"),
                                          "Fixture tested · credentialed acceptance pending")
            continue
        registered = [account for account in browsers if account.marketplace == channel and not account.revoked_at]
        if channel == Channel.OFFERUP and registered:
            for account in registered:
                actions = tuple("Permission recorded" if has_attestation(account, action) else "Permission required"
                                for action in ("publish", "update", "check", "end"))
                yield MarketplaceCapabilities(channel.label, "Assisted browser pilot", account.label, "US",
                                              (*actions, "Unavailable", "Unavailable",
                                               "Permission recorded" if has_attestation(account, "inbox") else
                                               "Permission required", "Unavailable"),
                                              "Fixture tested · credentialed acceptance pending")
        elif channel == Channel.CRAIGSLIST and registered and craigslist_browser_enabled():
            for account in registered:
                publish = craigslist_viewer_allowed(account, "publish")
                end = craigslist_viewer_allowed(account, "end")
                yield MarketplaceCapabilities(channel.label, "Assisted Playwright", account.label, "US",
                                              ("Fill and verify" if publish else "Permission required", "Seller dashboard",
                                               "Verify publication" if publish else "Owner checks",
                                               "Verify removal" if end else "Owner confirms",
                                               "Unavailable", "Unavailable", "Email", "Email"),
                                              "Fixture tested · credentialed acceptance pending")
        elif channel == Channel.FACEBOOK and registered and facebook_opentabs_available(registered[0].owner):
            for account in registered:
                connected = bool(account.facebook_seller_id)
                inventory = has_attestation(account, "inventory")
                publish = connected and inventory and has_attestation(account, "publish")
                end = connected and inventory and has_attestation(account, "end")
                yield MarketplaceCapabilities(channel.label, "OpenTabs", account.label, "Production",
                                              ("Owner-approved submission" if publish else "Permission or link required",
                                               "Seller dashboard", "Owner confirms visibility",
                                               "Confirmed deletion" if end else "Owner confirms",
                                               "Read available" if inventory else "Permission required",
                                               "Owner records sale", "In Facebook", "In Facebook"),
                                              "Fixture tested · credentialed acceptance pending")
        elif channel in GUIDED:
            composers = [account for account in registered if composer_viewer_allowed(account)]
            for account in composers or [None]:
                yield MarketplaceCapabilities(
                    channel.label, "Experimental browser preparation" if account else "Guided posting",
                    account.label if account else "", "US",
                    ("Fill and attach in browser · owner posts" if account else "Prepare in Sell Hub · owner posts",
                     "Seller dashboard", "Owner checks", "Owner confirms", "Owner links each URL", "Owner reports sale",
                     "On marketplace", "On marketplace"),
                    "Local Chromium fixtures tested · marketplace status owner reported",
                )
        else:
            yield MarketplaceCapabilities(channel.label, "Assisted", "", "",
                                          ("Owner posts", "Owner edits", "Owner checks", "Owner confirms",
                                           "Unavailable", "Unavailable", "Unavailable", "Unavailable"), "Owner reported")
