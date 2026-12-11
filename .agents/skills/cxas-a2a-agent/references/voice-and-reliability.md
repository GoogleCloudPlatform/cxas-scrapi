# Voice Latency, Reliability & Platform Gotchas for A2A

Multi-app A2A adds a network hop (typically a few hundred milliseconds of
orchestration overhead plus specialist model and API time) and splits execution
across independent session runtimes. The patterns below prevent the most common
production voice defects.

## 1. Cutting Perceived Voice Latency

- **Skip the orchestrator LLM on delegated turns.** Route plain pass-through
  turns directly in the orchestrator's `before_model` callback once a
  specialist owns the conversation leg. Reserve the orchestrator LLM for
  opening/identity turns and genuine cross-domain escalations.
- **Pre-warm the primary specialist during the opening turn.** Emit the
  `"[warm-up]"` tool call in parallel with your opening disclosure or greeting
  turn. Warm-up pays the initial session setup (`contextId`) and can populate a
  short-lived read cache for slow downstream lookups (for example, saved
  payment methods) while the caller listens to the greeting.
- **Keep a small deterministic fast path inside high-volume specialists
  (optional).** For closed yes/no or exact-pick questions whose last prompt is
  known, a specialist can arm expected whole-utterance matches (never substring
  or keyword matching) and call its recording tool directly without an extra
  model pass. Rules:
  - Keep irreversible write/submit and transfer tools gated conservatively;
    refuse replies that start with negation or hedging (e.g., "I guess", "I
    think", "maybe").
  - Only bypass the follow-up model call on a strict whole-utterance answer
    (bare date, bare figure, exact option pick, or unambiguous yes). Route
    everything else — questions, side remarks, compound replies — to the model.
  - Validate the fast path against a shadow mode or offline test suite before
    enabling it on live calls.
- **Remember the 10-second A2A timeout wall.** Long downstream writes crossing
  ~10 seconds time out at the A2A boundary even when the backend finishes
  committing afterward. Move slow reads earlier (during warm-up), pass an
  idempotency key on mutations, and if a submit hop times out, avoid telling
  the caller the transaction definitively failed without verifying status first
  (transfer to a live agent or instruct them to watch for confirmation).
- **Async twins for slow steps.** If a voice step regularly exceeds 3 to 4
  seconds, declare an `executionType: "ASYNCHRONOUS"` twin of the same
  `remoteAgentTool` (same URL and variable mappings, named `<tool>_async`).
  Gate async mode behind a feature flag and roll it out separately from wire
  contract changes so text sims and voice canaries stay isolated.

## 2. Specialist-Owned Wait Cues (`next_cue`) & Barge-In Safety

Centralizing filler phrases inside the orchestrator causes mismatched lines
(for example, saying "Submitting your payment" when the specialist is actually
re-asking an unclear question).

- **Declare `next_cue` on the specialist (exact-match only, small list).**
  Return `{"text": "<short neutral line>", "answers": [...]}` in `a2a_out`
  alongside the question that expects a slow next turn. Keep `answers` small
  (typically 3 to 8 unambiguous whole-utterance tokens for one closed prompt)
  and check only **exact whole-utterance match** after trivial
  case/whitespace/edge-punctuation normalization — never substring, regex, or
  keyword matching — before speaking `text` ahead of
  `Part.from_function_call(...)`. Compound or hedged replies (such as `"yes,
  wait, can I change the card?"`) must never trigger a commit cue.
- **Gate cues on whether the caller actually heard the question.** If the
  caller barged in while a read-back or authorization script was still playing,
  suppress commit/submit cues (such as "Thanks, I am getting that noted" or
  "Submitting that now") even if the transcribed word was `"Okay."` or
  `"Yes."`. Otherwise the orchestrator announces submission while the
  specialist rightly repeats the truncated read-back.
- **Pass `filler_text_delivered` downstream** so the specialist strips or avoids
  repeating the exact line the orchestrator already played.
- **Deduplicate stacked barge-in fragments.** On noisy voice calls, rapid
  interruptions can send multiple short fragments across consecutive turns,
  causing a slow specialist reply to arrive after the caller has started the
  next fragment ("user did not hear the last agent response"). Fold
  back-to-back interrupted fragments when appropriate and instruct specialist
  models to emit a short neutral floor-holding line (`"Go ahead."`) for clearly
  unfinished thoughts instead of repeating the full prompt on every fragment.
- **Protect mandatory verbatim disclosures.** Mark legal disclosures with
  `Part.from_customized_response(content=..., disable_barge_in=True)` when
  compliance requires full playback, and suppress transient system-retry lines
  if a fast lookup retry already succeeded inside the greeting window.
- **Disambiguate `"full"` / relative phrases and hedged consent.** In
  specialist prompts and tool descriptions, specify whether `"full"` or `"all
  of it"` means the *amount just offered* or the *total account balance*, and
  always read back any future-dated or large amount before submitting. Confirm
  hedged payment-method choices once instead of treating uncertainty as final
  selection.

## 3. Reliability, Disconnects & Logging

- **Checkpoint disposition beside every outgoing A2A hop.** If a caller hangs
  up while an A2A tool call is still in flight, the remote-disconnect callback
  may never reach the orchestrator, leaving the external telephony disposition
  `null`. Emit an idempotent bridge/state write with the latest known
  disposition alongside every specialist call so an abrupt mid-hop drop still
  leaves an accurate record.
- **Distinguish idempotent vs. row-creating writes before retrying.**
  - Full-record state updates (PUT / replace keyed by session ID) are safe to
    retry on `404` / `5xx` / timeout.
  - Row-creating outcome or tracker endpoints (`POST`) must **not** be retried
    on timeout or `5xx` unless the downstream service guarantees deduplication
    by call ID. Always retain and log the downstream error body when a call
    returns a non-success business status (even over HTTP `200` / `201`).
- **Watch for shared-session-ID storage collisions.** When an orchestrator and
  specialists share the same session identifier (for example during a parallel
  turn-1 `"[warm-up]"`), conversation-storage writes keyed without the app or
  source action ID can overwrite turns (appearing as missing opening lines or
  sparse specialist turn logs even though the audio was spoken). Keep distinct,
  app-prefixed `contextId` values per specialist where feasible, verify turn
  logging across all apps with `scripts/stitch_a2a_traces.py` (see
  [references/debugging-and-traces.md](debugging-and-traces.md)), and request
  per-source-action storage keying from Google Cloud support if collisions
  appear.
- **Transcript export views with barge-in.** An interrupted voice turn can be
  stored as an interruption-context chunk followed by the spoken `transcript`
  chunk. Downstream analytics dashboards and export SQL queries should read
  *every* chunk in the user message (not just chunk index 0); otherwise
  interrupted caller utterances appear only inside the orchestrator's A2A
  `task` tool argument while the transcript shows stacked agent replies.
- **Handle terminal closes cleanly.** On hang-up closes, issue
  `Part.from_end_session(reason=..., escalated=False)` once and verify on live
  telephony traces that the media line drops promptly after the farewell audio
  plays rather than looping turns into silence.

## 4. Security & Multi-App Operations

- **Per-app credential minting.** Never pass downstream OAuth/bearer tokens or
  API keys across `a2a_in`. Each specialist app should authenticate to its own
  backend using its own toolset authentication or Secret Manager-backed token
  exchange, paired with data-loss-prevention masking on logs.
- **Shared-block single source of truth.** Because each CES app is pushed as a
  self-contained directory, shared Python helpers (whole-utterance yes/no sets,
  envelope key constants, `next_cue` builders, strict-answer validators) must
  live in one shared directory and be synced into each app by a script with a
  `--check` mode enforced in CI. Never hand-edit synced copies in only one app.
- **Deploy order and atomic promotion.**
  1. Make schema changes to `a2a_in` and `a2a_out` backward-compatible first
     (optional keys with safe defaults).
  2. Push or import **specialists first**, then the **orchestrator**.
  3. After pushing the orchestrator, read back each deployed `remoteAgentTool`
     resource via the CES API to verify that target URLs,
     `inputVariableMapping`, and `outputVariableMapping` are present and match
     the target environment.
  4. Never share a draft specialist app directly with a production orchestrator;
     pin production traffic to reviewed versions or dedicated environments.
- **Testing strategy.**
  - Run `scripts/check_a2a_contract.py` + `cxas lint` on every app before push.
  - Run offline unit tests over callback Python code in the exact form deployed
    to CES (including `a2a_in` missing/empty, stale `nonce`, `handoff` chains,
    and simulated timeout errors).
  - Remember that golden replay in CES is stateless (no `context.state` or tool
    responses). Validate real cross-app behavior with multi-turn live session
    replays against deployed apps with backend mocks enabled, plus audio barge-in
    and background-noise runs (`cxas evals report --modality audio`).

## 5. Quick Reference: Platform Quirks That Bite A2A Apps

| Quirk | Consequence | Mitigation |
| --- | --- | --- |
| Specialist session state resets after turn 1 | **Declared** variables go back to their defaults on every turn after the first; **undeclared** keys (for example `_resume`, `_own_token`) survive | Map full `a2a_in` (including `resume`) on every hop and persist `a2a_out_<name>` on the orchestrator; keep per-leg caches (minted tokens, read results) in undeclared keys |
| Platform markup in `task` (a `<context>…</context>` notice such as a barge-in or silence notice) | The hop fails with `400 INVALID_ARGUMENT` | Strip platform markup before forwarding; barge-in notices arrive as their own user message, so pass what the caller heard in `a2a_in` instead |
| Empty `task` | The call arrives variables-only and the specialist never runs | Always send the caller's words or an explicit sentinel such as `"[warm-up]"` |
| A specialist guardrail blocks the turn | The reply comes back with its fixed guardrail text and **nothing mapped** in `a2a_out` | Keep a list of every specialist's guardrail replies on the orchestrator and handle them explicitly; otherwise the hop looks like a dead wire |
| JSON in an agent's own earlier replies | On composite models, JSON in prior agent turns sharply raises thought-leakage kills (JSON inside `task` does not) | Relay plain spoken text only; carry structure in mapped variables |
| `429` / `RESOURCE_EXHAUSTED` on a hop | Looks like a broken specialist or a routing bug | Usually the project's per-model token quota, shared by every session (tests, sweeps, simulators). Check the response log's quota message before debugging the agent |
| Async remote-agent calls (`executionType: ASYNCHRONOUS`) | Return `pending` at once; in bidi, completion starts a new turn with no caller input. A sync turn sent to the same specialist while the async one runs executes concurrently, and the async turn's saved state then overwrites what the sync turn wrote | Never overlap a sync call with an in-flight async call to the same specialist; wait for the completion turn |
| A remote agent tool with a very short name (observed with `ptp`) | A callback's `function_call` was logged but never executed (no response, nothing in the specialist) | Use descriptive tool names (`promise_to_pay`) and confirm each callback-fired tool produces a response span |
| More than 10 steps in one turn, or a callback running past ~29 s | Both end with the platform fallback line ("Hmm, I'm having trouble with that…"), not an agent message | Count steps (tool calls + transfers, including relay, handoff chaining and checkpoint writes) and give backend calls made from callbacks a deadline well under the callback budget |
| `cxas pull` to refresh source | The client does not carry the mapping fields, so a pulled tool JSON loses `inputVariableMapping` / `outputVariableMapping` | Never refresh tool source from a pull; read mappings back from the deployed resource after every push |
| Very large specialist replies (big `flows` / slot-filling configs) | The caller fails to parse the reply (`EOFException` in `diagnostic_info`) | Keep large configs out of span attributes and per-pass tool results in the specialist |
| Console edits to variable mappings | Silently wiped on next `cxas push` | Keep `inputVariableMapping` / `outputVariableMapping` in source JSON and verify post-push |
| Older `google-cloud-ces` client wheels | May lack descriptors for newer `RemoteAgentTool` fields during local checks | Keep `cxas-scrapi` current and inspect deployed tool JSON after push |
| `Part.from_function_call` to an unlisted tool | Dropped silently (no error, no span) | Register every callback-called tool (including `*_async` twins) on the agent's `tools` list |
| `Part.from_end_session` from a callback | Runs as an `end_session` tool call, and silently does not disconnect when `end_session` is not in the active agent's `tools` list | Register `end_session` on every agent that can end the call |
| Hiding a tool already used in the session | Triggers `unexpected_function_call` fallback to the caller | Keep tool attached and guard disallowed calls in instructions / tool return payload |
| `Part.from_text` + `response.partial = True` with `function_call` | Silently drops the `function_call` | Never set `partial = True` when `parts` contains a function call |
| Declaring `current_date` in `app.json` | Conflicts with reserved predefined variable; value includes `[Region/Zone]` | Omit from `variableDeclarations`; split on `[` before parsing date |
| `urllib` / `requests` in sandbox tools | Blocked from reaching external hosts in the CES tool sandbox | Prefer OpenAPI toolsets (for managed auth/egress) or the runtime-provided HTTP helper |
| Python tool docstrings edited as changelog notes | Import regenerates the model-visible tool description from the docstring | Put change history in `#` comments outside the docstring |
| `{var}` vs. `{{var}}` in instructions | Different substitution engines; mixing fails silently | Stick consistently to your app's chosen templating convention and inspect rendered output |
