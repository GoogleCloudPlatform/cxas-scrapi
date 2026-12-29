---
name: cxas-a2a-agent
description: >-
  Architects, scaffolds, audits, and debugs multi-app CXAS (CES, GECX)
  Agent-to-Agent (A2A) systems using either a CES orchestrator
  (`remoteAgentTool`) or a Python `google-adk` (ADK) orchestrator calling GECX
  specialist apps over A2A v1.0 HTTP+JSON (`message:send`, `message:stream`,
  `extendedAgentCard`). Covers explicit input/output variable mapping
  (`a2a_in` / `a2a_out`), nonce correlation, resume blobs, warm-up calls,
  latency-optimized deterministic routing and direct verbatim response relay,
  minimal exact-match wait cues, and cross-app trace/log chaining with
  session-ID collision detection. Use when building a CES-to-CES or ADK-to-GECX
  multi-app agent, wiring `remoteAgentTool` or `AgentCard` JSON, carrying state
  across A2A hops, cutting orchestrator latency, debugging reset specialist
  state, or stitching orchestrator and specialist traces/logs into one
  conversation. Do not use for single-app agents with Jinja progressive
  disclosure (use `cxas-self-steering-agent`) or native audio-to-audio (live)
  voice model tuning (use `cxas-composite-voice-agent-optimizer`).
---

# CXAS Agent-to-Agent (A2A) Multi-App Pattern

Build multi-app CXAS agents where one **orchestrator** (either a CXAS app using
`remoteAgentTool` or an external Python `google-adk` orchestrator calling A2A
v1.0 HTTP+JSON) owns the customer session and invokes independent **specialist**
GECX apps as tools over the A2A protocol.

Read the bundled references before editing tool configs, ADK orchestrators, or
callbacks:

- [references/wire-contract.md](references/wire-contract.md) — verified
  CES-to-CES `remoteAgentTool` / `AgentCard` JSON shape (sync and async twins),
  `inputVariableMapping` / `outputVariableMapping`, `a2a_in` / `a2a_out`
  envelopes, nonce correlation, `contextId` + resume-blob persistence, and
  callback dispatch patterns.
- [references/adk-orchestrator.md](references/adk-orchestrator.md) — building a
  latency-optimized `google-adk` orchestrator calling GECX specialists over A2A
  v1.0 (`message:send`, `message:stream`, `extendedAgentCard`), IAM/VPC-SC auth,
  unfiltered variable echo warning, deterministic routing + direct verbatim
  response relay, minimal exact-match wait cues, and agent-building principles.
- [references/voice-and-reliability.md](references/voice-and-reliability.md) —
  warm-up calls, the 10-second A2A timeout wall, async twins, specialist-owned
  wait cues (`next_cue`) with a heard-question guard, barge-in handling,
  mid-hop disposition checkpointing, credential isolation, multi-app deployment
  order, and platform quirks.
- [references/debugging-and-traces.md](references/debugging-and-traces.md) —
  pulling traces and Cloud Logging from orchestrator and specialist apps via
  `cxas trace`, chaining them into one complete conversation timeline,
  session-ID collision detection, and per-hop latency decomposition.

Run `scripts/check_a2a_contract.py` alongside `cxas lint` whenever you add or
modify a `remoteAgentTool`, variable mapping, or specialist app. Use
`scripts/stitch_a2a_traces.py` to chain orchestrator and specialist JSON traces
and flag session-ID collisions or nonce mismatches.

## When to Use A2A (vs. Other Skills in This Repo)

| Architecture                                     | Use When                                                                                                                                                                                | Skill                      |
| ------------------------------------------------ | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | -------------------------- |
| Single app, one root agent                       | One team, shared release cycle, lowest voice latency (no network hop).                                                                                                                  | `cxas-self-steering-agent` |
| Single app, native sub-agents                    | Moderate modularization within one CES app and deployment boundary.                                                                                                                     | `cxas-agent-foundry`       |
| **Multi-app CES-to-CES A2A (`remoteAgentTool`)** | Domain apps are owned or released independently inside CES, require separate downstream credentials, reuse a specialist across orchestrators, or hit single-app tool/variable ceilings. | **`cxas-a2a-agent`**       |
| **ADK-to-GECX A2A (`message:send`)**             | An external `google-adk` orchestrator (Agent Engine, GKE, or external runtime) invokes GECX specialist apps over A2A v1.0 HTTP+JSON.                                                    | **`cxas-a2a-agent`**       |

Note: "A2A" here means the **Agent-to-Agent protocol** (`remoteAgentTool`), not
native audio-to-audio streaming models.

## Core Design Rules

1. **Keep the orchestrator thin and specialists plug-and-play.** The
   orchestrator owns session setup, identity verification, global legal
   disclosures, telephony/interaction logging, routing between specialists, and
   relaying spoken text. Each specialist owns its own domain flow, slot
   collection, validation, and backend APIs. Do not read specialist-internal
   slots in orchestrator callbacks to drive domain routing; have the specialist
   declare explicit upstream signals in `a2a_out` (such as `status`,
   `handoff`, and `next_cue`).

1. **Optimize latency with deterministic routing and direct verbatim response
   relay (keep the model for real decisions).** Following
   `cxas-self-steering-agent` principles, the model makes every conversational
   decision (intent, slot extraction, ambiguity, recovery) — never write regex,
   keyword, or substring intent classifiers in callbacks. Once a customer enters
   an active specialist leg, bypass the orchestrator LLM on both sides of the
   hop:

   - **Pre-hop deterministic routing:** forward the caller's exact unmodified
     utterance straight to the active specialist in `before_model` (CES:
     `LlmResponse.from_parts([Part.from_function_call(...)])`; ADK:
     `before_model_callback` or a thin `BaseAgent` wrapper calling the pooled
     A2A client directly). Mark CES `remoteAgentTool.description` with
     `"SYSTEM USE ONLY: never call this yourself."` when callbacks own dispatch.
   - **Post-hop verbatim relay:** return the specialist's `spoken_response`
     verbatim without a second orchestrator LLM pass (in ADK, return
     `LlmResponse(content=types.Content(role="model", parts=[types.Part.from_text(text=reply)]))`).
     Removing both extra LLM calls cuts 1 to 3+ seconds per turn and prevents
     paraphrasing dollar figures, dates, or legal disclosures.
   - **Same-turn handoff chaining:** when Specialist A returns
     `status == "handoff"`, dispatch Specialist B immediately in code (guarded
     by `max_hops_per_turn = 2`).

1. **Carry full specialist state explicitly on every hop via variable
   mappings.** In CES A2A invocations, a specialist's **declared** variables go
   back to their defaults on every turn after the first (undeclared keys, such
   as `_resume`, survive), while the orchestrator retains its own declared
   variables. Do not rely on hidden specialist memory or cram serialized JSON
   into the natural-language `task` string:

   - Keep `task` as the bare customer utterance (or an explicit sentinel such as
     `"[warm-up]"`).
   - Write the structured request envelope to a declared `OBJECT` variable
     `a2a_in` on the orchestrator and map it via `inputVariableMapping`.
   - Map each specialist's `a2a_out` `OBJECT` variable into a **distinct**
     orchestrator variable (for example, `a2a_out_payment`, `a2a_out_schedule`)
     via `outputVariableMapping` so one specialist never overwrites another's
     last envelope.
   - Include a fresh per-dispatch `nonce` in `a2a_in` and echo it back in
     `a2a_out` so the orchestrator ignores stale envelopes if a call fails or
     times out.
   - Always keep `inputVariableMapping` and `outputVariableMapping` in source
     JSON; console-only edits are overwritten on the next push.

1. **Do not forward downstream bearer tokens across A2A.** Each app must mint
   its own downstream API credential (via its own toolset/auth config or token
   tool). Passing bearer tokens inside `a2a_in` exposes credentials in cross-app
   session histories/logs and widens blast radius if tokens are valid across
   accounts. Mint once per call in the specialist's own callback, keep the token
   in an **undeclared** key (declared ones reset each turn) and restore it at the
   start of every turn. Without a warm-up call, the first specialist turn pays
   the mint round trip (a few hundred milliseconds).

1. **Design for the 10-second A2A timeout wall and mid-hop disconnects.**

   - **Pre-warm early:** During the opening turn (in parallel with disclosure
     delivery), dispatch a lightweight `"[warm-up]"` call to the primary
     specialist so it resolves its `contextId` and primes any read cache (such
     as saved payment methods) before the caller answers. Warm only the
     specialist the caller most likely needs (each warm-up creates a session and
     uses quota), and note that in CES-to-CES the warm-up is the specialist's
     turn 1, the turn most exposed to the shared-session-ID overwrite (rule 9).
   - **Never call a timed-out write "failed" immediately:** A backend mutation
     that crosses the 10-second A2A wall may still commit downstream after the
     hop returns an error. Trigger idempotency checks or warm reads before
     committing, and route uncertain timeouts gracefully.
   - **Checkpoint call disposition beside every hop:** On voice channels, if a
     caller hangs up while an A2A hop is still in flight, disconnect callbacks
     may never execute on the orchestrator, leaving the final disposition null.
     Persist the current disposition summary to your telephony/session bridge
     alongside each outgoing specialist hop, with retries only on idempotent
     writes (such as full-record PUT/replace). Never blindly retry row-creating
     log endpoints unless the downstream API deduplicates on call ID.

1. **Keep wait cues minimal, specialist-owned, exact-match only, and gated on
   heard speech.** Have the specialist return an optional `next_cue`
   (`{"text": "...", "answers": [...]}`) in `a2a_out` only when the next turn
   is expected to hit a slow backend call:

   - **Restricted to exact whole-utterance match:** compare only after trivial
     case/whitespace/edge-punctuation normalization. Never use substring,
     regex, or keyword scanning (compound or hedged replies like `"yes, wait, can I change the card?"` must never trigger a commit cue).
   - **Small list only:** keep `answers` tiny (typically 3 to 8 unambiguous
     whole-utterance tokens for one closed prompt); reject oversized lists in
     code so cues never turn into a phrase-matching engine.
   - **Heard-question guard:** never play a commit or confirmation cue
     ("Thanks, submitting that now") if the caller barged in before hearing the
     question or read-back. Pass `filler_text_delivered` in `a2a_in` so the
     specialist avoids repeating the same acknowledgement.

1. **Keep every callback-invoked tool registered on the agent, and never hide
   used tools.** A callback `Part.from_function_call(...)` targeting a tool not
   listed in the agent's `tools` array is dropped silently with no span or
   error. Likewise, hiding a tool after the model has already called it earlier
   in the session triggers `unexpected_function_call` fallbacks.

1. **Enforce single-source shared constants and `cxas-scrapi` compatibility.**

   - Any exact-match confirmation/negation word lists, envelope keys, warm-up
     sentinels, or `next_cue` helpers duplicated across orchestrator and
     specialist apps must come from a single shared folder with a sync-check
     script in CI so apps never drift.
   - Note that older `google-cloud-ces` client wheels lag on newer
     `RemoteAgentTool` fields (`apiAuthentication`, `statefulAgent`,
     `inputVariableMapping`, `outputVariableMapping`). Always verify mappings
     survived after pushing (do not assume silent stripping is harmless).
   - Never declare `current_date` in `variableDeclarations` (it is predefined by
     CES and formatted with a zone suffix such as
     `2026-10-05[America/New_York]`; split on `[` before parsing).

1. **Debug across app boundaries with session-ID collision awareness.** Every
   GECX specialist turns the incoming `contextId` into its own
   `conversation_id`.

   - **ADK (you control `contextId`):** allocate a distinct, app-prefixed
     `contextId` per specialist per call (for example `adk-pay-<uuid16>`,
     `adk-ptp-<uuid16>`); never share one across two specialists or reuse it
     across calls.
   - **CES-to-CES (`remoteAgentTool`):** the platform gives the specialist the
     orchestrator's session ID on the first call, so the orchestrator and every
     specialist share it. Whether a caller-supplied `contextId` changes that is
     not verified. When two apps store the same turn number, the first writer
     keeps it; usually the specialist's turn 1 (the warm-up) is lost, but a
     storage slowdown can make the orchestrator's opening turn the casualty.
     Cloud Logging and BigQuery exports keep every turn; only the stored
     conversation history (console, Conversations API, Insights) loses it.
     Per-app storage keying is a platform-side fix; ask Google Cloud support.
     When debugging, pull traces and Cloud Logging from the orchestrator **and**
     every invoked specialist (`cxas trace get <ID> --format json --include-raw --with-logs`) and chain them via `scripts/stitch_a2a_traces.py` to detect
     shared-ID overwrites, turn-count drift, and stale nonces. See
     [references/debugging-and-traces.md](references/debugging-and-traces.md).

## Step-by-Step Build Workflow

### Path A: CES-to-CES Orchestrator (`remoteAgentTool`)

1. **Define app boundaries and contracts first.** List the orchestrator and
   each specialist app, assign a single owner per backend API and credential,
   and freeze the `a2a_in` and `a2a_out` JSON keys (including `nonce`, `resume`,
   `status`, `handoff`, `next_cue`, and `transfer_reason`).
1. **Scaffold each app as its own CXAS directory** (e.g.,
   `apps/billing_orchestrator/`, `apps/payment_specialist/`,
   `apps/schedule_specialist/`). Each app has its own `app.json`, `agents/`,
   `tools/`, `toolsets/`, and `environment.json`.
1. **Declare wire variables in every app's `app.json`.** Declare `a2a_in`
   (`type: "OBJECT"`) in the orchestrator and every specialist, `a2a_out` in
   every specialist, and a dedicated `a2a_out_<specialist>` in the orchestrator.
1. **Create each specialist's `remoteAgentTool` JSON** in the orchestrator's
   `tools/<tool_name>/<tool_name>.json` (and an optional
   `executionType: "ASYNCHRONOUS"` twin for slow voice steps). See
   [references/wire-contract.md](references/wire-contract.md). Add the tool
   ID/name to the orchestrator root agent's `tools` list.
1. **Implement the callback contract:**
   - **Orchestrator `before_model`:** capture fresh `a2a_out_<specialist>` (only
     when echoed `nonce` matches), handle terminal `status` (`completed`,
     `transfer`) or specialist-to-specialist `handoff` without extra filler
     turns, unpack `next_cue`, forward new caller utterances (joining barge-in
     fragments where appropriate), and checkpoint disposition state beside each
     hop.
   - **Specialist `before_model`:** detect `"[warm-up]"` and return an empty ack
     after priming read caches; otherwise unpack `a2a_in` (restoring `resume`
     state when platform state was reset) before the specialist model or
     deterministic fast path runs.
   - **Specialist reply path (`after_model` / `before_model` exit):** serialize
     updated `resume`, `status`, optional `handoff`, optional `next_cue`, and
     the echoed `nonce` into `a2a_out`.
1. **Externalize target URLs per environment.** Keep environment-specific app
   URLs parameterized or rewritten via a single deploy script so dev URLs never
   leak into staging or production.
1. **Validate before pushing:**
   ```bash
   # Cross-app A2A contract check (a specialist is matched by the app ID in
   # its tool URL; when its directory name differs, pair it with
   # --map TOOL_NAME=APP_DIR, or it is reported unchecked as A2A016)
   python3 .agents/skills/cxas-a2a-agent/scripts/check_a2a_contract.py \
     --orchestrator apps/billing_orchestrator \
     --specialist apps/payment_specialist \
     --specialist apps/schedule_specialist

   # Structural lint per app
   for app_dir in apps/payment_specialist apps/schedule_specialist apps/billing_orchestrator; do
     cxas lint --app-dir "$app_dir"
   done
   ```
1. **Deploy specialists before the orchestrator (and verify mappings).** Push
   or import all participating apps together as one release slice: specialists
   first (backward-compatible on new optional `a2a_in` keys), orchestrator last.
   A specialist whose `remoteAgentTool` URL points at the app (not a pinned
   version or deployment) serves its **draft**, so its push is live at once:
   push in a quiet window, or pin the URL beyond dev.
   Re-fetch each deployed `remoteAgentTool` resource right after push to confirm
   `supportedInterfaces[0].url`, `inputVariableMapping`, and
   `outputVariableMapping` are intact.
1. **Verify with multi-turn live replays and voice checks.** Golden replay in
   CES is stateless and omits `context.state` and tool responses, so validate
   A2A flows with multi-turn live session replays in mock mode (covering warm-up,
   happy path, specialist-to-specialist handoff, transfer/escalation, mid-turn
   barge-in, and simulated specialist timeout).

### Path B: ADK-to-GECX Orchestrator (`google-adk`)

See [references/adk-orchestrator.md](references/adk-orchestrator.md) for full
code patterns, auth/IAM details, and VPC-SC notes.

1. **Build the GECX A2A HTTP+JSON client** targeting
   `POST .../apps/{app}[/versions/{v}|/deployments/{d}]/message:send` (pin a
   version or deployment beyond dev), using a single pooled `httpx.AsyncClient`
   and cached Google OAuth bearer tokens (`roles/ces.client` for
   `ces.sessions.runSession`, plus `ces.apps.get` if reading
   `extendedAgentCard`; no client ID/secret or key files).
1. **Send `a2a_in` via `metadata.gecx_a2a_agent_context.variables`** with a
   per-hop `nonce`, `call_id`, minimal `customer_context` (no bearer tokens or
   unneeded PII — remember GECX echoes all app variables unfiltered in the
   reply), and per-specialist `resume` blob.
1. **Mint a distinct, app-prefixed `contextId` per specialist**
   (`adk-<specialist>-<uuid16>`) and pre-warm the primary specialist with
   `"[warm-up]"` during session bootstrap.
1. **Wire `before_model_callback` (or a thin `BaseAgent` wrapper)** for
   deterministic routing on active specialist legs, same-turn `handoff`
   chaining (`max_hops_per_turn = 2`), minimal exact-match `next_cue` checks
   (list `<= 8`, heard-question guard), and direct verbatim `LlmResponse` relay.
1. **Log structured hop metadata** (`orchestrator_session_id`, `call_id`,
   `specialist`, `context_id`, `nonce`, `t_send`, `t_recv` — never raw
   unredacted `a2a_in` / `a2a_out` payloads on live data) so
   `scripts/stitch_a2a_traces.py` can chain ADK turns with GECX specialist
   traces.

## Debugging & Trace Chaining Workflow

When a multi-app conversation drops a slot, times out, or shows missing turns
(see [references/debugging-and-traces.md](references/debugging-and-traces.md)):

```bash
export CES_TRANSPORT=rest  # avoids gRPC 4 MB limit on audio conversations

# 1. Pull orchestrator trace (or export ADK structured hop log JSON)
cxas trace get "<ORCH_CONV_ID>" --app-name "<ORCH_APP>" \
  --format json --include-raw --with-logs --log-level INFO --out orch.json

# 2. Pull each specialist trace using its contextId from the orchestrator hops
cxas trace get "<SPEC_CONTEXT_ID>" --app-name "<SPEC_APP>" \
  --format json --include-raw --with-logs --log-level INFO --out spec_pay.json

# 3. Chain into one timeline and check for session-ID collisions / nonce drift
#    (add --tool payment=<REMOTE_TOOL_NAME> when the tool name lacks the label)
python3 .agents/skills/cxas-a2a-agent/scripts/stitch_a2a_traces.py \
  --orchestrator orch.json --specialist payment=spec_pay.json --format md
```

## Output Checklist

Before declaring an A2A build or change ready:

- [ ] `check_a2a_contract.py` exits `0` across the orchestrator and all
  specialist apps (for CES-to-CES builds).
- [ ] Every specialist writes to its own `a2a_out_<specialist>` variable on the
  orchestrator (CES) or its own state slot (ADK).
- [ ] `nonce` is minted per dispatch and echoed back before the orchestrator
  trusts `a2a_out`.
- [ ] No bearer tokens, raw secrets, or unnecessary PII are mapped through
  `a2a_in`, and raw GECX A2A replies (which echo app variables unfiltered) are
  never printed to unredacted logs on live data.
- [ ] Delegated turns use deterministic routing + direct verbatim response
  relay (zero extra orchestrator LLM calls), and any `next_cue` allowlist is
  small (`<= 8`) and exact whole-utterance match only.
- [ ] ADK: each specialist gets a distinct, app-prefixed `contextId` per call
  (no cross-specialist or cross-call collisions). CES-to-CES: the shared
  session ID is expected; stitched traces show no turn-count mismatch.
- [ ] `cxas lint` is clean on every modified CES app (ignoring only the
  expected predefined-variable notice on `current_date` if used).
- [ ] Deployed `remoteAgentTool` or ADK target URLs point to the intended
  environment (pinned version/deployment beyond dev) and preserve variable
  mappings.
- [ ] Specialists and orchestrator are packaged/deployed together in
  specialist-first order, with multi-turn mock replay covering handoff,
  transfer, and stitched trace verification (`stitch_a2a_traces.py`).
