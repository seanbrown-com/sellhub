"""Owner-directed form entry in the current marketplace composer."""
from base64 import b64decode
import re
from time import monotonic

from playwright.async_api import Error as PlaywrightError

from .viewer_policy import composer_page


class ComposerError(Exception):
    pass


TEXT_FIELDS = 'input:is(:not([type]), [type=text]), textarea, [contenteditable=true][role=textbox]'
FIELD_INPUTS = {
    "title": TEXT_FIELDS,
    "body": 'textarea, [contenteditable=true][role=textbox]',
    "price": 'input:is(:not([type]), [type=text], [type=number], [type=tel])',
}


class SellerComposer:
    def __init__(self, marketplace):
        self.marketplace = marketplace
        self.chooser = None
        self.uploads_started = set()
        self.blocked_pages = set()

    def bind(self, page):
        page.on("filechooser", lambda chooser: self.pick_files(page, chooser))
        page.on("response", lambda response: self.observe_navigation(page, response))
        page.on("close", self.release)

    def release(self, page):
        self.uploads_started.discard(page)
        self.blocked_pages.discard(page)
        if self.chooser and self.chooser[0] == page:
            self.chooser = None

    def observe_navigation(self, page, response):
        request = response.request
        if request.is_navigation_request() and request.frame == page.main_frame:
            if response.status in {401, 403, 429}:
                self.blocked_pages.add(page)
            elif response.ok:
                self.blocked_pages.discard(page)

    def pick_files(self, page, chooser):
        if page not in self.blocked_pages and composer_page(self.marketplace, page.url):
            self.chooser = (page, page.url, chooser, monotonic() + 60)

    async def fill(self, page, field, value):
        await self.require_composer(page)
        if field not in FIELD_INPUTS or not isinstance(value, str) or not 1 <= len(value) <= 10000:
            raise ComposerError("Choose an approved listing field.")
        target = page.locator(":focus").and_(page.locator(FIELD_INPUTS[field]))
        if await target.count() != 1 or not await target.is_editable():
            raise ComposerError("Click the corresponding editable text field in the marketplace, then try again.")
        await self.enter(target, value)

    async def fill_mapped(self, page, fields):
        await self.require_composer(page)
        if not isinstance(fields, dict) or fields.keys() != FIELD_INPUTS.keys():
            raise ComposerError("Save the title, description and price labels in Listing Setup.")
        targets = []
        for field, item_value in fields.items():
            label, value = item_value["label"], item_value["value"]
            if not isinstance(label, str) or not label or len(label) > 120:
                raise ComposerError("Save the exact marketplace field labels in Listing Setup.")
            target = page.get_by_label(label, exact=True).and_(page.locator(FIELD_INPUTS[field])).filter(visible=True)
            if await target.count() != 1 or not await target.is_editable():
                raise ComposerError(f"Could not find one editable {field} field. Check the saved label or fill fields individually.")
            targets.append((target, value))
        for target, value in targets:
            await self.enter(target, value)

    @staticmethod
    async def enter(target, value):
        try:
            await target.fill(value, timeout=2500)
        except PlaywrightError:
            raise ComposerError("The marketplace field could not be filled. Check it in the preview.") from None

    async def require_composer(self, page):
        if not composer_page(self.marketplace, page.url):
            raise ComposerError("Sign in and open the marketplace's new listing form before entering item details.")
        challenge = page.get_by_role("heading", name=re.compile(r"verify (that )?you are human|security check|access denied", re.I))
        if (page in self.blocked_pages or await challenge.filter(visible=True).count()
                or await page.locator("input[type=password]:visible").count()):
            raise ComposerError("Resolve the marketplace sign-in or security prompt in the browser first.")

    async def upload(self, page, photos):
        await self.require_composer(page)
        if page in self.uploads_started:
            raise ComposerError("Photo attachment already started in this tab. Check the form before attaching again.")
        if not self.chooser:
            raise ComposerError("Click the marketplace's Add photos control first.")
        chooser_page, url, chooser, expires = self.chooser
        if chooser_page != page or url != page.url or expires < monotonic():
            raise ComposerError("Click Add photos again in the current listing form.")
        if not isinstance(photos, list) or not 1 <= len(photos) <= 24:
            raise ComposerError("The composer could not accept this batch of approved photos.")
        if len(photos) > 1 and not chooser.is_multiple():
            raise ComposerError("This control accepts one photo at a time. Open the marketplace directly and use the downloaded photos.")
        files = []
        for position, photo in enumerate(photos, 1):
            if not isinstance(photo, dict) or photo.get("name") != f"photo-{position:02}.jpg":
                raise ComposerError("The approved photo order could not be verified.")
            try:
                contents = b64decode(photo["buffer"], validate=True)
            except (TypeError, ValueError, KeyError):
                raise ComposerError("An approved photo could not be read.") from None
            if not contents.startswith(b"\xff\xd8\xff") or len(contents) > 10 * 1024 * 1024:
                raise ComposerError("An approved photo is not an accepted JPEG.")
            files.append({"name": photo["name"], "mimeType": "image/jpeg", "buffer": contents})
        self.chooser = None
        self.uploads_started.add(page)
        try:
            await chooser.set_files(files, timeout=8000)
        except PlaywrightError:
            raise ComposerError("Photo attachment is uncertain. Check the form before trying again.") from None
