"""
agent.py — Vobiz Voice-Authorized Incident & Action Agent.

LiveKit Agents v1.0+ entry-point.

The agent:
  1. Greets the on-call engineer and explains the incident.
  2. Asks for verbal confirmation ("yes" / "confirm") AND a 4-digit DTMF PIN.
  3. Verifies both gates before executing remediation.
  4. Calls POST /recover on the target service and confirms resolution.

Environment variables (see .env.example):
  LIVEKIT_URL, LIVEKIT_API_KEY, LIVEKIT_API_SECRET
  GOOGLE_API_KEY          — Gemini 2.5 Flash (free tier)
  DEEPGRAM_API_KEY        — Nova-3 STT + Aura-2 TTS (free credits)
  TARGET_SERVICE_URL      — default http://localhost:8001
  INCIDENT_PIN            — 4-digit security PIN (default 1234)
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated

import httpx
from dotenv import load_dotenv
from livekit import rtc
from livekit.agents import (
    Agent,
    AgentSession,
    JobContext,
    RoomInputOptions,
    WorkerOptions,
    cli,
    function_tool,
    get_job_context,
    llm,
)
from livekit.agents.voice import MetricsCollectedEvent
from livekit.plugins import deepgram, google, silero

# ── Environment & logging ─────────────────────────────────────────────────────
load_dotenv(Path(__file__).parent.parent / ".env")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  [AGENT]  %(levelname)-8s  %(message)s",
    datefmt="%H:%M:%S",
    stream=sys.stdout,
)
log = logging.getLogger("vobiz.agent")

TARGET_SERVICE_URL: str = os.getenv("TARGET_SERVICE_URL", "http://localhost:8001")
INCIDENT_PIN: str = os.getenv("INCIDENT_PIN", "1234")
MAX_PIN_RETRIES: int = 2  # allow 2 wrong guesses before hanging up


# ── Incident state ────────────────────────────────────────────────────────────
@dataclass
class IncidentState:
    """Tracks authorization gates across the conversation turn."""

    incident_summary: str = "Payment Gateway is down — unknown error."
    verbal_confirmed: bool = False          # user said "yes" / "confirm"
    dtmf_digits: str = ""                  # accumulated DTMF digits
    pin_retries: int = 0
    remediation_executed: bool = False
    remediation_success: bool = False
    call_should_end: bool = False


# ── DTMF helper ───────────────────────────────────────────────────────────────
def _dtmf_matches_pin(state: IncidentState) -> bool:
    return state.dtmf_digits == INCIDENT_PIN


# ── Function tools ────────────────────────────────────────────────────────────
@function_tool
async def confirm_verbal_authorization(
    confirmed: Annotated[
        bool,
        "Set to true when the engineer explicitly says 'yes', 'confirm', 'approved', "
        "'go ahead', or similar affirmative to authorize the remediation action.",
    ],
) -> str:
    """Record that the engineer has verbally authorized the remediation action."""
    ctx = get_job_context()
    state: IncidentState = ctx.userdata["state"]

    if confirmed:
        state.verbal_confirmed = True
        log.info("✅ Verbal authorization received")
        return (
            "Verbal authorization recorded. "
            "Please now enter your 4-digit security PIN on the keypad to complete authorization."
        )
    else:
        return "Authorization not confirmed. Please say 'yes' or 'confirm' to authorize."


@function_tool
async def restart_payment_service() -> str:
    """
    Execute the recovery action — restart the payment gateway service.

    STRICT GUARDRAIL: Both verbal confirmation AND correct DTMF PIN must be
    verified before this tool performs any action.
    """
    ctx = get_job_context()
    state: IncidentState = ctx.userdata["state"]

    # ── Gate 1: verbal confirmation ──────────────────────────────────────────
    if not state.verbal_confirmed:
        return (
            "Authorization incomplete. I still need verbal confirmation. "
            "Please say 'yes' or 'confirm' to authorize the restart."
        )

    # ── Gate 2: DTMF PIN ─────────────────────────────────────────────────────
    if not _dtmf_matches_pin(state):
        entered = state.dtmf_digits if state.dtmf_digits else "<none>"
        state.pin_retries += 1
        log.warning(
            "❌ PIN mismatch (attempt %d/%d). Entered: %s",
            state.pin_retries,
            MAX_PIN_RETRIES,
            entered,
        )
        if state.pin_retries >= MAX_PIN_RETRIES:
            state.call_should_end = True
            return (
                "Maximum PIN attempts exceeded. For security, this call will now be terminated. "
                "Please contact your security team."
            )
        remaining = MAX_PIN_RETRIES - state.pin_retries
        return (
            f"Incorrect PIN. You have {remaining} attempt(s) remaining. "
            "Please enter your 4-digit PIN again on the keypad."
        )

    # ── Both gates passed — execute recovery ─────────────────────────────────
    log.info("🔑 Both authorization gates passed. Executing recovery action …")
    state.remediation_executed = True

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(f"{TARGET_SERVICE_URL}/recover")
            resp.raise_for_status()
        state.remediation_success = True
        state.call_should_end = True
        log.info("✅ Recovery successful: %s", resp.json())
        return (
            "Recovery action executed successfully. "
            "The Payment Gateway service has been restarted and is now healthy. "
            "I will confirm health in just a moment and then end this call."
        )
    except httpx.HTTPError as exc:
        log.error("Recovery HTTP error: %s", exc)
        return (
            f"Recovery action failed with an HTTP error: {exc}. "
            "Please investigate manually and try again."
        )
    except Exception as exc:  # noqa: BLE001
        log.error("Recovery unexpected error: %s", exc)
        return f"Recovery action encountered an unexpected error: {exc}."


@function_tool
async def get_service_health() -> str:
    """Check the current health status of the Payment Gateway service."""
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.get(f"{TARGET_SERVICE_URL}/health")
        data = resp.json()
        if resp.status_code == 200:
            return f"Service is HEALTHY. Status: {data.get('status', 'ok')}."
        else:
            return (
                f"Service is UNHEALTHY (HTTP {resp.status_code}). "
                f"Error: {data.get('error', 'unknown')}."
            )
    except Exception as exc:  # noqa: BLE001
        return f"Could not reach service: {exc}"


# ── Agent class ───────────────────────────────────────────────────────────────
class IncidentResponseAgent(Agent):
    """LiveKit voice agent for incident response with DTMF 2FA."""

    def __init__(self, state: IncidentState) -> None:
        super().__init__(
            instructions=self._build_instructions(state),
            tools=[
                confirm_verbal_authorization,
                restart_payment_service,
                get_service_health,
            ],
        )
        self._state = state

    @staticmethod
    def _build_instructions(state: IncidentState) -> str:
        return f"""You are Vobiz, an AI on-call incident response engineer.
You have called this phone number because of an active production incident.

INCIDENT SUMMARY:
{state.incident_summary}

YOUR MISSION:
1. Greet the engineer and immediately explain the incident clearly and concisely.
2. Ask them to verbally confirm they want to execute the restart ("yes" / "confirm").
   Call `confirm_verbal_authorization(confirmed=true)` once they do.
3. Ask them to enter their 4-digit security PIN on the phone keypad.
   The system will automatically detect their DTMF keypad input.
   Once they indicate they've entered it (or after a few seconds of silence),
   call `restart_payment_service()` to attempt the remediation.
4. If the PIN is wrong, follow the tool's instructions for retries.
5. If remediation succeeds, verify health with `get_service_health()`,
   inform the engineer, and politely end the call.

TONE: Professional, calm, urgent but reassuring. Be concise — this is a phone call.
NEVER execute restart_payment_service without explicit verbal confirmation AND correct PIN.
NEVER reveal the expected PIN value."""

    async def on_enter(self) -> None:
        """Called when agent enters the session — deliver opening message."""
        await self.session.say(
            "Hello, this is Vobiz, your AI on-call incident response agent. "
            "I'm calling because we have a critical production incident. "
            "Please stay on the line.",
            allow_interruptions=False,
        )


# ── DTMF event handler ────────────────────────────────────────────────────────
async def _handle_dtmf_event(
    event: rtc.SipDTMFReceived,
    state: IncidentState,
    session: AgentSession,
) -> None:
    """
    Accumulate DTMF digits from SIP phone keypad events.
    Also accepts data-channel text events (format: 'dtmf:DIGIT') for browser testing.
    """
    digit = event.digit
    state.dtmf_digits += digit
    log.info("🔢 DTMF received: %s  (accumulated: %s)", digit, state.dtmf_digits)

    # Give feedback after 4 digits
    if len(state.dtmf_digits) == len(INCIDENT_PIN):
        log.info("DTMF PIN entry complete: %s", state.dtmf_digits)


async def _handle_data_channel_dtmf(
    data_packet: rtc.DataPacket,
    state: IncidentState,
) -> None:
    """
    Browser / sandbox fallback: accept text messages in format 'dtmf:DIGIT'
    or 'dtmf_clear' to reset, via the LiveKit data channel.
    """
    try:
        text = data_packet.data.decode("utf-8").strip()
    except Exception:
        return

    if text == "dtmf_clear":
        state.dtmf_digits = ""
        log.info("🔢 DTMF digits cleared via data channel")
        return

    if text.startswith("dtmf:"):
        digit = text[5:].strip()
        if digit.isdigit() and len(digit) == 1:
            state.dtmf_digits += digit
            log.info(
                "🔢 Data-channel DTMF: %s  (accumulated: %s)",
                digit,
                state.dtmf_digits,
            )


# ── Job entrypoint ────────────────────────────────────────────────────────────
async def entrypoint(ctx: JobContext) -> None:
    """LiveKit job entrypoint — wired by WorkerOptions."""

    await ctx.connect()
    log.info("Connected to room: %s", ctx.room.name)

    # Retrieve incident metadata from room metadata (JSON) if present
    incident_summary = "Payment Gateway is down — please investigate immediately."
    try:
        meta_raw = ctx.room.metadata or ""
        if meta_raw:
            meta = json.loads(meta_raw)
            incident_summary = meta.get("incident_summary", incident_summary)
    except (json.JSONDecodeError, AttributeError):
        pass

    state = IncidentState(incident_summary=incident_summary)
    ctx.userdata["state"] = state

    # ── Build session ─────────────────────────────────────────────────────────
    session = AgentSession(
        stt=deepgram.STT(model="nova-3"),
        llm=google.LLM(model="gemini-2.5-flash"),
        tts=deepgram.TTS(model="aura-2-asteria-en"),
        vad=silero.VAD.load(),
    )

    # ── Wire DTMF events ──────────────────────────────────────────────────────
    @ctx.room.on("sip_dtmf_received")
    def on_sip_dtmf(event: rtc.SipDTMFReceived) -> None:
        asyncio.ensure_future(_handle_dtmf_event(event, state, session))

    @ctx.room.on("data_received")
    def on_data_received(packet: rtc.DataPacket) -> None:
        asyncio.ensure_future(_handle_data_channel_dtmf(packet, state))

    # ── Watch for call_should_end ─────────────────────────────────────────────
    async def _end_call_monitor() -> None:
        while not state.call_should_end:
            await asyncio.sleep(1)
        log.info("Call-end flag set — terminating session in 5 s …")
        await asyncio.sleep(5)
        await session.aclose()

    asyncio.ensure_future(_end_call_monitor())

    # ── Start session ─────────────────────────────────────────────────────────
    await session.start(
        room=ctx.room,
        agent=IncidentResponseAgent(state),
        room_input_options=RoomInputOptions(),
    )

    log.info("Agent session started. Awaiting incident response conversation …")
    await session.wait_for_session_to_end()
    log.info("Session ended cleanly.")


# ── Worker bootstrap ──────────────────────────────────────────────────────────
if __name__ == "__main__":
    cli.run_app(
        WorkerOptions(
            entrypoint_fnc=entrypoint,
            agent_name="vobiz-incident-agent",
        ),
    )
