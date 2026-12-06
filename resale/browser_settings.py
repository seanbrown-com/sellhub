from django import forms
from django.contrib import messages
from django.db import transaction
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from .drafts import CraigslistDetailsForm, FacebookListingFields
from .channels import GUIDED
from .models import BrowserWorkflowAccount, Channel
from .providers.facebook import available_for as facebook_available, managed_browser
from .workflow_offerup import PrepareOfferUpForm, ReadbackLabels
from .workflow_viewer import composer_browser_enabled, composer_viewer_allowed, craigslist_browser_enabled, live_viewer_allowed, offerup_browser_enabled


BROWSER_CHANNELS = (Channel.CRAIGSLIST, Channel.OFFERUP)


class CraigslistListingSetup(CraigslistDetailsForm):
    category = forms.CharField(max_length=120, required=False, label="Craigslist category label")
    local_market = forms.CharField(max_length=120, required=False, label="Local Craigslist market")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in ("manufacturer", "model_number", "dimensions", "condition_code"):
            del self.fields[field]


class OfferUpListingSetup(PrepareOfferUpForm, ReadbackLabels):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for name in ReadbackLabels.base_fields:
            self.fields[name].required = False
            self.fields[name].help_text = "Optional. Enter the exact label to verify published listings automatically."


class ComposerListingSetup(forms.Form):
    title = forms.CharField(max_length=120, label="Title field label")
    body = forms.CharField(max_length=120, label="Description field label")
    price = forms.CharField(max_length=120, label="Price field label")

    def clean(self):
        data = super().clean()
        if len(set(data.values())) != len(data):
            raise forms.ValidationError("Use a different label for each field.")
        return data


def integration_accounts(owner):
    return BrowserWorkflowAccount.objects.filter(owner=owner, marketplace__in=BROWSER_CHANNELS,
                                                 revoked_at__isnull=True).order_by("marketplace", "label")


def facebook_integration(owner):
    from .workflow_facebook import publishing_account, seller_accounts

    if not facebook_available(owner):
        return None
    accounts = list(seller_accounts(owner).order_by("label", "pk"))
    return {"accounts": accounts, "publishing_account": publishing_account(owner), "managed_browser": managed_browser()}


def browser_integrations(owner):
    accounts = list(integration_accounts(owner).select_related("browser_session"))
    return [{"channel": channel, "label": channel.label, "enabled": enabled,
             "accounts": [{"account": account, "viewer_ready": live_viewer_allowed(account)}
                          for account in accounts if account.marketplace == channel]}
            for channel, enabled in ((Channel.CRAIGSLIST, craigslist_browser_enabled()),
                                     (Channel.OFFERUP, offerup_browser_enabled()))]


def composer_accounts(owner):
    if not composer_browser_enabled():
        return []
    accounts = BrowserWorkflowAccount.objects.filter(owner=owner, marketplace__in=GUIDED, revoked_at__isnull=True)
    return [account for account in accounts.order_by("label", "pk") if composer_viewer_allowed(account)]


@never_cache
@require_http_methods(["GET", "POST"])
def listing_setup(request, pk):
    channels = (*BROWSER_CHANNELS, Channel.FACEBOOK) if facebook_available(request.user) else BROWSER_CHANNELS
    if composer_browser_enabled():
        channels = (*channels, *GUIDED)
    accounts = BrowserWorkflowAccount.objects.filter(owner=request.user, marketplace__in=channels, revoked_at__isnull=True)
    account = get_object_or_404(accounts, pk=pk)
    if account.marketplace in GUIDED and not composer_viewer_allowed(account):
        raise Http404
    form_class = {Channel.CRAIGSLIST: CraigslistListingSetup, Channel.OFFERUP: OfferUpListingSetup,
                  Channel.FACEBOOK: FacebookListingFields}.get(account.marketplace, ComposerListingSetup)
    saved_labels = account.offerup_form_labels
    form = form_class(request.POST if request.method == "POST" else None, initial={
        **saved_labels.get("form", {}), **saved_labels.get("readback", {}), **account.listing_defaults,
    })
    if request.method == "POST" and form.is_valid():
        with transaction.atomic():
            account = get_object_or_404(accounts.select_for_update(), pk=pk)
            account.listing_defaults = form.cleaned_data
            account.save(update_fields=["listing_defaults"])
        messages.success(request, "Listing setup saved.")
        return redirect("browser_listing_setup", pk=pk)
    return render(request, "resale/browser_listing_setup.html", {"account": account, "form": form})


@never_cache
def browser_setup(request, pk):
    account = get_object_or_404(integration_accounts(request.user), pk=pk)
    if account.marketplace != Channel.OFFERUP:
        raise Http404
    return render(request, "resale/browser_setup.html", {"account": account, "viewer_ready": live_viewer_allowed(account)})
