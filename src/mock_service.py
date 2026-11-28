"""
mock_service.py — Self-contained demo "Payment Gateway" microservice.

Endpoints:
  GET /health   → 200 {"status": "ok"}  (or 503 when crashed)
  POST /crash   → Puts the service into a failed state
  POST /recover → Restores the service to a healthy state

Run:
  python src/mock_service.py
  # listens on http://localhost:8001
"""

from __future__ import annotations

import logging
import sys
import time
from pathlib import Path

import uvicorn
from fastapi import FastAPI, Response

# ── Logging ──────────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  [MOCK-SVC]  %(levelname)-8s  %(message)s",
    datefmt="%H:%M:%S",
    stream=sys.stdout,
)
log = logging.getLogger("mock_service")

# ── Application state ─────────────────────────────────────────────────────────
app = FastAPI(title="Payment Gateway (Mock)", version="1.0.0")

_state: dict = {
    "healthy": True,
    "crash_time": None,
    "error_message": None,
}


# ── Endpoints ─────────────────────────────────────────────────────────────────
@app.get("/health")
async def health(response: Response):
    if _state["healthy"]:
        log.info("GET /health → 200 OK")
        return {"status": "ok", "service": "payment-gateway"}
    else:
        response.status_code = 503
        log.warning("GET /health → 503 SERVICE UNAVAILABLE")
        return {
            "status": "error",
            "service": "payment-gateway",
            "error": _state["error_message"],
            "crashed_at": _state["crash_time"],
        }


@app.post("/crash")
async def crash():
    """Simulate a service crash / outage."""
    _state["healthy"] = False
    _state["crash_time"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    _state["error_message"] = (
        "NullPointerException in PaymentProcessor.charge() at line 342: "
        "stripe_client is None — Stripe API key not loaded from vault. "
        "All payment transactions are failing. Revenue impact: ~$12,000/min."
    )
    log.error("💥 SERVICE CRASHED — simulating payment gateway outage")
    log.error("   Error: %s", _state["error_message"])
    return {"status": "crashed", "error": _state["error_message"]}


@app.post("/recover")
async def recover():
    """Restore the service to a healthy state."""
    _state["healthy"] = True
    _state["crash_time"] = None
    _state["error_message"] = None
    log.info("✅ SERVICE RECOVERED — payment gateway is healthy again")
    return {"status": "recovered", "service": "payment-gateway"}


# ── Entrypoint ────────────────────────────────────────────────────────────────
if __name__ == "__main__":
    port = 8001
    log.info("Starting Payment Gateway mock service on http://localhost:%d", port)
    log.info("  POST http://localhost:%d/crash   — to simulate an outage", port)
    log.info("  GET  http://localhost:%d/health  — to check status", port)
    log.info("  POST http://localhost:%d/recover — to restore service", port)
    uvicorn.run(app, host="0.0.0.0", port=port, log_level="warning")
