import re
from urllib.parse import urlsplit, urlunsplit

from deploy.viewer_policy import SELLER_COMPOSERS
from django.core.exceptions import ValidationError

from .models import Channel, MarketplaceEnvironment, SellerEnvironment

DIRECT = {Channel.EBAY, Channel.REVERB, Channel.ETSY}
GUIDED = (Channel.VINTED, Channel.MERCARI, Channel.POSHMARK, Channel.DEPOP)
ASSISTED = {
    Channel.CRAIGSLIST: ("https://www.craigslist.org/about/sites", set(),
                         r"/(?:[a-z0-9]{3}/){0,2}(?:d/[^/]+/)?(\d{5,})\.html/?"),
    Channel.FACEBOOK: ("https://www.facebook.com/marketplace/create/item", {"facebook.com", "www.facebook.com", "m.facebook.com"}, r"/marketplace/item/(\d+)/?"),
    Channel.MERCARI: (SELLER_COMPOSERS["mercari"], {"mercari.com", "www.mercari.com"}, r"/us/item/(m\d+)/?"),
    Channel.OFFERUP: ("https://offerup.com/", {"offerup.com", "www.offerup.com"}, r"/item/detail/([a-fA-F0-9-]{36})/?"),
    Channel.VINTED: (SELLER_COMPOSERS["vinted"], {"vinted.com", "www.vinted.com"}, r"/items/(\d+)(?:-[^/]+)?/?"),
    Channel.DEPOP: (SELLER_COMPOSERS["depop"], {"depop.com", "www.depop.com"}, r"/products/([a-zA-Z0-9_]+-[a-zA-Z0-9][a-zA-Z0-9_-]*)/?"),
    Channel.POSHMARK: (SELLER_COMPOSERS["poshmark"], {"poshmark.com", "www.poshmark.com"}, r"/listing/(?:[^/]+-)?([a-fA-F0-9]{24})/?"),
}


def assisted_listing(channel, url):
    if channel not in ASSISTED:
        raise ValidationError("Select an assisted marketplace.")
    _, hosts, pattern = ASSISTED[channel]
    try:
        parsed = urlsplit(url)
        host = parsed.netloc.lower()
        allowed = host in hosts or (channel == Channel.CRAIGSLIST
                                    and re.fullmatch(r"[a-z0-9-]+\.craigslist\.org", host))
        match = re.fullmatch(pattern, parsed.path) if parsed.scheme == "https" and allowed else None
    except ValueError:
        match = None
    if not match:
        raise ValidationError("Enter the full HTTPS link to the published marketplace item.")
    cleaned = urlunsplit(("https", parsed.netloc.lower(), parsed.path, "", ""))
    remote_id = match.group(1)
    return (remote_id.lower() if channel in {Channel.DEPOP, Channel.POSHMARK} else remote_id), cleaned


def publish_environment(channel, owner_id):
    if channel in {Channel.EBAY, Channel.REVERB}:
        choice = MarketplaceEnvironment.objects.filter(owner_id=owner_id, channel=channel)
        return choice.values_list("environment", flat=True).first() or SellerEnvironment.SANDBOX
    return SellerEnvironment.PRODUCTION


def seller_dashboard(listing):
    environment = listing.connection.environment if listing.connection_id else ""
    if listing.channel == Channel.EBAY:
        return ("https://www.sandbox.ebay.com/mys/home" if environment == "sandbox"
                else "https://www.ebay.com/sh/lst/active")
    if listing.channel == Channel.REVERB:
        return ("https://sandbox.reverb.com/my/listings" if environment == "sandbox"
                else "https://reverb.com/my/listings")
    if listing.channel == Channel.ETSY:
        return "https://www.etsy.com/your/shops/me/tools/listings"
    return ASSISTED.get(listing.channel, ("",))[0]
