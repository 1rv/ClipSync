# ClipSync

Private two-way **iPhone ↔ Windows** clipboard sync over **Tailscale** — zero cloud relay, live Windows `Ctrl+C` sync, and 1-press iPhone Action Button shortcuts.

## Features

- **PC → iPhone (automatic on `Ctrl+C`)**: Native Windows clipboard listener (`AddClipboardFormatListener`) silently syncs copied text immediately. Automatically skips password-manager entries (`ExcludeClipboardContentFromMonitorProcessing`). Toggleable anytime in the tray menu or web UI.
- **iPhone → PC (Action Button or web app)**: Press your iPhone Action Button Shortcut or tap **Send Clipboard** in the mobile web app — text lands straight in your Windows clipboard with zero feedback loops.
- **Manual hotkeys still available**: `Ctrl+Alt+C` (push PC clipboard) and `Ctrl+Alt+V` (re-pull latest clip to PC clipboard).
- **Mobile-first web UI**: Live updates via SSE, recent clip history, quick compose/paste box, and built-in iPhone Shortcut setup guide.

## Running

- **Background (Windows tray icon, no terminal window)**: double-click `start_clipsync.bat` (or `pythonw start_clipsync.pyw`)
- **Terminal**: `python -m clipsync.app`
- **Tests**: `python -m unittest discover -s tests -v`

## Tailscale HTTPS Setup

Expose ClipSync privately to your tailnet over HTTPS (port 8443):

```powershell
tailscale serve --bg --https=8443 http://127.0.0.1:8787
```

## iPhone Action Button Setup

1. **Send to PC** Shortcut:
   - `Get Clipboard` → `Get Contents of URL` (`POST https://<your-host>.ts.net:8443/api/push?source=phone`, Request Body: **File** → **Clipboard**).
2. **Pull from PC** Shortcut:
   - `Get Contents of URL` (`GET https://<your-host>.ts.net:8443/api/pull`) → `Copy to Clipboard`.
3. Assign to **Settings → Action Button → Shortcut** (or bind **Pull from PC** to **Settings → Accessibility → Touch → Back Tap**).
