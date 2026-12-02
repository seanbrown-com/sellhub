from copy import deepcopy
from types import SimpleNamespace

import pytest

from resale.workflow_demo import demo_values, run_demo
from resale.workflow_schema import EXAMPLE_WORKFLOW, workflow_digest


@pytest.mark.parametrize(("mode", "batch", "locator", "count", "scenario", "error"), [
    ("input", "multiple", {"strategy": "test_id", "value": "photos"}, 1, "slow", ""),
    ("input", "multiple", {"strategy": "test_id", "value": "hidden-photos"}, 12, "ready", ""),
    ("file_chooser", "multiple", {"strategy": "role", "role": "button", "value": "Add photos"}, 2, "ready", ""),
    ("file_chooser", "single", {"strategy": "role", "role": "button", "value": "Add one photo"}, 3, "ready", ""),
    ("input", "multiple", {"strategy": "test_id", "value": "photos"}, 13, "ready", "PHOTO_LIMIT_EXCEEDED"),
    ("input", "multiple", {"strategy": "test_id", "value": "photos"}, 2, "partial", "UPLOAD_PARTIAL"),
    ("input", "multiple", {"strategy": "test_id", "value": "photos"}, 2, "interrupted", "UPLOAD_UNVERIFIED"),
    ("input", "multiple", {"strategy": "test_id", "value": "photos"}, 2, "unverified", "UPLOAD_UNVERIFIED"),
])
def test_photo_workflow_uses_multipart_receipts_and_blocks_failed_uploads(
    settings, mode, batch, locator, count, scenario, error,
):
    pytest.importorskip("playwright.sync_api")
    settings.BROWSER_WORKFLOW_DEMO_ENABLED = True
    document = deepcopy(EXAMPLE_WORKFLOW)
    upload = next(step for step in document["steps"] if step["action"] == "upload_photos")
    upload.update(mode=mode, batch=batch, locator=locator)
    if scenario == "unverified":
        upload["completion"]["timeout_ms"] = 700
    values = demo_values("cymbal")
    sample = values["listing.photo_files"][0]
    values["listing.photo_files"] = [{**sample, "name": f"fixture-{i}.png"} for i in range(count)]
    version = SimpleNamespace(document=document, digest=workflow_digest(document))
    passed, steps = run_demo(version, values=values, upload_scenario=scenario)
    result = next(step for step in steps if step["id"] == "photos")
    assert passed == (not error), steps
    if error:
        assert result["upload"]["code"] == error
        assert all(step["id"] != "publish" for step in steps)
    else:
        assert result["upload"]["verified"] == count
        assert (steps[-2]["id"], steps[-2]["outcome"]) == ("publish", "Skipped")
        if scenario == "slow":
            assert result["upload"]["elapsed_ms"] >= 450


@pytest.mark.django_db
def test_upload_editor_creates_a_version_and_rejects_unsafe_configuration(owner_client, owner):
    from django.urls import reverse

    from resale.models import WorkflowDefinition, WorkflowVersion
    from resale.workflow_views import UploadStepForm

    definition = WorkflowDefinition.objects.create(owner=owner, name="Upload configuration")
    version = WorkflowVersion.objects.create(definition=definition, revision=1, document=EXAMPLE_WORKFLOW,
                                             digest=workflow_digest(EXAMPLE_WORKFLOW))
    step = next(step for step in EXAMPLE_WORKFLOW["steps"] if step["action"] == "upload_photos")
    values = UploadStepForm.values_for(step)
    url = reverse("save_workflow_upload", args=[version.pk])
    owner_client.post(url, {**values, "max_count": 13})
    assert definition.versions.count() == 1
    owner_client.post(url, {**values, "max_width": 1200, "mode": "file_chooser",
                            "strategy": "role", "value": "Add photos"})
    updated = definition.versions.first()
    assert updated.revision == 2
    upload = next(step for step in updated.document["steps"] if step["action"] == "upload_photos")
    assert upload["locator"] == {"strategy": "role", "role": "button", "value": "Add photos"}
    assert upload["constraints"]["max_width"] == 1200
    assert WorkflowVersion.objects.get(pk=version.pk).document == EXAMPLE_WORKFLOW
