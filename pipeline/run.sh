#!/bin/bash
set -e

echo "============================================"
echo "  Store Intelligence — Detection Pipeline"
echo "============================================"
echo ""

# Configuration (override via environment variables)
CLIPS_DIR="${CLIPS_DIR:-/Users/ankit-s/Desktop/CCTV Footage}"
STORE_LAYOUT="${STORE_LAYOUT:-data/raw/store_layout.json}"
POS_DATA="${POS_DATA:-data/raw/pos_transactions.csv}"
OUTPUT="${OUTPUT:-data/events/store_events.jsonl}"
API_URL="${API_URL:-http://localhost:8000}"
YOLO_MODEL="${YOLO_MODEL:-yolov8n.pt}"
SKIP_FRAMES="${SKIP_FRAMES:-3}"

echo "Configuration:"
echo "  Clips directory: $CLIPS_DIR"
echo "  Store layout:    $STORE_LAYOUT"
echo "  POS data:        $POS_DATA"
echo "  Output:          $OUTPUT"
echo "  API URL:         $API_URL"
echo "  YOLO model:      $YOLO_MODEL"
echo "  Skip frames:     $SKIP_FRAMES"
echo ""

# Check prerequisites
if ! command -v python3 &> /dev/null; then
    echo "ERROR: python3 is required but not found."
    exit 1
fi

# Check clips directory
if [ ! -d "$CLIPS_DIR" ]; then
    echo "ERROR: Clips directory not found: $CLIPS_DIR"
    echo "  Set CLIPS_DIR to the directory containing CCTV MP4 files."
    exit 1
fi

# Check store layout
if [ ! -f "$STORE_LAYOUT" ]; then
    echo "ERROR: Store layout not found: $STORE_LAYOUT"
    exit 1
fi

# Create output directory
mkdir -p "$(dirname "$OUTPUT")"

# Clear previous output
if [ -f "$OUTPUT" ]; then
    echo "Clearing previous output: $OUTPUT"
    rm -f "$OUTPUT"
fi

echo ""
echo "Starting detection pipeline..."
echo "--------------------------------------------"

PYTHONPATH="." python3 pipeline/detect.py \
    --clips-dir "$CLIPS_DIR" \
    --store-layout "$STORE_LAYOUT" \
    --pos-data "$POS_DATA" \
    --output "$OUTPUT" \
    --api-url "$API_URL" \
    --model "$YOLO_MODEL" \
    --skip-frames "$SKIP_FRAMES"

echo ""
echo "--------------------------------------------"
echo "Pipeline complete."
echo ""

# Show output stats
if [ -f "$OUTPUT" ]; then
    EVENT_COUNT=$(wc -l < "$OUTPUT" | tr -d ' ')
    echo "Events emitted: $EVENT_COUNT"
    echo "Output file:    $OUTPUT"
    echo ""
    echo "Sample events (first 3):"
    head -3 "$OUTPUT" | python3 -m json.tool 2>/dev/null || head -3 "$OUTPUT"
fi

echo ""
echo "To ingest events into the API:"
echo "  curl -X POST http://localhost:8000/events/ingest \\"
echo "    -H 'Content-Type: application/json' \\"
echo "    -d @data/events/batch.json"
echo ""
echo "To view metrics:"
echo "  curl http://localhost:8000/stores/STORE_BLR_002/metrics"
