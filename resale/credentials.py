import base64
import hashlib
import json
import secrets
from datetime import timedelta
from types import SimpleNamespace
from urllib.parse import urlencode, urlsplit

from cryptography.fernet import InvalidToken
from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from .channels import publish_environment
from .marketplace_config import application_credentials, application_for_connection, encryption
from .models import Channel, Connection
from .providers.base import ProviderError, request
from .providers.ebay import Ebay, api_host
from .providers.etsy import BASE as ETSY_BASE, Etsy, app_header
from .providers.reverb import Reverb

EBAY_SCOPE = "https://api.ebay.com/oauth/api_scope"
EBAY_SCOPES = [EBAY_SCOPE + suffix for suffix in ("", "/sell.inventory", "/sell.account.readonly",
                                                 "/commerce.identity.readonly")]
ETSY_SCOPES = ["listings_r", "listings_w", "shops_r"]


def oauth_callback_url(channel):
    try:
        origin = urlsplit(settings.PUBLIC_BASE_URL)
    except ValueError:
        return ""
    if origin.scheme == "https" and origin.hostname and not (origin.path or origin.query or origin.fragment):
        return settings.PUBLIC_BASE_URL + reverse("oauth_callback", args=[channel])
    return ""


def oauth_config(channel, environment, app):
    if channel == Channel.EBAY:
        if not app.runame:
            raise ProviderError("Save the eBay RuName in Settings before connecting.")
        host = "https://auth.sandbox.ebay.com" if environment == "sandbox" else "https://auth.ebay.com"
        return host + "/oauth2/authorize", app.runame, EBAY_SCOPES
    callback = oauth_callback_url(channel)
    if not callback:
        raise ProviderError("Set the site's HTTPS address before connecting Etsy.")
    return "https://www.etsy.com/oauth/connect", callback, ETSY_SCOPES


def authorize(request_object, channel):
    owner_id = request_object.user.pk
    environment = publish_environment(channel, owner_id)
    app = application_credentials(owner_id, channel, environment)
    target, callback, scopes = oauth_config(channel, environment, app)
    encryption()
    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(64)
    request_object.session["oauth_" + channel] = {
        "state": state, "verifier": verifier, "owner": str(owner_id), "environment": environment,
        "client_id": app.client_id, "callback": callback, "time": timezone.now().timestamp(),
    }
    params = {"response_type": "code", "client_id": app.client_id, "redirect_uri": callback,
              "state": state, "scope": " ".join(scopes)}
    if channel == Channel.ETSY:
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        params.update(code_challenge=challenge, code_challenge_method="S256")
    return target + "?" + urlencode(params)


def token_request(channel, environment, app, data):
    if channel == Channel.EBAY:
        return request("POST", api_host(environment) + "/identity/v1/oauth2/token",
                       auth=(app.client_id, app.client_secret), data=data)
    return request("POST", "https://api.etsy.com/v3/public/oauth/token",
                   data={**data, "client_id": app.client_id})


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
def connect(owner, channel, environment, account, token_data, scopes, defaults=None, *, oauth_client_id=""):
    get_user_model().objects.select_for_update().get(pk=owner.pk)
    if (oauth_client_id or channel == Channel.REVERB) and environment != publish_environment(channel, owner.pk):
        raise ProviderError("The marketplace environment changed. Start the connection again in Settings.")
    if oauth_client_id:
        application_credentials(owner.pk, channel, environment, expected_client_id=oauth_client_id)
    Connection.objects.filter(owner=owner, channel=channel, enabled=True).exclude(
        account=account, environment=environment).update(enabled=False)
    connection, _ = Connection.objects.get_or_create(owner=owner, channel=channel, environment=environment,
                                                      account=account, defaults={"enabled": False})
    store_tokens(connection, token_data)
    connection.scopes = token_data.get("scope") or " ".join(scopes)
    connection.enabled = True
    connection.oauth_client_id = oauth_client_id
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
    if environment != publish_environment(channel, request_object.user.pk):
        raise ProviderError("The marketplace environment changed. Start the connection again in Settings.")
    app = application_credentials(request_object.user.pk, channel, environment)
    _, callback, scopes = oauth_config(channel, environment, app)
    if pending.get("client_id") != app.client_id or pending.get("callback") != callback:
        raise ProviderError("The marketplace app settings changed. Start the connection again in Settings.")
    data = {"grant_type": "authorization_code", "code": code, "redirect_uri": callback}
    if channel == Channel.ETSY:
        data["code_verifier"] = pending["verifier"]
    tokens = token_request(channel, environment, app, data)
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
                           headers={**app_header(app), "Authorization": f"Bearer {access}"})
        account = identity.get("shop_id")
        if account:
            shop = Etsy(SimpleNamespace(account=account), access, application=app).shop()
            if str(shop.get("user_id")) != str(identity.get("user_id")) or not identity.get("user_id"):
                raise ProviderError("The Etsy shop does not belong to this account.")
    if not account or len(str(account)) > 160:
        raise ProviderError("The marketplace seller account could not be verified.")
    return connect(request_object.user, channel, environment, str(account), tokens, scopes, oauth_client_id=app.client_id)


def connect_reverb(owner, token, shop_id, shop_slug):
    encryption()
    environment = publish_environment(Channel.REVERB, owner.pk)
    probe = SimpleNamespace(account=shop_id, defaults={"shop_slug": shop_slug}, environment=environment)
    client = Reverb(probe, token)
    client.verify_shop()
    client.api("GET", "my/listings", params={"state": "all", "per_page": 1})
    return connect(owner, Channel.REVERB, environment, shop_id, {"access_token": token},
                   ["public", "read_profile", "read_listings", "write_listings"], {"shop_slug": shop_slug})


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
        tokens = token_request(connection.channel, connection.environment, application_for_connection(connection),
                               {"grant_type": "refresh_token", "refresh_token": credentials["refresh"]})
        store_tokens(connection, tokens, previous=credentials)
        connection.save(update_fields=["encrypted_credentials", "expires_at"])
        return tokens["access_token"]
    return credentials["access"]
