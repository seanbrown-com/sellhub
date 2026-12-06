import json
import uuid
from base64 import b64decode
from copy import deepcopy

from django import forms
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST

from .channels import GUIDED
from .models import BrowserPermissionAttestation, BrowserWorkflowAccount, Channel, DemoMarketplaceListing, Item, Operation, OperationKind, OperationState
from .models import WorkflowActivation, WorkflowDefinition, WorkflowVersion
from .operations import IN_PROGRESS, enqueue
from .providers.base import ProviderError
from .tasks import notify_worker
from .workflow_capabilities import capabilities
from .workflow_inventory import inventory_snapshot
from .workflow_schema import (
    BINDINGS, CATEGORIES, EXAMPLE_WORKFLOW, FIXTURES, MAX_DOCUMENT, TRANSFORMS,
    validate_document, workflow_digest,
)
from .workflow_sessions import revoke_account, view_expires_at
from .providers.facebook import available_for as facebook_opentabs_available, managed_browser
from .workflow_viewer import (
    ViewerError, close_viewer_session, composer_browser_enabled, craigslist_browser_enabled, current_viewer,
    live_viewer_allowed, viewer_enabled, viewer_request,
)
from .workflow_upload import APPROVED_PHOTOS, UPLOAD_CONSTRAINTS, default_upload


class WorkflowDocumentForm(forms.Form):
    content = forms.CharField(max_length=MAX_DOCUMENT, label="Workflow JSON", widget=forms.Textarea(attrs={"rows": 13}))

    def clean_content(self):
        try:
            document = json.loads(self.cleaned_data["content"])
        except (ValueError, RecursionError):
            raise forms.ValidationError("Enter a valid JSON workflow.") from None
        return validate_document(document)


class ImportWorkflowForm(WorkflowDocumentForm):
    name = forms.CharField(max_length=100)
    field_order = ["name", "content"]


class BindingForm(forms.Form):
    def __init__(self, steps, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for step in steps:
            action = step["action"]
            if action not in BINDINGS:
                continue
            step_id = step["id"]
            self.fields[step_id] = forms.ChoiceField(
                label=f'{step_id} · {step["locator"]["value"]}', initial=step["bind"],
                choices=[(field, field.removeprefix("listing.").replace("_", " ").capitalize())
                         for field in BINDINGS[action]],
            )
            self.fields[f"category-{step_id}"] = forms.ChoiceField(
                label=f"{step_id} · Item category", required=False, initial=step.get("category"),
                choices=[("", "All categories"), *CATEGORIES.items()],
            )
            if action == "fill":
                self.fields[f"transform-{step_id}"] = forms.ChoiceField(
                    label=f"{step_id} · Transform", required=False, initial=step.get("transform"),
                    choices=[("", "Use approved value"), *TRANSFORMS.items()],
                )


class UploadStepForm(forms.Form):
    mode = forms.ChoiceField(choices=[("input", "File input"), ("file_chooser", "File chooser button")])
    batch = forms.ChoiceField(choices=[("multiple", "Attach together"), ("single", "One photo at a time")])
    max_count = forms.IntegerField(min_value=1, max_value=12, label="Maximum photos")
    strategy = forms.ChoiceField(choices=[("test_id", "Test ID"), ("label", "Label"), ("role", "Button name")],
                                 label="Control locator")
    value = forms.CharField(max_length=100, label="Exact control name")
    ready = forms.CharField(max_length=100, label="Confirmed photo test ID")
    busy = forms.CharField(max_length=100, label="Upload in progress test ID")
    error = forms.CharField(max_length=100, label="Upload error test ID")
    timeout_ms = forms.IntegerField(min_value=500, max_value=30_000, label="Timeout in milliseconds")
    stable_ms = forms.IntegerField(min_value=0, max_value=1000, label="Stability window in milliseconds")
    max_width = forms.IntegerField(min_value=1, max_value=2200)
    max_height = forms.IntegerField(min_value=1, max_value=2200)
    max_bytes = forms.IntegerField(min_value=1, max_value=5_242_880)
    formats = forms.MultipleChoiceField(choices=[("JPEG", "JPEG"), ("PNG", "PNG")],
                                        widget=forms.CheckboxSelectMultiple)

    @staticmethod
    def values_for(step):
        config = default_upload(step["locator"]) if step["action"] == "set_files" else step
        return {**config, **config["locator"], **config["completion"], **config.get("constraints", UPLOAD_CONSTRAINTS)}

    def as_step(self, step_id):
        data = self.cleaned_data
        locator = {key: data[key] for key in ("strategy", "value")}
        if locator["strategy"] == "role":
            locator["role"] = "button"
        return {"id": step_id, "action": "upload_photos", "bind": APPROVED_PHOTOS, "locator": locator,
                **{key: data[key] for key in ("mode", "batch", "max_count")},
                "constraints": {key: data[key] for key in UPLOAD_CONSTRAINTS},
                "completion": {key: data[key] for key in ("ready", "busy", "error", "timeout_ms", "stable_ms")}}


class DemoRunForm(forms.Form):
    fixture = forms.ChoiceField(label="Demo item", choices=list(FIXTURES.items()))


class WorkflowTestForm(forms.Form):
    upload_scenario = forms.ChoiceField(choices=[
        ("", "Successful upload"), ("slow", "Delayed upload"), ("partial", "Partial rejection"),
        ("rejected", "Rejected upload"), ("unverified", "No confirmation"), ("interrupted", "Network interruption"),
    ], required=False, label="Photo upload scenario")
    fixture = forms.ChoiceField(label="Demo item", choices=[("", "Choose a demo item"), *FIXTURES.items()], required=False)
    item = forms.ModelChoiceField(queryset=Item.objects.none(), label="Approved inventory item", required=False)

    def __init__(self, owner, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["item"].queryset = Item.objects.filter(owner=owner, approved_at__isnull=False, ask__isnull=False,
                                                         floor__isnull=False).exclude(status__in=Item.FROZEN)

    def clean(self):
        values = super().clean()
        if bool(values.get("fixture")) == bool(values.get("item")):
            raise forms.ValidationError("Choose one demo item or one approved inventory item.")
        return values


class BrowserAccountForm(forms.Form):
    marketplace = forms.ChoiceField(choices=BrowserWorkflowAccount.MARKETPLACES)
    label = forms.CharField(max_length=100, label="Account label")


class DemoPublishForm(forms.Form):
    account = forms.ModelChoiceField(queryset=BrowserWorkflowAccount.objects.none(), label="Demo seller account")
    approved = forms.BooleanField(label="I approve submitting this fixture to the demo marketplace")

    def __init__(self, owner, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if settings.BROWSER_WORKFLOW_DEMO_ENABLED:
            self.fields["account"].queryset = BrowserWorkflowAccount.objects.filter(
                owner=owner, marketplace=BrowserWorkflowAccount.DEMO, revoked_at__isnull=True,
                browser_session__expires_at__gt=timezone.now(),
            ).order_by("label")


def save_version(definition, document):
    latest = definition.versions.first()
    return WorkflowVersion.objects.create(
        definition=definition, revision=latest.revision + 1 if latest else 1,
        document=document, digest=workflow_digest(document),
    )


@never_cache
def workflows(request):
    if not settings.BROWSER_WORKFLOW_DEMO_ENABLED:
        return redirect("/connections/#browser-integrations")
    form = ImportWorkflowForm(initial={"name": "Demo listing", "content": json.dumps(EXAMPLE_WORKFLOW, indent=2)})
    return render(request, "resale/workflows.html", {
        "definitions": WorkflowDefinition.objects.filter(owner=request.user).order_by("-created_at"),
        "import_form": form,
    })


@require_POST
@never_cache
def import_workflow(request):
    form = ImportWorkflowForm(request.POST)
    if not form.is_valid():
        return render(request, "resale/workflows.html", {
            "definitions": WorkflowDefinition.objects.filter(owner=request.user).order_by("-created_at"),
            "import_form": form,
        }, status=400)
    with transaction.atomic():
        definition = WorkflowDefinition.objects.create(owner=request.user, name=form.cleaned_data["name"])
        save_version(definition, form.cleaned_data["content"])
    return redirect("workflow", pk=definition.pk)


@never_cache
def workflow(request, pk, version_id=None):
    definition = get_object_or_404(WorkflowDefinition, pk=pk, owner=request.user)
    variants = definition.versions.all()
    version = get_object_or_404(variants, pk=version_id) if version_id else variants.first()
    active = definition.activations.select_related("test_run").first()
    passed = version.runs.filter(kind=OperationKind.WORKFLOW_TEST, state=OperationState.VERIFIED, owner=request.user)
    upload_step = next((step for step in version.document["steps"] if step["action"] in {
        "set_files", "upload_photos",
    }), None)
    return render(request, "resale/workflow.html", {
        "definition": definition, "versions": variants, "version": version,
        "upload_form": UploadStepForm(initial=UploadStepForm.values_for(upload_step)) if upload_step else None,
        "binding_form": BindingForm(version.document["steps"], prefix="mapping"),
        "document_form": WorkflowDocumentForm(initial={"content": json.dumps(version.document, indent=2)}),
        "run_form": WorkflowTestForm(request.user), "demo_enabled": settings.BROWSER_WORKFLOW_DEMO_ENABLED,
        "runs": version.runs.filter(owner=request.user).order_by("-created_at")[:20],
        "active_version_id": active.test_run.workflow_version_id if active else None,
        "passed_test": passed.order_by("-created_at").first(),
        "was_active": definition.activations.filter(test_run__workflow_version=version).exists(),
    })


@require_POST
@never_cache
@transaction.atomic
def import_workflow_version(request, pk):
    definition = get_object_or_404(WorkflowDefinition.objects.select_for_update(), pk=pk, owner=request.user)
    form = WorkflowDocumentForm(request.POST)
    if form.is_valid():
        save_version(definition, form.cleaned_data["content"])
    else:
        for error in form.errors["content"]:
            messages.error(request, error)
    return redirect("workflow", pk=definition.pk)


@require_POST
@never_cache
@transaction.atomic
def save_workflow_bindings(request, pk):
    version = get_object_or_404(WorkflowVersion, pk=pk, definition__owner=request.user)
    definition = WorkflowDefinition.objects.select_for_update().get(pk=version.definition_id)
    form = BindingForm(version.document["steps"], request.POST, prefix="mapping")
    if form.is_valid():
        document = deepcopy(version.document)
        for step in document["steps"]:
            step_id = step["id"]
            if step_id not in form.cleaned_data:
                continue
            step["bind"] = form.cleaned_data[step_id]
            for option in ("category", "transform"):
                if value := form.cleaned_data.get(f"{option}-{step_id}"):
                    step[option] = value
                else:
                    step.pop(option, None)
        try:
            validate_document(document)
        except ValidationError as error:
            for message in error.messages:
                messages.error(request, message)
        else:
            if workflow_digest(document) != version.digest:
                save_version(definition, document)
    else:
        messages.error(request, "Choose a supported binding for each step.")
    return redirect("workflow", pk=definition.pk)


@require_POST
@never_cache
@transaction.atomic
def save_workflow_upload(request, pk):
    version = get_object_or_404(WorkflowVersion, pk=pk, definition__owner=request.user)
    definition = WorkflowDefinition.objects.select_for_update().get(pk=version.definition_id)
    form = UploadStepForm(request.POST)
    document = deepcopy(version.document)
    index = next((i for i, step in enumerate(document["steps"]) if step["action"] in {
        "set_files", "upload_photos",
    }), None)
    if index is None:
        raise Http404
    if form.is_valid():
        document["steps"][index] = form.as_step(document["steps"][index]["id"])
        try:
            validate_document(document)
        except ValidationError as error:
            for message in error.messages:
                messages.error(request, message)
        else:
            if workflow_digest(document) != version.digest:
                save_version(definition, document)
    else:
        for errors in form.errors.values():
            for error in errors:
                messages.error(request, error)
    return redirect("workflow", pk=definition.pk)


@require_POST
@never_cache
@transaction.atomic
def start_workflow_test(request, pk):
    version = get_object_or_404(WorkflowVersion, pk=pk, definition__owner=request.user)
    if not settings.BROWSER_WORKFLOW_DEMO_ENABLED:
        messages.error(request, "Enable workflow testing before starting a browser run.")
        return redirect("workflow", pk=version.definition_id)
    form = WorkflowTestForm(request.user, request.POST)
    if not form.is_valid():
        messages.error(request, "Choose one demo item or one approved inventory item.")
        return redirect("workflow", pk=version.definition_id)
    item = form.cleaned_data["item"]
    if item:
        item = get_object_or_404(Item.objects.select_for_update(), pk=item.pk, owner=request.user)
        try:
            payload = {"inventory": inventory_snapshot(item)}
        except ProviderError as error:
            messages.error(request, str(error))
            return redirect("workflow", pk=version.definition_id)
    else:
        payload = {"fixture": form.cleaned_data["fixture"]}
    if form.cleaned_data["upload_scenario"]:
        payload["upload_scenario"] = form.cleaned_data["upload_scenario"]
    get_user_model().objects.select_for_update().get(pk=request.user.pk)
    existing = Operation.objects.filter(owner=request.user, kind=OperationKind.WORKFLOW_TEST,
                                        state__in=IN_PROGRESS).first()
    if existing:
        return redirect("workflow_run", pk=existing.pk)
    op = enqueue(request.user, OperationKind.WORKFLOW_TEST, f"workflow-test:{uuid.uuid4()}",
                 workflow_version=version, payload=payload)
    notify_worker()
    return redirect("workflow_run", pk=op.pk)


@never_cache
def browser_accounts(request):
    accounts = BrowserWorkflowAccount.objects.filter(owner=request.user).select_related("browser_session")
    return render(request, "resale/browser_accounts.html", {
        "accounts": [(account, *capabilities(account), live_viewer_allowed(account))
                     for account in accounts.order_by("marketplace", "label")],
        "account_form": BrowserAccountForm(),
        "demo_listings": DemoMarketplaceListing.objects.filter(account__owner=request.user).select_related(
            "account__browser_session",
        ).order_by("-created_at")[:30],
        "demo_enabled": settings.BROWSER_WORKFLOW_DEMO_ENABLED,
        "now": timezone.now(),
        "recording_fixtures": FIXTURES.items(),
        "viewer_enabled": viewer_enabled(),
        "craigslist_browser_enabled": craigslist_browser_enabled(),
        "facebook_opentabs_configured": facebook_opentabs_available(request.user),
    })


@require_POST
@never_cache
@transaction.atomic
def add_browser_account(request):
    form = BrowserAccountForm(request.POST)
    if form.is_valid():
        marketplace = form.cleaned_data["marketplace"]
        if marketplace in GUIDED and not (composer_browser_enabled() and request.POST.get("composer_permission") == "on"):
            messages.error(request, "Enable the private browser and confirm permission to prepare your own listings.")
            return redirect("/connections/#browser-integrations")
        account, added = BrowserWorkflowAccount.objects.get_or_create(owner=request.user, **form.cleaned_data)
        if not added and (marketplace not in GUIDED or account.revoked_at):
            messages.error(request, "An account with this marketplace and label already exists.")
        elif marketplace in GUIDED:
            BrowserPermissionAttestation.objects.create(account=account, action="publish", granted=True, recorded_by=request.user)
            messages.success(request, "Browser preparation enabled for this account.")
    else:
        messages.error(request, "Choose a marketplace and enter an account label.")
    return redirect("/connections/#browser-integrations") if request.POST.get("settings") == "1" else redirect("browser_accounts")


@require_POST
@never_cache
def revoke_browser_account(request, pk):
    account = get_object_or_404(BrowserWorkflowAccount, pk=pk, owner=request.user)
    revoke_account(account)
    if account.marketplace in GUIDED and current_viewer(request, account.marketplace).get("account") == account.pk:
        close_viewer_session(request, account)
    if account.marketplace == Channel.FACEBOOK and managed_browser() and facebook_opentabs_available(request.user):
        try:
            viewer_request(uuid.uuid4().hex, "reset", {"account": account.pk}, facebook=True)
        except ViewerError:
            messages.warning(request, "The account was revoked. The Facebook browser could not clear its saved session. "
                             "Retry when the browser is available.")
    return redirect("/connections/#browser-integrations") if request.POST.get("settings") == "1" else redirect("browser_accounts")


@require_POST
@never_cache
@transaction.atomic
def open_demo_browser(request, pk):
    account = get_object_or_404(BrowserWorkflowAccount.objects.select_for_update(), pk=pk, owner=request.user)
    if "connect" not in capabilities(account)[1]:
        raise Http404
    jobs = Operation.objects.filter(owner=request.user, browser_account=account,
                                    kind__in=[OperationKind.DEMO_OPEN, OperationKind.DEMO_LOGIN])
    op = jobs.filter(state__in=IN_PROGRESS).order_by("-created_at").first()
    if op is None:
        jobs.filter(kind=OperationKind.DEMO_OPEN).update(payload={})
        op = enqueue(request.user, OperationKind.DEMO_OPEN, f"workflow-demo-open:{uuid.uuid4()}", browser_account=account)
        notify_worker()
    return redirect("demo_browser", pk=op.pk)


def owned_browser_job(request, pk):
    job = get_object_or_404(Operation.objects.select_related("browser_account"), pk=pk, owner=request.user,
                            browser_account__owner=request.user, kind__in=[OperationKind.DEMO_OPEN, OperationKind.DEMO_LOGIN])
    if "connect" not in capabilities(job.browser_account)[1]:
        raise Http404
    return job


def available_preview(op):
    if op.kind == OperationKind.DEMO_OPEN and op.state == OperationState.VERIFIED and view_expires_at(op) > timezone.now():
        return op.payload.get("result", {}).get("preview")
    return None


@never_cache
def demo_browser(request, pk):
    op = owned_browser_job(request, pk)
    template = "resale/demo_browser_status.html" if request.headers.get("HX-Request") == "true" else "resale/demo_browser.html"
    return render(request, template, {
        "op": op, "working": op.state in IN_PROGRESS, "preview": bool(available_preview(op)),
        "control": op.payload.get("result", {}).get("control"),
    })


@never_cache
def demo_browser_preview(request, pk):
    preview = available_preview(owned_browser_job(request, pk))
    if not preview:
        raise Http404
    return HttpResponse(b64decode(preview), content_type="image/png")


@require_POST
@never_cache
@transaction.atomic
def approve_demo_browser(request, pk):
    view = owned_browser_job(request, pk)
    account = BrowserWorkflowAccount.objects.select_for_update().get(pk=view.browser_account_id)
    view.refresh_from_db()
    if "connect" not in capabilities(account)[1] or not available_preview(view):
        raise Http404
    op = enqueue(request.user, OperationKind.DEMO_LOGIN, f"workflow-demo-login:{view.pk}",
                 browser_account=account, payload={"view": str(view.pk)})
    notify_worker()
    return redirect("demo_browser", pk=op.pk)


@require_POST
@never_cache
@transaction.atomic
def discard_demo_preview(request, pk):
    view = owned_browser_job(request, pk)
    BrowserWorkflowAccount.objects.select_for_update().get(pk=view.browser_account_id)
    if view.kind != OperationKind.DEMO_OPEN:
        raise Http404
    Operation.objects.filter(pk=view.pk, state=OperationState.VERIFIED).update(payload={})
    return redirect("browser_accounts")


@require_POST
@never_cache
@transaction.atomic
def start_demo_publish(request, pk):
    test = get_object_or_404(Operation, pk=pk, owner=request.user, kind=OperationKind.WORKFLOW_TEST,
                            state=OperationState.VERIFIED, workflow_version__definition__owner=request.user)
    definition = WorkflowDefinition.objects.select_for_update().get(pk=test.workflow_version.definition_id)
    active = definition.activations.select_related("test_run").first()
    if not active or active.test_run.workflow_version_id != test.workflow_version_id:
        messages.error(request, "Activate this tested workflow version before publishing.")
        return redirect("workflow_run", pk=test.pk)
    form = DemoPublishForm(request.user, request.POST)
    if not form.is_valid():
        messages.error(request, "Choose an eligible demo account and approve the submission.")
        return redirect("workflow_run", pk=test.pk)
    account = form.cleaned_data["account"]
    source = {key: test.payload[key] for key in ("fixture", "inventory") if key in test.payload}
    op = enqueue(request.user, OperationKind.DEMO_PUBLISH, f"workflow-demo-publish:{account.pk}:{test.pk}",
                 workflow_version=test.workflow_version, browser_account=account,
                 payload={"test": str(test.pk), "activation": active.pk, **source})
    notify_worker()
    return redirect("workflow_run", pk=op.pk)


@require_POST
@never_cache
@transaction.atomic
def activate_workflow(request, pk):
    test = get_object_or_404(Operation, pk=pk, owner=request.user, kind=OperationKind.WORKFLOW_TEST,
                            state=OperationState.VERIFIED, workflow_version__definition__owner=request.user)
    if not settings.BROWSER_WORKFLOW_DEMO_ENABLED:
        raise Http404
    definition = WorkflowDefinition.objects.select_for_update().get(pk=test.workflow_version.definition_id)
    previous = definition.activations.select_related("test_run").first()
    if not previous or previous.test_run.workflow_version_id != test.workflow_version_id:
        WorkflowActivation.objects.create(definition=definition, test_run=test)
    messages.success(request, f"Workflow version {test.workflow_version.revision} is active.")
    return redirect("workflow_run", pk=test.pk)


@require_POST
@never_cache
@transaction.atomic
def start_demo_end(request, pk):
    listing = get_object_or_404(DemoMarketplaceListing.objects.select_related("account", "publish_operation"),
                               pk=pk, account__owner=request.user)
    if "end" not in capabilities(listing.account)[1]:
        messages.error(request, "This browser account is ineligible for demo endings.")
        return redirect("browser_accounts")
    session = getattr(listing.account, "browser_session", None)
    if not session or session.expires_at <= timezone.now():
        messages.error(request, "Connect the demo browser session again before ending the listing.")
        return redirect("browser_accounts")
    op = enqueue(request.user, OperationKind.DEMO_END, f"workflow-demo-end:{listing.pk}",
                 workflow_version=listing.publish_operation.workflow_version, browser_account=listing.account,
                 payload={"listing_id": str(listing.pk)})
    notify_worker()
    return redirect("workflow_run", pk=op.pk)


@never_cache
def workflow_run(request, pk):
    op = get_object_or_404(Operation, pk=pk, owner=request.user,
                           kind__in=[OperationKind.WORKFLOW_TEST, OperationKind.DEMO_PUBLISH, OperationKind.DEMO_END],
                           workflow_version__definition__owner=request.user)
    template = "resale/workflow_result.html" if request.headers.get("HX-Request") == "true" else "resale/workflow_run.html"
    passed_test = (op.kind == OperationKind.WORKFLOW_TEST and op.state == OperationState.VERIFIED
                   and settings.BROWSER_WORKFLOW_DEMO_ENABLED)
    active = op.workflow_version.definition.activations.select_related("test_run").first() if passed_test else None
    can_publish = active and active.test_run.workflow_version_id == op.workflow_version_id
    return render(request, template, {
        "op": op, "working": op.state in IN_PROGRESS,
        "publish_form": DemoPublishForm(request.user) if can_publish else None,
        "can_activate": passed_test and not can_publish,
    })
