"""Zone heatmap endpoint.

Provides per-zone visit counts, dwell times, and normalised intensity
scores for rendering a store heatmap.
"""

from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException

from app.database import db
from app.logging_config import get_logger
from app.models import HeatmapResponse, HeatmapZone

logger = get_logger(__name__)

router = APIRouter(tags=["analytics"])


@router.get(
    "/stores/{store_id}/heatmap",
    response_model=HeatmapResponse,
    summary="Get zone heatmap data",
)
async def get_heatmap(store_id: str) -> HeatmapResponse:
    """Generate heatmap data for all zones in a store.

    - visit_count: number of ZONE_ENTER events per zone
    - avg_dwell_ms: average dwell from ZONE_DWELL events
    - intensity: normalised 0-100 (highest zone = 100)
    - data_confidence: 'high' if >= 20 unique sessions, else 'low'
    """
    try:
        conn = db.get_connection()
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    try:
        # Visit counts per zone
        visit_rows = conn.execute(
            """
            SELECT zone_id,
                   COUNT(*) AS visit_count,
                   COUNT(DISTINCT visitor_id) AS unique_sessions
            FROM events
            WHERE store_id = ?
              AND event_type = 'ZONE_ENTER'
              AND zone_id IS NOT NULL
            GROUP BY zone_id
            """,
            [store_id],
        ).fetchall()

        # Average dwell per zone
        dwell_rows = conn.execute(
            """
            SELECT zone_id, AVG(dwell_ms) AS avg_dwell
            FROM events
            WHERE store_id = ?
              AND event_type = 'ZONE_DWELL'
              AND zone_id IS NOT NULL
            GROUP BY zone_id
            """,
            [store_id],
        ).fetchall()
        dwell_map: dict[str, float] = {row[0]: round(row[1], 2) for row in dwell_rows}

        # Build zone data
        zone_data: list[dict] = []
        max_visits = 0

        for row in visit_rows:
            zone_id = row[0]
            visit_count = row[1]
            unique_sessions = row[2]
            avg_dwell = dwell_map.get(zone_id, 0.0)
            max_visits = max(max_visits, visit_count)
            zone_data.append(
                {
                    "zone_id": zone_id,
                    "visit_count": visit_count,
                    "avg_dwell_ms": avg_dwell,
                    "unique_sessions": unique_sessions,
                }
            )

        # Normalise intensity and set confidence
        zones: list[HeatmapZone] = []
        for zd in zone_data:
            intensity = round((zd["visit_count"] / max_visits) * 100, 2) if max_visits > 0 else 0.0
            confidence = "high" if zd["unique_sessions"] >= 20 else "low"
            zones.append(
                HeatmapZone(
                    zone_id=zd["zone_id"],
                    visit_count=zd["visit_count"],
                    avg_dwell_ms=zd["avg_dwell_ms"],
                    intensity=intensity,
                    data_confidence=confidence,
                )
            )

        # Sort by intensity descending for readability
        zones.sort(key=lambda z: z.intensity, reverse=True)

        conn.close()

        return HeatmapResponse(
            store_id=store_id,
            zones=zones,
            generated_at=datetime.now(timezone.utc),
        )

    except Exception as exc:
        logger.error("heatmap.error", store_id=store_id, error=str(exc))
        conn.close()
        raise HTTPException(status_code=500, detail="Failed to generate heatmap") from exc
