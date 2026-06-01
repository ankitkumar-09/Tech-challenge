"""Event ingestion endpoint.

Accepts batches of up to 500 events, validates each individually,
and uses INSERT OR IGNORE to deduplicate on event_id.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

from fastapi import APIRouter, Request

from app.database import db
from app.logging_config import get_logger
from app.models import EventBatch, EventIn, IngestResult

logger = get_logger(__name__)

router = APIRouter(tags=["ingestion"])


@router.post(
    "/events/ingest",
    response_model=IngestResult,
    summary="Ingest a batch of camera events",
    description="Accepts up to 500 events per request. Duplicate event_ids are silently ignored.",
)
async def ingest_events(batch: EventBatch, request: Request) -> IngestResult:
    """Ingest a batch of events into the database.

    Each event is validated individually so a single bad event does not
    reject the entire batch (partial success).
    """
    accepted = 0
    rejected = 0
    errors: list[dict[str, str]] = []
    store_ids: set[str] = set()

    valid_events: list[EventIn] = []
    for event in batch.events:
        try:
            _validate_event(event)
            valid_events.append(event)
            store_ids.add(event.store_id)
        except ValueError as exc:
            rejected += 1
            errors.append({"event_id": event.event_id, "error": str(exc)})

    # Batch insert valid events
    if valid_events:
        try:
            with db.write_lock:
                conn = db.get_write_connection()
                for event in valid_events:
                    try:
                        metadata_json = json.dumps(event.metadata.model_dump())
                        res = conn.execute(
                            """
                            INSERT OR IGNORE INTO events
                                (event_id, store_id, camera_id, visitor_id,
                                 event_type, timestamp, zone_id, dwell_ms,
                                 is_staff, confidence, metadata, ingested_at)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            RETURNING 1
                            """,
                            [
                                event.event_id,
                                event.store_id,
                                event.camera_id,
                                event.visitor_id,
                                event.event_type,
                                event.timestamp,
                                event.zone_id,
                                event.dwell_ms,
                                event.is_staff,
                                event.confidence,
                                metadata_json,
                                datetime.now(timezone.utc),
                            ],
                        ).fetchone()
                        
                        # Check if row was actually inserted (not a dupe)
                        if res is not None:
                            accepted += 1
                    except Exception as row_err:
                        rejected += 1
                        errors.append(
                            {"event_id": event.event_id, "error": str(row_err)}
                        )
        except RuntimeError as exc:
            logger.error("ingest.db_error", error=str(exc))
            # All remaining valid events fail
            rejected += len(valid_events)
            errors.append({"event_id": "_batch", "error": f"Database error: {exc}"})
            accepted = 0

    # Broadcast to WebSocket clients if the app has a ws manager
    ws_manager = getattr(request.app.state, "ws_manager", None)
    if ws_manager and accepted > 0:
        try:
            import asyncio

            asyncio.create_task(
                ws_manager.broadcast(
                    json.dumps(
                        {
                            "type": "ingest",
                            "accepted": accepted,
                            "store_ids": list(store_ids),
                            "timestamp": datetime.now(timezone.utc).isoformat(),
                        }
                    )
                )
            )
        except Exception:
            pass  # WebSocket errors should never block ingestion

    logger.info(
        "ingest.complete",
        accepted=accepted,
        rejected=rejected,
        total=len(batch.events),
        store_ids=list(store_ids),
    )

    return IngestResult(accepted=accepted, rejected=rejected, errors=errors)


def _validate_event(event: EventIn) -> None:
    """Run additional business-rule validation beyond Pydantic."""
    if event.event_type in ("ZONE_ENTER", "ZONE_EXIT", "ZONE_DWELL") and not event.zone_id:
        raise ValueError(f"zone_id required for {event.event_type}")
    if event.confidence < 0.0 or event.confidence > 1.0:
        raise ValueError("confidence must be between 0 and 1")
    if event.dwell_ms < 0:
        raise ValueError("dwell_ms must be non-negative")
