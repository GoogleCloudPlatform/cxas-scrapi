---
name: cxas-a2a-agent
description: >-
  Architects, scaffolds, audits, and debugs multi-app CXAS (CES, GECX)
  Agent-to-Agent (A2A) systems using the orchestrator-plus-specialist pattern
  with RemoteAgentTool (agent-as-a-tool), explicit input/output variable
  mapping (a2a_in / a2a_out envelopes), nonce correlation, resume blobs, warm-up
  calls, and voice-safe delegation. Use when building a CXAS agent split across
  multiple independently deployed CES apps or external A2A endpoints, wiring
  remoteAgentTool and AgentCard JSON, carrying state across A2A hops, reducing
  cross-app voice latency, debugging reset specialist state, or migrating a
  large single-app agent to domain apps over A2A. Do not use for single-app
  agents with Jinja progressive disclosure (use cxas-self-steering-agent) or
  native audio-to-audio (live) voice model tuning (use
  cxas-composite-voice-agent-optimizer).
---

# CXAS Agent-to-Agent (A2A) Multi-App Pattern

Build multi-app CXAS agents where one **orchestrator** app owns the customer
session and invokes independent **specialist** apps as tools via
`remoteAgentTool` over the A2A protocol.

Read the bundled references before editing tool configs or callbacks:

- [references/wire-contract.md](references/wire-contract.md) — verified
  `remoteAgentTool` / `AgentCard` JSON shape (sync and async twins),
  `inputVariableMapping` / `outputVariableMapping`, `a2a_in` / `a2a_out`
  envelopes, nonce correlation, `contextId` + resume-blob persistence, and
  callback dispatch patterns.
- [references/voice-and-reliability.md](references/voice-and-reliability.md) —
  warm-up calls, the 10-second A2A timeout wall, async twins, specialist-owned
  wait cues (`next_cue`) with a heard-question guard, barge-in handling,
  mid-hop disposition checkpointing, credential isolation, multi-app deployment
  order, and platform quirks.

Run `scripts/check_a2a_contract.py` alongside `cxas lint` whenever you add or
modify a `remoteAgentTool`, variable mapping, or specialist app.

## When to Use A2A (vs. Other Skills in This Repo)

| Architecture | Use When | Skill |
| --- | --- | --- |
| Single app, one root agent | One team, shared release cycle, lowest voice latency (no network hop). | `cxas-self-steering-agent` |
| Single app, native sub-agents | Moderate modularization within one CES app and deployment boundary. | `cxas-agent-foundry` |
| **Multi-app A2A (`remoteAgentTool`)** | Domain apps are owned or released independently, require separate downstream credentials, reuse a specialist across channels/orchestrators, or hit single-app tool/variable ceilings. | **`cxas-a2a-agent`** |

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

2. **Treat the model as reader and callbacks as dispatcher on hot hops.** Once
   a customer enters an active specialist leg (for example, after identity and
   opening disclosures pass), forward the caller's bare utterance straight to
   the specialist from the orchestrator's `before_model` callback via
   `LlmResponse.from_parts([Part.from_function_call(...)])`. Skipping the
   orchestrator LLM on pass-through turns removes an entire model round trip per
   turn and avoids the orchestrator paraphrasing either the user's utterance or
   the specialist's legally required reply. Mark `remoteAgentTool.description`
   with `"SYSTEM USE ONLY: never call this yourself."` when callbacks own
   dispatch so the orchestrator LLM does not invent malformed calls.

3. **Carry full specialist state explicitly on every hop via variable
   mappings.** In CES A2A invocations, a specialist's session state can reset on
   turns after the first, while the orchestrator retains its own declared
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

4. **Do not forward downstream bearer tokens across A2A.** Each app must mint
   its own downstream API credential (via its own toolset/auth config or token
   tool). Passing bearer tokens inside `a2a_in` exposes credentials in cross-app
   session histories/logs and widens blast radius if tokens are valid across
   accounts.

5. **Design for the 10-second A2A timeout wall and mid-hop disconnects.**
   - **Pre-warm early:** During the opening turn (in parallel with disclosure
     delivery), dispatch a lightweight `"[warm-up]"` call to the primary
     specialist so it resolves its `contextId` and primes any read cache (such
     as saved payment methods) before the caller answers.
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

6. **Keep wait cues specialist-owned and gate them on heard speech.** Have the
   specialist return an optional `next_cue` (`{"text": "...", "answers": [...]}`)
   in `a2a_out` declaring the brief acknowledgement line the orchestrator may
   play before forwarding a matching reply on a slow step. Never play a commit
   or confirmation cue ("Thanks, submitting that now") if the caller barged in
   before hearing the question or read-back. Pass `filler_text_delivered` in
   `a2a_in` so the specialist avoids repeating the same acknowledgement.

7. **Keep every callback-invoked tool registered on the agent, and never hide
   used tools.** A callback `Part.from_function_call(...)` targeting a tool not
   listed in the agent's `tools` array is dropped silently with no span or
   error. Likewise, hiding a tool after the model has already called it earlier
   in the session triggers `unexpected_function_call` fallbacks.

8. **Enforce single-source shared constants and `cxas-scrapi` compatibility.**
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

## Step-by-Step Build Workflow

1. **Define app boundaries and contracts first.** List the orchestrator and
   each specialist app, assign a single owner per backend API and credential,
   and freeze the `a2a_in` and `a2a_out` JSON keys (including `nonce`, `resume`,
   `status`, `handoff`, `next_cue`, and `transfer_reason`).
2. **Scaffold each app as its own CXAS directory** (e.g.,
   `apps/billing_orchestrator/`, `apps/payment_specialist/`,
   `apps/schedule_specialist/`). Each app has its own `app.json`, `agents/`,
   `tools/`, `toolsets/`, and `environment.json`.
3. **Declare wire variables in every app's `app.json`.** Declare `a2a_in`
   (`type: "OBJECT"`) in the orchestrator and every specialist, `a2a_out` in
   every specialist, and a dedicated `a2a_out_<specialist>` in the orchestrator.
4. **Create each specialist's `remoteAgentTool` JSON** in the orchestrator's
   `tools/<tool_name>/<tool_name>.json` (and an optional
   `executionType: "ASYNCHRONOUS"` twin for slow voice steps). See
   [references/wire-contract.md](references/wire-contract.md). Add the tool
   ID/name to the orchestrator root agent's `tools` list.
5. **Implement the callback contract:**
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
6. **Externalize target URLs per environment.** Keep environment-specific app
   URLs parameterized or rewritten via a single deploy script so dev URLs never
   leak into staging or production.
7. **Validate before pushing:**
   ```bash
   # Cross-app A2A contract check
   python3 .agents/skills/cxas-a2a-agent/scripts/check_a2a_contract.py \
     --orchestrator apps/billing_orchestrator \
     --specialist apps/payment_specialist \
     --specialist apps/schedule_specialist

   # Structural lint per app
   for app_dir in apps/payment_specialist apps/schedule_specialist apps/billing_orchestrator; do
     cxas lint --app-dir "$app_dir"
   done
   ```
8. **Deploy specialists before the orchestrator (and verify mappings).** Push
   or import all participating apps together as one release slice: specialists
   first (backward-compatible on new optional `a2a_in` keys), orchestrator last.
   Re-fetch each deployed `remoteAgentTool` resource right after push to confirm
   `supportedInterfaces[0].url`, `inputVariableMapping`, and
   `outputVariableMapping` are intact.
9. **Verify with multi-turn live replays and voice checks.** Golden replay in
   CES is stateless and omits `context.state` and tool responses, so validate
   A2A flows with multi-turn live session replays in mock mode (covering warm-up,
   happy path, specialist-to-specialist handoff, transfer/escalation, mid-turn
   barge-in, and simulated specialist timeout).

## Output Checklist

Before declaring an A2A build or change ready:

- [ ] `check_a2a_contract.py` exits `0` across the orchestrator and all
  specialist apps.
- [ ] Every specialist writes to its own `a2a_out_<specialist>` variable on the
  orchestrator.
- [ ] `nonce` is minted per dispatch and echoed back before the orchestrator
  trusts `a2a_out_<specialist>`.
- [ ] No bearer tokens or raw secrets are mapped through `a2a_in`.
- [ ] `cxas lint` is clean on every modified app (ignoring only the expected
  predefined-variable notice on `current_date` if used).
- [ ] Deployed `remoteAgentTool` URLs point to the intended environment and
  preserve `inputVariableMapping` / `outputVariableMapping`.
- [ ] Specialists and orchestrator are packaged/deployed together in
  specialist-first order, with multi-turn mock replay covering handoff and
  transfer paths.
