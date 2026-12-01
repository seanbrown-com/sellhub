from base64 import urlsafe_b64encode

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core import signing
from django.db import transaction
from django.utils.crypto import salted_hmac
from django.views.decorators.debug import sensitive_variables

from .models import OpenAIConfig
from .providers.base import ProviderError, request


VERIFICATION_AGE = 15 * 60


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


@sensitive_variables("api_key")
def verification_salt(owner_id, api_key):
    return salted_hmac(f"sellhub.openai.verify.v1.{owner_id}", api_key, algorithm="sha256").hexdigest()


@sensitive_variables("api_key")
def verify_key(owner, api_key):
    if not api_key:
        config = configuration_for(owner)
        if not has_api_key(config):
            raise ProviderError("Enter an OpenAI API key first.", status=400)
        api_key = api_key_for(config)
    try:
        data = request("GET", "https://api.openai.com/v1/models", headers={"Authorization": f"Bearer {api_key}"})
    except ProviderError as error:
        if error.status == 401:
            raise ProviderError("OpenAI rejected this API key.", status=400) from None
        if error.status == 403:
            raise ProviderError("This API key needs permission to list OpenAI models.", status=400) from None
        raise ProviderError("OpenAI model verification is unavailable. Try again shortly.", status=502) from None

    rows = data.get("data")
    if not isinstance(rows, list):
        raise ProviderError("OpenAI returned an unreadable model list. Try again shortly.", status=502)
    models = sorted({
        row["id"] for row in rows if isinstance(row, dict)
        and isinstance(row.get("id"), str) and row["id"]
    })
    if not models:
        raise ProviderError("OpenAI returned no selectable models for this API key.", status=400)
    verification = signing.dumps(models, salt=verification_salt(owner.pk, api_key), compress=True)
    return models, verification


@transaction.atomic
@sensitive_variables("api_key", "verified_key")
def save_configuration(owner, *, model=None, daily_limit=None, api_key="", verification="", remove_key=False):
    # Serialize preference changes and analysis-limit checks for this owner.
    get_user_model().objects.select_for_update().get(pk=owner.pk)
    config = configuration_for(owner)
    if remove_key:
        config.encrypted_api_key = ""
    else:
        verified_key = api_key or api_key_for(config)
        try:
            models = signing.loads(
                verification, salt=verification_salt(owner.pk, verified_key), max_age=VERIFICATION_AGE,
            )
        except signing.BadSignature:
            raise ProviderError("Verify the current API key again before saving.") from None
        if model not in models:
            raise ProviderError("Select a model returned when you verified this API key.")
        config.model = model
        config.daily_limit = daily_limit
        if api_key or using_environment_key(config):
            config.encrypted_api_key = cipher(config.owner_id).encrypt(verified_key.encode()).decode()
    config.save()
