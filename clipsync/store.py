"""Thread-safe clipboard history store with JSON persistence and SSE pub/sub."""

from __future__ import annotations

import asyncio
import json
import threading
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class ClipItem:
    id: str
    text: str
    source: str  # "pc", "phone", "web"
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def preview(self, limit: int = 80) -> str:
        collapsed = " ".join(self.text.split())
        if len(collapsed) <= limit:
            return collapsed
        return collapsed[: limit - 1] + "…"


class ClipStore:
    """Stores recent synced clips, settings, and notifies SSE subscribers."""

    def __init__(
        self,
        state_path: Path | None = None,
        max_history: int = 30,
        auto_apply_to_pc: bool = True,
        auto_sync_pc: bool = True,
    ) -> None:
        self._lock = threading.RLock()
        self._state_path = state_path
        self._max_history = max_history
        self._auto_apply_to_pc = auto_apply_to_pc
        self._auto_sync_pc = auto_sync_pc
        self._items: list[ClipItem] = []
        self._subscribers: list[tuple[asyncio.AbstractEventLoop, asyncio.Queue[dict[str, Any]]]] = []
        if self._state_path is not None:
            self._load()

    @property
    def auto_apply_to_pc(self) -> bool:
        with self._lock:
            return self._auto_apply_to_pc

    def set_auto_apply_to_pc(self, enabled: bool) -> bool:
        with self._lock:
            self._auto_apply_to_pc = bool(enabled)
            self._save_locked()
            snapshot = self._snapshot_locked()
        self._broadcast(snapshot)
        return self._auto_apply_to_pc

    @property
    def auto_sync_pc(self) -> bool:
        with self._lock:
            return self._auto_sync_pc

    def set_auto_sync_pc(self, enabled: bool) -> bool:
        with self._lock:
            self._auto_sync_pc = bool(enabled)
            self._save_locked()
            snapshot = self._snapshot_locked()
        self._broadcast(snapshot)
        return self._auto_sync_pc

    def latest(self) -> ClipItem | None:
        with self._lock:
            return self._items[0] if self._items else None

    def get(self, item_id: str) -> ClipItem | None:
        with self._lock:
            for item in self._items:
                if item.id == item_id:
                    return item
            return None

    def history(self) -> list[ClipItem]:
        with self._lock:
            return list(self._items)

    def add(self, text: str, source: str) -> ClipItem:
        now = datetime.now(timezone.utc).isoformat()
        with self._lock:
            if self._items and self._items[0].text == text:
                item = ClipItem(
                    id=self._items[0].id,
                    text=text,
                    source=source,
                    created_at=now,
                )
                self._items[0] = item
            else:
                item = ClipItem(
                    id=uuid.uuid4().hex[:12],
                    text=text,
                    source=source,
                    created_at=now,
                )
                self._items.insert(0, item)
                if len(self._items) > self._max_history:
                    self._items = self._items[: self._max_history]
            self._save_locked()
            snapshot = self._snapshot_locked()
        self._broadcast(snapshot)
        return item

    def delete(self, item_id: str) -> bool:
        with self._lock:
            before = len(self._items)
            self._items = [item for item in self._items if item.id != item_id]
            removed = len(self._items) < before
            if removed:
                self._save_locked()
                snapshot = self._snapshot_locked()
            else:
                snapshot = None
        if snapshot is not None:
            self._broadcast(snapshot)
        return removed

    def clear(self) -> None:
        with self._lock:
            self._items.clear()
            self._save_locked()
            snapshot = self._snapshot_locked()
        self._broadcast(snapshot)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return self._snapshot_locked()

    def _snapshot_locked(self) -> dict[str, Any]:
        return {
            "latest": self._items[0].to_dict() if self._items else None,
            "history": [item.to_dict() for item in self._items],
            "settings": {
                "auto_apply_to_pc": self._auto_apply_to_pc,
                "auto_sync_pc": self._auto_sync_pc,
            },
        }

    def subscribe(self, loop: asyncio.AbstractEventLoop) -> asyncio.Queue[dict[str, Any]]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=16)
        with self._lock:
            self._subscribers.append((loop, queue))
        return queue

    def unsubscribe(self, queue: asyncio.Queue[dict[str, Any]]) -> None:
        with self._lock:
            self._subscribers = [(lp, q) for lp, q in self._subscribers if q is not queue]

    def _broadcast(self, payload: dict[str, Any]) -> None:
        with self._lock:
            subs = list(self._subscribers)
        for loop, queue in subs:
            if loop.is_closed():
                continue
            loop.call_soon_threadsafe(self._enqueue_latest, queue, payload)

    @staticmethod
    def _enqueue_latest(queue: asyncio.Queue[dict[str, Any]], payload: dict[str, Any]) -> None:
        if queue.full():
            try:
                queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
        try:
            queue.put_nowait(payload)
        except asyncio.QueueFull:
            pass

    def _load(self) -> None:
        assert self._state_path is not None
        if not self._state_path.exists():
            return
        try:
            raw = json.loads(self._state_path.read_text(encoding="utf-8"))
        except Exception:
            return
        if isinstance(raw, dict):
            if isinstance(raw.get("auto_apply_to_pc"), bool):
                self._auto_apply_to_pc = raw["auto_apply_to_pc"]
            if isinstance(raw.get("auto_sync_pc"), bool):
                self._auto_sync_pc = raw["auto_sync_pc"]
            items = raw.get("items", [])
            if isinstance(items, list):
                loaded: list[ClipItem] = []
                for entry in items[: self._max_history]:
                    if (
                        isinstance(entry, dict)
                        and isinstance(entry.get("id"), str)
                        and isinstance(entry.get("text"), str)
                        and isinstance(entry.get("source"), str)
                        and isinstance(entry.get("created_at"), str)
                    ):
                        loaded.append(
                            ClipItem(
                                id=entry["id"],
                                text=entry["text"],
                                source=entry["source"],
                                created_at=entry["created_at"],
                            )
                        )
                self._items = loaded

    def _save_locked(self) -> None:
        if self._state_path is None:
            return
        self._state_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "auto_apply_to_pc": self._auto_apply_to_pc,
            "auto_sync_pc": self._auto_sync_pc,
            "items": [item.to_dict() for item in self._items],
        }
        tmp = self._state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self._state_path)
