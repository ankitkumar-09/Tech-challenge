"""Pydantic models for the Store Intelligence API.

All request/response schemas are defined here for consistency,
validation, and automatic OpenAPI documentation generation.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field, field_validator


# ── Event Types ──────────────────────────────────────────────────────────────

EventType = Literal[
    "ENTRY",
    "EXIT",
    "ZONE_ENTER",
    "ZONE_EXIT",
    "ZONE_DWELL",
    "BILLING_QUEUE_JOIN",
    "BILLING_QUEUE_ABANDON",
    "REENTRY",
]


# ── Ingestion Models ────────────────────────────────────────────────────────


class EventMetadata(BaseModel):
    """Optional metadata carried alongside each event."""

    queue_depth: Optional[int] = None
    sku_zone: Optional[str] = None
    session_seq: int = 0


class EventIn(BaseModel):
    """A single camera-generated event to ingest."""

    event_id: str = Field(..., min_length=1, description="Globally unique event identifier")
    store_id: str = Field(..., min_length=1, description="Store that generated the event")
    camera_id: str = Field(..., min_length=1)
    visitor_id: str = Field(..., min_length=1)
    event_type: EventType
    timestamp: datetime
    zone_id: Optional[str] = None
    dwell_ms: int = Field(default=0, ge=0)
    is_staff: bool = False
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    metadata: EventMetadata = Field(default_factory=EventMetadata)

    @field_validator("zone_id")
    @classmethod
    def zone_required_for_zone_events(cls, v: Optional[str], info: Any) -> Optional[str]:
        """Zone events must carry a zone_id."""
        event_type = info.data.get("event_type", "")
        zone_events = {"ZONE_ENTER", "ZONE_EXIT", "ZONE_DWELL"}
        if event_type in zone_events and not v:
            raise ValueError(f"zone_id is required for {event_type} events")
        return v


class EventBatch(BaseModel):
    """Batch of events sent in a single request (max 500)."""

    events: list[EventIn] = Field(default_factory=list, max_length=500)


class IngestResult(BaseModel):
    """Result returned after batch ingestion."""

    accepted: int = 0
    rejected: int = 0
    errors: list[dict[str, str]] = Field(default_factory=list)


# ── Metrics Models ───────────────────────────────────────────────────────────


class MetricsResponse(BaseModel):
    """Real-time store metrics snapshot."""

    store_id: str
    timestamp: datetime
    unique_visitors: int = 0
    staff_count: int = 0
    conversion_rate: float = 0.0
    avg_dwell_by_zone: dict[str, float] = Field(default_factory=dict)
    current_queue_depth: int = 0
    abandonment_rate: float = 0.0


# ── Funnel Models ────────────────────────────────────────────────────────────


class FunnelStage(BaseModel):
    """One stage in the conversion funnel."""

    stage: str
    count: int = 0
    drop_off_pct: float = 0.0


class FunnelResponse(BaseModel):
    """Complete funnel analysis for a store."""

    store_id: str
    stages: list[FunnelStage] = Field(default_factory=list)
    total_sessions: int = 0


# ── Heatmap Models ───────────────────────────────────────────────────────────


class HeatmapZone(BaseModel):
    """Traffic and dwell data for a single zone."""

    zone_id: str
    visit_count: int = 0
    avg_dwell_ms: float = 0.0
    intensity: float = Field(default=0.0, ge=0.0, le=100.0)
    data_confidence: Literal["high", "low"] = "low"


class HeatmapResponse(BaseModel):
    """Heatmap data for all zones in a store."""

    store_id: str
    zones: list[HeatmapZone] = Field(default_factory=list)
    generated_at: datetime


# ── Anomaly Models ───────────────────────────────────────────────────────────


class Anomaly(BaseModel):
    """A detected anomaly."""

    anomaly_id: str
    anomaly_type: str
    severity: Literal["INFO", "WARN", "CRITICAL"]
    detected_at: datetime
    description: str
    suggested_action: str
    metadata: dict[str, Any] = Field(default_factory=dict)


class AnomalyResponse(BaseModel):
    """Anomalies detected for a store."""

    store_id: str
    anomalies: list[Anomaly] = Field(default_factory=list)
    checked_at: datetime


# ── Health Models ────────────────────────────────────────────────────────────


class HealthStore(BaseModel):
    """Per-store health status."""

    store_id: str
    last_event_at: Optional[datetime] = None
    event_count: int = 0
    status: str = "ok"


class HealthResponse(BaseModel):
    """System health response."""

    status: str = "ok"
    version: str = "1.0.0"
    uptime_seconds: float = 0.0
    stores: list[HealthStore] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
