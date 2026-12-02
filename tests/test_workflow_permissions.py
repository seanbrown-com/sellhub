from datetime import timedelta

import pytest
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from resale.models import BrowserPermissionAttestation, BrowserWorkflowAccount
from resale.providers.base import ProviderError
from resale.workflow_capabilities import capabilities, require_capability


@pytest.mark.django_db
def test_offerup_attestation_is_owner_scoped_and_stays_pending(owner_client, owner, django_user_model):
    account = BrowserWorkflowAccount.objects.create(owner=owner, marketplace="offerup", label="Local seller")
    save = reverse("save_offerup_permission", args=[account.pk])
    page = reverse("offerup_permission", args=[account.pk])
    assert owner_client.get(page).status_code == 200
    assert owner_client.post(save, {}).status_code == 400
    assert not BrowserPermissionAttestation.objects.exists()

    outsider = Client()
    outsider.force_login(django_user_model.objects.create_user("unrelated-owner"))
    assert outsider.get(page).status_code == 404
    assert outsider.post(save, {"confirm": "on"}).status_code == 404
    csrf_client = Client(enforce_csrf_checks=True)
    csrf_client.force_login(owner)
    assert csrf_client.post(save, {"confirm": "on"}).status_code == 403

    assert owner_client.post(save, {"confirm": "on"}).status_code == 302
    assert owner_client.post(save, {"confirm": "on"}).status_code == 302
    grant = BrowserPermissionAttestation.objects.get()
    assert grant.granted and grant.account == account and grant.recorded_by == owner and grant.action == "publish"
    assert b"Publishing permission attested" in owner_client.get(reverse("browser_accounts")).content
    for action in ("connect", "publish", "end", "inbox"):
        with pytest.raises(ProviderError, match="ineligible"):
            require_capability(account, owner.pk, action)

    assert owner_client.post(save, {"decision": "withdraw"}).status_code == 302
    assert list(account.permission_attestations.values_list("granted", flat=True)) == [False, True]
    assert capabilities(account) == ("Permission review required", frozenset())


@pytest.mark.django_db
def test_offerup_attestation_handles_expiry_and_revocation(owner_client, owner):
    account = BrowserWorkflowAccount.objects.create(owner=owner, marketplace="offerup", label="Expiry test")
    save = reverse("save_offerup_permission", args=[account.pk])
    yesterday = timezone.localdate() - timedelta(days=1)
    assert owner_client.post(save, {"confirm": "on", "expires_on": yesterday.isoformat()}).status_code == 400
    assert owner_client.post(save, {"confirm": "on", "expires_on": timezone.localdate().isoformat()}).status_code == 302
    assert "attested" in capabilities(account)[0]
    BrowserPermissionAttestation.objects.filter(account=account).update(expires_on=yesterday)
    assert capabilities(account) == ("Permission review required", frozenset())
    owner_client.post(reverse("revoke_browser_account", args=[account.pk]))
    assert owner_client.post(save, {"confirm": "on"}).status_code == 404
