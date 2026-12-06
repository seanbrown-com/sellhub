"""OfferUp destination rules shared by the viewer and its HTTPS egress service."""
import json
import os
import re
from urllib.parse import urlsplit


OFFERUP_HOME = "https://offerup.com/"
CRAIGSLIST_ACCOUNT = "https://accounts.craigslist.org/login/home"
FACEBOOK_SELLING = "https://www.facebook.com/marketplace/you/selling"
FACEBOOK_BRIDGE = "http://facebook-browser:3001"
SELLER_COMPOSERS = {
    "vinted": "https://www.vinted.com/items/new",
    "mercari": "https://www.mercari.com/sell/",
    "poshmark": "https://poshmark.com/create-listing",
    "depop": "https://www.depop.com/products/create/",
}
COMPOSER_DOMAINS = {
    "vinted": ("vinted.com", "vinted.net"),
    "mercari": ("mercari.com", "mercdn.net"),
    "poshmark": ("poshmark.com", "poshmarkcdn.com"),
    "depop": ("depop.com",),
}
CRAIGSLIST_LISTING_PATH = re.compile(r"/(?:[a-z0-9]{3}/){0,2}(?:d/[^/]+/)?(\d{5,20})\.html/?")
OFFERUP_PHOTO_HOST = "ou-thumbor-images.s3.amazonaws.com"
DNS_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
DNS_HOSTNAME = re.compile(rf"(?:{DNS_LABEL}\.)+[a-z](?:[a-z0-9-]{{0,61}}[a-z0-9])?")
OFFERUP_SELLER_READS = {"GetUser", "GetMySellingListings", "GetMyArchivedListings", "GetListingDetailByListingId"}


def offerup_host(host):
    return bool(host and re.fullmatch(rf"(?:{DNS_LABEL}\.)*offerup\.com", host))


def craigslist_host(host):
    return bool(host and re.fullmatch(rf"(?:{DNS_LABEL}\.)?craigslist\.org", host))


def facebook_host(host):
    return bool(host and re.fullmatch(rf"(?:{DNS_LABEL}\.)*(?:facebook\.com|facebook\.net|fbcdn\.net|fbsbx\.com)", host))


def composer_host(marketplace, host):
    return bool(host and any(host == domain or host.endswith("." + domain)
                             for domain in COMPOSER_DOMAINS.get(marketplace, ())))


def seller_page(marketplace, url):
    host = https_hostname(url)
    domain = COMPOSER_DOMAINS[marketplace][0]
    return host in {domain, f"www.{domain}"}


def composer_page(marketplace, url):
    if not seller_page(marketplace, url):
        return False
    path = urlsplit(url).path.rstrip("/")
    expected = urlsplit(SELLER_COMPOSERS[marketplace]).path.rstrip("/")
    return path == expected


def https_hostname(url):
    try:
        parts = urlsplit(url)
        host = parts.hostname
        if (parts.scheme == "https" and parts.username is None and parts.password is None and parts.port in (None, 443)
                and host and len(host) <= 253 and DNS_HOSTNAME.fullmatch(host)):
            return host
    except ValueError:
        pass
    return ""


def offerup_url(url):
    return offerup_host(https_hostname(url))


def unique_json_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate JSON keys")
    return result


def offerup_status_query(url, data):
    """Allow the seller page's named GraphQL reads, which it transports over POST."""
    if (https_hostname(url) not in {"offerup.com", "www.offerup.com"}
            or urlsplit(url).path != "/api/graphql" or urlsplit(url).query
            or not isinstance(data, str) or len(data) > 24_000):
        return False
    try:
        body = json.loads(data, object_pairs_hook=unique_json_object)
    except (ValueError, RecursionError):
        return False
    if not isinstance(body, dict):
        return False
    name, document = body.get("operationName"), body.get("query")
    # GraphQL selects the unique named operation. Its declaration must be a query.
    return (isinstance(name, str) and name in OFFERUP_SELLER_READS and isinstance(document, str)
            and bool(re.match(rf"\A\s*query\s+{name}(?=\s|\(|{{)", document)))


def craigslist_url(url):
    return craigslist_host(https_hostname(url))


def craigslist_listing(url):
    host = https_hostname(url)
    if (not craigslist_host(host) or host in {"craigslist.org", "www.craigslist.org", "accounts.craigslist.org",
                                             "post.craigslist.org", "images.craigslist.org"}):
        return None
    path = urlsplit(url).path.rstrip("/")
    match = CRAIGSLIST_LISTING_PATH.fullmatch(path)
    return (match[1], f"https://{host}{path}") if match else None


def craigslist_public_url(url):
    target = craigslist_listing(url)
    if target:
        return target[1]
    host = https_hostname(url)
    path = urlsplit(url).path.rstrip("/") if host else ""
    if host in {"craigslist.org", "www.craigslist.org"} and re.fullmatch(r"/view/d/[^/]+/[a-zA-Z0-9]{16,64}", path):
        return f"https://{host}{path}"
    return ""


def offerup_upload_host():
    host = os.getenv("SELLHUB_OFFERUP_UPLOAD_HOST", "").strip().lower() or OFFERUP_PHOTO_HOST
    return host if len(host) <= 253 and DNS_HOSTNAME.fullmatch(host) else ""


def profile_identity(url):
    if not offerup_url(url):
        return ""
    parts = urlsplit(url)
    if parts.hostname in {"offerup.com", "www.offerup.com"} and re.fullmatch(r"/p/\d{1,32}/?", parts.path):
        return OFFERUP_HOME.rstrip("/") + parts.path.rstrip("/")
    return ""
