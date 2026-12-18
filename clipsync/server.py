"""HTTP & SSE server for ClipSync (mobile web UI + iPhone Shortcut endpoints)."""

from __future__ import annotations

import asyncio
import json
import threading
from pathlib import Path
from typing import Any, Callable

from aiohttp import web

from .clipboard import ClipboardBackend
from .store import ClipItem, ClipStore

STATIC_DIR = Path(__file__).parent / "static"
MAX_TEXT_BYTES = 2 * 1024 * 1024  # 2 MiB


def _detect_source(request: web.Request, explicit: str | None) -> str:
    if explicit in {"pc", "phone", "web"}:
        return explicit
    ua = request.headers.get("User-Agent", "").lower()
    if any(tok in ua for tok in ("iphone", "ipad", "shortcuts", "cfnetwork", "backgroundshortcutrunner")):
        return "phone"
    return "web"


def _parse_bool_param(val: str | None) -> bool | None:
    if val is None:
        return None
    low = val.strip().lower()
    if low in {"1", "true", "yes", "on"}:
        return True
    if low in {"0", "false", "no", "off"}:
        return False
    return None


def _wants_json(request: web.Request) -> bool:
    fmt = request.query.get("format", "").lower()
    if fmt == "json":
        return True
    if fmt == "text":
        return False
    accept = request.headers.get("Accept", "").lower()
    return "application/json" in accept and "text/plain" not in accept


class ClipSyncService:
    """Coordinates store, Windows clipboard, and optional desktop notifications."""

    def __init__(
        self,
        store: ClipStore,
        clipboard: ClipboardBackend,
        tailscale_url: str = "",
        notify: Callable[[str, str], None] | None = None,
    ) -> None:
        self.store = store
        self.clipboard = clipboard
        self.tailscale_url = tailscale_url
        self._notify = notify
        self._clip_lock = threading.Lock()
        self._last_written_seq: int | None = None
        self._last_written_text: str | None = None

    def set_notifier(self, notify: Callable[[str, str], None] | None) -> None:
        self._notify = notify

    def _send_notice(self, title: str, msg: str) -> None:
        if self._notify is not None:
            try:
                self._notify(title, msg)
            except Exception:
                pass

    def _write_pc_clipboard(self, text: str) -> None:
        with self._clip_lock:
            self.clipboard.set_text(text)
            self._last_written_seq = self.clipboard.get_sequence_number()
            self._last_written_text = text

    def sync_from_pc_if_changed(self) -> ClipItem | None:
        """Called on WM_CLIPBOARDUPDATE; silently syncs PC Ctrl+C without feedback loops."""
        if not self.store.auto_sync_pc:
            return None
        with self._clip_lock:
            seq = self.clipboard.get_sequence_number()
            if seq == self._last_written_seq:
                return None
            text = self.clipboard.get_text(respect_exclude=True)
            if not text:
                return None
            latest = self.store.latest()
            if latest is not None and latest.text == text:
                return None
            self._last_written_text = None
        return self.store.add(text, source="pc")

    def push_from_pc(self) -> ClipItem:
        with self._clip_lock:
            text = self.clipboard.get_text(respect_exclude=False)
        if not text:
            raise ValueError("Windows clipboard does not contain text.")
        item = self.store.add(text, source="pc")
        self._send_notice("ClipSync: Pushed from PC", item.preview())
        return item

    def pull_to_pc(self, item_id: str | None = None) -> ClipItem:
        item = self.store.get(item_id) if item_id else self.store.latest()
        if item is None:
            raise LookupError("No clip available to pull.")
        self._write_pc_clipboard(item.text)
        self._send_notice("ClipSync: Copied to PC", item.preview())
        return item

    def push_external(
        self,
        text: str,
        source: str = "phone",
        apply_override: bool | None = None,
    ) -> tuple[ClipItem, bool]:
        if len(text) == 0:
            raise ValueError("Clipboard text is empty.")
        item = self.store.add(text, source=source)
        should_apply = (
            apply_override
            if apply_override is not None
            else (source != "pc" and self.store.auto_apply_to_pc)
        )
        applied = False
        if should_apply:
            self._write_pc_clipboard(item.text)
            applied = True
            label = "iPhone" if source == "phone" else source.upper()
            self._send_notice(f"ClipSync: From {label} -> PC", item.preview())
        else:
            label = "iPhone" if source == "phone" else source.upper()
            self._send_notice(f"ClipSync: Saved from {label}", item.preview())
        return item, applied


SERVICE_KEY = web.AppKey("service", ClipSyncService)


def create_app(service: ClipSyncService) -> web.Application:
    app = web.Application(client_max_size=MAX_TEXT_BYTES)
    app[SERVICE_KEY] = service

    async def index(_: web.Request) -> web.StreamResponse:
        return web.FileResponse(STATIC_DIR / "index.html")

    async def manifest(_: web.Request) -> web.StreamResponse:
        return web.FileResponse(
            STATIC_DIR / "manifest.json",
            headers={"Content-Type": "application/manifest+json"},
        )

    async def health(_: web.Request) -> web.Response:
        return web.json_response({"ok": True})

    async def get_state(_: web.Request) -> web.Response:
        snap = service.store.snapshot()
        snap["tailscale_url"] = service.tailscale_url
        return web.json_response(snap)

    async def push(request: web.Request) -> web.Response:
        explicit_source = request.query.get("source")
        apply_override = _parse_bool_param(request.query.get("apply"))

        content_type = request.content_type.lower()
        text = ""
        if content_type == "application/json":
            try:
                body = await request.json()
            except Exception:
                return web.json_response({"ok": False, "error": "Invalid JSON body"}, status=400)
            if not isinstance(body, dict) or not isinstance(body.get("text"), str):
                return web.json_response({"ok": False, "error": "JSON body must contain string 'text'"}, status=400)
            text = body["text"]
            if isinstance(body.get("source"), str):
                explicit_source = body["source"]
            if isinstance(body.get("apply"), bool) and apply_override is None:
                apply_override = body["apply"]
        elif content_type == "application/x-www-form-urlencoded":
            post = await request.post()
            val = post.get("text")
            if isinstance(val, str):
                text = val
            else:
                raw = await request.read()
                text = raw.decode("utf-8", errors="replace")
        else:
            raw = await request.read()
            text = raw.decode("utf-8", errors="replace")

        source = _detect_source(request, explicit_source)
        try:
            item, applied = service.push_external(text, source=source, apply_override=apply_override)
        except ValueError as err:
            return web.json_response({"ok": False, "error": str(err)}, status=400)
        except Exception as err:
            return web.json_response({"ok": False, "error": str(err)}, status=500)

        return web.json_response(
            {
                "ok": True,
                "item": item.to_dict(),
                "applied_to_pc": applied,
                "preview": item.preview(),
            }
        )

    async def pull(request: web.Request) -> web.Response:
        item = service.store.latest()
        if _wants_json(request):
            return web.json_response({"ok": True, "item": item.to_dict() if item else None})
        if item is None:
            return web.Response(
                text="",
                content_type="text/plain",
                charset="utf-8",
                headers={"X-ClipSync-Empty": "1"},
            )
        return web.Response(
            text=item.text,
            content_type="text/plain",
            charset="utf-8",
            headers={
                "X-ClipSync-Id": item.id,
                "X-ClipSync-Source": item.source,
            },
        )

    async def pc_push(_: web.Request) -> web.Response:
        try:
            item = service.push_from_pc()
        except ValueError as err:
            return web.json_response({"ok": False, "error": str(err)}, status=400)
        except Exception as err:
            return web.json_response({"ok": False, "error": str(err)}, status=500)
        return web.json_response({"ok": True, "item": item.to_dict()})

    async def pc_pull(request: web.Request) -> web.Response:
        item_id: str | None = None
        if request.can_read_body:
            try:
                body = await request.json()
                if isinstance(body, dict) and isinstance(body.get("id"), str):
                    item_id = body["id"]
            except Exception:
                pass
        try:
            item = service.pull_to_pc(item_id=item_id)
        except LookupError as err:
            return web.json_response({"ok": False, "error": str(err)}, status=404)
        except Exception as err:
            return web.json_response({"ok": False, "error": str(err)}, status=500)
        return web.json_response({"ok": True, "item": item.to_dict()})

    async def get_history(_: web.Request) -> web.Response:
        return web.json_response({"items": [i.to_dict() for i in service.store.history()]})

    async def clear_history(_: web.Request) -> web.Response:
        service.store.clear()
        return web.json_response({"ok": True})

    async def delete_item(request: web.Request) -> web.Response:
        item_id = request.match_info["item_id"]
        removed = service.store.delete(item_id)
        if not removed:
            return web.json_response({"ok": False, "error": "Item not found"}, status=404)
        return web.json_response({"ok": True})

    async def get_settings(_: web.Request) -> web.Response:
        return web.json_response(
            {
                "auto_apply_to_pc": service.store.auto_apply_to_pc,
                "auto_sync_pc": service.store.auto_sync_pc,
            }
        )

    async def update_settings(request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "Invalid JSON body"}, status=400)
        if not isinstance(body, dict):
            return web.json_response({"ok": False, "error": "JSON body must be an object"}, status=400)
        updated = False
        if "auto_apply_to_pc" in body:
            if not isinstance(body["auto_apply_to_pc"], bool):
                return web.json_response(
                    {"ok": False, "error": "'auto_apply_to_pc' must be a boolean"},
                    status=400,
                )
            service.store.set_auto_apply_to_pc(body["auto_apply_to_pc"])
            updated = True
        if "auto_sync_pc" in body:
            if not isinstance(body["auto_sync_pc"], bool):
                return web.json_response(
                    {"ok": False, "error": "'auto_sync_pc' must be a boolean"},
                    status=400,
                )
            service.store.set_auto_sync_pc(body["auto_sync_pc"])
            updated = True
        if not updated:
            return web.json_response(
                {"ok": False, "error": "Provide 'auto_apply_to_pc' and/or 'auto_sync_pc'"},
                status=400,
            )
        return web.json_response(
            {
                "ok": True,
                "auto_apply_to_pc": service.store.auto_apply_to_pc,
                "auto_sync_pc": service.store.auto_sync_pc,
            }
        )

    async def events(request: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse(
            status=200,
            headers={
                "Content-Type": "text/event-stream",
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )
        await resp.prepare(request)

        loop = asyncio.get_running_loop()
        queue = service.store.subscribe(loop)
        try:
            initial = service.store.snapshot()
            initial["tailscale_url"] = service.tailscale_url
            await resp.write(f"event: state\ndata: {json.dumps(initial)}\n\n".encode("utf-8"))

            while True:
                try:
                    payload = await asyncio.wait_for(queue.get(), timeout=25.0)
                    payload = dict(payload)
                    payload["tailscale_url"] = service.tailscale_url
                    await resp.write(f"event: state\ndata: {json.dumps(payload)}\n\n".encode("utf-8"))
                except asyncio.TimeoutError:
                    await resp.write(b": keepalive\n\n")
        except (asyncio.CancelledError, ConnectionResetError, BrokenPipeError):
            pass
        finally:
            service.store.unsubscribe(queue)
        return resp

    app.router.add_get("/", index)
    app.router.add_get("/manifest.json", manifest)
    app.router.add_get("/api/health", health)
    app.router.add_get("/api/state", get_state)
    app.router.add_post("/api/push", push)
    app.router.add_get("/api/pull", pull)
    app.router.add_post("/api/pc/push", pc_push)
    app.router.add_post("/api/pc/pull", pc_pull)
    app.router.add_get("/api/history", get_history)
    app.router.add_delete("/api/history", clear_history)
    app.router.add_delete("/api/history/{item_id}", delete_item)
    app.router.add_get("/api/settings", get_settings)
    app.router.add_post("/api/settings", update_settings)
    app.router.add_get("/api/events", events)

    return app
