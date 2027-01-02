"""Coordinate translation between browser canvas surface and physical Windows coordinates."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from .window_manager import Rect


@dataclass(frozen=True)
class MappedCoordinate:
    norm_x: float
    norm_y: float
    screen_x: int
    screen_y: int
    window_rel_x: int
    window_rel_y: int
    within_target: bool
    within_client_area: bool


class CoordinateMapper:
    """Translates normalized browser surface coordinates [0..1] into physical Windows screen pixels."""

    @staticmethod
    def map_browser_point_to_normalized(
        *,
        client_x: float,
        client_y: float,
        canvas_rect_left: float,
        canvas_rect_top: float,
        canvas_rect_width: float,
        canvas_rect_height: float,
        canvas_backing_width: float,
        canvas_backing_height: float,
        draw_x: float,
        draw_y: float,
        draw_width: float,
        draw_height: float,
    ) -> Optional[tuple[float, float]]:
        """Mirror of frontend pointer mapping so browser zoom, aspect ratio, and letterboxing are testable in Python."""
        if (
            canvas_rect_width <= 0
            or canvas_rect_height <= 0
            or canvas_backing_width <= 0
            or canvas_backing_height <= 0
            or draw_width <= 0
            or draw_height <= 0
        ):
            return None

        scale_x = canvas_backing_width / canvas_rect_width
        scale_y = canvas_backing_height / canvas_rect_height
        backing_x = (client_x - canvas_rect_left) * scale_x
        backing_y = (client_y - canvas_rect_top) * scale_y

        rel_x = backing_x - draw_x
        rel_y = backing_y - draw_y
        if rel_x < 0 or rel_y < 0 or rel_x > draw_width or rel_y > draw_height:
            return None

        norm_x = max(0.0, min(1.0, rel_x / draw_width))
        norm_y = max(0.0, min(1.0, rel_y / draw_height))
        return (norm_x, norm_y)

    @staticmethod
    def map_normalized_to_screen(
        *,
        norm_x: float,
        norm_y: float,
        capture_rect: Rect,
        client_rect: Optional[Rect] = None,
    ) -> MappedCoordinate:
        """Convert normalized [0..1] coordinates into physical Windows desktop pixel coordinates."""
        if capture_rect.width <= 0 or capture_rect.height <= 0:
            return MappedCoordinate(
                norm_x=norm_x,
                norm_y=norm_y,
                screen_x=capture_rect.left,
                screen_y=capture_rect.top,
                window_rel_x=0,
                window_rel_y=0,
                within_target=False,
                within_client_area=False,
            )

        in_unit_range = (0.0 <= norm_x <= 1.0) and (0.0 <= norm_y <= 1.0)
        clamped_x = max(0.0, min(1.0, float(norm_x)))
        clamped_y = max(0.0, min(1.0, float(norm_y)))

        rel_x = int(round(clamped_x * max(0, capture_rect.width - 1)))
        rel_y = int(round(clamped_y * max(0, capture_rect.height - 1)))

        screen_x = capture_rect.left + rel_x
        screen_y = capture_rect.top + rel_y

        within_target = (
            in_unit_range
            and capture_rect.left <= screen_x < capture_rect.right
            and capture_rect.top <= screen_y < capture_rect.bottom
        )
        within_client = within_target
        if client_rect is not None and client_rect.width > 0 and client_rect.height > 0:
            within_client = (
                within_target
                and client_rect.left <= screen_x < client_rect.right
                and client_rect.top <= screen_y < client_rect.bottom
            )

        return MappedCoordinate(
            norm_x=clamped_x,
            norm_y=clamped_y,
            screen_x=screen_x,
            screen_y=screen_y,
            window_rel_x=rel_x,
            window_rel_y=rel_y,
            within_target=within_target,
            within_client_area=within_client,
        )

    @staticmethod
    def compute_contain_draw_rect(
        container_width: float,
        container_height: float,
        frame_width: float,
        frame_height: float,
        scale_mode: str = "fit",
    ) -> tuple[float, float, float, float]:
        """Compute (dx, dy, dw, dh) inside the canvas backing surface for 'fit' or 'original' mode."""
        if container_width <= 0 or container_height <= 0 or frame_width <= 0 or frame_height <= 0:
            return (0.0, 0.0, 0.0, 0.0)
        if scale_mode == "original":
            dw = min(container_width, frame_width) if frame_width > container_width else frame_width
            dh = min(container_height, frame_height) if frame_height > container_height else frame_height
            if frame_width > container_width or frame_height > container_height:
                ratio = min(container_width / frame_width, container_height / frame_height)
                dw = frame_width * ratio
                dh = frame_height * ratio
            dx = (container_width - dw) / 2.0
            dy = (container_height - dh) / 2.0
            return (dx, dy, dw, dh)

        ratio = min(container_width / frame_width, container_height / frame_height)
        dw = frame_width * ratio
        dh = frame_height * ratio
        dx = (container_width - dw) / 2.0
        dy = (container_height - dh) / 2.0
        return (dx, dy, dw, dh)
