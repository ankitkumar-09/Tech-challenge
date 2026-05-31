"""Conversion funnel endpoint.

Tracks visitors through: Entry → Zone Visit → Billing Queue → Purchase.
"""

from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException

from app.database import db
from app.logging_config import get_logger
from app.models import FunnelResponse, FunnelStage

logger = get_logger(__name__)

router = APIRouter(tags=["analytics"])


@router.get(
    "/stores/{store_id}/funnel",
    response_model=FunnelResponse,
    summary="Get conversion funnel analysis",
)
async def get_funnel(store_id: str) -> FunnelResponse:
    """Build the 4-stage conversion funnel for a store.

    Stages:
        1. Entry – unique non-staff visitors who entered (including re-entries)
        2. Zone Visit – visitors who visited at least one product zone
        3. Billing Queue – visitors who joined the billing queue
        4. Purchase – visitors correlated with a POS transaction
    """
    try:
        conn = db.get_connection()
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    try:
        # Stage 1: Entry (dedup ENTRY + REENTRY by visitor_id)
        entry_row = conn.execute(
            """
            SELECT COUNT(DISTINCT visitor_id)
            FROM events
            WHERE store_id = ?
              AND event_type IN ('ENTRY', 'REENTRY')
              AND is_staff = false
            """,
            [store_id],
        ).fetchone()
        entry_count = entry_row[0] if entry_row else 0

        # Stage 2: Zone Visit (visitors with any ZONE_ENTER event)
        zone_row = conn.execute(
            """
            SELECT COUNT(DISTINCT visitor_id)
            FROM events
            WHERE store_id = ?
              AND event_type = 'ZONE_ENTER'
              AND is_staff = false
              AND zone_id != 'BILLING'
            """,
            [store_id],
        ).fetchone()
        zone_count = zone_row[0] if zone_row else 0

        # Stage 3: Billing Queue (visitors who joined billing queue)
        billing_row = conn.execute(
            """
            SELECT COUNT(DISTINCT visitor_id)
            FROM events
            WHERE store_id = ?
              AND event_type = 'BILLING_QUEUE_JOIN'
              AND is_staff = false
            """,
            [store_id],
        ).fetchone()
        billing_count = billing_row[0] if billing_row else 0

        # Stage 4: Purchase (visitors whose billing-zone visit matches a POS txn within 5 min)
        purchase_row = conn.execute(
            """
            SELECT COUNT(DISTINCT e.visitor_id)
            FROM events e
            INNER JOIN pos_transactions p
              ON p.store_id = e.store_id
              AND ABS(EPOCH(p.timestamp) - EPOCH(e.timestamp)) <= 300
            WHERE e.store_id = ?
              AND e.event_type IN ('ZONE_ENTER', 'BILLING_QUEUE_JOIN')
              AND e.zone_id = 'BILLING'
              AND e.is_staff = false
            """,
            [store_id],
        ).fetchone()
        purchase_count = purchase_row[0] if purchase_row else 0

        # Total sessions = entry count
        total_sessions = entry_count

        # Build stages with drop-off percentages
        counts = [
            ("Entry", entry_count),
            ("Zone Visit", zone_count),
            ("Billing Queue", billing_count),
            ("Purchase", purchase_count),
        ]

        stages: list[FunnelStage] = []
        for i, (stage_name, count) in enumerate(counts):
            if i == 0:
                drop_off = 0.0
            else:
                prev_count = counts[i - 1][1]
                if prev_count > 0:
                    drop_off = round(
                        ((prev_count - count) / prev_count) * 100, 2
                    )
                else:
                    drop_off = 0.0
            stages.append(
                FunnelStage(stage=stage_name, count=count, drop_off_pct=drop_off)
            )

        conn.close()

        return FunnelResponse(
            store_id=store_id,
            stages=stages,
            total_sessions=total_sessions,
        )

    except Exception as exc:
        logger.error("funnel.error", store_id=store_id, error=str(exc))
        conn.close()
        raise HTTPException(status_code=500, detail="Failed to compute funnel") from exc
