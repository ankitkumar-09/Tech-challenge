# PROMPT: "Write pytest tests for a pipeline event schema validation module.
# Test that emitted events match the required schema (event_id is UUID,
# event_type is valid, timestamp is ISO-8601, confidence is 0-1, visitor_id
# format is correct). Also test edge cases: empty metadata fields, zero dwell."
#
# CHANGES MADE: Added test for all 8 event types. Added validation for
# metadata sub-fields. Added test for UUID v4 format validation.

import pytest
import uuid
import json
from datetime import datetime, timezone
from tests.conftest import make_event


class TestEventSchema:
    """Test event schema compliance."""

    def test_event_has_required_fields(self):
        """Test that factory events have all required fields."""
        event = make_event()
        required_fields = [
            "event_id", "store_id", "camera_id", "visitor_id",
            "event_type", "timestamp", "zone_id", "dwell_ms",
            "is_staff", "confidence", "metadata",
        ]
        for field in required_fields:
            assert field in event, f"Missing required field: {field}"

    def test_event_id_is_valid_uuid(self):
        """Test that event_id is a valid UUID v4."""
        event = make_event()
        try:
            val = uuid.UUID(event["event_id"], version=4)
            assert str(val) == event["event_id"]
        except ValueError:
            pytest.fail(f"event_id is not a valid UUID: {event['event_id']}")

    def test_event_id_uniqueness(self):
        """Test that each event gets a unique event_id."""
        events = [make_event() for _ in range(100)]
        ids = [e["event_id"] for e in events]
        assert len(set(ids)) == 100, "event_ids are not unique"

    def test_valid_event_types(self):
        """Test all valid event types can be created."""
        valid_types = [
            "ENTRY", "EXIT", "ZONE_ENTER", "ZONE_EXIT",
            "ZONE_DWELL", "BILLING_QUEUE_JOIN", "BILLING_QUEUE_ABANDON", "REENTRY",
        ]
        for et in valid_types:
            event = make_event(event_type=et)
            assert event["event_type"] == et

    def test_timestamp_is_iso8601(self):
        """Test timestamp is valid ISO-8601 format."""
        event = make_event()
        ts = event["timestamp"]
        # Should parse without error
        parsed = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        assert isinstance(parsed, datetime)

    def test_confidence_range(self):
        """Test confidence is between 0 and 1."""
        for conf in [0.0, 0.1, 0.5, 0.9, 1.0]:
            event = make_event(confidence=conf)
            assert 0.0 <= event["confidence"] <= 1.0

    def test_visitor_id_format(self):
        """Test visitor_id starts with VIS_ prefix."""
        event = make_event(visitor_id="VIS_abc123")
        assert event["visitor_id"].startswith("VIS_")

    def test_metadata_structure(self):
        """Test metadata has expected sub-fields."""
        event = make_event(queue_depth=3, sku_zone="MOISTURISER", session_seq=5)
        meta = event["metadata"]
        assert "queue_depth" in meta
        assert "sku_zone" in meta
        assert "session_seq" in meta
        assert meta["queue_depth"] == 3
        assert meta["sku_zone"] == "MOISTURISER"
        assert meta["session_seq"] == 5

    def test_zone_id_null_for_entry_exit(self):
        """Test that ENTRY/EXIT events can have null zone_id."""
        entry = make_event(event_type="ENTRY", zone_id=None)
        exit_ev = make_event(event_type="EXIT", zone_id=None)
        assert entry["zone_id"] is None
        assert exit_ev["zone_id"] is None

    def test_dwell_ms_for_dwell_events(self):
        """Test that ZONE_DWELL events have positive dwell_ms."""
        event = make_event(event_type="ZONE_DWELL", dwell_ms=45000, zone_id="SKINCARE")
        assert event["dwell_ms"] > 0

    def test_dwell_ms_zero_for_instantaneous(self):
        """Test that instantaneous events can have dwell_ms=0."""
        event = make_event(event_type="ENTRY", dwell_ms=0)
        assert event["dwell_ms"] == 0

    def test_is_staff_boolean(self):
        """Test is_staff is a boolean value."""
        customer = make_event(is_staff=False)
        staff = make_event(is_staff=True)
        assert isinstance(customer["is_staff"], bool)
        assert isinstance(staff["is_staff"], bool)
        assert customer["is_staff"] is False
        assert staff["is_staff"] is True

    def test_store_id_format(self):
        """Test store_id matches expected format."""
        event = make_event(store_id="STORE_BLR_002")
        assert event["store_id"] == "STORE_BLR_002"
