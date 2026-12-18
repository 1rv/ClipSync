"""Windows system tray icon, native notifications, and global hotkeys."""

from __future__ import annotations

import ctypes
import threading
import webbrowser
from pathlib import Path
from typing import Callable

import win32api
import win32con
import win32gui
from PIL import Image, ImageDraw

from .server import ClipSyncService

WM_TRAYICON = win32con.WM_USER + 20
WM_NOTIFY_BALLOON = win32con.WM_USER + 21
WM_CLIPBOARDUPDATE = 0x031D

HOTKEY_PUSH_PC = 1
HOTKEY_PULL_PC = 2

MENU_PUSH_PC = 1001
MENU_PULL_PC = 1002
MENU_AUTO_APPLY = 1003
MENU_AUTO_SYNC_PC = 1007
MENU_OPEN_UI = 1004
MENU_COPY_URL = 1005
MENU_QUIT = 1006

MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_NOREPEAT = 0x4000


def _ensure_icon_file(icon_path: Path) -> Path:
    """Generate a crisp clipboard .ico file if it does not already exist."""
    if icon_path.exists():
        return icon_path
    icon_path.parent.mkdir(parents=True, exist_ok=True)
    size = 64
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    # Rounded blue background
    draw.rounded_rectangle((4, 8, 60, 62), radius=12, fill=(37, 99, 235, 255))
    # White clipboard body
    draw.rounded_rectangle((14, 16, 50, 54), radius=6, fill=(255, 255, 255, 255))
    # Clipboard top clip
    draw.rounded_rectangle((22, 9, 42, 20), radius=4, fill=(219, 234, 254, 255), outline=(37, 99, 235, 255), width=2)
    # Two clean text lines inside clipboard
    draw.rounded_rectangle((20, 28, 44, 33), radius=2, fill=(37, 99, 235, 255))
    draw.rounded_rectangle((20, 38, 38, 43), radius=2, fill=(96, 165, 250, 255))
    img.save(icon_path, format="ICO", sizes=[(16, 16), (32, 32), (48, 48), (64, 64)])
    return icon_path


class WindowsDesktopHost:
    """Runs the Win32 message loop for the tray icon and global hotkeys on its own thread."""

    def __init__(
        self,
        service: ClipSyncService,
        local_url: str,
        icon_path: Path,
        on_quit: Callable[[], None],
    ) -> None:
        self._service = service
        self._local_url = local_url
        self._icon_path = icon_path
        self._on_quit = on_quit

        self._hwnd: int | None = None
        self._hicon: int | None = None
        self._tray_added = False
        self._clipboard_listener_added = False
        self._taskbar_created_msg = win32gui.RegisterWindowMessage("TaskbarCreated")
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._pending_notice: tuple[str, str] | None = None
        self._notice_lock = threading.Lock()
        self._hotkeys_registered: list[int] = []

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="clipsync-win32", daemon=True)
        self._thread.start()
        self._ready.wait(timeout=5.0)

    def stop(self) -> None:
        hwnd = self._hwnd
        if hwnd:
            try:
                win32gui.PostMessage(hwnd, win32con.WM_CLOSE, 0, 0)
            except Exception:
                pass
        if self._thread and self._thread.is_alive() and threading.current_thread() is not self._thread:
            self._thread.join(timeout=3.0)

    def notify(self, title: str, message: str) -> None:
        hwnd = self._hwnd
        if not hwnd:
            return
        with self._notice_lock:
            self._pending_notice = (title[:63], message[:255])
        try:
            win32gui.PostMessage(hwnd, WM_NOTIFY_BALLOON, 0, 0)
        except Exception:
            pass

    def _run(self) -> None:
        hinst = win32api.GetModuleHandle(None)
        class_name = f"ClipSyncTrayWindow_{id(self)}"

        wndclass = win32gui.WNDCLASS()
        wndclass.hInstance = hinst
        wndclass.lpszClassName = class_name
        wndclass.lpfnWndProc = {
            win32con.WM_HOTKEY: self._on_hotkey,
            WM_CLIPBOARDUPDATE: self._on_clipboard_update,
            WM_TRAYICON: self._on_tray_event,
            WM_NOTIFY_BALLOON: self._on_balloon_request,
            self._taskbar_created_msg: self._on_taskbar_created,
            win32con.WM_COMMAND: self._on_command,
            win32con.WM_CLOSE: self._on_close,
            win32con.WM_DESTROY: self._on_destroy,
        }
        atom = win32gui.RegisterClass(wndclass)

        style = win32con.WS_OVERLAPPED | win32con.WS_SYSMENU
        self._hwnd = win32gui.CreateWindow(
            atom,
            "ClipSync",
            style,
            0,
            0,
            win32con.CW_USEDEFAULT,
            win32con.CW_USEDEFAULT,
            0,
            0,
            hinst,
            None,
        )
        win32gui.UpdateWindow(self._hwnd)

        icon_file = _ensure_icon_file(self._icon_path)
        self._hicon = win32gui.LoadImage(
            0,
            str(icon_file),
            win32con.IMAGE_ICON,
            0,
            0,
            win32con.LR_LOADFROMFILE | win32con.LR_DEFAULTSIZE,
        )

        self._register_hotkeys()
        self._add_clipboard_listener()
        self._add_tray_icon()
        self._ready.set()

        win32gui.PumpMessages()

    def _add_clipboard_listener(self) -> None:
        if self._hwnd is None:
            return
        try:
            self._clipboard_listener_added = bool(
                ctypes.windll.user32.AddClipboardFormatListener(self._hwnd)
            )
        except Exception:
            self._clipboard_listener_added = False

    def _remove_clipboard_listener(self) -> None:
        if self._hwnd is not None and self._clipboard_listener_added:
            try:
                ctypes.windll.user32.RemoveClipboardFormatListener(self._hwnd)
            except Exception:
                pass
            self._clipboard_listener_added = False

    def _on_clipboard_update(self, hwnd: int, msg: int, wparam: int, lparam: int) -> int:
        try:
            self._service.sync_from_pc_if_changed()
        except Exception:
            pass
        return 0

    def _on_taskbar_created(self, hwnd: int, msg: int, wparam: int, lparam: int) -> int:
        self._tray_added = False
        self._add_tray_icon()
        return 0

    def _add_tray_icon(self) -> None:
        if self._hwnd is None or self._hicon is None:
            return
        flags = win32gui.NIF_ICON | win32gui.NIF_MESSAGE | win32gui.NIF_TIP
        nid = (self._hwnd, 0, flags, WM_TRAYICON, self._hicon, "ClipSync (Ctrl+Alt+C push / Ctrl+Alt+V pull)")
        try:
            win32gui.Shell_NotifyIcon(win32gui.NIM_ADD, nid)
            self._tray_added = True
        except Exception:
            self._tray_added = False

    def _remove_tray_icon(self) -> None:
        if self._hwnd is not None and self._tray_added:
            try:
                win32gui.Shell_NotifyIcon(win32gui.NIM_DELETE, (self._hwnd, 0))
            except Exception:
                pass
            self._tray_added = False

    def _register_hotkeys(self) -> None:
        assert self._hwnd is not None
        user32 = ctypes.windll.user32
        mods = MOD_CONTROL | MOD_ALT | MOD_NOREPEAT
        if user32.RegisterHotKey(self._hwnd, HOTKEY_PUSH_PC, mods, ord("C")):
            self._hotkeys_registered.append(HOTKEY_PUSH_PC)
        if user32.RegisterHotKey(self._hwnd, HOTKEY_PULL_PC, mods, ord("V")):
            self._hotkeys_registered.append(HOTKEY_PULL_PC)

    def _unregister_hotkeys(self) -> None:
        if self._hwnd is None:
            return
        user32 = ctypes.windll.user32
        for hk_id in self._hotkeys_registered:
            try:
                user32.UnregisterHotKey(self._hwnd, hk_id)
            except Exception:
                pass
        self._hotkeys_registered.clear()

    def _on_balloon_request(self, hwnd: int, msg: int, wparam: int, lparam: int) -> int:
        with self._notice_lock:
            notice = self._pending_notice
            self._pending_notice = None
        if notice and self._hicon is not None and self._tray_added:
            title, body = notice
            flags = win32gui.NIF_ICON | win32gui.NIF_MESSAGE | win32gui.NIF_TIP | win32gui.NIF_INFO
            nid = (
                hwnd,
                0,
                flags,
                WM_TRAYICON,
                self._hicon,
                "ClipSync",
                body,
                1500,
                title,
                win32gui.NIIF_NOSOUND,
            )
            try:
                win32gui.Shell_NotifyIcon(win32gui.NIM_MODIFY, nid)
            except Exception:
                pass
        return 0

    def _on_hotkey(self, hwnd: int, msg: int, wparam: int, lparam: int) -> int:
        if wparam == HOTKEY_PUSH_PC:
            self._trigger_push_pc()
        elif wparam == HOTKEY_PULL_PC:
            self._trigger_pull_pc()
        return 0

    def _trigger_push_pc(self) -> None:
        try:
            self._service.push_from_pc()
        except Exception as err:
            self.notify("ClipSync", str(err))

    def _trigger_pull_pc(self) -> None:
        try:
            self._service.pull_to_pc()
        except Exception as err:
            self.notify("ClipSync", str(err))

    def _on_tray_event(self, hwnd: int, msg: int, wparam: int, lparam: int) -> int:
        if lparam == win32con.WM_RBUTTONUP:
            self._show_menu()
        elif lparam == win32con.WM_LBUTTONDBLCLK:
            webbrowser.open(self._local_url)
        return 0

    def _show_menu(self) -> None:
        assert self._hwnd is not None
        menu = win32gui.CreatePopupMenu()
        win32gui.AppendMenu(menu, win32con.MF_STRING, MENU_PUSH_PC, "Push PC Clipboard\tCtrl+Alt+C")
        win32gui.AppendMenu(menu, win32con.MF_STRING, MENU_PULL_PC, "Pull to PC Clipboard\tCtrl+Alt+V")
        win32gui.AppendMenu(menu, win32con.MF_SEPARATOR, 0, "")
        sync_flag = win32con.MF_CHECKED if self._service.store.auto_sync_pc else win32con.MF_UNCHECKED
        win32gui.AppendMenu(menu, win32con.MF_STRING | sync_flag, MENU_AUTO_SYNC_PC, "Auto-sync PC clipboard (Ctrl+C)")
        check_flag = win32con.MF_CHECKED if self._service.store.auto_apply_to_pc else win32con.MF_UNCHECKED
        win32gui.AppendMenu(menu, win32con.MF_STRING | check_flag, MENU_AUTO_APPLY, "Auto-apply phone pushes to PC")
        win32gui.AppendMenu(menu, win32con.MF_STRING, MENU_OPEN_UI, "Open Web UI")
        if self._service.tailscale_url:
            win32gui.AppendMenu(menu, win32con.MF_STRING, MENU_COPY_URL, "Copy Tailscale URL")
        win32gui.AppendMenu(menu, win32con.MF_SEPARATOR, 0, "")
        win32gui.AppendMenu(menu, win32con.MF_STRING, MENU_QUIT, "Quit ClipSync")

        pos = win32gui.GetCursorPos()
        win32gui.SetForegroundWindow(self._hwnd)
        win32gui.TrackPopupMenu(
            menu,
            win32con.TPM_LEFTALIGN | win32con.TPM_BOTTOMALIGN,
            pos[0],
            pos[1],
            0,
            self._hwnd,
            None,
        )
        win32gui.PostMessage(self._hwnd, win32con.WM_NULL, 0, 0)
        win32gui.DestroyMenu(menu)

    def _on_command(self, hwnd: int, msg: int, wparam: int, lparam: int) -> int:
        cmd = win32api.LOWORD(wparam)
        if cmd == MENU_PUSH_PC:
            self._trigger_push_pc()
        elif cmd == MENU_PULL_PC:
            self._trigger_pull_pc()
        elif cmd == MENU_AUTO_SYNC_PC:
            new_val = not self._service.store.auto_sync_pc
            self._service.store.set_auto_sync_pc(new_val)
            status = "ON" if new_val else "OFF"
            self.notify("ClipSync", f"Auto-sync PC clipboard (Ctrl+C): {status}")
        elif cmd == MENU_AUTO_APPLY:
            new_val = not self._service.store.auto_apply_to_pc
            self._service.store.set_auto_apply_to_pc(new_val)
            status = "ON" if new_val else "OFF"
            self.notify("ClipSync", f"Auto-apply phone pushes to PC: {status}")
        elif cmd == MENU_OPEN_UI:
            webbrowser.open(self._local_url)
        elif cmd == MENU_COPY_URL and self._service.tailscale_url:
            self._service.clipboard.set_text(self._service.tailscale_url)
            self.notify("ClipSync", f"Copied URL: {self._service.tailscale_url}")
        elif cmd == MENU_QUIT:
            self._on_quit()
            win32gui.PostMessage(hwnd, win32con.WM_CLOSE, 0, 0)
        return 0

    def _on_close(self, hwnd: int, msg: int, wparam: int, lparam: int) -> int:
        win32gui.DestroyWindow(hwnd)
        return 0

    def _on_destroy(self, hwnd: int, msg: int, wparam: int, lparam: int) -> int:
        self._remove_clipboard_listener()
        self._unregister_hotkeys()
        self._remove_tray_icon()
        self._hwnd = None
        win32gui.PostQuitMessage(0)
        return 0
