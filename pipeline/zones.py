"""
Zone classification for the Store Intelligence pipeline.

Provides point-in-polygon zone lookup and entry-line crossing detection
using the store layout configuration. No external geometry library required —
uses a pure-Python ray-casting algorithm.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Geometry helpers
# ---------------------------------------------------------------------------

def _point_in_polygon(x: float, y: float, polygon: List[List[float]]) -> bool:
    """Ray-casting algorithm for point-in-polygon test.

    Casts a horizontal ray from (x, y) to the right and counts how many
    polygon edges it crosses.  An odd count means the point is inside.
    """
    n = len(polygon)
    if n < 3:
        return False

    inside = False
    j = n - 1
    for i in range(n):
        xi, yi = polygon[i]
        xj, yj = polygon[j]
        # Check if the ray crosses the edge (yi, yj)
        if ((yi > y) != (yj > y)) and (x < (xj - xi) * (y - yi) / (yj - yi) + xi):
            inside = not inside
        j = i
    return inside


def _cross_product_2d(
    ax: float, ay: float, bx: float, by: float
) -> float:
    """2-D cross product (scalar) of vectors A and B."""
    return ax * by - ay * bx


def _segments_intersect(
    p1: Tuple[float, float],
    p2: Tuple[float, float],
    p3: Tuple[float, float],
    p4: Tuple[float, float],
) -> bool:
    """Return True if line segment (p1→p2) intersects (p3→p4)."""
    d1x = p2[0] - p1[0]
    d1y = p2[1] - p1[1]
    d2x = p4[0] - p3[0]
    d2y = p4[1] - p3[1]

    cross = _cross_product_2d(d1x, d1y, d2x, d2y)
    if abs(cross) < 1e-10:
        return False  # parallel / collinear

    t = _cross_product_2d(p3[0] - p1[0], p3[1] - p1[1], d2x, d2y) / cross
    u = _cross_product_2d(p3[0] - p1[0], p3[1] - p1[1], d1x, d1y) / cross

    return 0.0 <= t <= 1.0 and 0.0 <= u <= 1.0


# ---------------------------------------------------------------------------
# ZoneManager
# ---------------------------------------------------------------------------

class ZoneManager:
    """Manages zone polygons for every camera and performs point-in-polygon
    lookups.

    Parameters
    ----------
    layout_path : str | Path
        Path to the ``store_layout.json`` file.
    """

    def __init__(self, layout_path: str | Path) -> None:
        self.layout_path = Path(layout_path)
        # camera_id -> {zone_id: polygon}
        self.camera_zones: Dict[str, Dict[str, List[List[float]]]] = {}
        # camera_id -> entry_line  (start, end)
        self.entry_lines: Dict[str, Dict[str, List[float]]] = {}
        # zone metadata
        self.zone_types: Dict[str, str] = {}
        # store metadata
        self.store_id: str = ""
        self.cameras_by_id: Dict[str, dict] = {}

        self._load(layout_path)

    # ---- loading ---------------------------------------------------------

    def _load(self, layout_path: str | Path) -> None:
        path = Path(layout_path)
        if not path.exists():
            logger.warning("Store layout not found at %s – using empty zones", path)
            return

        with open(path, "r") as fh:
            data = json.load(fh)

        stores = data.get("stores", [])
        if not stores:
            logger.warning("No stores defined in layout file")
            return

        store = stores[0]  # single store
        self.store_id = store.get("store_id", "UNKNOWN_STORE")

        # Build zone_type map
        for z in store.get("zones", []):
            self.zone_types[z["zone_id"]] = z.get("zone_type", "unknown")

        # Build per-camera polygon and entry-line maps
        for cam in store.get("cameras", []):
            cam_id = cam["camera_id"]
            self.cameras_by_id[cam_id] = cam

            polygons = cam.get("zone_polygons", {})
            self.camera_zones[cam_id] = {
                zid: poly for zid, poly in polygons.items()
            }

            entry_line = cam.get("entry_line")
            if entry_line:
                self.entry_lines[cam_id] = entry_line

        logger.info(
            "Loaded layout for store %s with %d cameras",
            self.store_id,
            len(self.cameras_by_id),
        )

    # ---- public API ------------------------------------------------------

    def get_zone(self, camera_id: str, x: float, y: float) -> Optional[str]:
        """Return the zone_id for a point, or ``None`` if outside all zones.

        If the point falls inside multiple overlapping polygons the *first*
        matching zone is returned (deterministic per-dict-order in Python 3.7+).
        """
        zones = self.camera_zones.get(camera_id, {})
        for zone_id, polygon in zones.items():
            if _point_in_polygon(x, y, polygon):
                return zone_id
        return None

    def is_in_entry_zone(self, camera_id: str, x: float, y: float) -> bool:
        """Check whether the point lies inside the ENTRY polygon of *camera_id*."""
        zones = self.camera_zones.get(camera_id, {})
        entry_poly = zones.get("ENTRY")
        if entry_poly is None:
            return False
        return _point_in_polygon(x, y, entry_poly)

    def is_billing_zone(self, zone_id: Optional[str]) -> bool:
        """Return True if *zone_id* is a billing zone."""
        if zone_id is None:
            return False
        return self.zone_types.get(zone_id, "") == "billing"

    def get_entry_line(self, camera_id: str) -> Optional[Dict[str, List[float]]]:
        """Return the entry line definition for a camera, or None."""
        return self.entry_lines.get(camera_id)

    def get_camera_ids(self) -> List[str]:
        """Return all camera IDs in layout order."""
        return list(self.cameras_by_id.keys())

    def clip_file_for_camera(self, camera_id: str) -> Optional[str]:
        """Return the clip filename associated with a camera."""
        cam = self.cameras_by_id.get(camera_id)
        if cam:
            return cam.get("clip_file")
        return None

    def get_zone_sku_mapping(self, zone_id: Optional[str]) -> Optional[str]:
        """Return a coarse SKU category for a product zone.

        This is a simple lookup – extend as needed.
        """
        _mapping = {
            "BACK_WALL_SKINCARE":  "SKINCARE",
            "FOH_MAKEUP":          "MAKEUP",
            "BOTTOM_WALL_MAKEUP":  "MAKEUP",
            "FRAGRANCE_NAIL":      "FRAGRANCE",
            "CASH_COUNTER":        "CHECKOUT",
            "BILLING":             "CHECKOUT",
            "ENTRY":               None,
        }
        return _mapping.get(zone_id or "")


# ---------------------------------------------------------------------------
# EntryLineDetector
# ---------------------------------------------------------------------------

@dataclass
class _TrackHistory:
    """Stores recent positions of a track for crossing detection."""
    positions: List[Tuple[float, float]] = field(default_factory=list)
    last_side: Optional[str] = None  # 'above' | 'below'
    crossed_in: bool = False
    crossed_out: bool = False


class EntryLineDetector:
    """Detects when a tracked person crosses the entry line and infers
    direction (inbound → ENTRY, outbound → EXIT).

    The entry line is a horizontal-ish segment.  We determine the "side"
    of the line a point is on using the cross-product sign.
    """

    def __init__(self, camera_id: str, zone_manager: ZoneManager) -> None:
        self.camera_id = camera_id
        self.zone_manager = zone_manager
        entry_def = zone_manager.get_entry_line(camera_id)
        if entry_def:
            self.line_start: Tuple[float, float] = tuple(entry_def["start"])  # type: ignore[assignment]
            self.line_end: Tuple[float, float] = tuple(entry_def["end"])  # type: ignore[assignment]
            self.has_line = True
        else:
            self.line_start = (0.0, 0.0)
            self.line_end = (0.0, 0.0)
            self.has_line = False

        # track_id -> _TrackHistory
        self._tracks: Dict[int, _TrackHistory] = {}

    def _side(self, x: float, y: float) -> str:
        """Return 'above' or 'below' based on cross-product with line."""
        dx = self.line_end[0] - self.line_start[0]
        dy = self.line_end[1] - self.line_start[1]
        px = x - self.line_start[0]
        py = y - self.line_start[1]
        cross = dx * py - dy * px
        return "above" if cross < 0 else "below"

    def update(
        self, track_id: int, x: float, y: float
    ) -> Optional[str]:
        """Feed a new position for *track_id*.

        Returns
        -------
        ``'ENTRY'`` if the person crossed inbound,
        ``'EXIT'`` if outbound, or ``None`` if no crossing detected.
        """
        if not self.has_line:
            return None

        hist = self._tracks.setdefault(track_id, _TrackHistory())
        current_side = self._side(x, y)

        result: Optional[str] = None

        if hist.last_side is not None and current_side != hist.last_side:
            # Verify actual segment crossing between last pos and current pos
            if hist.positions:
                prev = hist.positions[-1]
                if _segments_intersect(prev, (x, y), self.line_start, self.line_end):
                    # Convention: "above" → "below" means walking *into* the store
                    if hist.last_side == "above" and current_side == "below":
                        result = "ENTRY"
                        hist.crossed_in = True
                    elif hist.last_side == "below" and current_side == "above":
                        result = "EXIT"
                        hist.crossed_out = True

        hist.last_side = current_side
        hist.positions.append((x, y))
        # Keep only last 10 positions
        if len(hist.positions) > 10:
            hist.positions = hist.positions[-10:]

        return result

    def remove_track(self, track_id: int) -> None:
        """Clean up state when a track is lost."""
        self._tracks.pop(track_id, None)
