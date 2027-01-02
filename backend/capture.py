"""Screen and window capture engine with WGC/PrintWindow/MSS, dirty-rect diffing, and adaptive FPS/quality."""

from __future__ import annotations

import ctypes
import threading
import time
from dataclasses import dataclass
from typing import Literal, Optional

import cv2
import mss
import numpy as np
import win32gui
import win32ui

from .window_manager import (
    Rect,
    enable_dpi_awareness,
    get_bridge_window_occlusion_info,
    get_extended_frame_bounds,
    get_window_info,
    get_windows_behind_bridge,
    is_window_valid,
    list_monitors,
)

try:
    import windows_capture
    HAS_WGC = True
except Exception:
    windows_capture = None
    HAS_WGC = False

PW_RENDERFULLCONTENT = 0x00000002

CaptureBackendName = Literal["auto", "wgc", "printwindow", "mss"]
TargetType = Literal["window", "desktop"]

_DILATE_KERNEL = np.ones((7, 7), np.uint8)


@dataclass
class EncodedPatch:
    x: int
    y: int
    w: int
    h: int
    jpeg_bytes: bytes


@dataclass
class EncodedFrame:
    seq: int
    timestamp: float
    patches: list[EncodedPatch]
    is_keyframe: bool
    width: int
    height: int
    source_width: int
    source_height: int
    capture_rect: Rect
    backend: str
    capture_ms: float
    diff_ms: float
    encode_ms: float
    changed_ratio: float
    quality_used: int
    bridge_masked: bool = False
    is_minimized: bool = False
    warning: str = ""

    @property
    def total_bytes(self) -> int:
        return sum(len(p.jpeg_bytes) for p in self.patches)

    @property
    def jpeg_bytes(self) -> bytes:
        """Convenience property returning payload bytes (full JPEG for keyframes, concatenated patches otherwise)."""
        if len(self.patches) == 1:
            return self.patches[0].jpeg_bytes
        return b"".join(p.jpeg_bytes for p in self.patches)


def make_diff_thumbnail(bgr: np.ndarray) -> np.ndarray:
    """Create a 1/4-resolution area-averaged BGR thumbnail for sub-2ms dirty-rect detection."""
    h, w = bgr.shape[:2]
    tw = max(16, w // 4)
    th = max(16, h // 4)
    return cv2.resize(bgr, (tw, th), interpolation=cv2.INTER_AREA)


def detect_dirty_rects(
    prev_thumb: Optional[np.ndarray],
    cur_bgr: np.ndarray,
    *,
    force_keyframe: bool = False,
    threshold: int = 6,
) -> tuple[list[tuple[int, int, int, int]], np.ndarray, float, bool]:
    """
    Compare current BGR frame against previous thumbnail and return:
    (dirty_rects_xywh, cur_thumb, changed_ratio, is_keyframe).
    """
    h, w = cur_bgr.shape[:2]
    cur_thumb = make_diff_thumbnail(cur_bgr)

    if force_keyframe or prev_thumb is None or prev_thumb.shape != cur_thumb.shape:
        return [(0, 0, w, h)], cur_thumb, 1.0, True

    diff = cv2.absdiff(cur_thumb, prev_thumb)
    b, g, r = cv2.split(diff)
    max_ch = cv2.max(cv2.max(b, g), r)
    _, mask = cv2.threshold(max_ch, threshold, 255, cv2.THRESH_BINARY)

    nonzero = cv2.countNonZero(mask)
    if nonzero == 0:
        return [], cur_thumb, 0.0, False

    total_cells = max(1, mask.shape[0] * mask.shape[1])
    changed_ratio = nonzero / float(total_cells)
    if changed_ratio > 0.45:
        return [(0, 0, w, h)], cur_thumb, changed_ratio, True

    dilated = cv2.dilate(mask, _DILATE_KERNEL, iterations=1)
    contours, _ = cv2.findContours(dilated, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)

    sx = w / float(cur_thumb.shape[1])
    sy = h / float(cur_thumb.shape[0])
    rects: list[tuple[int, int, int, int]] = []
    area_sum = 0
    for cnt in contours:
        tx, ty, tw, th = cv2.boundingRect(cnt)
        x0 = max(0, int(tx * sx) - 4)
        y0 = max(0, int(ty * sy) - 4)
        x1 = min(w, int(np.ceil((tx + tw) * sx)) + 8)
        y1 = min(h, int(np.ceil((ty + th) * sy)) + 8)
        rw = max(1, x1 - x0)
        rh = max(1, y1 - y0)
        rects.append((x0, y0, rw, rh))
        area_sum += rw * rh

    if len(rects) > 12 or area_sum > (w * h * 0.55):
        return [(0, 0, w, h)], cur_thumb, changed_ratio, True

    return rects, cur_thumb, changed_ratio, False


def mask_bridge_windows(
    bgr: np.ndarray,
    capture_rect: Rect,
    bridge_windows: list[tuple[Rect, list[Rect]]],
    behind_layer: Optional[np.ndarray] = None,
) -> tuple[np.ndarray, bool]:
    """
    Mask visible pixels of Muse Desktop Bridge window(s) out of whole-desktop frames
    to eliminate mirror-in-mirror recursion without obscuring foreground windows above them.
    If behind_layer is provided, composites real open apps behind Chrome into the masked area.
    """
    if not bridge_windows or capture_rect.width <= 0 or capture_rect.height <= 0:
        return bgr, False

    h, w = bgr.shape[:2]
    masked_any = False
    out = bgr if bgr.flags.writeable else bgr.copy()
    has_behind = behind_layer is not None and behind_layer.shape[:2] == (h, w)

    def _to_local(r: Rect) -> Optional[tuple[int, int, int, int]]:
        x0 = max(0, r.left - capture_rect.left)
        y0 = max(0, r.top - capture_rect.top)
        x1 = min(w, r.right - capture_rect.left)
        y1 = min(h, r.bottom - capture_rect.top)
        if x1 <= x0 or y1 <= y0:
            return None
        return (x0, y0, x1, y1)

    for bridge_rect, above_rects in bridge_windows:
        loc = _to_local(bridge_rect)
        if loc is None:
            continue
        bx0, by0, bx1, by1 = loc
        masked_any = True

        # Build mask only over the bridge rectangle region for minimal memory/CPU cost
        rw, rh = bx1 - bx0, by1 - by0
        region_mask = np.ones((rh, rw), dtype=bool)
        for ar in above_rects:
            aloc = _to_local(ar)
            if aloc is None:
                continue
            ax0 = max(bx0, aloc[0]) - bx0
            ay0 = max(by0, aloc[1]) - by0
            ax1 = min(bx1, aloc[2]) - bx0
            ay1 = min(by1, aloc[3]) - by0
            if ax1 > ax0 and ay1 > ay0:
                region_mask[ay0:ay1, ax0:ax1] = False

        roi = out[by0:by1, bx0:bx1]
        if has_behind:
            assert behind_layer is not None
            roi[region_mask] = behind_layer[by0:by1, bx0:bx1][region_mask]
        else:
            roi[region_mask] = (24, 18, 14)  # Deep slate BGR (#0e1218)

            # Draw subtle centered explanation only when no behind_layer was composited
            if rw > 520 and rh > 140 and bool(np.all(region_mask[max(0, rh // 2 - 30) : min(rh, rh // 2 + 30), max(0, rw // 2 - 220) : min(rw, rw // 2 + 220)])):
                cx = rw // 2
                cy = rh // 2
                cv2.putText(
                    roi,
                    "Bridge window hidden to prevent infinite mirror",
                    (max(16, cx - 220), cy - 8),
                    cv2.FONT_HERSHEY_SIMPLEX,
                    0.65,
                    (195, 205, 220),
                    1,
                    cv2.LINE_AA,
                )
                cv2.putText(
                    roi,
                    "Click 'Split Screen' or select an app above to view",
                    (max(16, cx - 230), cy + 24),
                    cv2.FONT_HERSHEY_SIMPLEX,
                    0.6,
                    (140, 175, 240),
                    1,
                    cv2.LINE_AA,
                )
            elif rw > 410 and rh > 60 and bool(np.all(region_mask[6:38, 10:395])):
                cv2.putText(
                    roi,
                    "Muse Desktop Bridge (Excluded from mirror)",
                    (16, 28),
                    cv2.FONT_HERSHEY_SIMPLEX,
                    0.55,
                    (180, 165, 145),
                    1,
                    cv2.LINE_AA,
                )

    return out, masked_any


class CaptureSession:
    """Thread-safe latest-frame-wins capture & dirty-rect adaptive JPEG encoder."""

    def __init__(
        self,
        target_type: TargetType,
        hwnd: Optional[int] = None,
        monitor_index: int = 1,
        fps: int = 30,
        quality: int = 80,
        max_width: int = 1920,
        preferred_backend: CaptureBackendName = "auto",
        capture_cursor: bool = False,
        adaptive: bool = True,
    ) -> None:
        enable_dpi_awareness()
        self.target_type: TargetType = target_type
        self.hwnd = hwnd
        self.monitor_index = monitor_index
        self.fps = max(1, min(60, int(fps)))
        self.quality = max(20, min(98, int(quality)))
        self.max_width = max(320, min(3840, int(max_width)))
        self.preferred_backend: CaptureBackendName = preferred_backend
        self.capture_cursor = capture_cursor
        self.adaptive = adaptive

        self._lock = threading.Lock()
        self._frame_cond = threading.Condition(self._lock)
        self._latest_full_bgr: Optional[np.ndarray] = None
        self._latest_full_rect: Optional[Rect] = None
        self._prev_thumb: Optional[np.ndarray] = None
        self._encoded_seq: int = 0
        self._latest_encoded: Optional[EncodedFrame] = None
        self._latest_backend: str = "none"

        self._stop_event = threading.Event()
        self._restart_wgc_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._wgc_ctrl = None
        self._status_warning: str = ""
        self._closed_unexpectedly = False
        self.mask_self_window: bool = True
        self._bridge_masked: bool = False
        self._last_motion_t: float = time.perf_counter()
        self._behind_layer: Optional[np.ndarray] = None
        self._last_behind_refresh_t: float = 0.0

    def wake_up(self) -> None:
        """Reset idle throttling immediately when user interacts or moves cursor."""
        self._last_motion_t = time.perf_counter()
        self._last_behind_refresh_t = 0.0

    def _get_behind_layer(self, capture_rect: Rect, width: int, height: int) -> Optional[np.ndarray]:
        """Compose non-bridge windows behind Chrome at ~2 Hz so apps remain visible when Chrome is large."""
        now = time.perf_counter()
        if (
            self._behind_layer is not None
            and self._behind_layer.shape[:2] == (height, width)
            and (now - self._last_behind_refresh_t) < 0.45
        ):
            return self._behind_layer

        self._last_behind_refresh_t = now
        layer = np.full((height, width, 3), (24, 18, 14), dtype=np.uint8)
        windows = get_windows_behind_bridge()
        any_drawn = False
        for winfo in windows[:6]:
            bgr_w, win_rect = self._grab_printwindow(winfo.hwnd)
            if bgr_w is None or bgr_w.size == 0:
                continue
            ext = winfo.extended_rect
            # Crop invisible drop-shadow frame from PrintWindow bitmap to match extended_rect
            cx0 = max(0, ext.left - win_rect.left)
            cy0 = max(0, ext.top - win_rect.top)
            cx1 = min(bgr_w.shape[1], cx0 + ext.width)
            cy1 = min(bgr_w.shape[0], cy0 + ext.height)
            if cx1 <= cx0 or cy1 <= cy0:
                continue
            cropped = bgr_w[cy0:cy1, cx0:cx1]

            dx0 = ext.left - capture_rect.left
            dy0 = ext.top - capture_rect.top
            dx1 = dx0 + cropped.shape[1]
            dy1 = dy0 + cropped.shape[0]

            sx0 = max(0, -dx0)
            sy0 = max(0, -dy0)
            tx0 = max(0, dx0)
            ty0 = max(0, dy0)
            tx1 = min(width, dx1)
            ty1 = min(height, dy1)
            cw = tx1 - tx0
            ch = ty1 - ty0
            if cw <= 0 or ch <= 0:
                continue
            layer[ty0:ty1, tx0:tx1] = cropped[sy0 : sy0 + ch, sx0 : sx0 + cw]
            any_drawn = True

        self._behind_layer = layer if any_drawn else None
        return self._behind_layer

    def update_settings(
        self,
        fps: Optional[int] = None,
        quality: Optional[int] = None,
        max_width: Optional[int] = None,
    ) -> None:
        restart_wgc = False
        with self._lock:
            if fps is not None:
                new_fps = max(1, min(60, int(fps)))
                if new_fps != self.fps:
                    self.fps = new_fps
                    restart_wgc = self._latest_backend == "wgc"
            if quality is not None:
                self.quality = max(20, min(98, int(quality)))
            if max_width is not None:
                self.max_width = max(320, min(3840, int(max_width)))
        if restart_wgc and self._thread and self._thread.is_alive():
            self._restart_wgc_event.set()
            ctrl = self._wgc_ctrl
            if ctrl is not None:
                try:
                    if not ctrl.is_finished():
                        ctrl.stop()
                except Exception:
                    pass
            with self._frame_cond:
                self._frame_cond.notify_all()

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._closed_unexpectedly = False
        self._prev_thumb = None
        self._thread = threading.Thread(target=self._run_loop, name="MuseCaptureThread", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        ctrl = self._wgc_ctrl
        if ctrl is not None:
            try:
                if not ctrl.is_finished():
                    ctrl.stop()
            except Exception:
                pass
        with self._frame_cond:
            self._frame_cond.notify_all()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        self._wgc_ctrl = None

    def get_latest_encoded(self, last_seen_seq: int = 0, timeout: float = 0.5) -> Optional[EncodedFrame]:
        """Return latest encoded frame if newer than last_seen_seq."""
        deadline = time.perf_counter() + timeout
        with self._frame_cond:
            while (
                not self._stop_event.is_set()
                and (self._latest_encoded is None or self._latest_encoded.seq <= last_seen_seq)
            ):
                remaining = deadline - time.perf_counter()
                if remaining <= 0:
                    return self._latest_encoded if (self._latest_encoded and self._latest_encoded.seq > last_seen_seq) else None
                self._frame_cond.wait(timeout=remaining)
            return self._latest_encoded

    def get_keyframe_snapshot(self) -> Optional[EncodedFrame]:
        """Encode the latest full frame as a self-contained keyframe for newly joined or resyncing clients."""
        with self._lock:
            bgr = None if self._latest_full_bgr is None else self._latest_full_bgr.copy()
            rect = self._latest_full_rect
            seq = self._encoded_seq
            backend = self._latest_backend
            warning = self._status_warning
            q = self.quality
        if bgr is None or rect is None:
            return None

        src_h, src_w = bgr.shape[:2]
        out_img = bgr
        if src_w > self.max_width:
            scale = self.max_width / float(src_w)
            out_img = cv2.resize(bgr, (self.max_width, max(1, int(round(src_h * scale)))), interpolation=cv2.INTER_AREA)
        out_h, out_w = out_img.shape[:2]
        t0 = time.perf_counter()
        ok, buf = cv2.imencode(".jpg", out_img, [int(cv2.IMWRITE_JPEG_QUALITY), q])
        if not ok:
            return None
        enc_ms = (time.perf_counter() - t0) * 1000.0
        return EncodedFrame(
            seq=max(1, seq),
            timestamp=time.time(),
            patches=[EncodedPatch(0, 0, src_w, src_h, buf.tobytes())],
            is_keyframe=True,
            width=out_w,
            height=out_h,
            source_width=src_w,
            source_height=src_h,
            capture_rect=rect,
            backend=backend,
            capture_ms=0.0,
            diff_ms=0.0,
            encode_ms=round(enc_ms, 2),
            changed_ratio=1.0,
            quality_used=q,
            warning=warning,
        )

    def get_current_thumbnail(self):
        with self._lock:
            return None if self._prev_thumb is None else self._prev_thumb.copy()

    def get_status(self) -> dict:
        with self._lock:
            enc = self._latest_encoded
            closed = self._closed_unexpectedly
            warning = self._status_warning
        if self.target_type == "window" and self.hwnd and not is_window_valid(self.hwnd):
            closed = True
            warning = warning or "Target window closed."
        return {
            "running": bool(self._thread and self._thread.is_alive() and not self._stop_event.is_set() and not closed),
            "closed": closed,
            "backend": self._latest_backend,
            "warning": warning,
            "seq": enc.seq if enc else 0,
            "fps_target": self.fps,
            "quality": self.quality,
        }

    def _choose_backend(self) -> str:
        if self.preferred_backend != "auto":
            if self.preferred_backend == "wgc" and not HAS_WGC:
                return "printwindow" if self.target_type == "window" else "mss"
            return self.preferred_backend
        if self.target_type == "window":
            return "wgc" if HAS_WGC else "printwindow"
        return "wgc" if HAS_WGC and self.monitor_index > 0 else "mss"

    def _run_loop(self) -> None:
        backend = self._choose_backend()
        if backend == "wgc":
            while not self._stop_event.is_set():
                self._restart_wgc_event.clear()
                started = self._run_wgc_with_encoder()
                if self._stop_event.is_set() or self._closed_unexpectedly:
                    return
                if self._restart_wgc_event.is_set():
                    continue
                if self.target_type == "window" and self.hwnd and not is_window_valid(self.hwnd):
                    self._closed_unexpectedly = True
                    with self._lock:
                        self._status_warning = "Target window closed."
                    return
                fallback = "printwindow" if self.target_type == "window" else "mss"
                with self._lock:
                    self._status_warning = (
                        f"WGC stream interrupted; automatically recovered using {fallback}."
                        if started
                        else f"WGC unavailable for target; fell back to {fallback}."
                    )
                backend = fallback
                break

        self._run_polling_backend(backend)
        if (
            backend == "printwindow"
            and self.target_type == "window"
            and not self._stop_event.is_set()
            and not self._closed_unexpectedly
            and self.hwnd
            and is_window_valid(self.hwnd)
        ):
            with self._lock:
                self._status_warning = "PrintWindow stopped; automatically recovering with MSS."
            self._run_polling_backend("mss")

    def _select_adaptive_quality(self, changed_ratio: float, is_keyframe: bool) -> int:
        if not self.adaptive:
            return self.quality
        if not is_keyframe and changed_ratio < 0.08:
            # Small UI/text edits: crisp text at minimal byte cost
            return min(92, max(self.quality, 88))
        if changed_ratio > 0.35:
            # Heavy scroll or full transition: keep encode/decode fast
            return max(58, self.quality - 16)
        return self.quality

    def _encode_and_publish(
        self,
        bgr: np.ndarray,
        capture_rect: Rect,
        backend_name: str,
        capture_ms: float,
        *,
        force_keyframe: bool = False,
        is_minimized: bool = False,
        warning: str = "",
        bridge_windows_override: Optional[list[tuple[Rect, list[Rect]]]] = None,
    ) -> bool:
        """Mask mirror window if capturing whole desktop, detect changed rects, and publish."""
        if self.target_type == "desktop" and self.mask_self_window:
            bw = (
                bridge_windows_override
                if bridge_windows_override is not None
                else get_bridge_window_occlusion_info()
            )
            behind = (
                self._get_behind_layer(capture_rect, bgr.shape[1], bgr.shape[0])
                if bw and bridge_windows_override is None
                else None
            )
            bgr, masked = mask_bridge_windows(bgr, capture_rect, bw, behind_layer=behind)
            self._bridge_masked = masked
        else:
            self._bridge_masked = False

        src_h, src_w = bgr.shape[:2]
        t_diff = time.perf_counter()
        rects, cur_thumb, changed_ratio, is_keyframe = detect_dirty_rects(
            self._prev_thumb,
            bgr,
            force_keyframe=force_keyframe,
        )
        diff_ms = (time.perf_counter() - t_diff) * 1000.0

        if not rects:
            with self._lock:
                self._latest_full_bgr = bgr
                self._latest_full_rect = capture_rect
                self._status_warning = warning
            return False

        quality_used = self._select_adaptive_quality(changed_ratio, is_keyframe)
        t_enc = time.perf_counter()
        patches: list[EncodedPatch] = []
        out_w, out_h = src_w, src_h

        if is_keyframe:
            out_img = bgr
            # On heavy-motion keyframes under adaptive mode, optionally downscale 75% to cut decode time 44%
            target_scale = 1.0
            if self.adaptive and changed_ratio > 0.55 and self._encoded_seq > 0 and src_w >= 1280:
                target_scale = 0.75
            if src_w > self.max_width:
                target_scale = min(target_scale, self.max_width / float(src_w))
            if target_scale < 0.99:
                out_w = max(320, int(round(src_w * target_scale)))
                out_h = max(180, int(round(src_h * target_scale)))
                out_img = cv2.resize(bgr, (out_w, out_h), interpolation=cv2.INTER_AREA)
            ok, buf = cv2.imencode(".jpg", out_img, [int(cv2.IMWRITE_JPEG_QUALITY), quality_used])
            if not ok:
                return False
            patches.append(EncodedPatch(0, 0, src_w, src_h, buf.tobytes()))
        else:
            for (x, y, rw, rh) in rects:
                crop = bgr[y : y + rh, x : x + rw]
                ok, buf = cv2.imencode(".jpg", crop, [int(cv2.IMWRITE_JPEG_QUALITY), quality_used])
                if ok:
                    patches.append(EncodedPatch(x, y, rw, rh, buf.tobytes()))
            if not patches:
                return False

        encode_ms = (time.perf_counter() - t_enc) * 1000.0
        self._prev_thumb = cur_thumb

        with self._frame_cond:
            self._encoded_seq += 1
            self._latest_backend = backend_name
            self._latest_full_bgr = bgr
            self._latest_full_rect = capture_rect
            self._status_warning = warning
            self._latest_encoded = EncodedFrame(
                seq=self._encoded_seq,
                timestamp=time.time(),
                patches=patches,
                is_keyframe=is_keyframe,
                width=out_w,
                height=out_h,
                source_width=src_w,
                source_height=src_h,
                capture_rect=capture_rect,
                backend=backend_name,
                capture_ms=round(capture_ms, 2),
                diff_ms=round(diff_ms, 2),
                encode_ms=round(encode_ms, 2),
                changed_ratio=round(changed_ratio, 4),
                quality_used=quality_used,
                bridge_masked=self._bridge_masked,
                is_minimized=is_minimized,
                warning=warning,
            )
            self._frame_cond.notify_all()
        return True

    def _run_wgc_with_encoder(self) -> bool:
        """Use Windows Graphics Capture API for GPU-composited capture with dirty-rect diffing."""
        if not HAS_WGC:
            return False

        raw_cond = threading.Condition()
        latest_raw: dict = {"frame": None, "seq": 0, "cap_ms": 0.0}
        first_frame_ev = threading.Event()
        closed_ev = threading.Event()

        interval_ms = max(1, int(1000 / self.fps))
        kwargs = {
            "cursor_capture": self.capture_cursor,
            "draw_border": False,
            "minimum_update_interval": interval_ms,
        }
        if self.target_type == "window":
            if not self.hwnd or not is_window_valid(self.hwnd):
                return False
            kwargs["window_hwnd"] = int(self.hwnd)
        else:
            kwargs["monitor_index"] = max(1, int(self.monitor_index))

        try:
            cap = windows_capture.WindowsCapture(**kwargs)
        except Exception as exc:
            with self._lock:
                self._status_warning = f"WGC init failed: {exc}"
            return False

        @cap.event
        def on_frame_arrived(frame, ctrl):
            if self._stop_event.is_set() or self._restart_wgc_event.is_set():
                ctrl.stop()
                return
            # Adaptive idle cooling: if no real desktop change occurred for >1.5s,
            # skip heavy BGRA->BGR GPU readbacks down to ~5 Hz until motion or input resumes.
            now = time.perf_counter()
            if self.adaptive and (now - self._last_motion_t) > 1.5:
                if (now - latest_raw.get("last_cb_t", 0.0)) < 0.20:
                    return
            latest_raw["last_cb_t"] = now
            t0 = now
            try:
                bgr = np.array(frame.convert_to_bgr().frame_buffer, copy=True)
                cap_ms = (time.perf_counter() - t0) * 1000.0
                with raw_cond:
                    latest_raw["frame"] = bgr
                    latest_raw["seq"] += 1
                    latest_raw["cap_ms"] = cap_ms
                    raw_cond.notify_all()
                first_frame_ev.set()
            except Exception:
                pass

        @cap.event
        def on_closed():
            closed_ev.set()
            with raw_cond:
                raw_cond.notify_all()
            first_frame_ev.set()

        try:
            ctrl = cap.start_free_threaded()
            self._wgc_ctrl = ctrl
        except Exception as exc:
            with self._lock:
                self._status_warning = f"WGC start failed: {exc}"
            return False

        first_frame_ev.wait(timeout=1.2)
        if closed_ev.is_set() and latest_raw["frame"] is None:
            return False

        last_encoded_raw_seq = 0
        last_publish_t = 0.0
        monitors = list_monitors() if self.target_type == "desktop" else []

        while not self._stop_event.is_set() and not self._restart_wgc_event.is_set():
            if closed_ev.is_set():
                if self._restart_wgc_event.is_set():
                    break
                if self.target_type == "window" and self.hwnd and not is_window_valid(self.hwnd):
                    self._closed_unexpectedly = True
                    with self._lock:
                        self._status_warning = "Target window was closed."
                    break
                break

            is_min = bool(self.target_type == "window" and self.hwnd and win32gui.IsIconic(self.hwnd))
            if is_min:
                with self._lock:
                    self._status_warning = "Target window is minimized; Windows pauses DWM updates until restored."
                time.sleep(0.15)
                continue

            frame_data = None
            cap_ms = 0.0
            cur_seq = 0
            with raw_cond:
                if latest_raw["seq"] == last_encoded_raw_seq:
                    raw_cond.wait(timeout=0.5)
                if latest_raw["frame"] is not None and latest_raw["seq"] != last_encoded_raw_seq:
                    frame_data = latest_raw["frame"]
                    cap_ms = latest_raw.get("cap_ms", 0.0)
                    cur_seq = latest_raw["seq"]

            if frame_data is not None:
                last_encoded_raw_seq = cur_seq
                if self.target_type == "window" and self.hwnd:
                    rect = get_extended_frame_bounds(self.hwnd)
                else:
                    idx = max(0, min(len(monitors) - 1, self.monitor_index - 1))
                    rect = monitors[idx].rect if monitors else Rect(0, 0, frame_data.shape[1], frame_data.shape[0])
                published = self._encode_and_publish(frame_data, rect, "wgc", cap_ms)
                if published:
                    last_publish_t = time.perf_counter()
                    if self._latest_encoded and self._latest_encoded.changed_ratio >= 0.005:
                        self._last_motion_t = last_publish_t
            elif latest_raw["frame"] is not None and (time.perf_counter() - last_publish_t) > 1.0:
                # Idle static screen: publish a lightweight 1 Hz keepalive keyframe only on initial/long idle
                with raw_cond:
                    static_bgr = latest_raw["frame"]
                if static_bgr is not None and self._encoded_seq == 0:
                    rect = (
                        get_extended_frame_bounds(self.hwnd)
                        if (self.target_type == "window" and self.hwnd)
                        else Rect(0, 0, static_bgr.shape[1], static_bgr.shape[0])
                    )
                    self._encode_and_publish(static_bgr, rect, "wgc", 0.0, force_keyframe=True)
                    last_publish_t = time.perf_counter()

        try:
            if not ctrl.is_finished():
                ctrl.stop()
            ctrl.wait()
        except Exception:
            pass
        return True

    def _run_polling_backend(self, backend: str) -> None:
        sct = mss.mss() if backend == "mss" else None
        last_publish_t = 0.0
        try:
            while not self._stop_event.is_set():
                loop_start = time.perf_counter()
                if self.target_type == "window":
                    if not self.hwnd or not is_window_valid(self.hwnd):
                        self._closed_unexpectedly = True
                        with self._lock:
                            self._status_warning = "Target window is no longer valid."
                        break
                    if win32gui.IsIconic(self.hwnd):
                        with self._lock:
                            self._status_warning = "Target window is minimized; restore it to resume capture."
                        time.sleep(0.15)
                        continue

                t0 = time.perf_counter()
                warning = ""
                if backend == "printwindow" and self.target_type == "window" and self.hwnd:
                    bgr, rect = self._grab_printwindow(self.hwnd)
                else:
                    bgr, rect, warning = self._grab_mss(sct)

                cap_ms = (time.perf_counter() - t0) * 1000.0
                published = False
                if bgr is not None and bgr.size > 0:
                    published = self._encode_and_publish(bgr, rect, backend, cap_ms, warning=warning)
                    if published:
                        last_publish_t = time.perf_counter()

                # Adaptive polling sleep: idle static screens poll slower (~4 Hz) to save CPU
                if published or (time.perf_counter() - last_publish_t) < 0.6 or not self.adaptive:
                    target_period = 1.0 / self.fps
                else:
                    target_period = 0.25
                elapsed = time.perf_counter() - loop_start
                sleep_s = target_period - elapsed
                if sleep_s > 0.001:
                    time.sleep(sleep_s)
        finally:
            if sct is not None:
                try:
                    sct.close()
                except Exception:
                    pass

    @staticmethod
    def _grab_printwindow(hwnd: int) -> tuple[Optional[np.ndarray], Rect]:
        l, t, r, b = win32gui.GetWindowRect(hwnd)
        w, h = max(0, r - l), max(0, b - t)
        rect = Rect(l, t, r, b)
        if w <= 0 or h <= 0:
            return None, rect

        hdc = ctypes.windll.user32.GetWindowDC(hwnd)
        if not hdc:
            return None, rect
        mfc_dc = None
        save_dc = None
        bmp = None
        try:
            mfc_dc = win32ui.CreateDCFromHandle(hdc)
            save_dc = mfc_dc.CreateCompatibleDC()
            bmp = win32ui.CreateBitmap()
            bmp.CreateCompatibleBitmap(mfc_dc, w, h)
            save_dc.SelectObject(bmp)
            ok = ctypes.windll.user32.PrintWindow(hwnd, save_dc.GetSafeHdc(), PW_RENDERFULLCONTENT)
            if not ok:
                return None, rect
            raw = bmp.GetBitmapBits(True)
            arr = np.frombuffer(raw, dtype=np.uint8).reshape((h, w, 4))
            bgr = arr[:, :, :3].copy()
            return bgr, rect
        except Exception:
            return None, rect
        finally:
            if bmp is not None:
                try:
                    win32gui.DeleteObject(bmp.GetHandle())
                except Exception:
                    pass
            if save_dc is not None:
                try:
                    save_dc.DeleteDC()
                except Exception:
                    pass
            if mfc_dc is not None:
                try:
                    mfc_dc.DeleteDC()
                except Exception:
                    pass
            ctypes.windll.user32.ReleaseDC(hwnd, hdc)

    def _grab_mss(self, sct: Optional[mss.mss]) -> tuple[Optional[np.ndarray], Rect, str]:
        if sct is None:
            return None, Rect(0, 0, 0, 0), "MSS unavailable"
        if self.target_type == "window" and self.hwnd:
            info = get_window_info(self.hwnd)
            if info is None:
                return None, Rect(0, 0, 0, 0), "Window unavailable"
            rect = info.extended_rect
            if rect.width <= 0 or rect.height <= 0:
                return None, rect, "Window has zero size"
            mon = {"left": rect.left, "top": rect.top, "width": rect.width, "height": rect.height}
            shot = np.array(sct.grab(mon), dtype=np.uint8)
            return shot[:, :, :3], rect, "MSS captures frontmost pixels; keep target unoccluded."
        else:
            idx = max(0, min(len(sct.monitors) - 1, self.monitor_index))
            mon = sct.monitors[idx]
            rect = Rect(mon["left"], mon["top"], mon["left"] + mon["width"], mon["top"] + mon["height"])
            shot = np.array(sct.grab(mon), dtype=np.uint8)
            warning = "Full desktop capture active."
            return shot[:, :, :3], rect, warning


def capture_single_frame(
    target_type: TargetType,
    hwnd: Optional[int] = None,
    monitor_index: int = 1,
    quality: int = 85,
    preferred_backend: CaptureBackendName = "auto",
) -> Optional[EncodedFrame]:
    """Capture a single frame synchronously (used for diagnostics and snapshot tests)."""
    sess = CaptureSession(
        target_type=target_type,
        hwnd=hwnd,
        monitor_index=monitor_index,
        fps=15,
        quality=quality,
        preferred_backend=preferred_backend,
    )
    sess.start()
    try:
        return sess.get_latest_encoded(last_seen_seq=0, timeout=2.5)
    finally:
        sess.stop()
