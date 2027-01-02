"""Windows monitor and application window discovery with DPI awareness."""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
from dataclasses import asdict, dataclass
from typing import Any

import psutil
import win32con
import win32gui
import win32process

DWMWA_EXTENDED_FRAME_BOUNDS = 9
DWMWA_CLOAKED = 14
TOKEN_QUERY = 0x0008
TOKEN_ELEVATION = 20
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

_DPI_INITIALIZED = False


def enable_dpi_awareness() -> bool:
    """Enable per-monitor v2 DPI awareness so all coordinates use physical pixels."""
    global _DPI_INITIALIZED
    if _DPI_INITIALIZED:
        return True

    user32 = ctypes.windll.user32
    try:
        user32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        user32.SetProcessDpiAwarenessContext.restype = wt.BOOL
        if user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
            _DPI_INITIALIZED = True
            return True
    except Exception:
        pass

    try:
        shcore = ctypes.windll.shcore
        # PROCESS_PER_MONITOR_DPI_AWARE = 2
        if shcore.SetProcessDpiAwareness(2) in (0, -2147024891):
            _DPI_INITIALIZED = True
            return True
    except Exception:
        pass

    try:
        user32.SetProcessDPIAware()
        _DPI_INITIALIZED = True
        return True
    except Exception:
        return False


enable_dpi_awareness()


@dataclass(frozen=True)
class Rect:
    left: int
    top: int
    right: int
    bottom: int

    @property
    def width(self) -> int:
        return max(0, self.right - self.left)

    @property
    def height(self) -> int:
        return max(0, self.bottom - self.top)

    def to_dict(self) -> dict[str, int]:
        return {
            "left": self.left,
            "top": self.top,
            "right": self.right,
            "bottom": self.bottom,
            "width": self.width,
            "height": self.height,
        }


@dataclass(frozen=True)
class MonitorInfo:
    index: int
    device_name: str
    rect: Rect
    work_rect: Rect
    dpi: int
    dpi_scale: float
    is_primary: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "device_name": self.device_name,
            "rect": self.rect.to_dict(),
            "work_rect": self.work_rect.to_dict(),
            "dpi": self.dpi,
            "dpi_scale": self.dpi_scale,
            "is_primary": self.is_primary,
        }


@dataclass(frozen=True)
class WindowInfo:
    hwnd: int
    title: str
    process_name: str
    pid: int
    class_name: str
    window_rect: Rect
    extended_rect: Rect
    client_rect: Rect
    dpi: int
    dpi_scale: float
    is_minimized: bool
    is_foreground: bool
    is_elevated: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "hwnd": self.hwnd,
            "title": self.title,
            "process_name": self.process_name,
            "pid": self.pid,
            "class_name": self.class_name,
            "window_rect": self.window_rect.to_dict(),
            "extended_rect": self.extended_rect.to_dict(),
            "client_rect": self.client_rect.to_dict(),
            "dpi": self.dpi,
            "dpi_scale": self.dpi_scale,
            "is_minimized": self.is_minimized,
            "is_foreground": self.is_foreground,
            "is_elevated": self.is_elevated,
        }


def is_process_elevated(pid: int) -> bool:
    """Return True if the target PID runs elevated (UIPI blocks standard SendInput to it)."""
    if not pid:
        return False
    kernel32 = ctypes.windll.kernel32
    advapi32 = ctypes.windll.advapi32
    h_proc = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h_proc:
        # Access denied when inspecting an elevated or protected process from standard user
        return True
    h_token = wt.HANDLE()
    try:
        if not advapi32.OpenProcessToken(h_proc, TOKEN_QUERY, ctypes.byref(h_token)):
            return False
        elevation = ctypes.c_ulong(0)
        ret_len = ctypes.c_ulong(0)
        ok = advapi32.GetTokenInformation(
            h_token,
            TOKEN_ELEVATION,
            ctypes.byref(elevation),
            ctypes.sizeof(elevation),
            ctypes.byref(ret_len),
        )
        return bool(ok and elevation.value)
    finally:
        if h_token:
            kernel32.CloseHandle(h_token)
        kernel32.CloseHandle(h_proc)


def _is_window_cloaked(hwnd: int) -> bool:
    cloaked = ctypes.c_int(0)
    hr = ctypes.windll.dwmapi.DwmGetWindowAttribute(
        hwnd,
        DWMWA_CLOAKED,
        ctypes.byref(cloaked),
        ctypes.sizeof(cloaked),
    )
    return hr == 0 and cloaked.value != 0


def get_extended_frame_bounds(hwnd: int) -> Rect:
    rect = wt.RECT()
    hr = ctypes.windll.dwmapi.DwmGetWindowAttribute(
        hwnd,
        DWMWA_EXTENDED_FRAME_BOUNDS,
        ctypes.byref(rect),
        ctypes.sizeof(rect),
    )
    if hr == 0 and (rect.right > rect.left) and (rect.bottom > rect.top):
        return Rect(rect.left, rect.top, rect.right, rect.bottom)
    l, t, r, b = win32gui.GetWindowRect(hwnd)
    return Rect(l, t, r, b)


def get_window_dpi(hwnd: int) -> int:
    try:
        dpi = ctypes.windll.user32.GetDpiForWindow(hwnd)
        if dpi > 0:
            return int(dpi)
    except Exception:
        pass
    return 96


def is_window_valid(hwnd: int) -> bool:
    return bool(hwnd and win32gui.IsWindow(hwnd))


def get_foreground_hwnd() -> int:
    return int(win32gui.GetForegroundWindow() or 0)


def is_point_on_bridge_window(x: int, y: int) -> bool:
    """Return True if screen coordinates (x, y) hit the Chrome window showing Muse Desktop Bridge."""
    try:
        pt = wt.POINT(int(x), int(y))
        hwnd = ctypes.windll.user32.WindowFromPoint(pt)
        if not hwnd:
            return False
        root = ctypes.windll.user32.GetAncestor(hwnd, 2)  # GA_ROOT = 2
        target = root or hwnd
        title = win32gui.GetWindowText(target) or ""
        return "Muse Desktop Bridge" in title
    except Exception:
        return False


def get_bridge_window_occlusion_info() -> list[tuple[Rect, list[Rect]]]:
    """
    Return [(bridge_rect, occluding_rects_above_it)] for every visible, non-minimized
    top-level window hosting Muse Desktop Bridge so desktop capture can mask only
    the visible pixels of the mirror window without hiding foreground apps on top of it.
    """
    results: list[tuple[Rect, list[Rect]]] = []
    ignored_classes = {"Progman", "WorkerW", "Shell_TrayWnd", "Windows.UI.Core.CoreWindow"}

    def _enum_cb(hwnd: int, _extra: Any) -> bool:
        if not win32gui.IsWindowVisible(hwnd) or win32gui.IsIconic(hwnd):
            return True
        if _is_window_cloaked(hwnd):
            return True
        title = (win32gui.GetWindowText(hwnd) or "").strip()
        if "Muse Desktop Bridge" not in title:
            return True

        bridge_rect = get_extended_frame_bounds(hwnd)
        if bridge_rect.width < 40 or bridge_rect.height < 40:
            return True

        above_rects: list[Rect] = []
        cur = win32gui.GetWindow(hwnd, win32con.GW_HWNDPREV)
        guard = 0
        while cur and guard < 128:
            guard += 1
            if (
                win32gui.IsWindowVisible(cur)
                and not win32gui.IsIconic(cur)
                and not _is_window_cloaked(cur)
            ):
                cls = win32gui.GetClassName(cur) or ""
                ex_style = win32gui.GetWindowLong(cur, win32con.GWL_EXSTYLE)
                # Ignore transparent tool overlays and shell desktop layers
                if cls not in ignored_classes and not (ex_style & win32con.WS_EX_TRANSPARENT):
                    title_above = (win32gui.GetWindowText(cur) or "").strip()
                    if title_above:
                        ar = get_extended_frame_bounds(cur)
                        if ar.width > 0 and ar.height > 0:
                            above_rects.append(ar)
            cur = win32gui.GetWindow(cur, win32con.GW_HWNDPREV)

        results.append((bridge_rect, above_rects))
        return True

    win32gui.EnumWindows(_enum_cb, None)
    return results


def get_windows_behind_bridge() -> list[WindowInfo]:
    """
    Return visible, non-minimized, non-bridge application windows ordered bottom-to-top
    so they can be composited inside the masked Chrome bridge area.
    """
    enable_dpi_awareness()
    ignored_classes = {"Progman", "WorkerW", "Shell_TrayWnd", "Windows.UI.Core.CoreWindow"}
    ordered_top_to_bottom: list[WindowInfo] = []

    def _enum_cb(hwnd: int, _extra: Any) -> bool:
        if not win32gui.IsWindowVisible(hwnd) or win32gui.IsIconic(hwnd):
            return True
        if _is_window_cloaked(hwnd):
            return True
        ex_style = win32gui.GetWindowLong(hwnd, win32con.GWL_EXSTYLE)
        if ex_style & (win32con.WS_EX_TOOLWINDOW | win32con.WS_EX_TRANSPARENT):
            return True
        cls = win32gui.GetClassName(hwnd) or ""
        if cls in ignored_classes:
            return True
        title = (win32gui.GetWindowText(hwnd) or "").strip()
        if not title or "Muse Desktop Bridge" in title:
            return True
        info = get_window_info(hwnd)
        if info and info.extended_rect.width >= 40 and info.extended_rect.height >= 40:
            ordered_top_to_bottom.append(info)
        return True

    win32gui.EnumWindows(_enum_cb, None)
    # Reverse to draw bottom-most windows first and topmost behind-Chrome windows last
    ordered_top_to_bottom.reverse()
    return ordered_top_to_bottom


def find_non_bridge_window_at(x: int, y: int) -> Optional[WindowInfo]:
    """Find the topmost visible non-bridge window containing physical pixel (x, y)."""
    enable_dpi_awareness()
    ignored_classes = {"Progman", "WorkerW", "Shell_TrayWnd", "Windows.UI.Core.CoreWindow"}
    found: Optional[WindowInfo] = None

    def _enum_cb(hwnd: int, _extra: Any) -> bool:
        nonlocal found
        if found is not None:
            return True
        if not win32gui.IsWindowVisible(hwnd) or win32gui.IsIconic(hwnd):
            return True
        if _is_window_cloaked(hwnd):
            return True
        ex_style = win32gui.GetWindowLong(hwnd, win32con.GWL_EXSTYLE)
        if ex_style & (win32con.WS_EX_TOOLWINDOW | win32con.WS_EX_TRANSPARENT):
            return True
        cls = win32gui.GetClassName(hwnd) or ""
        if cls in ignored_classes:
            return True
        title = (win32gui.GetWindowText(hwnd) or "").strip()
        if not title or "Muse Desktop Bridge" in title:
            return True
        rect = get_extended_frame_bounds(hwnd)
        if rect.left <= x < rect.right and rect.top <= y < rect.bottom:
            found = get_window_info(hwnd)
        return True

    win32gui.EnumWindows(_enum_cb, None)
    return found


def dock_bridge_window_half_screen(side: str = "right") -> dict[str, Any]:
    """Restore & dock the Chrome bridge window to half the work area so desktop apps are visible side-by-side."""
    enable_dpi_awareness()
    target_hwnd = 0

    def _find_cb(hwnd: int, _extra: Any) -> bool:
        nonlocal target_hwnd
        if target_hwnd:
            return True
        if win32gui.IsWindowVisible(hwnd):
            title = win32gui.GetWindowText(hwnd) or ""
            if "Muse Desktop Bridge" in title:
                target_hwnd = int(hwnd)
        return True

    win32gui.EnumWindows(_find_cb, None)
    if not target_hwnd:
        return {"ok": False, "error": "Muse Desktop Bridge browser window not found"}

    monitors = list_monitors()
    primary = next((m for m in monitors if m.is_primary), monitors[0] if monitors else None)
    if primary is None:
        return {"ok": False, "error": "No monitor found"}

    wr = primary.work_rect
    half_w = max(480, int(wr.width * 0.46))
    x = wr.right - half_w if side == "right" else wr.left
    win32gui.ShowWindow(target_hwnd, win32con.SW_RESTORE)
    win32gui.SetWindowPos(
        target_hwnd,
        win32con.HWND_TOP,
        x,
        wr.top,
        half_w,
        wr.height,
        win32con.SWP_SHOWWINDOW,
    )
    return {
        "ok": True,
        "hwnd": target_hwnd,
        "rect": {"left": x, "top": wr.top, "width": half_w, "height": wr.height},
    }


def get_window_info(hwnd: int) -> WindowInfo | None:
    if not is_window_valid(hwnd):
        return None
    try:
        title = win32gui.GetWindowText(hwnd) or ""
        class_name = win32gui.GetClassName(hwnd) or ""
        _, pid = win32process.GetWindowThreadProcessId(hwnd)
        try:
            proc_name = psutil.Process(pid).name()
        except Exception:
            proc_name = f"pid:{pid}"

        wl, wt_, wr, wb = win32gui.GetWindowRect(hwnd)
        window_rect = Rect(wl, wt_, wr, wb)
        extended_rect = get_extended_frame_bounds(hwnd)

        try:
            cl, ct, cr, cb = win32gui.GetClientRect(hwnd)
            cx, cy = win32gui.ClientToScreen(hwnd, (0, 0))
            client_rect = Rect(cx, cy, cx + (cr - cl), cy + (cb - ct))
        except Exception:
            client_rect = extended_rect

        dpi = get_window_dpi(hwnd)
        is_min = bool(win32gui.IsIconic(hwnd))
        fg = get_foreground_hwnd() == hwnd
        elevated = is_process_elevated(pid)

        return WindowInfo(
            hwnd=int(hwnd),
            title=title,
            process_name=proc_name,
            pid=int(pid),
            class_name=class_name,
            window_rect=window_rect,
            extended_rect=extended_rect,
            client_rect=client_rect,
            dpi=dpi,
            dpi_scale=round(dpi / 96.0, 3),
            is_minimized=is_min,
            is_foreground=fg,
            is_elevated=elevated,
        )
    except Exception:
        return None


def list_monitors() -> list[MonitorInfo]:
    """List physical display monitors ordered with primary first or OS enumeration order."""
    enable_dpi_awareness()
    monitors: list[MonitorInfo] = []

    class MONITORINFOEXW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wt.DWORD),
            ("rcMonitor", wt.RECT),
            ("rcWork", wt.RECT),
            ("dwFlags", wt.DWORD),
            ("szDevice", wt.WCHAR * 32),
        ]

    MonitorEnumProc = ctypes.WINFUNCTYPE(
        wt.BOOL, wt.HMONITOR, wt.HDC, ctypes.POINTER(wt.RECT), wt.LPARAM
    )
    user32 = ctypes.windll.user32
    shcore = ctypes.windll.shcore

    def _callback(hmon, _hdc, _lprect, _lparam):
        info = MONITORINFOEXW()
        info.cbSize = ctypes.sizeof(MONITORINFOEXW)
        if user32.GetMonitorInfoW(hmon, ctypes.byref(info)):
            dpi_x = ctypes.c_uint(96)
            dpi_y = ctypes.c_uint(96)
            try:
                # MDT_EFFECTIVE_DPI = 0
                shcore.GetDpiForMonitor(hmon, 0, ctypes.byref(dpi_x), ctypes.byref(dpi_y))
            except Exception:
                pass
            rc = info.rcMonitor
            wk = info.rcWork
            idx = len(monitors) + 1
            monitors.append(
                MonitorInfo(
                    index=idx,
                    device_name=info.szDevice,
                    rect=Rect(rc.left, rc.top, rc.right, rc.bottom),
                    work_rect=Rect(wk.left, wk.top, wk.right, wk.bottom),
                    dpi=int(dpi_x.value or 96),
                    dpi_scale=round(float(dpi_x.value or 96) / 96.0, 3),
                    is_primary=bool(info.dwFlags & 1),
                )
            )
        return True

    cb = MonitorEnumProc(_callback)
    user32.EnumDisplayMonitors(None, None, cb, 0)
    return monitors


def get_virtual_desktop_rect() -> Rect:
    """Return the bounding rectangle across all monitors in physical pixels."""
    enable_dpi_awareness()
    user32 = ctypes.windll.user32
    left = user32.GetSystemMetrics(76)   # SM_XVIRTUALSCREEN
    top = user32.GetSystemMetrics(77)    # SM_YVIRTUALSCREEN
    width = user32.GetSystemMetrics(78)  # SM_CXVIRTUALSCREEN
    height = user32.GetSystemMetrics(79) # SM_CYVIRTUALSCREEN
    return Rect(left, top, left + width, top + height)


def list_windows(exclude_bridge_ui: bool = True) -> list[WindowInfo]:
    """List capturable visible top-level application windows."""
    enable_dpi_awareness()
    results: list[WindowInfo] = []
    ignored_classes = {"Progman", "WorkerW", "Shell_TrayWnd", "Windows.UI.Core.CoreWindow"}

    def _enum_cb(hwnd: int, _extra: Any) -> bool:
        if not win32gui.IsWindowVisible(hwnd):
            return True
        ex_style = win32gui.GetWindowLong(hwnd, win32con.GWL_EXSTYLE)
        if ex_style & win32con.WS_EX_TOOLWINDOW:
            return True
        if _is_window_cloaked(hwnd):
            return True
        title = (win32gui.GetWindowText(hwnd) or "").strip()
        if not title:
            return True
        cls = win32gui.GetClassName(hwnd) or ""
        if cls in ignored_classes:
            return True
        if exclude_bridge_ui and "Muse Desktop Bridge" in title:
            return True

        info = get_window_info(hwnd)
        if info is None:
            return True
        if not info.is_minimized and (info.extended_rect.width < 40 or info.extended_rect.height < 40):
            return True
        results.append(info)
        return True

    win32gui.EnumWindows(_enum_cb, None)
    results.sort(key=lambda w: (not w.is_foreground, w.is_minimized, w.title.lower()))
    return results


def activate_window(hwnd: int, restore_if_minimized: bool = False) -> bool:
    """Bring a window to foreground safely without bypassing OS privilege boundaries."""
    if not is_window_valid(hwnd):
        return False
    if win32gui.IsIconic(hwnd):
        if not restore_if_minimized:
            return False
        win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
    try:
        win32gui.SetForegroundWindow(hwnd)
        if get_foreground_hwnd() == hwnd:
            return True
    except Exception:
        pass

    # Fallback 1: official UI Automation SetFocus() for non-elevated windows
    try:
        from .uia_bridge import focus_window_uia

        if focus_window_uia(hwnd):
            return True
    except Exception:
        pass

    # Fallback 2: AttachThreadInput within non-elevated desktop session
    user32 = ctypes.windll.user32
    fg = get_foreground_hwnd()
    cur_tid = ctypes.windll.kernel32.GetCurrentThreadId()
    fg_tid = user32.GetWindowThreadProcessId(fg, None) if fg else 0
    attached = False
    try:
        if fg_tid and fg_tid != cur_tid:
            attached = bool(user32.AttachThreadInput(cur_tid, fg_tid, True))
        win32gui.BringWindowToTop(hwnd)
        win32gui.SetForegroundWindow(hwnd)
        return get_foreground_hwnd() == hwnd
    except Exception:
        return False
    finally:
        if attached and fg_tid:
            user32.AttachThreadInput(cur_tid, fg_tid, False)
