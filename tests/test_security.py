"""Unit tests for SecurityManager authorization, origin checks, input bounds, and rate limiting."""

from __future__ import annotations

import pytest

from backend.security import SecurityManager
from backend.window_manager import Rect


def test_rejects_non_localhost_binding():
    with pytest.raises(ValueError):
        SecurityManager(host="0.0.0.0", port=8765)


def test_origin_validation():
    sec = SecurityManager(host="127.0.0.1", port=8765)
    assert sec.validate_origin("http://127.0.0.1:8765") is True
    assert sec.validate_origin("http://localhost:8765") is True
    assert sec.validate_origin("http://127.0.0.1:9999") is False
    assert sec.validate_origin("https://evil.example") is False
    assert sec.validate_origin("chrome-extension://abcdef") is False
    assert sec.validate_origin(None) is False


def test_human_approval_and_target_boundary_enforcement():
    sec = SecurityManager(host="127.0.0.1", port=8765)
    token = sec.state.session_token
    rect = Rect(left=100, top=100, right=600, bottom=500)

    # View-only by default: input must be rejected
    ok, reason = sec.validate_input_event(
        {"type": "click", "norm_x": 0.5, "norm_y": 0.5},
        active_target_type="window",
        active_hwnd=42,
        allowed_rect=rect,
        screen_x=350,
        screen_y=300,
    )
    assert ok is False
    assert "view-only" in reason.lower()

    # Missing human_confirmed fails
    res_no = sec.authorize_control(
        token=token, target_type="window", hwnd=42, monitor_index=1, human_confirmed=False
    )
    assert res_no["ok"] is False

    # Confirm authorization
    res_ok = sec.authorize_control(
        token=token, target_type="window", hwnd=42, monitor_index=1, human_confirmed=True
    )
    assert res_ok["ok"] is True

    # Valid click inside target window accepted
    ok, _ = sec.validate_input_event(
        {"type": "click", "norm_x": 0.5, "norm_y": 0.5},
        active_target_type="window",
        active_hwnd=42,
        allowed_rect=rect,
        screen_x=350,
        screen_y=300,
    )
    assert ok is True

    # Click mapped outside target window rejected
    ok_out, _ = sec.validate_input_event(
        {"type": "click", "norm_x": 0.5, "norm_y": 0.5},
        active_target_type="window",
        active_hwnd=42,
        allowed_rect=rect,
        screen_x=50,
        screen_y=300,
    )
    assert ok_out is False

    # Window mismatch rejected
    ok_wrong_win, _ = sec.validate_input_event(
        {"type": "click", "norm_x": 0.5, "norm_y": 0.5},
        active_target_type="window",
        active_hwnd=999,
        allowed_rect=rect,
        screen_x=350,
        screen_y=300,
    )
    assert ok_wrong_win is False


def test_sensitive_shortcuts_blocked_and_emergency_stop():
    sec = SecurityManager(host="127.0.0.1", port=8765)
    token = sec.state.session_token
    rect = Rect(left=0, top=0, right=500, bottom=500)

    sec.authorize_control(
        token=token,
        target_type="window",
        hwnd=77,
        monitor_index=1,
        human_confirmed=True,
        allow_sensitive_shortcuts=False,
    )

    ok_alt_f4, reason = sec.validate_input_event(
        {"type": "key_press", "key": "F4", "modifiers": {"alt": True}},
        active_target_type="window",
        active_hwnd=77,
        allowed_rect=rect,
    )
    assert ok_alt_f4 is False
    assert "sensitive" in reason.lower()

    # Emergency stop locks out input immediately
    sec.revoke_control(emergency=True)
    ok_after_stop, reason2 = sec.validate_input_event(
        {"type": "text_input", "text": "hello"},
        active_target_type="window",
        active_hwnd=77,
        allowed_rect=rect,
    )
    assert ok_after_stop is False
    assert "emergency" in reason2.lower()


def test_safe_control_destructive_guards_and_idle_timeout_and_action_log():
    import time

    sec = SecurityManager(host="127.0.0.1", port=8765, idle_timeout_sec=0.15)
    token = sec.state.session_token
    rect = Rect(left=0, top=0, right=500, bottom=500)

    sec.authorize_control(
        token=token,
        target_type="window",
        hwnd=88,
        monitor_index=1,
        human_confirmed=True,
        preset="safe_control",
    )

    # Enter in terminal requires confirmation under safe_control
    ok_term, reason_term = sec.validate_input_event(
        {"type": "key_press", "key": "Enter"},
        active_target_type="window",
        active_hwnd=88,
        allowed_rect=rect,
        foreground_process_name="WindowsTerminal.exe",
    )
    assert ok_term is False
    assert "confirm destructive" in reason_term.lower()

    # With confirmed=True it succeeds
    ok_term_conf, _ = sec.validate_input_event(
        {"type": "key_press", "key": "Enter", "confirmed": True},
        active_target_type="window",
        active_hwnd=88,
        allowed_rect=rect,
        foreground_process_name="WindowsTerminal.exe",
    )
    assert ok_term_conf is True

    # Destructive UIA keyword detector catches Close / Delete / Don't Save
    assert sec.is_destructive_uia_target("Close Tab", None) is True
    assert sec.is_destructive_uia_target("Seven", "num7Button") is False

    # ActionLog redacts typed text rather than keylogging
    sec.action_log.record(action="text_input", target="window:88", detail={"text": "secret123"}, ok=True)
    recent = sec.action_log.recent(limit=5)
    assert recent[0]["detail"]["text"] == "<redacted:9 chars>"

    # Idle timeout auto-reverts to view_only
    time.sleep(0.22)
    assert sec.check_idle_timeout() is True
    assert sec.snapshot()["control_authorized"] is False
    assert sec.snapshot()["control_preset"] == "view_only"
