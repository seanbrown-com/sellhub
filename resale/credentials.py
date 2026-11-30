import base64
import hashlib
import json
import secrets
from datetime import timedelta
from types import SimpleNamespace
from urllib.parse import urlencode

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from .models import Channel, Connection
from .providers.base import ProviderError, request
from .providers.ebay import Ebay, api_host
from .providers.etsy import BASE as ETSY_BASE, Etsy, app_header
from .providers.reverb import Reverb

EBAY_SCOPE = "https://api.ebay.com/oauth/api_scope"
EBAY_SCOPES = [EBAY_SCOPE + suffix for suffix in ("", "/sell.inventory", "/sell.account.readonly",
                                                 "/commerce.identity.readonly")]
ETSY_SCOPES = ["listings_r", "listings_w", "shops_r"]


def encryption():
    try:
        return MultiFernet([Fernet(key.encode()) for key in settings.MARKETPLACE_KEYS])
    except ValueError:
        raise ProviderError("Marketplace credential encryption is not configured.") from None


def oauth_ready(channel):
    if channel == Channel.EBAY:
        return all((settings.EBAY_CLIENT_ID, settings.EBAY_CLIENT_SECRET, settings.EBAY_RUNAME))
    return channel == Channel.ETSY and all((settings.ETSY_CLIENT_ID, settings.ETSY_CLIENT_SECRET,
                                           settings.PUBLIC_BASE_URL))


def oauth_config(channel, environment):
    if not oauth_ready(channel):
        raise ProviderError("Configure application credentials before connecting.")
    if channel == Channel.EBAY:
        host = "https://auth.sandbox.ebay.com" if environment == "sandbox" else "https://auth.ebay.com"
        return (host + "/oauth2/authorize", settings.EBAY_RUNAME, settings.EBAY_CLIENT_ID, EBAY_SCOPES)
    return ("https://www.etsy.com/oauth/connect",
            settings.PUBLIC_BASE_URL + reverse("oauth_callback", args=[channel]), settings.ETSY_CLIENT_ID, ETSY_SCOPES)


def authorize(request_object, channel):
    environment = settings.EBAY_ENV if channel == Channel.EBAY else "production"
    target, callback, key, scopes = oauth_config(channel, environment)
    encryption()
    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(64)
    request_object.session["oauth_" + channel] = {
        "state": state, "verifier": verifier, "owner": str(request_object.user.pk),
        "environment": environment, "time": timezone.now().timestamp(),
    }
    params = {"response_type": "code", "client_id": key, "redirect_uri": callback,
              "state": state, "scope": " ".join(scopes)}
    if channel == Channel.ETSY:
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        params.update(code_challenge=challenge, code_challenge_method="S256")
    return target + "?" + urlencode(params)


def token_request(channel, environment, data):
    if channel == Channel.EBAY:
        return request("POST", api_host(environment) + "/identity/v1/oauth2/token",
                       auth=(settings.EBAY_CLIENT_ID, settings.EBAY_CLIENT_SECRET), data=data)
    return request("POST", "https://api.etsy.com/v3/public/oauth/token",
                   data={**data, "client_id": settings.ETSY_CLIENT_ID})


def store_tokens(connection, token_data, *, previous=None):
    access = token_data.get("access_token")
    refresh = token_data.get("refresh_token") or (previous or {}).get("refresh")
    if not isinstance(access, str) or not access:
        raise ProviderError("The marketplace did not return a valid token.")
    connection.encrypted_credentials = encryption().encrypt(json.dumps({"access": access, "refresh": refresh}).encode()).decode()
    if "expires_in" in token_data:
        try:
            connection.expires_at = timezone.now() + timedelta(seconds=int(token_data["expires_in"]))
        except (OverflowError, ValueError, TypeError):
            raise ProviderError("The marketplace returned an invalid token expiry.") from None
    else:
        connection.expires_at = None


@transaction.atomic
def connect(owner, channel, environment, account, token_data, scopes, defaults=None):
    get_user_model().objects.select_for_update().get(pk=owner.pk)
    Connection.objects.filter(owner=owner, channel=channel, enabled=True).exclude(
        account=account, environment=environment).update(enabled=False)
    connection, _ = Connection.objects.get_or_create(owner=owner, channel=channel, environment=environment,
                                                      account=account, defaults={"enabled": False})
    store_tokens(connection, token_data)
    connection.scopes = token_data.get("scope") or " ".join(scopes)
    connection.enabled = True
    if defaults:
        connection.defaults = {**connection.defaults, **defaults}
    connection.save()
    return connection


def complete(request_object, channel):
    pending = request_object.session.pop("oauth_" + channel, {})
    state = request_object.GET.get("state", "")
    code = request_object.GET.get("code", "")
    if (not pending or not state or not state.isascii() or not secrets.compare_digest(pending["state"], state)
            or not 0 <= timezone.now().timestamp() - pending["time"] <= 600
            or pending["owner"] != str(request_object.user.pk) or not code):
        raise ProviderError("The OAuth session expired, was declined, or does not match.")
    environment = pending["environment"]
    _, callback, _, scopes = oauth_config(channel, environment)
    data = {"grant_type": "authorization_code", "code": code, "redirect_uri": callback}
    if channel == Channel.ETSY:
        data["code_verifier"] = pending["verifier"]
    tokens = token_request(channel, environment, data)
    access = tokens.get("access_token")
    if not isinstance(access, str) or not access:
        raise ProviderError("Marketplace authorization returned no access token.")
    if channel == Channel.EBAY:
        identity_host = "https://apiz.sandbox.ebay.com" if environment == "sandbox" else "https://apiz.ebay.com"
        identity = request("GET", identity_host + "/commerce/identity/v1/user/",
                           headers={"Authorization": f"Bearer {access}"})
        account = identity.get("userId")
    else:
        identity = request("GET", ETSY_BASE + "/users/me",
                           headers={**app_header(), "Authorization": f"Bearer {access}"})
        account = identity.get("shop_id")
        if account:
            shop = Etsy(SimpleNamespace(account=account), access).shop()
            if str(shop.get("user_id")) != str(identity.get("user_id")) or not identity.get("user_id"):
                raise ProviderError("The Etsy shop does not belong to this account.")
    if not account or len(str(account)) > 160:
        raise ProviderError("The marketplace seller account could not be verified.")
    return connect(request_object.user, channel, environment, str(account), tokens, scopes)


def connect_reverb(owner, token, shop_id, shop_slug):
    encryption()
    probe = SimpleNamespace(account=shop_id, defaults={"shop_slug": shop_slug}, environment=settings.REVERB_ENV)
    client = Reverb(probe, token)
    client.verify_shop()
    client.api("GET", "my/listings", params={"state": "all", "per_page": 1})
    return connect(owner, Channel.REVERB, settings.REVERB_ENV, shop_id, {"access_token": token},
                   ["public", "read_listings", "write_listings"], {"shop_slug": shop_slug})


@transaction.atomic
def access_token(connection):
    connection = Connection.objects.select_for_update().get(pk=connection.pk)
    if not connection.enabled or not connection.encrypted_credentials:
        raise ProviderError("Reconnect the original seller account to check or change this listing.")
    try:
        credentials = json.loads(encryption().decrypt(connection.encrypted_credentials.encode()))
    except (InvalidToken, ValueError, TypeError):
        raise ProviderError("The encrypted credentials could not be read. Reconnect the account.") from None
    if connection.expires_at and connection.expires_at <= timezone.now() + timedelta(seconds=75):
        if not credentials.get("refresh"):
            raise ProviderError("The marketplace token expired. Reconnect the account.")
        tokens = token_request(connection.channel, connection.environment,
                               {"grant_type": "refresh_token", "refresh_token": credentials["refresh"]})
        store_tokens(connection, tokens, previous=credentials)
        connection.save(update_fields=["encrypted_credentials", "expires_at"])
        return tokens["access_token"]
    return credentials["access"]
