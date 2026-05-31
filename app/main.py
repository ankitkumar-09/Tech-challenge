"""Store Intelligence API – FastAPI application entry point.

Wires up all routers, middleware, exception handlers, and the
WebSocket endpoint for real-time dashboard updates.
"""

from __future__ import annotations

import json
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import AsyncGenerator

import structlog
from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.database import db
from app.logging_config import get_logger, setup_logging

# Import routers
from app.ingestion import router as ingestion_router
from app.metrics import router as metrics_router
from app.funnel import router as funnel_router
from app.heatmap import router as heatmap_router
from app.anomalies import router as anomalies_router
from app.health import router as health_router

logger = get_logger(__name__)


# ── WebSocket Connection Manager ─────────────────────────────────────────────


class ConnectionManager:
    """Manages WebSocket connections for the live dashboard."""

    def __init__(self) -> None:
        self.active_connections: list[WebSocket] = []

    async def connect(self, websocket: WebSocket) -> None:
        await websocket.accept()
        self.active_connections.append(websocket)
        logger.info("ws.connect", total=len(self.active_connections))

    def disconnect(self, websocket: WebSocket) -> None:
        if websocket in self.active_connections:
            self.active_connections.remove(websocket)
        logger.info("ws.disconnect", total=len(self.active_connections))

    async def broadcast(self, message: str) -> None:
        """Send a message to all connected clients, removing stale ones."""
        stale: list[WebSocket] = []
        for connection in self.active_connections:
            try:
                await connection.send_text(message)
            except Exception:
                stale.append(connection)
        for conn in stale:
            self.disconnect(conn)


ws_manager = ConnectionManager()


# ── Lifespan ─────────────────────────────────────────────────────────────────


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """Application startup/shutdown lifecycle."""
    # Startup
    setup_logging()
    logger.info("app.starting", version="1.0.0")

    app.state.start_time = datetime.now(timezone.utc)
    app.state.ws_manager = ws_manager

    db.init_db()
    logger.info("app.started")

    yield

    # Shutdown
    logger.info("app.stopping")
    db.close()
    logger.info("app.stopped")


# ── Application ──────────────────────────────────────────────────────────────

app = FastAPI(
    title="Store Intelligence API",
    version="1.0.0",
    description=(
        "Real-time retail analytics API powered by CCTV vision events. "
        "Provides visitor metrics, conversion funnels, zone heatmaps, "
        "anomaly detection, and live WebSocket updates."
    ),
    lifespan=lifespan,
)


# ── CORS Middleware ──────────────────────────────────────────────────────────

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ── Request Logging Middleware ───────────────────────────────────────────────


@app.middleware("http")
async def request_logging_middleware(request: Request, call_next):
    """Log every request with trace_id, method, path, latency, and status."""
    trace_id = str(uuid.uuid4())
    start = time.perf_counter()

    # Bind trace_id to structlog context for the duration of the request
    structlog.contextvars.clear_contextvars()
    structlog.contextvars.bind_contextvars(trace_id=trace_id)

    response = await call_next(request)

    latency_ms = round((time.perf_counter() - start) * 1000, 2)
    logger.info(
        "http.request",
        method=request.method,
        path=str(request.url.path),
        status_code=response.status_code,
        latency_ms=latency_ms,
        trace_id=trace_id,
    )

    response.headers["X-Trace-Id"] = trace_id
    return response


# ── Exception Handlers ──────────────────────────────────────────────────────


@app.exception_handler(RuntimeError)
async def database_error_handler(request: Request, exc: RuntimeError) -> JSONResponse:
    """Return 503 for database connectivity issues."""
    logger.error("error.database", error=str(exc), path=str(request.url.path))
    return JSONResponse(
        status_code=503,
        content={
            "error": "service_unavailable",
            "detail": "Database is not available. Please try again later.",
        },
    )


@app.exception_handler(ValueError)
async def validation_error_handler(request: Request, exc: ValueError) -> JSONResponse:
    """Return 422 for business-rule validation failures."""
    logger.warning("error.validation", error=str(exc), path=str(request.url.path))
    return JSONResponse(
        status_code=422,
        content={
            "error": "validation_error",
            "detail": str(exc),
        },
    )


@app.exception_handler(Exception)
async def generic_error_handler(request: Request, exc: Exception) -> JSONResponse:
    """Catch-all: return 500 with structured JSON (no stack traces)."""
    logger.error(
        "error.unhandled",
        error_type=type(exc).__name__,
        error=str(exc),
        path=str(request.url.path),
    )
    return JSONResponse(
        status_code=500,
        content={
            "error": "internal_server_error",
            "detail": "An unexpected error occurred. Please contact support.",
        },
    )


# ── Include Routers ─────────────────────────────────────────────────────────

app.include_router(ingestion_router)
app.include_router(metrics_router)
app.include_router(funnel_router)
app.include_router(heatmap_router)
app.include_router(anomalies_router)
app.include_router(health_router)


# ── Dashboard Static Files ──────────────────────────────────────────────────

_dashboard_dir = Path(__file__).resolve().parent.parent / "dashboard"
if _dashboard_dir.exists():
    from fastapi.staticfiles import StaticFiles

    app.mount("/dashboard", StaticFiles(directory=str(_dashboard_dir), html=True), name="dashboard")


# ── WebSocket Endpoint ──────────────────────────────────────────────────────


@app.websocket("/ws/dashboard")
async def websocket_dashboard(websocket: WebSocket) -> None:
    """WebSocket endpoint for live dashboard updates.

    Clients connect and receive JSON messages whenever new events
    are ingested or metrics change significantly.
    """
    await ws_manager.connect(websocket)
    try:
        while True:
            # Keep the connection alive; handle incoming pings/messages
            data = await websocket.receive_text()
            # Echo back as acknowledgement
            try:
                payload = json.loads(data)
                if payload.get("type") == "ping":
                    await websocket.send_text(
                        json.dumps({"type": "pong", "timestamp": datetime.now(timezone.utc).isoformat()})
                    )
            except (json.JSONDecodeError, KeyError):
                await websocket.send_text(
                    json.dumps({"type": "ack", "received": data})
                )
    except WebSocketDisconnect:
        ws_manager.disconnect(websocket)
    except Exception:
        ws_manager.disconnect(websocket)


# ── Root ─────────────────────────────────────────────────────────────────────


@app.get("/", include_in_schema=False)
async def root() -> dict:
    """Redirect-free root that confirms the API is running."""
    return {
        "service": "Store Intelligence API",
        "version": "1.0.0",
        "docs": "/docs",
        "dashboard": "/dashboard",
    }

