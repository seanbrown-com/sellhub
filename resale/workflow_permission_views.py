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


class CraigslistPermissionForm(OfferUpPermissionForm):
    action = forms.ChoiceField(choices=[("publish", "Prepare and verify listings"), ("end", "Verify listing removal")])
    confirm = forms.BooleanField(label="I confirm Craigslist granted this account permission for the selected action")


class FacebookPermissionForm(OfferUpPermissionForm):
    action = forms.ChoiceField(choices=[("inventory", "Read seller inventory"), ("publish", "Publish approved listings"),
                                        ("end", "Delete confirmed listings")], initial="inventory")
    confirm = forms.BooleanField(label="I confirm Meta granted this account permission for the selected action")


def owned_account(request, pk, marketplace, *, lock=False):
    accounts = BrowserWorkflowAccount.objects.select_for_update() if lock else BrowserWorkflowAccount.objects
    return get_object_or_404(accounts, pk=pk, owner=request.user, marketplace=marketplace, revoked_at__isnull=True)


def owned_offerup_account(request, pk, *, lock=False):
    return owned_account(request, pk, Channel.OFFERUP, lock=lock)


def permission_page(request, account, form, *, status=200):
    return render(request, "resale/offerup_permission.html", {
        "account": account, "form": form,
        "save_permission": f"save_{account.marketplace}_permission",
        "reviews": account.permission_attestations.all(),
    }, status=status)


@never_cache
def offerup_permission(request, pk):
    return permission_page(request, owned_account(request, pk, Channel.OFFERUP), OfferUpPermissionForm())


@never_cache
def craigslist_permission(request, pk):
    return permission_page(request, owned_account(request, pk, Channel.CRAIGSLIST), CraigslistPermissionForm())


@never_cache
def facebook_permission(request, pk):
    return permission_page(request, owned_account(request, pk, Channel.FACEBOOK), FacebookPermissionForm())


def save_permission(request, account, form_class, redirect_to):
    action = request.POST.get("action", "publish")
    if action not in dict(form_class.base_fields["action"].choices):
        return permission_page(request, account, form_class(request.POST), status=400)
    current = account.permission_attestations.filter(action=action).first()
    granted = request.POST.get("decision") != "withdraw"
    expiry = None
    if granted:
        form = form_class({"action": action, **request.POST.dict()})
        if not form.is_valid():
            return permission_page(request, account, form, status=400)
        expiry = form.cleaned_data["expires_on"]
    if not current or (current.granted, current.expires_on) != (granted, expiry):
        BrowserPermissionAttestation.objects.create(
            account=account, action=action, granted=granted, recorded_by=request.user, expires_on=expiry,
        )
    messages.success(request, "Seller permission attestation saved." if granted else "Attestation withdrawn.")
    return redirect(redirect_to, pk=account.pk)


@require_POST
@never_cache
@transaction.atomic
def save_offerup_permission(request, pk):
    return save_permission(request, owned_account(request, pk, Channel.OFFERUP, lock=True),
                           OfferUpPermissionForm, "offerup_permission")


@require_POST
@never_cache
@transaction.atomic
def save_craigslist_permission(request, pk):
    return save_permission(request, owned_account(request, pk, Channel.CRAIGSLIST, lock=True),
                           CraigslistPermissionForm, "craigslist_permission")


@require_POST
@never_cache
@transaction.atomic
def save_facebook_permission(request, pk):
    return save_permission(request, owned_account(request, pk, Channel.FACEBOOK, lock=True),
                           FacebookPermissionForm, "facebook_permission")
