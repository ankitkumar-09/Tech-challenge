# PROMPT: "Generate pytest fixtures for a FastAPI Store Intelligence API that uses
# DuckDB as an embedded database. I need: an in-memory DuckDB test database,
# an async test client using httpx ASGITransport, sample event data covering
# all 8 event types, and a fixture that pre-loads POS transactions.
# The API uses structlog and has endpoints for ingestion, metrics, funnel,
# heatmap, anomalies, and health."
#
# CHANGES MADE: Adapted the fixture to match our actual app structure. Added
# edge case fixtures (empty store, all-staff, zero purchases, re-entry scenario).
# Changed DuckDB init to use our actual schema. Added event factory helper
# for generating test events with randomized but valid data.
# Fixed client fixture to properly initialize the database via app lifespan.

import os
import sys
import json
import uuid
import pytest
import pytest_asyncio
import duckdb
from datetime import datetime, timedelta, timezone
from typing import Generator

# Set test environment before imports
os.environ["ENV"] = "test"
os.environ["DB_PATH"] = ":memory:"

from httpx import AsyncClient, ASGITransport


def make_event(
    event_type: str = "ENTRY",
    store_id: str = "STORE_BLR_002",
    camera_id: str = "CAM_ENTRY_01",
    visitor_id: str = None,
    zone_id: str = None,
    dwell_ms: int = 0,
    is_staff: bool = False,
    confidence: float = 0.92,
    timestamp: str = None,
    queue_depth: int = None,
    sku_zone: str = None,
    session_seq: int = 1,
    event_id: str = None,
):
    """Factory function to create a valid event dict for testing."""
    return {
        "event_id": event_id or str(uuid.uuid4()),
        "store_id": store_id,
        "camera_id": camera_id,
        "visitor_id": visitor_id or f"VIS_{uuid.uuid4().hex[:6]}",
        "event_type": event_type,
        "timestamp": timestamp or datetime.now(timezone.utc).isoformat(),
        "zone_id": zone_id,
        "dwell_ms": dwell_ms,
        "is_staff": is_staff,
        "confidence": confidence,
        "metadata": {
            "queue_depth": queue_depth,
            "sku_zone": sku_zone,
            "session_seq": session_seq,
        },
    }


def make_visitor_journey(
    visitor_id: str = None,
    store_id: str = "STORE_BLR_002",
    is_staff: bool = False,
    zones: list[str] = None,
    include_billing: bool = False,
    include_exit: bool = True,
    base_time: datetime = None,
):
    """Generate a full visitor journey (entry -> zone visits -> optional billing -> exit)."""
    visitor_id = visitor_id or f"VIS_{uuid.uuid4().hex[:6]}"
    base_time = base_time or datetime.now(timezone.utc)
    zones = zones or ["SKINCARE", "MAKEUP"]
    events = []
    seq = 1

    # Entry
    events.append(make_event(
        event_type="ENTRY",
        store_id=store_id,
        visitor_id=visitor_id,
        is_staff=is_staff,
        timestamp=(base_time).isoformat(),
        session_seq=seq,
    ))
    seq += 1

    # Zone visits
    for i, zone in enumerate(zones):
        zone_enter_time = base_time + timedelta(minutes=2 * (i + 1))
        events.append(make_event(
            event_type="ZONE_ENTER",
            store_id=store_id,
            camera_id="CAM_FLOOR_01",
            visitor_id=visitor_id,
            zone_id=zone,
            is_staff=is_staff,
            timestamp=zone_enter_time.isoformat(),
            session_seq=seq,
        ))
        seq += 1

        # Dwell
        events.append(make_event(
            event_type="ZONE_DWELL",
            store_id=store_id,
            camera_id="CAM_FLOOR_01",
            visitor_id=visitor_id,
            zone_id=zone,
            dwell_ms=45000,
            is_staff=is_staff,
            timestamp=(zone_enter_time + timedelta(seconds=30)).isoformat(),
            sku_zone=zone,
            session_seq=seq,
        ))
        seq += 1

        # Zone exit
        events.append(make_event(
            event_type="ZONE_EXIT",
            store_id=store_id,
            camera_id="CAM_FLOOR_01",
            visitor_id=visitor_id,
            zone_id=zone,
            is_staff=is_staff,
            timestamp=(zone_enter_time + timedelta(minutes=1)).isoformat(),
            session_seq=seq,
        ))
        seq += 1

    # Billing
    if include_billing:
        billing_time = base_time + timedelta(minutes=2 * (len(zones) + 1))
        events.append(make_event(
            event_type="BILLING_QUEUE_JOIN",
            store_id=store_id,
            camera_id="CAM_BILLING_01",
            visitor_id=visitor_id,
            zone_id="BILLING",
            is_staff=is_staff,
            timestamp=billing_time.isoformat(),
            queue_depth=2,
            session_seq=seq,
        ))
        seq += 1

    # Exit
    if include_exit:
        exit_time = base_time + timedelta(minutes=2 * (len(zones) + 2))
        events.append(make_event(
            event_type="EXIT",
            store_id=store_id,
            visitor_id=visitor_id,
            is_staff=is_staff,
            timestamp=exit_time.isoformat(),
            session_seq=seq,
        ))

    return events


@pytest.fixture
def sample_events():
    """A batch of well-formed events for testing."""
    base_time = datetime(2026, 4, 10, 14, 0, 0, tzinfo=timezone.utc)
    events = []

    # Visitor 1: full journey with billing
    events.extend(make_visitor_journey(
        visitor_id="VIS_aaa001",
        zones=["SKINCARE", "MAKEUP"],
        include_billing=True,
        base_time=base_time,
    ))

    # Visitor 2: browse only, no billing
    events.extend(make_visitor_journey(
        visitor_id="VIS_bbb002",
        zones=["HAIR_CARE"],
        include_billing=False,
        base_time=base_time + timedelta(minutes=5),
    ))

    # Visitor 3: staff member
    events.extend(make_visitor_journey(
        visitor_id="VIS_ccc003",
        zones=["SKINCARE", "MAKEUP", "BILLING"],
        is_staff=True,
        base_time=base_time + timedelta(minutes=10),
    ))

    return events


@pytest.fixture
def empty_store_events():
    """Events for a store with zero customer traffic (only staff)."""
    base_time = datetime(2026, 4, 10, 14, 0, 0, tzinfo=timezone.utc)
    return make_visitor_journey(
        visitor_id="VIS_staff1",
        is_staff=True,
        zones=["SKINCARE"],
        base_time=base_time,
    )


@pytest.fixture
def reentry_events():
    """Events for a visitor who exits and re-enters."""
    base_time = datetime(2026, 4, 10, 14, 0, 0, tzinfo=timezone.utc)
    vid = "VIS_reenter"
    events = []

    # First visit
    events.extend(make_visitor_journey(
        visitor_id=vid,
        zones=["SKINCARE"],
        include_exit=True,
        base_time=base_time,
    ))

    # Re-entry
    reentry_time = base_time + timedelta(minutes=20)
    events.append(make_event(
        event_type="REENTRY",
        visitor_id=vid,
        timestamp=reentry_time.isoformat(),
        session_seq=10,
    ))

    # Second visit zone
    events.append(make_event(
        event_type="ZONE_ENTER",
        camera_id="CAM_FLOOR_01",
        visitor_id=vid,
        zone_id="MAKEUP",
        timestamp=(reentry_time + timedelta(minutes=2)).isoformat(),
        session_seq=11,
    ))

    # Final exit
    events.append(make_event(
        event_type="EXIT",
        visitor_id=vid,
        timestamp=(reentry_time + timedelta(minutes=10)).isoformat(),
        session_seq=12,
    ))

    return events


@pytest.fixture
def pos_transactions():
    """Sample POS transactions for testing conversion rate."""
    return [
        {
            "store_id": "STORE_BLR_002",
            "transaction_id": "TXN_00001",
            "timestamp": "2026-04-10T14:10:00Z",
            "basket_value_inr": 1240.00,
        },
        {
            "store_id": "STORE_BLR_002",
            "transaction_id": "TXN_00002",
            "timestamp": "2026-04-10T14:25:00Z",
            "basket_value_inr": 680.00,
        },
    ]


@pytest_asyncio.fixture
async def client():
    """Async test client for the FastAPI app with proper lifespan management."""
    # Reset the database singleton for each test
    from app.database import db

    # Close any existing connection
    db.close()
    # Force in-memory DB for testing
    db._db_path = ":memory:"

    from app.main import app
    from app.logging_config import setup_logging

    # Set up logging and init DB manually (since ASGITransport doesn't trigger lifespan)
    setup_logging()
    db.init_db()

    # Clear events table to isolate each test
    conn = db.get_write_connection()
    conn.execute("DELETE FROM events")

    # Set start_time on app state for health endpoint uptime calc
    from datetime import datetime, timezone
    app.state.start_time = datetime.now(timezone.utc)

    try:
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
        ) as ac:
            yield ac
    finally:
        # Clean up events for next test
        try:
            conn = db.get_write_connection()
            conn.execute("DELETE FROM events")
        except Exception:
            pass
        db.close()
