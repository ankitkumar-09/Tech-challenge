"""Anomaly detection endpoint.

Detects three classes of anomalies:
  - BILLING_QUEUE_SPIKE: queue depth exceeds threshold
  - CONVERSION_DROP: today's conversion rate falls below historical average
  - DEAD_ZONE: a zone receives no traffic during open hours
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, HTTPException

from app.database import db
from app.logging_config import get_logger
from app.models import Anomaly, AnomalyResponse

logger = get_logger(__name__)

router = APIRouter(tags=["analytics"])

# ── Thresholds ───────────────────────────────────────────────────────────────
QUEUE_SPIKE_THRESHOLD = 5
CONVERSION_DROP_PCT = 20.0
DEAD_ZONE_MINUTES = 30


@router.get(
    "/stores/{store_id}/anomalies",
    response_model=AnomalyResponse,
    summary="Detect store anomalies",
)
async def get_anomalies(store_id: str) -> AnomalyResponse:
    """Run anomaly checks against the event data for a store."""
    try:
        conn = db.get_connection()
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    anomalies: list[Anomaly] = []
    now = datetime.now(timezone.utc)

    try:
        # ── 1. BILLING_QUEUE_SPIKE ───────────────────────────────────────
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
        queue_depth = queue_row[0] if queue_row else 0

        if queue_depth > QUEUE_SPIKE_THRESHOLD:
            severity = "CRITICAL" if queue_depth > QUEUE_SPIKE_THRESHOLD * 2 else "WARN"
            anomalies.append(
                Anomaly(
                    anomaly_id=str(uuid.uuid4()),
                    anomaly_type="BILLING_QUEUE_SPIKE",
                    severity=severity,
                    detected_at=now,
                    description=(
                        f"Billing queue depth is {queue_depth}, "
                        f"exceeding threshold of {QUEUE_SPIKE_THRESHOLD}"
                    ),
                    suggested_action="Open additional billing counters or deploy queue management staff",
                    metadata={"queue_depth": queue_depth, "threshold": QUEUE_SPIKE_THRESHOLD},
                )
            )

        # ── 2. CONVERSION_DROP ───────────────────────────────────────────
        # Today's conversion rate vs historical average
        today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)

        # Historical average conversion rate (last 7 days)
        seven_days_ago = today_start - timedelta(days=7)
        hist_entry = conn.execute(
            """
            SELECT COUNT(DISTINCT visitor_id)
            FROM events
            WHERE store_id = ?
              AND event_type = 'ENTRY'
              AND is_staff = false
              AND timestamp >= ?
              AND timestamp < ?
            """,
            [store_id, seven_days_ago, today_start],
        ).fetchone()
        hist_entry_count = hist_entry[0] if hist_entry else 0

        hist_purchases = conn.execute(
            """
            SELECT COUNT(DISTINCT p.transaction_id)
            FROM pos_transactions p
            WHERE p.store_id = ?
              AND p.timestamp >= ?
              AND p.timestamp < ?
            """,
            [store_id, seven_days_ago, today_start],
        ).fetchone()
        hist_purchase_count = hist_purchases[0] if hist_purchases else 0

        hist_rate = hist_purchase_count / hist_entry_count if hist_entry_count > 0 else 0.0

        # Today's conversion rate
        today_entry = conn.execute(
            """
            SELECT COUNT(DISTINCT visitor_id)
            FROM events
            WHERE store_id = ?
              AND event_type = 'ENTRY'
              AND is_staff = false
              AND timestamp >= ?
            """,
            [store_id, today_start],
        ).fetchone()
        today_entry_count = today_entry[0] if today_entry else 0

        today_purchases = conn.execute(
            """
            SELECT COUNT(DISTINCT p.transaction_id)
            FROM pos_transactions p
            WHERE p.store_id = ?
              AND p.timestamp >= ?
            """,
            [store_id, today_start],
        ).fetchone()
        today_purchase_count = today_purchases[0] if today_purchases else 0

        today_rate = today_purchase_count / today_entry_count if today_entry_count > 0 else 0.0

        if hist_rate > 0 and today_entry_count > 0:
            drop_pct = ((hist_rate - today_rate) / hist_rate) * 100
            if drop_pct > CONVERSION_DROP_PCT:
                severity = "CRITICAL" if drop_pct > 50 else "WARN"
                anomalies.append(
                    Anomaly(
                        anomaly_id=str(uuid.uuid4()),
                        anomaly_type="CONVERSION_DROP",
                        severity=severity,
                        detected_at=now,
                        description=(
                            f"Today's conversion rate ({today_rate:.2%}) is "
                            f"{drop_pct:.1f}% below historical average ({hist_rate:.2%})"
                        ),
                        suggested_action=(
                            "Review staffing levels, check for pricing issues, "
                            "and verify billing counter availability"
                        ),
                        metadata={
                            "today_rate": round(today_rate, 4),
                            "historical_rate": round(hist_rate, 4),
                            "drop_pct": round(drop_pct, 2),
                        },
                    )
                )

        # ── 3. DEAD_ZONE ────────────────────────────────────────────────
        # Check store open hours
        layout = db.get_store_layout(store_id)
        if layout:
            open_hours = layout.get("open_hours", {})
            open_start = open_hours.get("start", "10:00")
            open_end = open_hours.get("end", "22:00")

            # Parse open hours
            open_h, open_m = map(int, open_start.split(":"))
            close_h, close_m = map(int, open_end.split(":"))

            # Check if we're within open hours (use UTC, approximate)
            current_hour = now.hour
            is_open = open_h <= current_hour < close_h

            if is_open:
                # Guard: Only run dead zone check if the store has had any traffic today
                any_traffic = conn.execute(
                    """
                    SELECT COUNT(*) FROM events 
                    WHERE store_id = ? AND event_type = 'ENTRY' AND is_staff = false
                      AND timestamp >= ?
                    """,
                    [store_id, today_start]
                ).fetchone()
                
                if any_traffic and any_traffic[0] > 0:
                    cutoff = now - timedelta(minutes=DEAD_ZONE_MINUTES)

                    # Get all known zones from layout
                    known_zones = [z["zone_id"] for z in layout.get("zones", []) if z.get("zone_type") == "product"]

                    for zone_id in known_zones:
                        recent = conn.execute(
                            """
                            SELECT COUNT(*)
                            FROM events
                            WHERE store_id = ?
                              AND zone_id = ?
                              AND event_type = 'ZONE_ENTER'
                              AND timestamp >= ?
                            """,
                            [store_id, zone_id, cutoff],
                        ).fetchone()
                        zone_visits = recent[0] if recent else 0

                        if zone_visits == 0:
                            anomalies.append(
                                Anomaly(
                                    anomaly_id=str(uuid.uuid4()),
                                    anomaly_type="DEAD_ZONE",
                                    severity="INFO",
                                    detected_at=now,
                                    description=(
                                        f"Zone '{zone_id}' has received no visits "
                                        f"in the last {DEAD_ZONE_MINUTES} minutes during open hours"
                                    ),
                                    suggested_action=(
                                        f"Check if zone '{zone_id}' signage is visible, "
                                        f"consider promotional displays or staff assistance"
                                    ),
                                    metadata={
                                        "zone_id": zone_id,
                                        "minutes_without_traffic": DEAD_ZONE_MINUTES,
                                    },
                                )
                            )

        conn.close()

        return AnomalyResponse(
            store_id=store_id,
            anomalies=anomalies,
            checked_at=now,
        )

    except Exception as exc:
        logger.error("anomalies.error", store_id=store_id, error=str(exc))
        conn.close()
        raise HTTPException(status_code=500, detail="Failed to detect anomalies") from exc
