import asyncio
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from aiohttp.test_utils import TestClient, TestServer
import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "30nama"))
from app import Setup, admin_app, stremio_app
from provider import CoolingDown, Provider, RequestPacer, check_qr, files_for, imdb_id, parse_id


def file(file_id, name, **fields):
    return {"id": file_id, "dl": f"https://media.example/{name}", **fields}


class FilesTest(unittest.TestCase):
    def test_movies_keep_distinct_releases_and_sizes(self):
        releases = [
            file(1, "Movie.4K.HDR.mkv", size="22 GB"),
            file(2, "Movie.1080p.A.mp4", size=100 * 1024 * 1024),
            file(3, "Movie.1080p.B.mkv"),
            file(4, "Movie.480p.webm"),
            file(4, "Movie.480p.webm?another-signature"),
        ]
        streams = files_for({"download": releases}, None)
        self.assertEqual([entry["url"] for entry in streams], [x["dl"] for x in releases[:4]])
        self.assertIn("22 GB", streams[0]["description"])
        self.assertIn("100 MB", streams[1]["description"])

    def test_episode_group_is_authoritative_and_keeps_all_formats(self):
        results = {"download": {
            "s1": [{"quality": "1080p", "link": [file(1, "A.mkv", episode=3)]}],
            "s2": [
                {"season": 2, "quality": "1080p", "link": [
                    file(2, "Unexpected.S01E01.mkv", episode=3),
                    file(3, "B.mkv", episode=4),
                ]},
                {"season_int": 2, "quality": "720p", "link": [file(4, "B.S02E03.mp4")]},
            ],
        }}
        streams = files_for(results, (2, 3))
        self.assertEqual([x["behaviorHints"]["filename"] for x in streams],
                         ["Unexpected.S01E01.mkv", "B.S02E03.mp4"])

    def test_identifier_validation(self):
        self.assertEqual(parse_id("series", "tt0123456:0:7"), ("tt0123456", (0, 7)))
        self.assertIsNone(parse_id("series", "tt0123456"))
        self.assertIsNone(parse_id("movie", "tt0123456:1:1"))
        self.assertIsNone(parse_id("movie", "https://example.test"))
        self.assertEqual(imdb_id({"imdb_id": "tt0123456"}), "tt0123456")
        self.assertEqual(imdb_id({"score": {"imdb": {"link": "https://www.imdb.com/title/tt0123456/"}}}),
                         "tt0123456")


class FakeClient:
    def __init__(self, token):
        self.token = token
        self.reply = {"success": True, "result": {"usertoken": "session-secret"}}

    def qr_code(self):
        return {"code": "sample-code", "url": "https://30nama.com/auth/sample-code"}

    def call(self, path, retry):
        return self.reply

    def set_session(self, token):
        self.token = token

    def clear_session(self):
        self.token = None

    def logout(self):
        self.clear_session()


class FakeProvider:
    def __init__(self, token):
        self.client = FakeClient(token)
        self.downloads = {}

    def streams(self, kind, identity):
        return [{"name": "30nama", "url": "https://media.example/movie.mkv"}]


class LookupTest(unittest.TestCase):
    def test_pacer_allows_two_idle_requests_and_respects_cooldown(self):
        now = [50.0]

        def wait(seconds):
            now[0] += seconds

        pacer = RequestPacer(clock=lambda: now[0], wait=wait)
        self.assertEqual([pacer.run(lambda: now[0]) for _ in range(4)], [50, 50, 52.5, 55])
        pacer.pause(60)
        with self.assertRaises(CoolingDown):
            pacer.run(lambda: now[0])
        now[0] += 60
        self.assertEqual(pacer.run(lambda: now[0]), 115)

    def test_read_retries_one_dropped_connection_on_a_fresh_socket(self):
        provider = Provider()
        provider.http = Mock()
        operation = Mock(side_effect=[requests.ConnectionError("Connection closed"), "ok"])
        self.assertEqual(provider.read(operation, "movie"), "ok")
        self.assertEqual(operation.call_count, 2)
        provider.http.close.assert_called_once()

    def test_read_propagates_certificate_error_without_retry(self):
        provider = Provider()
        operation = Mock(side_effect=requests.exceptions.SSLError("Certificate refused"))
        with self.assertRaises(requests.exceptions.SSLError):
            provider.read(operation)
        operation.assert_called_once()


class AppTest(unittest.IsolatedAsyncioTestCase):
    def test_qr_code_can_remain_pending_with_a_string_message(self):
        client = FakeClient(None)
        client.reply = {"http_status": 200, "success": False, "msg": "null"}
        self.assertFalse(check_qr(client, "sample-code"))
        self.assertIsNone(client.token)

    async def test_qr_storage_install_link_and_revocation(self):
        with TemporaryDirectory() as directory:
            path = Path(directory)
            setup = Setup(path, {"hostname": "addon.example"}, FakeProvider)
            setup.tls_ready = True
            async with TestClient(TestServer(admin_app(setup, "127.0.0.1"))) as admin:
                forged = await admin.post("/action/start")
                self.assertEqual(forged.status, 403)
                headers = {"X-30nama-Setup": "1"}
                start = await admin.post("/action/start", headers=headers)
                self.assertIn("/auth/sample-code", (await start.json())["approval"])
                qr = await admin.get("/qr.svg")
                self.assertEqual(qr.headers["Content-Type"], "image/svg+xml")
                complete = await admin.post("/action/check", headers=headers)
                payload = await complete.json()
                self.assertTrue(payload["signed_in"])
                self.assertNotIn("session-secret", json.dumps(payload))
                self.assertEqual((path / "state.json").stat().st_mode & 0o777, 0o600)
                restored = Setup(path, {}, FakeProvider)
                self.assertEqual(restored.provider.client.token, "session-secret")
                async with TestClient(TestServer(stremio_app(setup))) as stremio:
                    key = setup.saved["install_key"]
                    manifest = await stremio.get(f"/{key}/manifest.json")
                    self.assertEqual((await manifest.json())["resources"], ["stream"])
                    streams = await stremio.get(f"/{key}/stream/movie/tt0123456.json")
                    self.assertEqual(len((await streams.json())["streams"]), 1)
                    empty = await stremio.get(f"/{key}/stream/series/tt0123456.json")
                    self.assertEqual((await empty.json())["streams"], [])
                    preflight = await stremio.options(f"/{key}/manifest.json")
                    self.assertEqual(preflight.status, 204)
                    await admin.post("/action/rotate", headers=headers)
                    old = await stremio.get(f"/{key}/manifest.json")
                    self.assertEqual(old.status, 404)
                await admin.post("/action/signout", headers=headers)
                self.assertNotIn("session", json.loads((path / "state.json").read_text()))

    async def test_setup_requires_ingress_peer(self):
        with TemporaryDirectory() as directory:
            setup = Setup(Path(directory), {}, FakeProvider)
            async with TestClient(TestServer(admin_app(setup))) as outsider:
                result = await outsider.get("/status")
                self.assertEqual(result.status, 403)

    async def test_simultaneous_requests_can_both_receive_results(self):
        with TemporaryDirectory() as directory:
            setup = Setup(Path(directory), {}, FakeProvider)
            await setup.lock.acquire()
            first = asyncio.create_task(setup.streams("movie", ("tt0123456", None)))
            second = asyncio.create_task(setup.streams("movie", ("tt0123456", None)))
            await asyncio.sleep(0)
            setup.lock.release()
            for result in await asyncio.gather(first, second):
                self.assertEqual(result[0]["name"], "30nama")
