# Debugging A2A Conversations: Traces, Logs & Session-ID Collisions

An A2A conversation spans at least two independent session runtimes (the
orchestrator — either CES or ADK — plus one or more GECX specialist apps).
Debugging a failure, latency spike, or dropped slot requires pulling traces and
Cloud Logging from **every participating app** and chaining them into one
timeline.

## 1. Correlation IDs You Must Record on Every Hop

Log or store these fields on every outgoing A2A hop (without logging raw PII or
secrets):

| Field | Where it lives | Role in trace stitching |
| --- | --- | --- |
| `orchestrator_session_id` | CES orchestrator `conversation_id`, or ADK `session.id` | Root conversation key |
| `call_id` / `correlation_id` | `a2a_in.call_id` (dashed UUID) | Cross-app and downstream API correlation |
| `specialist_app` | `projects/{p}/locations/{loc}/apps/{app}` | Identifies which CES app holds the sub-trace |
| `context_id` | A2A `message.contextId` | **Becomes the GECX specialist's `conversation_id`** |
| `nonce` | `a2a_in.nonce` and echoed `a2a_out.nonce` | 1:1 per-hop join key; detects stale envelopes |
| `t_send` / `t_recv` | Client UTC timestamps (ISO-8601) | Fallback join key and A2A wire-overhead calculation |

## 2. Session-ID Collision Awareness (Read Before Pulling Traces)

Because GECX maps incoming `contextId` directly to the specialist's
`conversation_id` (session ID), ID reuse creates subtle storage and debugging
bugs:

1. **CES-to-CES shared session ID overwrite (missing Turn 1 / sparse turns):**
   When a CES orchestrator and specialist share the same session ID (especially
   during a parallel turn-1 `"[warm-up]"`), conversation-storage writes keyed
   without app or source-action disambiguation can overwrite turns. Symptoms:
   - The orchestrator transcript is missing its opening greeting/disclosure
     turn even though the caller heard it on the audio recording.
   - The specialist trace shows fewer turns than the orchestrator's
     `remoteAgentTool` call count.
   **How it happens:** stored turns are keyed by session and turn number, not
   by app. When two apps store the same turn number, the first writer keeps it
   and the second write is dropped. Normally the orchestrator writes its turn 1
   first, so the specialist's turn-1 warm-up is the one lost; a slowdown in
   conversation storage can reverse the race and drop the orchestrator's opening
   turn instead. The loss is in the stored conversation history only: Cloud
   Logging and BigQuery exports keep every turn, so they are the source to trust
   when the transcript view and the export disagree.
   **Mitigation:** Use distinct, app-prefixed `contextId` values per specialist
   wherever the client controls `contextId` (ADK). In CES-to-CES the shared ID is
   set by the platform: `stitch_a2a_traces.py` reports it as `INFO`, raised to
   `WARNING` only when the same specialist also shows a turn-count mismatch.
   Cross-check turn counts against orchestrator tool spans and Cloud Logging,
   and request per-app storage keying from Google Cloud support if overwrites
   occur.
2. **ADK-to-GECX `contextId` reuse across specialists or runs:**
   - **Never** pass the raw ADK `session.id` as `contextId` to two different
     GECX specialist apps (for example Payment and PTP). Always prefix by
     specialist: `adk-pay-<uuid16>`, `adk-ptp-<uuid16>`.
   - **Never** reuse a `contextId` when switching test profiles or starting a
     new customer call — reset `gecx_<specialist>_context_id` and `_a2a_resume_*`
     together.
   - If you omit `contextId` on Turn 1, GECX mints one and returns it in
     `response.message.contextId`; persist it immediately and reuse it only for
     that specialist on that call.
3. **Platform specialist state reset after Turn 1:**
   Even with a sticky `contextId`, a specialist's runtime session variables can
   reset on subsequent turns. Verify in the specialist trace whether `a2a_in`
   (including `resume`) arrived on every turn and whether `a2a_out.nonce`
   matched `a2a_in.nonce`.
4. **Barge-in transcript chunk hiding:**
   On voice channels, an interrupted user turn can be stored with an
   interruption-context chunk at index `0` and the spoken `transcript` at chunk
   index `> 0`. If a viewer only reads chunk `0`, the caller's words vanish from
   the user bubble and appear only inside the orchestrator's A2A `task` tool
   argument. Always inspect **all** chunks in each message.

## 3. Step-by-Step: Pulling Orchestrator + Specialist Traces & Logs

### Step 1: Pull the orchestrator trace

**CES orchestrator:**

```bash
# Use REST transport when audio is present (avoids gRPC 4 MB limit).
export CES_TRANSPORT=rest

cxas trace get "<ORCH_CONV_ID>" \
  --app-name "projects/<P>/locations/<LOC>/apps/<ORCH_APP>" \
  --format json --include-raw --with-logs --log-level INFO \
  --out orch_trace.json
```

**ADK orchestrator:**

Export the ADK session events (or your client's structured hop log) as JSON
containing `{turn, specialist_app, context_id, nonce, task, spoken_response,
outcome, t_send, t_recv}`. For Vertex AI Agent Engine or GKE deployments, pull
orchestrator runtime logs from Cloud Logging filtered by `session_id` or
`call_id`.

### Step 2: Discover every specialist `contextId`

- **From a CES orchestrator trace (`orch_trace.json`):** inspect every
  `tool_call` / `tool_response` entry targeting your `remoteAgentTool`s. Look
  for `contextId` / `context_id` in tool args or `message.context_id` in the
  tool response, plus `a2a_in.nonce` and `a2a_in.call_id`.
- **From an ADK orchestrator:** read `state["gecx_<specialist>_context_id"]` or
  the structured hop log emitted by your A2A client.
- **Fallback when `contextId` is missing or collided:**
  ```bash
  # List recent specialist conversations in the same time window
  cxas trace list \
    --app-name "projects/<P>/locations/<LOC>/apps/<SPEC_APP>" \
    --time-filter 24h --format json

  # Search specialist transcript text (note: searches user/agent text ONLY,
  # NOT tool args, variables, or nonces)
  cxas trace search "<distinct phrase from user utterance>" \
    --app-name "projects/<P>/locations/<LOC>/apps/<SPEC_APP>" \
    --time-filter 24h --format json
  ```
  To locate a specialist session by `call_id` or `nonce` (which are in
  variables, not transcript text), query Cloud Logging for the specialist
  project/app with `call_id` or `nonce`.

### Step 3: Pull each specialist trace and Cloud Logging

Run `cxas trace get` for **every** specialist `contextId` discovered in Step 2:

```bash
cxas trace get "<SPEC_CONTEXT_ID>" \
  --app-name "projects/<P>/locations/<LOC>/apps/<SPEC_APP>" \
  --format json --include-raw --with-logs --log-level INFO \
  --out spec_payment_trace.json

# Pull full INFO/WARNING/ERROR logs separately if needed
cxas trace logs "<SPEC_CONTEXT_ID>" \
  --app-name "projects/<P>/locations/<LOC>/apps/<SPEC_APP>" \
  --level INFO --format json > spec_payment_logs.json
```

### Step 4: Chain orchestrator + specialists into one conversation timeline

Run the bundled offline stitcher to merge orchestrator and specialist JSON
traces into a single chronological conversation view and automatically check
for session-ID collisions, missing turns, and nonce mismatches:

```bash
python3 .agents/skills/cxas-a2a-agent/scripts/stitch_a2a_traces.py \
  --orchestrator orch_trace.json \
  --specialist payment=spec_payment_trace.json \
  --specialist ptp=spec_ptp_trace.json \
  --format md
```

A CES orchestrator tool call counts as a hop only when it carries the A2A
`task` / `contextId` arguments and its tool name contains the specialist label
(or its `contextId` matches the specialist trace). When a remote tool's name
does not contain the label, name it explicitly with `--tool LABEL=TOOL_NAME`
(repeatable). Each hop in the report says how its specialist turn was joined:
by `nonce`, by `time` window, or by `sequence` (the next unused turn, the
weakest join). Cloud Logging rows are read from the `--with-logs` output of
`cxas trace get`.

Use `--format json` for machine-readable output or CI triage.

## 4. How the Stitcher Chains & Validates Turns

1. **Primary join key — `(specialist_app, context_id, nonce)`:**
   Matches each orchestrator A2A hop to the exact specialist turn whose
   `a2a_in.nonce` / `a2a_out.nonce` equals the hop's `nonce`.
2. **Secondary join key — `(context_id, timestamp window)`:**
   When `nonce` is absent (for example legacy apps or `[warm-up]` turns without
   an echoed envelope), matches the specialist turn whose `start_time` falls
   within `[t_send - 2s, t_recv + 2s]` (or by sequential hop index when
   timestamps are missing).
3. **Anomaly & collision checks:**
   - **Session-ID collision (`COLLISION_SHARED_ID`):** orchestrator and a
     specialist share the exact same `conversation_id`, or two distinct
     specialists share the same `context_id`.
   - **Turn count drift (`TURN_COUNT_MISMATCH`):** orchestrator dispatched `N`
     hops to a specialist `context_id`, but the specialist trace contains fewer
     (or more) turns — classic symptom of storage overwrite or reused
     `context_id` across calls.
   - **Stale envelope (`NONCE_MISMATCH`):** `a2a_out.nonce` does not match the
     dispatched `a2a_in.nonce`.
   - **Unmatched hop (`UNMATCHED_HOP`):** orchestrator recorded a specialist
     call (often a 10-second A2A timeout or unlogged error) with no matching
     specialist turn.
4. **Per-hop latency decomposition:**
   - `orchestrator_pre_hop_ms`: time from user turn start to A2A dispatch
     (should be near `0 ms` with deterministic routing).
   - `specialist_turn_ms`: `duration_ms` from the matched specialist turn.
   - `a2a_wire_overhead_ms`: `(t_recv - t_send) - specialist_turn_ms` (network
     + A2A serialization + auth overhead).
   - `orchestrator_post_hop_ms`: time from A2A return to user-visible reply
     (should be near `0 ms` with direct verbatim relay).
