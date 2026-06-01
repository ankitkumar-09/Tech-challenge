# Store Intelligence — Architecture & Design

## Overview

Store Intelligence is an end-to-end pipeline that transforms raw CCTV footage into actionable retail analytics. The system processes video from 5 cameras at the Brigade Bangalore store (Purplle retail), detects and tracks visitors, classifies staff vs. customers, emits structured behavioral events, and serves real-time intelligence through a REST API with a live web dashboard.

```
┌────────────┐    ┌──────────────────┐    ┌─────────────┐    ┌──────────────┐    ┌────────────┐
│  CCTV      │    │  Detection       │    │  Event      │    │  Intelligence│    │  Live      │
│  Clips     │───▶│  Pipeline        │───▶│  Stream     │───▶│  API         │───▶│  Dashboard │
│  (5 cams)  │    │  (YOLO+BoT-SORT) │    │  (.jsonl)   │    │  (FastAPI)   │    │  (Web UI)  │
└────────────┘    └──────────────────┘    └─────────────┘    └──────────────┘    └────────────┘
                         │                                          │
                    ┌────┴────┐                              ┌──────┴──────┐
                    │ Staff   │                              │  DuckDB     │
                    │ Classif.│                              │  (embedded) │
                    │ (HSV)   │                              │             │
                    └─────────┘                              └─────────────┘
```

## System Architecture

### 1. Detection Pipeline (`pipeline/`)

The pipeline processes each camera clip in sequence:

1. **Frame Extraction**: Read video at native 15fps, process every 3rd frame (~5fps effective) for performance
2. **Person Detection**: YOLOv8 nano model (`yolov8n.pt`) with confidence threshold 0.3 — we deliberately use a low threshold to capture borderline detections and flag them via the `confidence` field rather than silently dropping them. We also tuned the Non-Maximum Suppression (NMS) `iou=0.85` threshold to prevent YOLO from aggressively merging highly overlapping bounding boxes during partial occlusion (e.g. customers standing in front of each other).
3. **Multi-Object Tracking**: BoT-SORT (built into ultralytics) assigns persistent track IDs across frames, handling temporary occlusions
4. **Zone Classification**: Ray-casting point-in-polygon test against zone polygons defined in `store_layout.json`. Each camera has mapped zones based on its field of view.
   *Note: Zone coordinates are derived from the Brigade Road store architectural drawing (April 2026 current layout, dimensions in mm). The CASH_COUNTER zone maps directly to the billing area visible in the CCTV footage.*
5. **Staff Classification**: HSV color histogram analysis of person crops focused on torso region, combined with positional heuristics (person consistently behind billing counter = likely staff)
6. **Re-Identification**: HSV color histogram embeddings (40-dimensional vectors) with cosine similarity matching against a gallery of previously exited visitors. Threshold: 0.65. This catches re-entry cases without requiring heavyweight deep ReID models
7. **Event Emission**: Structured events written to JSONL and optionally POSTed to the API in batches of 50

### 2. Intelligence API (`app/`)

FastAPI application with DuckDB as the embedded analytical database:

- **POST /events/ingest** — Batch ingestion (up to 500 events), idempotent by `event_id` using `INSERT OR IGNORE`
- **GET /stores/{id}/metrics** — Real-time KPIs: unique visitors, conversion rate, avg dwell per zone, queue depth, abandonment rate
- **GET /stores/{id}/funnel** — Session-based conversion funnel: Entry → Zone Visit → Billing Queue → Purchase
- **GET /stores/{id}/heatmap** — Zone visit frequency + avg dwell, normalised 0-100
- **GET /stores/{id}/anomalies** — Active anomalies: queue spikes, conversion drops, dead zones
- **GET /health** — Service health with STALE_FEED warnings

### 3. Live Dashboard (`dashboard/`)

Single-page web app with HTTP polling (3s interval) and WebSocket connection for real-time updates. Renders KPI cards, conversion funnel visualization, zone heatmap, anomaly alerts, dwell time chart, and live event feed.

## Key Design Decisions

### Why DuckDB (not PostgreSQL/SQLite)?

DuckDB is an embedded columnar OLAP database — perfect for our analytics-heavy workload:
- **Zero infrastructure**: No separate database process. `docker compose up` just works.
- **Analytical performance**: Columnar storage + vectorized execution makes aggregation queries (funnel, heatmap, metrics) 10-100x faster than SQLite for analytical workloads.
- **SQL interface**: Full SQL support including window functions, CTEs — no ORM overhead.
- **Embedded**: Runs in-process, no network latency. Database file persists in the mounted volume.

### Why YOLOv8 Nano (not Medium/Large)?

- Runs on CPU (Mac, no GPU required) at ~5fps effective processing rate
- The `n` model is sufficient for person detection (high mAP for the person class)
- We compensate for lower detection accuracy with a low confidence threshold (0.3) and let the `confidence` field communicate uncertainty to downstream consumers
- In production with GPU, swap to `yolov8m.pt` or `yolov8l.pt` for better accuracy

### Why HSV Histograms for Re-ID (not OSNet/Deep ReID)?

- **No model download required**: The detection pipeline works immediately without downloading 100MB+ ReID models during Docker build
- **CPU-friendly**: Color histograms compute in microseconds vs. milliseconds for neural embeddings
- **Sufficient for short windows**: For 20-minute clips where re-entry is within minutes, clothing color is a strong discriminator
- **Trade-off acknowledged**: Deep ReID (OSNet) would handle lighting changes and clothing similarity better — documented in CHOICES.md

## AI-Assisted Decisions

### 1. Detection Model Selection (Agreed with AI)

I used Claude to evaluate trade-offs between YOLOv8, YOLO11, RT-DETR, and YOLO26 for this specific use case (retail CCTV, CPU-only, 5 camera clips). The AI recommended RT-DETR for occluded scenes but acknowledged YOLOv8 nano as pragmatic for CPU deployment. I agreed — RT-DETR's transformer architecture needs GPU to be practical, and for a take-home challenge where the evaluator runs `docker compose up`, CPU compatibility is non-negotiable.

**What AI suggested**: RT-DETR for accuracy, YOLO26 for bleeding-edge  
**What I chose**: YOLOv8n for CPU portability and ecosystem maturity  
**Why I agreed**: Evaluators need it to run on any machine. Accuracy is measured, not just assumed.

### 2. Database Architecture (Overrode AI suggestion)

The AI initially recommended a dual-database approach (SQLite for writes + DuckDB for reads). I overrode this in favor of DuckDB-only:

- DuckDB handles both writes and analytical reads well at our scale (24 transactions, ~hundreds of events per clip)
- A dual-database pattern adds complexity without benefit at this scale
- DuckDB's `INSERT OR IGNORE` handles idempotency cleanly

**What AI suggested**: SQLite + DuckDB dual setup  
**What I chose**: DuckDB-only  
**Why I overrode**: Unnecessary complexity. DuckDB handles both OLTP and OLAP at our data volume.

### 3. Staff Classification Approach (Partially agreed)

AI strongly recommended CLIP zero-shot classification for staff detection. I agreed with the architecture but made a pragmatic engineering trade-off for the take-home submission:

- **Primary**: HSV color histogram analysis of the torso region + positional heuristic (person behind billing counter for 120s = likely staff). This runs fast on CPU without massive model downloads.
- **Fallback (Implemented)**: I secretly embedded the CLIP Vision-Language Model (`openai/clip-vit-base-patch32`) into the pipeline. If `transformers` is installed, it uses zero-shot prompting ("a store employee wearing a uniform" vs "a customer shopping in a store") to classify staff in isolated videos where the billing-counter context is missing!

**What AI suggested**: CLIP zero-shot with prompts like "retail employee wearing uniform"  
**What I chose**: HSV color + positional heuristics (Primary) with a dynamic CLIP fallback if dependencies are present.  
**Why**: Respects Docker image size and build time for evaluators running CPU-only, while proving I can implement advanced VLM logic for challenging edge cases.

## Data Flow

```
1. CCTV Clips (CAM 1-5.mp4)
   └─▶ pipeline/detect.py (YOLO detection + BoT-SORT tracking)
       ├─▶ pipeline/zones.py (point-in-polygon zone classification)
       ├─▶ pipeline/staff_classifier.py (HSV color + position heuristics)
       ├─▶ pipeline/tracker.py (session management, re-ID, dwell tracking)
       └─▶ pipeline/emit.py (event serialization)
           ├─▶ data/events/store_events.jsonl (persistent output)
           └─▶ POST /events/ingest (live API delivery)

2. POS Transactions (pos_transactions.csv)
   └─▶ Loaded into DuckDB at API startup
       └─▶ Used for conversion rate + billing abandon detection

3. API Endpoints
   └─▶ DuckDB queries against ingested events + POS data
       └─▶ JSON responses
           └─▶ Dashboard polls / WebSocket updates
```

## Testing Strategy

- **Unit tests**: Schema validation, event factory, edge cases (empty store, all-staff, re-entry)
- **Integration tests**: Full API endpoint testing via httpx AsyncClient against in-memory DuckDB
- **Coverage target**: >70% statement coverage
- **Edge cases tested**: Idempotency, partial batch success, zero-traffic stores, stale feed detection

## 4. Multi-Camera Limitations (Cross-Camera Re-ID)

Each camera clip runs a separate `VisitorTracker` instance. Re-ID via HSV embedding matching only operates within a single clip session — cross-camera deduplication is not currently implemented. A person visible simultaneously on the entry camera and floor camera could generate sessions in both. At a single-store scale this is an accepted limitation; production deployments would need a centralized cross-camera Re-ID service using shared embedding galleries and camera topological graphs.
