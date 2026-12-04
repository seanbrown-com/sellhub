"""OfferUp destination rules shared by the viewer and its HTTPS egress service."""
import os
import re
from urllib.parse import urlsplit


OFFERUP_HOME = "https://offerup.com/"
CRAIGSLIST_ACCOUNT = "https://accounts.craigslist.org/login/home"
CRAIGSLIST_LISTING_PATH = re.compile(r"/(?:[a-z0-9]{3}/){0,2}(?:d/[^/]+/)?(\d{5,20})\.html/?")
OFFERUP_PHOTO_HOST = "ou-thumbor-images.s3.amazonaws.com"
DNS_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
DNS_HOSTNAME = re.compile(rf"(?:{DNS_LABEL}\.)+[a-z](?:[a-z0-9-]{{0,61}}[a-z0-9])?")


def offerup_host(host):
    return bool(host and re.fullmatch(rf"(?:{DNS_LABEL}\.)*offerup\.com", host))


def craigslist_host(host):
    return bool(host and re.fullmatch(rf"(?:{DNS_LABEL}\.)?craigslist\.org", host))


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
