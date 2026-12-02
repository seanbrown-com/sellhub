import json
from copy import deepcopy

import pytest
from django.core.exceptions import ValidationError
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from resale.models import (
    BrowserWorkflowAccount, BrowserWorkflowSession, DemoMarketplaceListing, Listing, Operation,
    WorkflowActivation, WorkflowRecording, WorkflowVersion,
)
from resale.providers.base import ProviderError
from resale.workflow_demo import mapped_values, offline_browser
from resale.tasks import run_operation
from resale.workflow_schema import BINDINGS, EXAMPLE_WORKFLOW, validate_document, workflow_digest
from resale.workflow_sessions import save_session, storage_for
from tests.test_workflow import priced, reviewed


@pytest.fixture(autouse=True)
def private_workflow_key(settings):
    settings.SECRET_KEY = "fixture-private-workflow-key-7d021d153ec948cca3c9df2f0cf42d95"


def test_isolated_browser_requires_worker_endpoint(settings):
    settings.BROWSER_WORKFLOW_DEMO_ENABLED = True
    settings.BROWSER_WORKFLOW_ISOLATED = True
    settings.BROWSER_WORKFLOW_WORKER_URL = ""
    with pytest.raises(ProviderError, match="isolated browser worker is unavailable"):
        with offline_browser(lambda route: False):
            pytest.fail("Started a local browser with the isolated worker enabled")


@pytest.mark.parametrize(("step_index", "field", "value"), [
    (0, "path", "//example.org/create"),
    (1, "action", "evaluate"),
    (1, "bind", "marketplace.password"),
    (2, "id", "title"),
    (1, "transform", "usd"),
    (1, "category", ["gear"]),
    (-2, "category", "gear"),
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
    mapping["mapping-transform-title"] = "trim"
    mapping["mapping-category-title"] = "gear"
    action = reverse("save_workflow_bindings", args=[first.pk])
    assert owner_client.post(action, mapping).status_code == 302
    first.refresh_from_db()
    second = first.definition.versions.first()
    assert first.document == EXAMPLE_WORKFLOW
    assert first.digest == workflow_digest(first.document)
    assert second.revision == 2 and second.document["steps"][1]["bind"] == "listing.description"
    assert second.digest != first.digest
    assert second.document["steps"][1]["category"] == "gear"
    bound = {"listing.category_code": "gear", "listing.title": "Padded  title",
             "listing.description": "  Description\n", "listing.price_usd": "90"}
    assert mapped_values(second.document, bound)["listing.description"] == "Description"
    assert mapped_values(second.document, {**bound, "listing.category_code": "clothing"})[
        "listing.description"
    ] == bound["listing.description"]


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


def finished_demo_test(client):
    client.post(reverse("import_workflow"), {"name": "Example", "content": json.dumps(EXAMPLE_WORKFLOW)})
    version = WorkflowVersion.objects.get()
    client.post(reverse("start_workflow_test", args=[version.pk]), {"fixture": "gpu"})
    test = Operation.objects.get(kind="workflow_test")
    run_operation.apply(args=[str(test.pk)], throw=True)
    test.refresh_from_db()
    assert test.state == "verified", test.payload
    return test


def connect_demo_account(client, account):
    client.post(reverse("open_demo_browser", args=[account.pk]))
    view = Operation.objects.get(kind="demo_open")
    run_operation.apply(args=[str(view.pk)], throw=True)
    view.refresh_from_db()
    assert view.state == "verified", view.message
    preview_url = reverse("demo_browser_preview", args=[view.pk])
    page = client.get(reverse("demo_browser", args=[view.pk]))
    assert b'class="browser-preview-control"' in page.content
    control = view.payload["result"]["control"]
    assert 0 < control["left"] + control["width"] <= 100
    assert 0 < control["top"] + control["height"] <= 100
    preview = client.get(preview_url)
    assert preview.headers["Content-Type"] == "image/png"
    assert "no-store" in preview.headers["Cache-Control"]
    assert preview.content.startswith(b"\x89PNG")
    approval_path = reverse("approve_demo_browser", args=[view.pk])
    first = client.post(approval_path)
    assert client.post(approval_path).url == first.url
    login = Operation.objects.get(kind="demo_login")
    run_operation.apply(args=[str(login.pk)], throw=True)
    login.refresh_from_db()
    assert login.state == "verified", login.message
    assert client.get(preview_url).status_code == 404
    return BrowserWorkflowSession.objects.get(account=account)


@pytest.mark.django_db
def test_verified_demo_publication_and_ending(owner_client, owner, django_user_model, settings, monkeypatch):
    pytest.importorskip("playwright.sync_api")
    settings.BROWSER_WORKFLOW_DEMO_ENABLED = True
    monkeypatch.setattr("resale.workflow_views.notify_worker", lambda: None)
    owner_client.post(reverse("add_browser_account"), {"marketplace": "demo_market", "label": "Demo seller"})
    account = BrowserWorkflowAccount.objects.get()
    session = connect_demo_account(owner_client, account)
    assert "sellhub_demo_seller" not in session.encrypted_state
    assert storage_for(account, owner.pk, "publish")["cookies"][0]["name"] == "sellhub_demo_seller"
    test = finished_demo_test(owner_client)
    publish = reverse("start_demo_publish", args=[test.pk])
    inactive = owner_client.post(publish, {"account": account.pk, "approved": "on"}, follow=True)
    assert b"Activate this tested workflow version before publishing." in inactive.content
    assert not Operation.objects.filter(kind="demo_publish").exists()
    owner_client.post(reverse("activate_workflow", args=[test.pk]))
    assert owner_client.post(publish, {"account": account.pk}).url == reverse("workflow_run", args=[test.pk])
    submitted = owner_client.post(publish, {"account": account.pk, "approved": "on"})
    assert owner_client.post(publish, {"account": account.pk, "approved": "on"}).url == submitted.url
    op = Operation.objects.get(kind="demo_publish")
    assert op.payload["activation"] == WorkflowActivation.objects.get().pk
    run_operation.apply(args=[str(op.pk)], throw=True)
    op.refresh_from_db()
    assert op.state == "verified", (op.message, op.payload)
    listing = DemoMarketplaceListing.objects.get(publish_operation=op)
    assert listing.account == account and listing.fields["price_usd"] == "220.00"
    assert str(listing.pk) in op.payload["result"][-1]["message"] and not listing.ended_at
    with monkeypatch.context() as recovering:
        recovering.setattr("resale.workflow_lifecycle.run_demo",
                           lambda *a, **k: pytest.fail("Persisted demo publish was submitted again"))
        Operation.objects.filter(pk=op.pk).update(state="queued", next_at=timezone.now())
        run_operation.apply(args=[str(op.pk)], throw=True)
    op.refresh_from_db()
    assert op.state == "verified" and DemoMarketplaceListing.objects.count() == 1

    end = reverse("start_demo_end", args=[listing.pk])
    owner_client.force_login(django_user_model.objects.create_user("another-seller"))
    assert owner_client.post(end).status_code == 404
    assert b"Demo RTX graphics card" not in owner_client.get(reverse("browser_accounts")).content
    owner_client.force_login(owner)
    submitted = owner_client.post(end)
    assert owner_client.post(end).url == submitted.url
    op = Operation.objects.get(kind="demo_end")
    run_operation.apply(args=[str(op.pk)], throw=True)
    op.refresh_from_db()
    listing.refresh_from_db()
    assert op.state == "verified", op.message
    assert listing.ended_at and not Listing.objects.exists()
    assert b"Ended" in owner_client.get(reverse("browser_accounts")).content


@pytest.mark.django_db
def test_live_account_and_revoked_demo_are_blocked(owner_client, owner, settings, monkeypatch):
    settings.BROWSER_WORKFLOW_DEMO_ENABLED = True
    monkeypatch.setattr("resale.workflow_views.notify_worker", lambda: None)
    owner_client.post(reverse("import_workflow"), {"name": "Example", "content": json.dumps(EXAMPLE_WORKFLOW)})
    version = WorkflowVersion.objects.get()
    owner_client.post(reverse("start_workflow_test", args=[version.pk]), {"fixture": "gpu"})
    test = Operation.objects.get()
    Operation.objects.filter(pk=test.pk).update(state="verified")
    owner_client.post(reverse("activate_workflow", args=[test.pk]))
    live = BrowserWorkflowAccount.objects.create(owner=owner, marketplace="facebook", label="Seller")
    assert b"Permission review required" in owner_client.get(reverse("browser_accounts")).content
    publish = reverse("start_demo_publish", args=[test.pk])
    owner_client.post(publish, {"account": live.pk, "approved": "on"})
    assert Operation.objects.count() == 1
    demo = BrowserWorkflowAccount.objects.create(owner=owner, marketplace="demo_market", label="Demo")
    save_session(demo, {"cookies": [], "origins": []})
    owner_client.post(publish, {"account": demo.pk, "approved": "on"})
    op = Operation.objects.get(kind="demo_publish")
    owner_client.post(reverse("revoke_browser_account", args=[demo.pk]))
    monkeypatch.setattr("resale.workflow_lifecycle.run_demo", lambda *a, **k: pytest.fail("Revoked account ran"))
    run_operation.apply(args=[str(op.pk)], throw=True)
    op.refresh_from_db()
    assert op.state == "failed" and not DemoMarketplaceListing.objects.exists()
    assert not BrowserWorkflowSession.objects.filter(account=demo).exists()


@pytest.mark.django_db
def test_workflow_activation_requires_passing_test_and_supports_rollback(
    owner_client, owner, django_user_model, settings, monkeypatch,
):
    settings.BROWSER_WORKFLOW_DEMO_ENABLED = True
    monkeypatch.setattr("resale.workflow_views.notify_worker", lambda: None)
    owner_client.post(reverse("import_workflow"), {"name": "Example", "content": json.dumps(EXAMPLE_WORKFLOW)})
    first = WorkflowVersion.objects.get()
    endpoints = []
    for version in [first, first]:
        if endpoints:
            revise = reverse("import_workflow_version", args=[first.definition_id])
            owner_client.post(revise, {"content": json.dumps(EXAMPLE_WORKFLOW)})
            version = first.definition.versions.first()
        owner_client.post(reverse("start_workflow_test", args=[version.pk]), {"fixture": "gpu"})
        test = version.runs.get()
        path = reverse("activate_workflow", args=[test.pk])
        assert owner_client.post(path).status_code == 404
        Operation.objects.filter(pk=test.pk).update(state="verified")
        assert owner_client.post(path).status_code == 302
        assert owner_client.post(path).status_code == 302
        endpoints.append(path)
    assert list(first.definition.activations.values_list("test_run__workflow_version__revision", flat=True)) == [2, 1]
    outsider = Client()
    outsider.force_login(django_user_model.objects.create_user("other-activator"))
    assert outsider.post(endpoints[0]).status_code == 404
    assert owner_client.post(endpoints[0]).status_code == 302
    assert list(first.definition.activations.values_list("test_run__workflow_version__revision", flat=True)) == [1, 2, 1]
    assert all(activation.test_run.owner == owner for activation in first.definition.activations.all())


@pytest.mark.django_db
def test_browser_storage_is_account_bound_and_expiring(owner_client, owner, django_user_model, settings, monkeypatch):
    settings.BROWSER_WORKFLOW_DEMO_ENABLED = True
    monkeypatch.setattr("resale.workflow_views.notify_worker", lambda: None)
    account = BrowserWorkflowAccount.objects.create(owner=owner, marketplace="demo_market", label="Demo")
    copy = BrowserWorkflowAccount.objects.create(owner=owner, marketplace="demo_market", label="Other")
    save_session(account, {"cookies": [], "origins": []})
    original = BrowserWorkflowSession.objects.get(account=account)
    BrowserWorkflowSession.objects.create(account=copy, encrypted_state=original.encrypted_state,
                                          expires_at=original.expires_at, verified_at=original.verified_at)
    with pytest.raises(ProviderError, match="could not be read"):
        storage_for(copy, owner.pk, "publish")
    BrowserWorkflowSession.objects.filter(account=account).update(expires_at=timezone.now())
    with pytest.raises(ProviderError, match="Connect the demo browser session again"):
        storage_for(account, owner.pk, "publish")

    owner_client.post(reverse("open_demo_browser", args=[account.pk]))
    view = Operation.objects.get(kind="demo_open")
    preview = reverse("demo_browser_preview", args=[view.pk])
    approve = reverse("approve_demo_browser", args=[view.pk])
    owner_client.force_login(django_user_model.objects.create_user("separate-demo-owner"))
    assert owner_client.get(preview).status_code == 404
    assert owner_client.post(approve).status_code == 404


@pytest.mark.django_db
def test_browser_uses_approved_inventory_and_rejects_stale_price(
    owner_client, owner, priced, settings, monkeypatch, django_user_model,
):
    pytest.importorskip("playwright.sync_api")
    settings.BROWSER_WORKFLOW_DEMO_ENABLED = True
    monkeypatch.setattr("resale.workflow_views.notify_worker", lambda: None)
    other = django_user_model.objects.create_user("second-inventory-owner")
    account = BrowserWorkflowAccount.objects.create(owner=owner, marketplace="demo_market", label="Demo seller")
    connect_demo_account(owner_client, account)
    owner_client.post(reverse("import_workflow"), {"name": "Inventory workflow", "content": json.dumps(EXAMPLE_WORKFLOW)})
    version = WorkflowVersion.objects.get()
    endpoint = reverse("start_workflow_test", args=[version.pk])
    owner_client.post(endpoint, {"fixture": "gpu", "item": str(priced.pk)})
    assert not version.runs.exists()
    outsider = Client()
    outsider.force_login(other)
    assert outsider.post(endpoint, {"item": str(priced.pk)}).status_code == 404

    owner_client.post(endpoint, {"item": str(priced.pk)})
    test = version.runs.get()
    snapshot = test.payload["inventory"]
    assert snapshot["fields"]["title"] == priced.title and snapshot["fields"]["price_usd"] == "150.00"
    photo = priced.photos.get()
    assert snapshot["photos"] == [{"id": photo.pk, "digest": photo.digest}]
    run_operation.apply(args=[str(test.pk)], throw=True)
    test.refresh_from_db()
    assert test.state == "verified", test.payload
    assert not DemoMarketplaceListing.objects.exists()
    owner_client.post(reverse("activate_workflow", args=[test.pk]))
    owner_client.post(reverse("start_demo_publish", args=[test.pk]), {"account": account.pk, "approved": "on"})
    submit = Operation.objects.get(kind="demo_publish")
    run_operation.apply(args=[str(submit.pk)], throw=True)
    submit.refresh_from_db()
    assert submit.state == "verified", (submit.message, submit.payload.get("result"))
    assert DemoMarketplaceListing.objects.get().fields == snapshot["fields"]
    assert not Listing.objects.exists()

    owner_client.post(endpoint, {"item": str(priced.pk)})
    stale = version.runs.filter(kind="workflow_test").latest("created_at")
    owner_client.post(reverse("price", args=[priced.pk]), {
        "ask": "160", "floor": "100", "revision": priced.revision, "strategy": "manual",
    })
    run_operation.apply(args=[str(stale.pk)], throw=True)
    stale.refresh_from_db()
    assert stale.state == "failed" and "approved inventory changed" in stale.message


@pytest.mark.django_db
def test_demo_recorder_captures_controls_and_saves_a_runnable_draft(
    owner_client, owner, django_user_model, settings, monkeypatch,
):
    pytest.importorskip("playwright.sync_api")
    settings.BROWSER_WORKFLOW_DEMO_ENABLED = True
    monkeypatch.setattr("resale.workflow_views.notify_worker", lambda: None)
    monkeypatch.setattr("resale.workflow_recording_views.notify_worker", lambda: None)
    account = BrowserWorkflowAccount.objects.create(owner=owner, marketplace="demo_market", label="Demo seller")
    connect_demo_account(owner_client, account)
    start = reverse("start_recording", args=[account.pk])
    location = owner_client.post(start, {"fixture": "clothing"}).url
    assert owner_client.post(start, {"fixture": "clothing"}).url == location
    recording = WorkflowRecording.objects.get(account=account)
    action = reverse("recording_action", args=[recording.pk])
    save = reverse("save_recording", args=[recording.pk])
    assert owner_client.post(save, {"name": "Too soon"}).status_code == 404

    def finish_frame():
        op = recording.jobs.latest("created_at")
        run_operation.apply(args=[str(op.pk)], throw=True)
        op.refresh_from_db()
        assert op.state == "verified", op.message
        return op

    frame = finish_frame()
    initial_frame = reverse("recording_frame", args=[recording.pk, frame.pk])
    result = owner_client.get(initial_frame)
    assert result.status_code == 200 and result.content.startswith(b"\x89PNG")
    assert "no-store" in result.headers["Cache-Control"]
    outsider = Client()
    outsider.force_login(django_user_model.objects.create_user("other-recording-owner"))
    assert outsider.get(location).status_code == 404
    assert outsider.get(initial_frame).status_code == 404
    assert outsider.post(action, {"frame": str(frame.pk), "control": "title"}).status_code == 404
    assert owner_client.post(action, {"frame": str(frame.pk), "control": "publish"}).status_code == 404
    assert owner_client.post(action, {"frame": str(frame.pk), "control": "password"}).status_code == 404

    events = ["price", "title", "description", "category", "condition", "photos", "preview", "publish"]
    for event in events:
        data = {"frame": str(frame.pk), "control": event}
        assert owner_client.post(action, data).status_code == 302
        assert owner_client.post(action, data).status_code == 302
        frame = finish_frame()

    assert owner_client.get(initial_frame).status_code == 404
    recording.refresh_from_db()
    assert recording.events == events
    assert recording.jobs.count() == 1 + len(events)
    assert not DemoMarketplaceListing.objects.exists()
    draft = owner_client.post(save, {"name": "Clothing workflow"})
    assert draft.url == owner_client.post(save, {"name": "Duplicate"}).url
    recording.refresh_from_db()
    version = recording.version
    assert version.definition.name == "Clothing workflow"
    assert [step["id"] for step in version.document["steps"]] == ["open_form", *events, "readback"]
    assert version.document["steps"][1]["bind"] == "listing.price_usd"
    assert "38.00" not in json.dumps(version.document)
    assert not any(job.payload for job in recording.jobs.all())

    owner_client.post(reverse("start_workflow_test", args=[version.pk]), {"fixture": "gpu"})
    dry_run = Operation.objects.get(kind="workflow_test")
    run_operation.apply(args=[str(dry_run.pk)], throw=True)
    dry_run.refresh_from_db()
    assert dry_run.state == "verified", dry_run.payload
    assert dry_run.payload["result"][-2]["outcome"] == "Skipped"
