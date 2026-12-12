# A2A Wire Contract & Callback Patterns

This reference documents the exact `remoteAgentTool` configuration, variable
mappings, state envelope, and callback glue for multi-app CXAS agents built on
the Agent-to-Agent (A2A) protocol.

## 1. `remoteAgentTool` JSON Schema

Place each tool at `tools/<tool_name>/<tool_name>.json` inside the orchestrator
app directory. The shape below is the tool JSON as CES stores it. Older
`google-cloud-ces` client releases do not yet carry every field (the variable
mappings and `statefulAgent` among them), so check a pushed tool against the
CES API rather than against local client types:

```json
{
  "name": "call_payment_specialist",
  "executionType": "SYNCHRONOUS",
  "displayName": "call_payment_specialist",
  "remoteAgentTool": {
    "name": "call_payment_specialist",
    "description": "SYSTEM USE ONLY: never call this yourself. A2A specialist that owns amount negotiation, payment method selection, authorization disclosure, and submission.",
    "agentCard": {
      "name": "call_payment_specialist",
      "description": "A2A specialist for billing payments",
      "supportedInterfaces": [
        {
          "url": "https://ces.googleapis.com/v1/projects/<PROJECT_ID>/locations/<LOCATION>/apps/<SPECIALIST_APP_ID>",
          "protocolBinding": "HTTP+JSON",
          "protocolVersion": "1.0"
        }
      ],
      "version": "1.0.0",
      "skills": [
        {
          "id": "handle_payment",
          "name": "handle_payment",
          "description": "Process a payment turn. The orchestrator supplies the bare caller utterance in task and passes structured state through inputVariableMapping.",
          "tags": ["payment"],
          "inputModes": ["json"]
        }
      ]
    },
    "statefulAgent": true,
    "inputVariableMapping": {
      "a2a_in": "a2a_in"
    },
    "outputVariableMapping": {
      "a2a_out": "a2a_out_payment"
    }
  }
}
```

### Mapping Direction (Common Bug)

Both `inputVariableMapping` and `outputVariableMapping` are keyed by **remote
(specialist) variable name → local (orchestrator) variable name**:

- `"inputVariableMapping": {"<specialist_var>": "<orchestrator_var>"}` copies
  the orchestrator's variable into the specialist before the specialist turn.
- `"outputVariableMapping": {"<specialist_var>": "<orchestrator_var>"}` copies
  the specialist's variable back into the orchestrator after the turn.

Give every specialist a unique orchestrator target key (`a2a_out_payment`,
`a2a_out_schedule`). Do not map two different specialists to the same
`a2a_out` key, because a stale output from specialist A can be misread when
routing switches to specialist B.

### Optional Fields on `RemoteAgentTool`

- `apiAuthentication`: required when calling an external A2A server or a
  cross-project endpoint that does not rely on default service-agent auth.
- `statefulAgent`: when `true`, CES persists the `context_id` returned by the
  remote agent for the duration of the session on that tool. Still send the
  full `resume` blob inside `a2a_in` (see Section 3) so a reset or re-routed
  remote turn recovers without losing collected slots.
- `protocolBinding`: one of `HTTP+JSON` (standard for CES-to-CES), `JSONRPC`,
  or `GRPC`.
- `executionType: "ASYNCHRONOUS"`: optional twin pointing to the same
  `supportedInterfaces[0].url` and identical variable mappings, named
  `<tool_name>_async`, used only on known slow turns (such as payment
  submission) when you want the orchestrator to yield spoken progress updates
  while the call executes.

### Declaring Wire Variables in `app.json`

In the **orchestrator** `app.json`:

```json
{
  "variableDeclarations": [
    {
      "name": "a2a_in",
      "description": "Structured request envelope sent from orchestrator to specialist on each A2A hop.",
      "schema": { "type": "OBJECT", "required": [], "default": {} }
    },
    {
      "name": "a2a_out_payment",
      "description": "Structured response envelope returned by the payment specialist.",
      "schema": { "type": "OBJECT", "required": [], "default": {} }
    },
    {
      "name": "a2a_out_schedule",
      "description": "Structured response envelope returned by the schedule specialist.",
      "schema": { "type": "OBJECT", "required": [], "default": {} }
    }
  ]
}
```

In each **specialist** `app.json`, declare `a2a_in` and `a2a_out` with the same
`OBJECT` schema (`"required": [], "default": {}`).

## 2. Externalizing Target URLs Across Environments

A CES-to-CES `supportedInterfaces[0].url` embeds `<PROJECT_ID>`, `<LOCATION>`,
and `<SPECIALIST_APP_ID>`. Never promote an orchestrator bundle across dev,
UAT, and production without rewriting those URLs via your deployment script (or
`environment.json` overrides where supported) and verifying the pushed tool
JSON via the CES API afterward.

## 3. Envelope Contract (`a2a_in` and `a2a_out`)

Send the **complete** `a2a_in` object on every hop (the variable mapping
replaces the specialist's variable rather than deep-merging it). Keep `task` as
the bare caller utterance so logs and transcripts stay readable.

### `a2a_in` (Orchestrator → Specialist)

```json
{
  "schema_version": 1,
  "nonce": "9f3c2a7e1b04",
  "call_id": "session-12345",
  "warm_up": false,
  "mock_mode": false,
  "channel": "VOICE",
  "customer_context": {
    "account_id": "ACCT-001",
    "amount_due": "120.00",
    "due_date": "2026-01-15"
  },
  "handoff_payload": {},
  "resume": {},
  "filler_text_delivered": "",
  "barge_in": {
    "interrupted": false,
    "heard_text": ""
  },
  "flags": {}
}
```

Do **not** include `bearer_token`, `access_token`, `api_key`, or raw secrets in
`a2a_in`. Each specialist acquires its own downstream token locally.

### `a2a_out` (Specialist → Orchestrator)

```json
{
  "schema_version": 1,
  "nonce": "9f3c2a7e1b04",
  "status": "in_progress",
  "reason": "",
  "handoff": null,
  "outcome_summary": {
    "journey_stage": "AMOUNT_COLLECTED",
    "disposition": "PENDING"
  },
  "next_cue": {
    "text": "Thanks, I am submitting that now.",
    "answers": ["yes", "go ahead", "confirm"]
  },
  "question_id": "confirm_authorization",
  "resume": {
    "step": "await_auth",
    "amount": "120.00",
    "date": "2026-01-10",
    "method_id": "pm_0001",
    "notify_once_flags": []
  }
}
```

Recommended closed set for `status`:

- `"warmed"` — response to `"[warm-up]"`; do not relay text to the caller.
- `"in_progress"` — relay the specialist's reply text and keep routing future
  turns to this specialist.
- `"handoff"` — switch active specialist immediately using
  `handoff = {"target": "call_schedule_specialist", "payload": {...}, "forward_utterance": "..."}`
  inside the same turn (no awkward pause asking the caller to repeat).
- `"completed"` — relay closing confirmation, write final interaction/outcome
  records, and end (or return to orchestrator wrap-up).
- `"transfer"` — trigger live-agent escalation using `reason` and write
  transfer metadata before calling `Part.from_end_session(reason=..., escalated=True)`.

## 4. Callback Implementation Sketch

Follow the CES sandbox callback API documented in
`cxas-agent-foundry/references/callback-api.md` (use factory helpers
`Part.from_text`, `Part.from_function_call`, `Part.from_end_session`, and
`LlmResponse.from_parts`; never pass `partial=True` alongside a
`function_call`).

### Orchestrator `before_model` Dispatch

```python
import uuid
from typing import Any, Optional

WARM_UP_TASK = "[warm-up]"
NO_UTTERANCE_TASK = "[no-utterance]"


def dispatch_specialist(
    callback_context: Any,
    tool_name: str,
    user_text: str,
    *,
    warm_up: bool = False,
    cue_text: str = "",
    handoff_payload: Optional[dict[str, Any]] = None,
) -> Any:
    """Populate a2a_in with a fresh nonce and emit the tool call."""
    state = callback_context.state
    nonce = uuid.uuid4().hex[:12]
    resumes = dict(state.get("_a2a_resumes") or {})

    state["a2a_in"] = {
        "schema_version": 1,
        "nonce": nonce,
        "call_id": state.get("call_id", ""),
        "warm_up": warm_up,
        "mock_mode": bool(state.get("use_mock_apis", False)),
        "customer_context": dict(state.get("customer_context") or {}),
        "handoff_payload": dict(handoff_payload or {}),
        "resume": dict(resumes.get(tool_name) or {}),
        "filler_text_delivered": cue_text,
    }
    state[f"_a2a_nonce_{tool_name}"] = nonce

    call_args: dict[str, Any] = {
        "task": WARM_UP_TASK if warm_up else (user_text.strip() or NO_UTTERANCE_TASK),
    }
    context_ids = dict(state.get("_a2a_context_ids") or {})
    if context_ids.get(tool_name):
        call_args["contextId"] = context_ids[tool_name]

    parts = []
    if cue_text and not warm_up:
        parts.append(Part.from_text(text=cue_text))
    parts.append(Part.from_function_call(name=tool_name, args=call_args))
    # Optionally append an idempotent checkpoint tool call here (see voice-and-reliability.md).
    return LlmResponse.from_parts(parts=parts)
```

### Orchestrator `before_model` Response Capture

1. Detect the `function_response` for `tool_name` in the current turn.
2. Read `env = dict(state.get(out_var_name) or {})`.
3. Verify `env.get("nonce") == state.get(f"_a2a_nonce_{tool_name}")`. If it does
   not match, treat the envelope as stale (do **not** overwrite saved `resume`
   or mirror its `status`); inspect the raw tool error and run your fallback or
   escalation ladder.
4. Persist `context_id` from the tool response payload (`message.context_id`)
   into `state["_a2a_context_ids"][tool_name]`.
5. Save `env["resume"]` into `state["_a2a_resumes"][tool_name]`.
6. Apply **monotonic status mirroring** on journey slots so a delayed or
   out-of-order response cannot regress a completed stage back to `pending`.
7. Route on `env["status"]` (`warmed`, `in_progress`, `handoff`, `completed`,
   `transfer`).

### Specialist `before_model` Unpack

1. Read `env = dict(callback_context.state.get("a2a_in") or {})`.
2. Record `env.get("nonce")` in local state so the outbound hook echoes the
   exact value.
3. If `task == "[warm-up]"` or `env.get("warm_up")` is truthy: trigger any cold
   read-cache warm-up call (or return immediately if already warm), set
   `state["a2a_out"] = {"schema_version": 1, "nonce": nonce, "status": "warmed", "resume": {}}`,
   and short-circuit with `Part.from_text(text="")`.
4. Merge `env.get("resume")` into specialist state whenever specialist state
   was reset (or treat `resume` as authoritative on every turn to keep behavior
   deterministic across stateless retries).
5. Strip `env.get("filler_text_delivered")` from the start of the specialist's
   spoken reply if the model repeats it.

### Monotonic Cross-App Chaining (`handoff`)

When specialist A returns `status == "handoff"` pointing to specialist B (for
example, a payment specialist handing off to a promise-to-pay/schedule
specialist):

- Guard against loops with a hop counter (for example, `max_hops_per_turn = 2`).
- Store `state["active_specialist"] = handoff["target"]`.
- Forward `handoff["payload"]` (validated amount, date, or account reference)
  **and** preserve any explicit day/amount/channel spoken on the handoff turn so
  specialist B does not drop information the caller just gave.
- Immediately emit `dispatch_specialist(...)` for specialist B in the same turn
  rather than asking the caller a bridge question.
