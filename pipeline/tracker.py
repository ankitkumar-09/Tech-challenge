"""
Visitor tracking, session management, and Re-ID for the Store Intelligence
pipeline.

Manages the lifecycle of every visitor from ENTRY to EXIT, including zone
transitions, dwell accumulation, queue tracking, billing-queue abandonment,
and re-entry matching via HSV colour histogram embeddings.
"""

from __future__ import annotations

import logging
import os
import time
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Set, Tuple

import cv2
import numpy as np

from pipeline.emit import EventEmitter
from pipeline.staff_classifier import StaffClassifier
from pipeline.zones import EntryLineDetector, ZoneManager

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_DWELL_EMIT_INTERVAL_MS = 30_000  # emit ZONE_DWELL every 30 s
_QUEUE_ABANDON_WINDOW_S = 300  # 5 minutes
_REENTRY_SIMILARITY = 0.65  # cosine sim threshold for re-ID
_TRACK_LOST_FRAMES = 45  # frames of absence before a track is "lost"
_EMBED_BINS_H = 16
_EMBED_BINS_S = 16
_EMBED_BINS_V = 8
_EMBED_DIM = _EMBED_BINS_H + _EMBED_BINS_S + _EMBED_BINS_V  # 40


# ---------------------------------------------------------------------------
# Visitor ID generator
# ---------------------------------------------------------------------------

import uuid

def generate_visitor_id() -> str:
    """Generate a visitor ID in the format ``VIS_`` + 6 hex characters."""
    return f"VIS_{uuid.uuid4().hex[:6]}"


# ---------------------------------------------------------------------------
# Appearance embedding (HSV colour histogram — lightweight, no model)
# ---------------------------------------------------------------------------

def _extract_embedding(crop: np.ndarray) -> Optional[np.ndarray]:
    """Extract a simple HSV colour histogram feature vector from a crop.

    Returns a 1-D float32 vector of length ``_EMBED_DIM`` or None if the
    crop is too small.
    """
    if crop is None or crop.size == 0:
        return None
    h, w = crop.shape[:2]
    if h < 20 or w < 10:
        return None

    hsv = cv2.cvtColor(crop, cv2.COLOR_BGR2HSV)

    # Focus on torso region (skip head top 15% and legs bottom 30%)
    y_start = int(h * 0.15)
    y_end = int(h * 0.70)
    torso = hsv[y_start:y_end, :]

    if torso.size == 0:
        return None

    hist_h = cv2.calcHist([torso], [0], None, [_EMBED_BINS_H], [0, 180]).flatten()
    hist_s = cv2.calcHist([torso], [1], None, [_EMBED_BINS_S], [0, 256]).flatten()
    hist_v = cv2.calcHist([torso], [2], None, [_EMBED_BINS_V], [0, 256]).flatten()

    vec = np.concatenate([hist_h, hist_s, hist_v]).astype(np.float32)
    norm = np.linalg.norm(vec)
    if norm > 0:
        vec /= norm
    return vec


def _cosine_similarity(a: np.ndarray, b: np.ndarray) -> float:
    """Cosine similarity between two L2-normalised vectors."""
    return float(np.dot(a, b))


# ---------------------------------------------------------------------------
# VisitorSession
# ---------------------------------------------------------------------------

@dataclass
class VisitorSession:
    """State container for a single visitor's in-store session."""

    visitor_id: str
    track_ids: Set[int] = field(default_factory=set)
    entry_time: Optional[datetime] = None
    exit_time: Optional[datetime] = None
    zones_visited: List[str] = field(default_factory=list)
    events: List[Dict[str, Any]] = field(default_factory=list)
    is_staff: bool = False
    staff_confidence: float = 0.5
    embeddings: List[np.ndarray] = field(default_factory=list)

    # Current zone state
    current_zone: Optional[str] = None
    zone_enter_time: Optional[datetime] = None
    # Dwell bookkeeping: zone -> last dwell-emit time
    last_dwell_emit: Dict[str, datetime] = field(default_factory=dict)

    # Queue / billing
    in_billing_zone: bool = False
    billing_enter_time: Optional[datetime] = None

    # Track state
    active: bool = True
    last_seen_frame: int = 0
    camera_id: str = ""

    def add_embedding(self, emb: np.ndarray) -> None:
        """Store embedding, keeping at most 5."""
        self.embeddings.append(emb)
        if len(self.embeddings) > 5:
            self.embeddings = self.embeddings[-5:]

    def mean_embedding(self) -> Optional[np.ndarray]:
        if not self.embeddings:
            return None
        mean = np.mean(self.embeddings, axis=0).astype(np.float32)
        norm = np.linalg.norm(mean)
        if norm > 0:
            mean /= norm
        return mean


# ---------------------------------------------------------------------------
# VisitorTracker
# ---------------------------------------------------------------------------

class VisitorTracker:
    """Orchestrates visitor sessions, zone events, and re-ID across
    the full lifetime of a camera clip.

    Parameters
    ----------
    zone_manager : ZoneManager
        Loaded store-layout zone definitions.
    emitter : EventEmitter
        Event output sink.
    staff_classifier : StaffClassifier
        Staff / customer classifier.
    pos_timestamps : list[datetime]
        Sorted POS transaction timestamps for abandon detection.
    store_id : str
        Store identifier for events.
    """

    def __init__(
        self,
        zone_manager: ZoneManager,
        emitter: EventEmitter,
        staff_classifier: StaffClassifier,
        pos_timestamps: List[datetime],
        store_id: str,
    ) -> None:
        self.zone_manager = zone_manager
        self.emitter = emitter
        self.staff_classifier = staff_classifier
        self.pos_timestamps = pos_timestamps
        self.store_id = store_id

        # Active sessions: track_id -> VisitorSession
        self._track_to_session: Dict[int, VisitorSession] = {}
        # All sessions ever (including exited): visitor_id -> VisitorSession
        self._all_sessions: Dict[str, VisitorSession] = {}
        # Gallery of exited visitors for re-ID: list of (visitor_id, embedding)
        self._gallery: List[Tuple[str, np.ndarray]] = []

        # Entry-line detectors per camera
        self._entry_detectors: Dict[str, EntryLineDetector] = {}

        # Billing zone occupancy count (for queue_depth)
        self._billing_occupants: Set[str] = set()

        # Frame-based track loss detection: track_id -> last_seen_frame
        self._last_seen: Dict[int, int] = {}

    # ---- entry line detector cache --------------------------------------

    def _get_entry_detector(self, camera_id: str) -> EntryLineDetector:
        if camera_id not in self._entry_detectors:
            self._entry_detectors[camera_id] = EntryLineDetector(
                camera_id, self.zone_manager
            )
        return self._entry_detectors[camera_id]

    # ---- queue depth -----------------------------------------------------

    @property
    def queue_depth(self) -> int:
        return len(self._billing_occupants)

    # ---- re-ID matching --------------------------------------------------

    def _try_reentry_match(self, embedding: np.ndarray) -> Optional[str]:
        """Check if *embedding* matches any previously exited visitor."""
        best_sim = 0.0
        best_vid: Optional[str] = None
        for vid, gallery_emb in self._gallery:
            sim = _cosine_similarity(embedding, gallery_emb)
            if sim > best_sim:
                best_sim = sim
                best_vid = vid
        if best_sim >= _REENTRY_SIMILARITY and best_vid is not None:
            return best_vid
        return None

    # ---- POS transaction matching ----------------------------------------

    def _has_pos_near(self, ts: datetime, window_s: float = 300.0) -> bool:
        """Check if there's a POS transaction within *window_s* of *ts*."""
        for txn_ts in self.pos_timestamps:
            if abs((txn_ts - ts).total_seconds()) <= window_s:
                return True
        return False

    # ---- core update method -----------------------------------------------

    def on_track_update(
        self,
        track_id: int,
        bbox: Tuple[float, float, float, float],
        frame: np.ndarray,
        camera_id: str,
        frame_number: int,
        timestamp: datetime,
        confidence: float,
    ) -> List[Dict[str, Any]]:
        """Process one tracking observation and return any generated events.

        Parameters
        ----------
        track_id : int
            Ultralytics BoT-SORT track ID.
        bbox : tuple
            ``(x1, y1, x2, y2)`` bounding box in pixel coords.
        frame : np.ndarray
            Current video frame (BGR).
        camera_id : str
            Which camera produced this frame.
        frame_number : int
            Global frame counter for this clip.
        timestamp : datetime
            Wall-clock time derived from clip offset.
        confidence : float
            Detection confidence from YOLO.

        Returns
        -------
        list[dict]
            Events emitted during this update.
        """
        events: List[Dict[str, Any]] = []
        ts_iso = timestamp.isoformat().replace("+00:00", "Z")

        x1, y1, x2, y2 = bbox
        cx, cy = (x1 + x2) / 2, (y1 + y2) / 2

        # Extract person crop
        h_frame, w_frame = frame.shape[:2]
        crop = frame[
            max(0, int(y1)): min(h_frame, int(y2)),
            max(0, int(x1)): min(w_frame, int(x2)),
        ]
        crop = crop if crop.size > 0 else None

        # Determine zone
        zone_id = self.zone_manager.get_zone(camera_id, cx, cy)

        # Update last-seen
        is_new_track = track_id not in self._last_seen
        self._last_seen[track_id] = frame_number

        # ------------------------------------------------------------------
        # A. Handle new tracks → potential ENTRY or REENTRY
        # ------------------------------------------------------------------
        session = self._track_to_session.get(track_id)

        if session is None:
            # Try re-ID
            embedding = _extract_embedding(crop) if crop is not None else None
            reentry_vid: Optional[str] = None
            if embedding is not None:
                reentry_vid = self._try_reentry_match(embedding)

            if reentry_vid and reentry_vid in self._all_sessions:
                # Re-entry!
                session = self._all_sessions[reentry_vid]
                session.active = True
                session.track_ids.add(track_id)
                session.exit_time = None
                if embedding is not None:
                    session.add_embedding(embedding)
                self._track_to_session[track_id] = session

                ev = self.emitter.emit_reentry(
                    store_id=self.store_id,
                    camera_id=camera_id,
                    visitor_id=session.visitor_id,
                    timestamp=ts_iso,
                    confidence=confidence,
                    is_staff=session.is_staff,
                )
                events.append(ev)
                session.events.append(ev)
                logger.info("REENTRY: %s (track %d)", session.visitor_id, track_id)
            else:
                # Brand-new visitor
                vid = generate_visitor_id()
                session = VisitorSession(
                    visitor_id=vid,
                    entry_time=timestamp,
                    camera_id=camera_id,
                )
                session.track_ids.add(track_id)
                if embedding is not None:
                    session.add_embedding(embedding)

                self._track_to_session[track_id] = session
                self._all_sessions[vid] = session

                # Check entry line crossing for formal ENTRY event
                detector = self._get_entry_detector(camera_id)
                crossing_new = detector.update(track_id, cx, cy)

                # Emit ENTRY if crossing detected or if this camera covers the entry zone
                if crossing_new == "ENTRY" or self.zone_manager.is_in_entry_zone(camera_id, cx, cy):
                    ev = self.emitter.emit_entry(
                        store_id=self.store_id,
                        camera_id=camera_id,
                        visitor_id=vid,
                        timestamp=ts_iso,
                        confidence=confidence,
                    )
                    events.append(ev)
                    session.events.append(ev)
                    logger.debug("ENTRY: %s (track %d)", vid, track_id)

            session.camera_id = camera_id
            session.last_seen_frame = frame_number

        # ------------------------------------------------------------------
        # B. Staff classification
        # ------------------------------------------------------------------
        if zone_id and self.zone_manager.is_billing_zone(zone_id):
            self.staff_classifier.update_billing_time(track_id, 1.0 / 5.0)  # ~0.2s per frame at 5fps

        is_staff, staff_conf = self.staff_classifier.classify(track_id, crop)
        session.is_staff = is_staff
        session.staff_confidence = staff_conf

        # ------------------------------------------------------------------
        # C. Entry line crossing (for existing tracks)
        # ------------------------------------------------------------------
        crossing = None
        if not is_new_track:
            detector = self._get_entry_detector(camera_id)
            crossing = detector.update(track_id, cx, cy)
        if crossing == "ENTRY" and not any(
            e.get("event_type") == "ENTRY" for e in session.events
        ):
            ev = self.emitter.emit_entry(
                store_id=self.store_id,
                camera_id=camera_id,
                visitor_id=session.visitor_id,
                timestamp=ts_iso,
                confidence=confidence,
                is_staff=session.is_staff,
            )
            events.append(ev)
            session.events.append(ev)
        elif crossing == "EXIT":
            events.extend(
                self._handle_exit(session, camera_id, timestamp, ts_iso, confidence)
            )

        # ------------------------------------------------------------------
        # D. Zone transitions & dwell
        # ------------------------------------------------------------------
        prev_zone = session.current_zone

        if zone_id != prev_zone:
            # Zone exit
            if prev_zone is not None:
                dwell_ms = 0
                if session.zone_enter_time:
                    dwell_ms = int(
                        (timestamp - session.zone_enter_time).total_seconds() * 1000
                    )
                sku = self.zone_manager.get_zone_sku_mapping(prev_zone)
                ev = self.emitter.emit_zone_exit(
                    store_id=self.store_id,
                    camera_id=camera_id,
                    visitor_id=session.visitor_id,
                    timestamp=ts_iso,
                    zone_id=prev_zone,
                    dwell_ms=dwell_ms,
                    confidence=confidence,
                    is_staff=session.is_staff,
                    sku_zone=sku,
                )
                events.append(ev)
                session.events.append(ev)

                # Billing zone exit → possible abandon
                if self.zone_manager.is_billing_zone(prev_zone):
                    self._billing_occupants.discard(session.visitor_id)
                    session.in_billing_zone = False
                    events.extend(
                        self._check_billing_abandon(
                            session, camera_id, timestamp, ts_iso, confidence
                        )
                    )

            # Zone enter
            if zone_id is not None:
                session.current_zone = zone_id
                session.zone_enter_time = timestamp
                session.zones_visited.append(zone_id)

                sku = self.zone_manager.get_zone_sku_mapping(zone_id)
                ev = self.emitter.emit_zone_enter(
                    store_id=self.store_id,
                    camera_id=camera_id,
                    visitor_id=session.visitor_id,
                    timestamp=ts_iso,
                    zone_id=zone_id,
                    confidence=confidence,
                    is_staff=session.is_staff,
                    sku_zone=sku,
                )
                events.append(ev)
                session.events.append(ev)

                # Billing zone enter → queue join
                if self.zone_manager.is_billing_zone(zone_id):
                    self._billing_occupants.add(session.visitor_id)
                    session.in_billing_zone = True
                    session.billing_enter_time = timestamp
                    ev = self.emitter.emit_queue_join(
                        store_id=self.store_id,
                        camera_id=camera_id,
                        visitor_id=session.visitor_id,
                        timestamp=ts_iso,
                        confidence=confidence,
                        is_staff=session.is_staff,
                        queue_depth=self.queue_depth,
                    )
                    events.append(ev)
                    session.events.append(ev)
            else:
                session.current_zone = None
                session.zone_enter_time = None

        # Dwell emit (same zone, periodic)
        if zone_id is not None and zone_id == prev_zone and session.zone_enter_time:
            dwell_ms = int((timestamp - session.zone_enter_time).total_seconds() * 1000)
            last_emit = session.last_dwell_emit.get(zone_id)
            if dwell_ms >= _DWELL_EMIT_INTERVAL_MS:
                should_emit = (
                    last_emit is None
                    or (timestamp - last_emit).total_seconds() * 1000
                    >= _DWELL_EMIT_INTERVAL_MS
                )
                if should_emit:
                    sku = self.zone_manager.get_zone_sku_mapping(zone_id)
                    ev = self.emitter.emit_zone_dwell(
                        store_id=self.store_id,
                        camera_id=camera_id,
                        visitor_id=session.visitor_id,
                        timestamp=ts_iso,
                        zone_id=zone_id,
                        dwell_ms=dwell_ms,
                        confidence=confidence,
                        is_staff=session.is_staff,
                        sku_zone=sku,
                    )
                    events.append(ev)
                    session.events.append(ev)
                    session.last_dwell_emit[zone_id] = timestamp

        # Update embedding periodically (every ~50 frames)
        if crop is not None and frame_number % 50 == 0:
            emb = _extract_embedding(crop)
            if emb is not None:
                session.add_embedding(emb)

        session.last_seen_frame = frame_number
        session.camera_id = camera_id
        return events

    # ---- exit handling ----------------------------------------------------

    def _handle_exit(
        self,
        session: VisitorSession,
        camera_id: str,
        timestamp: datetime,
        ts_iso: str,
        confidence: float,
    ) -> List[Dict[str, Any]]:
        """Handle an EXIT event for a visitor."""
        events: List[Dict[str, Any]] = []

        # Close current zone if any
        if session.current_zone is not None:
            dwell_ms = 0
            if session.zone_enter_time:
                dwell_ms = int(
                    (timestamp - session.zone_enter_time).total_seconds() * 1000
                )
            sku = self.zone_manager.get_zone_sku_mapping(session.current_zone)
            ev = self.emitter.emit_zone_exit(
                store_id=self.store_id,
                camera_id=camera_id,
                visitor_id=session.visitor_id,
                timestamp=ts_iso,
                zone_id=session.current_zone,
                dwell_ms=dwell_ms,
                confidence=confidence,
                is_staff=session.is_staff,
                sku_zone=sku,
            )
            events.append(ev)
            session.events.append(ev)
            session.current_zone = None
            session.zone_enter_time = None

        # Total dwell
        total_dwell_ms = 0
        if session.entry_time:
            total_dwell_ms = int(
                (timestamp - session.entry_time).total_seconds() * 1000
            )

        ev = self.emitter.emit_exit(
            store_id=self.store_id,
            camera_id=camera_id,
            visitor_id=session.visitor_id,
            timestamp=ts_iso,
            confidence=confidence,
            is_staff=session.is_staff,
            dwell_ms=total_dwell_ms,
        )
        events.append(ev)
        session.events.append(ev)

        session.exit_time = timestamp
        session.active = False

        # Add to gallery for re-ID
        mean_emb = session.mean_embedding()
        if mean_emb is not None:
            self._gallery.append((session.visitor_id, mean_emb))
            # Keep gallery size manageable
            if len(self._gallery) > 200:
                self._gallery = self._gallery[-200:]

        # Clean billing
        self._billing_occupants.discard(session.visitor_id)

        logger.debug("EXIT: %s", session.visitor_id)
        return events

    # ---- billing abandon detection ----------------------------------------

    def _check_billing_abandon(
        self,
        session: VisitorSession,
        camera_id: str,
        timestamp: datetime,
        ts_iso: str,
        confidence: float,
    ) -> List[Dict[str, Any]]:
        """Check if a visitor who left billing did NOT have a POS transaction."""
        events: List[Dict[str, Any]] = []
        if session.billing_enter_time is None:
            return events

        billing_duration = (timestamp - session.billing_enter_time).total_seconds()
        # Only flag abandon if they were in billing for at least 10s
        if billing_duration < 10:
            return events

        # Check if there's a POS transaction near the billing time window
        ref_time = session.billing_enter_time or timestamp
        if not self._has_pos_near(ref_time, _QUEUE_ABANDON_WINDOW_S):
            ev = self.emitter.emit_queue_abandon(
                store_id=self.store_id,
                camera_id=camera_id,
                visitor_id=session.visitor_id,
                timestamp=ts_iso,
                confidence=min(confidence, 0.75),
                is_staff=session.is_staff,
            )
            events.append(ev)
            session.events.append(ev)
            logger.info("BILLING_QUEUE_ABANDON: %s", session.visitor_id)

        session.billing_enter_time = None
        return events

    # ---- lost-track cleanup -----------------------------------------------

    def check_lost_tracks(
        self,
        current_frame: int,
        camera_id: str,
        timestamp: datetime,
        confidence: float = 0.8,
    ) -> List[Dict[str, Any]]:
        """Identify tracks that haven't been seen recently and emit EXIT
        events for them.

        Should be called once per frame after all track updates.
        """
        events: List[Dict[str, Any]] = []
        ts_iso = timestamp.isoformat().replace("+00:00", "Z")

        lost_track_ids = []
        for tid, last_frame in list(self._last_seen.items()):
            if current_frame - last_frame > _TRACK_LOST_FRAMES:
                lost_track_ids.append(tid)

        for tid in lost_track_ids:
            session = self._track_to_session.get(tid)
            if session and session.active:
                # Check if this track is the *only* active track for the session
                other_active = any(
                    t != tid
                    and t in self._last_seen
                    and current_frame - self._last_seen[t] <= _TRACK_LOST_FRAMES
                    for t in session.track_ids
                )
                if not other_active:
                    events.extend(
                        self._handle_exit(
                            session, camera_id, timestamp, ts_iso, confidence
                        )
                    )

            # Clean up
            self._last_seen.pop(tid, None)
            self._track_to_session.pop(tid, None)
            entry_det = self._entry_detectors.get(camera_id)
            if entry_det:
                entry_det.remove_track(tid)
            self.staff_classifier.remove_track(tid)

        return events

    # ---- end-of-clip cleanup ----------------------------------------------

    def finalize(
        self,
        camera_id: str,
        timestamp: datetime,
        confidence: float = 0.8,
    ) -> List[Dict[str, Any]]:
        """Close all still-active sessions at the end of a clip."""
        events: List[Dict[str, Any]] = []
        ts_iso = timestamp.isoformat().replace("+00:00", "Z")

        for session in list(self._all_sessions.values()):
            if session.active:
                events.extend(
                    self._handle_exit(
                        session, camera_id, timestamp, ts_iso, confidence
                    )
                )

        logger.info(
            "Finalised camera %s: %d total sessions, %d events",
            camera_id,
            len(self._all_sessions),
            self.emitter.total_emitted,
        )
        return events

    # ---- stats ------------------------------------------------------------

    def get_stats(self) -> Dict[str, Any]:
        """Return summary statistics."""
        total = len(self._all_sessions)
        active = sum(1 for s in self._all_sessions.values() if s.active)
        staff = sum(1 for s in self._all_sessions.values() if s.is_staff)
        return {
            "total_sessions": total,
            "active_sessions": active,
            "staff_count": staff,
            "customer_count": total - staff,
            "gallery_size": len(self._gallery),
            "total_events": self.emitter.total_emitted,
        }
