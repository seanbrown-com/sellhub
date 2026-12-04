from django.conf import settings
from django.utils import timezone

from .models import BrowserWorkflowAccount, Channel
from .providers.base import ProviderError


def has_attestation(account, action):
    latest = account.permission_attestations.filter(action=action).first()
    return bool(latest and latest.granted and (not latest.expires_on or latest.expires_on >= timezone.localdate()))


def capabilities(account):
    if account.revoked_at:
        return "Revoked", frozenset()
    if account.marketplace != BrowserWorkflowAccount.DEMO:
        if account.marketplace == Channel.OFFERUP and has_attestation(account, "publish"):
            return "Publishing permission attested · Pilot pending", frozenset()
        if account.marketplace == Channel.CRAIGSLIST and any(has_attestation(account, action) for action in ("publish", "end")):
            return "Craigslist permission recorded", frozenset()
        if account.marketplace == Channel.FACEBOOK and account.facebook_seller_id and has_attestation(account, "inventory"):
            return "Facebook seller linked", frozenset()
        return "Permission review required", frozenset()
    if not settings.BROWSER_WORKFLOW_DEMO_ENABLED:
        return "Local demo disabled", frozenset()
    return "Demo eligible", frozenset({"connect", "record", "publish", "end"})


def require_capability(account, owner_id, action):
    if account is None or account.owner_id != owner_id or action not in capabilities(account)[1]:
        raise ProviderError("This account is ineligible for the requested browser action.")
