"""Guest-hosted Chromium and OpenTabs for the configured Facebook seller."""
import asyncio
import json
import os
import re
import tempfile
import threading
from base64 import urlsafe_b64encode
from hashlib import sha256
from http.server import ThreadingHTTPServer
from pathlib import Path

import httpx
from cryptography.fernet import Fernet, InvalidToken
from playwright.async_api import Error as PlaywrightError, async_playwright

from .browser_viewer import OFFERUP_VIEWPORT, Viewer, ViewerError, make_handler
from .viewer_policy import FACEBOOK_SELLING, facebook_host, https_hostname


PLUGIN = "facebook-marketplace"
PLUGIN_VERSION = "0.1.2"
OPENTABS = "http://127.0.0.1:9515"
READS = {"my_listings", "get_listing", "list_categories"}
WRITES = {"create_listing", "delete_listing"}
BROWSER_TOOLS = {"plugin_list_tabs", "browser_get_tab_content"}
TOOLS = BROWSER_TOOLS | {f"{PLUGIN}__{name}" for name in READS | WRITES}
CONTROLS = {"click", "key", "text", "back", "scroll", "frame"}
SESSION_AGE = 45 * 24 * 60 * 60


def selling_page(url):
    return url.split("?", 1)[0].rstrip("/") == FACEBOOK_SELLING


def facebook_seller(cookies):
    for cookie in cookies:
        if (cookie["name"] == "c_user" and re.fullmatch(r"[1-9][0-9]{4,31}", cookie["value"])
                and cookie["domain"].lstrip(".") in {"facebook.com", "www.facebook.com"}):
            return cookie["value"]
    return ""


async def route_marketplace_request(route):
    if facebook_host(https_hostname(route.request.url)):
        await route.continue_()
    else:
        await route.abort()


def opentabs_config():
    return {
        "telemetry": False, "updateCheckIntervalMinutes": 0,
        "permissions": {
            # Sell Hub checks seller identity and per-action approval before it reaches these tools.
            PLUGIN: {"permission": "off", "reviewedVersion": PLUGIN_VERSION,
                     "tools": {name: "auto" for name in READS | WRITES}},
            "browser": {"permission": "off", "tools": {name: "auto" for name in BROWSER_TOOLS}},
        },
    }


class SavedSession:
    def __init__(self, path, secret):
        self.path = path
        self.cipher = Fernet(urlsafe_b64encode(sha256(("sellhub.facebook.session.v1:" + secret).encode()).digest()))

    def read(self):
        try:
            return json.loads(self.cipher.decrypt(self.path.read_bytes(), ttl=SESSION_AGE))
        except (FileNotFoundError, InvalidToken, ValueError):
            # Key rotation and expired state both require a fresh interactive sign-in.
            self.clear()
            return None

    def save(self, account, seller, cookies):
        with tempfile.NamedTemporaryFile(dir=self.path.parent, delete=False) as stream:
            temp = Path(stream.name)
            try:
                stream.write(self.cipher.encrypt(json.dumps({
                    "account": account, "seller": seller, "cookies": cookies,
                }).encode()))
                stream.flush()
                os.fsync(stream.fileno())
                temp.replace(self.path)
            finally:
                temp.unlink(missing_ok=True)

    def clear(self):
        self.path.unlink(missing_ok=True)


class FacebookBrowser:
    def __init__(self, context, page, bridge, store):
        self.context = context
        self.page = page
        self.bridge = bridge
        self.store = store
        self.viewer = None
        self.key = None
        self.account = None
        self.lock = asyncio.Lock()

    async def go_to_selling(self):
        if self.page.is_closed():
            self.page = await self.context.new_page()
            await self.page.route("**/*", route_marketplace_request)
        try:
            await self.page.goto(FACEBOOK_SELLING, wait_until="domcontentloaded", timeout=8000)
        except PlaywrightError:
            # The page can continue loading. Authentication is checked independently.
            pass

    async def restore(self):
        self.viewer = self.key = self.account = None
        await self.context.clear_cookies()
        saved = self.store.read()
        if saved:
            await self.context.add_cookies(saved["cookies"])
            await self.go_to_selling()
        elif not self.page.is_closed():
            await self.page.goto("about:blank")

    async def cookies(self):
        return await self.context.cookies([FACEBOOK_SELLING])

    async def request(self, key, action, data):
        if self.lock.locked() and action in {"start", "reset"}:
            raise ViewerError("The Facebook browser is busy. Try again in a moment.")
        async with self.lock:
            if action == "reset":
                saved = self.store.read()
                if saved and saved["account"] == data.get("account"):
                    self.store.clear()
                    await self.restore()
                elif self.account == data.get("account"):
                    await self.restore()
                return {}
            if action == "start":
                account = data.get("account")
                if type(account) is not int or account < 1:
                    raise ViewerError("Choose a Facebook seller account.")
                saved = self.store.read()
                if saved and saved["account"] != account:
                    raise ViewerError("Revoke the existing Facebook seller before connecting a different account.")
                if self.viewer and not self.viewer.expired():
                    raise ViewerError("Finish or close the open Facebook sign-in viewer first.")
                await self.restore()
                if self.page.is_closed() or not selling_page(self.page.url):
                    await self.go_to_selling()
                self.viewer = Viewer(self.context, self.page, None, "")
                self.key, self.account = key, account
                return {}
            if key != self.key or not self.viewer or self.viewer.expired():
                raise ViewerError("Open a new Facebook browser session.")
            if action == "sessionstatus":
                return {"verified": False}
            if action == "close":
                await self.restore()
                return {}
            if action == "verify":
                if not selling_page(self.page.url):
                    await self.go_to_selling()
                cookies = await self.cookies()
                seller = facebook_seller(cookies)
                if not seller or not selling_page(self.page.url) or not any(c["name"] == "xs" for c in cookies):
                    raise ViewerError("Sign in and finish any Facebook verification prompts before saving the seller session.")
                if data.get("seller") and seller != data["seller"]:
                    raise ViewerError("The signed-in Facebook seller differs from the linked seller.")
                previous = self.store.read()
                if previous and previous["seller"] != seller:
                    raise ViewerError("The signed-in Facebook seller differs from the saved seller.")
                self.store.save(self.account, seller, cookies)
                self.viewer = self.key = self.account = None
                return {"seller": seller}
            if action == "home":
                await self.go_to_selling()
                return await self.viewer.command("frame", {})
            if action not in CONTROLS:
                raise ViewerError("That Facebook browser control is unavailable.")
            return await self.viewer.command(action, data)

    async def call_tool(self, tool, data, seller):
        async with self.lock:
            if self.viewer and not self.viewer.expired():
                raise ViewerError("Finish signing in and save the Facebook seller session before using the connector.")
            if self.viewer:
                await self.restore()
            saved = self.store.read()
            if not saved:
                raise ViewerError("Open the Sell Hub Facebook browser and sign in to connect the seller.")
            if self.page.is_closed() or not selling_page(self.page.url):
                await self.go_to_selling()
            signed_in = facebook_seller(await self.cookies())
            if not signed_in or signed_in != saved["seller"] or not selling_page(self.page.url):
                raise ViewerError("Reconnect the Facebook seller in the Sell Hub browser.")
            if (seller or tool.rsplit("__", 1)[-1] in WRITES) and seller != signed_in:
                raise ViewerError("The approved operation does not match the signed-in Facebook seller.")
            response = await self.bridge.post(f"/tools/{tool}/call", json=data)
            return response.status_code, response.json()

    async def cleanup(self):
        if not self.lock.locked():
            async with self.lock:
                if self.viewer and self.viewer.expired():
                    await self.restore()
                elif not self.viewer and not self.store.read() and self.page.url != "about:blank":
                    await self.restore()


async def bridge_secret(extension, process):
    for _ in range(120):
        if process.returncode is not None:
            raise RuntimeError("OpenTabs stopped during startup.")
        try:
            token = json.loads((extension / "auth.json").read_text())["secret"]
            if (extension / "manifest.json").is_file():
                async with httpx.AsyncClient(base_url=OPENTABS, trust_env=False, timeout=1) as client:
                    if (await client.get("/health")).is_success:
                        return token
        except (FileNotFoundError, ValueError, httpx.HTTPError):
            pass
        await asyncio.sleep(.25)
    raise RuntimeError("OpenTabs did not initialize its private extension.")


async def wait_for_extension(client, process):
    for _ in range(120):
        if process.returncode is not None:
            raise RuntimeError("OpenTabs stopped during startup.")
        try:
            if (await client.get("/health", timeout=2)).json().get("extensionConnected") is True:
                return
        except (httpx.HTTPError, ValueError):
            pass
        await asyncio.sleep(.25)
    raise RuntimeError("Chromium did not connect to the private OpenTabs extension.")


async def main():
    os.umask(0o077)
    token = os.environ.get("SELLHUB_FACEBOOK_OPENTABS_TOKEN", "")
    proxy = os.environ.get("FACEBOOK_VIEWER_PROXY", "")
    if len(token) < 32 or not proxy:
        raise SystemExit("Configure the private Facebook viewer proxy and a key of at least 32 characters.")
    state = Path("/var/lib/sellhub-facebook/session")
    with tempfile.TemporaryDirectory(prefix="sellhub-facebook-") as temp:
        config = Path(temp, "opentabs")
        config.mkdir()
        (config / "config.json").write_text(json.dumps(opentabs_config()))
        # OpenTabs's startup output includes its private local secret.
        process = await asyncio.create_subprocess_exec(
            "opentabs", "start", env={**os.environ, "OPENTABS_CONFIG_DIR": str(config)},
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            extension = config / "extension"
            private_key = await bridge_secret(extension, process)
            async with (
                async_playwright() as playwright,
                httpx.AsyncClient(base_url=OPENTABS, trust_env=False, timeout=httpx.Timeout(115, connect=3),
                                  headers={"Authorization": f"Bearer {private_key}"}) as client,
            ):
                context = await playwright.chromium.launch_persistent_context(
                    Path(temp, "chrome"), channel="chromium", viewport=OFFERUP_VIEWPORT,
                    accept_downloads=False, proxy={"server": proxy, "bypass": "127.0.0.1,localhost"},
                    args=[f"--load-extension={extension}", f"--disable-extensions-except={extension}"],
                )
                browser_closed = asyncio.Event()
                context.on("close", lambda _: browser_closed.set())
                page = context.pages[0]
                await wait_for_extension(client, process)
                # Keep interception on the seller page so Chrome's extension can use loopback.
                await page.route("**/*", route_marketplace_request)
                service = FacebookBrowser(context, page, client, SavedSession(state, token))
                await service.restore()
                handler = make_handler(service, asyncio.get_running_loop(), f"Bearer {token}".encode(), bridge_tools=TOOLS)
                with ThreadingHTTPServer(("0.0.0.0", 3001), handler) as server:
                    threading.Thread(target=server.serve_forever, daemon=True).start()
                    while process.returncode is None and not browser_closed.is_set():
                        await service.cleanup()
                        await asyncio.sleep(3)
                raise RuntimeError("Chromium or OpenTabs stopped. Restart the Facebook viewer.")
        finally:
            if process.returncode is None:
                process.terminate()
                await process.wait()


if __name__ == "__main__":
    asyncio.run(main())
