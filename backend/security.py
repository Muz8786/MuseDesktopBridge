"""Security controls, session authorization, action log, idle timeout, and destructive-action guards."""

from __future__ import annotations

import secrets
import threading
import time
from collections import deque
from dataclasses import asdict, dataclass
from typing import Any, Literal, Optional
from urllib.parse import urlparse

from .window_manager import Rect

ControlPreset = Literal["view_only", "safe_control", "full_control"]

SENSITIVE_COMBOS = {
    ("ctrl", "alt", "delete"),
    ("alt", "f4"),
    ("meta", "r"),
    ("meta", "l"),
    ("meta", "x"),
    ("ctrl", "shift", "escape"),
    ("alt", "tab"),
    ("meta", "tab"),
}

DESTRUCTIVE_UIA_KEYWORDS = (
    "close",
    "close tab",
    "exit",
    "quit",
    "delete",
    "don't save",
    "do not save",
    "discard",
    "remove",
    "shut down",
    "restart",
)

TERMINAL_PROCESS_NAMES = {
    "cmd.exe",
    "powershell.exe",
    "pwsh.exe",
    "windowsterminal.exe",
    "conhost.exe",
    "mintty.exe",
    "bash.exe",
}

SAFE_OPEN_APP_ALLOWLIST: dict[str, list[str]] = {
    "notepad": ["notepad.exe"],
    "calculator": ["calc.exe"],
    "calc": ["calc.exe"],
    "paint": ["mspaint.exe"],
    "mspaint": ["mspaint.exe"],
    "explorer": ["explorer.exe"],
}

ALLOWED_KEY_NAMES_MAX_LEN = 32
MAX_TEXT_CHUNK_LEN = 256


@dataclass
class ActionLogEntry:
    id: int
    ts: str
    epoch: float
    action: str
    target: str
    detail: dict[str, Any]
    ok: bool
    verified: Optional[bool] = None
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class ActionLog:
    """In-memory bounded session action log (never writes raw typed text/screenshots to disk)."""

    def __init__(self, maxlen: int = 250) -> None:
        self._entries: deque[ActionLogEntry] = deque(maxlen=maxlen)
        self._seq = 0
        self._lock = threading.Lock()

    def record(
        self,
        *,
        action: str,
        target: str,
        detail: Optional[dict[str, Any]] = None,
        ok: bool,
        verified: Optional[bool] = None,
        reason: str = "",
    ) -> ActionLogEntry:
        with self._lock:
            self._seq += 1
            now = time.time()
            ts = time.strftime("%H:%M:%S", time.localtime(now)) + f".{int((now % 1) * 1000):03d}"
            sanitized = dict(detail or {})
            if "text" in sanitized and isinstance(sanitized["text"], str):
                sanitized["text"] = f"<redacted:{len(sanitized['text'])} chars>"
            entry = ActionLogEntry(
                id=self._seq,
                ts=ts,
                epoch=now,
                action=action,
                target=target,
                detail=sanitized,
                ok=ok,
                verified=verified,
                reason=reason,
            )
            self._entries.append(entry)
            return entry

    def recent(self, limit: int = 80) -> list[dict[str, Any]]:
        with self._lock:
            items = list(self._entries)[-limit:]
            return [e.to_dict() for e in reversed(items)]

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()


@dataclass
class BridgeAuthState:
    session_token: str
    approval_code: str
    host: str
    port: int
    control_authorized: bool = False
    control_preset: ControlPreset = "view_only"
    authorized_target_type: Optional[str] = None
    authorized_hwnd: Optional[int] = None
    authorized_monitor: Optional[int] = None
    allow_sensitive_shortcuts: bool = False
    last_authorized_at: Optional[float] = None
    last_activity_at: Optional[float] = None
    idle_timeout_sec: float = 60.0
    emergency_stopped: bool = False


class SlidingWindowRateLimiter:
    """Simple per-session event rate limiter to prevent runaway automation loops."""

    def __init__(self, max_events: int = 240, window_seconds: float = 1.0) -> None:
        self.max_events = max_events
        self.window_seconds = window_seconds
        self._timestamps: deque[float] = deque()
        self._lock = threading.Lock()

    def allow(self) -> bool:
        now = time.monotonic()
        cutoff = now - self.window_seconds
        with self._lock:
            while self._timestamps and self._timestamps[0] < cutoff:
                self._timestamps.popleft()
            if len(self._timestamps) >= self.max_events:
                return False
            self._timestamps.append(now)
            return True


class SecurityManager:
    """Enforces localhost binding, explicit human approval, idle auto-disarm, and safety guards."""

    def __init__(self, host: str = "127.0.0.1", port: int = 8765, idle_timeout_sec: float = 60.0) -> None:
        if host not in ("127.0.0.1", "localhost", "::1"):
            raise ValueError(f"Muse Desktop Bridge only permits localhost binding by default, got: {host}")
        self.state = BridgeAuthState(
            session_token=secrets.token_urlsafe(32),
            approval_code=f"{secrets.randbelow(900000) + 100000}",
            host=host,
            port=port,
            idle_timeout_sec=float(idle_timeout_sec),
        )
        self._lock = threading.Lock()
        self._rate_limiter = SlidingWindowRateLimiter(max_events=240, window_seconds=1.0)
        self.action_log = ActionLog()

    def validate_origin(self, origin: Optional[str]) -> bool:
        if not origin:
            return False
        try:
            parsed = urlparse(origin.strip())
        except Exception:
            return False
        if parsed.scheme not in ("http", "https"):
            return False
        if parsed.hostname not in ("127.0.0.1", "localhost"):
            return False
        port = parsed.port
        if port is None:
            port = 443 if parsed.scheme == "https" else 80
        return port == self.state.port

    def validate_token(self, token: Optional[str]) -> bool:
        if not token:
            return False
        return secrets.compare_digest(token, self.state.session_token)

    def authorize_control(
        self,
        *,
        token: str,
        target_type: str,
        hwnd: Optional[int],
        monitor_index: Optional[int],
        human_confirmed: bool,
        preset: ControlPreset = "safe_control",
        allow_sensitive_shortcuts: Optional[bool] = None,
        approval_code: Optional[str] = None,
        require_code: bool = False,
    ) -> dict[str, Any]:
        if not self.validate_token(token):
            return {"ok": False, "error": "Invalid session token"}
        if preset == "view_only":
            return self.revoke_control(emergency=False)
        if not human_confirmed:
            return {"ok": False, "error": "Explicit human approval is required before enabling desktop input"}
        if require_code and (not approval_code or not secrets.compare_digest(approval_code.strip(), self.state.approval_code)):
            return {"ok": False, "error": "Invalid host approval code"}
        if target_type not in ("window", "desktop"):
            return {"ok": False, "error": f"Invalid target_type: {target_type}"}
        if target_type == "window" and not hwnd:
            return {"ok": False, "error": "Window handle is required for window interaction"}

        allow_sensitive = (
            bool(allow_sensitive_shortcuts)
            if allow_sensitive_shortcuts is not None
            else (preset == "full_control")
        )
        now = time.time()
        with self._lock:
            self.state.control_authorized = True
            self.state.control_preset = preset
            self.state.authorized_target_type = target_type
            self.state.authorized_hwnd = int(hwnd) if hwnd else None
            self.state.authorized_monitor = int(monitor_index) if monitor_index else 1
            self.state.allow_sensitive_shortcuts = allow_sensitive
            self.state.last_authorized_at = now
            self.state.last_activity_at = time.monotonic()
            self.state.emergency_stopped = False

        self.action_log.record(
            action="authorize_control",
            target=f"{target_type}:{hwnd or monitor_index}",
            detail={"preset": preset, "allow_sensitive_shortcuts": allow_sensitive},
            ok=True,
        )
        return {"ok": True, "status": self.snapshot()}

    def revoke_control(self, emergency: bool = False, reason: str = "") -> dict[str, Any]:
        with self._lock:
            was_active = self.state.control_authorized
            self.state.control_authorized = False
            self.state.control_preset = "view_only"
            self.state.emergency_stopped = bool(emergency)
        if was_active or emergency:
            self.action_log.record(
                action="emergency_stop" if emergency else "revoke_control",
                target="session",
                ok=True,
                reason=reason or ("Emergency stop activated" if emergency else "Switched to view-only"),
            )
        return {"ok": True, "status": self.snapshot()}

    def touch_activity(self) -> None:
        with self._lock:
            if self.state.control_authorized:
                self.state.last_activity_at = time.monotonic()

    def check_idle_timeout(self) -> bool:
        """Auto-revert to view-only if control has been idle past idle_timeout_sec."""
        with self._lock:
            if not self.state.control_authorized or self.state.last_activity_at is None:
                return False
            idle = time.monotonic() - self.state.last_activity_at
            if idle < self.state.idle_timeout_sec:
                return False
        self.revoke_control(emergency=False, reason=f"Auto view-only after {int(self.state.idle_timeout_sec)}s idle")
        return True

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            idle_remaining = None
            if self.state.control_authorized and self.state.last_activity_at is not None:
                idle_remaining = max(
                    0.0,
                    round(self.state.idle_timeout_sec - (time.monotonic() - self.state.last_activity_at), 1),
                )
            return {
                "control_authorized": self.state.control_authorized,
                "control_preset": self.state.control_preset,
                "authorized_target_type": self.state.authorized_target_type,
                "authorized_hwnd": self.state.authorized_hwnd,
                "authorized_monitor": self.state.authorized_monitor,
                "allow_sensitive_shortcuts": self.state.allow_sensitive_shortcuts,
                "emergency_stopped": self.state.emergency_stopped,
                "last_authorized_at": self.state.last_authorized_at,
                "idle_timeout_sec": self.state.idle_timeout_sec,
                "idle_remaining_sec": idle_remaining,
            }

    @staticmethod
    def is_destructive_uia_target(name: Optional[str], automation_id: Optional[str]) -> bool:
        combined = f"{name or ''} {automation_id or ''}".lower()
        return any(kw in combined for kw in DESTRUCTIVE_UIA_KEYWORDS)

    @staticmethod
    def is_terminal_process(process_name: Optional[str]) -> bool:
        return bool(process_name and process_name.lower() in TERMINAL_PROCESS_NAMES)

    def validate_input_event(
        self,
        payload: dict[str, Any],
        active_target_type: Optional[str],
        active_hwnd: Optional[int],
        allowed_rect: Optional[Rect],
        screen_x: Optional[int] = None,
        screen_y: Optional[int] = None,
        foreground_process_name: Optional[str] = None,
    ) -> tuple[bool, str]:
        """Validate authorization, rate limits, schema, destructive actions, and boundaries."""
        if not isinstance(payload, dict):
            return False, "Payload must be a JSON object"
        if not self._rate_limiter.allow():
            return False, "Input rate limit exceeded"

        with self._lock:
            if self.state.emergency_stopped:
                return False, "Emergency stop is active"
            if not self.state.control_authorized:
                return False, "Interaction is disabled (view-only mode)"
            if self.state.authorized_target_type != active_target_type:
                return False, "Active capture target does not match authorized target type"
            if active_target_type == "window" and self.state.authorized_hwnd != active_hwnd:
                return False, "Active window changed; re-authorization required"
            allow_sensitive = self.state.allow_sensitive_shortcuts
            preset = self.state.control_preset

        ev_type = payload.get("type")
        if ev_type not in (
            "mouse_move",
            "mouse_down",
            "mouse_up",
            "click",
            "dblclick",
            "wheel",
            "key_down",
            "key_up",
            "key_press",
            "text_input",
            "release_all",
        ):
            return False, f"Unsupported input event type: {ev_type}"

        if ev_type in ("mouse_move", "mouse_down", "mouse_up", "click", "dblclick", "wheel"):
            nx = payload.get("norm_x")
            ny = payload.get("norm_y")
            if not isinstance(nx, (int, float)) or not isinstance(ny, (int, float)):
                return False, "Missing normalized pointer coordinates"
            if not (0.0 <= float(nx) <= 1.0 and 0.0 <= float(ny) <= 1.0):
                return False, "Pointer coordinates outside [0, 1] application surface"
            if allowed_rect is not None and screen_x is not None and screen_y is not None:
                if not (
                    allowed_rect.left <= screen_x < allowed_rect.right
                    and allowed_rect.top <= screen_y < allowed_rect.bottom
                ):
                    return False, "Mapped pointer coordinates fall outside authorized target window"

        confirmed = bool(payload.get("confirmed", False))

        if ev_type in ("key_down", "key_up", "key_press"):
            key = str(payload.get("key", ""))
            if not key or len(key) > ALLOWED_KEY_NAMES_MAX_LEN:
                return False, "Invalid key identifier"
            mods = self._extract_modifiers(payload)
            combo = tuple(sorted([*mods, key.lower()]))
            if not allow_sensitive and self._is_sensitive_combo(combo):
                return False, f"Blocked sensitive OS shortcut {combo}; switch to Full Control or confirm"
            if (
                preset == "safe_control"
                and not confirmed
                and key.lower() in ("enter", "return", "delete", "del")
                and (
                    key.lower() in ("delete", "del")
                    or self.is_terminal_process(foreground_process_name)
                )
            ):
                kind = "Enter in terminal" if key.lower() in ("enter", "return") else "Delete key"
                return False, f"Confirm destructive action required: {kind}"

        if ev_type == "text_input":
            txt = payload.get("text")
            if not isinstance(txt, str) or len(txt) == 0 or len(txt) > MAX_TEXT_CHUNK_LEN:
                return False, f"Text input length must be between 1 and {MAX_TEXT_CHUNK_LEN}"
            if preset == "safe_control" and not confirmed and "\n" in txt and self.is_terminal_process(foreground_process_name):
                return False, "Confirm destructive action required: newline Enter in terminal"

        self.touch_activity()
        return True, "ok"

    @staticmethod
    def _extract_modifiers(payload: dict[str, Any]) -> list[str]:
        mods: list[str] = []
        raw_mods = payload.get("modifiers") or {}
        if isinstance(raw_mods, dict):
            if raw_mods.get("ctrl"):
                mods.append("ctrl")
            if raw_mods.get("alt"):
                mods.append("alt")
            if raw_mods.get("shift"):
                mods.append("shift")
            if raw_mods.get("meta"):
                mods.append("meta")
        return mods

    @staticmethod
    def _is_sensitive_combo(combo: tuple[str, ...]) -> bool:
        combo_set = set(combo)
        for blocked in SENSITIVE_COMBOS:
            if set(blocked).issubset(combo_set):
                return True
        return False
