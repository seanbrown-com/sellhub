"""Private Playwright viewer for Sell Hub seller accounts."""
import asyncio
import hmac
import json
import os
import re
import secrets
import threading
import time
from base64 import b64encode
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urljoin, urlsplit

from playwright.async_api import Error as PlaywrightError, async_playwright

from .craigslist_page import (
    CraigslistPageError, add_photos, advance_to_review, dashboard, fill_details, open_posting_form, posting_images, posting_map,
    posting_status, review_publish_button, submit_review,
    verify_listing as craigslist_verify,
)
from .offerup_inbox import extract_inbox
from .offerup_page import (
    OfferUpPageError, check_page, check_post_button, listing_identity, open_posting_dialog, pick_form_label, prepare_listing, submit_listing, verify_listing,
    my_items_status, signed_in_profile, verify_status,
)
from .seller_composer import ComposerError, SellerComposer
from .viewer_policy import (
    CRAIGSLIST_ACCOUNT, OFFERUP_HOME, SELLER_COMPOSERS, composer_host, craigslist_url, https_hostname,
    offerup_status_query, offerup_upload_host, offerup_url, profile_identity, seller_page,
)

DEMO_VIEWPORT = {"width": 800, "height": 480}
OFFERUP_VIEWPORT = {"width": 1440, "height": 900}
DEMO_ORIGIN = "https://marketplace-demo.invalid"
SIGNIN_URL = DEMO_ORIGIN + "/viewer/sign-in"
IDENTITY_URL = DEMO_ORIGIN + "/viewer/seller"
MAX_VIEWERS = 2
IDLE_SECONDS = 180
LIFETIME_SECONDS = 600
PHOTO_TYPES = {"image/jpeg", "image/png", "image/webp"}
PHOTO_TRANSFER_SECONDS = 90
KEYS = {"Tab", "Shift+Tab", "Enter", "Escape", "Backspace", "Delete", "ArrowUp", "ArrowDown", "ArrowLeft",
        "ArrowRight", "Home", "End", "Space"}
SIGNIN = """<!doctype html><meta charset="utf-8"><title>Demo seller sign-in</title>
<style>body{max-width:32rem;margin:3rem auto;font:18px system-ui;color:#173f2a}
form{display:grid;gap:.6rem}input,button{font:inherit;padding:.6rem}</style>
<h1>Demo seller sign-in</h1><p>Type demo-seller in the field and sign in.</p>
<form method="post"><label for="seller">Seller</label><input id="seller" name="seller" autocomplete="off">
<button type="submit">Sign in</button></form>"""


def offerup_verification_surface(url):
    if not offerup_url(url):
        return ""
    parts = urlsplit(url)
    if parts.hostname not in {"offerup.com", "www.offerup.com"}:
        return ""
    return {"": "account menu", "/accounts": "Account Settings", "/accounts/settings": "Account Settings"}.get(
        parts.path.removesuffix("/"), "",
    )


class ViewerError(Exception):
    pass


def photo_request_matches(request, page):
    if page is None or request.is_navigation_request():
        return False
    try:
        if request.frame != page.main_frame or https_hostname(request.frame.url) not in {"offerup.com", "www.offerup.com"}:
            return False
    except PlaywrightError:
        return False
    if request.method == "OPTIONS":
        return request.headers.get("access-control-request-method", "").upper() == "PUT"
    content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    return request.method == "PUT" and content_type in PHOTO_TYPES


class PhotoTransfer:
    def __init__(self, page):
        self.page = page
        self.until = time.monotonic() + PHOTO_TRANSFER_SECONDS
        self.failures = {}

    def record(self, request, reason):
        host = https_hostname(request.url)
        if host and photo_request_matches(request, self.page) and len(self.failures) < 4:
            self.failures.setdefault(host, reason)

    def response(self, response):
        if response.status >= 400:
            self.record(response.request, f"returned HTTP {response.status}")

    def request_failed(self, request):
        self.record(request, "failed in the browser network")

    def summary(self):
        return " ".join(f"Photo transfer to {host} {reason}." for host, reason in self.failures.items())


class Viewer:
    def __init__(self, context, page, cookie, profile, craigslist_identity="", marketplace=""):
        self.context = context
        self.page = page
        self.main_tab = page
        self.new_tab = None
        self.cookie = cookie
        self.profile = profile
        self.craigslist_identity = craigslist_identity
        self.composer = SellerComposer(marketplace) if marketplace else None
        if self.composer:
            self.composer.bind(page)
        self.craigslist_preparation = None
        self.craigslist_stage_retry = None
        self.listing_review = None
        self.verified = False
        self.read_only = False
        self.prepared = None
        self.photo_transfer = None
        self.resume_after = 0
        self.started = self.touched = time.monotonic()
        self.lock = asyncio.Lock()
        if profile or craigslist_identity or self.composer:
            context.on("page", self.remember_tab)

    def expired(self):
        now = time.monotonic()
        return now - self.touched >= IDLE_SECONDS or now - self.started >= LIFETIME_SECONDS

    def require_offerup_verification(self):
        if not self.profile or not self.verified:
            raise OfferUpPageError(
                "Verify this browser first. On OfferUp home or Account Settings, click Verify and save session in Sell Hub.",
                "viewer_verification_required",
            )

    async def remember_tab(self, page):
        async with self.lock:
            if page.is_closed():
                return
            if self.composer:
                self.composer.bind(page)
            previous = self.new_tab
            if previous is self.page and not previous.is_closed():
                await page.close()
            else:
                self.new_tab = page
                if previous and not previous.is_closed():
                    await previous.close()

    async def select_tab(self, name):
        if not (self.profile or self.craigslist_identity or self.composer) or name not in ("main", "new"):
            raise ViewerError("Choose the main tab or the new tab.")
        target = self.main_tab if name == "main" else self.new_tab
        if not target or target.is_closed():
            raise ViewerError("That tab isn't open. Open the link in the marketplace first.")
        try:
            matches = craigslist_url if self.craigslist_identity else offerup_url
            if self.composer:
                matches = lambda url: seller_page(self.composer.marketplace, url)
            await target.wait_for_url(matches, wait_until="domcontentloaded", timeout=5_000)
        except PlaywrightError:
            raise ViewerError("That tab didn't load a marketplace page.") from None
        self.page = target

    async def read_offerup_account(self):
        if time.monotonic() < self.resume_after:
            raise ViewerError("Wait at least one minute after an OfferUp rate limit.")
        self.read_only = True
        page = None
        try:
            # Load the server-rendered account state with the current browser session.
            # The page event handler runs after the viewer lock is released.
            page = await self.context.new_page()
            return await signed_in_profile(page)
        except PlaywrightError:
            raise ViewerError("OfferUp did not finish loading for account verification. Try again.") from None
        except OfferUpPageError as error:
            if error.code == "site_rate_limit":
                self.resume_after = time.monotonic() + 60
            elif error.code == "account_profile":
                raise ViewerError(str(error)) from None
            raise
        finally:
            try:
                if page is not None:
                    await page.close()
            finally:
                self.read_only = False

    async def verify_offerup(self):
        self.verified = False
        page = self.page
        if page.is_closed() or offerup_verification_surface(page.url) != "Account Settings":
            page = self.main_tab
        verification_url = page.url
        surface = offerup_verification_surface(verification_url) if not page.is_closed() else ""
        if not surface:
            raise ViewerError("Return to OfferUp home or open Account Settings, then verify there.")

        signed_out = page.get_by_role("heading", name=re.compile(r"^Log in to access this page$", re.IGNORECASE))
        if await signed_out.filter(visible=True).count():
            raise ViewerError("Sign in to OfferUp before verifying your browser session.")

        name = re.compile(r"^View Public Profile$", re.IGNORECASE)
        option = page.get_by_role("link", name=name).filter(visible=True)
        if not await option.count():
            option = page.get_by_role("menuitem", name=name).filter(visible=True)
        count = await option.count()
        if count > 1:
            raise ViewerError("OfferUp shows multiple View Public Profile links. Close the account menu and try again.")

        href = await option.get_attribute("href") if count else None
        if count and not href:
            links = option.locator("a[href]")
            if await links.count() == 1:
                href = await links.get_attribute("href")
        identity = (profile_identity(urljoin(verification_url, href)) if href else await self.read_offerup_account())
        if not identity:
            raise ViewerError(f"Sell Hub could not read a public profile URL from OfferUp's {surface}.")
        if identity != self.profile:
            raise ViewerError("The signed-in OfferUp profile differs from the profile registered in Sell Hub.")
        storage = await self.context.storage_state()
        if page.is_closed() or page.url != verification_url:
            raise ViewerError("The OfferUp page changed during verification. Return to OfferUp home and try again.")
        self.verified = True
        return {"identity": identity, "storage": storage}

    async def handle(self, route):
        request = route.request
        if self.composer:
            if (composer_host(self.composer.marketplace, https_hostname(request.url))
                    and (not request.is_navigation_request() or seller_page(self.composer.marketplace, request.url))):
                await route.continue_()
            else:
                await route.abort()
        elif self.craigslist_identity:
            if craigslist_url(request.url) and (not self.read_only or request.method in {"GET", "HEAD", "OPTIONS"}):
                await route.continue_()
            else:
                await route.abort()
        elif self.profile:
            if offerup_url(request.url) and (not self.read_only or request.method in {"GET", "HEAD", "OPTIONS"}):
                await route.continue_()
            else:
                transfer = self.photo_transfer
                media_page = self.prepared[1] if self.prepared else None
                if transfer and time.monotonic() < transfer.until:
                    media_page = transfer.page
                host = https_hostname(request.url)
                if (host and host == offerup_upload_host() and self.verified and not self.read_only and not self.expired()
                        and photo_request_matches(request, media_page)):
                    await route.continue_()
                    return
                if transfer and time.monotonic() < transfer.until and not offerup_url(request.url):
                    transfer.record(request, "was blocked by the Sell Hub viewer")
                await route.abort()
        elif request.url == SIGNIN_URL and request.method == "GET":
            await route.fulfill(content_type="text/html; charset=utf-8", body=SIGNIN)
        elif request.url == SIGNIN_URL and request.method == "POST":
            if parse_qs(request.post_data or "", max_num_fields=1) != {"seller": ["demo-seller"]}:
                await route.fulfill(content_type="text/html; charset=utf-8", body=SIGNIN)
                return
            await route.fulfill(content_type="text/html", body="<h1>Sign-in received</h1>",
                                headers={"Set-Cookie": self.cookie})
        elif request.url == IDENTITY_URL and request.method == "GET":
            header = await request.header_value("cookie") or ""
            if self.cookie.split(";", 1)[0] in header.split("; "):
                await route.fulfill(content_type="text/html", body="<h1>Demo seller verified</h1>")
            else:
                await route.fulfill(status=403, content_type="text/html", body="<h1>Sign in first</h1>")
        else:
            await route.abort()

    async def with_photo_transfer(self, callback, *args):
        page = self.page
        transfer = PhotoTransfer(page)
        on_response, on_request_failed = transfer.response, transfer.request_failed
        self.photo_transfer = transfer
        page.on("response", on_response)
        page.on("requestfailed", on_request_failed)
        try:
            return await callback(page, *args)
        except OfferUpPageError as error:
            if transfer.failures:
                raise OfferUpPageError(f"{error} {transfer.summary()}", error.code) from None
            raise
        finally:
            page.remove_listener("response", on_response)
            page.remove_listener("requestfailed", on_request_failed)

    async def craigslist_command(self, action, data):
        if not self.craigslist_identity or (action != "verify" and not self.verified):
            raise CraigslistPageError("Verify the Craigslist seller session first.")
        resume_stage = False
        paused_step = posting_map(self.page).or_(posting_images(self.page))
        if action in {"clstart", "clstage"}:
            signature = (data["draft"], data["subarea"], data["category"], self.page)
            resume_stage = (action == "clstage" and self.craigslist_stage_retry == (signature, self.page.url, data["values"])
                            and bool(await paused_step.count()))
            if not resume_stage and self.craigslist_preparation != (signature, self.page.url):
                self.craigslist_preparation = None
                self.craigslist_stage_retry = None
                await open_posting_form(self.page, self.craigslist_identity, data["subarea"], data["category"])
                self.craigslist_preparation = (signature, self.page.url)
                if action == "clstart":
                    await fill_details(self.page, data["values"], reply_options=True)
                    return {}
        self.read_only = True
        check = await self.context.new_page()
        try:
            if action in {"clverify", "clended"}:
                public = await self.context.new_page()
                try:
                    if action == "clverify":
                        return await craigslist_verify(check, public, self.craigslist_identity, data["url"],
                                                       title=data["title"], price=data["price"])
                    return await craigslist_verify(check, public, self.craigslist_identity, data["url"],
                                                   remote_id=data.get("remote_id", ""))
                finally:
                    await public.close()
            await dashboard(check, self.craigslist_identity)
        finally:
            self.read_only = False
            await check.close()
        if action == "verify":
            self.verified = True
            return {"identity": self.craigslist_identity, "storage": await self.context.storage_state()}
        if action in {"clstart", "clfill", "clstage"} and not resume_stage:
            await fill_details(self.page, data["values"], reply_options=action != "clfill" or data.get("reply_options") is True)
            if action == "clfill" and data.get("draft"):
                signature = (data["draft"], data["subarea"], data["category"], self.page)
                self.craigslist_preparation = (signature, self.page.url)
        elif action == "clphotos":
            await add_photos(self.page, data["photos"])
        if action == "clstage":
            self.craigslist_stage_retry = None
            try:
                await advance_to_review(self.page, data["values"], data["photos"])
            except CraigslistPageError:
                if not self.page.is_closed() and await paused_step.count():
                    self.craigslist_stage_retry = (signature, self.page.url, data["values"])
                raise
        return {}

    async def review_image(self):
        return await self.page.screenshot(type="jpeg", quality=70, full_page=True, scale="css",
                                          animations="disabled", caret="hide", timeout=6_000)

    async def capture_listing_review(self, data):
        if not self.verified:
            raise ViewerError("Verify the seller session before capturing a listing preview.")
        if not (craigslist_url(self.page.url) if self.craigslist_identity else offerup_url(self.page.url)):
            raise ViewerError("Open the listing in the seller browser before capturing its preview.")
        try:
            await self.validate_listing_review(data)
        except (ViewerError, CraigslistPageError, OfferUpPageError) as error:
            message = str(error)
        else:
            message = ""
        image = await self.review_image()
        token = secrets.token_urlsafe(24)
        self.listing_review = (token, self.page, self.page.url, image, data, message)
        return {"review": token, "ready": not message, "message": message}

    async def validate_listing_review(self, data):
        if self.craigslist_identity:
            signature = self.craigslist_preparation[0] if self.craigslist_preparation else ()
            if not signature or signature[0] != data.get("draft") or signature[-1] is not self.page:
                raise ViewerError("Prepare this Craigslist item in the viewer first.")
            await review_publish_button(self.page, data["values"], data["photo_count"])
        elif self.profile and self.prepared and self.prepared[:2] == (data.get("token"), self.page):
            await check_post_button(self.page, *self.prepared[2:])
        else:
            raise ViewerError("Fill this approved listing and add its photos in the viewer first.")

    async def checked_listing_review(self, token):
        review = self.listing_review
        if (not review or review[:3] != (token, self.page, self.page.url) or not self.verified
                or await self.review_image() != review[3]):
            raise ViewerError("The marketplace preview changed. Capture it again before publishing.")
        if review[5]:
            raise ViewerError(review[5])
        return review

    async def command(self, action, data):
        async with self.lock:
            if self.expired():
                raise ViewerError("This browser session expired.")
            if action != "frame":
                self.touched = time.monotonic()
            if self.page.is_closed() and action not in {"tab", "home"} and not (action == "verify" and self.profile):
                raise ViewerError("This tab was closed. Choose another tab or restart the browser.")
            if action in {"click", "pick"}:
                x, y = data.get("x"), data.get("y")
                viewport = self.page.viewport_size
                if (type(x) is not int or type(y) is not int
                        or not viewport or not 0 <= x < viewport["width"] or not 0 <= y < viewport["height"]):
                    raise ViewerError("Choose a point within the browser.")
                if action == "pick":
                    self.require_offerup_verification()
                    return {"label": await pick_form_label(self.page, x, y)}
                await self.page.mouse.click(x, y)
            elif action == "key":
                key = data.get("key")
                if not isinstance(key, str) or key not in KEYS:
                    raise ViewerError("This key is unavailable.")
                await self.page.keyboard.press(key)
            elif action == "text":
                value = data.get("text")
                if not isinstance(value, str) or not 1 <= len(value) <= 320 or not value.isprintable():
                    raise ViewerError("Enter up to 320 printable characters.")
                await self.page.keyboard.insert_text(value)
            elif action == "verify":
                if self.craigslist_identity:
                    self.verified = False
                    return await self.craigslist_command(action, data)
                if self.profile:
                    return await self.verify_offerup()
                await self.page.goto(IDENTITY_URL, wait_until="domcontentloaded", timeout=6_000)
                if await self.page.get_by_role("heading", name="Demo seller verified", exact=True).count() != 1:
                    await self.page.goto(SIGNIN_URL, wait_until="domcontentloaded", timeout=6_000)
                    raise ViewerError("Sign in to the demo seller before saving the session.")
                return {"storage": await self.context.storage_state()}
            elif action == "back":
                await self.page.go_back(wait_until="domcontentloaded", timeout=8_000)
            elif action == "tab":
                await self.select_tab(data.get("name"))
            elif action == "home" and (self.profile or self.craigslist_identity or self.composer):
                if self.main_tab.is_closed():
                    raise ViewerError("The main tab was closed. Reopen or resume the viewer.")
                home = CRAIGSLIST_ACCOUNT if self.craigslist_identity else OFFERUP_HOME
                if self.composer:
                    home = SELLER_COMPOSERS[self.composer.marketplace]
                await self.main_tab.goto(home, wait_until="domcontentloaded", timeout=10_000)
                self.page = self.main_tab
            elif action == "scroll":
                amount = data.get("delta")
                if type(amount) is not int or amount not in (-400, 400):
                    raise ViewerError("Choose a scroll direction.")
                await self.page.mouse.wheel(0, amount)
            elif action in {"clstart", "clstage", "clfill", "clphotos", "clverify", "clended"}:
                return await self.craigslist_command(action, data)
            elif action == "capturereview":
                return await self.capture_listing_review(data)
            elif action == "composerfill" and self.composer:
                if "fields" in data:
                    await self.composer.fill_mapped(self.page, data["fields"])
                else:
                    await self.composer.fill(self.page, data.get("field"), data.get("value"))
            elif action == "composerphotos" and self.composer:
                await self.composer.upload(self.page, data.get("photos"))
            elif action == "reviewimage":
                if not self.listing_review or self.listing_review[0] != data.get("review"):
                    raise ViewerError("Capture the current listing preview again.")
                return {"image": b64encode(self.listing_review[3]).decode()}
            elif action == "checkreview":
                await self.checked_listing_review(data.get("review"))
                return {}
            elif action == "clpublish":
                if not self.craigslist_identity:
                    raise ViewerError("Open the verified Craigslist seller browser.")
                review = await self.checked_listing_review(data.get("review"))
                self.read_only = True
                check = await self.context.new_page()
                try:
                    await dashboard(check, self.craigslist_identity)
                finally:
                    self.read_only = False
                    await check.close()
                self.listing_review = None
                return await submit_review(self.page, review[4]["values"], review[4]["photo_count"])
            elif action == "prepare":
                self.require_offerup_verification()
                self.prepared = None
                if data.get("open_post") is True:
                    await open_posting_dialog(self.page, data["labels"])
                location = await self.with_photo_transfer(
                    prepare_listing, data["values"], data["labels"], data["photos"],
                    data.get("location"), data.get("location_zip", ""),
                )
                token = secrets.token_urlsafe(24)
                self.prepared = (token, self.page, data["values"], data["labels"], len(data["photos"]), location)
                return {"token": token, "location": location}
            elif action == "publish":
                if data.get("review"):
                    await self.checked_listing_review(data["review"])
                if (not self.profile or not self.verified or not self.prepared
                        or self.prepared[:2] != (data.get("token"), self.page)):
                    raise OfferUpPageError("Fill the approved draft in this OfferUp viewer first.", "post_not_attempted")
                try:
                    identity = await self.read_offerup_account()
                except (ViewerError, OfferUpPageError) as error:
                    raise OfferUpPageError(str(error), "post_not_attempted") from None
                if identity != self.profile:
                    self.verified = False
                    raise OfferUpPageError("The signed-in OfferUp seller changed. Verify the correct account before posting.",
                                           "post_not_attempted")
                prepared, self.prepared = self.prepared, None
                try:
                    return await self.with_photo_transfer(submit_listing, *prepared[2:])
                except OfferUpPageError as error:
                    if error.code == "post_not_attempted":
                        self.prepared = prepared
                    raise
            elif action in {"readback", "status", "showlisting"}:
                self.require_offerup_verification()
                if time.monotonic() < self.resume_after:
                    raise OfferUpPageError("Wait at least one minute after an OfferUp rate limit.", "site_rate_limit")
                self.read_only = True
                try:
                    if action == "showlisting":
                        remote_id = data["remote_id"]
                        url = OFFERUP_HOME + "item/detail/" + remote_id
                        if listing_identity(url) != remote_id:
                            raise ViewerError("Invalid OfferUp listing ID.")
                        await self.page.goto(url, wait_until="domcontentloaded", timeout=10_000)
                        return {}
                    if action == "status":
                        return await verify_status(self.page, self.profile, **data)
                    return await verify_listing(self.page, self.profile, data["title"], data["price"],
                                                data["seller_label"], data["price_label"])
                except OfferUpPageError as error:
                    if error.code == "site_rate_limit":
                        self.resume_after = time.monotonic() + 60
                    elif error.code in {"auth_expired", "account_challenge"}:
                        self.verified = False
                    raise
                finally:
                    self.read_only = False
            elif action != "frame":
                raise ViewerError("Unknown browser command.")
            image = await self.page.screenshot(type="jpeg", quality=70, scale="css", timeout=6_000)
            return {"image": b64encode(image).decode()}


class ViewerService:
    def __init__(self, browser):
        self.browser = browser
        self.viewers = {}
        self.lock = asyncio.Lock()
        self.inbox_lock = asyncio.Lock()
        self.status_lock = asyncio.Lock()

    async def read_inbox(self, data):
        if self.inbox_lock.locked():
            raise OfferUpPageError("The private inbox reader is busy. A later sync will retry.", "viewer_unavailable")
        async with self.inbox_lock:
            profile = data["profile"]
            proxy = os.environ.get("OFFERUP_VIEWER_PROXY", "")
            if not proxy or not profile or profile_identity(profile) != profile:
                raise ViewerError("The private OfferUp inbox reader is unavailable.")
            context = await self.browser.new_context(
                service_workers="block", accept_downloads=False, storage_state=data["storage"],
                proxy={"server": proxy},
            )

            async def only_reads(route):
                if offerup_url(route.request.url) and route.request.method in {"GET", "HEAD", "OPTIONS"}:
                    await route.continue_()
                else:
                    await route.abort()

            async def close_socket(socket):
                await socket.close()

            try:
                await context.route("**/*", only_reads)
                await context.route_web_socket("**/*", close_socket)
                page = await context.new_page()
                page.set_default_timeout(1_500)
                return {"conversations": await extract_inbox(page, profile, data["mapping"])}
            finally:
                await context.close()

    async def listing_status(self, data):
        if self.status_lock.locked():
            raise ViewerError("The private listing verifier is busy. The check will retry.")
        async with self.status_lock:
            marketplace, identity = data["marketplace"], data["identity"]
            if marketplace == "craigslist" and re.fullmatch(r"[a-f0-9]{64}", identity):
                proxy = os.environ.get("CRAIGSLIST_VIEWER_PROXY")
                allowed, read_status = craigslist_url, posting_status
            elif marketplace == "offerup" and identity and profile_identity(identity) == identity:
                proxy = os.environ.get("OFFERUP_VIEWER_PROXY")
                allowed, read_status = offerup_url, my_items_status
            else:
                raise ViewerError("The saved seller binding could not be verified.")
            if not proxy:
                raise ViewerError("The private marketplace browser is unavailable.")
            context = await self.browser.new_context(
                service_workers="block", accept_downloads=False, storage_state=data["storage"],
                viewport=OFFERUP_VIEWPORT, proxy={"server": proxy},
            )

            async def only_reads(route):
                request = route.request
                query = (marketplace == "offerup" and request.method == "POST"
                         and offerup_status_query(request.url, request.post_data))
                if allowed(request.url) and (request.method in {"GET", "HEAD", "OPTIONS"} or query):
                    await route.continue_()
                else:
                    await route.abort()

            async def close_socket(socket):
                await socket.close()

            try:
                await context.route("**/*", only_reads)
                await context.route_web_socket("**/*", close_socket)
                page = await context.new_page()
                page.set_default_timeout(2_500)
                return await read_status(page, identity, data["target"])
            finally:
                await context.close()

    async def expire(self):
        while True:
            await asyncio.sleep(10)
            async with self.lock:
                for key, viewer in list(self.viewers.items()):
                    if viewer.expired():
                        del self.viewers[key]
                        async with viewer.lock:
                            await viewer.context.close()

    async def request(self, key, action, data):
        if action == "listingstatus":
            return await self.listing_status(data)
        if action == "inbox":
            return await self.read_inbox(data)
        if action == "start":
            async with self.lock:
                if key in self.viewers or len(self.viewers) >= MAX_VIEWERS:
                    raise ViewerError("The browser viewer is busy. Try again shortly.")
                cookie, profile = data.get("cookie"), data.get("profile")
                craigslist = data.get("craigslist_identity", "")
                marketplace = data.get("composer", "")
                if marketplace and (not isinstance(marketplace, str) or marketplace not in SELLER_COMPOSERS
                                    or craigslist or profile or cookie or "storage" in data):
                    raise ViewerError("The seller composer request is invalid.")
                proxy = os.environ.get("CRAIGSLIST_VIEWER_PROXY" if craigslist else "OFFERUP_VIEWER_PROXY", "")
                if marketplace:
                    if os.environ.get("SELLHUB_COMPOSER_VIEWER_ENABLED") != "1":
                        raise ViewerError("The private seller composer egress service is unavailable.")
                    proxy = f"http://{marketplace}-composer-egress:3002"
                if craigslist and (not isinstance(craigslist, str) or not re.fullmatch(r"[a-f0-9]{64}", craigslist)
                                   or profile or not proxy):
                    raise ViewerError("Craigslist's private egress service or seller binding is unavailable.")
                if profile and (not isinstance(profile, str) or profile_identity(profile) != profile or not proxy):
                    raise ViewerError("OfferUp's private egress service or seller profile is unavailable.")
                live = profile or craigslist or marketplace
                if not live and (not isinstance(cookie, str) or not re.fullmatch(
                    r"sellhub_demo_seller=[A-Za-z0-9_.:-]+; Path=/; Secure; HttpOnly; SameSite=Strict; Max-Age=7200",
                    cookie,
                )):
                    raise ViewerError("The demo seller binding is invalid.")
                context = await self.browser.new_context(
                    offline=not live, service_workers="block", accept_downloads=False,
                    viewport=OFFERUP_VIEWPORT if live else DEMO_VIEWPORT,
                    proxy={"server": proxy} if live else None,
                    storage_state=data.get("storage") if live else None,
                )
                try:
                    page = await context.new_page()
                    viewer = Viewer(context, page, cookie, profile, craigslist, marketplace)
                    await context.route("**/*", viewer.handle)
                    if craigslist or marketplace:
                        async def close_socket(socket):
                            await socket.close()

                        await context.route_web_socket("**/*", close_socket)
                    home = SELLER_COMPOSERS.get(marketplace) or (CRAIGSLIST_ACCOUNT if craigslist else OFFERUP_HOME if profile else SIGNIN_URL)
                    await page.goto(home, wait_until="domcontentloaded", timeout=10_000)
                    self.viewers[key] = viewer
                except Exception:
                    await context.close()
                    raise
            return {}
        viewer = self.viewers.get(key)
        if viewer is None:
            raise ViewerError("Open a new browser session.")
        if action == "sessionstatus":
            if viewer.expired():
                raise ViewerError("This browser session expired.")
            return {"verified": viewer.verified}
        if action == "close":
            async with self.lock:
                if self.viewers.pop(key, None) is viewer:
                    async with viewer.lock:
                        await viewer.context.close()
            return {}
        return await viewer.command(action, data)


def make_handler(service, loop, secret, *, bridge_tools=()):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def reply(self, status, data):
            body = json.dumps(data).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            self.reply(200 if self.path == "/health" else 404, {})

        def do_POST(self):
            self.connection.settimeout(5)
            given = self.headers.get("Authorization", "")
            if not hmac.compare_digest(given.encode(), secret):
                self.reply(403, {})
                return
            tool = re.fullmatch(r"/tools/([a-z_\-]+)/call", self.path)
            if tool and tool[1] in bridge_tools:
                try:
                    size = int(self.headers.get("Content-Length", "0"))
                    limit = 28 * 1024 * 1024 if tool[1].endswith("__create_listing") else 8192
                    if not 0 < size <= limit:
                        raise ValueError
                    data = json.loads(self.rfile.read(size))
                    if not isinstance(data, dict) or not isinstance(data.get("arguments"), dict):
                        raise ValueError
                except (ValueError, OSError, RecursionError):
                    self.reply(400, {"error": "Invalid marketplace tool request."})
                    return
                seller = self.headers.get("X-SellHub-Facebook-Seller", "")
                future = asyncio.run_coroutine_threadsafe(service.call_tool(tool[1], data, seller), loop)
                try:
                    status, result = future.result(timeout=120)
                except ViewerError as error:
                    self.reply(409, {"error": str(error)})
                except Exception:
                    future.cancel()
                    self.reply(502, {"error": "The private OpenTabs bridge could not complete that operation."})
                else:
                    self.reply(status, result)
                return
            match = re.fullmatch(r"/viewers/([a-f0-9]{32})/([a-z]+)", self.path)
            try:
                size = int(self.headers.get("Content-Length", "0"))
                limit = {"prepare": 28 * 1024 * 1024, "clphotos": 28 * 1024 * 1024,
                         "inbox": 512 * 1024, "listingstatus": 512 * 1024, "start": 512 * 1024, "clfill": 64 * 1024, "clstart": 64 * 1024,
                         "capturereview": 64 * 1024, "clstage": 28 * 1024 * 1024,
                         "composerfill": 64 * 1024, "composerphotos": 28 * 1024 * 1024}.get(
                    match[2] if match else "", 4096,
                )
                if not match or not 0 < size <= limit:
                    raise ValueError
                data = json.loads(self.rfile.read(size))
                if not isinstance(data, dict):
                    raise ValueError
            except (ValueError, OSError):
                self.reply(400, {"error": "Invalid browser request."})
                return
            future = asyncio.run_coroutine_threadsafe(service.request(*match.groups(), data), loop)
            try:
                result = future.result(timeout={"inbox": 48, "listingstatus": 38, "prepare": 40, "publish": 32,
                                                "readback": 26, "status": 26, "clverify": 24, "clended": 24,
                                                "clstart": 48, "clfill": 28, "clphotos": 36, "clpublish": 24,
                                                "clstage": 49, "composerphotos": 17}.get(match[2], 14))
            except (OfferUpPageError, CraigslistPageError) as error:
                self.reply(409, {"error": str(error), "code": error.code})
            except (ViewerError, ComposerError) as error:
                self.reply(409, {"error": str(error)})
            except Exception:
                future.cancel()
                self.reply(502, {"error": "The browser could not complete that operation."})
            else:
                self.reply(200, result)
    return Handler


async def main():
    key = os.environ.get("SELLHUB_BROWSER_VIEWER_KEY", "")
    if len(key) < 32:
        raise SystemExit("Set a private browser viewer key of at least 32 characters.")
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(executable_path=os.getenv("SELLHUB_BROWSER_PATH") or None)
        service = ViewerService(browser)
        handler = make_handler(service, asyncio.get_running_loop(), ("Bearer " + key).encode())
        host = os.environ.get("SELLHUB_VIEWER_HOST", "0.0.0.0")
        port = int(os.environ.get("SELLHUB_VIEWER_PORT", "3001"))
        with ThreadingHTTPServer((host, port), handler) as server:
            threading.Thread(target=server.serve_forever, daemon=True).start()
            await service.expire()


if __name__ == "__main__":
    asyncio.run(main())
