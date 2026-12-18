"""Unit and integration tests for ClipSync."""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path

from aiohttp.test_utils import AioHTTPTestCase

from clipsync.desktop import _ensure_icon_file
from clipsync.server import ClipSyncService, create_app
from clipsync.store import ClipStore


class FakeClipboard:
    def __init__(self, initial: str | None = None) -> None:
        self.value = initial
        self.seq = 1
        self.excluded = False

    def get_sequence_number(self) -> int:
        return self.seq

    def get_text(self, respect_exclude: bool = False) -> str | None:
        if respect_exclude and self.excluded:
            return None
        return self.value

    def set_text(self, text: str) -> None:
        self.value = text
        self.excluded = False
        self.seq += 1

    def simulate_user_copy(self, text: str, excluded: bool = False) -> None:
        self.value = text
        self.excluded = excluded
        self.seq += 1


class TestClipStore(unittest.TestCase):
    def test_add_dedup_persist_and_cap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            store = ClipStore(state_path=state_path, max_history=3)

            a = store.add("first", "pc")
            b = store.add("first", "phone")  # same text -> deduped at top
            self.assertEqual(a.id, b.id)
            self.assertEqual(b.source, "phone")
            self.assertEqual(len(store.history()), 1)

            store.add("second", "pc")
            store.add("third", "pc")
            store.add("fourth", "phone")
            self.assertEqual([i.text for i in store.history()], ["fourth", "third", "second"])

            store.set_auto_apply_to_pc(False)

            reloaded = ClipStore(state_path=state_path, max_history=3)
            self.assertFalse(reloaded.auto_apply_to_pc)
            self.assertEqual([i.text for i in reloaded.history()], ["fourth", "third", "second"])

    def test_icon_generation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ico = _ensure_icon_file(Path(tmp) / "clipsync.ico")
            self.assertTrue(ico.exists())
            self.assertGreater(ico.stat().st_size, 100)


class TestClipSyncAPI(AioHTTPTestCase):
    async def get_application(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = ClipStore(state_path=Path(self._tmp.name) / "state.json")
        self.clipboard = FakeClipboard(initial="hello from pc")
        self.notices: list[tuple[str, str]] = []
        self.service = ClipSyncService(
            store=self.store,
            clipboard=self.clipboard,
            tailscale_url="https://test.ts.net:8443",
            notify=lambda t, m: self.notices.append((t, m)),
        )
        return create_app(self.service)

    async def tearDownAsync(self):
        await super().tearDownAsync()
        self._tmp.cleanup()

    async def test_health_and_static(self) -> None:
        r = await self.client.get("/api/health")
        self.assertEqual(r.status, 200)
        self.assertEqual(await r.json(), {"ok": True})

        r = await self.client.get("/")
        self.assertEqual(r.status, 200)
        html = await r.text()
        self.assertIn("ClipSync", html)

        r = await self.client.get("/manifest.json")
        self.assertEqual(r.status, 200)

    async def test_ios_shortcut_raw_push_and_pull(self) -> None:
        # Empty pull returns 200 empty text with X-ClipSync-Empty header
        r = await self.client.get("/api/pull")
        self.assertEqual(r.status, 200)
        self.assertEqual(await r.text(), "")
        self.assertEqual(r.headers.get("X-ClipSync-Empty"), "1")

        # iPhone Shortcut sends raw text/plain with quotes, newlines, and emojis
        payload = 'Line 1 "quoted"\nLine 2 🚀 — café'
        r = await self.client.post(
            "/api/push?source=phone",
            data=payload.encode("utf-8"),
            headers={"Content-Type": "text/plain; charset=utf-8", "User-Agent": "Shortcuts/1.0"},
        )
        self.assertEqual(r.status, 200)
        body = await r.json()
        self.assertTrue(body["ok"])
        self.assertTrue(body["applied_to_pc"])
        self.assertEqual(body["item"]["source"], "phone")
        self.assertEqual(self.clipboard.value, payload)

        # Pull returns exact raw UTF-8 text by default
        r = await self.client.get("/api/pull")
        self.assertEqual(r.status, 200)
        self.assertEqual(await r.text(), payload)
        self.assertEqual(r.headers.get("X-ClipSync-Source"), "phone")

        # Pull with ?format=json returns structured JSON
        r = await self.client.get("/api/pull?format=json")
        data = await r.json()
        self.assertEqual(data["item"]["text"], payload)

    async def test_pc_manual_push_and_pull(self) -> None:
        self.clipboard.value = "secret pc snippet"
        r = await self.client.post("/api/pc/push")
        self.assertEqual(r.status, 200)
        item_pc = (await r.json())["item"]
        self.assertEqual(item_pc["source"], "pc")
        self.assertEqual(item_pc["text"], "secret pc snippet")

        # Disable auto-apply -> phone push does NOT overwrite PC clipboard
        r = await self.client.post("/api/settings", json={"auto_apply_to_pc": False})
        self.assertEqual(r.status, 200)

        r = await self.client.post("/api/push", json={"text": "from iphone inbox", "source": "phone"})
        self.assertEqual(r.status, 200)
        body = await r.json()
        self.assertFalse(body["applied_to_pc"])
        self.assertEqual(self.clipboard.value, "secret pc snippet")

        # Manual PC pull loads latest phone item into PC clipboard
        r = await self.client.post("/api/pc/pull")
        self.assertEqual(r.status, 200)
        self.assertEqual(self.clipboard.value, "from iphone inbox")

        # Manual PC pull with specific older item ID
        r = await self.client.post("/api/pc/pull", json={"id": item_pc["id"]})
        self.assertEqual(r.status, 200)
        self.assertEqual(self.clipboard.value, "secret pc snippet")

    async def test_empty_push_rejected(self) -> None:
        r = await self.client.post("/api/push", data=b"")
        self.assertEqual(r.status, 400)

    async def test_history_delete_and_clear(self) -> None:
        r1 = await self.client.post("/api/push", json={"text": "one"})
        id1 = (await r1.json())["item"]["id"]
        await self.client.post("/api/push", json={"text": "two"})

        r = await self.client.delete(f"/api/history/{id1}")
        self.assertEqual(r.status, 200)
        hist = (await (await self.client.get("/api/history")).json())["items"]
        self.assertEqual([h["text"] for h in hist], ["two"])

        r = await self.client.delete("/api/history")
        self.assertEqual(r.status, 200)
        hist = (await (await self.client.get("/api/history")).json())["items"]
        self.assertEqual(hist, [])

    async def test_sse_live_events(self) -> None:
        async with self.client.get("/api/events") as resp:
            self.assertEqual(resp.status, 200)

            async def read_event() -> dict:
                while True:
                    line = (await resp.content.readline()).decode("utf-8").strip()
                    if line.startswith("data: "):
                        return json.loads(line[6:])

            initial = await asyncio.wait_for(read_event(), timeout=2.0)
            self.assertIsNone(initial["latest"])

            # Trigger a PC push and confirm SSE pushes live update
            self.service.push_from_pc()
            updated = await asyncio.wait_for(read_event(), timeout=2.0)
            self.assertEqual(updated["latest"]["text"], "hello from pc")
            self.assertEqual(updated["latest"]["source"], "pc")

    async def test_auto_sync_pc_clipboard_and_loop_prevention(self) -> None:
        # 1. Normal user Ctrl+C syncs silently (no notification spam)
        self.clipboard.simulate_user_copy("copied with ctrl+c")
        item = self.service.sync_from_pc_if_changed()
        self.assertIsNotNone(item)
        self.assertEqual(item.text, "copied with ctrl+c")
        self.assertEqual(item.source, "pc")
        self.assertEqual(self.notices, [])

        # 2. Phone push writes to PC clipboard -> subsequent WM_CLIPBOARDUPDATE is ignored (no feedback loop!)
        r = await self.client.post("/api/push", json={"text": "from iphone", "source": "phone"})
        self.assertEqual(r.status, 200)
        self.assertEqual(self.clipboard.value, "from iphone")
        loop_item = self.service.sync_from_pc_if_changed()
        self.assertIsNone(loop_item)
        self.assertEqual(self.store.latest().source, "phone")

        # 3. Password manager excluded format is skipped during auto-sync
        self.clipboard.simulate_user_copy("super-secret-password", excluded=True)
        self.assertIsNone(self.service.sync_from_pc_if_changed())
        self.assertEqual(self.store.latest().text, "from iphone")

        # 4. Toggling auto_sync_pc off via API pauses auto-sync
        r = await self.client.post("/api/settings", json={"auto_sync_pc": False})
        self.assertEqual(r.status, 200)
        self.clipboard.simulate_user_copy("should not auto sync")
        self.assertIsNone(self.service.sync_from_pc_if_changed())
        self.assertEqual(self.store.latest().text, "from iphone")


if __name__ == "__main__":
    unittest.main()
