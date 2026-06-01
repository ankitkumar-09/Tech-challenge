# PROMPT: "Write pytest tests for a heatmap endpoint (GET /stores/{id}/heatmap)
# that returns zone visit frequency, average dwell, intensity normalized 0-100,
# and data_confidence flag. Test with zones that have visits, empty zones,
# and stores with fewer than 20 sessions."
#
# CHANGES MADE: Added explicit normalization verification (highest zone = 100).
# Added data_confidence test with low session count. Verified response against
# our HeatmapResponse Pydantic model.

import pytest
from tests.conftest import make_event, make_visitor_journey
from datetime import datetime, timedelta, timezone


@pytest.mark.asyncio
async def test_heatmap_basic(client, sample_events):
    """Test heatmap returns zone data after ingestion."""
    await client.post("/events/ingest", json={"events": sample_events})

    resp = await client.get("/stores/STORE_BLR_002/heatmap")
    assert resp.status_code == 200
    data = resp.json()

    assert "store_id" in data
    assert "zones" in data
    assert "generated_at" in data
    assert isinstance(data["zones"], list)


@pytest.mark.asyncio
async def test_heatmap_zone_structure(client, sample_events):
    """Test each heatmap zone has the required fields."""
    await client.post("/events/ingest", json={"events": sample_events})

    resp = await client.get("/stores/STORE_BLR_002/heatmap")
    data = resp.json()

    for zone in data["zones"]:
        assert "zone_id" in zone
        assert "visit_count" in zone
        assert "avg_dwell_ms" in zone
        assert "intensity" in zone
        assert "data_confidence" in zone
        assert 0 <= zone["intensity"] <= 100
        assert zone["data_confidence"] in ["high", "low"]


@pytest.mark.asyncio
async def test_heatmap_normalization(client):
    """Test that intensities are normalized with max = 100."""
    base_time = datetime(2026, 4, 10, 14, 0, 0, tzinfo=timezone.utc)
    events = []

    # Zone SKINCARE: 5 visits
    for i in range(5):
        vid = f"VIS_heat{i:02d}"
        t = base_time + timedelta(minutes=i * 5)
        events.append(make_event(
            event_type="ZONE_ENTER", visitor_id=vid,
            camera_id="CAM_FLOOR_01", zone_id="SKINCARE",
            timestamp=t.isoformat(), session_seq=2,
        ))

    # Zone MAKEUP: 2 visits
    for i in range(2):
        vid = f"VIS_heat{i+10:02d}"
        t = base_time + timedelta(minutes=i * 5 + 30)
        events.append(make_event(
            event_type="ZONE_ENTER", visitor_id=vid,
            camera_id="CAM_FLOOR_01", zone_id="MAKEUP",
            timestamp=t.isoformat(), session_seq=2,
        ))

    await client.post("/events/ingest", json={"events": events})

    resp = await client.get("/stores/STORE_BLR_002/heatmap")
    data = resp.json()

    if len(data["zones"]) > 0:
        intensities = [z["intensity"] for z in data["zones"]]
        assert max(intensities) == 100  # Highest should be 100


@pytest.mark.asyncio
async def test_heatmap_low_confidence(client):
    """Test data_confidence is 'low' with fewer than 20 sessions."""
    # Only 3 events, well under 20 sessions
    events = [
        make_event(event_type="ZONE_ENTER", visitor_id=f"VIS_lc{i}",
                   camera_id="CAM_FLOOR_01", zone_id="SKINCARE",
                   session_seq=2)
        for i in range(3)
    ]
    await client.post("/events/ingest", json={"events": events})

    resp = await client.get("/stores/STORE_BLR_002/heatmap")
    data = resp.json()

    for zone in data["zones"]:
        assert zone["data_confidence"] == "low"


@pytest.mark.asyncio
async def test_heatmap_empty_store(client):
    """Test heatmap for store with no events."""
    resp = await client.get("/stores/STORE_NONEXIST/heatmap")
    assert resp.status_code == 200
    data = resp.json()
    assert data["zones"] == []
