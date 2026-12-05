"""Durable read-back for browser marketplace publications and seller inventory."""
import re
import uuid
from datetime import timedelta
from decimal import Decimal

from deploy.offerup_page import listing_identity
from deploy.viewer_policy import craigslist_public_url
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables

from .models import (
    BrowserWorkflowAccount, BrowserWorkflowSession, Channel, Item, ItemStatus, Listing, ListingState,
    Operation, OperationKind, OperationState,
)
from .operations import IN_PROGRESS, MAX_ATTEMPTS, assert_lease, end_job, enqueue, finish, locked, refresh_item
from .providers.base import Observation, ProviderError
from .workflow_sessions import decrypt_session
from .workflow_viewer import (
    ViewerError, craigslist_viewer_allowed, offerup_viewer_allowed, viewer_request,
)


POST_KEYS = {
    Channel.CRAIGSLIST: "craigslist-browser-post:",
    Channel.OFFERUP: "offerup-browser-post:",
}
MANAGED = (*POST_KEYS, Channel.FACEBOOK)
UNRESOLVED_POST = (*IN_PROGRESS, OperationState.MANUAL)
CHECK_INTERVAL = timedelta(days=1)
CLOSED_OBSERVATIONS = {"expired", "removed", ListingState.ENDED, ListingState.SOLD}
CONFIRMED_OBSERVATIONS = CLOSED_OBSERVATIONS | {ListingState.ACTIVE, "suspended"}


class SellerReconnect(ProviderError):
    pass


def resume_after_sign_in(account):
    from .tasks import notify_worker

    changed = Operation.objects.filter(
        browser_account=account, kind__in=[OperationKind.PUBLISH, OperationKind.SYNC],
        state=OperationState.MANUAL, payload__result__reason="seller_session",
    ).update(state=OperationState.PENDING, next_at=timezone.now(), attempts=0)
    if changed:
        notify_worker()


def standalone_posts():
    keys = Q()
    for prefix in POST_KEYS.values():
        keys |= Q(key__startswith=prefix)
    return Operation.objects.filter(keys, kind=OperationKind.PUBLISH, browser_account__isnull=False,
                                    item__isnull=False, listing__isnull=True).exclude(write_checkpoint="")


def is_browser_check(op, channel):
    if op.kind == OperationKind.SYNC:
        return channel in MANAGED
    return op.kind == OperationKind.PUBLISH and channel in POST_KEYS and op.key.startswith(POST_KEYS[channel])


def permitted(account, *, publishing=False):
    if account.marketplace == Channel.FACEBOOK:
        from .workflow_facebook import permitted as facebook_permitted

        return facebook_permitted(account, "publish" if publishing else "inventory")
    allowed = {Channel.CRAIGSLIST: craigslist_viewer_allowed, Channel.OFFERUP: offerup_viewer_allowed}.get(
        account.marketplace,
    )
    if not allowed:
        return False
    actions = ("publish",) if publishing else ("publish", "end", "inventory")
    return any(allowed(account, action) for action in actions)


def schedule_after_submit(operation, receipt=None):
    """Persist a receipt when available and wake the read-only job immediately."""
    from .tasks import notify_worker

    Operation.objects.filter(pk=operation.pk, state=OperationState.PENDING, attempts=operation.attempts).update(
        payload={**operation.payload, **(receipt or {})}, lease_until=None, next_at=timezone.now(),
    )
    notify_worker()


def retry_or_review(op, message):
    if op.attempts < MAX_ATTEMPTS:
        retry_at = timezone.now() + timedelta(seconds=30 * 2 ** (op.attempts - 1))
        state = ListingState.PENDING if op.kind == OperationKind.PUBLISH and op.listing_id else None
        return finish(op, OperationState.PENDING, message, listing_state=state, retry_at=retry_at)
    state = ListingState.PENDING if op.kind == OperationKind.PUBLISH and op.listing_id else None
    return finish(op, OperationState.MANUAL, message, listing_state=state)


def approved_submission(op, item, account):
    # The draft's approved snapshot survives a missing HTTP response or browser tab.
    from .workflow_craigslist import approved_values
    from .workflow_offerup import checked_draft

    prefix = POST_KEYS[account.marketplace]
    draft_id = op.key.removeprefix(prefix)
    draft = item.drafts.filter(pk=draft_id, channel=account.marketplace, revision=op.revision).first() if draft_id.isdigit() else None
    if not draft:
        raise ProviderError("The approved marketplace draft could not be located.")
    draft.item = item
    values = approved_values(draft, reconcile=True) if account.marketplace == Channel.CRAIGSLIST else checked_draft(
        draft, reconcile_post=True,
    )
    return draft, values


def saved_session(account, op, *, publishing):
    if account.owner_id != op.owner_id or not permitted(account, publishing=publishing):
        raise ProviderError("Review the browser marketplace account and its permissions before verifying.")
    now = timezone.now()
    session = BrowserWorkflowSession.objects.filter(account=account).filter(
        Q(expires_at__gt=now) | Q(status_checks_until__gt=now),
    ).first()
    expected = account.craigslist_identity if account.marketplace == Channel.CRAIGSLIST else account.offerup_profile
    original = op.payload.get("profile", expected)
    if not session or not expected or expected != session.remote_identity or expected != original:
        raise SellerReconnect("Reconnect and verify the original seller in Settings, then check the listing again.")
    return session


@sensitive_variables("session")
def viewer_observation(op, account, target, *, publishing):
    session = saved_session(account, op, publishing=publishing)
    result = viewer_request(uuid.uuid4().hex, "listingstatus", {
        "marketplace": account.marketplace, "identity": session.remote_identity,
        "storage": decrypt_session(account, session), "target": target,
    })
    remote_id, url, state = result.get("remote_id", ""), result.get("url", ""), result.get("state")
    if not isinstance(remote_id, str) or not isinstance(url, str):
        return None
    valid = (re.fullmatch(r"\d{5,20}", remote_id) and craigslist_public_url(url) == url
             if account.marketplace == Channel.CRAIGSLIST else remote_id and listing_identity(url) == remote_id)
    if (not valid or state not in CONFIRMED_OBSERVATIONS
            or (target.get("remote_id") and target["remote_id"] != remote_id)):
        return None
    return Observation(remote_id, state, url)


def persist_check(op, account, observation, *, draft=None, price=None):
    with transaction.atomic():
        item, current = locked(op.pk)
        assert_lease(current, op)
        seller = BrowserWorkflowAccount.objects.select_for_update().get(pk=account.pk, owner_id=item.owner_id)
        if seller.revoked_at or not permitted(seller, publishing=op.kind == OperationKind.PUBLISH):
            raise ProviderError("The seller permission changed during verification.")
        if draft:
            current_draft, values = approved_submission(current, item, seller)
            if current_draft.pk != draft.pk or Decimal(values["price"]) != price:
                raise ProviderError("The approved submission changed during verification.")
            listing = Listing.objects.create(
                item=item, draft=draft, channel=seller.marketplace, browser_account=seller, price=price,
                state=ListingState.PENDING,
            )
            current.listing = listing
            current.save(update_fields=["listing"])
            if account.marketplace == Channel.OFFERUP and current.payload.get("form"):
                profile = current.payload.get("profile")
                previous = seller.offerup_form_labels if seller.offerup_form_labels.get("profile") == profile else {}
                seller.offerup_form_labels = {**previous, "profile": profile, "form": current.payload["form"]}
                seller.save(update_fields=["offerup_form_labels"])
        elif op.kind == OperationKind.SYNC:
            listing = current.listing
            if (listing.state not in {ListingState.ACTIVE, ListingState.PENDING, ListingState.UNKNOWN, ListingState.MANUAL}
                    or listing.browser_account_id != seller.pk or listing.remote_id != observation.remote_id):
                return finish(op, OperationState.CANCELED, "The listing changed during verification.")
        else:
            listing = current.listing
        state = (ListingState.SOLD if observation.state == ListingState.SOLD else
                 ListingState.ENDED if observation.state in CLOSED_OBSERVATIONS else
                 ListingState.MANUAL if observation.state == "suspended" else ListingState.ACTIVE)
        label = Channel(seller.marketplace).label
        observed_label = dict(Listing._meta.get_field("observed_state").choices)[observation.state].lower()
        message = f"{label} shows this listing as {observed_label}."
        finish(op, OperationState.VERIFIED, message, observation, state)
        if op.kind == OperationKind.SYNC and listing.state == ListingState.PENDING:
            listing.operations.filter(kind=OperationKind.PUBLISH, state=OperationState.MANUAL).update(
                state=OperationState.VERIFIED, message=message,
            )
        listing.refresh_from_db()
        if (state == ListingState.ACTIVE and listing.state == ListingState.ACTIVE
                and item.status in {ItemStatus.SOLD_PENDING, ItemStatus.SOLD_CLOSED}):
            end_job(item, listing, item.sales.filter(canceled_at__isnull=True).first())
            refresh_item(item)


def run_check(op):
    account = op.browser_account
    label = Channel(account.marketplace).label
    try:
        if op.kind == OperationKind.SYNC and op.listing.state not in {ListingState.ACTIVE, ListingState.PENDING}:
            return finish(op, OperationState.CANCELED, "The listing changed before verification started.")
        if op.kind == OperationKind.PUBLISH and not op.listing_id:
            draft, values = approved_submission(op, op.item, account)
            target = {key: values[key] for key in ("title", "description", "price")}
            target.update({key: op.payload[key] for key in ("remote_id", "url") if op.payload.get(key)})
            if not (target.get("remote_id") or target.get("url")):
                target["submitted_at"] = op.payload.get("submitted_at", op.created_at.isoformat())
            observed = viewer_observation(op, account, target, publishing=True)
            if observed:
                return persist_check(op, account, observed, draft=draft, price=Decimal(values["price"]))
        elif account.marketplace == Channel.FACEBOOK:
            from .workflow_facebook import selling_observation

            observed = selling_observation(op)
            if observed:
                return persist_check(op, account, observed)
        else:
            observed = viewer_observation(op, account, {"remote_id": op.listing.remote_id, "url": op.listing.url},
                                          publishing=False)
            if observed:
                return persist_check(op, account, observed)
    except SellerReconnect as error:
        return finish(op, OperationState.MANUAL, str(error), result={"reason": "seller_session"})
    except ViewerError as error:
        if error.code in {"auth_expired", "account_challenge"}:
            return finish(op, OperationState.MANUAL, str(error), result={"reason": "seller_session"})
        return retry_or_review(op, str(error))
    except ProviderError as error:
        return retry_or_review(op, str(error))
    except IntegrityError:
        return finish(op, OperationState.MANUAL, f"This {label} listing is already linked. Review the listings in Sell Hub.")
    return retry_or_review(op, f"{label} has not confirmed the exact listing's status. Check the seller dashboard if needed.")


@transaction.atomic
def queue_check(listing, *, automatic=False):
    item = Item.objects.select_for_update().get(pk=listing.item_id)
    current = item.listings.get(pk=listing.pk)
    if (not current.remote_id or current.state not in {ListingState.ACTIVE, ListingState.PENDING}
            or not current.browser_account_id or current.channel not in MANAGED
            or current.browser_account.marketplace != current.channel
            or current.operations.filter(state__in=IN_PROGRESS).exists()):
        return None
    if automatic:
        cutoff = timezone.now() - CHECK_INTERVAL
        if ((current.last_verified_at and current.last_verified_at > cutoff)
                or current.operations.filter(kind=OperationKind.SYNC, created_at__gt=cutoff).exists()):
            return None
    return enqueue(item.owner, OperationKind.SYNC, f"browser-status:{current.pk}:{uuid.uuid4().hex}",
                   item=item, listing=current, browser_account=current.browser_account)


def schedule_checks():
    now = timezone.now()
    # Resume older submissions saved before read-back jobs were scheduled.
    standalone_posts().filter(state=OperationState.PENDING, next_at__isnull=True).filter(
        Q(lease_until__isnull=True) | Q(lease_until__lte=now),
    ).update(next_at=now)
    cutoff = now - CHECK_INTERVAL
    checking = Operation.objects.filter(kind=OperationKind.SYNC, created_at__gt=cutoff, listing__isnull=False)
    due = Listing.objects.filter(channel__in=MANAGED, browser_account__revoked_at__isnull=True,
                                 browser_account__isnull=False, state__in=[ListingState.ACTIVE, ListingState.PENDING]).filter(
        Q(last_verified_at__isnull=True) | Q(last_verified_at__lte=cutoff),
    ).exclude(remote_id="").exclude(pk__in=checking.values("listing_id")).exclude(
        pk__in=Operation.objects.filter(state__in=IN_PROGRESS, listing__isnull=False).values("listing_id"),
    )
    for listing in due.order_by("last_verified_at", "pk")[:30]:
        queue_check(listing, automatic=True)
