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
    RunContext,
    RoomInputOptions,
    WorkerOptions,
    cli,
    function_tool,
    llm,
)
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
    context: RunContext[IncidentState],
    confirmed: Annotated[
        bool,
        "Set to true when the engineer explicitly says 'yes', 'confirm', 'approved', "
        "'go ahead', or similar affirmative to authorize the remediation action.",
    ],
) -> str:
    """Record that the engineer has verbally authorized the remediation action."""
    state: IncidentState = context.userdata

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
async def restart_payment_service(context: RunContext[IncidentState]) -> str:
    """
    Execute the recovery action — restart the payment gateway service.

    STRICT GUARDRAIL: Both verbal confirmation AND correct DTMF PIN must be
    verified before this tool performs any action.
    """
    state: IncidentState = context.userdata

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
            f"We have a critical Payment Gateway outage: {self._state.incident_summary}. "
            "Say yes or confirm if you want me to restart the payment service.",
            allow_interruptions=False,
        )


# ── DTMF event handler ────────────────────────────────────────────────────────
async def _verify_and_recover_on_pin(
    state: IncidentState,
    session: AgentSession | None = None,
) -> None:
    """Validate accumulated 4-digit DTMF PIN and trigger recovery if authorized."""
    if state.remediation_executed:
        return

    if not _dtmf_matches_pin(state):
        entered = state.dtmf_digits
        state.pin_retries += 1
        state.dtmf_digits = ""
        log.warning(
            "❌ PIN mismatch (attempt %d/%d). Entered: %s",
            state.pin_retries,
            MAX_PIN_RETRIES,
            entered,
        )
        if state.pin_retries >= MAX_PIN_RETRIES:
            state.call_should_end = True
            if session is not None:
                await session.say(
                    "Maximum PIN attempts exceeded. For security, this call will now end.",
                    allow_interruptions=False,
                )
        else:
            remaining = MAX_PIN_RETRIES - state.pin_retries
            if session is not None:
                await session.say(
                    f"Incorrect PIN. You have {remaining} attempt remaining. "
                    "Please enter your 4-digit PIN again.",
                )
        return

    if not state.verbal_confirmed:
        log.info("🔑 PIN matched, awaiting verbal confirmation.")
        if session is not None:
            await session.say(
                "PIN accepted. Please say yes or confirm to restart the payment service.",
            )
        return

    log.info("🔑 Both authorization gates passed via DTMF. Executing recovery …")
    state.remediation_executed = True
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(f"{TARGET_SERVICE_URL}/recover")
            resp.raise_for_status()
        state.remediation_success = True
        state.call_should_end = True
        log.info("✅ Recovery successful: %s", resp.json())
        if session is not None:
            await session.say(
                "PIN verified. The Payment Gateway service has been restarted and recovered. "
                "Ending the call now.",
                allow_interruptions=False,
            )
    except Exception as exc:  # noqa: BLE001
        log.error("Recovery failed: %s", exc)
        if session is not None:
            await session.say(
                f"PIN verified, but the recovery request failed: {exc}. "
                "Please investigate manually.",
            )


async def _handle_dtmf_event(
    event: rtc.SipDTMFReceived,
    state: IncidentState,
    session: AgentSession,
) -> None:
    """
    Accumulate DTMF digits from SIP phone keypad events.
    """
    _apply_dtmf_text(event.digit, state, source="SIP", session=session)


def _apply_dtmf_text(
    text: str,
    state: IncidentState,
    source: str = "input",
    session: AgentSession | None = None,
) -> None:
    """
    Parse DTMF text input ('dtmf:DIGIT', 'dtmf_clear', or raw digits like '1234')
    and update IncidentState. Triggers PIN verification once 4 digits are collected.
    """
    cleaned = text.strip()
    if not cleaned:
        return

    if cleaned == "dtmf_clear":
        state.dtmf_digits = ""
        log.info("🔢 DTMF digits cleared via %s", source)
        return

    if cleaned.startswith("dtmf:"):
        digits = cleaned[5:].strip()
    elif cleaned.isdigit():
        digits = cleaned
    else:
        return

    if digits.isdigit():
        state.dtmf_digits += digits
        log.info(
            "🔢 %s DTMF: %s  (accumulated: %s)",
            source,
            digits,
            state.dtmf_digits,
        )
        if len(state.dtmf_digits) >= len(INCIDENT_PIN):
            log.info("DTMF PIN entry complete: %s", state.dtmf_digits)
            asyncio.ensure_future(_verify_and_recover_on_pin(state, session))


async def _handle_data_channel_dtmf(
    data_packet: rtc.DataPacket,
    state: IncidentState,
    session: AgentSession | None = None,
) -> None:
    """
    Browser / sandbox fallback: accept text messages in format 'dtmf:DIGIT'
    or 'dtmf_clear' to reset, via the LiveKit data channel.
    """
    try:
        text = data_packet.data.decode("utf-8")
    except Exception:
        return

    _apply_dtmf_text(text, state, source="Data-channel", session=session)


async def _console_dtmf_listener(
    state: IncidentState,
    shutdown_event: asyncio.Event,
    session: AgentSession | None = None,
) -> None:
    """
    Lightweight asyncio HTTP server on 127.0.0.1:8002 for `console` mode
    (since LiveKit's console TUI captures sys.stdin in raw mode).

    Accepts POST /dtmf with either:
      - Query string: POST http://127.0.0.1:8002/dtmf?digits=1234
      - JSON body:    POST http://127.0.0.1:8002/dtmf  {"digits": "1234"}
    """
    from urllib.parse import parse_qs, urlparse

    async def _handle_client(
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        try:
            raw_head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=5.0)
            head_text = raw_head.decode("utf-8", errors="replace")
            lines = head_text.split("\r\n")
            request_line = lines[0].split(" ")
            if len(request_line) < 2:
                writer.close()
                return

            method, target = request_line[0].upper(), request_line[1]
            content_length = 0
            for hdr in lines[1:]:
                if hdr.lower().startswith("content-length:"):
                    try:
                        content_length = int(hdr.split(":", 1)[1].strip())
                    except ValueError:
                        content_length = 0

            body_bytes = b""
            if content_length > 0:
                body_bytes = await asyncio.wait_for(
                    reader.readexactly(content_length),
                    timeout=5.0,
                )

            parsed = urlparse(target)
            if method == "POST" and parsed.path == "/dtmf":
                digits = parse_qs(parsed.query).get("digits", [""])[0]
                if not digits and body_bytes:
                    try:
                        payload = json.loads(body_bytes.decode("utf-8"))
                        if isinstance(payload, dict) and "digits" in payload:
                            digits = str(payload["digits"])
                    except Exception:
                        pass

                if digits:
                    _apply_dtmf_text(
                        digits,
                        state,
                        source="Console-HTTP",
                        session=session,
                    )

                resp_body = json.dumps(
                    {"status": "ok", "dtmf_digits": state.dtmf_digits}
                ).encode("utf-8")
                status_line = "HTTP/1.1 200 OK"
            else:
                resp_body = json.dumps(
                    {"error": "Use POST /dtmf?digits=1234 or JSON {\"digits\": \"1234\"}"}
                ).encode("utf-8")
                status_line = "HTTP/1.1 404 Not Found"

            response = (
                f"{status_line}\r\n"
                "Content-Type: application/json\r\n"
                f"Content-Length: {len(resp_body)}\r\n"
                "Connection: close\r\n\r\n"
            ).encode("utf-8") + resp_body
            writer.write(response)
            await writer.drain()
        except Exception:
            pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass

    server = await asyncio.start_server(_handle_client, "127.0.0.1", 8002)
    log.info(
        "⌨️  Console DTMF HTTP server listening on http://127.0.0.1:8002/dtmf "
        "(POST ?digits=1234 or {\"digits\": \"1234\"})"
    )
    try:
        await shutdown_event.wait()
    finally:
        server.close()
        await server.wait_closed()
        log.info("Console DTMF HTTP server closed.")


# ── Job entrypoint ────────────────────────────────────────────────────────────
async def entrypoint(ctx: JobContext) -> None:
    """LiveKit job entrypoint — wired by WorkerOptions."""

    await ctx.connect()
    log.info("Connected to room: %s", ctx.room.name)

    # Retrieve incident metadata from room or job metadata (JSON) if present
    incident_summary: str | None = None
    for meta_raw in (ctx.room.metadata, getattr(getattr(ctx, "job", None), "metadata", None)):
        if not meta_raw:
            continue
        try:
            meta = json.loads(meta_raw)
            if isinstance(meta, dict) and meta.get("incident_summary"):
                incident_summary = meta["incident_summary"]
                break
        except (json.JSONDecodeError, TypeError, AttributeError):
            pass

    if not incident_summary:
        incident_summary = "Payment gateway HTTP 500 timeout"
        try:
            async with httpx.AsyncClient(timeout=3.0) as client:
                resp = await client.get(f"{TARGET_SERVICE_URL}/health")
            if resp.status_code != 200:
                data = resp.json()
                incident_summary = data.get("error") or f"Payment gateway HTTP {resp.status_code} error"
        except Exception:
            pass

    state = IncidentState(incident_summary=incident_summary)

    # ── Build session ─────────────────────────────────────────────────────────
    session = AgentSession[IncidentState](
        stt=deepgram.STT(model="nova-3"),
        llm=google.LLM(model="gemini-3.5-flash-lite"),
        tts=deepgram.TTS(model="aura-2-asteria-en"),
        vad=silero.VAD.load(),
        userdata=state,
        preemptive_generation=False,
    )

    # ── Wire DTMF events ──────────────────────────────────────────────────────
    @ctx.room.on("sip_dtmf_received")
    def on_sip_dtmf(event: rtc.SipDTMFReceived) -> None:
        asyncio.ensure_future(_handle_dtmf_event(event, state, session))

    @ctx.room.on("data_received")
    def on_data_received(packet: rtc.DataPacket) -> None:
        asyncio.ensure_future(_handle_data_channel_dtmf(packet, state, session))

    # ── Shutdown event: fires on room disconnect, session close, or call_should_end
    shutdown_event = asyncio.Event()

    @ctx.room.on("disconnected")
    def on_room_disconnected(*_args) -> None:
        log.info("Room disconnected — signalling shutdown.")
        shutdown_event.set()

    @session.on("close")
    def on_session_close(*_args) -> None:
        log.info("Agent session closed — signalling shutdown.")
        shutdown_event.set()

    # ── Watch for call_should_end ─────────────────────────────────────────────
    async def _end_call_monitor() -> None:
        while not state.call_should_end and not shutdown_event.is_set():
            await asyncio.sleep(1)
        if state.call_should_end:
            log.info("Call-end flag set — terminating session in 5 s …")
            await asyncio.sleep(5)
            await session.aclose()
            await asyncio.sleep(2)
            shutdown_event.set()

    asyncio.ensure_future(_end_call_monitor())

    if "console" in sys.argv:
        asyncio.ensure_future(_console_dtmf_listener(state, shutdown_event, session))

    # ── Start session ─────────────────────────────────────────────────────────
    await session.start(
        room=ctx.room,
        agent=IncidentResponseAgent(state),
        room_input_options=RoomInputOptions(),
    )

    log.info("Agent session started. Awaiting incident response conversation …")
    await shutdown_event.wait()
    log.info("Session ended cleanly.")


# ── Worker bootstrap ──────────────────────────────────────────────────────────
if __name__ == "__main__":
    cli.run_app(
        WorkerOptions(
            entrypoint_fnc=entrypoint,
            agent_name=os.getenv("LIVEKIT_AGENT_NAME", ""),
        ),
    )
