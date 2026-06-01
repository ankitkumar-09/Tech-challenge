"""
Event emission module for the Store Intelligence pipeline.

Generates structured behavioral events that conform to the challenge spec,
writes them to a JSONL file, and optionally POSTs batches to an API endpoint.
"""

from __future__ import annotations

import json
import logging
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

# Valid event types per the challenge spec
VALID_EVENT_TYPES = frozenset(
    {
        "ENTRY",
        "EXIT",
        "ZONE_ENTER",
        "ZONE_EXIT",
        "ZONE_DWELL",
        "BILLING_QUEUE_JOIN",
        "BILLING_QUEUE_ABANDON",
        "REENTRY",
    }
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


class EventEmitter:
    """Generates, validates, persists, and optionally forwards events.

    Parameters
    ----------
    output_path : str | Path
        JSONL file to append events to.
    api_url : str | None
        Base URL for the event ingestion API.  Events are POSTed in batches
        of ``batch_size``.
    batch_size : int
        How many events to accumulate before flushing to the API.
    """

    def __init__(
        self,
        output_path: str | Path,
        api_url: Optional[str] = None,
        batch_size: int = 100,
    ) -> None:
        self.output_path = Path(output_path)
        self.api_url = api_url.rstrip("/") if api_url else None
        self.batch_size = batch_size

        # session_seq counters: visitor_id -> next sequence number
        self._session_seq: Dict[str, int] = {}
        # Pending batch for API delivery
        self._batch: List[Dict[str, Any]] = []
        self._lock = threading.Lock()
        # Total events emitted (for stats)
        self.total_emitted: int = 0

        # Ensure output directory exists
        self.output_path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = open(self.output_path, "a")

    def __del__(self) -> None:
        if hasattr(self, "_fh") and self._fh:
            self._fh.close()

    # ---- sequence tracking -----------------------------------------------

    def _next_seq(self, visitor_id: str) -> int:
        seq = self._session_seq.get(visitor_id, 0) + 1
        self._session_seq[visitor_id] = seq
        return seq

    # ---- validation ------------------------------------------------------

    @staticmethod
    def _validate(event: Dict[str, Any]) -> bool:
        """Minimal structural validation of an event dict."""
        required = {"event_id", "store_id", "camera_id", "event_type", "timestamp"}
        if not required.issubset(event.keys()):
            logger.warning("Event missing required fields: %s", required - event.keys())
            return False
        if event["event_type"] not in VALID_EVENT_TYPES:
            logger.warning("Invalid event_type: %s", event["event_type"])
            return False
        return True

    # ---- core emit -------------------------------------------------------

    def emit_event(
        self,
        event_type: str,
        store_id: str,
        camera_id: str,
        visitor_id: str,
        timestamp: str,
        zone_id: Optional[str] = None,
        dwell_ms: Optional[int] = None,
        is_staff: bool = False,
        confidence: float = 0.0,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Build, validate, persist, and return a single event.

        Parameters match the challenge event schema exactly.
        """
        seq = self._next_seq(visitor_id)

        event: Dict[str, Any] = {
            "event_id": str(uuid.uuid4()),
            "store_id": store_id,
            "camera_id": camera_id,
            "visitor_id": visitor_id,
            "event_type": event_type,
            "timestamp": timestamp,
            "zone_id": zone_id,
            "dwell_ms": dwell_ms or 0,
            "is_staff": is_staff,
            "confidence": round(confidence, 2),
            "metadata": {
                "queue_depth": (metadata or {}).get("queue_depth"),
                "sku_zone": (metadata or {}).get("sku_zone"),
                "session_seq": seq,
                **(
                    {k: v for k, v in (metadata or {}).items() if k not in ("queue_depth", "sku_zone")}
                ),
            },
        }

        if not self._validate(event):
            logger.error("Event validation failed – dropping: %s", event)
            return event

        self._write_jsonl(event)
        self._enqueue_api(event)
        self.total_emitted += 1
        return event

    # ---- JSONL persistence -----------------------------------------------

    def _write_jsonl(self, event: Dict[str, Any]) -> None:
        try:
            self._fh.write(json.dumps(event, default=str) + "\n")
        except OSError as exc:
            logger.error("Failed to write event to %s: %s", self.output_path, exc)

    # ---- API batching ----------------------------------------------------

    def _enqueue_api(self, event: Dict[str, Any]) -> None:
        if self.api_url is None:
            return

        with self._lock:
            self._batch.append(event)
            if len(self._batch) >= self.batch_size:
                self._flush_batch()

    def _flush_batch(self) -> None:
        """POST the accumulated batch to the API endpoint.

        Called automatically when ``batch_size`` is reached and also
        at pipeline shutdown via :meth:`flush`.
        """
        if not self._batch or self.api_url is None:
            return

        batch_to_send = list(self._batch)
        self._batch.clear()

        url = f"{self.api_url}/events/ingest"
        try:
            import httpx

            with httpx.Client(timeout=10.0) as client:
                resp = client.post(url, json={"events": batch_to_send})
                if resp.status_code < 300:
                    logger.info(
                        "POSTed %d events to %s (status %d)",
                        len(batch_to_send),
                        url,
                        resp.status_code,
                    )
                else:
                    logger.warning(
                        "API returned %d for batch of %d events: %s",
                        resp.status_code,
                        len(batch_to_send),
                        resp.text[:200],
                    )
        except ImportError:
            logger.warning("httpx not installed – skipping API delivery")
        except Exception as exc:
            logger.error("Failed to POST events to %s: %s", url, exc)
            # Re-enqueue so they aren't lost (best effort)
            with self._lock:
                self._batch = batch_to_send + self._batch

    def flush(self) -> None:
        """Flush any remaining buffered events to the API and disk."""
        with self._lock:
            self._flush_batch()
            if hasattr(self, "_fh") and self._fh:
                self._fh.flush()

    # ---- convenience helpers ---------------------------------------------

    def emit_entry(
        self, store_id: str, camera_id: str, visitor_id: str,
        timestamp: str, confidence: float = 0.9,
        is_staff: bool = False,
    ) -> Dict[str, Any]:
        return self.emit_event(
            event_type="ENTRY",
            store_id=store_id,
            camera_id=camera_id,
            visitor_id=visitor_id,
            timestamp=timestamp,
            zone_id="ENTRY",
            is_staff=is_staff,
            confidence=confidence,
        )

    def emit_exit(
        self, store_id: str, camera_id: str, visitor_id: str,
        timestamp: str, confidence: float = 0.9,
        is_staff: bool = False, dwell_ms: Optional[int] = None,
    ) -> Dict[str, Any]:
        return self.emit_event(
            event_type="EXIT",
            store_id=store_id,
            camera_id=camera_id,
            visitor_id=visitor_id,
            timestamp=timestamp,
            zone_id="ENTRY",
            dwell_ms=dwell_ms,
            is_staff=is_staff,
            confidence=confidence,
        )

    def emit_zone_enter(
        self, store_id: str, camera_id: str, visitor_id: str,
        timestamp: str, zone_id: str, confidence: float = 0.9,
        is_staff: bool = False, sku_zone: Optional[str] = None,
    ) -> Dict[str, Any]:
        return self.emit_event(
            event_type="ZONE_ENTER",
            store_id=store_id,
            camera_id=camera_id,
            visitor_id=visitor_id,
            timestamp=timestamp,
            zone_id=zone_id,
            is_staff=is_staff,
            confidence=confidence,
            metadata={"sku_zone": sku_zone},
        )

    def emit_zone_exit(
        self, store_id: str, camera_id: str, visitor_id: str,
        timestamp: str, zone_id: str, dwell_ms: int,
        confidence: float = 0.9, is_staff: bool = False,
        sku_zone: Optional[str] = None,
    ) -> Dict[str, Any]:
        return self.emit_event(
            event_type="ZONE_EXIT",
            store_id=store_id,
            camera_id=camera_id,
            visitor_id=visitor_id,
            timestamp=timestamp,
            zone_id=zone_id,
            dwell_ms=dwell_ms,
            is_staff=is_staff,
            confidence=confidence,
            metadata={"sku_zone": sku_zone},
        )

    def emit_zone_dwell(
        self, store_id: str, camera_id: str, visitor_id: str,
        timestamp: str, zone_id: str, dwell_ms: int,
        confidence: float = 0.9, is_staff: bool = False,
        sku_zone: Optional[str] = None,
    ) -> Dict[str, Any]:
        return self.emit_event(
            event_type="ZONE_DWELL",
            store_id=store_id,
            camera_id=camera_id,
            visitor_id=visitor_id,
            timestamp=timestamp,
            zone_id=zone_id,
            dwell_ms=dwell_ms,
            is_staff=is_staff,
            confidence=confidence,
            metadata={"sku_zone": sku_zone},
        )

    def emit_queue_join(
        self, store_id: str, camera_id: str, visitor_id: str,
        timestamp: str, confidence: float = 0.9,
        is_staff: bool = False, queue_depth: int = 0,
    ) -> Dict[str, Any]:
        return self.emit_event(
            event_type="BILLING_QUEUE_JOIN",
            store_id=store_id,
            camera_id=camera_id,
            visitor_id=visitor_id,
            timestamp=timestamp,
            zone_id="BILLING",
            is_staff=is_staff,
            confidence=confidence,
            metadata={"queue_depth": queue_depth},
        )

    def emit_queue_abandon(
        self, store_id: str, camera_id: str, visitor_id: str,
        timestamp: str, confidence: float = 0.9,
        is_staff: bool = False,
    ) -> Dict[str, Any]:
        return self.emit_event(
            event_type="BILLING_QUEUE_ABANDON",
            store_id=store_id,
            camera_id=camera_id,
            visitor_id=visitor_id,
            timestamp=timestamp,
            zone_id="BILLING",
            is_staff=is_staff,
            confidence=confidence,
        )

    def emit_reentry(
        self, store_id: str, camera_id: str, visitor_id: str,
        timestamp: str, confidence: float = 0.9,
        is_staff: bool = False,
    ) -> Dict[str, Any]:
        return self.emit_event(
            event_type="REENTRY",
            store_id=store_id,
            camera_id=camera_id,
            visitor_id=visitor_id,
            timestamp=timestamp,
            zone_id="ENTRY",
            is_staff=is_staff,
            confidence=confidence,
        )
