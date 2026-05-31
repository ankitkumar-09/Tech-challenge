#!/usr/bin/env python3
"""
Store Intelligence — Main Detection Pipeline

Processes CCTV clips through YOLO person detection + BoT-SORT tracking,
classifies staff/customer, tracks zone transitions, and emits structured
behavioral events to JSONL and optionally to the Intelligence API.

Usage:
    python pipeline/detect.py \
        --clips-dir "/path/to/clips" \
        --store-layout data/raw/store_layout.json \
        --pos-data data/raw/pos_transactions.csv \
        --output data/events/store_events.jsonl \
        --api-url http://localhost:8000
"""

from __future__ import annotations

import argparse
import csv
import logging
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional

import cv2
import numpy as np

from pipeline.emit import EventEmitter
from pipeline.staff_classifier import StaffClassifier
from pipeline.tracker import VisitorTracker
from pipeline.zones import ZoneManager

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("pipeline.detect")


# ---------------------------------------------------------------------------
# POS data loader
# ---------------------------------------------------------------------------

def load_pos_timestamps(pos_path: str) -> List[datetime]:
    """Load POS transaction timestamps from CSV (sorted)."""
    timestamps: List[datetime] = []
    try:
        with open(pos_path, "r") as fh:
            reader = csv.DictReader(fh)
            for row in reader:
                ts_str = row.get("timestamp", "").strip()
                if ts_str:
                    try:
                        if ts_str.endswith("Z"):
                            ts_str = ts_str[:-1] + "+00:00"
                        dt = datetime.fromisoformat(ts_str)
                        if dt.tzinfo is None:
                            dt = dt.replace(tzinfo=timezone.utc)
                        timestamps.append(dt)
                    except ValueError:
                        pass
    except FileNotFoundError:
        logger.warning("POS file not found: %s", pos_path)
    timestamps.sort()
    logger.info("Loaded %d POS transaction timestamps", len(timestamps))
    return timestamps


# ---------------------------------------------------------------------------
# YOLO model loader
# ---------------------------------------------------------------------------

def load_model(model_name: str = "yolov8n.pt"):
    """Load YOLO model. Falls back to smaller models if needed."""
    try:
        from ultralytics import YOLO
    except ImportError:
        logger.error(
            "ultralytics not installed. Install with: pip install ultralytics"
        )
        sys.exit(1)

    preferred_models = [model_name, "yolov8n.pt", "yolov8s.pt"]
    for name in preferred_models:
        try:
            model = YOLO(name)
            logger.info("Loaded model: %s", name)
            return model
        except Exception as exc:
            logger.warning("Could not load %s: %s", name, exc)

    logger.error("No YOLO model could be loaded")
    sys.exit(1)


# ---------------------------------------------------------------------------
# Single-clip processor
# ---------------------------------------------------------------------------

def process_clip(
    clip_path: str,
    camera_id: str,
    zone_manager: ZoneManager,
    emitter: EventEmitter,
    staff_classifier: StaffClassifier,
    pos_timestamps: List[datetime],
    store_id: str,
    clip_start_time: datetime,
    model,
    process_every_n: int = 3,
    max_frames: Optional[int] = None,
) -> Dict:
    """Process a single CCTV clip and emit events.

    Parameters
    ----------
    clip_path : str
        Path to the MP4 clip.
    camera_id : str
        Camera identifier from store_layout.json.
    zone_manager : ZoneManager
        Zone polygon manager.
    emitter : EventEmitter
        Event output sink.
    staff_classifier : StaffClassifier
        Staff/customer classifier.
    pos_timestamps : list[datetime]
        Sorted POS timestamps for billing-abandon detection.
    store_id : str
        Store identifier.
    clip_start_time : datetime
        Wall-clock time corresponding to frame 0.
    model
        Loaded YOLO model.
    process_every_n : int
        Process every Nth frame (e.g., 3 → 5fps from 15fps source).
    max_frames : int | None
        Optional frame limit for debugging.

    Returns
    -------
    dict
        Processing statistics.
    """
    logger.info(
        "Processing clip: %s (camera: %s, start: %s)",
        clip_path, camera_id, clip_start_time.isoformat(),
    )

    cap = cv2.VideoCapture(clip_path)
    if not cap.isOpened():
        logger.error("Could not open video: %s", clip_path)
        return {"error": f"Could not open {clip_path}"}

    fps = cap.get(cv2.CAP_PROP_FPS) or 15.0
    total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    logger.info(
        "Video: %.1f fps, %d total frames (%.1f min)",
        fps, total_frames, total_frames / fps / 60,
    )

    tracker = VisitorTracker(
        zone_manager=zone_manager,
        emitter=emitter,
        staff_classifier=staff_classifier,
        pos_timestamps=pos_timestamps,
        store_id=store_id,
    )

    frame_idx = 0
    processed = 0
    total_events = 0
    start_wall = time.time()

    while True:
        ret, frame = cap.read()
        if not ret:
            break

        if max_frames and frame_idx >= max_frames:
            break

        frame_idx += 1

        # Skip frames for performance (process every Nth)
        if frame_idx % process_every_n != 0:
            continue

        # Calculate timestamp for this frame
        seconds_offset = frame_idx / fps
        timestamp = clip_start_time + timedelta(seconds=seconds_offset)

        # Run YOLO detection + tracking
        try:
            results = model.track(
                frame,
                persist=True,
                tracker="botsort.yaml",
                classes=[0],  # Person class only
                conf=0.3,     # Low threshold — we flag low confidence, not suppress
                iou=0.85,     # High NMS threshold to separate occluded/overlapping people
                verbose=False,
            )
        except Exception as exc:
            logger.debug("Track error frame %d: %s", frame_idx, exc)
            continue

        # Process detections
        if results and len(results) > 0:
            result = results[0]
            if result.boxes is not None and result.boxes.id is not None:
                boxes = result.boxes.xyxy.cpu().numpy()
                track_ids = result.boxes.id.cpu().numpy().astype(int)
                confidences = result.boxes.conf.cpu().numpy()

                for bbox, tid, conf in zip(boxes, track_ids, confidences):
                    events = tracker.on_track_update(
                        track_id=int(tid),
                        bbox=tuple(bbox),
                        frame=frame,
                        camera_id=camera_id,
                        frame_number=frame_idx,
                        timestamp=timestamp,
                        confidence=float(conf),
                    )
                    total_events += len(events)

        # Check for lost tracks
        lost_events = tracker.check_lost_tracks(
            current_frame=frame_idx,
            camera_id=camera_id,
            timestamp=timestamp,
        )
        total_events += len(lost_events)

        processed += 1

        # Progress logging
        if processed % 100 == 0:
            elapsed = time.time() - start_wall
            pct = frame_idx / max(total_frames, 1) * 100
            fps_actual = processed / max(elapsed, 0.01)
            stats = tracker.get_stats()
            logger.info(
                "Progress: %.1f%% | %d frames | %.1f fps | "
                "sessions: %d (staff: %d) | events: %d",
                pct, processed, fps_actual,
                stats["total_sessions"], stats["staff_count"],
                total_events,
            )

    # Finalize: close all open sessions
    final_timestamp = clip_start_time + timedelta(seconds=frame_idx / fps)
    final_events = tracker.finalize(
        camera_id=camera_id,
        timestamp=final_timestamp,
    )
    total_events += len(final_events)

    cap.release()
    emitter.flush()

    elapsed = time.time() - start_wall
    stats = tracker.get_stats()
    logger.info(
        "Completed %s: %d frames in %.1fs (%.1f fps) | "
        "%d sessions | %d events",
        camera_id, processed, elapsed,
        processed / max(elapsed, 0.01),
        stats["total_sessions"], total_events,
    )

    return {
        "camera_id": camera_id,
        "frames_processed": processed,
        "total_frames": total_frames,
        "wall_time_s": round(elapsed, 1),
        "events_emitted": total_events,
        **stats,
    }


# ---------------------------------------------------------------------------
# Main orchestrator
# ---------------------------------------------------------------------------

def process_all_clips(
    clips_dir: str,
    store_layout: str,
    pos_data: str,
    output: str,
    api_url: Optional[str] = None,
    model_name: str = "yolov8n.pt",
    process_every_n: int = 3,
    max_frames: Optional[int] = None,
) -> List[Dict]:
    """Process all CCTV clips defined in the store layout.

    Parameters
    ----------
    clips_dir : str
        Directory containing CCTV clip files.
    store_layout : str
        Path to store_layout.json.
    pos_data : str
        Path to pos_transactions.csv.
    output : str
        Output JSONL file path.
    api_url : str | None
        API base URL for live event delivery.
    model_name : str
        YOLO model to use.
    process_every_n : int
        Frame skip factor.
    max_frames : int | None
        Maximum frames per clip (for debugging).

    Returns
    -------
    list[dict]
        Statistics per camera.
    """
    logger.info("=" * 60)
    logger.info("Store Intelligence — Detection Pipeline")
    logger.info("=" * 60)

    # Load store layout
    zone_manager = ZoneManager(store_layout)
    store_id = zone_manager.store_id
    logger.info("Store: %s", store_id)

    # Load POS data
    pos_timestamps = load_pos_timestamps(pos_data)

    # Initialize emitter
    emitter = EventEmitter(
        output_path=output,
        api_url=api_url,
        batch_size=50,
    )

    # Initialize staff classifier
    staff_classifier = StaffClassifier()

    # Load YOLO model
    model = load_model(model_name)

    # Determine clip start times
    # Default: use earliest POS timestamp minus 2 hours as base
    if pos_timestamps:
        base_time = pos_timestamps[0] - timedelta(hours=2)
    else:
        base_time = datetime(2026, 4, 10, 10, 0, 0, tzinfo=timezone.utc)

    # Process each camera
    results = []
    camera_ids = zone_manager.get_camera_ids()
    logger.info("Cameras to process: %s", camera_ids)

    for i, camera_id in enumerate(camera_ids):
        clip_file = zone_manager.clip_file_for_camera(camera_id)
        if not clip_file:
            logger.warning("No clip file for camera %s — skipping", camera_id)
            continue

        clip_path = os.path.join(clips_dir, clip_file)
        if not os.path.exists(clip_path):
            logger.warning("Clip not found: %s — skipping", clip_path)
            continue

        # Stagger start times (20 min per camera angle based on challenge spec)
        clip_start = base_time + timedelta(minutes=20 * i)

        stats = process_clip(
            clip_path=clip_path,
            camera_id=camera_id,
            zone_manager=zone_manager,
            emitter=emitter,
            staff_classifier=staff_classifier,
            pos_timestamps=pos_timestamps,
            store_id=store_id,
            clip_start_time=clip_start,
            model=model,
            process_every_n=process_every_n,
            max_frames=max_frames,
        )
        results.append(stats)

    # Final flush
    emitter.flush()

    # Summary
    logger.info("=" * 60)
    logger.info("Pipeline Complete")
    logger.info("-" * 60)
    total_events = sum(r.get("events_emitted", 0) for r in results)
    total_sessions = sum(r.get("total_sessions", 0) for r in results)
    logger.info("Total events emitted: %d", total_events)
    logger.info("Total visitor sessions: %d", total_sessions)
    logger.info("Output: %s", output)
    logger.info("=" * 60)

    return results


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="Store Intelligence CCTV Detection Pipeline"
    )
    parser.add_argument(
        "--clips-dir",
        default=os.environ.get("CLIPS_DIR", "/Users/ankit-s/Desktop/CCTV Footage"),
        help="Directory containing CCTV clip files",
    )
    parser.add_argument(
        "--store-layout",
        default=os.environ.get("STORE_LAYOUT", "data/raw/store_layout.json"),
        help="Path to store_layout.json",
    )
    parser.add_argument(
        "--pos-data",
        default=os.environ.get("POS_DATA", "data/raw/pos_transactions.csv"),
        help="Path to pos_transactions.csv",
    )
    parser.add_argument(
        "--output",
        default=os.environ.get("OUTPUT", "data/events/store_events.jsonl"),
        help="Output JSONL file for events",
    )
    parser.add_argument(
        "--api-url",
        default=os.environ.get("API_URL"),
        help="Optional API URL for live event delivery",
    )
    parser.add_argument(
        "--model",
        default=os.environ.get("YOLO_MODEL", "yolov8n.pt"),
        help="YOLO model name (e.g., yolov8n.pt, yolov8m.pt)",
    )
    parser.add_argument(
        "--skip-frames",
        type=int,
        default=int(os.environ.get("SKIP_FRAMES", "3")),
        help="Process every Nth frame (default: 3 for ~5fps from 15fps)",
    )
    parser.add_argument(
        "--max-frames",
        type=int,
        default=None,
        help="Maximum frames per clip (for debugging)",
    )

    args = parser.parse_args()

    process_all_clips(
        clips_dir=args.clips_dir,
        store_layout=args.store_layout,
        pos_data=args.pos_data,
        output=args.output,
        api_url=args.api_url,
        model_name=args.model,
        process_every_n=args.skip_frames,
        max_frames=args.max_frames,
    )


if __name__ == "__main__":
    main()
