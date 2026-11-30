from dataclasses import dataclass, field

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.views.decorators.debug import sensitive_variables

from .models import Channel, MarketplaceEnvironment, MarketplaceOAuthConfig
from .providers.base import ProviderError


@dataclass(frozen=True)
class OAuthApp:
    client_id: str
    client_secret: str = field(repr=False)
    runame: str = ""


def encryption():
    try:
        return MultiFernet([Fernet(key.encode()) for key in settings.MARKETPLACE_KEYS])
    except ValueError:
        raise ProviderError("Marketplace credential encryption is not configured.") from None


def configuration_for(owner_id, channel, environment):
    return MarketplaceOAuthConfig.objects.filter(owner_id=owner_id, channel=channel, environment=environment).first() or (
        MarketplaceOAuthConfig(owner_id=owner_id, channel=channel, environment=environment)
    )


@sensitive_variables("secret")
def application_credentials(owner_id, channel, environment, *, expected_client_id=""):
    config = configuration_for(owner_id, channel, environment)
    if not config.client_id or not config.encrypted_client_secret:
        raise ProviderError(f"Save the {Channel(channel).label} app credentials in Settings.")
    if expected_client_id and config.client_id != expected_client_id:
        raise ProviderError("The marketplace app ID changed. Reconnect the seller account in Settings.")
    try:
        secret = encryption().decrypt(config.encrypted_client_secret.encode()).decode()
    except InvalidToken:
        raise ProviderError("The saved marketplace secret could not be read. Replace it in Settings.") from None
    return OAuthApp(config.client_id, secret, config.runame)


def application_for_connection(connection):
    return application_credentials(connection.owner_id, connection.channel, connection.environment,
                                   expected_client_id=connection.oauth_client_id)


def has_matching_application(connection):
    if connection.channel not in {Channel.EBAY, Channel.ETSY}:
        return True
    config = configuration_for(connection.owner_id, connection.channel, connection.environment)
    return bool(config.client_id and config.encrypted_client_secret
                and connection.oauth_client_id in {"", config.client_id})


@transaction.atomic
def select_environment(owner_id, channel, environment):
    get_user_model().objects.select_for_update().get(pk=owner_id)
    MarketplaceEnvironment.objects.update_or_create(owner_id=owner_id, channel=channel,
                                                     defaults={"environment": environment})


@transaction.atomic
@sensitive_variables("client_secret")
def save_application(owner_id, channel, environment, *, client_id, client_secret, runame=""):
    get_user_model().objects.select_for_update().get(pk=owner_id)
    config = configuration_for(owner_id, channel, environment)
    if client_secret:
        config.encrypted_client_secret = encryption().encrypt(client_secret.encode()).decode()
    elif not config.encrypted_client_secret or config.client_id != client_id:
        raise ProviderError("Enter the secret for this app ID.")
    config.client_id = client_id
    config.runame = runame
    config.save()
