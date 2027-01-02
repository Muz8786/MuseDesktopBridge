"""Authorized Windows mouse & keyboard input controller with state tracking and mock support."""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Literal, Optional, Protocol

try:
    import win32clipboard
    import win32con
except Exception:
    win32clipboard = None  # type: ignore[assignment]
    win32con = None  # type: ignore[assignment]

from .window_manager import (
    activate_window,
    enable_dpi_awareness,
    get_foreground_hwnd,
    is_point_on_bridge_window,
    is_window_valid,
)

FocusPolicy = Literal["activate_on_input", "strict_foreground_only"]

INPUT_MOUSE = 0
INPUT_KEYBOARD = 1

MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_HWHEEL = 0x01000

KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004

WHEEL_DELTA = 120

VK_MAP: dict[str, int] = {
    "backspace": 0x08,
    "tab": 0x09,
    "enter": 0x0D,
    "return": 0x0D,
    "shift": 0x10,
    "control": 0x11,
    "ctrl": 0x11,
    "alt": 0x12,
    "pause": 0x13,
    "capslock": 0x14,
    "escape": 0x1B,
    "esc": 0x1B,
    " ": 0x20,
    "space": 0x20,
    "pageup": 0x21,
    "pagedown": 0x22,
    "end": 0x23,
    "home": 0x24,
    "arrowleft": 0x25,
    "left": 0x25,
    "arrowup": 0x26,
    "up": 0x26,
    "arrowright": 0x27,
    "right": 0x27,
    "arrowdown": 0x28,
    "down": 0x28,
    "insert": 0x2D,
    "delete": 0x2E,
    "del": 0x2E,
    "meta": 0x5B,
    "win": 0x5B,
    "f1": 0x70,
    "f2": 0x71,
    "f3": 0x72,
    "f4": 0x73,
    "f5": 0x74,
    "f6": 0x75,
    "f7": 0x76,
    "f8": 0x77,
    "f9": 0x78,
    "f10": 0x79,
    "f11": 0x7A,
    "f12": 0x7B,
    "numpad0": 0x60,
    "numpad1": 0x61,
    "numpad2": 0x62,
    "numpad3": 0x63,
    "numpad4": 0x64,
    "numpad5": 0x65,
    "numpad6": 0x66,
    "numpad7": 0x67,
    "numpad8": 0x68,
    "numpad9": 0x69,
    "multiply": 0x6A,
    "add": 0x6B,
    "subtract": 0x6D,
    "decimal": 0x6E,
    "divide": 0x6F,
}

EXTENDED_VKS = {0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2D, 0x2E, 0x5B, 0x6F}


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wt.LONG),
        ("dy", wt.LONG),
        ("mouseData", wt.DWORD),
        ("dwFlags", wt.DWORD),
        ("time", wt.DWORD),
        ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong)),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wt.WORD),
        ("wScan", wt.WORD),
        ("dwFlags", wt.DWORD),
        ("time", wt.DWORD),
        ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong)),
    ]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wt.DWORD),
        ("wParamL", wt.WORD),
        ("wParamH", wt.WORD),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [
        ("mi", MOUSEINPUT),
        ("ki", KEYBDINPUT),
        ("hi", HARDWAREINPUT),
    ]


class INPUT(ctypes.Structure):
    _fields_ = [("type", wt.DWORD), ("union", _INPUT_UNION)]


def resolve_virtual_key(key: str) -> Optional[int]:
    """Map browser KeyboardEvent.key strings to Windows Virtual-Key codes."""
    if not key:
        return None
    low = key.lower()
    if low in VK_MAP:
        return VK_MAP[low]
    if len(key) == 1:
        vk = ctypes.windll.user32.VkKeyScanW(ord(key))
        if vk != -1:
            return vk & 0xFF
    return None


@dataclass
class InputResult:
    ok: bool
    action: str
    focus_changed: bool = False
    error: str = ""
    detail: dict[str, Any] = field(default_factory=dict)


class InputBackend(Protocol):
    def move_mouse(self, x: int, y: int) -> None: ...
    def mouse_down(self, x: int, y: int, button: str) -> None: ...
    def mouse_up(self, x: int, y: int, button: str) -> None: ...
    def scroll(self, x: int, y: int, delta_x: int, delta_y: int) -> None: ...
    def key_down(self, vk: int) -> None: ...
    def key_up(self, vk: int) -> None: ...
    def send_unicode_text(self, text: str) -> None: ...
    def release_all(self) -> list[str]: ...


class Win32InputBackend:
    """Real Windows SendInput + SetCursorPos implementation with held-input tracking."""

    def __init__(self) -> None:
        enable_dpi_awareness()
        self._user32 = ctypes.windll.user32
        self._lock = threading.Lock()
        self._held_buttons: set[str] = set()
        self._held_vks: set[int] = set()

    def _send(self, inputs: list[INPUT]) -> int:
        arr = (INPUT * len(inputs))(*inputs)
        return int(self._user32.SendInput(len(inputs), arr, ctypes.sizeof(INPUT)))

    def move_mouse(self, x: int, y: int) -> None:
        self._user32.SetCursorPos(int(x), int(y))

    def get_cursor_pos(self) -> tuple[int, int]:
        pt = wt.POINT()
        self._user32.GetCursorPos(ctypes.byref(pt))
        return int(pt.x), int(pt.y)

    def _should_restore_cursor(self) -> Optional[tuple[int, int]]:
        ox, oy = self.get_cursor_pos()
        if is_point_on_bridge_window(ox, oy):
            return (ox, oy)
        return None

    def mouse_down(self, x: int, y: int, button: str = "left") -> None:
        self._user32.SetCursorPos(int(x), int(y))
        flag = {
            "left": MOUSEEVENTF_LEFTDOWN,
            "right": MOUSEEVENTF_RIGHTDOWN,
            "middle": MOUSEEVENTF_MIDDLEDOWN,
        }.get(button, MOUSEEVENTF_LEFTDOWN)
        inp = INPUT(type=INPUT_MOUSE, union=_INPUT_UNION(mi=MOUSEINPUT(0, 0, 0, flag, 0, None)))
        self._send([inp])
        with self._lock:
            self._held_buttons.add(button)

    def mouse_up(self, x: int, y: int, button: str = "left") -> None:
        self._user32.SetCursorPos(int(x), int(y))
        flag = {
            "left": MOUSEEVENTF_LEFTUP,
            "right": MOUSEEVENTF_RIGHTUP,
            "middle": MOUSEEVENTF_MIDDLEUP,
        }.get(button, MOUSEEVENTF_LEFTUP)
        inp = INPUT(type=INPUT_MOUSE, union=_INPUT_UNION(mi=MOUSEINPUT(0, 0, 0, flag, 0, None)))
        self._send([inp])
        with self._lock:
            self._held_buttons.discard(button)

    def scroll(self, x: int, y: int, delta_x: int, delta_y: int) -> None:
        self._user32.SetCursorPos(int(x), int(y))
        events: list[INPUT] = []
        if delta_y:
            # Browser positive deltaY scrolls down; Windows negative WHEEL_DELTA scrolls down
            ticks = max(-10 * WHEEL_DELTA, min(10 * WHEEL_DELTA, int(round(-delta_y))))
            events.append(
                INPUT(
                    type=INPUT_MOUSE,
                    union=_INPUT_UNION(mi=MOUSEINPUT(0, 0, ticks & 0xFFFFFFFF, MOUSEEVENTF_WHEEL, 0, None)),
                )
            )
        if delta_x:
            ticks_x = max(-10 * WHEEL_DELTA, min(10 * WHEEL_DELTA, int(round(delta_x))))
            events.append(
                INPUT(
                    type=INPUT_MOUSE,
                    union=_INPUT_UNION(mi=MOUSEINPUT(0, 0, ticks_x & 0xFFFFFFFF, MOUSEEVENTF_HWHEEL, 0, None)),
                )
            )
        if events:
            self._send(events)

    def key_down(self, vk: int) -> None:
        scan = self._user32.MapVirtualKeyW(vk, 0)
        flags = KEYEVENTF_EXTENDEDKEY if vk in EXTENDED_VKS else 0
        inp = INPUT(type=INPUT_KEYBOARD, union=_INPUT_UNION(ki=KEYBDINPUT(vk, scan, flags, 0, None)))
        self._send([inp])
        with self._lock:
            self._held_vks.add(vk)

    def key_up(self, vk: int) -> None:
        scan = self._user32.MapVirtualKeyW(vk, 0)
        flags = KEYEVENTF_KEYUP | (KEYEVENTF_EXTENDEDKEY if vk in EXTENDED_VKS else 0)
        inp = INPUT(type=INPUT_KEYBOARD, union=_INPUT_UNION(ki=KEYBDINPUT(vk, scan, flags, 0, None)))
        self._send([inp])
        with self._lock:
            self._held_vks.discard(vk)

    def _open_clipboard_retry(self, attempts: int = 6, delay_s: float = 0.025) -> bool:
        if win32clipboard is None:
            return False
        for _ in range(attempts):
            try:
                win32clipboard.OpenClipboard()
                return True
            except Exception:
                time.sleep(delay_s)
        return False

    def paste_text_via_clipboard(self, text: str) -> bool:
        """Paste full text via CF_UNICODETEXT + Ctrl+V, restoring previous clipboard text."""
        if not text:
            return True
        if win32clipboard is None or win32con is None:
            return False

        saved_text: Optional[str] = None
        had_unicode = False

        if not self._open_clipboard_retry():
            return False
        try:
            if win32clipboard.IsClipboardFormatAvailable(win32con.CF_UNICODETEXT):
                had_unicode = True
                saved_text = win32clipboard.GetClipboardData(win32con.CF_UNICODETEXT)
            win32clipboard.EmptyClipboard()
            win32clipboard.SetClipboardText(text, win32con.CF_UNICODETEXT)
        except Exception:
            return False
        finally:
            try:
                win32clipboard.CloseClipboard()
            except Exception:
                pass

        try:
            ctrl_down = INPUT(type=INPUT_KEYBOARD, union=_INPUT_UNION(ki=KEYBDINPUT(0x11, 0, 0, 0, None)))
            v_down = INPUT(type=INPUT_KEYBOARD, union=_INPUT_UNION(ki=KEYBDINPUT(0x56, 0, 0, 0, None)))
            v_up = INPUT(type=INPUT_KEYBOARD, union=_INPUT_UNION(ki=KEYBDINPUT(0x56, 0, KEYEVENTF_KEYUP, 0, None)))
            ctrl_up = INPUT(type=INPUT_KEYBOARD, union=_INPUT_UNION(ki=KEYBDINPUT(0x11, 0, KEYEVENTF_KEYUP, 0, None)))
            self._send([ctrl_down])
            time.sleep(0.015)
            self._send([v_down, v_up])
            time.sleep(0.015)
            self._send([ctrl_up])
            # Give the target app time to consume WM_PASTE before restoring old clipboard
            time.sleep(0.08)
            return True
        except Exception:
            return False
        finally:
            if self._open_clipboard_retry():
                try:
                    win32clipboard.EmptyClipboard()
                    if had_unicode and saved_text is not None:
                        win32clipboard.SetClipboardText(saved_text, win32con.CF_UNICODETEXT)
                except Exception:
                    pass
                finally:
                    try:
                        win32clipboard.CloseClipboard()
                    except Exception:
                        pass

    def send_unicode_text(self, text: str, delay_ms: float = 22.0) -> None:
        """Send text one character at a time with explicit key down/up and 15-25ms pacing."""
        if not text:
            return
        delay_s = max(0.0, delay_ms / 1000.0)
        normalized = text.replace("\r\n", "\n").replace("\r", "\n")
        total = len(normalized)
        winmm = None
        timer_set = False
        try:
            winmm = ctypes.windll.winmm
            timer_set = winmm.timeBeginPeriod(1) == 0
        except Exception:
            timer_set = False
        try:
            for idx, ch in enumerate(normalized):
                if ch == "\n":
                    vk = 0x0D
                    self._send([INPUT(type=INPUT_KEYBOARD, union=_INPUT_UNION(ki=KEYBDINPUT(vk, 0x1C, 0, 0, None)))])
                    time.sleep(0.003)
                    self._send([INPUT(type=INPUT_KEYBOARD, union=_INPUT_UNION(ki=KEYBDINPUT(vk, 0x1C, KEYEVENTF_KEYUP, 0, None)))])
                else:
                    units = ch.encode("utf-16-le")
                    for pos in range(0, len(units), 2):
                        code = int.from_bytes(units[pos:pos + 2], "little")
                        self._send([INPUT(type=INPUT_KEYBOARD, union=_INPUT_UNION(ki=KEYBDINPUT(0, code, KEYEVENTF_UNICODE, 0, None)))])
                        time.sleep(0.003)
                        self._send([INPUT(type=INPUT_KEYBOARD, union=_INPUT_UNION(ki=KEYBDINPUT(0, code, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP, 0, None)))])
                if delay_s > 0 and idx < total - 1:
                    time.sleep(delay_s)
        finally:
            if timer_set and winmm is not None:
                try:
                    winmm.timeEndPeriod(1)
                except Exception:
                    pass

    def release_all(self) -> list[str]:
        released: list[str] = []
        with self._lock:
            buttons = list(self._held_buttons)
            vks = list(self._held_vks)
            self._held_buttons.clear()
            self._held_vks.clear()

        for btn in buttons:
            flag = {
                "left": MOUSEEVENTF_LEFTUP,
                "right": MOUSEEVENTF_RIGHTUP,
                "middle": MOUSEEVENTF_MIDDLEUP,
            }.get(btn, MOUSEEVENTF_LEFTUP)
            inp = INPUT(type=INPUT_MOUSE, union=_INPUT_UNION(mi=MOUSEINPUT(0, 0, 0, flag, 0, None)))
            self._send([inp])
            released.append(f"mouse:{btn}")

        # Always release common modifiers too for fail-safe cleanup
        for vk in set(vks) | {0x10, 0x11, 0x12, 0x5B}:
            if vk in vks or (self._user32.GetAsyncKeyState(vk) & 0x8000):
                scan = self._user32.MapVirtualKeyW(vk, 0)
                flags = KEYEVENTF_KEYUP | (KEYEVENTF_EXTENDEDKEY if vk in EXTENDED_VKS else 0)
                inp = INPUT(type=INPUT_KEYBOARD, union=_INPUT_UNION(ki=KEYBDINPUT(vk, scan, flags, 0, None)))
                self._send([inp])
                released.append(f"vk:{vk}")
        return released


class MockInputBackend:
    """In-memory mock input backend for deterministic automated unit & integration testing."""

    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []
        self.held_buttons: set[str] = set()
        self.held_vks: set[int] = set()

    def move_mouse(self, x: int, y: int) -> None:
        self.events.append({"action": "move_mouse", "x": x, "y": y})

    def mouse_down(self, x: int, y: int, button: str = "left") -> None:
        self.held_buttons.add(button)
        self.events.append({"action": "mouse_down", "x": x, "y": y, "button": button})

    def mouse_up(self, x: int, y: int, button: str = "left") -> None:
        self.held_buttons.discard(button)
        self.events.append({"action": "mouse_up", "x": x, "y": y, "button": button})

    def scroll(self, x: int, y: int, delta_x: int, delta_y: int) -> None:
        self.events.append({"action": "scroll", "x": x, "y": y, "delta_x": delta_x, "delta_y": delta_y})

    def key_down(self, vk: int) -> None:
        self.held_vks.add(vk)
        self.events.append({"action": "key_down", "vk": vk})

    def key_up(self, vk: int) -> None:
        self.held_vks.discard(vk)
        self.events.append({"action": "key_up", "vk": vk})

    def send_unicode_text(self, text: str) -> None:
        self.events.append({"action": "text", "text": text})

    def release_all(self) -> list[str]:
        released = [f"mouse:{b}" for b in sorted(self.held_buttons)] + [f"vk:{k}" for k in sorted(self.held_vks)]
        self.held_buttons.clear()
        self.held_vks.clear()
        self.events.append({"action": "release_all", "released": released})
        return released


class InputController:
    """High-level input dispatcher enforcing focus policy and clean disconnect release."""

    def __init__(self, backend: Optional[InputBackend] = None, focus_policy: FocusPolicy = "activate_on_input") -> None:
        self.backend: InputBackend = backend or Win32InputBackend()
        self.focus_policy: FocusPolicy = focus_policy
        self._is_mock = isinstance(backend, MockInputBackend)

    def ensure_target_focus(self, target_type: str, hwnd: Optional[int]) -> tuple[bool, bool, str]:
        if target_type != "window" or not hwnd or self._is_mock:
            return True, False, ""
        if not is_window_valid(hwnd):
            return False, False, "Target window no longer exists"
        fg = get_foreground_hwnd()
        if fg == hwnd:
            return True, False, ""
        if self.focus_policy == "strict_foreground_only":
            return False, False, "Target window is not in foreground (strict_foreground_only policy)"
        ok = activate_window(hwnd, restore_if_minimized=False)
        if not ok:
            return False, False, "Could not bring target window to foreground (minimized or OS focus lock)"
        time.sleep(0.03)
        return True, True, ""

    def dispatch(
        self,
        payload: dict[str, Any],
        *,
        target_type: str,
        hwnd: Optional[int],
        screen_x: Optional[int] = None,
        screen_y: Optional[int] = None,
    ) -> InputResult:
        ev_type = payload.get("type", "")
        if ev_type == "release_all":
            released = self.backend.release_all()
            return InputResult(ok=True, action="release_all", detail={"released": released})

        # Mouse movement alone shouldn't steal focus unless dragging or clicking
        needs_focus = ev_type != "mouse_move"
        focus_changed = False
        if needs_focus:
            ok_focus, focus_changed, err = self.ensure_target_focus(target_type, hwnd)
            if not ok_focus:
                return InputResult(ok=False, action=ev_type, error=err)

        button = str(payload.get("button", "left")).lower()
        if button not in ("left", "right", "middle"):
            button = "left"

        if ev_type == "mouse_move":
            assert screen_x is not None and screen_y is not None
            self.backend.move_mouse(screen_x, screen_y)
            return InputResult(ok=True, action="mouse_move", detail={"x": screen_x, "y": screen_y})

        if ev_type == "mouse_down":
            assert screen_x is not None and screen_y is not None
            self.backend.mouse_down(screen_x, screen_y, button)
            return InputResult(ok=True, action="mouse_down", focus_changed=focus_changed, detail={"x": screen_x, "y": screen_y, "button": button})

        if ev_type == "mouse_up":
            assert screen_x is not None and screen_y is not None
            self.backend.mouse_up(screen_x, screen_y, button)
            return InputResult(ok=True, action="mouse_up", focus_changed=focus_changed, detail={"x": screen_x, "y": screen_y, "button": button})

        if ev_type == "click":
            assert screen_x is not None and screen_y is not None
            restore_fn = getattr(self.backend, "_should_restore_cursor", None)
            restore = None if (self._is_mock or restore_fn is None) else restore_fn()
            self.backend.mouse_down(screen_x, screen_y, button)
            self.backend.mouse_up(screen_x, screen_y, button)
            if restore is not None:
                time.sleep(0.01)
                self.backend.move_mouse(restore[0], restore[1])
            return InputResult(ok=True, action="click", focus_changed=focus_changed, detail={"x": screen_x, "y": screen_y, "button": button})

        if ev_type == "dblclick":
            assert screen_x is not None and screen_y is not None
            restore_fn = getattr(self.backend, "_should_restore_cursor", None)
            restore = None if (self._is_mock or restore_fn is None) else restore_fn()
            for _ in range(2):
                self.backend.mouse_down(screen_x, screen_y, button)
                self.backend.mouse_up(screen_x, screen_y, button)
            if restore is not None:
                time.sleep(0.01)
                self.backend.move_mouse(restore[0], restore[1])
            return InputResult(ok=True, action="dblclick", focus_changed=focus_changed, detail={"x": screen_x, "y": screen_y, "button": button})

        if ev_type == "wheel":
            assert screen_x is not None and screen_y is not None
            restore_fn = getattr(self.backend, "_should_restore_cursor", None)
            restore = None if (self._is_mock or restore_fn is None) else restore_fn()
            dx = int(round(float(payload.get("delta_x", 0))))
            dy = int(round(float(payload.get("delta_y", 0))))
            self.backend.scroll(screen_x, screen_y, dx, dy)
            if restore is not None:
                time.sleep(0.01)
                self.backend.move_mouse(restore[0], restore[1])
            return InputResult(ok=True, action="wheel", focus_changed=focus_changed, detail={"x": screen_x, "y": screen_y, "dx": dx, "dy": dy})

        if ev_type in ("key_down", "key_up", "key_press"):
            key = str(payload.get("key", ""))
            mods = payload.get("modifiers") or {}
            mod_vks = []
            if isinstance(mods, dict):
                if mods.get("ctrl"):
                    mod_vks.append(0x11)
                if mods.get("alt"):
                    mod_vks.append(0x12)
                if mods.get("shift"):
                    mod_vks.append(0x10)
                if mods.get("meta"):
                    mod_vks.append(0x5B)

            vk = resolve_virtual_key(key)
            if vk is None and len(key) == 1 and ev_type == "key_press" and not mod_vks:
                self.backend.send_unicode_text(key)
                return InputResult(ok=True, action="text_fallback", focus_changed=focus_changed, detail={"key": key})
            if vk is None:
                return InputResult(ok=False, action=ev_type, error=f"Unsupported key: {key}")

            if ev_type == "key_down":
                self.backend.key_down(vk)
            elif ev_type == "key_up":
                self.backend.key_up(vk)
            else:
                # If single printable char without ctrl/alt/meta modifiers, Unicode input avoids Shift/layout mismatches
                if len(key) == 1 and not any(mods.get(m) for m in ("ctrl", "alt", "meta") if isinstance(mods, dict)):
                    self.backend.send_unicode_text(key)
                else:
                    for mvk in mod_vks:
                        self.backend.key_down(mvk)
                    self.backend.key_down(vk)
                    self.backend.key_up(vk)
                    for mvk in reversed(mod_vks):
                        self.backend.key_up(mvk)
            return InputResult(ok=True, action=ev_type, focus_changed=focus_changed, detail={"key": key, "vk": vk})

        if ev_type == "text_input":
            txt = str(payload.get("text", ""))
            force_keys = bool(payload.get("force_key_events", False))
            use_clip = bool(payload.get("use_clipboard", True)) and not force_keys
            method = "send_input"
            if use_clip and hasattr(self.backend, "paste_text_via_clipboard"):
                if self.backend.paste_text_via_clipboard(txt):
                    method = "clipboard_paste"
                else:
                    self.backend.send_unicode_text(txt)
                    method = "send_input_paced"
            else:
                self.backend.send_unicode_text(txt)
                if hasattr(self.backend, "paste_text_via_clipboard"):
                    method = "send_input_paced"
            return InputResult(
                ok=True,
                action="text_input",
                focus_changed=focus_changed,
                detail={"length": len(txt), "method": method},
            )

        return InputResult(ok=False, action=ev_type, error=f"Unhandled event type: {ev_type}")

    def release_all(self) -> list[str]:
        return self.backend.release_all()
