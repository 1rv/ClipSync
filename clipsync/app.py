"""ClipSync application entrypoint."""

from __future__ import annotations

import argparse
import asyncio
import json
import signal
import subprocess
from pathlib import Path

from aiohttp import web

from .clipboard import WindowsClipboard
from .desktop import WindowsDesktopHost
from .server import ClipSyncService, create_app
from .store import ClipStore

APP_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = APP_ROOT / "data"


def detect_tailscale_url(https_port: int) -> str:
    """Detect this machine's Tailscale MagicDNS HTTPS URL if Tailscale is running."""
    try:
        out = subprocess.check_output(
            ["tailscale", "status", "--json"],
            stderr=subprocess.DEVNULL,
            timeout=3,
        )
        data = json.loads(out.decode("utf-8"))
        dns_name = data.get("Self", {}).get("DNSName", "").rstrip(".")
        if dns_name:
            if https_port == 443:
                return f"https://{dns_name}"
            return f"https://{dns_name}:{https_port}"
    except Exception:
        pass
    return ""


async def run_server(
    host: str,
    port: int,
    https_port: int,
    enable_tray: bool,
    state_path: Path,
) -> None:
    tailscale_url = detect_tailscale_url(https_port)
    local_url = f"http://{host}:{port}"

    store = ClipStore(state_path=state_path)
    clipboard = WindowsClipboard()
    service = ClipSyncService(
        store=store,
        clipboard=clipboard,
        tailscale_url=tailscale_url,
    )
    app = create_app(service)

    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, host=host, port=port)
    await site.start()

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()

    def request_stop() -> None:
        if not loop.is_closed():
            loop.call_soon_threadsafe(stop_event.set)

    desktop: WindowsDesktopHost | None = None
    if enable_tray:
        desktop = WindowsDesktopHost(
            service=service,
            local_url=local_url,
            icon_path=DATA_DIR / "clipsync.ico",
            on_quit=request_stop,
        )
        desktop.start()
        service.set_notifier(desktop.notify)

    print(f"ClipSync running on {local_url}")
    if tailscale_url:
        print(f"Tailscale URL: {tailscale_url}")
    if enable_tray:
        print("Hotkeys: Ctrl+Alt+C (push PC clipboard) | Ctrl+Alt+V (pull to PC clipboard)")

    try:
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                signal.signal(sig, lambda *_: request_stop())
            except Exception:
                pass
        await stop_event.wait()
    finally:
        if desktop is not None:
            desktop.stop()
        await runner.cleanup()


def main() -> None:
    parser = argparse.ArgumentParser(description="ClipSync — iPhone <-> Windows clipboard sync over Tailscale")
    parser.add_argument("--host", default="127.0.0.1", help="Local bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8787, help="Local HTTP port (default: 8787)")
    parser.add_argument("--https-port", type=int, default=8443, help="Tailscale HTTPS port (default: 8443)")
    parser.add_argument("--no-tray", action="store_true", help="Disable Windows tray icon and global hotkeys")
    parser.add_argument(
        "--state-file",
        type=Path,
        default=DATA_DIR / "state.json",
        help="Path to history/settings state file",
    )
    args = parser.parse_args()

    try:
        asyncio.run(
            run_server(
                host=args.host,
                port=args.port,
                https_port=args.https_port,
                enable_tray=not args.no_tray,
                state_path=args.state_file,
            )
        )
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
