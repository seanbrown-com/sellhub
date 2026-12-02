"""OfferUp destination rules shared by the viewer and its HTTPS egress service."""
import re
from urllib.parse import urlsplit


OFFERUP_HOME = "https://offerup.com/"


def offerup_host(host):
    return bool(host and re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)*offerup\.com", host))


def offerup_url(url):
    try:
        parts = urlsplit(url)
        return (parts.scheme == "https" and offerup_host(parts.hostname)
                and parts.username is None and parts.password is None and parts.port in (None, 443))
    except ValueError:
        return False


def profile_identity(url):
    if not offerup_url(url):
        return ""
    parts = urlsplit(url)
    if parts.hostname in {"offerup.com", "www.offerup.com"} and re.fullmatch(r"/p/\d{1,32}/?", parts.path):
        return OFFERUP_HOME.rstrip("/") + parts.path.rstrip("/")
    return ""
