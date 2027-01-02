"""Unit tests for CoordinateMapper covering zoom, DPI, aspect ratio, letterboxing, and bounds."""

from __future__ import annotations

from backend.coordinate_mapper import CoordinateMapper
from backend.window_manager import Rect


def test_browser_letterboxed_mapping_and_margins():
    # Canvas backing 1000x800, CSS rect 500x400 (e.g. 200% zoom or 2x DPR), shifted by (50, 20)
    # Image drawRect inside backing canvas: dx=100, dy=0, dw=800, dh=800
    pt_center = CoordinateMapper.map_browser_point_to_normalized(
        client_x=50 + 250,
        client_y=20 + 200,
        canvas_rect_left=50,
        canvas_rect_top=20,
        canvas_rect_width=500,
        canvas_rect_height=400,
        canvas_backing_width=1000,
        canvas_backing_height=800,
        draw_x=100,
        draw_y=0,
        draw_width=800,
        draw_height=800,
    )
    assert pt_center == (0.5, 0.5)

    # Click inside left letterbox pillarbox margin (client_x = 50 + 20 -> backing_x = 40 < draw_x=100)
    pt_margin = CoordinateMapper.map_browser_point_to_normalized(
        client_x=70,
        client_y=220,
        canvas_rect_left=50,
        canvas_rect_top=20,
        canvas_rect_width=500,
        canvas_rect_height=400,
        canvas_backing_width=1000,
        canvas_backing_height=800,
        draw_x=100,
        draw_y=0,
        draw_width=800,
        draw_height=800,
    )
    assert pt_margin is None


def test_normalized_to_screen_with_dpi_offset_and_negative_monitor():
    # Primary monitor offset window (125% DPI extended bounds)
    win_rect = Rect(left=159, top=125, right=961, bottom=690)  # 802 x 565
    client_rect = Rect(left=167, top=160, right=953, bottom=682)

    top_left = CoordinateMapper.map_normalized_to_screen(
        norm_x=0.0, norm_y=0.0, capture_rect=win_rect, client_rect=client_rect
    )
    assert top_left.screen_x == 159
    assert top_left.screen_y == 125
    assert top_left.within_target is True
    assert top_left.within_client_area is False  # in title/frame area

    center = CoordinateMapper.map_normalized_to_screen(
        norm_x=0.5, norm_y=0.5, capture_rect=win_rect, client_rect=client_rect
    )
    assert center.screen_x == 159 + round(0.5 * 801)
    assert center.screen_y == 125 + round(0.5 * 564)
    assert center.within_target is True
    assert center.within_client_area is True

    # Secondary monitor located to the left of primary (negative X coordinates)
    left_mon = Rect(left=-1920, top=0, right=0, bottom=1080)
    mapped_left = CoordinateMapper.map_normalized_to_screen(
        norm_x=0.5, norm_y=0.5, capture_rect=left_mon
    )
    assert mapped_left.screen_x == -960
    assert mapped_left.screen_y == 540
    assert mapped_left.within_target is True


def test_out_of_range_normalized_coords_rejected():
    win_rect = Rect(left=100, top=100, right=500, bottom=400)
    bad_low = CoordinateMapper.map_normalized_to_screen(
        norm_x=-0.05, norm_y=0.5, capture_rect=win_rect
    )
    bad_high = CoordinateMapper.map_normalized_to_screen(
        norm_x=0.5, norm_y=1.02, capture_rect=win_rect
    )
    assert bad_low.within_target is False
    assert bad_high.within_target is False


def test_compute_contain_and_original_draw_rect():
    dx, dy, dw, dh = CoordinateMapper.compute_contain_draw_rect(1280, 720, 640, 480, "fit")
    # 640x480 scaled to height 720 -> 960x720 centered at dx=160
    assert (round(dx), round(dy), round(dw), round(dh)) == (160, 0, 960, 720)

    dx2, dy2, dw2, dh2 = CoordinateMapper.compute_contain_draw_rect(1280, 720, 640, 480, "original")
    assert (round(dx2), round(dy2), round(dw2), round(dh2)) == (320, 120, 640, 480)
