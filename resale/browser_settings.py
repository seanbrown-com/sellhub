from django import forms
from django.contrib import messages
from django.db import transaction
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from .drafts import CraigslistDetailsForm
from .models import BrowserWorkflowAccount, Channel
from .workflow_offerup import PrepareOfferUpForm, ReadbackLabels
from .workflow_viewer import craigslist_browser_enabled, live_viewer_allowed, offerup_browser_enabled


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


def integration_accounts(owner):
    return BrowserWorkflowAccount.objects.filter(owner=owner, marketplace__in=BROWSER_CHANNELS,
                                                 revoked_at__isnull=True).order_by("marketplace", "label")


def browser_integrations(owner):
    accounts = list(integration_accounts(owner).select_related("browser_session"))
    return [{"channel": channel, "label": channel.label, "enabled": enabled,
             "accounts": [{"account": account, "viewer_ready": live_viewer_allowed(account)}
                          for account in accounts if account.marketplace == channel]}
            for channel, enabled in ((Channel.CRAIGSLIST, craigslist_browser_enabled()),
                                     (Channel.OFFERUP, offerup_browser_enabled()))]


@never_cache
@require_http_methods(["GET", "POST"])
def listing_setup(request, pk):
    account = get_object_or_404(integration_accounts(request.user), pk=pk)
    form_class = CraigslistListingSetup if account.marketplace == Channel.CRAIGSLIST else OfferUpListingSetup
    saved_labels = account.offerup_form_labels
    form = form_class(request.POST if request.method == "POST" else None, initial={
        **saved_labels.get("form", {}), **saved_labels.get("readback", {}), **account.listing_defaults,
    })
    if request.method == "POST" and form.is_valid():
        with transaction.atomic():
            account = get_object_or_404(integration_accounts(request.user).select_for_update(), pk=pk)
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
