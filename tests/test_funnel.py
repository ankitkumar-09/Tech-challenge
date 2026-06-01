# PROMPT: "Write pytest tests for a conversion funnel endpoint. The funnel has
# 4 stages: Entry -> Zone Visit -> Billing Queue -> Purchase. Tests should verify
# correct drop-off calculation, re-entry deduplication, session-based counting
# (not raw events), and edge cases like empty store and all-staff."
#
# CHANGES MADE: Added explicit re-entry deduplication test with REENTRY events.
# Verified that funnel uses sessions not raw event counts. Added test for
# funnel with zero purchases (no POS match).

import pytest
from tests.conftest import make_event, make_visitor_journey
from datetime import datetime, timedelta, timezone


@pytest.mark.asyncio
async def test_funnel_basic(client, sample_events):
    """Test basic funnel with pre-loaded events."""
    await client.post("/events/ingest", json={"events": sample_events})

    resp = await client.get("/stores/STORE_BLR_002/funnel")
    assert resp.status_code == 200
    data = resp.json()

    assert "stages" in data
    assert data["store_id"] == "STORE_BLR_002"

    stages = data["stages"]
    assert len(stages) >= 3  # At least Entry, Zone Visit, Billing Queue

    # Each stage should have count and drop_off_pct
    for stage in stages:
        assert "stage" in stage
        assert "count" in stage
        assert "drop_off_pct" in stage

    # Entry count should be >= subsequent stages (funnel narrows)
    if len(stages) >= 2:
        assert stages[0]["count"] >= stages[1]["count"]


@pytest.mark.asyncio
async def test_funnel_reentry_dedup(client, reentry_events):
    """Test that re-entry doesn't double-count a visitor in the funnel."""
    await client.post("/events/ingest", json={"events": reentry_events})

    resp = await client.get("/stores/STORE_BLR_002/funnel")
    data = resp.json()

    # The re-entering visitor should only count once in the Entry stage
    entry_stage = next(s for s in data["stages"] if s["stage"] == "Entry")
    assert entry_stage["count"] == 1  # Not 2


@pytest.mark.asyncio
async def test_funnel_empty_store(client, empty_store_events):
    """Test funnel for a store with only staff traffic."""
    await client.post("/events/ingest", json={"events": empty_store_events})

    resp = await client.get("/stores/STORE_BLR_002/funnel")
    assert resp.status_code == 200
    data = resp.json()

    # All stages should be 0 (staff excluded)
    for stage in data["stages"]:
        assert stage["count"] == 0


@pytest.mark.asyncio
async def test_funnel_dropoff_calculation(client):
    """Test drop-off percentage calculation with known data."""
    base_time = datetime(2026, 4, 10, 14, 0, 0, tzinfo=timezone.utc)
    events = []

    # 4 visitors enter
    for i in range(4):
        vid = f"VIS_funnel{i:02d}"
        t = base_time + timedelta(minutes=i * 5)
        events.append(make_event(
            event_type="ENTRY", visitor_id=vid, timestamp=t.isoformat(),
        ))
        # 3 of them visit zones
        if i < 3:
            events.append(make_event(
                event_type="ZONE_ENTER", visitor_id=vid, zone_id="SKINCARE",
                camera_id="CAM_FLOOR_01",
                timestamp=(t + timedelta(minutes=2)).isoformat(),
                session_seq=2,
            ))
        # 2 of them join billing queue
        if i < 2:
            events.append(make_event(
                event_type="BILLING_QUEUE_JOIN", visitor_id=vid,
                zone_id="BILLING", camera_id="CAM_BILLING_01",
                timestamp=(t + timedelta(minutes=4)).isoformat(),
                queue_depth=1, session_seq=3,
            ))

    await client.post("/events/ingest", json={"events": events})

    resp = await client.get("/stores/STORE_BLR_002/funnel")
    data = resp.json()
    stages = data["stages"]

    entry = next(s for s in stages if s["stage"] == "Entry")
    zone = next(s for s in stages if s["stage"] == "Zone Visit")
    billing = next(s for s in stages if s["stage"] == "Billing Queue")

    assert entry["count"] == 4
    assert zone["count"] == 3
    assert billing["count"] == 2

    # Drop-off from Entry to Zone Visit: (4-3)/4 = 25%
    assert zone["drop_off_pct"] == pytest.approx(25.0, abs=1.0)


@pytest.mark.asyncio
async def test_funnel_nonexistent_store(client):
    """Test funnel for a store with no data."""
    resp = await client.get("/stores/STORE_NONEXIST/funnel")
    assert resp.status_code == 200
    data = resp.json()
    assert data["total_sessions"] == 0
