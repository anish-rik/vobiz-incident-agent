"""
watchdog.py — Polls the mock Payment Gateway service and fires trigger_call.py
              automatically when /health returns a non-200 response.

Usage:
  python src/watchdog.py                   # poll every 3 seconds (default)
  python src/watchdog.py --interval 5      # custom poll interval in seconds
  python src/watchdog.py --simulate        # pass --simulate flag to trigger_call

The watchdog fires trigger_call.py ONCE per outage (until the service recovers),
so the on-call engineer is not spammed with repeated calls.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import subprocess
import sys
from pathlib import Path

import httpx
from dotenv import load_dotenv

# ── Environment ───────────────────────────────────────────────────────────────
load_dotenv(Path(__file__).parent.parent / ".env")

TARGET_SERVICE_URL: str = os.getenv("TARGET_SERVICE_URL", "http://localhost:8001")

# ── Logging ───────────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  [WATCHDOG]  %(levelname)-8s  %(message)s",
    datefmt="%H:%M:%S",
    stream=sys.stdout,
)
log = logging.getLogger("vobiz.watchdog")

# ── Watchdog loop ─────────────────────────────────────────────────────────────
TRIGGER_SCRIPT: Path = Path(__file__).parent / "trigger_call.py"


async def poll_once(client: httpx.AsyncClient, url: str) -> tuple[bool, str]:
    """Return (is_healthy, error_detail)."""
    try:
        resp = await client.get(url, timeout=5.0)
        if resp.status_code == 200:
            return True, ""
        data = resp.json()
        error = data.get("error", f"HTTP {resp.status_code}")
        return False, error
    except httpx.ConnectError:
        return False, f"Connection refused — is mock_service.py running on {url}?"
    except Exception as exc:  # noqa: BLE001
        return False, str(exc)


def fire_trigger(simulate: bool, error_summary: str) -> None:
    """Launch trigger_call.py as a subprocess (non-blocking)."""
    cmd = [sys.executable, str(TRIGGER_SCRIPT)]
    if simulate:
        cmd.append("--simulate")
    if error_summary:
        cmd.extend(["--summary", error_summary])
    log.info("🚨 Firing trigger_call.py: %s", " ".join(cmd))
    # Fire-and-forget; watchdog keeps running
    subprocess.Popen(cmd, cwd=str(TRIGGER_SCRIPT.parent.parent))


async def run_watchdog(interval: int, simulate: bool) -> None:
    health_url = f"{TARGET_SERVICE_URL}/health"
    log.info("Watchdog started — polling %s every %ds", health_url, interval)
    log.info("  Press Ctrl+C to stop.")

    incident_active = False

    # One shared client for the whole watchdog run; closed on exit/Ctrl+C.
    async with httpx.AsyncClient(timeout=5.0) as client:
        while True:
            is_healthy, error = await poll_once(client, health_url)

            if is_healthy:
                if incident_active:
                    log.info("✅ Service recovered — incident cleared.")
                    incident_active = False
                else:
                    log.info("💚 Health check OK")
            else:
                if not incident_active:
                    log.error("💥 INCIDENT DETECTED: %s", error)
                    incident_active = True
                    fire_trigger(simulate=simulate, error_summary=error)
                else:
                    log.warning("⚠️  Service still down: %s", error)

            await asyncio.sleep(interval)


# ── CLI ───────────────────────────────────────────────────────────────────────
def main() -> None:
    parser = argparse.ArgumentParser(
        description="Vobiz Watchdog — monitors mock service and triggers incident calls."
    )
    parser.add_argument(
        "--interval",
        type=int,
        default=3,
        help="Poll interval in seconds (default: 3)",
    )
    parser.add_argument(
        "--simulate",
        action="store_true",
        help="Pass --simulate to trigger_call.py (browser/sandbox mode, no SIP call).",
    )
    args = parser.parse_args()

    try:
        asyncio.run(run_watchdog(interval=args.interval, simulate=args.simulate))
    except KeyboardInterrupt:
        log.info("Watchdog stopped by user.")


if __name__ == "__main__":
    main()
