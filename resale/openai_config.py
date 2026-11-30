from base64 import urlsafe_b64encode

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils.crypto import salted_hmac
from django.views.decorators.debug import sensitive_variables

from .models import OpenAIConfig
from .providers.base import ProviderError


def configuration_for(owner):
    return OpenAIConfig.objects.filter(owner=owner).first() or OpenAIConfig(
        owner=owner, model=settings.OPENAI_MODEL, daily_limit=settings.AI_DAILY_ANALYSES,
    )


def using_environment_key(config):
    return config.pk is None and bool(settings.OPENAI_API_KEY)


def has_api_key(config):
    return bool(config.encrypted_api_key) or using_environment_key(config)


def cipher(owner_id):
    if settings.SECRET_KEY == settings.INSECURE_LOCAL_SECRET_KEY:
        raise ProviderError("Start the app with ./dev or configure a private Django secret before saving an API key.")
    secrets = [settings.SECRET_KEY, *settings.SECRET_KEY_FALLBACKS]
    return MultiFernet([
        Fernet(urlsafe_b64encode(salted_hmac(
            "sellhub.openai.credentials.v1", str(owner_id), secret=secret, algorithm="sha256",
        ).digest()))
        for secret in secrets
    ])


def api_key_for(config):
    if using_environment_key(config):
        return settings.OPENAI_API_KEY
    if not config.encrypted_api_key:
        raise ProviderError("Add an OpenAI API key in Settings to analyze photos.")
    try:
        return cipher(config.owner_id).decrypt(config.encrypted_api_key.encode()).decode()
    except InvalidToken:
        raise ProviderError("The saved OpenAI key could not be read. Replace it in Settings.") from None


@transaction.atomic
@sensitive_variables("api_key")
def save_configuration(owner, *, model=None, daily_limit=None, api_key="", remove_key=False):
    # Serialize preference changes and analysis-limit checks for this owner.
    get_user_model().objects.select_for_update().get(pk=owner.pk)
    config = configuration_for(owner)
    if remove_key:
        config.encrypted_api_key = ""
    else:
        config.model = model
        config.daily_limit = daily_limit
        if not api_key and using_environment_key(config):
            api_key = settings.OPENAI_API_KEY
        if api_key:
            config.encrypted_api_key = cipher(config.owner_id).encrypt(api_key.encode()).decode()
    config.save()
