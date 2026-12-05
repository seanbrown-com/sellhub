import json
from base64 import urlsafe_b64encode
from datetime import timedelta
from http.cookies import CookieError, SimpleCookie

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from django.conf import settings
from django.core import signing
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.crypto import salted_hmac
from django.views.decorators.debug import sensitive_variables

from .models import BrowserWorkflowAccount, BrowserWorkflowSession, Operation, OperationKind, OperationState
from .providers.base import ProviderError
from .workflow_capabilities import require_capability


DEMO_COOKIE = "sellhub_demo_seller"
SESSION_AGE = timedelta(hours=2)
STATUS_CHECK_SESSION_AGE = timedelta(days=45)
VIEW_AGE = timedelta(minutes=5)
RECORDING_AGE = timedelta(minutes=20)
SIGNING_SALT = "sellhub.demo.browser.identity.v1"


def view_expires_at(op):
    return op.created_at + VIEW_AGE


def account_scope(account):
    return f"{account.owner_id}:{account.pk}"


def session_cipher(account):
    if settings.SECRET_KEY == settings.INSECURE_LOCAL_SECRET_KEY:
        raise ProviderError("Start Sell Hub with ./dev to use a private encryption key.")
    return MultiFernet([
        Fernet(urlsafe_b64encode(salted_hmac(
            "sellhub.browser.state.v1", account_scope(account), secret=secret, algorithm="sha256",
        ).digest()))
        for secret in (settings.SECRET_KEY, *settings.SECRET_KEY_FALLBACKS)
    ])


def demo_cookie(account):
    value = signing.dumps(account_scope(account), salt=SIGNING_SALT)
    return f"{DEMO_COOKIE}={value}; Path=/; Secure; HttpOnly; SameSite=Strict; Max-Age={int(SESSION_AGE.total_seconds())}"


@sensitive_variables("cookie_header", "cookies")
def demo_identity_matches(cookie_header, account):
    try:
        cookies = SimpleCookie(cookie_header or "")
        token = cookies.get(DEMO_COOKIE)
        return bool(token and signing.loads(token.value, salt=SIGNING_SALT,
                                            max_age=SESSION_AGE) == account_scope(account))
    except (CookieError, signing.BadSignature):
        return False


@sensitive_variables("state")
def save_session(account, state, *, remote_identity="", keep_for_status_checks=False):
    now = timezone.now()
    BrowserWorkflowSession.objects.update_or_create(account=account, defaults={
        "encrypted_state": session_cipher(account).encrypt(json.dumps(state).encode()).decode(),
        "remote_identity": remote_identity,
        "verified_at": now, "expires_at": now + SESSION_AGE,
        "status_checks_until": now + STATUS_CHECK_SESSION_AGE if keep_for_status_checks else None,
    })


@sensitive_variables("state")
def storage_for(account, owner_id, action):
    require_capability(account, owner_id, action)
    session = BrowserWorkflowSession.objects.filter(account=account, expires_at__gt=timezone.now()).first()
    if not session:
        raise ProviderError("Connect the demo browser session again before running this action.")
    return decrypt_session(account, session)


@sensitive_variables("session")
def decrypt_session(account, session):
    try:
        return json.loads(session_cipher(account).decrypt(session.encrypted_state.encode()))
    except (InvalidToken, ValueError):
        raise ProviderError("The saved browser session could not be read. Connect it again.") from None


@transaction.atomic
def revoke_account(account):
    account = BrowserWorkflowAccount.objects.select_for_update().get(pk=account.pk)
    if account.revoked_at is None:
        account.revoked_at = timezone.now()
        account.save(update_fields=["revoked_at"])
    BrowserWorkflowSession.objects.filter(account=account).delete()
    Operation.objects.filter(browser_account=account, kind__in=[OperationKind.DEMO_OPEN, OperationKind.DEMO_RECORD]).update(payload={})


def purge_expired_browser_data():
    now = timezone.now()
    BrowserWorkflowSession.objects.filter(expires_at__lte=now).filter(
        Q(status_checks_until__isnull=True) | Q(status_checks_until__lte=now),
    ).delete()
    previews = Operation.objects.filter(state=OperationState.VERIFIED, payload__result__preview__isnull=False)
    previews.filter(kind=OperationKind.DEMO_OPEN, created_at__lte=now - VIEW_AGE).update(payload={})
    previews.filter(kind=OperationKind.DEMO_RECORD, recording__created_at__lte=now - RECORDING_AGE).update(payload={})
