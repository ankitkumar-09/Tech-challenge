"""Health check endpoint.

Reports application status, uptime, database connectivity,
and per-store event ingestion health.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Request

from app.database import db
from app.logging_config import get_logger
from app.models import HealthResponse, HealthStore

logger = get_logger(__name__)

router = APIRouter(tags=["health"])

STALE_FEED_MINUTES = 10


@router.get(
    "/health",
    response_model=HealthResponse,
    summary="Application health check",
)
async def health_check(request: Request) -> HealthResponse:
    """Return system health including DB connectivity and per-store status."""
    warnings: list[str] = []
    stores: list[HealthStore] = []
    status = "healthy"
    now = datetime.now(timezone.utc)

    # Uptime
    start_time: datetime = getattr(request.app.state, "start_time", now)
    uptime_seconds = (now - start_time).total_seconds()

    # Database check
    try:
        conn = db.get_connection()

        # Per-store health
        store_rows = conn.execute(
            """
            SELECT store_id,
                   MAX(timestamp) AS last_event_at,
                   COUNT(*) AS event_count
            FROM events
            GROUP BY store_id
            """
        ).fetchall()

        stale_cutoff = now - timedelta(minutes=STALE_FEED_MINUTES)

        for row in store_rows:
            sid, last_event, count = row[0], row[1], row[2]

            # DuckDB returns datetime objects; ensure timezone awareness
            if last_event is not None:
                if last_event.tzinfo is None:
                    last_event = last_event.replace(tzinfo=timezone.utc)
                store_status = "healthy"
                if last_event < stale_cutoff:
                    store_status = "stale"
                    warnings.append(
                        f"STALE_FEED: Store {sid} last event at "
                        f"{last_event.isoformat()}, over {STALE_FEED_MINUTES} min ago"
                    )
            else:
                store_status = "no_data"

            stores.append(
                HealthStore(
                    store_id=sid,
                    last_event_at=last_event,
                    event_count=count,
                    status=store_status,
                )
            )

        conn.close()

    except Exception as exc:
        status = "degraded"
        warnings.append(f"DATABASE_ERROR: {exc}")
        logger.error("health.db_error", error=str(exc))

    return HealthResponse(
        status=status,
        version="1.0.0",
        uptime_seconds=round(uptime_seconds, 2),
        stores=stores,
        warnings=warnings,
    )
