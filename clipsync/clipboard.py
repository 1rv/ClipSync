"""Windows clipboard access with retry handling and password-manager exclusion support."""

from __future__ import annotations

import ctypes
import time
from typing import Protocol

import win32clipboard
import win32con

_CF_EXCLUDE_MONITOR = win32clipboard.RegisterClipboardFormat("ExcludeClipboardContentFromMonitorProcessing")


class ClipboardBackend(Protocol):
    def get_text(self, respect_exclude: bool = False) -> str | None: ...
    def set_text(self, text: str) -> None: ...
    def get_sequence_number(self) -> int: ...


class WindowsClipboard:
    """Reads and writes Unicode text on the Windows system clipboard."""

    def __init__(self, retries: int = 12, retry_delay: float = 0.015) -> None:
        self._retries = retries
        self._retry_delay = retry_delay

    def _open(self) -> None:
        last_err: Exception | None = None
        for _ in range(self._retries):
            try:
                win32clipboard.OpenClipboard()
                return
            except Exception as err:
                last_err = err
                time.sleep(self._retry_delay)
        raise RuntimeError(f"Could not open Windows clipboard: {last_err}")

    def get_sequence_number(self) -> int:
        return int(ctypes.windll.user32.GetClipboardSequenceNumber())

    def get_text(self, respect_exclude: bool = False) -> str | None:
        self._open()
        try:
            if respect_exclude and win32clipboard.IsClipboardFormatAvailable(_CF_EXCLUDE_MONITOR):
                return None
            if not win32clipboard.IsClipboardFormatAvailable(win32con.CF_UNICODETEXT):
                return None
            data = win32clipboard.GetClipboardData(win32con.CF_UNICODETEXT)
            if not isinstance(data, str) or len(data) == 0:
                return None
            return data
        finally:
            win32clipboard.CloseClipboard()

    def set_text(self, text: str) -> None:
        self._open()
        try:
            win32clipboard.EmptyClipboard()
            win32clipboard.SetClipboardText(text, win32con.CF_UNICODETEXT)
        finally:
            win32clipboard.CloseClipboard()
