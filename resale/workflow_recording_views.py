from base64 import b64decode

from django import forms
from django.contrib import messages
from django.db import transaction
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST

from .models import BrowserWorkflowAccount, OperationKind, OperationState, WorkflowDefinition, WorkflowRecording
from .operations import IN_PROGRESS, enqueue
from .tasks import notify_worker
from .workflow_capabilities import capabilities
from .workflow_recording import RECORDABLE, available_actions, recorded_document, recording_expired
from .workflow_sessions import RECORDING_AGE
from .workflow_views import DemoRunForm, save_version


class RecordingNameForm(forms.Form):
    name = forms.CharField(max_length=100, initial="Recorded demo listing", label="Workflow name")


def owned_recording(request, pk, *, lock=False):
    owned = WorkflowRecording.objects.filter(account__owner=request.user)
    recording = get_object_or_404(owned.select_related("account"), pk=pk)
    if lock:
        account = BrowserWorkflowAccount.objects.select_for_update().get(pk=recording.account_id)
        recording = get_object_or_404(owned.select_for_update(), pk=pk, account=account)
        recording.account = account
    if "record" not in capabilities(recording.account)[1]:
        raise Http404
    return recording


def latest_job(recording):
    return recording.jobs.order_by("-created_at", "-pk").first()


@require_POST
@never_cache
@transaction.atomic
def start_recording(request, pk):
    account = get_object_or_404(BrowserWorkflowAccount.objects.select_for_update(), pk=pk, owner=request.user)
    if "record" not in capabilities(account)[1]:
        raise Http404
    form = DemoRunForm(request.POST)
    session = getattr(account, "browser_session", None)
    if not session or session.expires_at <= timezone.now() or not form.is_valid():
        messages.error(request, "Connect a demo browser session and choose a demo item.")
        return redirect("browser_accounts")
    fixture = form.cleaned_data["fixture"]
    recording = account.recordings.filter(fixture=fixture, version__isnull=True,
                                          created_at__gt=timezone.now() - RECORDING_AGE).order_by("-created_at").first()
    if not recording:
        recording = WorkflowRecording.objects.create(account=account, fixture=fixture)
        enqueue(request.user, OperationKind.DEMO_RECORD, f"demo-record:{recording.pk}:start",
                browser_account=account, recording=recording)
        notify_worker()
    return redirect("workflow_recording", pk=recording.pk)


@never_cache
def recording_page(request, pk):
    recording = owned_recording(request, pk)
    if recording.version_id:
        return redirect("workflow_version", pk=recording.version.definition_id, version_id=recording.version_id)
    job = latest_job(recording)
    expired = recording_expired(recording)
    template = ("resale/recording_status.html" if request.headers.get("HX-Request") == "true"
                else "resale/workflow_recording.html")
    return render(request, template, {
        "recording": recording, "job": job, "expired": expired, "recorded": [RECORDABLE[key] for key in recording.events],
        "working": not expired and job.state in IN_PROGRESS,
        "result": job.payload.get("result") if not expired and job.state == OperationState.VERIFIED else None,
        "name_form": RecordingNameForm() if not expired and "publish" in recording.events else None,
    })


@never_cache
def recording_frame(request, pk, frame):
    recording = owned_recording(request, pk)
    job = latest_job(recording)
    if recording.version_id or recording_expired(recording) or job.pk != frame or job.state != OperationState.VERIFIED:
        raise Http404
    preview = job.payload.get("result", {}).get("preview")
    if not preview:
        raise Http404
    return HttpResponse(b64decode(preview), content_type="image/png")


@require_POST
@never_cache
@transaction.atomic
def recording_action(request, pk):
    recording = owned_recording(request, pk, lock=True)
    if recording.version_id or recording_expired(recording):
        raise Http404
    session = getattr(recording.account, "browser_session", None)
    if not session or session.expires_at <= timezone.now():
        messages.error(request, "Reconnect this demo account before recording another step.")
        return redirect("browser_accounts")
    job = latest_job(recording)
    if request.POST.get("frame") != str(job.pk):
        return redirect("workflow_recording", pk=pk)
    if request.POST.get("action") == "retry" and job.state == OperationState.FAILED:
        job.state, job.next_at, job.message = OperationState.QUEUED, timezone.now(), ""
        job.save(update_fields=["state", "next_at", "message"])
        notify_worker()
    elif job.state == OperationState.VERIFIED:
        event = request.POST.get("control")
        presented = {control["key"] for control in job.payload.get("result", {}).get("controls", [])}
        if event not in presented or event not in available_actions(recording.events):
            raise Http404
        enqueue(request.user, OperationKind.DEMO_RECORD, f"demo-record:{recording.pk}:{job.pk}",
                browser_account=recording.account, recording=recording, payload={"event": event})
        notify_worker()
    return redirect("workflow_recording", pk=pk)


@require_POST
@never_cache
@transaction.atomic
def save_recording(request, pk):
    recording = owned_recording(request, pk, lock=True)
    if recording.version_id:
        return redirect("workflow_version", pk=recording.version.definition_id, version_id=recording.version_id)
    if recording_expired(recording) or not recording.events or recording.events[-1] != "publish":
        raise Http404
    form = RecordingNameForm(request.POST)
    if not form.is_valid():
        messages.error(request, "Enter a workflow name of up to 100 characters.")
        return redirect("workflow_recording", pk=pk)
    document = recorded_document(recording.events)
    definition = WorkflowDefinition.objects.create(owner=request.user, name=form.cleaned_data["name"])
    version = save_version(definition, document)
    recording.version = version
    recording.save(update_fields=["version"])
    recording.jobs.update(payload={})
    return redirect("workflow_version", pk=definition.pk, version_id=version.pk)
