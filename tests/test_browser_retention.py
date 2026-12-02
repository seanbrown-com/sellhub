from datetime import timedelta

import pytest
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from resale.models import BrowserWorkflowAccount, BrowserWorkflowSession, Operation, WorkflowRecording
from resale.tasks import cleanup_browser_data


@pytest.mark.django_db
def test_periodic_cleanup_preserves_active_sessions_and_recorded_steps(owner):
    now = timezone.now()
    expired = BrowserWorkflowAccount.objects.create(owner=owner, marketplace="demo_market", label="Expired")
    active = BrowserWorkflowAccount.objects.create(owner=owner, marketplace="demo_market", label="Active")
    for account, expiry in ((expired, now - timedelta(seconds=1)), (active, now + timedelta(hours=1))):
        BrowserWorkflowSession.objects.create(account=account, encrypted_state="opaque-fixture", verified_at=now, expires_at=expiry)
    frame = {"result": {"preview": "fixture-png"}}
    old_signin = Operation.objects.create(owner=owner, kind="demo_open", key="old-signin", browser_account=active,
                                         state="verified", payload=frame)
    fresh_signin = Operation.objects.create(owner=owner, kind="demo_open", key="fresh-signin", browser_account=active,
                                           state="verified", payload=frame)
    recording = WorkflowRecording.objects.create(account=active, fixture="gpu", events=["price"])
    old_recording = Operation.objects.create(owner=owner, kind="demo_record", key="old-record", browser_account=active,
                                            recording=recording, state="verified", payload=frame)
    Operation.objects.filter(pk=old_signin.pk).update(created_at=now - timedelta(minutes=6))
    WorkflowRecording.objects.filter(pk=recording.pk).update(created_at=now - timedelta(minutes=21))
    cleanup_browser_data.apply(throw=True)
    cleanup_browser_data.apply(throw=True)
    assert list(BrowserWorkflowSession.objects.values_list("account_id", flat=True)) == [active.pk]
    for op in (old_signin, old_recording):
        op.refresh_from_db()
        assert not op.payload
    fresh_signin.refresh_from_db()
    recording.refresh_from_db()
    assert fresh_signin.payload == frame and recording.events == ["price"]


@pytest.mark.django_db
def test_discard_preview_blocks_confirming_the_discarded_signin(owner_client, owner, settings, django_user_model):
    settings.BROWSER_WORKFLOW_DEMO_ENABLED = True
    account = BrowserWorkflowAccount.objects.create(owner=owner, marketplace="demo_market", label="Demo")
    view = Operation.objects.create(owner=owner, kind="demo_open", key="discard", browser_account=account,
                                    state="verified", payload={"result": {"preview": "fixture-png"}})
    discard = reverse("discard_demo_preview", args=[view.pk])
    other = Client()
    other.force_login(django_user_model.objects.create_user("unrelated-viewer"))
    assert other.post(discard).status_code == 404
    assert owner_client.get(discard).status_code == 405
    assert owner_client.post(discard).status_code == 302
    assert owner_client.get(reverse("demo_browser_preview", args=[view.pk])).status_code == 404
    assert owner_client.post(reverse("approve_demo_browser", args=[view.pk])).status_code == 404
