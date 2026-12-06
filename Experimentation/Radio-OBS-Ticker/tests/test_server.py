import asyncio
import unittest
from unittest.mock import Mock
from unittest.mock import AsyncMock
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
        started = asyncio.Event()
        release = asyncio.Event()

        class SlowResponse:
            status = 200
            headers = {"Content-Type": "image/webp"}

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return None

            def raise_for_status(self):
                return None

            async def read(self):
                started.set()
                await release.wait()
                return b"response"

        paths = ("current", "art", "art/image")
        for path in paths:
            with self.subTest(path=path):
                started.clear()
                release.clear()
                session = Mock()
                session.get.return_value = SlowResponse()
                with patch.object(server, "radio_client", session):
                    task = asyncio.create_task(server.app.test_client().get(f"/api/radio/{path}"))
                    try:
                        await asyncio.wait_for(started.wait(), 2)
                        cached = await asyncio.wait_for(
                            server.app.test_client().get("/api/metadata"), 1
                        )
                        self.assertEqual(cached.status_code, 200)
                        self.assertFalse(task.done(), "radio reply finished before cached metadata")
                    finally:
                        release.set()
                        response = await task
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(await response.get_data(), b"response")
                    args, kwargs = session.get.call_args
                    self.assertEqual(args, (f"/radio/v1/{path}",))
                    self.assertEqual(kwargs["params"], {"channel": "all"})
                    self.assertFalse(kwargs["allow_redirects"])
                    self.assertEqual(kwargs["timeout"].total, 10 if path == "art/image" else 5)
                    if path == "art/image":
                        self.assertEqual(response.headers["Content-Type"], "image/webp")
                        self.assertEqual(response.headers["Cache-Control"], "no-cache")
                    else:
                        self.assertEqual(response.headers["Content-Type"], "application/json")

    async def test_radio_proxy_keeps_existing_upstream_failure_responses(self) -> None:
        session = Mock()
        session.get.side_effect = TimeoutError("slow")
        with patch.object(server, "radio_client", session):
            for path in ("/api/radio/current", "/api/radio/art"):
                response = await server.app.test_client().get(path)
                self.assertEqual(response.status_code, 502)
                self.assertEqual(await response.get_json(), {"ok": False, "error": "slow"})
            response = await server.app.test_client().get("/api/radio/art/image")
            self.assertEqual(response.status_code, 502)
            self.assertEqual(await response.get_data(), b"")

    async def test_radio_proxy_rejects_redirects_without_reading_body(self) -> None:
        session = Mock()
        upstream = AsyncMock()
        upstream.status = 302
        upstream.raise_for_status = Mock()
        session.get.return_value.__aenter__ = AsyncMock(return_value=upstream)
        session.get.return_value.__aexit__ = AsyncMock(return_value=None)
        with patch.object(server, "radio_client", session):
            response = await server.app.test_client().get("/api/radio/current")
        self.assertEqual(response.status_code, 502)
        self.assertFalse(session.get.call_args.kwargs["allow_redirects"])
        session.get.assert_called_once()
        upstream.read.assert_not_awaited()

    async def test_radio_client_uses_fixed_origin_and_closes_on_shutdown(self) -> None:
        session = Mock(close=AsyncMock())
        with (
            patch.object(server.aiohttp, "ClientSession", return_value=session) as factory,
            patch.object(server, "refresh_metadata", AsyncMock(return_value={})),
            patch.object(server, "ffprobe_refresh_loop", AsyncMock()),
        ):
            async with server.app.test_app():
                factory.assert_called_once_with(
                    base_url="https://radio.midori-ai.xyz",
                    headers={"User-Agent": server.USER_AGENT},
                )
                self.assertIs(server.radio_client, session)
            session.close.assert_awaited_once()
            self.assertIsNone(server.radio_client)
            self.assertIsNone(server.metadata_refresh_task)
