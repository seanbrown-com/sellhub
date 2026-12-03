import hashlib
import uuid
from datetime import timedelta

from deploy.offerup_inbox import MAX_MESSAGES, MAX_THREADS, stable_id
from django.conf import settings
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.views.decorators.debug import sensitive_variables

from .models import (
    BrowserInboxConfig, BrowserWorkflowAccount, BrowserWorkflowSession, Channel, Listing, Message, Operation, OperationKind,
    OperationState, Thread,
)
from .operations import IN_PROGRESS, assert_lease, enqueue, finish
from .providers.base import ProviderError
from .providers.offerup import OfferUpAuthError
from .workflow_offerup_direct import direct_offerup
from .workflow_sessions import decrypt_session
from .workflow_viewer import ViewerError, offerup_viewer_allowed, viewer_request


SYNC_INTERVAL = timedelta(minutes=30)
READ_BACKOFF = timedelta(hours=1)


def inbox_session(account, profile):
    if not offerup_viewer_allowed(account, "inbox"):
        raise ViewerError("OfferUp inbox read permission is required.", code="permission_required")
    session = BrowserWorkflowSession.objects.filter(account=account, expires_at__gt=timezone.now(),
                                                    remote_identity=profile).first()
    if not session:
        raise ViewerError("Reconnect the verified OfferUp profile before syncing messages.", code="auth_expired")
    return session


def queue_inbox(config):
    """The caller holds the config row lock."""
    now = timezone.now()
    if config.state == "rate_limited" and config.next_sync_at and config.next_sync_at > now:
        return None
    if Operation.objects.filter(browser_account=config.account, kind=OperationKind.BROWSER_INBOX).filter(
        state__in=IN_PROGRESS,
    ).exists() or Operation.objects.filter(browser_account=config.account, kind=OperationKind.BROWSER_INBOX,
                                           created_at__gte=now - timedelta(minutes=1)).exists():
        return None
    inbox_session(config.account, config.profile)
    op = enqueue(config.account.owner, OperationKind.BROWSER_INBOX, f"browser-inbox:{config.pk}:{uuid.uuid4().hex}",
                 browser_account=config.account, payload={"config": config.pk, "mapping_revision": config.revision})
    config.next_sync_at = now + SYNC_INTERVAL
    config.state, config.notice = "queued", ""
    config.save(update_fields=["next_sync_at", "state", "notice"])
    return op


def queue_due_inboxes():
    if not settings.OFFERUP_VIEWER_ENABLED:
        return
    now = timezone.now()
    ids = BrowserInboxConfig.objects.filter(next_sync_at__lte=now, account__revoked_at__isnull=True).order_by(
        "next_sync_at",
    ).values_list("pk", "account_id")[:20]
    for pk, account_id in list(ids):
        with transaction.atomic():
            account = BrowserWorkflowAccount.objects.select_for_update().get(pk=account_id)
            config = BrowserInboxConfig.objects.select_for_update().filter(pk=pk, next_sync_at__lte=now).first()
            if not config:
                continue
            config.account = account
            try:
                queue_inbox(config)
            except ViewerError as error:
                pause_inbox(config, error)


def pause_inbox(config, error):
    if error.code == "site_rate_limit":
        config.state, config.next_sync_at = "rate_limited", timezone.now() + READ_BACKOFF
    elif error.code == "viewer_unavailable":
        config.state, config.next_sync_at = "retry_scheduled", timezone.now() + SYNC_INTERVAL
    else:
        config.state, config.next_sync_at = "paused", None
    config.notice = str(error)[:240]
    config.save(update_fields=["state", "next_sync_at", "notice"])


@sensitive_variables("records", "conversation", "entry", "body")
def save_browser_messages(account, records):
    if not isinstance(records, list) or len(records) > MAX_THREADS:
        raise ProviderError("OfferUp returned an invalid inbox result.")
    seen = set()
    for conversation in records:
        if not isinstance(conversation, dict):
            raise ProviderError("OfferUp returned an invalid conversation.")
        identifier = conversation.get("id")
        subject = conversation.get("subject")
        entries = conversation.get("messages")
        if (not stable_id(identifier) or identifier in seen or not isinstance(subject, str) or not subject.strip()
                or not isinstance(entries, list) or not 1 <= len(entries) <= MAX_MESSAGES):
            raise ProviderError("OfferUp returned an invalid conversation.")
        seen.add(identifier)
        key = hashlib.sha256(identifier.encode()).hexdigest()
        validated = {}
        for entry in entries:
            if not isinstance(entry, dict) or not isinstance(entry.get("sent_at"), str):
                raise ProviderError("OfferUp returned an invalid message.")
            remote_id, body = entry.get("id"), entry.get("body")
            try:
                sent_at = parse_datetime(entry["sent_at"])
            except ValueError:
                sent_at = None
            if (not stable_id(remote_id) or remote_id in validated or not isinstance(body, str)
                    or sent_at is None or timezone.is_naive(sent_at)):
                raise ProviderError("OfferUp returned an invalid message.")
            validated[remote_id] = {"body": body[:10000], "sent_at": sent_at}
        latest = max(row["sent_at"] for row in validated.values())
        public_id = conversation.get("listing_id")
        listing = Listing.objects.filter(browser_account=account, item__owner=account.owner, remote_id=public_id).first() if public_id else None
        thread, _ = Thread.objects.get_or_create(browser_account=account, remote_key=key,
                                                 defaults={"subject": subject[:240], "updated_at": latest, "listing": listing})
        if listing and thread.listing_id is None:
            thread.listing = listing
            thread.save(update_fields=["listing"])
        for remote_id, fields in validated.items():
            Message.objects.update_or_create(thread=thread, remote_id=remote_id, defaults=fields)
        if latest >= thread.updated_at:
            thread.subject = subject[:240]
            thread.updated_at = latest
            thread.save(update_fields=["subject", "updated_at"])


@sensitive_variables("result", "session", "records")
def run_browser_inbox(op):
    account = op.browser_account
    if not account or account.owner_id != op.owner_id or account.marketplace != Channel.OFFERUP:
        return finish(op, OperationState.CANCELED, "This browser inbox does not belong to the current owner.")
    config = BrowserInboxConfig.objects.filter(pk=op.payload.get("config"), account=account,
                                               revision=op.payload.get("mapping_revision")).first()
    if not config or config.next_sync_at is None:
        return finish(op, OperationState.CANCELED, "The inbox mapping changed or sync was paused.")
    try:
        session = inbox_session(account, config.profile)
        if config.mapping.get("method") == "direct":
            with direct_offerup(account, "inbox") as client:
                if client.profile != config.profile:
                    raise OfferUpAuthError("OfferUp’s direct inbox is connected to another seller.")
                result = {"conversations": client.inbox()}
        else:
            result = viewer_request(uuid.uuid4().hex, "inbox", {
                "profile": config.profile, "mapping": config.mapping, "storage": decrypt_session(account, session),
            })
    except ProviderError as error:
        result = None
        if error.status == 429:
            code = "site_rate_limit"
        elif isinstance(error, OfferUpAuthError):
            code = "auth_expired"
        else:
            code = "viewer_unavailable" if error.retryable else "inbox_mapping_changed"
        failure = ViewerError(str(error), code=code)
    except ViewerError as error:
        result, failure = None, error
    with transaction.atomic():
        account = BrowserWorkflowAccount.objects.select_for_update().get(pk=account.pk)
        current = BrowserInboxConfig.objects.select_for_update().get(pk=config.pk)
        assert_lease(Operation.objects.select_for_update().get(pk=op.pk), op)
        if current.revision != config.revision or current.next_sync_at is None:
            return finish(op, OperationState.CANCELED, "The inbox mapping changed or sync was paused.")
        try:
            inbox_session(account, config.profile)
            if result is None:
                raise failure
            with transaction.atomic():
                save_browser_messages(account, result.get("conversations"))
        except (ViewerError, ProviderError) as error:
            pause_inbox(current, error if isinstance(error, ViewerError) else ViewerError(str(error)))
            return finish(op, OperationState.MANUAL, current.notice)
        current.last_synced_at = timezone.now()
        current.state, current.notice = "synced", ""
        current.save(update_fields=["last_synced_at", "state", "notice"])
        return finish(op, OperationState.VERIFIED, "OfferUp inbox read completed.")
