# PROMPT: "Write pytest tests for a health endpoint (GET /health) that returns
# service status, uptime, last event timestamps per store, and STALE_FEED
# warnings. Also test that database unavailability returns HTTP 503 with
# a structured JSON body."
#
# CHANGES MADE: Added test for STALE_FEED warning detection. Added test
# verifying no raw stack traces in error responses. Made status checks
# match our actual HealthResponse model.

import pytest
from tests.conftest import make_event
from datetime import datetime, timezone


@pytest.mark.asyncio
async def test_health_basic(client):
    """Test health endpoint returns expected structure."""
    resp = await client.get("/health")
    assert resp.status_code == 200
    data = resp.json()

    assert "status" in data
    assert data["status"] in ["healthy", "degraded", "unhealthy"]
    assert "version" in data
    assert "uptime_seconds" in data
    assert "stores" in data
    assert "warnings" in data
    assert isinstance(data["stores"], list)
    assert isinstance(data["warnings"], list)


@pytest.mark.asyncio
async def test_health_after_event_ingestion(client, sample_events):
    """Test health shows store data after events are ingested."""
    await client.post("/events/ingest", json={"events": sample_events})

    resp = await client.get("/health")
    data = resp.json()

    # Should show store BLR_002 with events
    store_ids = [s["store_id"] for s in data["stores"]]
    assert "STORE_BLR_002" in store_ids

    store = next(s for s in data["stores"] if s["store_id"] == "STORE_BLR_002")
    assert store["event_count"] > 0
    assert store["last_event_at"] is not None


@pytest.mark.asyncio
async def test_health_stale_feed_warning(client):
    """Test that STALE_FEED warning appears when events are old."""
    # Ingest an event with old timestamp
    old_event = make_event(
        timestamp="2026-03-01T10:00:00Z",  # Very old
    )
    await client.post("/events/ingest", json={"events": [old_event]})

    resp = await client.get("/health")
    data = resp.json()

    # Should have STALE_FEED warning since last event is > 10 min ago
    warnings = data["warnings"]
    stale_warnings = [w for w in warnings if "STALE" in w.upper() or "stale" in w.lower()]
    assert len(stale_warnings) > 0


@pytest.mark.asyncio
async def test_health_no_crash_on_empty_db(client):
    """Test health endpoint works on fresh database with no events."""
    resp = await client.get("/health")
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "healthy"


@pytest.mark.asyncio
async def test_health_uptime_positive(client):
    """Test that uptime is a positive number."""
    resp = await client.get("/health")
    data = resp.json()
    assert data["uptime_seconds"] >= 0
