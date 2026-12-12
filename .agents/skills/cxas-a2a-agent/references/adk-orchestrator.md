# ADK Orchestrator Calling GECX Specialists over A2A

Use this guide when the **orchestrator** is a Python `google-adk` agent (running
locally, on Vertex AI Agent Engine, GKE, or outside Google Cloud) and the
**specialists** are deployed CXAS (CES / GECX) apps invoked over the A2A v1.0
HTTP+JSON protocol.

## 1. GECX A2A v1.0 Wire Contract & Auth

### Endpoints

| Operation | Endpoint | Notes |
| --- | --- | --- |
| Send turn (sync) | `POST https://ces.googleapis.com/v1/projects/{p}/locations/{loc}/apps/{app}/message:send` | One reply per request; hits app draft unless pinned |
| Send turn (pinned) | `POST .../apps/{app}/versions/{v}/message:send` or `.../apps/{app}/deployments/{d}/message:send` | Pin beyond dev so pushes do not shift behavior mid-test |
| Stream turn | `POST .../apps/{app}/message:stream` | Streaming response variant |
| Agent card | `GET .../apps/{app}/extendedAgentCard` | Returns name, description, HTTP+JSON, protocol 1.0, streaming, `text/plain` in/out (no skills list) |

Key GECX server behaviors:

- **No public discovery or registry:** `/.well-known/agent-card.json` returns
  `404`. Discovery is a configured app URL plus IAM.
- **No A2A task lifecycle endpoints:** task `get`, `cancel`, `subscribe`, and
  push-notification methods are unimplemented on GECX and return
  `Unimplemented`. Use `message:send` or `message:stream`.
- **Text-only transport:** GECX A2A cards advertise `text/plain` input and
  output. If the channel is voice, the ADK or telephony side owns STT, TTS, and
  barge-in handling.
- **No GECX orchestrator in the loop:** an ADK client is blind to sub-agents
  inside one GECX app, but separate domain apps (for example Payment and
  Promise-to-Pay) are distinct URLs. The ADK orchestrator must call each app
  and route on `a2a_out` (`status` / `outcome` and `handoff`).

### Authentication, IAM, and Network Perimeter

- **No client ID, client secret, or JSON key files.** Send a standard Google
  OAuth bearer token (`Authorization: Bearer <token>`) plus
  `x-goog-user-project: <project_id>` via Application Default Credentials (ADC)
  locally, an attached service account on Agent Engine / GKE / Cloud Run, or
  Workload Identity Federation (WIF) outside Google Cloud.
- **Required IAM permissions on the GECX specialist project:**
  - `message:send` / `message:stream`: `ces.sessions.runSession` (included in
    predefined role `roles/ces.client`). Do **not** grant or document
    `ces.apps.useA2a` — that permission does not exist.
  - `extendedAgentCard`: `ces.apps.get` (not included in `roles/ces.client`;
    grant a viewer role or a custom role if the client reads cards at runtime).
- **VPC Service Controls:** if the ADK model call (`aiplatform.googleapis.com`)
  or `ces.googleapis.com` sits inside a VPC-SC perimeter, deploy the ADK
  runtime inside the perimeter or configure an explicit ingress rule. Local
  development may need a corporate proxy to reach restricted APIs.
- **Never share or log `application_default_credentials.json`:** it contains a
  live refresh token. If exposed in logs or screenshots, run
  `gcloud auth application-default revoke` and re-authenticate immediately.

### Request & Response Payload (`gecx_a2a_agent_context`)

GECX reads only `parts[].text` and
`message.metadata.gecx_a2a_agent_context.variables`. Non-text parts are dropped
and other metadata keys are ignored.

```json
{
  "message": {
    "messageId": "6f8b3c1e-...",
    "contextId": "adk-pay-9f3c2a7e1b049a10",
    "role": "ROLE_USER",
    "parts": [{"text": "I can pay $60 today."}],
    "metadata": {
      "gecx_a2a_agent_context": {
        "variables": {
          "a2a_in": {
            "schema_version": 1,
            "nonce": "9f3c2a7e1b04",
            "call_id": "session-12345",
            "warm_up": false,
            "customer_context": {"account_id": "ACCT-001", "amount_due": "120.00"},
            "resume": {}
          }
        }
      }
    }
  }
}
```

In the reply, `message.metadata.gecx_a2a_agent_context` arrives as a JSON
string (or dict) with `variables` and `sessionMetadata.closed`.

> **Security warning — unfiltered variable echo:** GECX returns the specialist
> app's declared variables **unfiltered** in `metadata.gecx_a2a_agent_context`,
> which echoes back the entire `a2a_in` payload (customer PII and anything else
> sent in). Never print raw request/reply envelopes to terminal or unredacted
> logs on live data, minimize `a2a_in` to only what the specialist needs, and
> never place downstream bearer tokens or secrets inside `a2a_in`.

## 2. Optimizing Latency: Deterministic Routing & Direct Response Relay

A naive ADK orchestrator that exposes specialists as ordinary LLM tools pays
**two orchestrator LLM round trips on every delegated turn**:

```text
Naive ADK turn (high latency + paraphrase risk):
  User -> [Orchestrator LLM #1: pick tool] -> A2A hop -> [Orchestrator LLM #2: rephrase reply] -> User

Latency-optimized ADK turn (0 orchestrator LLM calls on delegated turns):
  User -> [before_model_callback: deterministic route] -> A2A hop -> [direct verbatim relay] -> User
```

Removing both extra LLM calls cuts 1 to 3+ seconds per turn and eliminates the
risk of the orchestrator altering dollar amounts, dates, confirmation numbers,
or mandatory legal disclosures.

### Pattern: `before_model_callback` Dispatch + Direct Verbatim Relay

Keep the root `Agent` (using `google.adk.agents.Agent`) for opening turns,
identity verification, and genuine cross-domain escalations. Once a specialist
leg is active (`state["active_specialist"]` is set), intercept the turn in
`before_model_callback` (or wrap the root agent in a thin `BaseAgent` subclass
implementing `_run_async_impl`):

```python
from __future__ import annotations

import re
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from google.adk.agents import Agent
from google.adk.agents.callback_context import CallbackContext
from google.adk.models import LlmRequest, LlmResponse
from google.genai import types

_PUNCT_EDGE_RE = re.compile(r"^[\s.,!?;:\"'()-]+|[\s.,!?;:\"'()-]+$")

# Set by a streaming voice layer that can play audio before the hop returns;
# None on a request/response channel, where no wait cue is played.
EMIT_CUE: Callable[[str], Awaitable[None]] | None = None


def _normalize_exact(text: str) -> str:
    """Normalize trivial case/whitespace/edge punctuation for exact cue match."""
    collapsed = " ".join((text or "").strip().lower().split())
    return _PUNCT_EDGE_RE.sub("", collapsed)


def _match_wait_cue(
    user_text: str,
    next_cue: dict[str, Any] | None,
    *,
    barge_in_interrupted: bool = False,
) -> str:
    """Return specialist-owned cue text ONLY on exact match against a small list."""
    if barge_in_interrupted or not isinstance(next_cue, dict):
        return ""
    cue_text = str(next_cue.get("text") or "").strip()
    answers = next_cue.get("answers") or []
    # Enforce small exact-match allowlist; never substring/regex scan.
    if not cue_text or not isinstance(answers, list) or len(answers) > 8:
        return ""
    norm_user = _normalize_exact(user_text)
    if not norm_user:
        return ""
    allowed = {_normalize_exact(str(a)) for a in answers if str(a).strip()}
    return cue_text if norm_user in allowed else ""


async def deterministic_a2a_before_model(
    callback_context: CallbackContext,
    llm_request: LlmRequest,
) -> LlmResponse | None:
    """Bypass orchestrator LLM on active specialist legs; relay reply verbatim."""
    state = callback_context.state
    active = str(state.get("active_specialist") or "").strip()
    if not active:
        # Opening/identity turns or orchestrator-owned handling: let root LLM run.
        return None

    user_content = callback_context.user_content
    user_text = " ".join(
        (p.text or "").strip()
        for p in (user_content.parts if user_content and user_content.parts else [])
        if getattr(p, "text", None)
    ).strip()

    # A wait cue only helps if the caller HEARS it before the hop. This callback
    # returns one response, after the hop, so it cannot speak a cue first.
    # Only a streaming layer that can play audio now (EMIT_CUE) plays it, and
    # only a cue that was actually played is reported as delivered.
    cue_text = ""
    if EMIT_CUE is not None:
        cue_text = _match_wait_cue(
            user_text,
            state.get(f"_next_cue_{active}"),
            barge_in_interrupted=bool(state.get("last_turn_barge_in", False)),
        )
        if cue_text:
            await EMIT_CUE(cue_text)

    # Call specialist directly over pooled httpx.AsyncClient (handles same-turn
    # handoff chaining up to max_hops_per_turn=2 and nonce verification).
    turn = await dispatch_a2a_specialist(
        state=state,
        specialist_key=active,
        user_text=user_text,
        filler_text_delivered=cue_text,
    )

    # Store specialist-declared next_cue (or clear it if absent).
    state[f"_next_cue_{state.get('active_specialist', active)}"] = turn.a2a_out.get(
        "next_cue"
    )

    # Direct verbatim response relay: zero post-hop orchestrator LLM call.
    reply_text = turn.spoken_response
    if cue_text and reply_text.lower().startswith(cue_text.lower()):
        reply_text = reply_text[len(cue_text) :].lstrip(" ,.-")

    return LlmResponse(
        content=types.Content(
            role="model",
            parts=[types.Part.from_text(text=reply_text)],
        )
    )
```

### Transport & Runtime Latency Checklist

1. **Pool HTTP connections:** keep a single module-level `httpx.AsyncClient`
   (with HTTP/2 or keep-alive enabled) across turns instead of constructing a
   new `AsyncClient()` per `send_message()` call — avoids repeated TLS
   handshakes on every hop.
2. **Cache OAuth tokens until expiry:** refresh `google.auth.default()`
   credentials only when expired (`not creds.valid or creds.expired`).
3. **Pre-warm on session bootstrap:** send `text="[warm-up]"` with
   `a2a_in["warm_up"] = True` as soon as the customer session loads (in parallel
   with the opening greeting) so the specialist establishes its `contextId` and
   warms cold read caches before the first real turn.
4. **Chain handoffs in the same turn:** when Specialist A returns
   `status == "handoff"` (for example Payment -> Promise-to-Pay), immediately
   dispatch Specialist B inside `dispatch_a2a_specialist` (with a hard
   `max_hops_per_turn = 2` loop guard) rather than yielding control back to the
   user or the orchestrator LLM.
5. **Pin `contextId` per specialist app:** allocate a distinct, app-prefixed
   `contextId` per specialist (for example `f"adk-{specialist_key}-{uuid.uuid4().hex[:16]}"`)
   and store it in ADK session state. Never share one `contextId` across two
   specialist apps or across different user sessions (see
   [references/debugging-and-traces.md](debugging-and-traces.md)).

## 3. Minimal Wait Cues & Agent-Building Principles

Keep deterministic callbacks strictly separated from conversational judgment
(consistent with `cxas-self-steering-agent` principles):

- **The model makes every conversational decision.** Never add regex, keyword,
  or substring classifiers in ADK callbacks or tools to guess customer intent,
  route between topics, trigger transfers, or override tool arguments.
  Deterministic routing in the ADK orchestrator is **only** for:
  1. Forwarding an already-delegated leg straight to the active specialist with
     the caller's exact unmodified words.
  2. Chaining a specialist-declared `handoff` (`a2a_out.status == "handoff"`).
  3. Relaying the specialist's `spoken_response` verbatim.
- **Wait cues must be minimal, specialist-owned, and exact-match only:**
  - The specialist (never the orchestrator) declares `next_cue` in `a2a_out`
    when the *next* turn is expected to trigger a slow backend call:
    `{"text": "Got it, one moment.", "answers": ["yes", "yeah", "go ahead", "confirm"]}`.
  - **Small list only:** keep `answers` tiny (typically 3 to 8 unambiguous
    whole-utterance replies for a single closed prompt). Reject oversized cue
    lists in code rather than letting them grow into a phrase-matching engine.
  - **Exact whole-utterance match only:** compare only after trivial
    lowercase / whitespace / edge-punctuation normalization. Never use
    substring or regex matching — a hedged or compound utterance like
    `"yes, wait, can I change the card?"` must **not** trigger a commit cue.
  - **Heard-question guard:** suppress cues if the caller barged in before
    hearing the question or read-back.
  - **No duplicate acknowledgements:** pass `filler_text_delivered` in `a2a_in`
    so the specialist omits or strips the same cue from its reply.
- **Keep each specialist self-steering and isolated:** build each GECX
  specialist as one root agent with progressive disclosure and typed tool
  parameters. The ADK orchestrator must never inspect specialist-internal
  slots; it reads only `a2a_out` (`nonce`, `status`/`outcome`, `handoff`,
  `next_cue`, `resume`).
