"""Unit tests for dirty-rectangle diffing, incremental encoding, and adaptive quality."""

from __future__ import annotations

import numpy as np

from backend.capture import CaptureSession, detect_dirty_rects, make_diff_thumbnail, mask_bridge_windows
from backend.window_manager import Rect


def test_dirty_rect_static_typing_and_full_change():
    rng = np.random.default_rng(42)
    base = rng.integers(0, 255, size=(720, 1280, 3), dtype=np.uint8)
    thumb = make_diff_thumbnail(base)

    # 1. Identical frame -> zero dirty rects
    rects_static, _, ratio_static, kf_static = detect_dirty_rects(thumb, base.copy())
    assert rects_static == []
    assert ratio_static == 0.0
    assert kf_static is False

    # 2. Localized small typing edit -> single dirty box (< 5% area)
    edited = base.copy()
    edited[300:324, 400:480] = 255
    rects_edit, _, ratio_edit, kf_edit = detect_dirty_rects(thumb, edited)
    assert kf_edit is False
    assert len(rects_edit) == 1
    x, y, w, h = rects_edit[0]
    assert x <= 400 and y <= 300 and x + w >= 480 and y + h >= 324
    assert (w * h) < (1280 * 720 * 0.05)
    assert 0.0 < ratio_edit < 0.05

    # 3. Massive change -> promoted to keyframe
    scrolled = np.roll(base, 180, axis=0)
    rects_full, _, ratio_full, kf_full = detect_dirty_rects(thumb, scrolled)
    assert kf_full is True
    assert rects_full == [(0, 0, 1280, 720)]
    assert ratio_full > 0.45


def test_capture_session_publishes_keyframe_then_dirty_patch_and_skips_static():
    sess = CaptureSession(target_type="desktop", monitor_index=1, fps=30, quality=80, adaptive=True)
    rect = Rect(0, 0, 1280, 720)
    base = np.full((720, 1280, 3), 24, dtype=np.uint8)

    # First frame must be a full keyframe
    pub1 = sess._encode_and_publish(base, rect, "mock", 1.0)
    assert pub1 is True
    f1 = sess.get_latest_encoded(0, timeout=0.1)
    assert f1 is not None and f1.is_keyframe is True
    assert len(f1.patches) == 1

    # Static second frame must be skipped (0 bytes encoded)
    pub_static = sess._encode_and_publish(base.copy(), rect, "mock", 1.0)
    assert pub_static is False

    # Small localized edit produces small dirty patch with quality boosted for crisp text
    edited = base.copy()
    edited[120:160, 200:340] = 240
    pub2 = sess._encode_and_publish(edited, rect, "mock", 1.0)
    assert pub2 is True
    f2 = sess.get_latest_encoded(f1.seq, timeout=0.1)
    assert f2 is not None
    assert f2.is_keyframe is False
    assert f2.quality_used >= 88
    assert f2.total_bytes < f1.total_bytes

    # Snapshot helper provides full keyframe on demand
    snap = sess.get_keyframe_snapshot()
    assert snap is not None and snap.is_keyframe is True
    assert snap.patches[0].w == 1280 and snap.patches[0].h == 720


def test_mask_bridge_windows_stops_recursion_and_preserves_foreground_apps():
    capture_rect = Rect(0, 0, 1280, 720)
    # Bright desktop image
    frame = np.full((720, 1280, 3), 210, dtype=np.uint8)
    # Foreground app (e.g. Notepad) sits on top of part of Chrome bridge window
    bridge_rect = Rect(100, 80, 900, 620)
    fg_app_rect = Rect(300, 150, 650, 450)
    # Paint fg_app_rect distinct green so we verify it is NOT overwritten
    frame[150:450, 300:650] = (0, 200, 0)

    masked_frame, masked = mask_bridge_windows(frame, capture_rect, [(bridge_rect, [fg_app_rect])])
    assert masked is True
    # Exposed bridge area (below label) must be masked dark
    assert tuple(masked_frame[200, 120]) == (24, 18, 14)
    # Foreground app stacked above bridge must remain untouched green!
    assert tuple(masked_frame[250, 400]) == (0, 200, 0)
    # Desktop outside bridge must remain bright untouched
    assert tuple(masked_frame[20, 20]) == (210, 210, 210)


def test_mask_bridge_windows_composites_behind_layer_inside_bridge_only():
    capture_rect = Rect(0, 0, 1280, 720)
    frame = np.full((720, 1280, 3), 210, dtype=np.uint8)
    bridge_rect = Rect(100, 80, 900, 620)
    fg_app_rect = Rect(300, 150, 650, 450)
    frame[150:450, 300:650] = (0, 200, 0)  # foreground app above bridge

    behind_layer = np.full((720, 1280, 3), (24, 18, 14), dtype=np.uint8)
    behind_layer[180:400, 110:280] = (220, 140, 40)  # app behind Chrome

    masked_frame, masked = mask_bridge_windows(
        frame, capture_rect, [(bridge_rect, [fg_app_rect])], behind_layer=behind_layer
    )
    assert masked is True
    # Exposed bridge area reveals the app behind Chrome!
    assert tuple(masked_frame[220, 150]) == (220, 140, 40)
    # Foreground app above Chrome remains untouched green
    assert tuple(masked_frame[250, 400]) == (0, 200, 0)
    # Outside bridge remains original desktop
    assert tuple(masked_frame[20, 20]) == (210, 210, 210)
