"""Store metrics endpoint.

Provides real-time KPI calculations including unique visitors,
conversion rate, average dwell times, queue depth, and abandonment rate.
"""

from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException

from app.database import db
from app.logging_config import get_logger
from app.models import MetricsResponse

logger = get_logger(__name__)

router = APIRouter(tags=["analytics"])


@router.get(
    "/stores/{store_id}/metrics",
    response_model=MetricsResponse,
    summary="Get real-time store metrics",
)
async def get_metrics(store_id: str) -> MetricsResponse:
    """Compute and return real-time metrics for a store.

    Returns zero-values for stores with no traffic (never errors on empty data).
    """
    try:
        conn = db.get_connection()
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    try:
        # ── Unique visitors (non-staff ENTRY events) ─────────────────────
        row = conn.execute(
            """
            SELECT COUNT(DISTINCT visitor_id) AS cnt
            FROM events
            WHERE store_id = ?
              AND event_type IN ('ENTRY', 'REENTRY')
              AND is_staff = false
            """,
            [store_id],
        ).fetchone()
        unique_visitors = row[0] if row else 0

        # ── Staff count (is_staff = true) ──────────────────────────────────
        staff_row = conn.execute(
            """
            SELECT COUNT(DISTINCT visitor_id) AS cnt
            FROM events
            WHERE store_id = ?
              AND is_staff = true
            """,
            [store_id],
        ).fetchone()
        staff_count = staff_row[0] if staff_row else 0

        # ── Conversion rate ──────────────────────────────────────────────
        # Visitors who entered the BILLING zone
        billing_row = conn.execute(
            """
            SELECT COUNT(DISTINCT visitor_id) AS cnt
            FROM events
            WHERE store_id = ?
              AND event_type IN ('ZONE_ENTER', 'BILLING_QUEUE_JOIN')
              AND zone_id = 'BILLING'
              AND is_staff = false
            """,
            [store_id],
        ).fetchone()
        billing_visitors = billing_row[0] if billing_row else 0

        # POS transactions correlated with billing zone visits (5-min window)
        pos_row = conn.execute(
            """
            SELECT COUNT(DISTINCT p.transaction_id) AS cnt
            FROM pos_transactions p
            WHERE p.store_id = ?
              AND EXISTS (
                  SELECT 1 FROM events e
                  WHERE e.store_id = p.store_id
                    AND e.event_type IN ('ZONE_ENTER', 'BILLING_QUEUE_JOIN')
                    AND e.zone_id = 'BILLING'
                    AND e.is_staff = false
                    AND ABS(EPOCH(p.timestamp) - EPOCH(e.timestamp)) <= 300
              )
            """,
            [store_id],
        ).fetchone()
        pos_count = pos_row[0] if pos_row else 0

        if unique_visitors > 0:
            conversion_rate = round(pos_count / unique_visitors, 4)
        else:
            conversion_rate = 0.0

        # ── Average dwell per zone ───────────────────────────────────────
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
        avg_dwell_by_zone = {row[0]: round(row[1], 2) for row in dwell_rows}

        # ── Current queue depth ──────────────────────────────────────────
        # Visitors who joined the billing queue but haven't exited yet
        queue_row = conn.execute(
            """
            SELECT COUNT(DISTINCT e1.visitor_id)
            FROM events e1
            WHERE e1.store_id = ?
              AND e1.event_type = 'BILLING_QUEUE_JOIN'
              AND NOT EXISTS (
                  SELECT 1 FROM events e2
                  WHERE e2.store_id = e1.store_id
                    AND e2.visitor_id = e1.visitor_id
                    AND e2.event_type IN ('ZONE_EXIT', 'EXIT', 'BILLING_QUEUE_ABANDON')
                    AND e2.zone_id = 'BILLING'
                    AND e2.timestamp > e1.timestamp
              )
              AND NOT EXISTS (
                  SELECT 1 FROM events e3
                  WHERE e3.store_id = e1.store_id
                    AND e3.visitor_id = e1.visitor_id
                    AND e3.event_type = 'EXIT'
                    AND e3.timestamp > e1.timestamp
              )
            """,
            [store_id],
        ).fetchone()
        current_queue_depth = queue_row[0] if queue_row else 0

        # ── Abandonment rate ─────────────────────────────────────────────
        join_row = conn.execute(
            """
            SELECT COUNT(*) FROM events
            WHERE store_id = ? AND event_type = 'BILLING_QUEUE_JOIN'
            """,
            [store_id],
        ).fetchone()
        abandon_row = conn.execute(
            """
            SELECT COUNT(*) FROM events
            WHERE store_id = ? AND event_type = 'BILLING_QUEUE_ABANDON'
            """,
            [store_id],
        ).fetchone()

        joins = join_row[0] if join_row else 0
        abandons = abandon_row[0] if abandon_row else 0
        abandonment_rate = round(abandons / joins, 4) if joins > 0 else 0.0

        conn.close()

        return MetricsResponse(
            store_id=store_id,
            timestamp=datetime.now(timezone.utc),
            unique_visitors=unique_visitors,
            staff_count=staff_count,
            conversion_rate=conversion_rate,
            avg_dwell_by_zone=avg_dwell_by_zone,
            current_queue_depth=current_queue_depth,
            abandonment_rate=abandonment_rate,
        )

    except Exception as exc:
        logger.error("metrics.error", store_id=store_id, error=str(exc))
        conn.close()
        raise HTTPException(status_code=500, detail="Failed to compute metrics") from exc
