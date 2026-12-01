import json
import uuid
from copy import deepcopy

from django import forms
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST

from .models import Operation, OperationKind, WorkflowDefinition, WorkflowVersion
from .operations import IN_PROGRESS, enqueue
from .tasks import notify_worker
from .workflow_schema import BINDINGS, EXAMPLE_WORKFLOW, FIXTURES, MAX_DOCUMENT, validate_document, workflow_digest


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
            if step["action"] in BINDINGS:
                self.fields[step["id"]] = forms.ChoiceField(
                    label=f'{step["id"]} · {step["locator"]["value"]}', initial=step["bind"],
                    choices=[(field, field.removeprefix("listing.").replace("_", " ").capitalize())
                             for field in BINDINGS[step["action"]]],
                )


class DemoRunForm(forms.Form):
    fixture = forms.ChoiceField(label="Demo item", choices=list(FIXTURES.items()))


def save_version(definition, document):
    latest = definition.versions.first()
    return WorkflowVersion.objects.create(
        definition=definition, revision=latest.revision + 1 if latest else 1,
        document=document, digest=workflow_digest(document),
    )


@never_cache
def workflows(request):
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
    return render(request, "resale/workflow.html", {
        "definition": definition, "versions": variants, "version": version,
        "binding_form": BindingForm(version.document["steps"], prefix="mapping"),
        "document_form": WorkflowDocumentForm(initial={"content": json.dumps(version.document, indent=2)}),
        "run_form": DemoRunForm(), "demo_enabled": settings.BROWSER_WORKFLOW_DEMO_ENABLED,
        "runs": version.runs.filter(owner=request.user).order_by("-created_at")[:20],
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
            if step["id"] in form.cleaned_data:
                step["bind"] = form.cleaned_data[step["id"]]
        validate_document(document)
        if workflow_digest(document) != version.digest:
            save_version(definition, document)
    else:
        messages.error(request, "Choose a supported binding for each step.")
    return redirect("workflow", pk=definition.pk)


@require_POST
@never_cache
@transaction.atomic
def start_workflow_test(request, pk):
    version = get_object_or_404(WorkflowVersion, pk=pk, definition__owner=request.user)
    form = DemoRunForm(request.POST)
    if not settings.BROWSER_WORKFLOW_DEMO_ENABLED or not form.is_valid():
        messages.error(request, "Enable local workflow testing and choose a demo item.")
        return redirect("workflow", pk=version.definition_id)
    get_user_model().objects.select_for_update().get(pk=request.user.pk)
    existing = Operation.objects.filter(owner=request.user, kind=OperationKind.WORKFLOW_TEST,
                                        state__in=IN_PROGRESS).first()
    if existing:
        return redirect("workflow_run", pk=existing.pk)
    op = enqueue(request.user, OperationKind.WORKFLOW_TEST, f"workflow-test:{uuid.uuid4()}",
                 workflow_version=version, payload={"fixture": form.cleaned_data["fixture"]})
    notify_worker()
    return redirect("workflow_run", pk=op.pk)


@never_cache
def workflow_run(request, pk):
    op = get_object_or_404(Operation, pk=pk, owner=request.user, kind=OperationKind.WORKFLOW_TEST,
                           workflow_version__definition__owner=request.user)
    template = "resale/workflow_result.html" if request.headers.get("HX-Request") == "true" else "resale/workflow_run.html"
    return render(request, template, {"op": op, "working": op.state in IN_PROGRESS})
