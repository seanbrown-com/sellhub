from base64 import b64encode
from copy import deepcopy

from django.db import transaction
from django.template.loader import render_to_string
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables

from .models import BrowserWorkflowAccount, OperationState, WorkflowRecording
from .operations import assert_lease, finish, locked
from .providers.base import ProviderError
from .workflow_demo import (
    DEMO_URL, DemoStepError, demo_values, find_locator, offline_browser, run_step, viewport_bounds,
)
from .workflow_demo_media import DemoMedia
from .workflow_upload import UploadError
from .workflow_schema import EXAMPLE_WORKFLOW, FIXTURES, validate_document
from .workflow_sessions import RECORDING_AGE, demo_identity_matches, storage_for


RECORDABLE = {
    "title": "Title", "description": "Description", "price": "Price", "category": "Category",
    "condition": "Condition", "photos": "Photos", "preview": "Preview", "publish": "Publish",
}
REQUIRED_FIELDS = set(RECORDABLE) - {"preview", "publish"}
STEPS = {step["id"]: step for step in EXAMPLE_WORKFLOW["steps"]}
STEPS["preview"] = {"id": "preview", "action": "click", "locator": {
    "strategy": "role", "role": "button", "value": "Preview",
}, "safety_class": "draft_write"}


def available_actions(events):
    if "publish" in events:
        return []
    return [key for key in RECORDABLE if key not in events
            and (key != "publish" or REQUIRED_FIELDS.issubset(events))]


def recording_expired(recording):
    return recording.created_at + RECORDING_AGE <= timezone.now()


def recorded_document(events):
    if not events or events[-1] != "publish" or len(events) != len(set(events)) or not REQUIRED_FIELDS.issubset(events):
        raise ProviderError("Capture the required fields and the publish control before saving.")
    document = deepcopy(EXAMPLE_WORKFLOW)
    document["steps"] = [deepcopy(STEPS[key]) for key in ["open_form", *events, "readback"]]
    return validate_document(document)


@sensitive_variables("storage_state")
def capture_frame(account, fixture, events, storage_state):
    html = render_to_string("resale/workflow_demo.html")
    values = demo_values(fixture)
    media = DemoMedia(values["listing.photo_files"])

    def handle(route):
        request = route.request
        if not demo_identity_matches(request.header_value("cookie"), account):
            return False
        if media.serve(route):
            return True
        if request.method != "GET" or request.url != DEMO_URL or request.resource_type != "document":
            return False
        route.fulfill(status=200, content_type="text/html; charset=utf-8", body=html)
        return True

    with offline_browser(handle, storage_state=storage_state) as (page, blocked, browser_error):
        page.set_default_timeout(5_000)
        try:
            page.goto(DEMO_URL, wait_until="domcontentloaded", timeout=8_000)
            for event in events:
                run_step(page, STEPS[event], values, submit=False)
            if blocked or page.url != DEMO_URL:
                raise DemoStepError("The browser attempted navigation outside the demo recorder.")
            controls = []
            for key in available_actions(events):
                locator = find_locator(page, STEPS[key]["locator"])
                if locator.count() != 1 or (bounds := viewport_bounds(locator)) is None:
                    raise DemoStepError(f"The demo control for {RECORDABLE[key]} could not be located.")
                controls.append({"key": key, "label": RECORDABLE[key], **bounds})
            return {"preview": b64encode(page.screenshot(type="png")).decode(), "controls": controls}
        except (DemoStepError, UploadError) as error:
            raise ProviderError(str(error)) from None
        except browser_error:
            raise ProviderError("The demo recording could not load. Reconnect the account or reopen the recorder.") from None


@sensitive_variables("storage_state")
def record_demo(op):
    recording = op.recording
    if (not recording or recording.account_id != op.browser_account_id or recording.version_id
            or recording_expired(recording) or recording.fixture not in FIXTURES):
        raise ProviderError("This demo recording is unavailable or expired.")
    account = op.browser_account
    event = op.payload.get("event")
    before = recording.events
    if event and event not in available_actions(before):
        raise ProviderError("That control is unavailable in the current recording.")
    after = [*before, event] if event else before
    storage_state = storage_for(account, op.owner_id, "record")
    result = capture_frame(account, recording.fixture, after, storage_state)
    with transaction.atomic():
        account = BrowserWorkflowAccount.objects.select_for_update().get(pk=account.pk)
        recording = WorkflowRecording.objects.select_for_update().get(pk=recording.pk)
        _, current = locked(op.pk)
        assert_lease(current, op)
        storage_for(account, op.owner_id, "record")
        if recording.version_id or recording_expired(recording) or recording.events != before:
            raise ProviderError("The recording changed while the browser was running.")
        if event:
            recording.events = after
            recording.save(update_fields=["events"])
        recording.jobs.exclude(pk=op.pk).update(payload={})
        return finish(op, OperationState.VERIFIED, "", result=result)
