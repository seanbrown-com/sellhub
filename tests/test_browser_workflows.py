import json
from copy import deepcopy

import pytest
from django.core.exceptions import ValidationError
from django.test import Client
from django.urls import reverse

from resale.models import Listing, Operation, WorkflowVersion
from resale.tasks import run_operation
from resale.workflow_schema import BINDINGS, EXAMPLE_WORKFLOW, validate_document, workflow_digest


@pytest.mark.parametrize(("step_index", "field", "value"), [
    (0, "path", "//example.org/create"),
    (1, "action", "evaluate"),
    (1, "bind", "marketplace.password"),
    (2, "id", "title"),
    (-2, "safety_class", "draft_write"),
])
def test_schema_rejects_unsafe_or_invalid_steps(step_index, field, value):
    document = deepcopy(EXAMPLE_WORKFLOW)
    document["steps"][step_index][field] = value
    with pytest.raises(ValidationError):
        validate_document(document)


@pytest.mark.django_db
def test_import_rejects_other_origins_and_creates_immutable_mapping_versions(owner_client):
    document = deepcopy(EXAMPLE_WORKFLOW)
    document["allowed_origins"] = ["https://example.org"]
    url = reverse("import_workflow")
    assert owner_client.post(url, {"name": "Example", "content": json.dumps(document)}).status_code == 400
    assert not WorkflowVersion.objects.exists()
    assert owner_client.post(url, {"name": "Example", "content": json.dumps(EXAMPLE_WORKFLOW)}).status_code == 302
    first = WorkflowVersion.objects.get()
    mapping = {f'mapping-{step["id"]}': step["bind"]
               for step in first.document["steps"] if step["action"] in BINDINGS}
    mapping["mapping-title"] = "listing.description"
    action = reverse("save_workflow_bindings", args=[first.pk])
    assert owner_client.post(action, mapping).status_code == 302
    first.refresh_from_db()
    second = first.definition.versions.first()
    assert first.document == EXAMPLE_WORKFLOW
    assert first.digest == workflow_digest(first.document)
    assert second.revision == 2 and second.document["steps"][1]["bind"] == "listing.description"
    assert second.digest != first.digest


@pytest.mark.django_db
def test_workflow_runs_are_owner_scoped_and_require_local_enablement(owner_client, owner, django_user_model, settings,
                                                                  monkeypatch):
    monkeypatch.setattr("resale.workflow_views.notify_worker", lambda: None)
    settings.BROWSER_WORKFLOW_DEMO_ENABLED = False
    owner_client.post(reverse("import_workflow"), {"name": "Example", "content": json.dumps(EXAMPLE_WORKFLOW)})
    version = WorkflowVersion.objects.get()
    action = reverse("start_workflow_test", args=[version.pk])
    assert Client().get(reverse("workflows")).status_code == 302
    csrf_client = Client(enforce_csrf_checks=True)
    csrf_client.force_login(owner)
    assert csrf_client.post(action, {"fixture": "gpu"}).status_code == 403
    assert owner_client.get(action).status_code == 405
    assert owner_client.post(action, {"fixture": "gpu"}).status_code == 302
    assert not Operation.objects.exists()

    settings.BROWSER_WORKFLOW_DEMO_ENABLED = True
    response = owner_client.post(action, {"fixture": "gpu"})
    assert response.url == owner_client.post(action, {"fixture": "gpu"}).url
    op = Operation.objects.get()
    assert str(op.pk) in response.url and op.workflow_version_id == version.pk
    owner_client.force_login(django_user_model.objects.create_user("different-seller"))
    assert owner_client.get(response.url).status_code == 404
    assert owner_client.post(action, {"fixture": "gpu"}).status_code == 404
    assert owner_client.get(reverse("workflow", args=[version.definition_id])).status_code == 404


@pytest.mark.django_db
@pytest.mark.parametrize("mislabeled_submit", [False, True])
def test_dry_run_fills_demo_in_chromium_and_never_submits(owner_client, settings, monkeypatch, mislabeled_submit):
    pytest.importorskip("playwright.sync_api")
    settings.BROWSER_WORKFLOW_DEMO_ENABLED = True
    monkeypatch.setattr("resale.workflow_views.notify_worker", lambda: None)
    document = deepcopy(EXAMPLE_WORKFLOW)
    if mislabeled_submit:
        document["steps"].insert(-2, {
            "id": "unsafe_preview", "action": "click", "locator": {"strategy": "role", "role": "button", "value": "Publish"},
            "safety_class": "draft_write",
        })
    owner_client.post(reverse("import_workflow"), {"name": "Example", "content": json.dumps(document)})
    version = WorkflowVersion.objects.get()
    response = owner_client.post(reverse("start_workflow_test", args=[version.pk]), {"fixture": "cymbal"})
    op = Operation.objects.get()
    run_operation.apply(args=[str(op.pk)], throw=True)
    op.refresh_from_db()
    page = owner_client.get(response.url, headers={"HX-Request": "true"})
    assert page.status_code == 200
    assert not Listing.objects.exists()
    if mislabeled_submit:
        assert op.state == "failed"
        assert op.payload["result"][-1]["id"] == "unsafe_preview"
        assert b"Only the demo preview control can be clicked" in page.content
    else:
        assert op.state == "verified", op.payload
        assert [step["outcome"] for step in op.payload["result"]] == ["Passed"] * 8 + ["Skipped"] * 2
        assert b"Final submit skipped." in page.content
