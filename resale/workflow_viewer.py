import json
import uuid
from base64 import b64decode, b64encode

import httpx
from deploy.craigslist_page import seller_fingerprint
from deploy.viewer_policy import profile_identity
from django.conf import settings
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import transaction
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters, sensitive_variables
from django.views.decorators.http import require_POST

from .assisted_marketplaces import HANDOFF
from .channels import GUIDED
from .models import (
    BrowserPermissionAttestation, BrowserWorkflowAccount, BrowserWorkflowSession, Channel, Item, Listing,
    ListingState, OperationKind, OperationState,
)
from .photo_manifest import file_payloads
from .providers.base import ProviderError
from .providers.facebook import available_for as facebook_available, managed_browser
from .workflow_capabilities import capabilities, has_attestation
from .workflow_sessions import DEMO_COOKIE, decrypt_session, demo_cookie, demo_identity_matches, save_session


class ViewerError(Exception):
    def __init__(self, message, *, code=""):
        super().__init__(message)
        self.code = code


def viewer_enabled():
    return bool(settings.BROWSER_VIEWER_URL and len(settings.BROWSER_VIEWER_KEY) >= 32)


def offerup_browser_enabled():
    return viewer_enabled() and settings.OFFERUP_VIEWER_ENABLED


def composer_browser_enabled():
    return viewer_enabled() and settings.COMPOSER_VIEWER_ENABLED


def composer_viewer_allowed(account):
    return (composer_browser_enabled() and account.marketplace in GUIDED and not account.revoked_at
            and has_attestation(account, "publish"))


def composer_listing(account, listing_id):
    if (not isinstance(listing_id, str) or not listing_id.isascii() or not listing_id.isdigit()
            or len(listing_id) > 18 or not composer_viewer_allowed(account)):
        raise Http404
    listing = get_object_or_404(
        Listing.objects.select_related("item", "draft").exclude(item__status__in=Item.FROZEN),
        pk=listing_id, item__owner=account.owner, channel=account.marketplace, state=ListingState.PENDING, remote_id="",
        operations__kind=OperationKind.PUBLISH, operations__state=OperationState.MANUAL,
        operations__key=HANDOFF + listing_id,
    )
    item, draft = listing.item, listing.draft
    if (not draft or not draft.approved_at or not item.approved_at or draft.revision != item.revision
            or draft.snapshot.get("approved_floor") != str(item.floor)):
        raise Http404
    return listing


def viewer_account(request, pk, *, lock=False):
    accounts = BrowserWorkflowAccount.objects.select_for_update() if lock else BrowserWorkflowAccount.objects
    account = get_object_or_404(accounts, pk=pk, owner=request.user)
    if account.marketplace == Channel.FACEBOOK:
        if managed_browser() and facebook_available(request.user) and not account.revoked_at and has_attestation(account, "inventory"):
            return account
        raise Http404
    if not viewer_enabled() or ("connect" not in capabilities(account)[1] and not live_viewer_allowed(account)):
        raise Http404
    return account


def offerup_viewer_allowed(account, action=None):
    actions = (action,) if action else BrowserPermissionAttestation.Action.values
    return (offerup_browser_enabled() and account.marketplace == Channel.OFFERUP
            and account.revoked_at is None and any(has_attestation(account, supported) for supported in actions))


def craigslist_browser_enabled():
    return viewer_enabled() and settings.CRAIGSLIST_VIEWER_ENABLED


def craigslist_viewer_allowed(account, action=None):
    actions = (action,) if action else ("publish", "end")
    return (craigslist_browser_enabled() and account.marketplace == Channel.CRAIGSLIST and not account.revoked_at
            and any(has_attestation(account, supported) for supported in actions))


def live_viewer_allowed(account):
    return offerup_viewer_allowed(account) or craigslist_viewer_allowed(account) or composer_viewer_allowed(account)


def current_viewer(request, marketplace):
    viewers = request.session.get("marketplace_viewers", {})
    if marketplace in GUIDED:
        return viewers.get(marketplace, {})
    return viewers.get(marketplace) or request.session.get("browser_viewer", {})


def viewer_id(request, account):
    current = current_viewer(request, account.marketplace)
    if current.get("account") != account.pk:
        raise Http404
    if account.marketplace in GUIDED and current.get("listing") != request.GET.get("listing"):
        raise Http404
    return current["id"]


@sensitive_variables("data", "response")
def viewer_request(key, action, data=None, *, facebook=False):
    url = settings.FACEBOOK_OPENTABS_URL if facebook else settings.BROWSER_VIEWER_URL
    token = settings.FACEBOOK_OPENTABS_TOKEN if facebook else settings.BROWSER_VIEWER_KEY
    try:
        response = httpx.post(
            f"{url.rstrip('/')}/viewers/{key}/{action}", json=data or {},
            headers={"Authorization": "Bearer " + token},
            timeout=httpx.Timeout(
                {"inbox": 52, "listingstatus": 42, "prepare": 42, "publish": 34, "readback": 28, "status": 28,
                 "sessionstatus": 4, "clstart": 50, "clfill": 30, "clphotos": 38, "clverify": 26, "clended": 26,
                 "clpublish": 26, "clstage": 51, "composerphotos": 19}.get(action, 16),
                connect=3,
            ), trust_env=False,
        )
        result = response.json()
    except (httpx.HTTPError, ValueError):
        raise ViewerError("The private browser viewer is unavailable.", code="viewer_unavailable") from None
    if not isinstance(result, dict):
        raise ViewerError("The private browser viewer returned an invalid response.")
    if response.status_code != 200:
        raise ViewerError(result.get("error") or "The private browser viewer rejected that request.",
                          code=result.get("code", "viewer_unavailable" if response.status_code >= 500 else ""))
    return result


def viewer_session_status(key, *, facebook=False):
    try:
        result = viewer_request(key, "sessionstatus", facebook=True) if facebook else viewer_request(key, "sessionstatus")
        return result.get("verified") is True
    except ViewerError:
        return None


def account_viewer_request(account, key, action, data=None):
    if account.marketplace == Channel.FACEBOOK:
        return viewer_request(key, action, data, facebook=True)
    if data is None:
        return viewer_request(key, action)
    return viewer_request(key, action, data)


@never_cache
def interactive_viewer(request, pk):
    account = viewer_account(request, pk)
    offerup = account.marketplace == Channel.OFFERUP
    craigslist = account.marketplace == Channel.CRAIGSLIST
    facebook = account.marketplace == Channel.FACEBOOK
    composer = account.marketplace in GUIDED
    listing_id = request.GET.get("listing") if composer else None
    listing = composer_listing(account, listing_id) if listing_id else None
    live = offerup or craigslist or facebook or composer
    current = current_viewer(request, account.marketplace)
    active = current.get("account") == account.pk and bool(current.get("id"))
    if composer:
        active = active and current.get("listing") == listing_id
    verified = (viewer_session_status(current["id"], facebook=True) if facebook
                else viewer_session_status(current["id"])) if live and active else None
    saved = getattr(account, "browser_session", None)
    now = timezone.now()
    return render(request, "resale/interactive_viewer.html", {
        "account": account, "active": active and (not live or verified is not None), "offerup": offerup,
        "craigslist": craigslist, "facebook": facebook, "composer": composer, "composer_listing": listing, "live": live,
        "composer_mapping": listing and all(account.listing_defaults.get(field) for field in ("title", "body", "price")),
        "viewer_verified": verified, "viewer_needs_resume": live and active and verified is None,
        "can_pick": offerup_viewer_allowed(account, "publish"),
        "can_resume": live and bool(saved and saved.remote_identity and saved.expires_at > now),
        "status_checks_until": (saved.status_checks_until if saved and saved.status_checks_until
                                and saved.status_checks_until > now else None),
    })


@require_POST
@never_cache
@sensitive_post_parameters("seller_email")
@sensitive_variables("data", "saved", "email")
def open_viewer(request, pk):
    account = viewer_account(request, pk)
    destination = reverse("interactive_viewer", args=[pk])
    listing_id = request.GET.get("listing") if account.marketplace in GUIDED else None
    if listing_id:
        listing_id = str(composer_listing(account, listing_id).pk)
        destination += f"?listing={listing_id}"
    profile = ""
    craigslist = ""
    saved = None
    if request.POST.get("resume") == "yes" and account.marketplace in {Channel.OFFERUP, Channel.CRAIGSLIST}:
        saved = BrowserWorkflowSession.objects.filter(account=account, expires_at__gt=timezone.now()).first()
        if not saved or not saved.remote_identity:
            messages.error(request, "The saved seller session expired. Sign in again.")
            return redirect("interactive_viewer", pk=pk)
        if account.marketplace == Channel.CRAIGSLIST:
            craigslist = saved.remote_identity
        else:
            profile = saved.remote_identity
    elif account.marketplace == Channel.OFFERUP:
        profile = profile_identity(request.POST.get("profile", ""))
        if not profile:
            messages.error(request, "Enter the public OfferUp profile URL for this seller.")
            return redirect("interactive_viewer", pk=pk)
    elif account.marketplace == Channel.CRAIGSLIST:
        craigslist = account.craigslist_identity
        if not craigslist:
            email = request.POST.get("seller_email", "").strip()
            try:
                validate_email(email)
            except ValidationError:
                messages.error(request, "Enter the email address of your Craigslist account.")
                return redirect("interactive_viewer", pk=pk)
            craigslist = seller_fingerprint(email)
    if craigslist and account.craigslist_identity and craigslist != account.craigslist_identity:
        messages.error(request, "This browser account is linked to a different Craigslist seller.")
        return redirect("interactive_viewer", pk=pk)
    if account.offerup_profile and profile != account.offerup_profile:
        messages.error(request, "This browser account is linked to a different OfferUp profile.")
        return redirect("interactive_viewer", pk=pk)
    try:
        start_viewer(request, account, profile=profile, craigslist=craigslist, saved=saved, listing_id=listing_id)
    except (ViewerError, ProviderError) as error:
        messages.error(request, str(error))
    return redirect(destination)


@sensitive_variables("data", "saved")
def start_viewer(request, account, *, profile="", craigslist="", saved=None, listing_id=None):
    facebook = account.marketplace == Channel.FACEBOOK
    composer = account.marketplace in GUIDED
    viewers = request.session.get("marketplace_viewers", {})
    old = viewers.pop(account.marketplace, None)
    legacy = request.session.get("browser_viewer", {})
    if not (facebook or composer) and not old and not viewers:
        old = legacy
    if old and old.get("id"):
        request.session["marketplace_viewers"] = viewers
        if legacy == old:
            request.session.pop("browser_viewer", None)
        try:
            account_viewer_request(account, old["id"], "close")
        except ViewerError:
            pass
    key = uuid.uuid4().hex
    if facebook:
        viewer_request(key, "start", {"account": account.pk}, facebook=True)
    elif composer:
        data = {"composer": account.marketplace}
    elif craigslist:
        data = {"craigslist_identity": craigslist}
    else:
        data = {"profile": profile} if profile else {"cookie": demo_cookie(account)}
    if not facebook:
        if saved:
            data["storage"] = decrypt_session(account, saved)
        viewer_request(key, "start", data)
    current = {"account": account.pk, "id": key, "profile": profile or craigslist}
    if composer:
        current["listing"] = listing_id
    viewers[account.marketplace] = current
    request.session["marketplace_viewers"] = viewers
    if not (facebook or composer):
        request.session["browser_viewer"] = current
    return key


@sensitive_variables("result", "saved")
def resume_saved_viewer(request, account):
    saved = account.browser_session
    identity = saved.remote_identity
    craigslist = account.marketplace == Channel.CRAIGSLIST
    if identity != (account.craigslist_identity if craigslist else account.offerup_profile):
        raise ProviderError("Verify this seller in the interactive browser before preparing listings.")
    current = current_viewer(request, account.marketplace)
    key = current.get("id") if current.get("account") == account.pk and current.get("profile") == identity else None
    status = viewer_session_status(key) if key else None
    if status is True:
        return
    if status is None:
        key = start_viewer(request, account, saved=saved, **{"craigslist" if craigslist else "profile": identity})
    result = viewer_request(key, "verify")
    if result.get("identity") != identity:
        raise ProviderError("The saved seller session could not be verified. Open the interactive browser to sign in.")


@never_cache
def viewer_frame(request, pk):
    account = viewer_account(request, pk)
    try:
        key = viewer_id(request, account)
        result = account_viewer_request(account, key, "frame")
        return HttpResponse(b64decode(result["image"]), content_type="image/jpeg")
    except ViewerError as error:
        return JsonResponse({"error": str(error), "code": error.code}, status=409)


@require_POST
@never_cache
@sensitive_variables("data", "result")
def viewer_control(request, pk):
    account = viewer_account(request, pk)
    key = viewer_id(request, account)
    try:
        if len(request.body) > 2048:
            raise ValueError
        data = json.loads(request.body)
        if not isinstance(data, dict) or data.get("action") not in (
            "click", "key", "text", "back", "scroll", "pick", "tab", "home", "composerfill", "composerphotos",
        ):
            raise ValueError
    except (ValueError, RecursionError):
        return JsonResponse({"error": "Invalid browser control."}, status=400)
    if data["action"] == "pick" and not offerup_viewer_allowed(account, "publish"):
        raise Http404
    try:
        payload = {field: value for field, value in data.items() if field != "action"}
        if data["action"] in {"composerfill", "composerphotos"}:
            listing = composer_listing(account, request.GET.get("listing"))
            snapshot = listing.draft.snapshot
            if data["action"] == "composerfill":
                field = payload.get("field")
                if field == "mapped":
                    fields = {name: {"value": snapshot[name], "label": account.listing_defaults.get(name)}
                              for name in ("title", "body", "price")}
                    payload = {"fields": fields}
                elif isinstance(field, str) and field in {"title", "body", "price"}:
                    payload = {"field": field, "value": snapshot[field]}
                else:
                    return JsonResponse({"error": "Choose an approved listing field."}, status=400)
            else:
                photos = file_payloads(listing.item, snapshot["photo_ids"], snapshot["photo_manifest"])
                payload = {"photos": [{"name": photo["name"], "buffer": b64encode(photo["buffer"]).decode()} for photo in photos]}
        result = account_viewer_request(account, key, data["action"], payload)
        if data["action"] == "pick":
            return JsonResponse({"label": result["label"]})
        return HttpResponse(b64decode(result["image"]), content_type="image/jpeg")
    except ViewerError as error:
        return JsonResponse({"error": str(error), "code": error.code}, status=409)
    except ProviderError as error:
        return JsonResponse({"error": str(error)}, status=409)


@require_POST
@never_cache
@sensitive_variables("state", "cookie", "result")
def save_viewer(request, pk):
    account = viewer_account(request, pk)
    if account.marketplace in GUIDED:
        raise Http404
    key = viewer_id(request, account)
    if account.marketplace == Channel.FACEBOOK:
        try:
            with transaction.atomic():
                account = viewer_account(request, pk, lock=True)
                viewer_request(key, "verify", {"seller": account.facebook_seller_id}, facebook=True)
        except ViewerError as error:
            messages.error(request, str(error))
            return redirect("interactive_viewer", pk=pk)
        close_viewer_session(request, account, remote=False)
        messages.success(request, "Facebook session saved. Link the seller and read inventory.")
        return redirect("facebook_inventory", pk=pk)
    try:
        result = viewer_request(key, "verify")
        state = result["storage"]
        profile = current_viewer(request, account.marketplace).get("profile", "")
        if account.marketplace in {Channel.OFFERUP, Channel.CRAIGSLIST}:
            if not profile or result.get("identity") != profile:
                raise ViewerError(f"The signed-in {account.get_marketplace_display()} seller did not match this account.")
        else:
            cookie = next((row for row in state["cookies"] if row["name"] == DEMO_COOKIE
                           and row["domain"] == "marketplace-demo.invalid" and row["secure"] and row["httpOnly"]), None)
            if not cookie or not demo_identity_matches(f'{DEMO_COOKIE}={cookie["value"]}', account):
                raise ViewerError("The browser session did not match the selected demo seller.")
        with transaction.atomic():
            account = viewer_account(request, pk, lock=True)
            if profile:
                field = "craigslist_identity" if account.marketplace == Channel.CRAIGSLIST else "offerup_profile"
                bound = getattr(account, field)
                if bound and bound != profile:
                    raise ViewerError("This browser account is linked to a different seller.")
                if not bound:
                    setattr(account, field, profile)
                    account.save(update_fields=[field])
            save_session(account, state, remote_identity=profile,
                         keep_for_status_checks=bool(profile and request.POST.get("keep_for_status_checks") == "on"))
    except (ViewerError, ProviderError) as error:
        messages.error(request, str(error))
        return redirect("interactive_viewer", pk=pk)
    if not profile:
        close_viewer_session(request, account)
    else:
        from .workflow_verification import resume_after_sign_in

        resume_after_sign_in(account)
    messages.success(request, "Seller browser session verified and saved.")
    return redirect("interactive_viewer", pk=pk) if profile else redirect("browser_accounts")


def close_viewer_session(request, account, *, remote=True):
    key = current_viewer(request, account.marketplace).get("id")
    viewers = request.session.get("marketplace_viewers", {})
    viewers.pop(account.marketplace, None)
    request.session["marketplace_viewers"] = viewers
    if request.session.get("browser_viewer", {}).get("id") == key:
        request.session.pop("browser_viewer", None)
    if key and remote:
        try:
            account_viewer_request(account, key, "close")
        except ViewerError:
            # The private viewer also reaps idle and expired contexts.
            pass


@require_POST
@never_cache
def close_viewer(request, pk):
    account = viewer_account(request, pk)
    viewer_id(request, account)
    close_viewer_session(request, account)
    if account.marketplace in {Channel.CRAIGSLIST, Channel.OFFERUP, Channel.FACEBOOK, *GUIDED}:
        return redirect("/connections/#browser-integrations")
    return redirect("browser_accounts")
