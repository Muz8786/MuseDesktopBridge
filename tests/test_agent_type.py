"""Unit and FastAPI integration tests for Agent Command typing reliability, fallback pacing, and UIA verification."""

from __future__ import annotations

from types import SimpleNamespace

from fastapi.testclient import TestClient

from backend.input_controller import (
    INPUT,
    KEYEVENTF_KEYUP,
    KEYEVENTF_UNICODE,
    InputController,
    MockInputBackend,
    Win32InputBackend,
)
from backend.server import create_app


class _FakeClipboardBackend:
    """Minimal stand-in implementing paste_text_via_clipboard + send_unicode_text without Win32 side effects."""

    def __init__(self, paste_ok: bool = True) -> None:
        self.paste_ok = paste_ok
        self.calls: list[tuple[str, str]] = []
        self.held_buttons: set[str] = set()
        self.held_vks: set[int] = set()

    def move_mouse(self, x: int, y: int) -> None:
        pass

    def mouse_down(self, x: int, y: int, button: str) -> None:
        pass

    def mouse_up(self, x: int, y: int, button: str) -> None:
        pass

    def scroll(self, x: int, y: int, delta_x: int, delta_y: int) -> None:
        pass

    def key_down(self, vk: int) -> None:
        pass

    def key_up(self, vk: int) -> None:
        pass

    def paste_text_via_clipboard(self, text: str) -> bool:
        self.calls.append(("paste", text))
        return self.paste_ok

    def send_unicode_text(self, text: str, delay_ms: float = 18.0) -> None:
        self.calls.append(("send_unicode", text))

    def release_all(self) -> list[str]:
        return []


def test_input_controller_prefers_clipboard_and_falls_back_cleanly():
    ok_backend = _FakeClipboardBackend(paste_ok=True)
    ctrl = InputController(backend=ok_backend)
    res = ctrl.dispatch({"type": "text_input", "text": "hello world"}, target_type="desktop", hwnd=None)
    assert res.ok is True
    assert res.detail["method"] == "clipboard_paste"
    assert ok_backend.calls == [("paste", "hello world")]

    # force_key_events skips clipboard paste
    res_forced = ctrl.dispatch(
        {"type": "text_input", "text": "retry text", "force_key_events": True},
        target_type="desktop",
        hwnd=None,
    )
    assert res_forced.detail["method"] == "send_input_paced"
    assert ok_backend.calls[-1] == ("send_unicode", "retry text")

    # use_clipboard=False (used for terminals) skips clipboard paste
    res_term = ctrl.dispatch(
        {"type": "text_input", "text": "echo hi", "use_clipboard": False},
        target_type="desktop",
        hwnd=None,
    )
    assert res_term.detail["method"] == "send_input_paced"
    assert ok_backend.calls[-1] == ("send_unicode", "echo hi")

    # Clipboard failure falls back automatically to paced SendInput
    fail_backend = _FakeClipboardBackend(paste_ok=False)
    ctrl_fail = InputController(backend=fail_backend)
    res_fb = ctrl_fail.dispatch({"type": "text_input", "text": "fallback ok"}, target_type="desktop", hwnd=None)
    assert res_fb.ok is True
    assert res_fb.detail["method"] == "send_input_paced"
    assert fail_backend.calls == [("paste", "fallback ok"), ("send_unicode", "fallback ok")]


def test_win32_send_unicode_text_paces_per_char_key_down_and_up(monkeypatch):
    sent_batches: list[list[tuple[int, int, int]]] = []
    sleeps: list[float] = []

    backend = Win32InputBackend()
    monkeypatch.setattr(
        backend,
        "_send",
        lambda inputs: sent_batches.append(
            [(inp.union.ki.wVk, inp.union.ki.wScan, inp.union.ki.dwFlags) for inp in inputs]
        )
        or len(inputs),
    )
    monkeypatch.setattr("backend.input_controller.time.sleep", lambda s: sleeps.append(s))

    backend.send_unicode_text("AB\nC", delay_ms=20.0)

    # Expect explicit per-event key down then key up for A, B, Return, C
    assert sent_batches == [
        [(0, ord("A"), KEYEVENTF_UNICODE)],
        [(0, ord("A"), KEYEVENTF_UNICODE | KEYEVENTF_KEYUP)],
        [(0, ord("B"), KEYEVENTF_UNICODE)],
        [(0, ord("B"), KEYEVENTF_UNICODE | KEYEVENTF_KEYUP)],
        [(0x0D, 0x1C, 0)],
        [(0x0D, 0x1C, KEYEVENTF_KEYUP)],
        [(0, ord("C"), KEYEVENTF_UNICODE)],
        [(0, ord("C"), KEYEVENTF_UNICODE | KEYEVENTF_KEYUP)],
    ]
    # 3 inter-character 20ms waits between 4 characters
    inter_char_waits = [s for s in sleeps if s >= 0.015]
    assert len(inter_char_waits) == 3
    assert all(abs(s - 0.02) < 1e-6 for s in inter_char_waits)


def test_win32_paste_via_clipboard_restores_previous_clipboard(monkeypatch):
    backend = Win32InputBackend()
    state = {"text": "OLD_USER_CLIP", "available": True, "open": False}
    sent_combos: list[list[tuple[int, int]]] = []

    fake_clip = SimpleNamespace(
        OpenClipboard=lambda: state.__setitem__("open", True),
        CloseClipboard=lambda: state.__setitem__("open", False),
        IsClipboardFormatAvailable=lambda _fmt: state["available"],
        GetClipboardData=lambda _fmt: state["text"],
        EmptyClipboard=lambda: state.__setitem__("text", "") or state.__setitem__("available", False),
        SetClipboardText=lambda txt, _fmt: state.__setitem__("text", txt) or state.__setitem__("available", True),
    )
    fake_con = SimpleNamespace(CF_UNICODETEXT=13)

    monkeypatch.setattr("backend.input_controller.win32clipboard", fake_clip)
    monkeypatch.setattr("backend.input_controller.win32con", fake_con)
    monkeypatch.setattr("backend.input_controller.time.sleep", lambda _s: None)
    monkeypatch.setattr(
        backend,
        "_send",
        lambda inputs: sent_combos.append([(i.union.ki.wVk, i.union.ki.dwFlags) for i in inputs]) or len(inputs),
    )

    ok = backend.paste_text_via_clipboard("NEW_PASTE_TEXT")
    assert ok is True
    assert state["text"] == "OLD_USER_CLIP"
    assert state["open"] is False
    # Verify Ctrl+V sequence was sent
    assert sent_combos[0] == [(0x11, 0)]
    assert sent_combos[1] == [(0x56, 0), (0x56, KEYEVENTF_KEYUP)]
    assert sent_combos[2] == [(0x11, KEYEVENTF_KEYUP)]


def _setup_authorized_mock_client(enable_uia_verify: bool = True):
    mock_backend = MockInputBackend()
    mock_backend.enable_uia_verify = enable_uia_verify
    app = create_app(host="127.0.0.1", port=8765, input_backend=mock_backend)
    client = TestClient(app)
    token = client.get("/api/session/bootstrap").json()["session_token"]
    headers = {"X-Bridge-Token": token}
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
    # Attach notepad HWND via open_app mock? No: set active_hwnd isn't needed when monkeypatching
    app.state = getattr(app, "state", SimpleNamespace())
    return client, headers, mock_backend


def test_agent_type_verifies_uia_and_retries_once_on_mismatch(monkeypatch):
    client, headers, mock_backend = _setup_authorized_mock_client(enable_uia_verify=True)
    monkeypatch.setattr("backend.server.BridgeRuntime._resolve_agent_target_hwnd", lambda self, _m: 99999)

    # 1. Exact UIA match on first read -> no retry, verified=True
    reads = iter(["", "hello world agent command works"])
    monkeypatch.setattr("backend.server.read_window_text_uia", lambda _hwnd: next(reads))
    r_ok = client.post(
        "/api/agent/command",
        headers=headers,
        json={"action": "type", "text": "hello world agent command works"},
    )
    assert r_ok.status_code == 200
    body_ok = r_ok.json()
    assert body_ok["ok"] is True
    assert body_ok["verified"] is True
    assert body_ok["detail"]["retried"] is False
    assert sum(1 for e in mock_backend.events if e["action"] == "text") == 1

    # 2. Mismatch on first read -> retries once -> verified=True
    mock_backend.events.clear()
    reads_retry = iter(["", "highhello ooooo...orks", "hello world agent command works"])
    monkeypatch.setattr("backend.server.read_window_text_uia", lambda _hwnd: next(reads_retry))
    r_retry = client.post(
        "/api/agent/command",
        headers=headers,
        json={"action": "type", "text": "hello world agent command works"},
    )
    assert r_retry.status_code == 200
    body_retry = r_retry.json()
    assert body_retry["ok"] is True
    assert body_retry["verified"] is True
    assert body_retry["detail"]["retried"] is True
    assert sum(1 for e in mock_backend.events if e["action"] == "text") == 2

    # 3. Persistent mismatch -> stops after single retry, verified=False
    mock_backend.events.clear()
    reads_fail = iter(["", "garbled1", "garbled2"])
    monkeypatch.setattr("backend.server.read_window_text_uia", lambda _hwnd: next(reads_fail))
    r_fail = client.post(
        "/api/agent/command",
        headers=headers,
        json={"action": "type", "text": "hello world agent command works"},
    )
    assert r_fail.status_code == 200
    body_fail = r_fail.json()
    assert body_fail["ok"] is True
    assert body_fail["verified"] is False
    assert body_fail["detail"]["retried"] is True
    assert body_fail["detail"]["uia_checked"] is True
    assert sum(1 for e in mock_backend.events if e["action"] == "text") == 2
