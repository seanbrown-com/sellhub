from django import forms
from django.contrib import messages
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST

from .models import BrowserPermissionAttestation, BrowserWorkflowAccount, Channel


class OfferUpPermissionForm(forms.Form):
    action = forms.ChoiceField(choices=BrowserPermissionAttestation.Action.choices, initial="publish")
    confirm = forms.BooleanField(label="I confirm OfferUp granted this account permission for the selected action")
    expires_on = forms.DateField(required=False, label="Permission expiry date (if specified)",
                                widget=forms.DateInput(attrs={"type": "date"}))

    def clean_expires_on(self):
        expires_on = self.cleaned_data["expires_on"]
        if expires_on and expires_on < timezone.localdate():
            raise forms.ValidationError("Enter a date on or after today.")
        return expires_on


def owned_offerup_account(request, pk, *, lock=False):
    accounts = BrowserWorkflowAccount.objects.select_for_update() if lock else BrowserWorkflowAccount.objects
    return get_object_or_404(accounts, pk=pk, owner=request.user, marketplace=Channel.OFFERUP, revoked_at__isnull=True)


def permission_page(request, account, form, *, status=200):
    return render(request, "resale/offerup_permission.html", {
        "account": account, "form": form,
        "reviews": account.permission_attestations.all(),
    }, status=status)


@never_cache
def offerup_permission(request, pk):
    return permission_page(request, owned_offerup_account(request, pk), OfferUpPermissionForm())


@require_POST
@never_cache
@transaction.atomic
def save_offerup_permission(request, pk):
    account = owned_offerup_account(request, pk, lock=True)
    action = request.POST.get("action", "publish")
    if action not in BrowserPermissionAttestation.Action.values:
        return permission_page(request, account, OfferUpPermissionForm(request.POST), status=400)
    current = account.permission_attestations.filter(action=action).first()
    granted = request.POST.get("decision") != "withdraw"
    expiry = None
    if granted:
        form = OfferUpPermissionForm({"action": action, **request.POST.dict()})
        if not form.is_valid():
            return permission_page(request, account, form, status=400)
        expiry = form.cleaned_data["expires_on"]
    if not current or (current.granted, current.expires_on) != (granted, expiry):
        BrowserPermissionAttestation.objects.create(
            account=account, action=action, granted=granted, recorded_by=request.user, expires_on=expiry,
        )
    messages.success(request, "OfferUp permission attestation saved." if granted else "Attestation withdrawn.")
    return redirect("offerup_permission", pk=account.pk)
