"""Real Chrome CDP and Windows capture/UIA end-to-end verification tests."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

import uvicorn
import win32con
import win32gui
import websockets

from backend.capture import capture_single_frame
from backend.input_controller import MockInputBackend
from backend.server import create_app
from backend.window_manager import get_window_info, list_windows

CHROME_EXE = r"C:\Program Files\Google\Chrome\Application\chrome.exe"


def _cdp_call(ws_sync, msg_id: int, method: str, params: dict | None = None) -> dict:
    import asyncio

    async def _run():
        await ws_sync.send(json.dumps({"id": msg_id, "method": method, "params": params or {}}))
        while True:
            raw = await ws_sync.recv()
            data = json.loads(raw)
            if data.get("id") == msg_id:
                return data

    return asyncio.get_event_loop().run_until_complete(_run())


def test_real_occluded_capture_wgc_and_printwindow():
    code = (
        "import ctypes, tkinter as tk\n"
        "ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))\n"
        "r = tk.Tk()\n"
        "r.title('MuseCaptureProbe')\n"
        "r.geometry('520x360+100+100')\n"
        "r.configure(bg='#1d4ed8')\n"
        "tk.Label(r, text='LIVE CAPTURE', fg='white', bg='#1d4ed8', font=('Segoe UI', 18)).pack(pady=80)\n"
        "r.after(12000, r.destroy)\n"
        "r.mainloop()\n"
    )
    proc = subprocess.Popen([sys.executable, "-c", code])
    hwnd = 0
    for _ in range(40):
        time.sleep(0.1)
        for w in list_windows():
            if w.title == "MuseCaptureProbe":
                hwnd = w.hwnd
                break
        if hwnd:
            break
    assert hwnd > 0

    try:
        # Push probe window behind all windows to simulate occlusion by Chrome
        win32gui.SetWindowPos(
            hwnd,
            win32con.HWND_BOTTOM,
            0,
            0,
            0,
            0,
            win32con.SWP_NOMOVE | win32con.SWP_NOSIZE | win32con.SWP_NOACTIVATE,
        )
        time.sleep(0.2)
        info = get_window_info(hwnd)
        assert info is not None

        wgc_frame = capture_single_frame("window", hwnd=hwnd, preferred_backend="wgc")
        assert wgc_frame is not None
        assert wgc_frame.backend == "wgc"
        assert (wgc_frame.source_width, wgc_frame.source_height) == (
            info.extended_rect.width,
            info.extended_rect.height,
        )
        assert len(wgc_frame.jpeg_bytes) > 1500

        pw_frame = capture_single_frame("window", hwnd=hwnd, preferred_backend="printwindow")
        assert pw_frame is not None
        assert pw_frame.backend == "printwindow"
        assert (pw_frame.source_width, pw_frame.source_height) == (
            info.window_rect.width,
            info.window_rect.height,
        )
        assert len(pw_frame.jpeg_bytes) > 1500
    finally:
        proc.terminate()


def test_real_chrome_cdp_diagnostics_and_live_bridge():
    if not os.path.exists(CHROME_EXE):
        return

    mock_backend = MockInputBackend()
    port = 18765
    app = create_app(host="127.0.0.1", port=port, input_backend=mock_backend)
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    srv_thread = threading.Thread(target=server.run, daemon=True)
    srv_thread.start()

    # Wait until server responds
    for _ in range(40):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=0.5) as resp:
                if resp.status == 200:
                    break
        except Exception:
            time.sleep(0.1)

    probe_proc = subprocess.Popen(
        [
            sys.executable,
            "-c",
            (
                "import ctypes, tkinter as tk\n"
                "ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))\n"
                "r = tk.Tk(); r.title('MuseChromeE2ETarget'); r.geometry('480x320+90+90')\n"
                "tk.Button(r, text='Hello').pack(pady=40); r.after(15000, r.destroy); r.mainloop()\n"
            ),
        ]
    )
    target_hwnd = 0
    for _ in range(40):
        time.sleep(0.1)
        for w in list_windows():
            if w.title == "MuseChromeE2ETarget":
                target_hwnd = w.hwnd
                break
        if target_hwnd:
            break
    assert target_hwnd > 0

    user_data_dir = tempfile.mkdtemp(prefix="muse_chrome_test_")
    cdp_port = 19222
    chrome_proc = subprocess.Popen(
        [
            CHROME_EXE,
            "--headless=new",
            f"--remote-debugging-port={cdp_port}",
            f"--user-data-dir={user_data_dir}",
            "--no-first-run",
            "--no-default-browser-check",
            "--window-size=1280,820",
            f"http://127.0.0.1:{port}/diagnostics.html",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    try:
        ws_url = None
        for _ in range(50):
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{cdp_port}/json", timeout=0.5) as r:
                    targets = json.loads(r.read().decode("utf-8"))
                    for t in targets:
                        if t.get("type") == "page" and "diagnostics.html" in t.get("url", ""):
                            ws_url = t["webSocketDebuggerUrl"]
                            break
                if ws_url:
                    break
            except Exception:
                time.sleep(0.1)
        assert ws_url is not None

        import asyncio

        async def _verify_chrome():
            async with websockets.connect(ws_url, max_size=8 * 1024 * 1024) as cdp:
                mid = 1

                async def call(method, params=None):
                    nonlocal mid
                    cid = mid
                    mid += 1
                    await cdp.send(json.dumps({"id": cid, "method": method, "params": params or {}}))
                    while True:
                        res = json.loads(await cdp.recv())
                        if res.get("id") == cid:
                            return res.get("result", {})

                await call("Page.enable")
                await call("Runtime.enable")
                for _ in range(40):
                    ready = await call(
                        "Runtime.evaluate",
                        {"expression": "Boolean(document.getElementById('dom-test-btn'))", "returnByValue": True},
                    )
                    if ready.get("result", {}).get("value") is True:
                        break
                    await asyncio.sleep(0.1)

                # 1. Test DOM button click via CDP mouse events (browser-level trusted input)
                btn_box = await call(
                    "Runtime.evaluate",
                    {
                        "expression": "(() => { const r = document.getElementById('dom-test-btn').getBoundingClientRect(); return {x: r.left + r.width/2, y: r.top + r.height/2}; })()",
                        "returnByValue": True,
                    },
                )
                bx, by = btn_box["result"]["value"]["x"], btn_box["result"]["value"]["y"]
                await call("Input.dispatchMouseEvent", {"type": "mousePressed", "x": bx, "y": by, "button": "left", "clickCount": 1})
                await call("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": bx, "y": by, "button": "left", "clickCount": 1})

                # 2. Test text input typing
                inp_box = await call(
                    "Runtime.evaluate",
                    {
                        "expression": "(() => { const r = document.getElementById('diag-text-input').getBoundingClientRect(); return {x: r.left + 20, y: r.top + r.height/2}; })()",
                        "returnByValue": True,
                    },
                )
                ix, iy = inp_box["result"]["value"]["x"], inp_box["result"]["value"]["y"]
                await call("Input.dispatchMouseEvent", {"type": "mousePressed", "x": ix, "y": iy, "button": "left", "clickCount": 1})
                await call("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": ix, "y": iy, "button": "left", "clickCount": 1})
                await call("Input.insertText", {"text": "MuseDiag"})

                # 3. Test scrollable region via wheel
                scr_box = await call(
                    "Runtime.evaluate",
                    {
                        "expression": "(() => { const r = document.getElementById('diag-scroll-box').getBoundingClientRect(); return {x: r.left + 40, y: r.top + 40}; })()",
                        "returnByValue": True,
                    },
                )
                sx, sy = scr_box["result"]["value"]["x"], scr_box["result"]["value"]["y"]
                await call("Input.dispatchMouseEvent", {"type": "mouseWheel", "x": sx, "y": sy, "deltaX": 0, "deltaY": 240})
                await asyncio.sleep(0.15)

                # 4. Test pure <canvas> coordinate click on '+1 Counter' button (canvas coords x=94, y=51)
                can_box = await call(
                    "Runtime.evaluate",
                    {
                        "expression": "(() => { const c = document.getElementById('diag-canvas'); c.scrollIntoView({block: 'center'}); const r = c.getBoundingClientRect(); return {x: r.left + (94 / c.width) * r.width, y: r.top + (51 / c.height) * r.height}; })()",
                        "returnByValue": True,
                    },
                )
                cx, cy = can_box["result"]["value"]["x"], can_box["result"]["value"]["y"]
                await call("Input.dispatchMouseEvent", {"type": "mousePressed", "x": cx, "y": cy, "button": "left", "clickCount": 1})
                await call("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": cx, "y": cy, "button": "left", "clickCount": 1})

                # 5. Test canvas keyboard focus
                await call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "a", "text": "a"})
                await call("Input.dispatchKeyEvent", {"type": "keyUp", "key": "a"})

                # 6. Test simulated calculator canvas (click '7', '+', '5', '=')
                for px, py in [(47, 115), (233, 277), (109, 169), (171, 277)]:
                    pt = await call(
                        "Runtime.evaluate",
                        {
                            "expression": f"(() => {{ const c = document.getElementById('sim-app-canvas'); c.scrollIntoView({{block: 'center'}}); const r = c.getBoundingClientRect(); return {{x: r.left + ({px} / c.width) * r.width, y: r.top + ({py} / c.height) * r.height}}; }})()",
                            "returnByValue": True,
                        },
                    )
                    ptv = pt["result"]["value"]
                    await call("Input.dispatchMouseEvent", {"type": "mousePressed", "x": ptv["x"], "y": ptv["y"], "button": "left", "clickCount": 1})
                    await call("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": ptv["x"], "y": ptv["y"], "button": "left", "clickCount": 1})

                await asyncio.sleep(0.25)
                rep = await call(
                    "Runtime.evaluate",
                    {"expression": "window.__MUSE_DIAGNOSTICS__.getReport()", "returnByValue": True},
                )
                report = rep["result"]["value"]
                for k in ("domClick", "textInput", "domScroll", "canvasPointer", "canvasKeyboard", "simApp"):
                    assert report["probes"][k]["passed"] is True, f"Probe {k} failed: {report['probes']}"
                assert "trusted-browser-input" in report["observedMethods"]

                # Navigate Chrome to main Live Bridge page — it must auto-start whole-screen capture!
                await call("Page.navigate", {"url": f"http://127.0.0.1:{port}/"})
                bval = None
                for _ in range(50):
                    await asyncio.sleep(0.12)
                    bridge_meta = await call(
                        "Runtime.evaluate",
                        {
                            "expression": "window.__MUSE_BRIDGE__ ? {capturing: window.__MUSE_BRIDGE__.state.capturing, meta: window.__MUSE_BRIDGE__.state.latestMeta, dw: window.__MUSE_BRIDGE__.state.drawRect.dw} : null",
                            "returnByValue": True,
                        },
                    )
                    val = bridge_meta.get("result", {}).get("value")
                    if val and val["capturing"] and val["meta"] and val["dw"] > 0:
                        bval = val
                        break
                assert bval is not None
                assert bval["capturing"] is True
                assert bval["meta"] is not None
                assert bval["dw"] > 0

                # Enable Safe Control explicitly via 1-click preset + confirmation modal
                await call(
                    "Runtime.evaluate",
                    {
                        "expression": """(() => {
                            document.getElementById('preset-safe-btn').click();
                            document.getElementById('approval-confirm-btn').click();
                        })()""",
                    },
                )
                await asyncio.sleep(0.25)

                # Click center of mirror canvas via Chrome CDP input
                can_center = await call(
                    "Runtime.evaluate",
                    {
                        "expression": "(() => { const r = document.getElementById('mirror-canvas').getBoundingClientRect(); return {x: r.left + r.width/2, y: r.top + r.height/2}; })()",
                        "returnByValue": True,
                    },
                )
                cc = can_center["result"]["value"]
                await call("Input.dispatchMouseEvent", {"type": "mousePressed", "x": cc["x"], "y": cc["y"], "button": "left", "clickCount": 1})
                await call("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": cc["x"], "y": cc["y"], "button": "left", "clickCount": 1})
                await asyncio.sleep(0.25)

                # Test Agent Command Mode live in Chrome:
                # Switch to Full Control -> verify Agent Command panel visible
                await call(
                    "Runtime.evaluate",
                    {
                        "expression": """(() => {
                            document.getElementById('preset-full-btn').click();
                            document.getElementById('approval-confirm-btn').click();
                        })()""",
                    },
                )
                await asyncio.sleep(0.25)
                panel_vis = await call(
                    "Runtime.evaluate",
                    {
                        "expression": "({hidden: document.getElementById('agent-cmd-panel').hidden, text: document.getElementById('agent-mode-pill').textContent})",
                        "returnByValue": True,
                    },
                )
                assert panel_vis["result"]["value"]["hidden"] is False

                # Run multi-line JSON batch sequentially in Chrome
                batch_cmds = (
                    '{"action":"click","x":0.5,"y":0.5}\n'
                    '{"action":"type","text":"helloAgent"}\n'
                    '{"action":"key","key":"Enter"}'
                )
                await call(
                    "Runtime.evaluate",
                    {
                        "expression": f"""(() => {{
                            document.getElementById('agent-cmd-input').value = {json.dumps(batch_cmds)};
                            document.getElementById('agent-run-btn').click();
                        }})()""",
                    },
                )
                out_text = ""
                for _ in range(40):
                    await asyncio.sleep(0.1)
                    st_eval = await call(
                        "Runtime.evaluate",
                        {
                            "expression": "({status: document.getElementById('agent-cmd-status').textContent, out: document.getElementById('agent-cmd-output').textContent})",
                            "returnByValue": True,
                        },
                    )
                    val = st_eval["result"]["value"]
                    if "Completed 3/3" in val["status"]:
                        out_text = val["out"]
                        break
                assert "[1/3]" in out_text and "[2/3]" in out_text and "[3/3]" in out_text

                # Verify stop-on-error batch stops at invalid line 2 and does NOT execute line 3
                err_batch = (
                    '{"action":"type","text":"beforeErr"}\n'
                    '{broken_json\n'
                    '{"action":"type","text":"shouldNeverRun"}'
                )
                await call(
                    "Runtime.evaluate",
                    {
                        "expression": f"""(() => {{
                            document.getElementById('agent-cmd-input').value = {json.dumps(err_batch)};
                            document.getElementById('agent-run-btn').click();
                        }})()""",
                    },
                )
                err_out = ""
                for _ in range(40):
                    await asyncio.sleep(0.1)
                    st_eval2 = await call(
                        "Runtime.evaluate",
                        {
                            "expression": "({status: document.getElementById('agent-cmd-status').textContent, out: document.getElementById('agent-cmd-output').textContent})",
                            "returnByValue": True,
                        },
                    )
                    val2 = st_eval2["result"]["value"]
                    if "Stopped on error at line 2" in val2["status"]:
                        err_out = val2["out"]
                        break
                assert "[2/3]" in err_out and "[3/3]" not in err_out

                # Emergency Stop hides panel and disables commands
                await call("Runtime.evaluate", {"expression": "document.getElementById('emergency-stop-btn').click()"})
                await asyncio.sleep(0.2)
                panel_after = await call(
                    "Runtime.evaluate",
                    {"expression": "document.getElementById('agent-cmd-panel').hidden", "returnByValue": True},
                )
                assert panel_after["result"]["value"] is True

        asyncio.run(_verify_chrome())
        assert any(ev["action"] == "mouse_down" for ev in mock_backend.events)
        assert any(ev["action"] == "mouse_up" for ev in mock_backend.events)
        assert any(ev["action"] == "text" and ev["text"] == "helloAgent" for ev in mock_backend.events)
        assert not any(ev["action"] == "text" and ev["text"] == "shouldNeverRun" for ev in mock_backend.events)
    finally:
        chrome_proc.terminate()
        probe_proc.terminate()
        server.should_exit = True
        srv_thread.join(timeout=2.0)
