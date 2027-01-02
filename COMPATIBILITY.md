# Compatibility Report (Muse, Capture, Recursion, and Focus)

This document strictly separates **empirically verified behavior on this Windows 11 laptop** from **tests pending live interaction with the Muse Chrome extension**.

---

## 1. Muse Chrome Extension Compatibility Status
> **Status: Diagnostic harness built & verified with Chrome CDP; live Muse extension behavior NOT YET TESTED.**

Because the Muse Chrome extension runs inside the user's interactive Chrome profile and was not executed inside this automated coding session, **no compatibility claims are fabricated for Muse itself**.

### What HAS been verified with `frontend/diagnostics.html` via real Chrome DevTools Protocol (CDP):
- Browser-level pointer events (`Input.dispatchMouseEvent`) and key events (`Input.dispatchKeyEvent` / `Input.insertText`) pass all 6 diagnostic probes (`domClick`, `textInput`, `domScroll`, `canvasPointer`, `canvasKeyboard`, `simApp`) and record `isTrusted = true`.
- Standard DOM buttons, `<input>`, scrollable containers, pure `<canvas>` coordinate targets, and the toggleable **ARIA Overlay** all respond accurately and log `isTrusted` status in real time.

### How to determine Muse's exact interaction mechanism (Phase 1 & Phase 5):
1. Open `frontend/diagnostics.html` (via `file://` or `http://127.0.0.1:8765/diagnostics.html`) in Chrome with Muse enabled.
2. Ask Muse to:
   - Click `Click Me (DOM Button)`
   - Type `"Hello Muse"` into the text field
   - Scroll the scrollable list to Item #25
   - Click `+1 Counter` inside the `<canvas>`
   - Enter `12 + 7 =` on the simulated canvas calculator
3. Inspect the **Observed Muse Interaction Signals** panel and **Interaction-Event Log**:
   - **If `Canvas Pointer / Coords` passes (`isTrusted=true` or `false`)**: Muse supports visual/coordinate interaction on `<canvas>`. Use the standard `<canvas>` mirror in `index.html`.
   - **If only `DOM Button` / `Text Input` pass and `<canvas>` fails**: Muse relies on DOM/accessibility trees rather than visual canvas coordinates. Toggle **`UIA Overlay: ON`** in `index.html` to project Windows UI Automation (`IUIAutomation`) controls as real `<button aria-label="...">` DOM elements over the mirrored window, and use the **Send Text** bar for text entry.

---

## 2. Screen Recursion Analysis (Single-Monitor Laptop)
When Chrome and the captured target live on the same laptop display, capturing the entire screen while Chrome displays that capture creates an infinite hall-of-mirrors loop.

| Approach | Prevents Recursion on Single Monitor? | Captures Occluded Windows? | Requires Admin / Drivers? | Recommendation |
| :--- | :--- | :--- | :--- | :--- |
| **Whole Desktop + Z-Order Bridge Mask (`mask_bridge_windows`)** | **Yes** (masks visible pixels of Chrome bridge window while preserving foreground apps above it) | Captures full screen outside Chrome | No | **Active Whole-Screen Default** |
| **`SetWindowDisplayAffinity(WDA_EXCLUDEFROMCAPTURE)` on Chrome** | N/A across processes | Fails cross-process (`ERROR_ACCESS_DENIED = 5` verified empirically) | Only works on windows owned by the calling process | Not usable from Python onto Chrome |
| **Individual Window via WGC (`windows-capture`)** | **Yes** | **Yes** (verified behind `HWND_BOTTOM`) | No | Best for single-app occluded capture |
| **Individual Window via `PrintWindow` (`PW_RENDERFULLCONTENT`)** | **Yes** | **Yes** (verified behind `HWND_BOTTOM`) | No | Secondary fallback for legacy windows |
| **Secondary Physical Monitor** | **Yes** (Chrome on Display 1, target on Display 2) | N/A | No | Best for multi-window or full-desktop workflows |

**Simplest reliable single-monitor architecture**: Capture an **individual application window** using **Windows Graphics Capture (`wgc`)**. Chrome can sit in front of or beside the target window without creating screen recursion.

---

## 3. Background Capture & Foreground Focus Behavior (Phase 4 Findings)
Measured empirically on Windows 11 (`Build 26300`, `120 DPI / 125% scaling`):

1. **Background Capture**:
   - **WGC (`windows-capture`)** and **`PrintWindow(PW_RENDERFULLCONTENT)`** both capture non-minimized windows even when completely occluded (`HWND_BOTTOM`).
   - **Minimized windows (`IsIconic == True`)**: WGC stops delivering new frames (`0 frames` within 1.5s) because Windows pauses DWM surface composition. Keep target windows restored (placed behind or beside Chrome), not minimized.
2. **Focus & Input Injection (`SendInput` vs UI Automation)**:
   - Standard Win32 mouse/keyboard input (`SetCursorPos` + `SendInput`) **cannot** interact with a window hidden behind Chrome without bringing it to the foreground (otherwise clicks hit Chrome).
   - Calling `win32gui.SetForegroundWindow()` directly from a background Python server process failed (`ret=0`) under Windows foreground lock rules even with `AttachThreadInput`.
   - Calling official **Windows UI Automation `IUIAutomationElement.SetFocus()`** succeeded reliably (`GetForegroundWindow() == hwnd`), bringing the target window to foreground — which **necessarily removes foreground focus from Chrome**.
   - **UI Automation `InvokePattern` (tested on Windows Calculator)**: Clicking buttons `7`, `+`, `5`, `=` via `IUIAutomationInvokePattern.Invoke()` succeeded (`{'ok': True}`) **without** relying on mouse coordinates or window un-occlusion, though not every app exposes `InvokePattern` or `ValuePattern` on all controls (e.g., custom-drawn canvases or Tkinter widgets expose unnamed boxes without `InvokePattern`).
   - **Notepad (Windows 11)**: UIA exposes `Document` (`Text editor`, `['value']`), `ScrollBar`, `Button` (`Line up`, `Page down`, `Line down`), and `TabItem` controls.

---

## 4. Phase 5 Muse End-to-End Task Checklist (For Live User Verification)
Use the live bridge (`http://127.0.0.1:8765/`) with Muse enabled to record actual outcomes on:
- [ ] Enter a mathematical expression in Windows Calculator (test both direct canvas clicks and `UIA Overlay: ON`)
- [ ] Type a sample sentence in Notepad (test both canvas typing and the `Send Text` bar)
- [ ] Scroll through a sample document (`wheel` over canvas)
- [ ] Navigate application menus
- [ ] Record whether Muse succeeds directly or requires side-by-side window placement (`Chrome` + `Target` non-overlapping)
