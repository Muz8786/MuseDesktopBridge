"""FastAPI + WebSocket integration tests using MockInputBackend (no desktop interference)."""

from __future__ import annotations

import subprocess
import sys
import time

from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from backend.input_controller import MockInputBackend
from backend.server import create_app
from backend.window_manager import list_windows


def _launch_probe_window(title: str = "MuseServerTestProbe"):
    code = (
        "import ctypes, tkinter as tk\n"
        "ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))\n"
        "r = tk.Tk()\n"
        f"r.title('{title}')\n"
        "r.geometry('400x300+120+120')\n"
        "r.after(15000, r.destroy)\n"
        "r.mainloop()\n"
    )
    proc = subprocess.Popen([sys.executable, "-c", code])
    hwnd = 0
    for _ in range(40):
        time.sleep(0.1)
        for w in list_windows():
            if w.title == title:
                hwnd = w.hwnd
                break
        if hwnd:
            break
    return proc, hwnd


def test_auth_origin_and_mock_input_bridge_flow():
    mock_backend = MockInputBackend()
    app = create_app(host="127.0.0.1", port=8765, input_backend=mock_backend)
    client = TestClient(app)

    # Unauthorized targets call returns 401
    r_unauth = client.get("/api/targets")
    assert r_unauth.status_code == 401

    # DNS-rebinding Host header must be rejected with 403
    r_host = client.get("/api/health", headers={"host": "evil.example:8765"})
    assert r_host.status_code == 403

    # Security headers must be present on HTML/API responses
    r_idx = client.get("/")
    assert r_idx.headers.get("x-frame-options") == "DENY"
    assert r_idx.headers.get("x-content-type-options") == "nosniff"
    assert "content-security-policy" in r_idx.headers

    boot = client.get("/api/session/bootstrap").json()
    token = boot["session_token"]
    headers = {"X-Bridge-Token": token}

    # Clipboard read must be rejected while View-Only
    r_clip = client.get("/api/clipboard", headers=headers)
    assert r_clip.status_code == 403

    # Self-target capture (a window titled 'Muse Desktop Bridge') must be rejected cleanly
    self_proc, self_hwnd = _launch_probe_window(title="Muse Desktop Bridge - SelfTest")
    if self_hwnd > 0:
        try:
            r_self = client.post(
                "/api/capture/start",
                headers=headers,
                json={"target_type": "window", "hwnd": self_hwnd},
            )
            assert r_self.status_code == 400
            assert "recursion" in r_self.json()["detail"].lower()
        finally:
            self_proc.terminate()

    # Bad WebSocket origin is rejected
    try:
        with client.websocket_connect(
            f"/ws/bridge?token={token}",
            headers={"origin": "https://evil.example"},
        ):
            assert False, "Malicious origin should have been rejected"
    except WebSocketDisconnect as exc:
        assert exc.code == 4403

    proc, hwnd = _launch_probe_window()
    assert hwnd > 0
    try:
        # Start capture (starts in View-Only mode)
        r_start = client.post(
            "/api/capture/start",
            headers=headers,
            json={"target_type": "window", "hwnd": hwnd, "fps": 15, "quality": 75, "backend": "wgc"},
        )
        assert r_start.status_code == 200
        assert r_start.json()["security"]["control_authorized"] is False

        with client.websocket_connect(
            f"/ws/bridge?token={token}",
            headers={"origin": "http://127.0.0.1:8765"},
        ) as ws:
            # Verify ping/pong works
            ws.send_json({"type": "ping", "client_ts": 1234.5})
            pong_seen = False
            frame_seen = False
            for _ in range(25):
                msg = ws.receive()
                if msg.get("bytes"):
                    assert msg["bytes"][:4] == b"MDBF"
                    frame_seen = True
                elif msg.get("text"):
                    if '"pong"' in msg["text"]:
                        pong_seen = True
                if pong_seen and frame_seen:
                    break
            assert pong_seen is True
            assert frame_seen is True

            # Click while View-Only MUST be rejected
            ws.send_json({"type": "click", "norm_x": 0.5, "norm_y": 0.5})
            rejected = False
            for _ in range(10):
                m = ws.receive()
                if m.get("text") and '"input_rejected"' in m["text"]:
                    rejected = True
                    break
            assert rejected is True
            assert not any(ev["action"] != "release_all" for ev in mock_backend.events)

            # Authorize interaction explicitly
            r_auth = client.post(
                "/api/control/authorize",
                headers=headers,
                json={"target_type": "window", "hwnd": hwnd, "human_confirmed": True},
            )
            assert r_auth.status_code == 200

            # Send mouse down (drag start) + text input
            ws.send_json({"type": "mouse_down", "button": "left", "norm_x": 0.5, "norm_y": 0.5})
            ws.send_json({"type": "text_input", "text": "MuseOK"})
            ws.send_json({"type": "key_down", "key": "Shift"})

            acks = 0
            for _ in range(20):
                m = ws.receive()
                if m.get("text") and '"input_ack"' in m["text"]:
                    acks += 1
                    if acks >= 3:
                        break
            assert acks == 3
            assert "left" in mock_backend.held_buttons
            assert any(ev["action"] == "text" and ev["text"] == "MuseOK" for ev in mock_backend.events)

        # Exiting WebSocket context disconnects -> must auto-release held keys/buttons & revoke control!
        time.sleep(0.1)
        assert len(mock_backend.held_buttons) == 0
        assert len(mock_backend.held_vks) == 0
        assert any(ev["action"] == "release_all" for ev in mock_backend.events)
        health = client.get("/api/health").json()
        assert health["security"]["control_authorized"] is False

        # Action log must record session actions without raw text
        log_resp = client.get("/api/actions/log", headers=headers)
        assert log_resp.status_code == 200
        entries = log_resp.json()["entries"]
        assert any(e["action"] == "text_input" and e["detail"].get("text") == "<redacted:6 chars>" for e in entries)

        # Verify UIA element action blocks destructive "Close" without confirmation in safe_control
        client.post(
            "/api/control/authorize",
            headers=headers,
            json={"target_type": "window", "hwnd": hwnd, "human_confirmed": True, "preset": "safe_control"},
        )
        r_close = client.post(
            "/api/uia/act",
            headers=headers,
            json={"hwnd": hwnd, "name": "Close", "action": "click", "wait_ms": 200},
        )
        assert r_close.status_code == 200
        assert r_close.json()["ok"] is False
        assert r_close.json()["confirm_required"] is True

        # Split-screen endpoint must return cleanly without EnumWindows exception
        r_split = client.post("/api/window/split-screen", headers=headers)
        assert r_split.status_code == 200
        assert "ok" in r_split.json()

        # Live 30 <-> 60 FPS switch must update WGC target FPS without stopping capture
        r_fps = client.post("/api/capture/settings", headers=headers, json={"fps": 60})
        assert r_fps.status_code == 200
        assert r_fps.json()["capture"]["fps_target"] == 60
        r_fps30 = client.post("/api/capture/settings", headers=headers, json={"fps": 30})
        assert r_fps30.status_code == 200
        assert r_fps30.json()["capture"]["fps_target"] == 30

        # Agent Command API tests:
        # 1. View-Only must block /api/agent/command with 403
        client.post("/api/control/disable", headers=headers)
        r_vo = client.post(
            "/api/agent/command",
            headers=headers,
            json={"action": "type", "text": "blocked"},
        )
        assert r_vo.status_code == 403

        # 2. Safe Control allows safe commands, blocks non-allowlisted open_app, and confirms destructive Delete
        client.post(
            "/api/control/authorize",
            headers=headers,
            json={"target_type": "window", "hwnd": hwnd, "human_confirmed": True, "preset": "safe_control"},
        )
        r_bad_app = client.post(
            "/api/agent/command",
            headers=headers,
            json={"action": "open_app", "name": "powershell"},
        )
        assert r_bad_app.status_code == 400

        r_good_app = client.post(
            "/api/agent/command",
            headers=headers,
            json={"action": "open_app", "name": "notepad"},
        )
        assert r_good_app.status_code == 200 and r_good_app.json()["ok"] is True

        r_del = client.post(
            "/api/agent/command",
            headers=headers,
            json={"action": "key", "key": "Delete"},
        )
        assert r_del.status_code == 200
        assert r_del.json()["ok"] is False and r_del.json()["confirm_required"] is True

        r_del_ok = client.post(
            "/api/agent/command",
            headers=headers,
            json={"action": "key", "key": "Delete", "confirmed": True},
        )
        assert r_del_ok.status_code == 200 and r_del_ok.json()["ok"] is True

        # 3. Full Control allows type/click/key and ActionLog redacts typed text
        client.post(
            "/api/control/authorize",
            headers=headers,
            json={"target_type": "window", "hwnd": hwnd, "human_confirmed": True, "preset": "full_control"},
        )
        r_type = client.post(
            "/api/agent/command",
            headers=headers,
            json={"action": "type", "text": "AgentPass123"},
        )
        assert r_type.status_code == 200 and r_type.json()["ok"] is True
        log_after = client.get("/api/actions/log", headers=headers).json()["entries"]
        assert any(
            e["action"] == "agent_type" and e["detail"].get("text") == "<redacted:12 chars>"
            for e in log_after
        )

        client.post("/api/capture/stop", headers=headers)
    finally:
        proc.terminate()
