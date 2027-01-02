"""FastAPI + WebSocket server for Muse Desktop Bridge (localhost-only by default)."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import ctypes
import ctypes.wintypes as wt
import json
import os
import struct
import threading
import time
from pathlib import Path
from typing import Any, Literal, Optional

import cv2
import numpy as np
import psutil
from fastapi import FastAPI, Header, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .capture import HAS_WGC, CaptureSession, make_diff_thumbnail
from .coordinate_mapper import CoordinateMapper
from .input_controller import FocusPolicy, InputBackend, InputController, MockInputBackend
from .security import ControlPreset, SAFE_OPEN_APP_ALLOWLIST, SecurityManager
from .uia_bridge import (
    find_uia_element,
    focus_editable_uia,
    inspect_window_elements,
    invoke_uia_element,
    read_window_text_uia,
    wait_for_uia_element,
)
from .window_manager import (
    Rect,
    activate_window,
    dock_bridge_window_half_screen,
    enable_dpi_awareness,
    find_non_bridge_window_at,
    get_foreground_hwnd,
    get_window_info,
    is_point_on_bridge_window,
    is_window_valid,
    list_monitors,
    list_windows,
)

FRONTEND_DIR = Path(__file__).resolve().parent.parent / "frontend"
FRAME_MAGIC = b"MDBF"


class StartCaptureRequest(BaseModel):
    target_type: Literal["window", "desktop"] = "window"
    hwnd: Optional[int] = None
    monitor_index: int = Field(default=1, ge=1, le=16)
    fps: int = Field(default=30, ge=1, le=60)
    quality: int = Field(default=80, ge=20, le=98)
    max_width: int = Field(default=1920, ge=320, le=3840)
    backend: Literal["auto", "wgc", "printwindow", "mss"] = "auto"
    capture_cursor: bool = False
    restore_if_minimized: bool = False


class UpdateSettingsRequest(BaseModel):
    fps: Optional[int] = Field(default=None, ge=1, le=60)
    quality: Optional[int] = Field(default=None, ge=20, le=98)
    max_width: Optional[int] = Field(default=None, ge=320, le=3840)
    focus_policy: Optional[FocusPolicy] = None


class AuthorizeControlRequest(BaseModel):
    target_type: Literal["window", "desktop"]
    hwnd: Optional[int] = None
    monitor_index: int = 1
    human_confirmed: bool = False
    preset: ControlPreset = "safe_control"
    allow_sensitive_shortcuts: Optional[bool] = None
    approval_code: Optional[str] = None


class EmergencyStopRequest(BaseModel):
    stop_capture: bool = False


class UiaInvokeRequest(BaseModel):
    hwnd: int
    name: Optional[str] = None
    automation_id: Optional[str] = None
    control_type_id: Optional[int] = None
    action: Literal["invoke", "set_value", "toggle"] = "invoke"
    value: Optional[str] = None


class UiaActRequest(BaseModel):
    hwnd: Optional[int] = None
    name: Optional[str] = None
    automation_id: Optional[str] = None
    control_type: Optional[str] = None
    action: Literal["click", "invoke", "set_value", "toggle", "wait"] = "click"
    value: Optional[str] = None
    wait_ms: int = Field(default=1500, ge=0, le=15000)
    verify_after: bool = True
    retry_once: bool = True
    confirmed: bool = False


class ClipboardSetRequest(BaseModel):
    text: str = Field(max_length=16384)


class AgentCommandRequest(BaseModel):
    action: Literal["click", "dblclick", "scroll", "type", "key", "open_app", "wait"]
    x: Optional[float] = None
    y: Optional[float] = None
    button: Literal["left", "right", "middle"] = "left"
    delta_x: float = 0.0
    delta_y: float = 0.0
    text: Optional[str] = None
    key: Optional[str] = None
    modifiers: dict[str, bool] = Field(default_factory=dict)
    name: Optional[str] = None
    ms: int = Field(default=300, ge=0, le=10000)
    confirmed: bool = False


class GlobalKillSwitch:
    """Listens for hardware shortcut Ctrl+Alt+Shift+Esc via Win32 RegisterHotKey (zero keylogging)."""

    HOTKEY_ID = 0x4D53  # 'MS'
    MOD_ALT = 0x0001
    MOD_CONTROL = 0x0002
    MOD_SHIFT = 0x0004
    MOD_NOREPEAT = 0x4000
    VK_ESCAPE = 0x1B
    WM_HOTKEY = 0x0312
    WM_QUIT = 0x0012

    def __init__(self, on_trigger) -> None:
        self._on_trigger = on_trigger
        self._thread: Optional[threading.Thread] = None
        self._tid: Optional[int] = None
        self._stop = threading.Event()
        self.registered = False

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="MuseKillSwitch", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._tid:
            try:
                ctypes.windll.user32.PostThreadMessageW(self._tid, self.WM_QUIT, 0, 0)
            except Exception:
                pass
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=1.5)

    def _run(self) -> None:
        user32 = ctypes.windll.user32
        self._tid = int(ctypes.windll.kernel32.GetCurrentThreadId())
        mods = self.MOD_CONTROL | self.MOD_ALT | self.MOD_SHIFT | self.MOD_NOREPEAT
        self.registered = bool(user32.RegisterHotKey(None, self.HOTKEY_ID, mods, self.VK_ESCAPE))
        if not self.registered:
            return
        msg = wt.MSG()
        try:
            while not self._stop.is_set():
                ret = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if ret <= 0:
                    break
                if msg.message == self.WM_HOTKEY and msg.wParam == self.HOTKEY_ID:
                    try:
                        self._on_trigger()
                    except Exception:
                        pass
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        finally:
            user32.UnregisterHotKey(None, self.HOTKEY_ID)
            self.registered = False


class BridgeRuntime:
    """Mutable server runtime holding active capture, security, action log, and input state."""

    def __init__(
        self,
        *,
        host: str = "127.0.0.1",
        port: int = 8765,
        input_backend: Optional[InputBackend] = None,
        require_approval_code: bool = False,
        allow_missing_origin: bool = False,
        idle_timeout_sec: float = 60.0,
    ) -> None:
        enable_dpi_awareness()
        self.host = host
        self.port = port
        self.security = SecurityManager(host=host, port=port, idle_timeout_sec=idle_timeout_sec)
        self.input_controller = InputController(backend=input_backend)
        self.require_approval_code = require_approval_code
        self.allow_missing_origin = allow_missing_origin

        self.capture_session: Optional[CaptureSession] = None
        self.active_target_type: Optional[str] = None
        self.active_hwnd: Optional[int] = None
        self.last_opened_hwnd: Optional[int] = None
        self.active_monitor: int = 1
        self.active_backend: str = "auto"
        self.latest_rect: Optional[Rect] = None
        self.latest_client_rect: Optional[Rect] = None
        self.diagnostics_report: Optional[dict[str, Any]] = None
        self.active_websockets: set[WebSocket] = set()
        self.stats = {
            "frames_sent": 0,
            "inputs_accepted": 0,
            "inputs_rejected": 0,
            "last_focus_changed": False,
        }

    @staticmethod
    def _text_contains_typed(before_text: Optional[str], after_text: str, expected_text: str) -> bool:
        norm_exp = expected_text.replace("\r\n", "\n").replace("\r", "\n")
        norm_after = after_text.replace("\r\n", "\n").replace("\r", "\n")
        if not norm_exp:
            return True
        if norm_exp not in norm_after:
            return False
        if before_text is None:
            return True
        norm_before = before_text.replace("\r\n", "\n").replace("\r", "\n")
        return (
            norm_after.count(norm_exp) > norm_before.count(norm_exp)
            or len(norm_after) >= len(norm_before) + len(norm_exp)
        )

    def _read_type_verification_text(self, hwnd: Optional[int]) -> Optional[str]:
        if not hwnd:
            return None
        is_mock = isinstance(self.input_controller.backend, MockInputBackend)
        if is_mock and not getattr(self.input_controller.backend, "enable_uia_verify", False):
            return None
        return read_window_text_uia(hwnd)

    def _resolve_agent_target_hwnd(self, is_mock: bool) -> Optional[int]:
        if self.active_hwnd and (is_mock or is_window_valid(self.active_hwnd)):
            return self.active_hwnd
        if self.last_opened_hwnd and is_window_valid(self.last_opened_hwnd):
            return self.last_opened_hwnd
        if not is_mock:
            fg = get_foreground_hwnd()
            if fg:
                info = get_window_info(fg)
                if info and "Muse Desktop Bridge" not in info.title:
                    return fg
        return None

    def _ensure_target_focused(self, hwnd: Optional[int], *, focus_editor: bool, is_mock: bool) -> None:
        if is_mock or not hwnd or not is_window_valid(hwnd):
            return
        if get_foreground_hwnd() != hwnd:
            activate_window(hwnd, restore_if_minimized=False)
            time.sleep(0.08)
        if focus_editor:
            focus_editable_uia(hwnd)
            time.sleep(0.05)

    def trigger_emergency_stop(self, *, stop_capture: bool = False, reason: str = "Emergency stop") -> dict[str, Any]:
        released = self.input_controller.release_all()
        res = self.security.revoke_control(emergency=True, reason=reason)
        if stop_capture:
            self.stop_capture()
        res["released"] = released
        return res

    def start_capture(self, req: StartCaptureRequest) -> dict[str, Any]:
        self.stop_capture()
        self.security.revoke_control(emergency=False, reason="Capture target changed")
        self.input_controller.release_all()

        warning = ""
        is_elevated = False
        if req.target_type == "window":
            if not req.hwnd:
                raise HTTPException(status_code=400, detail="hwnd is required when target_type is 'window'")
            info = get_window_info(req.hwnd)
            if info is None:
                raise HTTPException(status_code=404, detail="Target window not found")
            if "Muse Desktop Bridge" in info.title:
                raise HTTPException(
                    status_code=400,
                    detail="Cannot capture the Muse Desktop Bridge window itself (prevents infinite mirror recursion).",
                )
            is_elevated = info.is_elevated
            if info.is_minimized and req.restore_if_minimized:
                activate_window(req.hwnd, restore_if_minimized=True)
                time.sleep(0.15)
                info = get_window_info(req.hwnd) or info
            if info.is_minimized:
                warning = "Selected window is minimized; restore it so DWM can deliver live frames."
            elif is_elevated:
                warning = "Selected window runs with administrator privileges; Windows UIPI blocks standard input injection to it."
            self.latest_rect = info.window_rect if req.backend == "printwindow" else info.extended_rect
            self.latest_client_rect = info.client_rect
        else:
            monitors = list_monitors()
            idx = max(0, min(len(monitors) - 1, req.monitor_index - 1))
            if monitors:
                self.latest_rect = monitors[idx].rect
                self.latest_client_rect = monitors[idx].rect

        self.active_target_type = req.target_type
        self.active_hwnd = req.hwnd if req.target_type == "window" else None
        self.active_monitor = req.monitor_index
        self.active_backend = req.backend

        self.capture_session = CaptureSession(
            target_type=req.target_type,
            hwnd=self.active_hwnd,
            monitor_index=req.monitor_index,
            fps=req.fps,
            quality=req.quality,
            max_width=req.max_width,
            preferred_backend=req.backend,
            capture_cursor=req.capture_cursor,
        )
        self.capture_session.start()
        self.security.action_log.record(
            action="start_capture",
            target=f"{req.target_type}:{self.active_hwnd or req.monitor_index}",
            detail={"fps": req.fps, "backend": req.backend},
            ok=True,
        )

        return {
            "ok": True,
            "target_type": self.active_target_type,
            "hwnd": self.active_hwnd,
            "monitor_index": self.active_monitor,
            "is_elevated": is_elevated,
            "warning": warning,
            "security": self.security.snapshot(),
        }

    def stop_capture(self) -> dict[str, Any]:
        self.security.revoke_control(emergency=False)
        self.input_controller.release_all()
        if self.capture_session is not None:
            self.capture_session.stop()
            self.capture_session = None
        self.active_target_type = None
        self.active_hwnd = None
        return {"ok": True, "security": self.security.snapshot()}

    def get_current_target_rects(self, backend_used: Optional[str] = None) -> tuple[Optional[Rect], Optional[Rect]]:
        if self.active_target_type == "window" and self.active_hwnd:
            info = get_window_info(self.active_hwnd)
            if info is not None:
                use_pw = (backend_used or self.active_backend) == "printwindow"
                rect = info.window_rect if use_pw else info.extended_rect
                self.latest_rect = rect
                self.latest_client_rect = info.client_rect
                return rect, info.client_rect
        elif self.active_target_type == "desktop":
            monitors = list_monitors()
            if monitors:
                idx = max(0, min(len(monitors) - 1, self.active_monitor - 1))
                rect = monitors[idx].rect
                self.latest_rect = rect
                self.latest_client_rect = rect
                return rect, rect
        return self.latest_rect, self.latest_client_rect

    def resolve_bridge_click_target(self, screen_x: Optional[int], screen_y: Optional[int]) -> Optional[str]:
        """
        When desktop mirror clicks land over Chrome's own window rect, bring any visible
        non-bridge app behind Chrome at (screen_x, screen_y) to the foreground so the click
        hits that real app; otherwise block empty self-clicks onto Chrome itself.
        """
        if (
            self.active_target_type != "desktop"
            or screen_x is None
            or screen_y is None
            or isinstance(self.input_controller.backend, MockInputBackend)
            or not is_point_on_bridge_window(screen_x, screen_y)
        ):
            return None

        behind_win = find_non_bridge_window_at(screen_x, screen_y)
        if behind_win is not None:
            if behind_win.is_elevated:
                return f"Target app '{behind_win.title}' runs as Administrator (UIPI protected)."
            if activate_window(behind_win.hwnd, restore_if_minimized=False):
                time.sleep(0.04)
                return None
            return f"Could not bring '{behind_win.title}' to foreground; try Split Screen or select it above."

        return "Blocked click on mirror window itself (no app behind Chrome at that point; use Split Screen or select an app above)."

    def get_foreground_process_name(self) -> Optional[str]:
        fg = get_foreground_hwnd()
        if not fg:
            return None
        info = get_window_info(fg)
        return info.process_name if info else None

    def _compute_screen_diff(self, before_thumb: Optional[np.ndarray]) -> Optional[bool]:
        if before_thumb is None or self.capture_session is None:
            return None
        after_thumb = self.capture_session.get_current_thumbnail()
        if after_thumb is None or after_thumb.shape != before_thumb.shape:
            return None
        diff = cv2.absdiff(after_thumb, before_thumb)
        return bool(np.any(diff > 8))

    def execute_uia_action(self, req: UiaActRequest) -> dict[str, Any]:
        sec = self.security.snapshot()
        if not sec["control_authorized"] or sec["emergency_stopped"]:
            raise HTTPException(status_code=403, detail="Interaction is not authorized")

        target_hwnd = req.hwnd or self.active_hwnd or get_foreground_hwnd()
        if not target_hwnd:
            raise HTTPException(status_code=400, detail="No window handle available for UIA action")
        if self.active_target_type == "window" and self.active_hwnd and target_hwnd != self.active_hwnd:
            raise HTTPException(status_code=403, detail="Window is outside authorized window target")

        if (
            sec["control_preset"] == "safe_control"
            and not req.confirmed
            and self.security.is_destructive_uia_target(req.name, req.automation_id)
        ):
            msg = f"Confirm destructive UIA action required: {req.name or req.automation_id}"
            self.security.action_log.record(
                action=f"uia_{req.action}",
                target=req.name or req.automation_id or str(target_hwnd),
                ok=False,
                reason=msg,
            )
            return {"ok": False, "confirm_required": True, "error": msg}

        el = wait_for_uia_element(
            target_hwnd,
            name=req.name,
            automation_id=req.automation_id,
            control_type=req.control_type,
            timeout_ms=req.wait_ms,
        )
        if el is None:
            err = f"UIA element not found within {req.wait_ms}ms"
            self.security.action_log.record(
                action=f"uia_{req.action}",
                target=req.name or req.automation_id or "unknown",
                ok=False,
                reason=err,
            )
            return {"ok": False, "error": err}

        if req.action == "wait":
            self.security.action_log.record(
                action="uia_wait",
                target=el["name"] or el["automation_id"] or el["control_type"],
                ok=True,
                verified=True,
            )
            return {"ok": True, "action": "wait", "element": el}

        def _perform_once() -> dict[str, Any]:
            if req.action in ("invoke", "set_value", "toggle") or (
                req.action == "click" and "invoke" in el.get("patterns", [])
            ):
                act = "invoke" if req.action == "click" else req.action
                r = invoke_uia_element(
                    target_hwnd,
                    name=el["name"] or None,
                    automation_id=el["automation_id"] or None,
                    control_type_id=el["control_type_id"],
                    action=act,
                    value=req.value,
                )
                if r.get("ok"):
                    return {"ok": True, "method": f"uia_{act}", "element": el}
            # Fallback to DPI-exact center click via InputController
            sr = el["screen_rect"]
            cx = (sr["left"] + sr["right"]) // 2
            cy = (sr["top"] + sr["bottom"]) // 2
            res = self.input_controller.dispatch(
                {"type": "click", "button": "left"},
                target_type="window",
                hwnd=target_hwnd,
                screen_x=cx,
                screen_y=cy,
            )
            return {"ok": res.ok, "method": "uia_coord_click", "x": cx, "y": cy, "error": res.error, "element": el}

        before_thumb = self.capture_session.get_current_thumbnail() if (req.verify_after and self.capture_session) else None
        out = _perform_once()
        verified: Optional[bool] = None
        if out.get("ok") and req.verify_after:
            time.sleep(0.12)
            verified = self._compute_screen_diff(before_thumb)
            if verified is False and req.retry_once:
                out = _perform_once()
                time.sleep(0.12)
                verified = self._compute_screen_diff(before_thumb)

        self.security.touch_activity()
        self.security.action_log.record(
            action=f"uia_{req.action}",
            target=el["name"] or el["automation_id"] or el["control_type"],
            detail={"method": out.get("method"), "hwnd": target_hwnd},
            ok=bool(out.get("ok")),
            verified=verified,
            reason=out.get("error", ""),
        )
        out["verified"] = verified
        return out

    def execute_agent_command(self, req: AgentCommandRequest) -> dict[str, Any]:
        import subprocess

        sec = self.security.snapshot()
        if not sec["control_authorized"] or sec["emergency_stopped"]:
            raise HTTPException(status_code=403, detail="Interaction is disabled (view-only mode)")

        if req.action == "wait":
            time.sleep(min(10.0, max(0, req.ms) / 1000.0))
            self.security.touch_activity()
            self.security.action_log.record(
                action="agent_wait",
                target="session",
                detail={"ms": req.ms},
                ok=True,
            )
            return {"ok": True, "action": "wait", "ms": req.ms}

        if req.action == "open_app":
            app_key = (req.name or "").strip().lower()
            cmd = SAFE_OPEN_APP_ALLOWLIST.get(app_key)
            if not cmd:
                allowed_list = ", ".join(sorted(SAFE_OPEN_APP_ALLOWLIST))
                err = f"App '{req.name or ''}' is not in safe allowlist ({allowed_list})"
                self.security.action_log.record(
                    action="agent_open_app",
                    target=app_key or "unknown",
                    ok=False,
                    reason=err,
                )
                raise HTTPException(status_code=400, detail=err)

            if isinstance(self.input_controller.backend, MockInputBackend):
                self.security.touch_activity()
                self.security.action_log.record(
                    action="agent_open_app",
                    target=app_key,
                    detail={"mock": True},
                    ok=True,
                )
                return {"ok": True, "action": "open_app", "app": app_key, "mock": True}

            before_hwnds = {w.hwnd for w in list_windows(exclude_bridge_ui=True)}
            proc = subprocess.Popen(cmd, shell=False)
            found_hwnd = None
            found_title = None
            for _ in range(20):
                time.sleep(0.1)
                for w in list_windows(exclude_bridge_ui=True):
                    if w.hwnd not in before_hwnds and not w.is_minimized:
                        found_hwnd = w.hwnd
                        found_title = w.title
                        break
                if found_hwnd:
                    break

            is_mock = isinstance(self.input_controller.backend, MockInputBackend)
            if not is_mock:
                # Wait 500ms after open_app so WinUI / desktop editors finish initializing before typing
                time.sleep(0.5)
            if not found_hwnd:
                expected_exes = {exe.lower() for exe in SAFE_OPEN_APP_ALLOWLIST.get(app_key, [])}
                fg = get_foreground_hwnd()
                for w in list_windows(exclude_bridge_ui=True):
                    if not w.is_minimized and w.process_name.lower() in expected_exes:
                        if w.hwnd == fg or not found_hwnd:
                            found_hwnd = w.hwnd
                            found_title = w.title
                            if w.hwnd == fg:
                                break
            if found_hwnd:
                self.last_opened_hwnd = found_hwnd
                if not is_mock:
                    activate_window(found_hwnd, restore_if_minimized=False)
                    if get_foreground_hwnd() != found_hwnd:
                        time.sleep(0.08)
                        activate_window(found_hwnd, restore_if_minimized=False)
                    focus_editable_uia(found_hwnd)
                    time.sleep(0.05)
                if self.capture_session is not None:
                    self.capture_session.wake_up()
            self.security.touch_activity()
            self.security.action_log.record(
                action="agent_open_app",
                target=app_key,
                detail={"pid": proc.pid, "hwnd": found_hwnd, "title": found_title},
                ok=True,
            )
            return {
                "ok": True,
                "action": "open_app",
                "app": app_key,
                "pid": proc.pid,
                "hwnd": found_hwnd,
                "title": found_title,
            }

        payload: dict[str, Any]
        if req.action in ("click", "dblclick"):
            if req.x is None or req.y is None:
                raise HTTPException(status_code=400, detail=f"'{req.action}' requires normalized 'x' and 'y' in [0, 1]")
            payload = {
                "type": req.action,
                "norm_x": float(req.x),
                "norm_y": float(req.y),
                "button": req.button,
                "confirmed": req.confirmed,
            }
        elif req.action == "scroll":
            payload = {
                "type": "wheel",
                "norm_x": 0.5 if req.x is None else float(req.x),
                "norm_y": 0.5 if req.y is None else float(req.y),
                "delta_x": float(req.delta_x),
                "delta_y": float(req.delta_y),
                "confirmed": req.confirmed,
            }
        elif req.action == "type":
            payload = {
                "type": "text_input",
                "text": req.text or "",
                "confirmed": req.confirmed,
            }
        elif req.action == "key":
            payload = {
                "type": "key_press",
                "key": req.key or "",
                "modifiers": req.modifiers,
                "confirmed": req.confirmed,
            }
        else:
            raise HTTPException(status_code=400, detail=f"Unsupported agent action: {req.action}")

        backend_used = self.capture_session.get_status().get("backend") if self.capture_session else None
        capture_rect, client_rect = self.get_current_target_rects(backend_used)
        if capture_rect is None:
            monitors = list_monitors()
            if monitors:
                capture_rect = monitors[0].rect
                client_rect = monitors[0].rect

        screen_x = None
        screen_y = None
        if "norm_x" in payload and "norm_y" in payload and capture_rect is not None:
            mapped = CoordinateMapper.map_normalized_to_screen(
                norm_x=float(payload["norm_x"]),
                norm_y=float(payload["norm_y"]),
                capture_rect=capture_rect,
                client_rect=client_rect,
            )
            if mapped.within_target:
                screen_x = mapped.screen_x
                screen_y = mapped.screen_y

        fg_proc = self.get_foreground_process_name()
        allowed, reason = self.security.validate_input_event(
            payload,
            active_target_type=self.active_target_type,
            active_hwnd=self.active_hwnd,
            allowed_rect=capture_rect,
            screen_x=screen_x,
            screen_y=screen_y,
            foreground_process_name=fg_proc,
        )
        if not allowed:
            self.stats["inputs_rejected"] += 1
            self.security.action_log.record(
                action=f"agent_{req.action}",
                target=f"{self.active_target_type}:{self.active_hwnd or self.active_monitor}",
                detail={"x": screen_x, "y": screen_y, "key": req.key},
                ok=False,
                reason=reason,
            )
            confirm_req = reason.startswith("Confirm destructive action required:")
            return {"ok": False, "action": req.action, "confirm_required": confirm_req, "error": reason}

        if payload["type"] in ("click", "dblclick", "wheel"):
            block_err = self.resolve_bridge_click_target(screen_x, screen_y)
            if block_err:
                self.stats["inputs_rejected"] += 1
                self.security.action_log.record(
                    action=f"agent_{req.action}",
                    target="bridge_window",
                    detail={"x": screen_x, "y": screen_y},
                    ok=False,
                    reason=block_err,
                )
                return {"ok": False, "action": req.action, "error": block_err}

        is_mock = isinstance(self.input_controller.backend, MockInputBackend)
        verify_hwnd = self._resolve_agent_target_hwnd(is_mock)
        dispatch_target_type = self.active_target_type or "window"
        dispatch_hwnd = self.active_hwnd
        before_text: Optional[str] = None
        verified: Optional[bool] = None
        retried = False

        if payload["type"] in ("text_input", "key_press") and verify_hwnd and not is_mock:
            self._ensure_target_focused(
                verify_hwnd,
                focus_editor=(payload["type"] == "text_input"),
                is_mock=is_mock,
            )
            dispatch_target_type = "window"
            dispatch_hwnd = verify_hwnd

        if payload["type"] == "text_input":
            win_info = get_window_info(verify_hwnd) if (verify_hwnd and not is_mock) else None
            if win_info and self.security.is_terminal_process(win_info.process_name):
                payload["use_clipboard"] = False
            before_text = self._read_type_verification_text(verify_hwnd)

        res = self.input_controller.dispatch(
            payload,
            target_type=dispatch_target_type,
            hwnd=dispatch_hwnd,
            screen_x=screen_x,
            screen_y=screen_y,
        )

        if res.ok and payload["type"] == "text_input":
            expected_text = str(payload.get("text", ""))
            time.sleep(0.01 if is_mock else 0.1)
            after_text = self._read_type_verification_text(verify_hwnd)
            if after_text is not None:
                verified = self._text_contains_typed(before_text, after_text, expected_text)
                if not verified:
                    retried = True
                    self._ensure_target_focused(verify_hwnd, focus_editor=True, is_mock=is_mock)
                    retry_payload = {**payload, "force_key_events": True}
                    res = self.input_controller.dispatch(
                        retry_payload,
                        target_type=dispatch_target_type,
                        hwnd=dispatch_hwnd,
                        screen_x=screen_x,
                        screen_y=screen_y,
                    )
                    if res.ok:
                        time.sleep(0.01 if is_mock else 0.12)
                        retry_after = self._read_type_verification_text(verify_hwnd)
                        verified = (
                            self._text_contains_typed(before_text, retry_after, expected_text)
                            if retry_after is not None
                            else False
                        )
                    else:
                        verified = False
            else:
                verified = False
            res.detail["verified"] = verified
            res.detail["uia_checked"] = after_text is not None
            res.detail["retried"] = retried

        if res.ok:
            self.stats["inputs_accepted"] += 1
            self.stats["last_focus_changed"] = res.focus_changed
            if self.capture_session is not None:
                self.capture_session.wake_up()
        else:
            self.stats["inputs_rejected"] += 1

        self.security.action_log.record(
            action=f"agent_{req.action}",
            target=f"{dispatch_target_type}:{dispatch_hwnd or self.active_monitor}",
            detail={**res.detail, **({"text": req.text} if req.text else {})},
            ok=res.ok,
            verified=verified,
            reason=res.error,
        )
        result: dict[str, Any] = {
            "ok": res.ok,
            "action": req.action,
            "focus_changed": res.focus_changed,
            "detail": res.detail,
            "error": res.error,
        }
        if payload["type"] == "text_input":
            result["verified"] = bool(verified)
        return result


def _is_localhost_request(request: Request) -> bool:
    client_host = request.client.host if request.client else ""
    if client_host not in ("127.0.0.1", "::1", "localhost", "testclient"):
        return False
    origin = request.headers.get("origin")
    if origin:
        host_hdr = origin.split("://", 1)[-1].split("/", 1)[0].split(":", 1)[0]
        if host_hdr not in ("127.0.0.1", "localhost"):
            return False
    return True


def create_app(
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    input_backend: Optional[InputBackend] = None,
    require_approval_code: bool = False,
    allow_missing_origin: bool = False,
    idle_timeout_sec: float = 60.0,
    enable_kill_hotkey: bool = False,
) -> FastAPI:
    runtime = BridgeRuntime(
        host=host,
        port=port,
        input_backend=input_backend,
        require_approval_code=require_approval_code,
        allow_missing_origin=allow_missing_origin,
        idle_timeout_sec=idle_timeout_sec,
    )

    kill_switch: Optional[GlobalKillSwitch] = None
    if enable_kill_hotkey and not isinstance(input_backend, MockInputBackend):
        kill_switch = GlobalKillSwitch(
            lambda: runtime.trigger_emergency_stop(
                stop_capture=False,
                reason="Hardware kill hotkey Ctrl+Alt+Shift+Esc pressed",
            )
        )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if kill_switch:
            kill_switch.start()

        async def _idle_watchdog() -> None:
            while True:
                await asyncio.sleep(2.0)
                if runtime.security.check_idle_timeout():
                    runtime.input_controller.release_all()
                    for ws in list(runtime.active_websockets):
                        try:
                            await ws.send_text(
                                json.dumps(
                                    {
                                        "type": "idle_timeout",
                                        "reason": "Switched to View-Only after 60s inactivity.",
                                        "security": runtime.security.snapshot(),
                                    }
                                )
                            )
                        except Exception:
                            pass

        idle_task = asyncio.create_task(_idle_watchdog())
        try:
            yield
        finally:
            idle_task.cancel()
            if kill_switch:
                kill_switch.stop()
            runtime.stop_capture()

    app = FastAPI(title="Muse Desktop Bridge", version="2.2.0", lifespan=lifespan)
    app.state.runtime = runtime

    @app.middleware("http")
    async def _localhost_and_security_headers(request: Request, call_next):
        # DNS-rebinding defense: only allow localhost Host headers
        raw_host = (request.headers.get("host") or "").split(":", 1)[0].strip("[]").lower()
        if raw_host and raw_host not in ("127.0.0.1", "localhost", "::1", "testserver"):
            return JSONResponse(status_code=403, content={"detail": "Disallowed Host header"})

        response = await call_next(request)
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; img-src 'self' blob: data:; "
            "style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; "
            "connect-src 'self' ws://127.0.0.1:* ws://localhost:*"
        )
        return response

    if FRONTEND_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(FRONTEND_DIR)), name="static")

    def require_token(token: Optional[str]) -> None:
        if not runtime.security.validate_token(token):
            raise HTTPException(status_code=401, detail="Invalid or missing bridge session token")

    @app.get("/")
    async def serve_index():
        return FileResponse(FRONTEND_DIR / "index.html", headers={"Cache-Control": "no-store"})

    @app.get("/diagnostics.html")
    async def serve_diagnostics():
        return FileResponse(FRONTEND_DIR / "diagnostics.html", headers={"Cache-Control": "no-store"})

    @app.get("/api/session/bootstrap")
    async def bootstrap_session(request: Request):
        if not _is_localhost_request(request):
            raise HTTPException(status_code=403, detail="Only localhost clients may bootstrap a session")
        sec_fetch_site = (request.headers.get("sec-fetch-site") or "").lower()
        if sec_fetch_site and sec_fetch_site not in ("same-origin", "none"):
            raise HTTPException(status_code=403, detail="Cross-site bootstrap requests are blocked")
        return {
            "session_token": runtime.security.state.session_token,
            "require_approval_code": runtime.require_approval_code,
            "port": runtime.port,
            "wgc_available": HAS_WGC,
            "kill_hotkey": "Ctrl+Alt+Shift+Esc",
            "security": runtime.security.snapshot(),
        }

    @app.get("/api/health")
    async def health():
        proc = psutil.Process(os.getpid())
        mem_mb = round(proc.memory_info().rss / (1024 * 1024), 2)
        cpu_pct = proc.cpu_percent(interval=None)
        cap_status = runtime.capture_session.get_status() if runtime.capture_session else {"running": False}
        return {
            "ok": True,
            "host": runtime.host,
            "port": runtime.port,
            "wgc_available": HAS_WGC,
            "kill_hotkey_registered": bool(kill_switch and kill_switch.registered),
            "capture": cap_status,
            "security": runtime.security.snapshot(),
            "stats": runtime.stats,
            "process": {"memory_mb": mem_mb, "cpu_percent": cpu_pct},
        }

    @app.get("/api/actions/log")
    async def get_action_log(
        limit: int = Query(default=60, ge=1, le=250),
        x_bridge_token: Optional[str] = Header(default=None),
    ):
        require_token(x_bridge_token)
        return {
            "ok": True,
            "entries": runtime.security.action_log.recent(limit=limit),
            "security": runtime.security.snapshot(),
        }

    @app.get("/api/targets")
    async def get_targets(x_bridge_token: Optional[str] = Header(default=None)):
        require_token(x_bridge_token)
        monitors = [m.to_dict() for m in list_monitors()]
        windows = [w.to_dict() for w in list_windows(exclude_bridge_ui=True)]
        return {"monitors": monitors, "windows": windows}

    @app.post("/api/window/split-screen")
    async def api_split_screen(x_bridge_token: Optional[str] = Header(default=None)):
        require_token(x_bridge_token)
        return await asyncio.to_thread(dock_bridge_window_half_screen, "right")

    @app.post("/api/capture/start")
    async def api_start_capture(
        req: StartCaptureRequest,
        x_bridge_token: Optional[str] = Header(default=None),
    ):
        require_token(x_bridge_token)
        return runtime.start_capture(req)

    @app.post("/api/capture/stop")
    async def api_stop_capture(x_bridge_token: Optional[str] = Header(default=None)):
        require_token(x_bridge_token)
        return runtime.stop_capture()

    @app.post("/api/capture/settings")
    async def api_update_settings(
        req: UpdateSettingsRequest,
        x_bridge_token: Optional[str] = Header(default=None),
    ):
        require_token(x_bridge_token)
        if runtime.capture_session is not None:
            runtime.capture_session.update_settings(fps=req.fps, quality=req.quality, max_width=req.max_width)
        if req.focus_policy is not None:
            runtime.input_controller.focus_policy = req.focus_policy
        return {
            "ok": True,
            "focus_policy": runtime.input_controller.focus_policy,
            "capture": runtime.capture_session.get_status() if runtime.capture_session else None,
        }

    @app.post("/api/control/authorize")
    async def api_authorize_control(
        req: AuthorizeControlRequest,
        x_bridge_token: Optional[str] = Header(default=None),
    ):
        require_token(x_bridge_token)
        if req.preset != "view_only":
            if req.target_type != runtime.active_target_type:
                raise HTTPException(status_code=400, detail="Start capture on the target before enabling control")
            if req.target_type == "window" and req.hwnd != runtime.active_hwnd:
                raise HTTPException(status_code=400, detail="Target window does not match active capture")
            if req.target_type == "window" and req.hwnd:
                info = get_window_info(req.hwnd)
                if info and info.is_elevated:
                    return JSONResponse(
                        status_code=403,
                        content={"ok": False, "error": "Target window is elevated; UIPI prevents input injection."},
                    )

        res = runtime.security.authorize_control(
            token=x_bridge_token or "",
            target_type=req.target_type,
            hwnd=req.hwnd,
            monitor_index=req.monitor_index,
            human_confirmed=req.human_confirmed,
            preset=req.preset,
            allow_sensitive_shortcuts=req.allow_sensitive_shortcuts,
            approval_code=req.approval_code,
            require_code=runtime.require_approval_code,
        )
        if not res["ok"]:
            raise HTTPException(status_code=403, detail=res["error"])
        return res

    @app.post("/api/control/disable")
    async def api_disable_control(x_bridge_token: Optional[str] = Header(default=None)):
        require_token(x_bridge_token)
        released = runtime.input_controller.release_all()
        res = runtime.security.revoke_control(emergency=False)
        res["released"] = released
        return res

    @app.post("/api/control/emergency-stop")
    async def api_emergency_stop(
        req: Optional[EmergencyStopRequest] = None,
        x_bridge_token: Optional[str] = Header(default=None),
    ):
        require_token(x_bridge_token)
        return runtime.trigger_emergency_stop(stop_capture=bool(req and req.stop_capture))

    @app.get("/api/uia/inspect")
    async def api_uia_inspect(
        hwnd: Optional[int] = Query(default=None),
        x_bridge_token: Optional[str] = Header(default=None),
    ):
        require_token(x_bridge_token)
        target_hwnd = hwnd or runtime.active_hwnd or get_foreground_hwnd()
        if not target_hwnd:
            raise HTTPException(status_code=400, detail="No window handle for UIA inspection")
        return await asyncio.to_thread(inspect_window_elements, int(target_hwnd))

    @app.post("/api/uia/invoke")
    async def api_uia_invoke(
        req: UiaInvokeRequest,
        x_bridge_token: Optional[str] = Header(default=None),
    ):
        require_token(x_bridge_token)
        sec = runtime.security.snapshot()
        if not sec["control_authorized"] or sec["emergency_stopped"]:
            raise HTTPException(status_code=403, detail="Interaction is not authorized")
        if sec["authorized_target_type"] == "window" and sec["authorized_hwnd"] != req.hwnd:
            raise HTTPException(status_code=403, detail="Window is not authorized for UIA invocation")
        return await asyncio.to_thread(
            invoke_uia_element,
            req.hwnd,
            req.name,
            req.automation_id,
            req.control_type_id,
            req.action,
            req.value,
        )

    @app.post("/api/uia/act")
    async def api_uia_act(
        req: UiaActRequest,
        x_bridge_token: Optional[str] = Header(default=None),
    ):
        require_token(x_bridge_token)
        return await asyncio.to_thread(runtime.execute_uia_action, req)

    @app.post("/api/agent/command")
    async def api_agent_command(
        req: AgentCommandRequest,
        x_bridge_token: Optional[str] = Header(default=None),
    ):
        require_token(x_bridge_token)
        return await asyncio.to_thread(runtime.execute_agent_command, req)

    @app.get("/api/clipboard")
    async def api_get_clipboard(x_bridge_token: Optional[str] = Header(default=None)):
        require_token(x_bridge_token)
        sec = runtime.security.snapshot()
        if not sec["control_authorized"] or sec["emergency_stopped"]:
            raise HTTPException(status_code=403, detail="Enable control before reading host clipboard")
        import win32clipboard
        import win32con

        text = ""
        try:
            win32clipboard.OpenClipboard()
            if win32clipboard.IsClipboardFormatAvailable(win32con.CF_UNICODETEXT):
                text = str(win32clipboard.GetClipboardData(win32con.CF_UNICODETEXT) or "")
        except Exception as exc:
            return {"ok": False, "error": str(exc), "text": ""}
        finally:
            try:
                win32clipboard.CloseClipboard()
            except Exception:
                pass
        return {"ok": True, "text": text[:16384]}

    @app.post("/api/clipboard")
    async def api_set_clipboard(
        req: ClipboardSetRequest,
        x_bridge_token: Optional[str] = Header(default=None),
    ):
        require_token(x_bridge_token)
        sec = runtime.security.snapshot()
        if not sec["control_authorized"] or sec["emergency_stopped"]:
            raise HTTPException(status_code=403, detail="Enable control before syncing clipboard to host")
        import win32clipboard
        import win32con

        try:
            win32clipboard.OpenClipboard()
            win32clipboard.EmptyClipboard()
            win32clipboard.SetClipboardData(win32con.CF_UNICODETEXT, req.text)
            runtime.security.action_log.record(
                action="clipboard_set",
                target="windows_clipboard",
                detail={"text": req.text},
                ok=True,
            )
            return {"ok": True, "length": len(req.text)}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        finally:
            try:
                win32clipboard.CloseClipboard()
            except Exception:
                pass

    @app.post("/api/diagnostics/report")
    async def save_diag_report(
        payload: dict[str, Any],
        request: Request,
        x_bridge_token: Optional[str] = Header(default=None),
    ):
        if not _is_localhost_request(request):
            raise HTTPException(status_code=403, detail="Localhost only")
        require_token(x_bridge_token)
        runtime.diagnostics_report = payload
        return {"ok": True, "saved_at": time.time(), "events": len(payload.get("recentEvents", []))}

    @app.get("/api/diagnostics/report")
    async def get_diag_report(x_bridge_token: Optional[str] = Header(default=None)):
        require_token(x_bridge_token)
        return {"ok": True, "report": runtime.diagnostics_report}

    @app.websocket("/ws/bridge")
    async def ws_bridge(websocket: WebSocket, token: Optional[str] = Query(default=None)):
        origin = websocket.headers.get("origin")
        if not runtime.security.validate_token(token):
            await websocket.close(code=4401, reason="Invalid session token")
            return
        if not (runtime.allow_missing_origin and origin is None):
            if not runtime.security.validate_origin(origin):
                await websocket.close(code=4403, reason="Origin not permitted")
                return

        await websocket.accept()
        runtime.active_websockets.add(websocket)
        stop_ws = asyncio.Event()

        def _get_normalized_cursor(rect: Rect) -> dict[str, Any]:
            try:
                pt = wt.POINT()
                ctypes.windll.user32.GetCursorPos(ctypes.byref(pt))
                if rect.width > 0 and rect.height > 0:
                    nx = (pt.x - rect.left) / float(rect.width)
                    ny = (pt.y - rect.top) / float(rect.height)
                    vis = (0.0 <= nx <= 1.0) and (0.0 <= ny <= 1.0)
                    return {"x": round(nx, 4), "y": round(ny, 4), "visible": vis}
            except Exception:
                pass
            return {"x": 0.0, "y": 0.0, "visible": False}

        async def sender_loop() -> None:
            last_seq = 0
            last_cursor: tuple[float, float, bool] = (-1.0, -1.0, False)
            notified_closed = False
            while not stop_ws.is_set():
                sess = runtime.capture_session
                if sess is None:
                    await asyncio.sleep(0.1)
                    continue
                frame = await asyncio.to_thread(sess.get_latest_encoded, last_seq, 0.2)
                if frame is None:
                    status = sess.get_status()
                    if status.get("closed") and not notified_closed:
                        notified_closed = True
                        runtime.security.revoke_control(emergency=False, reason="Target window closed")
                        await websocket.send_text(
                            json.dumps(
                                {
                                    "type": "target_closed",
                                    "reason": status.get("warning") or "Target window was closed.",
                                    "security": runtime.security.snapshot(),
                                }
                            )
                        )
                    elif status.get("warning"):
                        await websocket.send_text(json.dumps({"type": "capture_status", **status}))
                    elif runtime.latest_rect is not None:
                        c = _get_normalized_cursor(runtime.latest_rect)
                        ct = (round(c["x"], 3), round(c["y"], 3), bool(c["visible"]))
                        if ct != last_cursor:
                            last_cursor = ct
                            await websocket.send_text(json.dumps({"type": "cursor", **c}))
                    continue

                notified_closed = False
                if (last_seq == 0 or frame.seq != last_seq + 1) and not frame.is_keyframe:
                    kf = await asyncio.to_thread(sess.get_keyframe_snapshot)
                    if kf is not None:
                        frame = kf

                last_seq = frame.seq
                runtime.latest_rect = frame.capture_rect
                fg = get_foreground_hwnd()
                sec_snap = runtime.security.snapshot()
                cursor_info = _get_normalized_cursor(frame.capture_rect)
                last_cursor = (
                    round(cursor_info["x"], 3),
                    round(cursor_info["y"], 3),
                    bool(cursor_info["visible"]),
                )
                patch_meta = [
                    {"x": p.x, "y": p.y, "w": p.w, "h": p.h, "len": len(p.jpeg_bytes)}
                    for p in frame.patches
                ]
                header = json.dumps(
                    {
                        "seq": frame.seq,
                        "ts": round(frame.timestamp, 4),
                        "w": frame.width,
                        "h": frame.height,
                        "src_w": frame.source_width,
                        "src_h": frame.source_height,
                        "keyframe": frame.is_keyframe,
                        "patches": patch_meta,
                        "rect": frame.capture_rect.to_dict(),
                        "backend": frame.backend,
                        "cap_ms": frame.capture_ms,
                        "diff_ms": frame.diff_ms,
                        "enc_ms": frame.encode_ms,
                        "changed_ratio": frame.changed_ratio,
                        "quality_used": frame.quality_used,
                        "bridge_masked": frame.bridge_masked,
                        "cursor": cursor_info,
                        "is_minimized": frame.is_minimized,
                        "warning": frame.warning,
                        "fg_hwnd": fg,
                        "target_focused": (fg == runtime.active_hwnd) if runtime.active_hwnd else True,
                        "control_authorized": sec_snap["control_authorized"],
                        "control_preset": sec_snap["control_preset"],
                    }
                ).encode("utf-8")
                payload = b"".join(p.jpeg_bytes for p in frame.patches)
                packet = FRAME_MAGIC + struct.pack(">I", len(header)) + header + payload
                await websocket.send_bytes(packet)
                runtime.stats["frames_sent"] += 1

        async def receiver_loop() -> None:
            while not stop_ws.is_set():
                raw = await websocket.receive_text()
                try:
                    msg = json.loads(raw)
                except Exception:
                    await websocket.send_text(json.dumps({"type": "error", "error": "Invalid JSON message"}))
                    continue

                mtype = msg.get("type")
                if mtype == "ping":
                    await websocket.send_text(
                        json.dumps(
                            {
                                "type": "pong",
                                "client_ts": msg.get("client_ts"),
                                "server_ts": time.time() * 1000.0,
                                "security": runtime.security.snapshot(),
                            }
                        )
                    )
                    continue

                if mtype == "emergency_stop":
                    stop_res = runtime.trigger_emergency_stop(
                        stop_capture=bool(msg.get("stop_capture", False)),
                        reason="Browser emergency stop",
                    )
                    await websocket.send_text(
                        json.dumps({"type": "emergency_ack", "released": stop_res["released"], "security": stop_res["status"]})
                    )
                    continue

                if mtype == "uia_click":
                    try:
                        act_req = UiaActRequest(
                            hwnd=msg.get("hwnd"),
                            name=msg.get("name"),
                            automation_id=msg.get("automation_id"),
                            control_type=msg.get("control_type"),
                            action=msg.get("action", "click"),
                            value=msg.get("value"),
                            wait_ms=int(msg.get("wait_ms", 1500)),
                            verify_after=bool(msg.get("verify_after", True)),
                            retry_once=bool(msg.get("retry_once", True)),
                            confirmed=bool(msg.get("confirmed", False)),
                        )
                        res_uia = await asyncio.to_thread(runtime.execute_uia_action, act_req)
                        await websocket.send_text(json.dumps({"type": "uia_ack", **res_uia}))
                    except HTTPException as exc:
                        await websocket.send_text(
                            json.dumps({"type": "input_rejected", "action": "uia_click", "reason": exc.detail})
                        )
                    continue

                backend_used = None
                if runtime.capture_session:
                    backend_used = runtime.capture_session.get_status().get("backend")
                capture_rect, client_rect = runtime.get_current_target_rects(backend_used)

                screen_x = None
                screen_y = None
                if "norm_x" in msg and "norm_y" in msg and capture_rect is not None:
                    try:
                        mapped = CoordinateMapper.map_normalized_to_screen(
                            norm_x=float(msg["norm_x"]),
                            norm_y=float(msg["norm_y"]),
                            capture_rect=capture_rect,
                            client_rect=client_rect,
                        )
                        if mapped.within_target:
                            screen_x = mapped.screen_x
                            screen_y = mapped.screen_y
                    except Exception:
                        pass

                fg_proc = await asyncio.to_thread(runtime.get_foreground_process_name)
                allowed, reason = runtime.security.validate_input_event(
                    msg,
                    active_target_type=runtime.active_target_type,
                    active_hwnd=runtime.active_hwnd,
                    allowed_rect=capture_rect,
                    screen_x=screen_x,
                    screen_y=screen_y,
                    foreground_process_name=fg_proc,
                )
                if not allowed:
                    runtime.stats["inputs_rejected"] += 1
                    runtime.security.action_log.record(
                        action=str(mtype),
                        target=f"{runtime.active_target_type}:{runtime.active_hwnd or runtime.active_monitor}",
                        detail={"x": screen_x, "y": screen_y, "key": msg.get("key")},
                        ok=False,
                        reason=reason,
                    )
                    confirm_req = reason.startswith("Confirm destructive action required:")
                    await websocket.send_text(
                        json.dumps(
                            {
                                "type": "input_rejected",
                                "action": mtype,
                                "reason": reason,
                                "confirm_required": confirm_req,
                                "pending_payload": msg if confirm_req else None,
                            }
                        )
                    )
                    continue

                if mtype in ("click", "dblclick", "mouse_down", "mouse_up", "wheel"):
                    msg_err = await asyncio.to_thread(runtime.resolve_bridge_click_target, screen_x, screen_y)
                    if msg_err:
                        runtime.stats["inputs_rejected"] += 1
                        runtime.security.action_log.record(
                            action=str(mtype),
                            target="bridge_window",
                            detail={"x": screen_x, "y": screen_y},
                            ok=False,
                            reason=msg_err,
                        )
                        await websocket.send_text(
                            json.dumps({"type": "input_rejected", "action": mtype, "reason": msg_err})
                        )
                        continue

                res = await asyncio.to_thread(
                    runtime.input_controller.dispatch,
                    msg,
                    target_type=runtime.active_target_type or "window",
                    hwnd=runtime.active_hwnd,
                    screen_x=screen_x,
                    screen_y=screen_y,
                )
                if res.ok:
                    runtime.stats["inputs_accepted"] += 1
                    runtime.stats["last_focus_changed"] = res.focus_changed
                    if runtime.capture_session is not None:
                        runtime.capture_session.wake_up()
                else:
                    runtime.stats["inputs_rejected"] += 1

                runtime.security.action_log.record(
                    action=res.action,
                    target=f"{runtime.active_target_type}:{runtime.active_hwnd or runtime.active_monitor}",
                    detail={**res.detail, **({"text": msg.get("text")} if "text" in msg else {})},
                    ok=res.ok,
                    reason=res.error,
                )
                await websocket.send_text(
                    json.dumps(
                        {
                            "type": "input_ack",
                            "ok": res.ok,
                            "action": res.action,
                            "focus_changed": res.focus_changed,
                            "error": res.error,
                            "detail": res.detail,
                        }
                    )
                )

        sender_task = asyncio.create_task(sender_loop())
        receiver_task = asyncio.create_task(receiver_loop())
        try:
            done, pending = await asyncio.wait(
                {sender_task, receiver_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            for t in pending:
                t.cancel()
            for t in done:
                exc = t.exception()
                if exc and not isinstance(exc, (WebSocketDisconnect, asyncio.CancelledError)):
                    raise exc
        except WebSocketDisconnect:
            pass
        finally:
            stop_ws.set()
            runtime.active_websockets.discard(websocket)
            sender_task.cancel()
            receiver_task.cancel()
            runtime.input_controller.release_all()
            runtime.security.revoke_control(emergency=False, reason="WebSocket disconnected")

    return app


def _open_url_in_chrome(url: str) -> None:
    import subprocess
    import webbrowser

    chrome_paths = [
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    ]
    for p in chrome_paths:
        if os.path.exists(p):
            try:
                subprocess.Popen([p, url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                return
            except Exception:
                pass
    webbrowser.open(url)


def _is_bridge_already_running(host: str, port: int) -> bool:
    import urllib.request

    try:
        with urllib.request.urlopen(f"http://{host}:{port}/api/health", timeout=0.6) as resp:
            if resp.status == 200:
                data = json.loads(resp.read().decode("utf-8"))
                return bool(data.get("ok") and "wgc_available" in data)
    except Exception:
        return False
    return False


def _find_available_port(host: str, start_port: int) -> int:
    import socket

    for candidate in range(start_port, start_port + 20):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind((host, candidate))
                return candidate
            except OSError:
                continue
    return start_port


def main() -> None:
    import argparse
    import urllib.request
    import uvicorn

    parser = argparse.ArgumentParser(description="Muse Desktop Bridge Server")
    parser.add_argument("--open-browser", action="store_true", help="Open Google Chrome once server is ready")
    parser.add_argument("--diag", action="store_true", help="Open diagnostics.html instead of main mirror")
    parser.add_argument("--port", type=int, default=int(os.environ.get("MUSE_BRIDGE_PORT", "8765")))
    args = parser.parse_args()

    host = os.environ.get("MUSE_BRIDGE_HOST", "127.0.0.1")
    if host not in ("127.0.0.1", "localhost", "::1"):
        raise SystemExit(f"Refusing non-localhost host binding: {host}")
    port = args.port
    require_code = os.environ.get("MUSE_REQUIRE_APPROVAL_CODE", "0") == "1"
    suffix = "/diagnostics.html" if args.diag else "/"

    if _is_bridge_already_running(host, port):
        url = f"http://{host}:{port}{suffix}"
        print(f"Muse Desktop Bridge is already running at {url}")
        if args.open_browser:
            _open_url_in_chrome(url)
        return

    port = _find_available_port(host, port)
    app = create_app(
        host=host,
        port=port,
        require_approval_code=require_code,
        enable_kill_hotkey=True,
    )
    sec = app.state.runtime.security.state
    url = f"http://{host}:{port}{suffix}"

    print("=" * 64)
    print("Muse Desktop Bridge (Localhost Only)")
    print(f"Open in Chrome:      http://{host}:{port}/")
    print(f"Phase 1 Diagnostics: http://{host}:{port}/diagnostics.html")
    print(f"WGC API available:   {HAS_WGC}")
    print("Laptop Kill Hotkey:  Ctrl+Alt+Shift+Esc")
    if require_code:
        print(f"Host Approval Code:  {sec.approval_code}")
    print("Press Ctrl+C to stop the server safely.")
    print("=" * 64)

    if args.open_browser:
        def _launch_when_ready() -> None:
            for _ in range(80):
                try:
                    with urllib.request.urlopen(f"http://{host}:{port}/api/health", timeout=0.4) as r:
                        if r.status == 200:
                            _open_url_in_chrome(url)
                            return
                except Exception:
                    time.sleep(0.15)

        threading.Thread(target=_launch_when_ready, daemon=True).start()

    uvicorn.run(app, host=host, port=port, log_level="warning")


if __name__ == "__main__":
    main()
