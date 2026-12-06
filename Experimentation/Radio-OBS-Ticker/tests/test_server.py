import asyncio
import threading
import unittest
from unittest.mock import patch

import server


class ReconcileMetadataTests(unittest.TestCase):
    def test_reconcile_metadata_returns_comment_for_matching_titles(self) -> None:
        payload = server.reconcile_metadata(
            {"track_id": "track-123", "title": "Signal Fire"},
            {
                "title": "Signal Fire",
                "artist": "lunamidori",
                "comment": "Safe to display.",
            },
        )

        self.assertEqual(payload["track_id"], "track-123")
        self.assertEqual(payload["current_title"], "Signal Fire")
        self.assertEqual(payload["metadata_title"], "Signal Fire")
        self.assertEqual(payload["artist"], "lunamidori")
        self.assertEqual(payload["comment"], "Safe to display.")
        self.assertTrue(payload["matched"])

    def test_reconcile_metadata_matches_case_and_whitespace_variants(self) -> None:
        payload = server.reconcile_metadata(
            {"track_id": "track-123", "title": "De Pie Otra Vez"},
            {
                "title": "  de   pie otra vez  ",
                "artist": "lunamidori",
                "comment": "Normalized titles still match.",
            },
        )

        self.assertEqual(payload["comment"], "Normalized titles still match.")
        self.assertTrue(payload["matched"])

    def test_reconcile_metadata_clears_comment_for_mismatch(self) -> None:
        payload = server.reconcile_metadata(
            {"track_id": "track-123", "title": "Signal Fire"},
            {
                "title": "Other Track",
                "artist": "lunamidori",
                "comment": "Should not be shown.",
            },
        )

        self.assertEqual(payload["comment"], "")
        self.assertFalse(payload["matched"])

    def test_reconcile_metadata_clears_comment_when_title_missing(self) -> None:
        payload = server.reconcile_metadata(
            {"track_id": "track-123", "title": ""},
            {
                "title": "Signal Fire",
                "artist": "lunamidori",
                "comment": "Should not be shown.",
            },
        )

        self.assertEqual(payload["comment"], "")
        self.assertFalse(payload["matched"])


class ApiMetadataTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.original_cache = dict(server.metadata_cache)

    async def asyncTearDown(self) -> None:
        async with server.metadata_lock:
            server.metadata_cache.clear()
            server.metadata_cache.update(self.original_cache)

    async def test_api_metadata_returns_safe_payload(self) -> None:
        async with server.metadata_lock:
            server.metadata_cache.clear()
            server.metadata_cache.update(
                server.reconcile_metadata(
                    {"track_id": "track-123", "title": "Signal Fire"},
                    {
                        "title": "Other Track",
                        "artist": "lunamidori",
                        "comment": "Should not be shown.",
                    },
                )
            )

        client = server.app.test_client()
        response = await client.get("/api/metadata")
        data = await response.get_json()

        self.assertEqual(response.status_code, 200)
        self.assertTrue(data["ok"])
        self.assertEqual(data["track_id"], "track-123")
        self.assertEqual(data["current_title"], "Signal Fire")
        self.assertEqual(data["metadata_title"], "Other Track")
        self.assertEqual(data["artist"], "lunamidori")
        self.assertEqual(data["comment"], "")
        self.assertFalse(data["matched"])

class RadioResponsivenessTests(unittest.IsolatedAsyncioTestCase):
    async def test_waiting_for_radio_does_not_block_cached_response(self) -> None:
        started = threading.Event()
        release = threading.Event()
        loop = asyncio.get_running_loop()
        waiting = asyncio.Event()

        class SlowResponse:
            headers = {"Content-Type": "image/webp"}

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return None

            def read(self):
                started.set()
                loop.call_soon_threadsafe(waiting.set)
                release.wait(1)
                return b"response"

        paths = ("/api/radio/current", "/api/radio/art", "/api/radio/art/image")
        for path in paths:
            with self.subTest(path=path):
                waiting.clear()
                release.clear()
                started.clear()
                with patch.object(server.urllib.request, "urlopen", return_value=SlowResponse()):
                    task = asyncio.create_task(server.app.test_client().get(path))
                    try:
                        await asyncio.wait_for(waiting.wait(), 2)
                        self.assertTrue(started.is_set())
                        cached = await asyncio.wait_for(
                            server.app.test_client().get("/api/metadata"), 0.5
                        )
                        self.assertEqual(cached.status_code, 200)
                        self.assertFalse(task.done(), "radio reply finished before cached metadata")
                    finally:
                        release.set()
                        response = await task
                self.assertEqual(response.status_code, 200)
                self.assertEqual(await response.get_data(), b"response")
                if path.endswith("/image"):
                    self.assertEqual(response.headers["Content-Type"], "image/webp")
                    self.assertEqual(response.headers["Cache-Control"], "no-cache")
                else:
                    self.assertEqual(response.headers["Content-Type"], "application/json")

    async def test_radio_proxy_keeps_existing_upstream_failure_responses(self) -> None:
        with patch.object(server.urllib.request, "urlopen", side_effect=TimeoutError("slow")):
            for path in ("/api/radio/current", "/api/radio/art"):
                response = await server.app.test_client().get(path)
                self.assertEqual(response.status_code, 502)
                self.assertEqual(await response.get_json(), {"ok": False, "error": "slow"})
            response = await server.app.test_client().get("/api/radio/art/image")
            self.assertEqual(response.status_code, 502)
            self.assertEqual(await response.get_data(), b"")
