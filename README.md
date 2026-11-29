# Vobiz Voice-Authorized Incident & Action Agent

> **AI on-call voice engineer** — powered by **LiveKit Agents v1.0+** and **Vobiz SIP Trunking**.  
> When your service goes down, it _calls_ your engineer, explains the incident in plain English,  
> collects a **verbal confirmation + 4-digit DTMF PIN**, and executes the recovery — all by voice.

---

## Architecture

```
                          ┌──────────────────────────────────┐
  Production Service      │        LiveKit Cloud Room         │
  ┌─────────────────┐     │  ┌───────────────────────────┐   │
  │  mock_service   │◄────┤  │  IncidentResponseAgent    │   │
  │  (FastAPI :8001)│     │  │  ┌──────────────────────┐ │   │
  │  GET /health    │     │  │  │ gemini-3.5-flash-lite│ │   │
  │  POST /crash    │     │  │  │ Deepgram Nova-3 STT  │ │   │
  │  POST /recover  │     │  │  │ Deepgram Aura-2 TTS  │ │   │
  └────────┬────────┘     │  │  │ Silero VAD           │ │   │
           │              │  │  └──────────────────────┘ │   │
           │  polls /health│  │  IncidentState            │   │
  ┌────────▼────────┐     │  │  ✓ verbal_confirmed        │   │
  │   watchdog.py   │     │  │  ✓ dtmf_digits == PIN      │   │
  │  (polls 3s)     │─────►  └───────────────────────────┘   │
  └────────┬────────┘  triggers │                             │
           │           trigger  │  DTMF: sip_dtmf_received   │
  ┌────────▼────────┐  call.py  │  or data-channel dtmf:N    │
  │  trigger_call   │           └──────────────┬──────────────┘
  │  .py            │                          │
  │  --simulate     │          ┌───────────────▼─────────────┐
  │  (browser test) │          │   Vobiz SIP Trunk            │
  │  (production)   │──────────│   sip.vobiz.ai              │
  └─────────────────┘  SIP     │   LiveKit SIP Outbound Call  │
                       trunk   │   → Engineer's Phone (E.164)  │
                               └──────────────────────────────┘
```

### Two-Factor Authorization Flow

```
  Agent greets & explains incident
           │
           ▼
  "Please say YES to authorize"
           │
     ┌─────▼──────┐
     │ verbal_confirmed? │──No──► re-prompt (up to end of call)
     └─────┬──────┘
           │ Yes
           ▼
  "Now enter your 4-digit PIN on the keypad"
           │
     ┌─────▼──────────────────┐
     │ DTMF digits == PIN?     │──No──► retry (max 2 attempts) → hang up
     └─────┬──────────────────┘
           │ Yes
           ▼
  POST /recover on target service
           │
           ▼
  GET /health → confirm healthy → end call
```

---

## Free-Tier Tech Stack

| Component | Service | Free Tier |
|-----------|---------|-----------|
| Transport & Rooms | [LiveKit Cloud](https://cloud.livekit.io) | 50 GB/mo included |
| SIP Telephony | [Vobiz SIP Trunk](https://vobiz.ai) (`sip.vobiz.ai`) | Pay-per-minute |
| LLM | Google `gemini-3.5-flash-lite` | [AI Studio free quota](https://aistudio.google.com) |
| STT | Deepgram Nova-3 | [\$200 free credits](https://console.deepgram.com/signup) |
| TTS | Deepgram Aura-2 | Included with STT credits |
| VAD | Silero VAD | 100% open-source, no API key |

---

## Project Structure

```
vobiz-incident-agent/
├── src/
│   ├── __init__.py          # Package init
│   ├── agent.py             # LiveKit Voice Agent (IncidentState, DTMF 2FA, tools)
│   ├── trigger_call.py      # Dispatches agent + places Vobiz SIP outbound call
│   ├── mock_service.py      # Demo "Payment Gateway" FastAPI service (:8001)
│   └── watchdog.py          # Health poller — fires trigger_call on failure
├── .env.example             # Documented environment variable template
├── .gitignore               # Covers .env, __pycache__, .venv, etc.
├── LICENSE                  # MIT
├── pyproject.toml           # PEP 517 build config + Ruff/Mypy settings
├── requirements.txt         # pip-installable dependencies
└── README.md                # This file
```

---

## Prerequisites

- **Python 3.11+** (3.12 recommended)
- **Git**
- Accounts at:
  - [LiveKit Cloud](https://cloud.livekit.io) (free tier)
  - [Google AI Studio](https://aistudio.google.com) (free Gemini API key)
  - [Deepgram](https://console.deepgram.com/signup) (free \$200 credits)
  - [Vobiz](https://vobiz.ai) (for production SIP calls — not needed for demo mode)

---

## Setup (Windows & macOS)

### 1. Clone & create a virtual environment

**Windows (PowerShell):**
```powershell
git clone https://github.com/anish-rik/vobiz-incident-agent.git
cd vobiz-incident-agent
python -m venv .venv
.venv\Scripts\Activate.ps1
```

**macOS / Linux (zsh / bash):**
```bash
git clone https://github.com/anish-rik/vobiz-incident-agent.git
cd vobiz-incident-agent
python3 -m venv .venv
source .venv/bin/activate
```

### 2. Install dependencies

```bash
pip install -r requirements.txt
```

### 3. Configure environment variables

```bash
cp .env.example .env
# Then open .env in your editor and fill in your keys
```

Minimum required for demo mode:
```dotenv
LIVEKIT_URL=wss://your-project.livekit.cloud
LIVEKIT_API_KEY=APIxxxxxxxxxxxxxxx
LIVEKIT_API_SECRET=xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
GOOGLE_API_KEY=AIzaSy...
DEEPGRAM_API_KEY=...
INCIDENT_PIN=<your 4 digits>
```

---

## Configuring Vobiz SIP Trunking

> Skip this section for the zero-cost local demo — it's only needed for real phone calls.

### Step 1 — Create a Vobiz SIP account

1. Sign up at **[vobiz.ai](https://vobiz.ai)** and purchase or port a DID (phone number).
2. Note your SIP domain: **`sip.vobiz.ai`**, SIP username, and password.

### Step 2 — Create an Outbound SIP Trunk in LiveKit

Using the [LiveKit CLI](https://docs.livekit.io/home/cli/cli-setup/) or the Cloud Console:

```bash
# Install LiveKit CLI
pip install livekit-cli   # or: brew install livekit-cli

# Authenticate
lk cloud auth

# Create the outbound trunk pointing to Vobiz
lk sip outbound create \
  --name "Vobiz Production Trunk" \
  --address "sip.vobiz.ai" \
  --username "YOUR_VOBIZ_USERNAME" \
  --password "YOUR_VOBIZ_PASSWORD" \
  --numbers "+1XXXXXXXXXX"   # your Vobiz DID (Caller ID)
```

**Or via Python (livekit-api):**
```python
import asyncio
from livekit import api

async def create_trunk():
    async with api.LiveKitAPI() as lk:
        trunk = await lk.sip.create_sip_outbound_trunk(
            api.CreateSIPOutboundTrunkRequest(
                trunk=api.SIPOutboundTrunkInfo(
                    name="Vobiz Production Trunk",
                    address="sip.vobiz.ai",
                    numbers=["+1XXXXXXXXXX"],  # your Vobiz DID
                    auth_username="YOUR_VOBIZ_USERNAME",
                    auth_password="YOUR_VOBIZ_PASSWORD",
                )
            )
        )
        print("Trunk ID:", trunk.sip_trunk_id)

asyncio.run(create_trunk())
```

### Step 3 — Add the Trunk ID to `.env`

```dotenv
VOBIZ_OUTBOUND_TRUNK_ID=ST_xxxxxxxxxxxxxxxxxxxx
ALERT_PHONE_NUMBER=+14155550123   # engineer's real phone number
CALLER_ID=+1XXXXXXXXXX            # your Vobiz DID
```

### Vobiz SIP Settings Reference

| Setting | Value |
|---------|-------|
| SIP Domain | `sip.vobiz.ai` |
| Transport | UDP / TLS (TLS recommended) |
| SIP Port | 5060 (UDP) / 5061 (TLS) |
| DTMF Mode | RFC 2833 (in-band) |
| Codec | OPUS / G.711 (auto-negotiated by LiveKit) |

---

## 60-Second Zero-Cost Local Demo

No phone. No SIP trunk. Uses your mic and browser.

### Terminal 1 — Start the mock Payment Gateway

```bash
python src/mock_service.py
# → listening on http://localhost:8001
```

### Terminal 2 — Start the LiveKit Agent worker

```bash
python src/agent.py start
# → Worker connected to LiveKit Cloud, waiting for dispatch
```

> **Tip (Local Audio Console):** You can also run `python src/agent.py console` to speak directly with the agent in your terminal and inject DTMF digits via `POST http://127.0.0.1:8002/dtmf?digits=1234` (see [Local End-to-End Verification](#local-end-to-end-verification) below).

### Terminal 3 — Trigger an incident (simulate mode)

```bash
# First crash the service
python -c "import httpx, asyncio; asyncio.run(httpx.AsyncClient().post('http://localhost:8001/crash'))"

# Then trigger the agent (no SIP call, just creates a room)
python src/trigger_call.py --simulate --summary "Payment Gateway NullPointerException in charge()"
```

The trigger script will print the **room name** and instructions to join from your browser.

### Join the room from your browser

1. Open **https://kitt.livekit.io/** (LiveKit's free web client).
2. Enter your `LIVEKIT_URL`, generate a token (see the script output), and join the room.
3. The agent will greet you, explain the incident, and ask for confirmation + PIN.

### Simulate DTMF (browser fallback)

Since browser clients don't send SIP DTMF, send data-channel messages instead.  
In the browser developer console (or via a custom client), publish a data message:

```javascript
// In browser console after joining the LiveKit room
// (requires livekit-client SDK or LiveKit Playground)
room.localParticipant.publishData(
  new TextEncoder().encode("dtmf:1"), { reliable: true }
);
// Repeat for each digit: dtmf:2, dtmf:3, dtmf:4
```

**Or using the LiveKit Python SDK from another terminal:**

```python
import asyncio
from livekit import rtc

async def send_dtmf():
    room = rtc.Room()
    token = "YOUR_TOKEN"  # generate one (see trigger script output)
    await room.connect("wss://your-project.livekit.cloud", token)
    for digit in "1234":
        await room.local_participant.publish_data(
            f"dtmf:{digit}".encode(), reliable=True
        )
        await asyncio.sleep(0.5)
    await room.disconnect()

asyncio.run(send_dtmf())
```

### Full Auto-Demo (Watchdog)

```bash
# Terminal 1: mock service
python src/mock_service.py

# Terminal 2: agent worker
python src/agent.py start

# Terminal 3: watchdog (simulate mode — no SIP)
python src/watchdog.py --simulate

# Terminal 4: crash the service to trigger the watchdog automatically
python -c "import httpx, asyncio; asyncio.run(httpx.AsyncClient().post('http://localhost:8001/crash'))"
```

The watchdog detects the failure within 3 seconds and automatically fires `trigger_call.py --simulate`.

---

## Local End-to-End Verification

Verified locally across three terminals using LiveKit's audio `console` mode and the local DTMF injection endpoint (`127.0.0.1:8002/dtmf`).

### 1. Start the Mock Payment Service (`Terminal 1`)
```powershell
.venv\Scripts\python.exe src\mock_service.py

```

```text
14:13:14  [MOCK-SVC]  INFO      Starting Payment Gateway mock service on http://localhost:8001
14:13:14  [MOCK-SVC]  INFO        POST http://localhost:8001/crash   — to simulate an outage
14:13:14  [MOCK-SVC]  INFO        GET  http://localhost:8001/health  — to check status
14:13:14  [MOCK-SVC]  INFO        POST http://localhost:8001/recover — to restore service

```

### 2. Simulate a Production Outage (`Terminal 2`)

```powershell
Invoke-RestMethod -Method Post -Uri "http://localhost:8001/crash"

```

```text
status  error
------  -----
crashed NullPointerException in PaymentProcessor.charge() at line 342: stripe_client is None — Stripe API key not loaded from vault...

```

**`Terminal 1` (Service State Transition):**

```text
14:13:22  [MOCK-SVC]  ERROR     💥 SERVICE CRASHED — simulating payment gateway outage
14:13:22  [MOCK-SVC]  ERROR        Error: NullPointerException in PaymentProcessor.charge() at line 342: stripe_client is None — Stripe API key not loaded from vault. All payment transactions are failing. Revenue impact: ~$12,000/min.
14:13:29  [MOCK-SVC]  WARNING   GET /health → 503 SERVICE UNAVAILABLE

```

### 3. Launch the Voice Agent & Authorize Verbally (`Terminal 3`)

```powershell
.venv\Scripts\python.exe src\agent.py console

```

```text
14:13:30  [AGENT]     INFO      Agent session started. Awaiting incident response conversation...
14:13:31  [AGENT]     INFO      [Assistant]: "Hello, this is Vobiz, your AI on-call incident response agent. The Payment Gateway is down with an HTTP 503 error. Would you like me to restart the payment service?"
14:13:39  [AGENT]     INFO      [User]: "Yes. Restart the payment service."
14:13:40  [AGENT]     INFO      ✅ Verbal authorization received
14:13:41  [AGENT]     INFO      [Assistant]: "Thank you. Now, please enter your 4-digit security PIN on your phone's keypad to complete the authorization."

```

### 4. Submit 2FA DTMF PIN & Verify Automated Recovery (`Terminal 2` → `Terminal 1`)

```powershell
Invoke-RestMethod -Method Post -Uri "http://localhost:8002/dtmf?digits=1234"

```

```text
status digits_entered
------ --------------
ok                 4

```

**`Terminal 3` (Agent Verification & Remediation):**

```text
14:13:54  [AGENT]     INFO      🔢 Console-HTTP DTMF digit received (4/4 entered)
14:13:54  [AGENT]     INFO      DTMF PIN entry complete (4 digits)
14:13:55  [AGENT]     INFO      [Assistant]: "PIN verified. Initiating Payment Gateway recovery now. Service has been restored."

```

**`Terminal 1` (Service Restored):**

```text
14:13:55  [MOCK-SVC]  INFO      ✅ SERVICE RECOVERED — payment gateway is healthy again

```

---

## Production Mode (Real Phone Call)

Once you have Vobiz SIP configured and all `.env` values set:

```bash
# Terminal 1: mock service (or point TARGET_SERVICE_URL at your real service)
python src/mock_service.py

# Terminal 2: agent worker
python src/agent.py start

# Terminal 3: watchdog (production — will make real SIP calls)
python src/watchdog.py

# To manually trigger a test call:
python src/trigger_call.py --summary "Manual test incident"
```

---

## Security Notes

- **Never commit `.env`** — it's already in `.gitignore`.
- `INCIDENT_PIN` has **no default**. The agent refuses to start unless it is set to exactly 4 digits in `.env`. It is compared in constant time and is never logged or spoken.
- **Production:** the PIN is entered on the engineer's phone keypad and arrives as **SIP DTMF** on the Vobiz/LiveKit call. Enable TLS/SRTP on the SIP trunk if your provider supports it, because DTMF is otherwise not encrypted in transit.
- **Demo only:** the console HTTP listener (`127.0.0.1:8002`, `console` mode) and the LiveKit data-channel `dtmf:` messages are loopback/sandbox fallbacks for testing without a phone. Do not rely on them in production: anyone who can publish to the room can send data-channel digits.
- The agent enforces a **maximum of 2 wrong PIN attempts** before terminating the call.
- In production, rotate your `INCIDENT_PIN` regularly and store it in a secrets manager (e.g., AWS Secrets Manager, GCP Secret Manager, HashiCorp Vault).

---

## Development

### Run linting

```bash
pip install ruff
ruff check src/
```

### Run type checking

```bash
pip install mypy
mypy src/
```

### Project conventions

- All paths use `pathlib.Path` — no hardcoded `/` or `\` separators.
- `sys.executable` is used for subprocess spawning (cross-platform Python interpreter).
- No bash scripts, no `.bat` files — everything runs via `python src/module.py`.
- LiveKit Agents v1.0+ API only — no deprecated v0 `Assistant`, `VoiceAssistant`, or `JobProcess` imports.

---

## Troubleshooting

| Symptom | Likely Cause | Fix |
|---------|--------------|-----|
| Agent not joining room | Worker not running | Start `python src/agent.py start` |
| `LIVEKIT_URL` not found | `.env` not loaded | Copy `.env.example` → `.env` and fill values |
| SIP call not connecting | Wrong trunk ID or Vobiz credentials | Re-check `VOBIZ_OUTBOUND_TRUNK_ID` and SIP auth |
| DTMF not detected | Browser doesn't send SIP DTMF | Use data-channel fallback (`dtmf:N` messages) |
| PIN always fails | `INCIDENT_PIN` mismatch | Confirm `.env` has the same PIN you're entering |
| Gemini quota error | AI Studio free tier limit | Wait for quota reset or add billing |
| Deepgram 403 | Invalid API key | Re-check `DEEPGRAM_API_KEY` in `.env` |

---

## License

[MIT](LICENSE) © 2024 Vobiz Incident Agent Contributors
