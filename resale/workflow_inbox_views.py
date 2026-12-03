from urllib.parse import urlsplit

from deploy.offerup_inbox import data_attribute, inbox_url
from django import forms
from django.contrib import messages
from django.db import transaction
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from .models import BrowserInboxConfig, BrowserWorkflowSession
from .tasks import notify_worker
from .workflow_inbox import queue_inbox
from .workflow_permission_views import owned_offerup_account
from .workflow_viewer import ViewerError, offerup_viewer_allowed


class InboxMappingForm(forms.Form):
    inbox_url = forms.URLField(assume_scheme="https", max_length=280, label="OfferUp inbox URL")
    thread_url_prefix = forms.URLField(assume_scheme="https", max_length=280, label="Conversation URL prefix",
                                      help_text="Use the path shared by conversation URLs, up to their individual ID.")
    heading = forms.CharField(max_length=100, label="Inbox heading")
    profile_label = forms.CharField(max_length=100, label="Your profile link text in the inbox header")
    empty_text = forms.CharField(max_length=100, label="Empty inbox text")
    threads = forms.CharField(max_length=45, label="Stable ID attribute on conversation links")
    messages = forms.CharField(max_length=45, label="Stable ID attribute on message rows")
    message_text = forms.CharField(max_length=45, label="Attribute on visible message text")

    def clean(self):
        values = super().clean()
        index, prefix = (values.get(name) for name in ("inbox_url", "thread_url_prefix"))
        if (not inbox_url(index) or not inbox_url(prefix)
                or urlsplit(index).hostname != urlsplit(prefix).hostname):
            raise forms.ValidationError("Use the matching OfferUp HTTPS inbox and conversation URLs without query strings.")
        for name in ("threads", "messages", "message_text"):
            if not data_attribute(values.get(name)):
                self.add_error(name, "Use a data attribute name from the inbox markup.")
        return values


def setup_page(request, account, config, form=None):
    return render(request, "resale/offerup_inbox.html", {
        "account": account, "config": config, "form": form or InboxMappingForm(initial=config.mapping if config else {}),
        "permitted": offerup_viewer_allowed(account, "inbox"),
    }, status=400 if form and form.errors else 200)


@never_cache
@require_http_methods(["GET", "POST"])
def offerup_inbox(request, pk):
    account = owned_offerup_account(request, pk)
    if request.method == "GET":
        return setup_page(request, account, BrowserInboxConfig.objects.filter(account=account).first())
    action = request.POST.get("action")
    with transaction.atomic():
        account = owned_offerup_account(request, pk, lock=True)
        config = BrowserInboxConfig.objects.select_for_update().filter(account=account).first()
        if action == "pause" and config:
            config.next_sync_at, config.state, config.notice = None, "paused", "Sync paused."
            config.revision += 1
            config.save(update_fields=["next_sync_at", "state", "notice", "revision"])
        else:
            try:
                if not offerup_viewer_allowed(account, "inbox"):
                    raise ViewerError("Record the inbox read permission under OfferUp browser permissions.")
                if config and config.state == "rate_limited" and config.next_sync_at > timezone.now():
                    raise ViewerError("OfferUp requested a cooldown. Wait for the scheduled sync.")
                if action in {"save", "direct"}:
                    mapping = {**(config.mapping if config else {}), "method": "direct"}
                    if action == "save":
                        form = InboxMappingForm(request.POST)
                        if not form.is_valid():
                            return setup_page(request, account, config, form)
                        mapping = form.cleaned_data
                    session = BrowserWorkflowSession.objects.filter(account=account, expires_at__gt=timezone.now()).exclude(
                        remote_identity="",
                    ).first()
                    if not session:
                        raise ViewerError("Connect and verify this OfferUp account before saving its inbox.")
                    if config and config.profile != session.remote_identity:
                        raise ViewerError("The signed-in profile changed. Use a separate browser account for that profile.")
                    if config:
                        config.mapping = mapping
                        config.revision += 1
                    else:
                        config = BrowserInboxConfig(account=account, mapping=mapping, profile=session.remote_identity)
                    config.next_sync_at, config.state, config.notice = timezone.now(), "configured", ""
                    config.save()
                elif action != "sync" or not config:
                    raise ViewerError("Save the inbox mapping first.")
                if queue_inbox(config):
                    notify_worker()
                    messages.success(request, "OfferUp inbox sync queued.")
                else:
                    messages.info(request, "A sync recently ran or is already in progress.")
            except ViewerError as error:
                messages.error(request, str(error))
    return redirect("offerup_inbox", pk=pk)
