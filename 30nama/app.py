"""Home Assistant setup and private Stremio HTTPS endpoints."""

import asyncio
import contextlib
from io import BytesIO
import json
import logging
import os
from pathlib import Path
import re
import secrets
import signal
import ssl
from time import monotonic
from urllib.parse import urlsplit

from aiohttp import web
import qrcode
from qrcode.image.svg import SvgPathImage
from sinama import LoginRequired, QRCodeExpired, RateLimited, SinamaError
import requests

from provider import CoolingDown, Provider, check_qr, failure_category, parse_id


INGRESS_PEER = "172.30.32.2"
LOG = logging.getLogger("stremio_30nama")
MANIFEST = {
    "id": "com.bornabr.stremio.30nama",
    "version": "0.1.5",
    "name": "30nama",
    "description": "Available video files for your 30nama Gold subscription.",
    "resources": ["stream"],
    "types": ["movie", "series"],
    "idPrefixes": ["tt"],
    "catalogs": [],
}
STREMIO_HEADERS = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Methods": "GET, OPTIONS",
    "Access-Control-Allow-Headers": "Content-Type",
    "Cache-Control": "no-store",
}
ADMIN_HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
}


class Setup:
    def __init__(self, data_path, options, provider_factory=Provider):
        self.path = data_path / "state.json"
        self.saved = json.loads(self.path.read_text()) if self.path.exists() else {}
        self.saved.setdefault("install_key", secrets.token_urlsafe(32))
        self.write_state()
        self.provider = provider_factory(self.saved.get("session"))
        self.hostname = str(options.get("hostname", "")).strip().lower()
        if self.hostname and not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?\.[a-z]{2,63}", self.hostname):
            raise ValueError("Set hostname to a DNS name without a scheme, path or port")
        self.https_port = int(options.get("https_port", 18443))
        self.tls_ready = False
        self.qr = None
        self.lock = asyncio.Lock()
        self.notice = ""

    def write_state(self):
        temp = self.path.with_name("state.tmp")
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w") as handle:
            json.dump(self.saved, handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, self.path)

    def clear_session(self):
        self.provider.client.clear_session()
        self.provider.downloads.clear()
        self.saved.pop("session", None)
        self.write_state()

    def status(self):
        return {
            "signed_in": bool(self.provider.client.token),
            "approval": self.qr["url"] if self.qr and self.qr["until"] > monotonic() else None,
            "message": self.notice,
            "hostname": self.hostname,
            "tls_ready": self.tls_ready,
            "install_url": (f"https://{self.hostname}:{self.https_port}/{self.saved['install_key']}/manifest.json"
                            if self.hostname and self.tls_ready else None),
        }

    async def action(self, action):
        async with self.lock:
            client = self.provider.client
            try:
                if action == "start":
                    result = await asyncio.to_thread(client.qr_code)
                    code = str(result.get("code", ""))
                    url = str(result.get("url", ""))
                    parts = urlsplit(url)
                    if (not re.fullmatch(r"[a-zA-Z0-9_-]{4,128}", code) or
                            parts.scheme != "https" or parts.netloc != "30nama.com" or
                            parts.path != f"/auth/{code}"):
                        raise ValueError("Unexpected approval address")
                    self.qr = {"code": code, "url": url, "until": monotonic() + 540, "checked": 0}
                    self.notice = "Approve the sign-in on 30nama."
                elif action == "check" and self.qr:
                    now = monotonic()
                    if self.qr["until"] <= now:
                        self.qr = None
                        self.notice = "The code expired. Start a new sign-in."
                    elif now - self.qr["checked"] >= 4:
                        self.qr["checked"] = now
                        approved = await asyncio.to_thread(check_qr, client, self.qr["code"])
                        if approved and client.token:
                            self.saved["session"] = client.token
                            self.write_state()
                            self.provider.downloads.clear()
                            self.qr = None
                            self.notice = "Connected to 30nama."
                elif action == "signout":
                    try:
                        await asyncio.to_thread(client.logout)
                    finally:
                        self.clear_session()
                        self.qr = None
                    self.notice = "Signed out."
                elif action == "rotate":
                    self.saved["install_key"] = secrets.token_urlsafe(32)
                    self.write_state()
                    self.notice = "Install link replaced. Reinstall the add-on on Stremio."
            except QRCodeExpired:
                self.qr = None
                self.notice = "The code expired. Start a new sign-in."
            except (SinamaError, requests.RequestException, ValueError, TypeError, KeyError) as exc:
                if isinstance(exc, RateLimited):
                    self.provider.scheduler.pause(max(60, exc.retry_after or 0))
                    self.qr = None
                LOG.warning("30nama setup request failed (%s)", failure_category(exc))
                if action == "signout":
                    self.notice = "Signed out locally. 30nama did not confirm session revocation."
                elif action == "check" and self.qr:
                    self.qr = None
                    self.notice = "30nama could not confirm this code. Start a new sign-in."
                else:
                    self.notice = "30nama could not complete the request. Try again in a moment."
            return self.status()

    async def streams(self, kind, identity):
        # A second device can reuse the first device's result once its request finishes.
        try:
            await asyncio.wait_for(self.lock.acquire(), timeout=5)
        except TimeoutError:
            return None
        try:
            try:
                files = await asyncio.to_thread(self.provider.streams, kind, identity)
                if files and self.notice == "30nama could not list files. Check your subscription or try again later.":
                    self.notice = ""
                return files
            except LoginRequired:
                self.clear_session()
                self.notice = "30nama requires a new sign-in."
            except (RateLimited, CoolingDown):
                self.notice = "30nama is limiting requests. Try again in a minute."
                return None
            except (SinamaError, requests.RequestException, ValueError, TypeError, KeyError) as exc:
                LOG.warning("%s failed (%s)", self.provider.phase, failure_category(exc))
                self.notice = "30nama could not list files. Check your subscription or try again later."
            return []
        finally:
            self.lock.release()


def admin_app(setup, ingress_peer=INGRESS_PEER):
    @web.middleware
    async def private_ingress(request, handler):
        peer = request.transport.get_extra_info("peername") if request.transport else None
        if not peer or peer[0] != ingress_peer:
            raise web.HTTPForbidden()
        if request.method == "POST" and request.headers.get("X-30nama-Setup") != "1":
            raise web.HTTPForbidden()
        return await handler(request)

    async def index(request):
        return web.Response(text=Path(__file__).with_name("setup.html").read_text(),
                            content_type="text/html", headers=ADMIN_HEADERS)

    async def status(request):
        return web.json_response(setup.status(), headers=ADMIN_HEADERS)

    async def action(request):
        name = request.match_info["action"]
        if name not in {"start", "check", "rotate", "signout"}:
            raise web.HTTPNotFound()
        return web.json_response(await setup.action(name), headers=ADMIN_HEADERS)

    async def qr(request):
        approval = setup.status()["approval"]
        if not approval:
            raise web.HTTPNotFound()
        output = BytesIO()
        qrcode.make(approval, image_factory=SvgPathImage).save(output)
        return web.Response(body=output.getvalue(), content_type="image/svg+xml", headers=ADMIN_HEADERS)

    app = web.Application(middlewares=[private_ingress], client_max_size=1024)
    app.add_routes([
        web.get("/", index), web.get("/status", status), web.get("/qr.svg", qr),
        web.post("/action/{action}", action),
    ])
    return app


def stremio_app(setup):
    @web.middleware
    async def check_key(request, handler):
        key = request.match_info.get("key", "")
        if not key.isascii() or not secrets.compare_digest(key, setup.saved["install_key"]):
            raise web.HTTPNotFound(headers={"Cache-Control": "no-store"})
        if request.method == "OPTIONS":
            return web.Response(status=204, headers=STREMIO_HEADERS)
        return await handler(request)

    async def manifest(request):
        return web.json_response(MANIFEST, headers=STREMIO_HEADERS)

    async def streams(request):
        kind = request.match_info["kind"]
        identity = parse_id(kind, request.match_info["video_id"])
        files = await setup.streams(kind, identity) if identity else []
        if files is None:
            return web.Response(status=503, headers={**STREMIO_HEADERS, "Retry-After": "3"})
        return web.json_response({"streams": files}, headers=STREMIO_HEADERS)

    app = web.Application(middlewares=[check_key], client_max_size=1024)
    routes = [("/{key}/manifest.json", manifest), ("/{key}/stream/{kind}/{video_id}.json", streams)]
    for route, handler in routes:
        app.router.add_get(route, handler)
        app.router.add_route("OPTIONS", route, handler)
    return app


async def serve_tls(setup, runner, options):
    cert_dir = Path("/ssl")
    cert = cert_dir / Path(options.get("certificate", "fullchain.pem")).name
    key = cert_dir / Path(options.get("private_key", "privkey.pem")).name
    site = None
    stamps = None
    warned = False
    # Reload renewed certs without stopping the setup UI.
    while True:
        try:
            current = tuple((path.stat().st_mtime_ns, path.stat().st_ino) for path in (cert, key))
            if setup.hostname and current != stamps:
                tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                tls.minimum_version = ssl.TLSVersion.TLSv1_2
                tls.load_cert_chain(cert, key)
                if site:
                    await site.stop()
                site = web.TCPSite(runner, "0.0.0.0", 18443, ssl_context=tls)
                await site.start()
                setup.tls_ready = True
                LOG.info("Stremio HTTPS is listening")
                stamps = current
                warned = False
        except (OSError, ssl.SSLError):
            if not warned:
                LOG.info("Waiting for the configured TLS certificate and key")
                warned = True
        await asyncio.sleep(30)


async def main():
    options = json.loads(Path("/data/options.json").read_text())
    setup = Setup(Path("/data"), options)
    admin = web.AppRunner(admin_app(setup), access_log=None)
    stream = web.AppRunner(stremio_app(setup), access_log=None)
    await admin.setup()
    await stream.setup()
    await web.TCPSite(admin, "0.0.0.0", 8098).start()
    LOG.info("Home Assistant setup is listening")
    tls_task = asyncio.create_task(serve_tls(setup, stream, options))
    shutdown = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(signum, shutdown.set)
    try:
        await shutdown.wait()
    finally:
        tls_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await tls_task
        await admin.cleanup()
        await stream.cleanup()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    asyncio.run(main())
