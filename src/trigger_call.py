"""
trigger_call.py — Dispatches the LiveKit Incident Agent and (optionally)
                  places an outbound SIP call via Vobiz SIP Trunking.

Modes:
  Production (Vobiz SIP):
    python src/trigger_call.py --summary "Payment Gateway down"

  Zero-Cost Simulate (browser / local console, no phone):
    python src/trigger_call.py --simulate --summary "Payment Gateway down"

Environment variables required (see .env.example):
  LIVEKIT_URL, LIVEKIT_API_KEY, LIVEKIT_API_SECRET
  VOBIZ_OUTBOUND_TRUNK_ID   — SIP Trunk ID from LiveKit SIP config
  ALERT_PHONE_NUMBER        — E.164 phone number e.g. +14155550123
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
import uuid
from pathlib import Path

from dotenv import load_dotenv
from livekit import api as lk_api

# ── Environment ───────────────────────────────────────────────────────────────
load_dotenv(Path(__file__).parent.parent / ".env")

LIVEKIT_URL: str = os.environ["LIVEKIT_URL"]
LIVEKIT_API_KEY: str = os.environ["LIVEKIT_API_KEY"]
LIVEKIT_API_SECRET: str = os.environ["LIVEKIT_API_SECRET"]
VOBIZ_TRUNK_ID: str = os.getenv("VOBIZ_OUTBOUND_TRUNK_ID", "")
ALERT_PHONE: str = os.getenv("ALERT_PHONE_NUMBER", "")
CALLER_ID: str = os.getenv("CALLER_ID", "+10000000000")  # from-number / Caller ID
AGENT_NAME: str = os.getenv("AGENT_NAME", "vobiz-incident-agent")  # must match agent.py

# ── Logging ───────────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  [TRIGGER]  %(levelname)-8s  %(message)s",
    datefmt="%H:%M:%S",
    stream=sys.stdout,
)
log = logging.getLogger("vobiz.trigger")


# ── Helpers ───────────────────────────────────────────────────────────────────
def _make_room_name() -> str:
    return f"incident-{uuid.uuid4().hex[:8]}"


async def _create_room(
    lk: lk_api.LiveKitAPI,
    room_name: str,
    incident_summary: str,
) -> None:
    """Create a LiveKit room carrying incident metadata."""
    metadata = json.dumps({"incident_summary": incident_summary})
    await lk.room.create_room(
        lk_api.CreateRoomRequest(
            name=room_name,
            metadata=metadata,
            empty_timeout=300,  # 5 min — room auto-closes after call
            max_participants=10,
        )
    )
    log.info("Room created: %s", room_name)


async def _dispatch_agent(
    lk: lk_api.LiveKitAPI,
    room_name: str,
) -> None:
    """
    Dispatch the incident agent worker into the room.
    Requires the agent worker process to already be running
    (started via: python src/agent.py start).
    """
    # Agent dispatch uses AgentDispatch API (v1.0+)
    try:
        await lk.agent_dispatch.create_dispatch(
            lk_api.CreateAgentDispatchRequest(
                agent_name=AGENT_NAME,
                room=room_name,
            )
        )
        log.info("Agent dispatched into room: %s", room_name)
    except Exception as exc:  # noqa: BLE001
        log.warning(
            "Agent dispatch failed (is the agent worker running?): %s\n"
            "Continuing — agent may auto-join via room subscription.",
            exc,
        )


async def _place_sip_call(
    lk: lk_api.LiveKitAPI,
    room_name: str,
    trunk_id: str,
    phone_number: str,
    caller_id: str,
) -> None:
    """Place an outbound SIP call via Vobiz SIP Trunk into the LiveKit room."""
    if not trunk_id:
        raise ValueError(
            "VOBIZ_OUTBOUND_TRUNK_ID is not set. "
            "Please configure it in .env or run with --simulate."
        )
    if not phone_number:
        raise ValueError(
            "ALERT_PHONE_NUMBER is not set. "
            "Please configure it in .env."
        )

    log.info(
        "Placing outbound SIP call → %s via trunk %s …",
        phone_number,
        trunk_id,
    )
    participant_identity = f"sip-oncall-{uuid.uuid4().hex[:6]}"

    resp = await lk.sip.create_sip_participant(
        lk_api.CreateSIPParticipantRequest(
            sip_trunk_id=trunk_id,
            sip_call_to=phone_number,
            room_name=room_name,
            participant_identity=participant_identity,
            participant_name="On-Call Engineer",
            dtmf_after_connect="",          # no auto-DTMF after connect
            play_dialtone=True,
            krisp_enabled=True,
        )
    )
    log.info(
        "SIP participant created: %s (SIP call ID: %s)",
        resp.participant_identity,
        resp.sip_call_id,
    )


async def _print_browser_instructions(room_name: str) -> None:
    """Print instructions for joining the room via LiveKit Sandbox."""
    log.info("=" * 60)
    log.info("SIMULATE MODE — No SIP call placed.")
    log.info("Join the incident room from your browser:")
    log.info("")
    log.info("  1. Go to https://kitt.livekit.io/  (or use LiveKit Meet)")
    log.info("  2. Server URL : %s", LIVEKIT_URL)
    log.info("  3. Room name  : %s", room_name)
    log.info("  4. Generate a token with:")
    log.info("       python -c \"")
    log.info("         from livekit import api")
    log.info("         import os, asyncio")
    log.info("         from dotenv import load_dotenv; load_dotenv('.env')")
    log.info("         t = api.AccessToken(os.environ['LIVEKIT_API_KEY'],")
    log.info("                              os.environ['LIVEKIT_API_SECRET'])")
    log.info("         t.with_identity('engineer').with_name('On-Call Engineer')")
    log.info("         t.with_grants(api.VideoGrants(room='%s',", room_name)
    log.info("                                        room_join=True))")
    log.info("         print(t.to_jwt())\"")
    log.info("")
    log.info("  5. To simulate DTMF PIN, send a data channel message:")
    log.info("     Format: 'dtmf:DIGIT'  (e.g. dtmf:1  dtmf:2  dtmf:3  dtmf:4)")
    log.info("=" * 60)


def _has_valid_sip_config(trunk_id: str, phone_number: str) -> bool:
    """Return True if VOBIZ_OUTBOUND_TRUNK_ID and ALERT_PHONE_NUMBER are configured."""
    if not trunk_id or "xxxx" in trunk_id.lower():
        return False
    if not phone_number or phone_number == "+10000000000":
        return False
    return True


# ── Main ──────────────────────────────────────────────────────────────────────
async def run(simulate: bool, incident_summary: str) -> None:
    room_name = _make_room_name()

    async with lk_api.LiveKitAPI(
        url=LIVEKIT_URL,
        api_key=LIVEKIT_API_KEY,
        api_secret=LIVEKIT_API_SECRET,
    ) as lk:
        await _create_room(lk, room_name, incident_summary)
        await _dispatch_agent(lk, room_name)

        if simulate:
            await _print_browser_instructions(room_name)
        elif not _has_valid_sip_config(VOBIZ_TRUNK_ID, ALERT_PHONE):
            log.warning(
                "VOBIZ_OUTBOUND_TRUNK_ID or ALERT_PHONE_NUMBER is missing/placeholder — "
                "skipping CreateSIPParticipant and falling back to browser/sandbox mode."
            )
            await _print_browser_instructions(room_name)
        else:
            await _place_sip_call(
                lk,
                room_name,
                trunk_id=VOBIZ_TRUNK_ID,
                phone_number=ALERT_PHONE,
                caller_id=CALLER_ID,
            )
            log.info(
                "Outbound call initiated. The on-call engineer's phone should ring shortly."
            )


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Trigger a Vobiz Incident Response call."
    )
    parser.add_argument(
        "--simulate",
        action="store_true",
        help="Simulate mode: dispatch agent to a room but skip SIP call.",
    )
    parser.add_argument(
        "--summary",
        type=str,
        default="Production incident detected — please review and authorize remediation.",
        help="Short incident summary passed as room metadata to the agent.",
    )
    args = parser.parse_args()

    try:
        asyncio.run(run(simulate=args.simulate, incident_summary=args.summary))
    except KeyboardInterrupt:
        log.info("Trigger cancelled by user.")
    except Exception as exc:
        log.error("Trigger failed: %s", exc)
        sys.exit(1)


if __name__ == "__main__":
    main()
