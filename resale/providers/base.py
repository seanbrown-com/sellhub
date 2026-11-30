import re
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx

from resale.models import ListingState


@dataclass(frozen=True)
class Observation:
    remote_id: str = ""
    state: str = ListingState.UNKNOWN
    url: str = ""


class ProviderError(Exception):
    def __init__(self, message, *, retryable=False, status=None, codes=()):
        super().__init__(message)
        self.retryable = retryable
        self.status = status
        self.codes = codes


def request(method, url, *, raw=False, read_timeout=12, **kwargs):
    try:
        response = httpx.request(method, url, follow_redirects=False, timeout=httpx.Timeout(read_timeout, connect=5), **kwargs)
    except httpx.RequestError:
        raise ProviderError("Marketplace request timed out or could not connect.", retryable=True) from None
    status = response.status_code
    if not 200 <= status < 300:
        codes = ()
        try:
            errors = response.json().get("errors", [])
            codes = tuple(str(row.get("errorId")) for row in errors if isinstance(row, dict))
        except (ValueError, AttributeError, TypeError):
            pass
        raise ProviderError(f"Marketplace returned HTTP {status}.", status=status, codes=codes,
                            retryable=status in {408, 429} or status >= 500)
    if raw:
        return response
    if not response.content:
        return {}
    try:
        data = response.json()
    except ValueError:
        raise ProviderError("Marketplace response could not be read.", retryable=True) from None
    if not isinstance(data, dict):
        raise ProviderError("Marketplace response had an unexpected format.", retryable=True)
    return data


def strict_id(value):
    value = str(value or "")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,150}", value):
        raise ProviderError("Marketplace did not return a valid identifier.", retryable=True)
    return value


def public_link(url, hosts):
    if not isinstance(url, str) or len(url) > 800:
        return ""
    try:
        parsed = urlsplit(url)
        if parsed.scheme == "https" and parsed.netloc.lower() in hosts:
            return url
    except ValueError:
        pass
    return ""
