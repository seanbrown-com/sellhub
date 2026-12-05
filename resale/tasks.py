import logging
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from time import sleep

from celery import shared_task
from django.conf import settings
from django.db import OperationalError, connections, transaction
from django.utils import timezone

from .credentials import access_token
from .inbox import retrieve, save_inbox
from .inventory import review_values
from .media import marketplace_photos
from .models import Analysis, Channel, Comparable, Connection, Operation, OperationKind, OperationState, PriceSnapshot
from .openai_config import api_key_for, configuration_for
from .operations import (
    Freeze, IN_PROGRESS, MAX_ATTEMPTS, Superseded, assert_lease, claim, due, enqueue, finish, guard,
    locked, remember_id,
)
from .pricing import (
    ACTIVE_LOW_STRATEGY, collect, has_photo_identity, initialize_listing_prices, profile_for, update_evidence,
)
from .owned_inventory import read_owned_inventory
from .providers.base import Observation, ProviderError
from .providers.ebay import Ebay
from .providers.etsy import Etsy
from .providers.reverb import Reverb
from .recognition import identify
from .workflow_demo import run_demo
from .workflow_lifecycle import connect_demo, end_demo, publish_demo
from .workflow_inventory import inventory_values
from .workflow_inbox import queue_due_inboxes, run_browser_inbox
from .workflow_facebook import inventory_read as read_facebook_inventory, run_end as end_facebook, run_publish as publish_facebook
from .workflow_offerup_direct import read_seller_inventory as read_offerup_inventory, run_listing_action as run_offerup_action
from .workflow_recording import record_demo
from .workflow_sessions import purge_expired_browser_data
from .workflow_verification import is_browser_check, retry_or_review, run_check, schedule_checks
from .models import ListingState as LS

logger = logging.getLogger(__name__)
ADAPTERS = {Channel.EBAY: Ebay, Channel.REVERB: Reverb, Channel.ETSY: Etsy}
local_dispatcher = ThreadPoolExecutor(max_workers=1, thread_name_prefix="sellhub-dev-jobs")


def pending(op, message, observation=None):
    if op.attempts < MAX_ATTEMPTS:
        return finish(op, OperationState.PENDING, message, observation, LS.PENDING if op.listing_id else None)
    return finish(op, OperationState.MANUAL if op.listing_id else OperationState.FAILED,
                  message + " Check the marketplace before trying again.", observation,
                  LS.MANUAL if op.listing_id else None)


def observe(op, provider, data):
    listing = op.listing
    remote_id = listing.remote_id or provider.find(data["remote_sku"])
    return provider.read(remote_id, data) if remote_id else Observation()


def publish(op, provider, data):
    if op.write_checkpoint:
        observation = observe(op, provider, data)
        if observation.state in {LS.ACTIVE, LS.ENDED, LS.SOLD}:
            return finish(op, OperationState.VERIFIED, observation=observation, listing_state=observation.state)
        return pending(op, "Previous publication could not be verified.", observation)
    if op.item.frozen:
        raise Freeze
    write = partial(guard, op)
    photos = partial(marketplace_photos, op.listing.draft)
    remote_id = provider.create(data, write, photos)
    remember_id(op, remote_id)
    observation = provider.read(remote_id, data)
    if observation.state != LS.DRAFT:
        return pending(op, "Provider did not confirm the expected remote draft.", observation)
    provider.prepare(remote_id, data, write, photos)
    provider.activate(remote_id, data, write)
    observation = provider.read(remote_id, data)
    if observation.state not in {LS.ACTIVE, LS.SOLD}:
        return pending(op, "Publication was requested. Waiting for remote readback.", observation)
    finish(op, OperationState.VERIFIED, observation=observation, listing_state=observation.state)


def end(op, provider, data):
    observation = observe(op, provider, data)
    if observation.state in {LS.ENDED, LS.SOLD} or (observation.state == LS.DRAFT and observation.remote_id):
        # A read-back draft is unavailable to buyers. A completed withdrawal can leave a reusable draft.
        state = LS.ENDED if observation.state == LS.DRAFT else observation.state
        return finish(op, OperationState.VERIFIED, observation=observation, listing_state=state)
    if observation.state != LS.ACTIVE:
        return pending(op, "Marketplace listing state is unknown.", observation)
    if op.write_checkpoint:
        return pending(op, "Marketplace still reports this listing active after the end request.", observation)
    if not op.listing.remote_id:
        remember_id(op, observation.remote_id)
    provider.end(observation.remote_id, data, partial(guard, op))
    result = provider.read(observation.remote_id, data)
    if result.state in {LS.ENDED, LS.DRAFT, LS.SOLD}:
        return finish(op, OperationState.VERIFIED, observation=result,
                      listing_state=LS.ENDED if result.state == LS.DRAFT else result.state)
    pending(op, "End was requested. Marketplace removal is still unverified.", result)


def sync(op, provider, data):
    result = observe(op, provider, data)
    if result.state == LS.UNKNOWN:
        return pending(op, "Marketplace listing state is unknown.", result)
    state = result.state
    if state == LS.DRAFT and (op.item.frozen or op.listing.operations.filter(kind=OperationKind.END).exists()):
        state = LS.ENDED
    finish(op, OperationState.VERIFIED, observation=result, listing_state=state)
    if state in {LS.ENDED, LS.SOLD}:
        op.listing.operations.filter(kind=OperationKind.END, state__in=[OperationState.MANUAL, OperationState.FAILED]).update(
            state=OperationState.VERIFIED, message="Marketplace confirmed this listing is unavailable.")


def listing_task(op):
    listing = op.listing
    provider = ADAPTERS[listing.channel](listing.connection, access_token(listing.connection))
    data = listing.draft.snapshot
    {OperationKind.PUBLISH: publish, OperationKind.END: end, OperationKind.SYNC: sync}[op.kind](op, provider, data)


def item_task(op):
    if op.item is None or op.item.frozen:
        return finish(op, OperationState.CANCELED, "Item changed before this job started.")
    if op.item.revision != op.revision and (op.kind != OperationKind.RESEARCH or not Operation.objects.filter(
            pk=op.pk, revision=op.item.revision).exists()):
        return finish(op, OperationState.CANCELED, "Item changed before this job started.")
    if op.kind == OperationKind.ANALYZE:
        config = configuration_for(op.owner)
        if config.daily_limit <= 0:
            return finish(op, OperationState.CANCELED, "OpenAI photo analysis is paused in Settings.")
        result = identify(list(op.item.photos.all()), api_key=api_key_for(config), model=config.model)
    else:
        profile = op.payload.get("profile") or profile_for(review_values(op.item))
        result = collect(profile, configuration_for(op.owner))
    with transaction.atomic():
        item, current = locked(op.pk)
        assert_lease(current, op)
        if item is None or item.revision != current.revision or item.frozen:
            return finish(op, OperationState.CANCELED, "Item changed while this job was running.")
        if op.kind == OperationKind.ANALYZE:
            proposal, hashes = result
            analysis = Analysis.objects.create(item=item, revision=op.revision, model=config.model,
                                               photo_hashes=hashes, proposal=proposal)
            profile = profile_for(review_values(item, proposal))
            existing = item.operations.filter(kind=OperationKind.RESEARCH, revision=item.revision,
                                              state__in=IN_PROGRESS, payload__profile=profile)
            if has_photo_identity(profile) and not existing.exists() and not item.price_snapshots.filter(
                    revision=item.revision, research_profile=profile).exists():
                enqueue(item.owner, OperationKind.RESEARCH, f"photo-prices:{analysis.pk}", item=item,
                        payload={"profile": profile})
                if settings.CELERY_TASK_ALWAYS_EAGER:
                    notify_worker()
            return finish(op, OperationState.VERIFIED, "Photo observations ready for owner review.")
        if not item.approved_at:
            latest = item.analyses.filter(revision=item.revision).order_by("-pk").first()
            if not latest or profile != profile_for(review_values(item, latest.proposal)):
                return finish(op, OperationState.CANCELED, "The photo identification changed during this search.")
        records, notes, completed = result
        snapshot, _ = PriceSnapshot.objects.get_or_create(item=item, revision=current.revision)
        if snapshot.research_profile and snapshot.research_profile != profile:
            snapshot.comparables.exclude(provider="owner").delete()
            if not item.approved_at and snapshot.strategy == ACTIVE_LOW_STRATEGY:
                snapshot.ask = snapshot.floor = None
                snapshot.strategy = ""
        retrieved = []
        for data in records:
            key = {field: data.pop(field) for field in ("provider", "source_id")}
            comparable, created = Comparable.objects.get_or_create(snapshot=snapshot, **key, defaults=data)
            if not created and any(getattr(comparable, field) != value for field, value in data.items()):
                for field, value in data.items():
                    setattr(comparable, field, value)
                comparable.included = comparable.reviewed = False
                comparable.retrieved_at = timezone.now()
                comparable.save()
            retrieved.append(comparable)
        update_evidence(snapshot)
        snapshot.research_notes = notes
        snapshot.research_profile = profile
        snapshot.save(update_fields=["research_notes", "research_profile", "ask", "floor", "strategy", "updated_at"])
        if not completed:
            return finish(op, OperationState.FAILED, "No pricing source completed this search.")
        initialize_listing_prices(item, snapshot, retrieved)
        message = ("Price search complete. Review the linked listings." if records
                   else "Price search complete. No usable comparable prices were found.")
        finish(op, OperationState.VERIFIED, message)


def handle_error(op, error, browser_channel):
    if is_browser_check(op, browser_channel) or (
        browser_channel == Channel.FACEBOOK and op.kind == OperationKind.PUBLISH and op.write_checkpoint
    ):
        return retry_or_review(op, str(error))
    if op.listing_id:
        if op.kind == OperationKind.PUBLISH and not op.write_checkpoint and not error.retryable:
            if "already exists" not in str(error):
                return finish(op, OperationState.FAILED, str(error), listing_state=LS.CANCELED)
        if error.retryable or error.status in {401, 404} or op.write_checkpoint:
            return pending(op, str(error))
        return finish(op, OperationState.MANUAL, str(error), listing_state=LS.MANUAL)
    if error.retryable and op.kind != OperationKind.ANALYZE:
        return pending(op, str(error))
    return finish(op, OperationState.FAILED, str(error))


@shared_task
def run_operation(op_id):
    op = claim(op_id)
    if not op:
        return
    browser_channel = op.browser_account.marketplace if op.browser_account_id else None
    try:
        try:
            if op.kind == OperationKind.PUBLISH and browser_channel == Channel.FACEBOOK:
                publish_facebook(op)
            elif is_browser_check(op, browser_channel):
                run_check(op)
            elif op.kind == OperationKind.END and browser_channel == Channel.FACEBOOK:
                end_facebook(op)
            elif op.kind == OperationKind.OFFERUP_ACTION or (op.kind == OperationKind.END and browser_channel == Channel.OFFERUP):
                run_offerup_action(op)
            elif op.listing_id:
                listing_task(op)
            elif op.kind == OperationKind.OWNED_INVENTORY:
                if browser_channel == Channel.FACEBOOK:
                    read_facebook_inventory(op)
                elif browser_channel == Channel.OFFERUP:
                    read_offerup_inventory(op)
                else:
                    read_owned_inventory(op)
            elif op.kind == OperationKind.INBOX:
                connection = Connection.objects.get(pk=op.payload["connection"], owner=op.owner,
                                                    channel=Channel.EBAY)
                save_inbox(connection, retrieve(connection, access_token(connection)))
                finish(op, OperationState.VERIFIED, "eBay inbox refreshed.")
            elif op.kind == OperationKind.BROWSER_INBOX:
                run_browser_inbox(op)
            elif op.kind == OperationKind.WORKFLOW_TEST:
                version = op.workflow_version
                if not version or version.definition.owner_id != op.owner_id or op.item_id:
                    raise ProviderError("The browser workflow test could not be authorized.")
                snapshot = op.payload.get("inventory")
                values = inventory_values(op.owner_id, snapshot) if snapshot else None
                passed, steps = run_demo(version, op.payload.get("fixture"), values=values,
                                         upload_scenario=op.payload.get("upload_scenario", "ready"))
                finish(op, OperationState.VERIFIED if passed else OperationState.FAILED,
                       "Demo dry run passed. No listing was submitted." if passed else "Demo dry run stopped at a failed step.",
                       result=steps)
            elif op.kind == OperationKind.DEMO_PUBLISH:
                publish_demo(op)
            elif op.kind == OperationKind.DEMO_END:
                end_demo(op)
            elif op.kind in (OperationKind.DEMO_OPEN, OperationKind.DEMO_LOGIN):
                connect_demo(op)
            elif op.kind == OperationKind.DEMO_RECORD:
                record_demo(op)
            else:
                item_task(op)
        except Freeze:
            if op.write_checkpoint:
                finish(op, OperationState.CANCELED, "Sale blocked further publication writes.",
                       listing_state=LS.UNKNOWN)
            else:
                finish(op, OperationState.CANCELED, "Sale blocked publication before any remote write.",
                       listing_state=LS.CANCELED)
        except ProviderError as error:
            handle_error(op, error, browser_channel)
        except Exception as error:
            logger.error("Operation %s failed with %s", op.pk, type(error).__name__)
            handle_error(op, ProviderError("Job could not finish. Review the saved status.",
                                           retryable=bool(op.write_checkpoint)), browser_channel)
    except Superseded:
        return


@shared_task
def dispatch_due():
    ready = list(Operation.objects.filter(due(timezone.now())).order_by("created_at").values_list("pk", flat=True)[:100])
    for op_id in ready:
        run_operation.delay(str(op_id))


@shared_task
def schedule_browser_inboxes():
    queue_due_inboxes()


@shared_task
def schedule_browser_verifications():
    schedule_checks()


@shared_task
def cleanup_browser_data():
    purge_expired_browser_data()


def notify_worker():
    def dispatch():
        try:
            dispatch_due.delay()
        except Exception as error:
            logger.warning("Queue unavailable (%s). Scheduled dispatch will recover persisted jobs.",
                           type(error).__name__)

    if settings.CELERY_TASK_ALWAYS_EAGER:
        def dispatch_local():
            # SQLite's shared-cache locks can be reported immediately while a request finishes reading.
            try:
                for delay in (0.10, 0.25, 0.50, None):
                    try:
                        dispatch_due.delay()
                        return
                    except OperationalError as error:
                        code = getattr(error.__cause__, "sqlite_errorcode", 0) & 0xFF
                        if delay is None or code not in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
                            raise
                        connections.close_all()
                        sleep(delay)
            except Exception as error:
                logger.warning("Local job dispatch failed (%s).", type(error).__name__)
            finally:
                connections.close_all()

        transaction.on_commit(lambda: local_dispatcher.submit(dispatch_local))
    elif not settings.DEBUG:
        transaction.on_commit(dispatch)
