# Store Intelligence

> End-to-end CCTV-to-Analytics pipeline for Apex Retail — from raw camera footage to live store metrics.

Real-time retail store analytics powered by computer vision. Detects visitors, tracks movement through zones, classifies staff, computes conversion funnels, and detects operational anomalies.

## Quick Start (5 commands)

```bash
# 1. Clone
git clone <repo-url> && cd store-intelligence

# 2. Install Docker Desktop (if not installed)
brew install --cask docker    # Mac — then launch Docker Desktop

# 3. Start the API
docker compose up --build -d

# 4. Verify it's running
curl http://localhost:8000/health

# 5. Provide the CCTV Footage
# Copy your provided CCTV MP4 files into the data/clips/ directory.
# Ensure they are named: CAM 1.mp4, CAM 2.mp4, CAM 3.mp4, CAM 4.mp4, CAM 5.mp4
mkdir -p data/clips
# (Copy your files here)

# 6. Run the detection pipeline (requires Python + deps locally)
pip install -r requirements.txt
bash pipeline/run.sh
```

## Architecture

```
CCTV Clips → Detection Pipeline → Event Stream (.jsonl) → Intelligence API → Live Dashboard
   (5 cams)    (YOLO + BoT-SORT)                           (FastAPI + DuckDB)    (Web UI)
```

| Component | Tech | Purpose |
|-----------|------|---------|
| Detection | YOLOv8 + BoT-SORT | Person detection + multi-object tracking |
| Re-ID | HSV color histograms | Re-entry matching across exit/entry |
| Staff | HSV color + position heuristics | Classify staff vs customer |
| Zones | Ray-casting polygon test | Determine which store zone a person is in |
| API | FastAPI + DuckDB | Event ingestion, real-time analytics |
| Dashboard | HTML + CSS + JS | Live metrics visualization |

## Running the Detection Pipeline

### Prerequisites

- Python 3.11+
- CCTV clips in a directory (default: `./data/clips`)

### Install Dependencies

```bash
pip install -r requirements.txt
```

### Run Pipeline

```bash
# Default: process all clips, emit to data/events/store_events.jsonl
bash pipeline/run.sh

# Custom configuration
CLIPS_DIR="/path/to/clips" \
YOLO_MODEL="yolov8m.pt" \
API_URL="http://localhost:8000" \
bash pipeline/run.sh

# Or run directly with Python
python pipeline/detect.py \
    --clips-dir "/path/to/clips" \
    --store-layout data/raw/store_layout.json \
    --pos-data data/raw/pos_transactions.csv \
    --output data/events/store_events.jsonl \
    --api-url http://localhost:8000 \
    --model yolov8n.pt \
    --skip-frames 3
```

### Pipeline Output

Events are written to `data/events/store_events.jsonl` in the required schema:
```json
{
    "event_id": "uuid-v4",
    "store_id": "STORE_BLR_002",
    "camera_id": "CAM_ENTRY_01",
    "visitor_id": "VIS_c8a2f1",
    "event_type": "ENTRY",
    "timestamp": "2026-04-10T14:22:10Z",
    "zone_id": "ENTRY",
    "dwell_ms": 0,
    "is_staff": false,
    "confidence": 0.91,
    "metadata": {"queue_depth": null, "sku_zone": null, "session_seq": 1}
}
```

## API Endpoints

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/events/ingest` | POST | Ingest batches of up to 500 events |
| `/stores/{id}/metrics` | GET | Unique visitors, conversion rate, avg dwell, queue depth |
| `/stores/{id}/funnel` | GET | Entry → Zone → Billing → Purchase conversion funnel |
| `/stores/{id}/heatmap` | GET | Zone visit frequency + avg dwell (normalised 0-100) |
| `/stores/{id}/anomalies` | GET | Active anomalies: queue spike, conversion drop, dead zone |
| `/health` | GET | Service health + STALE_FEED warnings |

### Example: Ingest Events

```bash
# Ingest events from pipeline output
python -c "
import json, httpx
events = [json.loads(l) for l in open('data/events/store_events.jsonl')]
for i in range(0, len(events), 500):
    batch = events[i:i+500]
    r = httpx.post('http://localhost:8000/events/ingest', json={'events': batch})
    print(f'Batch {i//500+1}: {r.json()}')
"

# Check metrics
curl http://localhost:8000/stores/STORE_BLR_002/metrics | python -m json.tool
curl http://localhost:8000/stores/STORE_BLR_002/funnel | python -m json.tool
curl http://localhost:8000/stores/STORE_BLR_002/heatmap | python -m json.tool
curl http://localhost:8000/stores/STORE_BLR_002/anomalies | python -m json.tool
```

## Live Dashboard

Open `dashboard/index.html` in a browser while the API is running. The dashboard:

- Polls the API every 3 seconds for live KPIs
- Connects via WebSocket for instant event updates
- Shows: visitor count, conversion rate, queue depth, abandonment rate
- Renders: conversion funnel, zone heatmap, anomaly alerts, dwell chart, event feed

**URL**: `file:///path/to/store-intelligence/dashboard/index.html` (or serve via any HTTP server)

## Running Tests

```bash
# Install test dependencies
pip install -r requirements.txt

# Run all tests with coverage
pytest tests/ --cov=app --cov-report=term-missing -v

# Run specific test files
pytest tests/test_ingestion.py -v
pytest tests/test_metrics.py -v
pytest tests/test_funnel.py -v
```

## Docker

```bash
# Build and start
docker compose up --build

# Verify
curl http://localhost:8000/health

# View logs
docker compose logs -f api

# Stop
docker compose down
```

## Project Structure

```
store-intelligence/
├── pipeline/
│   ├── detect.py              # Main detection + tracking script
│   ├── tracker.py             # Re-ID / tracking / session management
│   ├── zones.py               # Zone polygon classification
│   ├── staff_classifier.py    # Staff vs customer classification
│   ├── emit.py                # Event schema + JSONL emission
│   └── run.sh                 # One command to process all clips
├── app/
│   ├── main.py                # FastAPI entrypoint + middleware
│   ├── models.py              # Pydantic event/response schemas
│   ├── database.py            # DuckDB connection management
│   ├── ingestion.py           # POST /events/ingest
│   ├── metrics.py             # GET /stores/{id}/metrics
│   ├── funnel.py              # GET /stores/{id}/funnel
│   ├── heatmap.py             # GET /stores/{id}/heatmap
│   ├── anomalies.py           # GET /stores/{id}/anomalies
│   ├── health.py              # GET /health
│   └── logging_config.py      # structlog setup
├── dashboard/
│   ├── index.html             # Live dashboard UI
│   ├── style.css              # Premium dark-mode styles
│   └── dashboard.js           # Real-time data controller
├── tests/
│   ├── conftest.py            # Shared fixtures + event factories
│   ├── test_ingestion.py      # Ingestion + idempotency tests
│   ├── test_metrics.py        # Metrics + staff exclusion tests
│   ├── test_funnel.py         # Funnel + re-entry dedup tests
│   ├── test_heatmap.py        # Heatmap normalisation tests
│   ├── test_anomalies.py      # Anomaly detection tests
│   ├── test_health.py         # Health + stale feed tests
│   └── test_pipeline.py       # Event schema compliance tests
├── data/
│   ├── raw/
│   │   ├── store_layout.json  # Zone definitions + camera mapping
│   │   └── pos_transactions.csv  # POS transaction data
│   └── events/                # Pipeline output (generated)
├── docs/
│   ├── DESIGN.md              # Architecture + AI-assisted decisions
│   └── CHOICES.md             # 3 key decisions with full reasoning
├── docker-compose.yml
├── Dockerfile
├── requirements.txt
├── requirements-api.txt
└── README.md
```

## Technology Stack

| Layer | Technology | Version |
|-------|-----------|---------|
| Detection | ultralytics (YOLOv8) | ≥8.2.0 |
| Tracking | BoT-SORT (built-in) | — |
| Video | OpenCV | ≥4.8.0 |
| API | FastAPI | ≥0.110.0 |
| Database | DuckDB | ≥1.0.0 |
| Logging | structlog | ≥24.0.0 |
| Testing | pytest + httpx | ≥8.0.0 |
| Container | Docker + Compose | v2 |

## North Star Metric

**Offline Store Conversion Rate** = Visitors who purchased ÷ Total unique visitors

Every component in this pipeline either improves the accuracy of this number (detection layer) or makes it actionable (API layer).
