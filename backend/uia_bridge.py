"""Windows UI Automation bridge for accessibility tree inspection and optional DOM overlay."""

from __future__ import annotations

import ctypes
from typing import Any, Optional

import comtypes
import comtypes.client

from .window_manager import Rect, get_extended_frame_bounds, is_window_valid

_UIA_MOD = None

CONTROL_TYPE_NAMES = {
    50000: "Button",
    50001: "Calendar",
    50002: "CheckBox",
    50003: "ComboBox",
    50004: "Edit",
    50005: "Hyperlink",
    50006: "Image",
    50007: "ListItem",
    50008: "List",
    50009: "Menu",
    50010: "MenuBar",
    50011: "MenuItem",
    50012: "ProgressBar",
    50013: "RadioButton",
    50014: "ScrollBar",
    50015: "Slider",
    50016: "Spinner",
    50017: "StatusBar",
    50018: "Tab",
    50019: "TabItem",
    50020: "Text",
    50021: "ToolBar",
    50022: "ToolTip",
    50023: "Tree",
    50024: "TreeItem",
    50025: "Custom",
    50026: "Group",
    50027: "Thumb",
    50028: "DataGrid",
    50029: "DataItem",
    50030: "Document",
    50031: "SplitButton",
    50032: "Window",
    50033: "Pane",
    50034: "Header",
    50035: "HeaderItem",
    50036: "Table",
    50037: "TitleBar",
    50038: "Separator",
}

INTERACTIVE_CONTROL_TYPES = {
    50000,  # Button
    50002,  # CheckBox
    50003,  # ComboBox
    50004,  # Edit
    50005,  # Hyperlink
    50007,  # ListItem
    50011,  # MenuItem
    50013,  # RadioButton
    50014,  # ScrollBar
    50015,  # Slider
    50019,  # TabItem
    50030,  # Document
    50031,  # SplitButton
}

UIA_InvokePatternId = 10000
UIA_ValuePatternId = 10002
UIA_TextPatternId = 10014
UIA_TogglePatternId = 10015


def _get_uia_module():
    global _UIA_MOD
    if _UIA_MOD is None:
        _UIA_MOD = comtypes.client.GetModule("UIAutomationCore.dll")
    return _UIA_MOD


def inspect_window_elements(
    hwnd: int,
    max_elements: int = 80,
    interactive_only: bool = True,
) -> dict[str, Any]:
    """Query UI Automation elements inside a target window and compute normalized coordinates."""
    if not is_window_valid(hwnd):
        return {"hwnd": hwnd, "elements": [], "error": "Invalid window handle"}

    bounds: Rect = get_extended_frame_bounds(hwnd)
    if bounds.width <= 0 or bounds.height <= 0:
        return {"hwnd": hwnd, "elements": [], "error": "Window has zero bounds"}

    comtypes.CoInitialize()
    try:
        uia_mod = _get_uia_module()
        uia = comtypes.client.CreateObject(uia_mod.CUIAutomation, interface=uia_mod.IUIAutomation)
        root = uia.ElementFromHandle(hwnd)
        cond = uia.CreateTrueCondition()
        arr = root.FindAll(uia_mod.TreeScope_Descendants, cond)

        elements: list[dict[str, Any]] = []
        total_seen = int(arr.Length)
        for i in range(total_seen):
            if len(elements) >= max_elements:
                break
            try:
                el = arr.GetElement(i)
                ctype = int(el.CurrentControlType)
                if interactive_only and ctype not in INTERACTIVE_CONTROL_TYPES:
                    continue
                if bool(el.CurrentIsOffscreen):
                    continue
                r = el.CurrentBoundingRectangle
                ew = int(r.right - r.left)
                eh = int(r.bottom - r.top)
                if ew < 4 or eh < 4:
                    continue

                # Clamp inside target window capture bounds
                cx0 = max(bounds.left, int(r.left))
                cy0 = max(bounds.top, int(r.top))
                cx1 = min(bounds.right, int(r.right))
                cy1 = min(bounds.bottom, int(r.bottom))
                if cx1 <= cx0 or cy1 <= cy0:
                    continue

                name = (el.CurrentName or "").strip()
                auto_id = (el.CurrentAutomationId or "").strip()
                patterns = []
                try:
                    if el.GetCurrentPattern(UIA_InvokePatternId):
                        patterns.append("invoke")
                except Exception:
                    pass
                try:
                    if el.GetCurrentPattern(UIA_ValuePatternId):
                        patterns.append("value")
                except Exception:
                    pass
                try:
                    if el.GetCurrentPattern(UIA_TogglePatternId):
                        patterns.append("toggle")
                except Exception:
                    pass

                elements.append(
                    {
                        "index": len(elements),
                        "name": name,
                        "automation_id": auto_id,
                        "control_type": CONTROL_TYPE_NAMES.get(ctype, str(ctype)),
                        "control_type_id": ctype,
                        "enabled": bool(el.CurrentIsEnabled),
                        "patterns": patterns,
                        "screen_rect": {
                            "left": int(r.left),
                            "top": int(r.top),
                            "right": int(r.right),
                            "bottom": int(r.bottom),
                        },
                        "norm_rect": {
                            "x": round((cx0 - bounds.left) / bounds.width, 5),
                            "y": round((cy0 - bounds.top) / bounds.height, 5),
                            "w": round((cx1 - cx0) / bounds.width, 5),
                            "h": round((cy1 - cy0) / bounds.height, 5),
                        },
                    }
                )
            except Exception:
                continue

        return {
            "hwnd": hwnd,
            "capture_bounds": bounds.to_dict(),
            "total_descendants": total_seen,
            "elements": elements,
            "error": None,
        }
    except Exception as exc:
        return {"hwnd": hwnd, "elements": [], "error": str(exc)}
    finally:
        comtypes.CoUninitialize()


def focus_window_uia(hwnd: int) -> bool:
    """Focus a top-level window using the official Windows UI Automation SetFocus API."""
    if not is_window_valid(hwnd):
        return False
    comtypes.CoInitialize()
    try:
        uia_mod = _get_uia_module()
        uia = comtypes.client.CreateObject(uia_mod.CUIAutomation, interface=uia_mod.IUIAutomation)
        el = uia.ElementFromHandle(hwnd)
        el.SetFocus()
        return ctypes.windll.user32.GetForegroundWindow() == hwnd
    except Exception:
        return False
    finally:
        comtypes.CoUninitialize()


def find_uia_element(
    hwnd: int,
    *,
    name: Optional[str] = None,
    automation_id: Optional[str] = None,
    control_type: Optional[str] = None,
    contains: bool = True,
) -> Optional[dict[str, Any]]:
    """Find the first matching interactive/visible UIA element inside hwnd."""
    res = inspect_window_elements(hwnd, max_elements=150, interactive_only=False)
    for el in res.get("elements", []):
        if automation_id and el["automation_id"] != automation_id:
            continue
        if control_type and el["control_type"].lower() != control_type.lower():
            continue
        if name:
            el_name = el["name"].lower()
            target_name = name.lower()
            if contains:
                if target_name not in el_name:
                    continue
            elif el_name != target_name:
                continue
        return el
    return None


def wait_for_uia_element(
    hwnd: int,
    *,
    name: Optional[str] = None,
    automation_id: Optional[str] = None,
    control_type: Optional[str] = None,
    timeout_ms: int = 3000,
    poll_ms: int = 100,
) -> Optional[dict[str, Any]]:
    """Poll until a matching UIA element appears inside hwnd or timeout expires."""
    import time

    deadline = time.perf_counter() + max(0, timeout_ms) / 1000.0
    while True:
        found = find_uia_element(
            hwnd,
            name=name,
            automation_id=automation_id,
            control_type=control_type,
        )
        if found is not None:
            return found
        if time.perf_counter() >= deadline:
            return None
        time.sleep(max(0.02, poll_ms / 1000.0))


def _pick_primary_editable_element(uia_mod, root):
    """Find the primary visible, enabled Document (50030) or Edit (50004) descendant."""
    uia = comtypes.client.CreateObject(uia_mod.CUIAutomation, interface=uia_mod.IUIAutomation)
    arr = root.FindAll(uia_mod.TreeScope_Descendants, uia.CreateTrueCondition())
    best_doc = None
    best_doc_area = -1
    best_edit = None
    best_edit_area = -1

    for i in range(int(arr.Length)):
        try:
            el = arr.GetElement(i)
            ct = int(el.CurrentControlType)
            if ct not in (50030, 50004):
                continue
            if bool(el.CurrentIsOffscreen) or not bool(el.CurrentIsEnabled):
                continue
            r = el.CurrentBoundingRectangle
            area = max(0, int(r.right - r.left)) * max(0, int(r.bottom - r.top))
            if area < 16:
                continue
            if ct == 50030 and area > best_doc_area:
                best_doc = el
                best_doc_area = area
            elif ct == 50004 and area > best_edit_area:
                best_edit = el
                best_edit_area = area
        except Exception:
            continue

    return best_doc if best_doc is not None else best_edit


def _read_element_text(uia_mod, el) -> Optional[str]:
    """Extract text from a UIA element via ValuePattern or TextPattern."""
    try:
        pat = el.GetCurrentPattern(UIA_ValuePatternId)
        if pat:
            val_pat = pat.QueryInterface(uia_mod.IUIAutomationValuePattern)
            return str(val_pat.CurrentValue or "")
    except Exception:
        pass
    try:
        pat = el.GetCurrentPattern(UIA_TextPatternId)
        if pat:
            txt_pat = pat.QueryInterface(uia_mod.IUIAutomationTextPattern)
            doc_range = txt_pat.DocumentRange
            if doc_range:
                return str(doc_range.GetText(-1) or "")
    except Exception:
        pass
    return None


def focus_editable_uia(hwnd: int) -> bool:
    """Focus the primary Document/Edit control inside a window using UIA SetFocus."""
    if not is_window_valid(hwnd):
        return False
    comtypes.CoInitialize()
    try:
        uia_mod = _get_uia_module()
        uia = comtypes.client.CreateObject(uia_mod.CUIAutomation, interface=uia_mod.IUIAutomation)
        root = uia.ElementFromHandle(hwnd)
        target_el = _pick_primary_editable_element(uia_mod, root)
        if target_el is not None:
            target_el.SetFocus()
            return True
        root.SetFocus()
        return False
    except Exception:
        return False
    finally:
        comtypes.CoUninitialize()


def read_window_text_uia(hwnd: int) -> Optional[str]:
    """Read text from the focused or primary editable UIA control inside a target window."""
    if not is_window_valid(hwnd):
        return None
    target_pid = ctypes.c_ulong(0)
    ctypes.windll.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(target_pid))

    comtypes.CoInitialize()
    try:
        uia_mod = _get_uia_module()
        uia = comtypes.client.CreateObject(uia_mod.CUIAutomation, interface=uia_mod.IUIAutomation)

        try:
            focused = uia.GetFocusedElement()
        except Exception:
            focused = None

        if focused is not None:
            try:
                ct = int(focused.CurrentControlType)
                f_pid = int(focused.CurrentProcessId)
                if ct in (50030, 50004) and (target_pid.value == 0 or f_pid == target_pid.value):
                    txt = _read_element_text(uia_mod, focused)
                    if txt is not None:
                        return txt
            except Exception:
                pass

        root = uia.ElementFromHandle(hwnd)
        target_el = _pick_primary_editable_element(uia_mod, root)
        if target_el is None:
            return None
        return _read_element_text(uia_mod, target_el)
    except Exception:
        return None
    finally:
        comtypes.CoUninitialize()


def invoke_uia_element(
    hwnd: int,
    name: Optional[str] = None,
    automation_id: Optional[str] = None,
    control_type_id: Optional[int] = None,
    action: str = "invoke",
    value: Optional[str] = None,
) -> dict[str, Any]:
    """Invoke or set value on a UIA element (allows testing background non-focus-stealing control)."""
    if not is_window_valid(hwnd):
        return {"ok": False, "error": "Invalid window handle"}

    comtypes.CoInitialize()
    try:
        uia_mod = _get_uia_module()
        uia = comtypes.client.CreateObject(uia_mod.CUIAutomation, interface=uia_mod.IUIAutomation)
        root = uia.ElementFromHandle(hwnd)
        arr = root.FindAll(uia_mod.TreeScope_Descendants, uia.CreateTrueCondition())

        target_el = None
        for i in range(int(arr.Length)):
            el = arr.GetElement(i)
            el_name = (el.CurrentName or "").strip()
            el_aid = (el.CurrentAutomationId or "").strip()
            el_ct = int(el.CurrentControlType)
            if automation_id and el_aid != automation_id:
                continue
            if name and el_name != name:
                continue
            if control_type_id and el_ct != control_type_id:
                continue
            target_el = el
            break

        if target_el is None:
            return {"ok": False, "error": "Matching UIA element not found"}

        if action == "set_value" and value is not None:
            pat = target_el.GetCurrentPattern(UIA_ValuePatternId)
            if not pat:
                return {"ok": False, "error": "Element does not support ValuePattern"}
            val_pat = pat.QueryInterface(uia_mod.IUIAutomationValuePattern)
            val_pat.SetValue(value)
            return {"ok": True, "action": "set_value", "name": target_el.CurrentName}

        if action == "toggle":
            pat = target_el.GetCurrentPattern(UIA_TogglePatternId)
            if not pat:
                return {"ok": False, "error": "Element does not support TogglePattern"}
            tog_pat = pat.QueryInterface(uia_mod.IUIAutomationTogglePattern)
            tog_pat.Toggle()
            return {"ok": True, "action": "toggle", "name": target_el.CurrentName}

        pat = target_el.GetCurrentPattern(UIA_InvokePatternId)
        if not pat:
            return {"ok": False, "error": "Element does not support InvokePattern"}
        inv_pat = pat.QueryInterface(uia_mod.IUIAutomationInvokePattern)
        inv_pat.Invoke()
        return {"ok": True, "action": "invoke", "name": target_el.CurrentName}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
    finally:
        comtypes.CoUninitialize()
