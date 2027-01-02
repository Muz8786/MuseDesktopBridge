"""Live Windows Notepad E2E test verifying Agent Command open_app + type exact text and clipboard restoration."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from fastapi.testclient import TestClient
import win32clipboard
import win32con

from backend.input_controller import Win32InputBackend
from backend.server import create_app
from backend.uia_bridge import read_window_text_uia
from backend.window_manager import activate_window, get_foreground_hwnd, list_windows


def _read_clipboard_text() -> tuple[bool, str]:
    for _ in range(6):
        try:
            win32clipboard.OpenClipboard()
            try:
                if win32clipboard.IsClipboardFormatAvailable(win32con.CF_UNICODETEXT):
                    return True, str(win32clipboard.GetClipboardData(win32con.CF_UNICODETEXT) or "")
                return False, ""
            finally:
                win32clipboard.CloseClipboard()
        except Exception:
            time.sleep(0.03)
    return False, ""


def _write_clipboard_text(text: str) -> None:
    for _ in range(6):
        try:
            win32clipboard.OpenClipboard()
            try:
                win32clipboard.EmptyClipboard()
                win32clipboard.SetClipboardData(win32con.CF_UNICODETEXT, text)
                return
            finally:
                win32clipboard.CloseClipboard()
        except Exception:
            time.sleep(0.03)


def test_real_notepad_agent_command_long_sentence_exact_match():
    """Verify real Win11 Notepad receives exact short & long sentences via Agent Command without dropped chars."""
    had_prev_clip, prev_clip = _read_clipboard_text()
    sentinel_clip = "MUSE_BRIDGE_CLIPBOARD_SENTINEL_98765"

    fd, tmp_path = tempfile.mkstemp(prefix="muse_e2e_", suffix=".txt")
    os.close(fd)
    temp_file = Path(tmp_path)
    temp_file.write_text("", encoding="utf-8")

    # Open an isolated Notepad tab on an empty temporary file so existing user tabs stay untouched
    before_hwnds = {w.hwnd for w in list_windows() if w.process_name.lower() == "notepad.exe"}
    subprocess.Popen(["notepad.exe", str(temp_file)])
    notepad_hwnd = 0
    for _ in range(30):
        time.sleep(0.15)
        for w in list_windows():
            if w.process_name.lower() == "notepad.exe":
                if w.hwnd not in before_hwnds or temp_file.stem in w.title:
                    notepad_hwnd = w.hwnd
                    break
        if notepad_hwnd:
            break
    assert notepad_hwnd > 0, "Expected Notepad window for temporary file"

    backend = Win32InputBackend()
    app = create_app(host="127.0.0.1", port=8765, input_backend=backend)
    client = TestClient(app)
    token = client.get("/api/session/bootstrap").json()["session_token"]
    headers = {"X-Bridge-Token": token}

    try:
        r_cap = client.post(
            "/api/capture/start",
            headers=headers,
            json={"target_type": "window", "hwnd": notepad_hwnd, "fps": 15},
        )
        assert r_cap.status_code == 200
        r_auth = client.post(
            "/api/control/authorize",
            headers=headers,
            json={
                "target_type": "window",
                "hwnd": notepad_hwnd,
                "human_confirmed": True,
                "preset": "full_control",
            },
        )
        assert r_auth.status_code == 200

        # Wait 500ms for WinUI 3 Notepad editor initialization
        time.sleep(0.5)
        _write_clipboard_text(sentinel_clip)

        # 1. Exact repro phrase from bug report
        short_phrase = "hello world agent command works"
        before1 = read_window_text_uia(notepad_hwnd)
        r1 = client.post(
            "/api/agent/command",
            headers=headers,
            json={"action": "type", "text": short_phrase},
        )
        assert r1.status_code == 200
        b1 = r1.json()
        assert b1["ok"] is True
        assert b1["verified"] is True
        actual1 = (read_window_text_uia(notepad_hwnd) or "").replace("\r\n", "\n").replace("\r", "\n")
        assert actual1 == short_phrase, f"before={before1!r}, resp={b1!r}, actual={actual1!r}"

        # Verify clipboard sentinel was preserved after type
        has_clip, clip_now = _read_clipboard_text()
        assert has_clip is True and clip_now == sentinel_clip

        # Clear editor (Ctrl+A + Backspace) before long sentence check
        backend.key_down(0x11)
        backend.key_down(ord("A"))
        backend.key_up(ord("A"))
        backend.key_up(0x11)
        time.sleep(0.05)
        backend.key_down(0x08)
        backend.key_up(0x08)
        time.sleep(0.1)

        # 2. Long sentence exact-text assertion
        long_sentence = (
            "The quick brown fox jumps over the lazy dog while Muse Desktop Bridge "
            "types 1234567890 characters reliably without drops or repeats!"
        )
        r2 = client.post(
            "/api/agent/command",
            headers=headers,
            json={"action": "type", "text": long_sentence},
        )
        assert r2.status_code == 200
        b2 = r2.json()
        assert b2["ok"] is True
        assert b2["verified"] is True
        actual2 = (read_window_text_uia(notepad_hwnd) or "").replace("\r\n", "\n").replace("\r", "\n")
        assert actual2 == long_sentence

        # Cleanly clear and close only our temporary Notepad tab
        activate_window(notepad_hwnd)
        if get_foreground_hwnd() == notepad_hwnd:
            backend.key_down(0x11)
            backend.key_down(ord("A"))
            backend.key_up(ord("A"))
            backend.key_up(0x11)
            time.sleep(0.05)
            backend.key_down(0x08)
            backend.key_up(0x08)
            time.sleep(0.08)
            backend.key_down(0x11)
            backend.key_down(ord("W"))
            backend.key_up(ord("W"))
            backend.key_up(0x11)
            time.sleep(0.15)
    finally:
        client.post("/api/capture/stop", headers=headers)
        if had_prev_clip:
            _write_clipboard_text(prev_clip)
        try:
            temp_file.unlink(missing_ok=True)
        except Exception:
            pass


def test_real_open_app_notepad_then_immediate_type_exact_match():
    """Verify exact repro flow: open_app('notepad') followed immediately by type('hello world agent command works')."""
    had_prev_clip, prev_clip = _read_clipboard_text()
    backend = Win32InputBackend()
    app = create_app(host="127.0.0.1", port=8765, input_backend=backend)
    client = TestClient(app)
    token = client.get("/api/session/bootstrap").json()["session_token"]
    headers = {"X-Bridge-Token": token}
    opened_hwnd = 0

    try:
        r_cap = client.post(
            "/api/capture/start",
            headers=headers,
            json={"target_type": "desktop", "monitor_index": 1, "fps": 15},
        )
        assert r_cap.status_code == 200
        r_auth = client.post(
            "/api/control/authorize",
            headers=headers,
            json={"target_type": "desktop", "monitor_index": 1, "human_confirmed": True, "preset": "full_control"},
        )
        assert r_auth.status_code == 200

        r_open = client.post(
            "/api/agent/command",
            headers=headers,
            json={"action": "open_app", "name": "notepad"},
        )
        assert r_open.status_code == 200
        open_body = r_open.json()
        assert open_body["ok"] is True
        opened_hwnd = int(open_body.get("hwnd") or 0)
        assert opened_hwnd > 0

        phrase = "hello world agent command works"
        r_type = client.post(
            "/api/agent/command",
            headers=headers,
            json={"action": "type", "text": phrase},
        )
        assert r_type.status_code == 200
        type_body = r_type.json()
        assert type_body["ok"] is True
        assert type_body["verified"] is True, f"Expected UIA verified=True, got {type_body!r}"
        actual = (read_window_text_uia(opened_hwnd) or "").replace("\r\n", "\n").replace("\r", "\n")
        assert actual == phrase
    finally:
        if opened_hwnd > 0:
            activate_window(opened_hwnd)
            if get_foreground_hwnd() == opened_hwnd:
                backend.key_down(0x11)
                backend.key_down(ord("A"))
                backend.key_up(ord("A"))
                backend.key_up(0x11)
                time.sleep(0.05)
                backend.key_down(0x08)
                backend.key_up(0x08)
                time.sleep(0.08)
                backend.key_down(0x11)
                backend.key_down(ord("W"))
                backend.key_up(ord("W"))
                backend.key_up(0x11)
                time.sleep(0.15)
        client.post("/api/capture/stop", headers=headers)
        if had_prev_clip:
            _write_clipboard_text(prev_clip)


def test_real_paced_unicode_fallback_exact_match():
    """Verify real 22ms KEYEVENTF_UNICODE per-char fallback types exact text into a standard Win32 Text control."""
    fd, out_p = tempfile.mkstemp(prefix="muse_tk_", suffix=".txt")
    os.close(fd)
    code = (
        "import tkinter as tk\n"
        "r = tk.Tk()\n"
        "r.title('MuseUnicodeFallbackProbe')\n"
        "t = tk.Text(r, width=60, height=5)\n"
        "t.pack()\n"
        "t.focus_set()\n"
        "def dump():\n"
        f"    with open({out_p!r}, 'w', encoding='utf-8') as f:\n"
        "        f.write(t.get('1.0', 'end-1c'))\n"
        "    r.destroy()\n"
        "r.after(2800, dump)\n"
        "r.mainloop()\n"
    )
    proc = subprocess.Popen([sys.executable, "-c", code])
    hwnd = 0
    try:
        for _ in range(30):
            time.sleep(0.1)
            for w in list_windows():
                if w.title == "MuseUnicodeFallbackProbe":
                    hwnd = w.hwnd
                    break
            if hwnd:
                break
        assert hwnd > 0
        activate_window(hwnd)
        time.sleep(0.15)
        backend = Win32InputBackend()
        phrase = "Paced SendInput fallback 1234567890 works cleanly!"
        backend.send_unicode_text(phrase, delay_ms=22.0)
        proc.wait(timeout=6)
        got = Path(out_p).read_text(encoding="utf-8")
        assert got == phrase
    finally:
        if proc.poll() is None:
            proc.terminate()
        Path(out_p).unlink(missing_ok=True)


