# Guide: self-steering agents on CXAS

This is the reference behind the rules in `SKILL.md`. The code snippets come
from the bundled sample agent in `resources/sample-agent/`.

## Why the design looks like this

- **The model steers the conversation, like a contact center agent.** A new
  hire gets a short briefing, a runbook for each kind of request, a screen
  that shows where the case stands, a few scripts to read word for word, and
  buttons to transfer or end the conversation. Nobody hands them every runbook
  at once or acts behind their back. The design gives the model the same job:
  the power to make every conversational decision through tools, and the
  awareness to know where it is, what it can do right now, and why it did
  things before. Progressive disclosure is the runbook; deterministic actions
  are the scripts and buttons.
- **The model only knows what's in `llm_request`.** Each turn it gets the
  system instruction with its tool declarations, and the history in
  `llm_request.contents` (customer messages, agent replies, tool calls and
  results). When an agent misbehaves, read that request for the turn before
  changing anything. The cause is almost always stale, conflicting, or
  overloaded context, not a model that can't do the job.
- **Conversational agents have little time to think.** Replies have to come
  within seconds, so keep each turn's instruction and tool list to what the
  current step needs. Unrelated rules, future steps, and extra tools add
  tokens, slow the first token, and give the model more ways to pick the wrong
  thing.
- **Every turn is a new person.** The model's reasoning from earlier turns
  isn't in the history; it sees what the agent said and which tools it called,
  but not why. If the history shows an action the current instruction never
  mentions, the model learns that it may improvise. Keep the instruction and
  the history consistent, and leave a `rationale` on routing calls.
- **Keep the model in the loop.** When code sends text or ends the
  conversation, do it through a tool the model calls, so the history shows the
  model's own call, a result saying what happened, and the text as the agent's
  reply. Never tell the model "a callback did X"; it doesn't know what a
  callback is.
- **One agent, not sub-agents.** A sub-agent handoff is a
  `transfer_to_agent(agent_name: "...")` call, and earlier turns show up as
  `[Other Agent] said: ...`. That reads like a transfer to another person, so
  the model announces it, and "don't mention the transfer" rules then
  contradict the tool name and history.
- **Why `domain` and `workflow` (and when to use `--single-level`).** Gemini
  already uses "playbook" and "task" in its own training; swapping those terms
  (`select_domain` for the outer business area and `load_workflow` for the
  inner step-by-step guide, plus `current_domain` and `current_workflow`)
  aligns with Gemini-native semantics and avoids unnecessary hops. When an
  agent has `<= 12` total workflows, omitting the outer domain hop altogether
  (`--single-level`, using a single always-visible `<workflow_list>` and
  `load_workflow`) cuts Turn-1 latency by `21%-33%` and router hops while
  keeping dynamic tool hiding intact. See
  [references/terminology_benchmark.md](terminology_benchmark.md) for the
  128-run multi-model benchmark and live A/B study (`check_tool_visibility.py`
  continues to auto-detect legacy `open_playbook` + `load_task` agents for
  backwards compatibility).

## Instruction structure

`instruction.txt` is a flat series of top-level blocks. Static blocks come first
and the ones that depend on state come after them, so the model reads from the
general to the specific: who it is, the rules, what it can always do, the menus,
where it is now, and what to do now. Each block has one job.

| Block               | Rendered when                                    | What it holds                                                                                    |
| ------------------- | ------------------------------------------------ | ------------------------------------------------------------------------------------------------ |
| `<role>`            | always                                           | Who the agent is and what it helps with.                                                         |
| `<constraints>`     | always                                           | Reply style and hard rules.                                                                      |
| `<anytime_actions>` | always                                           | The wrap-up rule, the goodbye, the transfer, and what to do when no tool can make a change.      |
| `<domain_list>`   | always                                           | The domains, and when to open or switch them with `select_domain`.                             |
| `<workflow_list>`       | a domain is open                               | The open domain's workflows, when to load or switch them with `load_workflow`, and the tool list rule. |
| `<status>`          | always                                           | Today's date, the open domain and the loaded workflow.                                             |
| `<pending_handoff>` | a tool set `pending_handoff_reason`              | Optional. Takes the workflow's place and tells the model to transfer now.                            |
| `<identify_order>`  | a workflow is loaded, order not verified             | Optional. The steps every workflow starts with, written once (rename it for your record).            |
| `<domain_rules>`  | a workflow is loaded and the prerequisite is done    | Rules every workflow in the domain shares: switching workflows or records.                             |
| `<workflow name="...">` | that workflow is loaded and the prerequisite is done | `<workflow_rules>`, `<collected>` and `<current_step>`.                                              |

```xml
<role>...</role>

<constraints>...</constraints>

<anytime_actions>
You can do these at any point in the conversation, without opening a domain or loading a workflow first.
- Once the customer has what they asked for, ask whether there's anything else you can help with, unless you just asked. If you couldn't do what they asked, tell them what they can do next instead.
- When the customer says they're all set and don't need anything else, call {@TOOL: graceful_end_session} right away without replying first, and pass a short, warm goodbye in `goodbye_message`.
- When the customer asks for a live representative, or for help with something outside order support and returns, call {@TOOL: execute_live_agent_handover} right away without replying first. Pass a short `reason`, a `conversation_summary` of what the customer wanted, what you've done, and what's still open, and a one-sentence `pre_transfer_message` letting the customer know you're connecting them.
- When the customer wants a change that none of your domains or workflows can make, don't call a tool that isn't in your tool list. Tell them plainly that you can't make that change and offer to connect them with a representative. Call {@TOOL: execute_live_agent_handover} only if they say yes.
</anytime_actions>

<domain_list>
When the customer asks for something, silently call {@TOOL: select_domain} with the domain that covers it, before replying or calling any other tool. Do the same when they move on to something a different domain covers. If the request could fit more than one domain, ask one short question to find out which they mean first.
- `order_support`: Checking an order's status, canceling an order that hasn't shipped, or texting an order summary.
- `returns`: Returning a delivered order by mailed return label or scheduled courier pickup.
</domain_list>

{{% if current_domain %}}
<workflow_list>
Workflows in the open domain (`{{current_domain}}`). Silently call {@TOOL: load_workflow} with the workflow that matches the customer's request, before replying or calling any other tool. Do the same when they move on to a different workflow.
{{% if current_domain == 'order_support' %}}
- `check_order_status`: Share an order's status and delivery details.
...
{{% endif %}}
Your tool list only has the tools for the loaded workflow. Never call a tool that isn't in your tool list, even if you called it earlier in the conversation. If you need one that isn't there, first silently call {@TOOL: load_workflow} with the workflow that uses it (call {@TOOL: select_domain} first if that workflow is in a different domain), then call the tool.
</workflow_list>
{{% endif %}}

<status>
Today's date is {{current_date}}.
{{% if current_workflow %}}
Open domain: `{{current_domain}}`. Loaded workflow: `{{current_workflow}}`.
{{% elif current_domain %}}
Open domain: `{{current_domain}}`. No workflow is loaded yet.
{{% else %}}
No domain is open yet.
{{% endif %}}
</status>

{{% if pending_handoff_reason %}}
<pending_handoff>
A previous step requires a live representative (reason: `{{pending_handoff_reason}}`). Call {@TOOL: execute_live_agent_handover} right away without replying first. ...
</pending_handoff>

{{% elif current_workflow %}}
{{% if not order.order_id or zip_check.verified_order_id != order.order_id %}}
<identify_order>
Every workflow starts by finding the customer's order and verifying its shipping ZIP code. Keep the loaded workflow. Once the ZIP code is verified, the workflow's next step shows here.
<current_step>
{{% if not order.order_id %}}
- Ask for the order number if the customer hasn't shared it, then call {@TOOL: lookup_order} with it.
- If the lookup found no order, ask the customer to double-check the number.
{{% else %}}
- Order {{order.order_id}} was found. Ask for the 5-digit shipping ZIP code on it and call {@TOOL: verify_order_zip} with `postal_code`. Don't share anything about the order until the ZIP code is verified.
- ...
{{% endif %}}
</current_step>
</identify_order>

{{% else %}}
<domain_rules>
- Order {{order.order_id}} ({{order.item}}) is verified and stays selected when the customer asks for something else about it. Silently call {@TOOL: load_workflow} with that workflow, after {@TOOL: select_domain} if it's in the other domain.
- If the customer means a different order, call {@TOOL: lookup_order} with that order number. They'll need to verify its ZIP code too.
{{% if current_domain == 'returns' and order.status == 'Delivered' and mail_return_order_id != order.order_id and return_pickup.order_id != order.order_id %}}
- No return has been created for this order yet, so the customer can switch between a mailed return label and a courier pickup. Silently call {@TOOL: load_workflow} with the other workflow.
{{% endif %}}
</domain_rules>

{{% if current_workflow == 'check_order_status' %}}
<workflow name="check_order_status">
<current_step>
{{% if canceled_order_id == order.order_id %}}
- Order {{order.order_id}} ({{order.item}}) was canceled in this conversation. Let the customer know, with the refund timeline from the cancellation result.
...
{{% else %}}
- Order {{order.order_id}}: {{order.item}}, status {{order.status}}, {{order.delivery}}. Share these details with the customer.
{{% endif %}}
</current_step>
</workflow>

{{% elif current_workflow == 'cancel_order' %}}
...
{{% endif %}}
{{% endif %}}
{{% endif %}}
```

- `<domain_list>` and `<workflow_list>` stay visible while a workflow is loaded, so
  the model always knows how to switch when the customer changes the subject
  or has a second request. Never wrap `<domain_list>` in
  `{{% if not current_domain %}}` or `<workflow_list>` in
  `{{% if not current_workflow %}}`; hiding the menus traps the agent inside the
  first workflow it loads. (In `--single-level` mode, `<domain_list>` and `select_domain` are omitted, `<workflow_list>` is always visible, and `load_workflow` appears immediately in one hop.)
- `<anytime_actions>` is static because a customer can ask to end the
  conversation or speak with a representative at any moment. Keeping both
  outside domains means either one takes one model call instead of three
  (`select_domain`, `load_workflow`, then the handoff). Its last rule covers
  changes no tool can make, so the model offers a representative instead of
  reaching for a tool it can't see.
- `<status>` tells the model where it is: today's date, the open domain and
  the loaded workflow. Put other facts about the session here too, such as the
  store line the customer called. It matters most right after
  `select_domain`, when the next call should load a workflow.
- `<pending_handoff>` is the first branch of the workflow chain, so once a tool
  has decided on a transfer the model doesn't also get the workflow's current step
  (such as "ask for the ZIP code again"). It earns its place when tools in
  more than one workflow or block can decide on a transfer: each tool sets a
  reason, and one branch handles them all whatever is loaded. With a single
  trigger, a branch in that step (`{{% elif zip_check.failed_attempts >= 2 %}}`) does the
  same job.
- `<identify_order>` holds the steps every workflow starts with. See
  [Shared prerequisite block](#shared-prerequisite-block).
- `<domain_rules>` holds rules that are the same in every workflow of a
  domain: the record stays selected when the customer moves to another
  request about it, how to switch to a different record, and switches that are
  open only in some states (the sample's mail return versus courier pickup,
  gated on `order.status == 'Delivered'`. Keep transfer routing out of it
  unless a domain really routes elsewhere, and then gate the anytime line
  off with `{{% if %}}` rather than writing "follow the domain's rule
  instead"; two visible rules and two visible tools for one request leave the
  model to pick.
- Describe each domain and workflow in the customer's words, so the lines read
  as triggers for loading them. Where two domains overlap, add a note to the
  one that owns the overlap ("questions about the return policy belong here
  even when they name a product"), and when a request could fit either, the
  `<domain_list>` lead tells the model to ask one short question first.
- Don't name a block `<context>`. CES wraps async tool results in
  `<context>` tags in the history, and `cxas lint` rejects the tag (I015).
- Keep the indentation flat. Every rendered line reaches the model, and deep
  indentation only adds whitespace.
- The CES design guide's `<persona>`, `<taskflow>` and `<subtask>` tags aren't
  required. The sample's `cxaslint.yaml` turns off I001, the lint rule that
  asks for them.

## Session variables

Every value a tool writes has to be declared in `app.json`, because CES drops
undeclared writes between turns. When every slot, flag and counter is its own
top-level variable, the list grows with each domain. Agents built that way
reached 200 to 350 variables, most of them one domain's slots and flags,
which makes the app hard to read, review and migrate.

Group state by the tool that writes it:

| Variable                                           | Written by                     | Example / Starter                                                                                                                                |
| -------------------------------------------------- | ------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------ |
| one OBJECT per tool that writes several values     | only that tool                 | `order` (`lookup_order`), `zip_check` (`verify_order_zip`), `return_details` (`update_return_details`), `return_pickup` (`submit_return_pickup`) |
| a flat variable for a tool that writes one value   | only that tool                 | `sms_disclosure_played`, `sms_summary_sent`, `canceled_order_id`, `mail_return_order_id`, `availability_order_id`                                |
| flat routing, plumbing and keys other systems read | the skill's tools and callback | `current_domain`, `current_workflow`, `next_agent_actions`, `played_greeting`, `pending_handoff_reason` (plus optional keys like `handoff_summary`) |

The number of objects is capped by the number of tools that write state (in the
order-support example above, 15 variables instead of 21; the bundled generic
starter ships just the 5 core variables). Keys that another system reads
as session parameters (reporting, telephony, a handoff summary) stay flat
and STRING, because `get_session_params` ignores objects and non-strings.

Be deliberate about what goes in state at all. Store a value only when a
`{{% if %}}` branch tests it, a step renders it, or a later tool needs it.
Facts the model only says once can stay in the tool result.

Data loaded once at the start of the session that no tool owns, such as
telephony parameters or a caller profile, can go in one object that only the
session-start or `before_model` callback writes. Those callbacks finish
before any tool in the step starts, so that object can't lose a write. Keep
`before_tool` and `after_tool` callbacks out of it: they run once per tool
call, alongside the other calls in the step, and their writes merge like the
tool's own. When two tool calls in one step each appended to the same value
from a `before_tool` callback, both read the same starting value and only one
append survived. If a tool later needs to change part of it,
move that part into the tool's own object. Mock API responses for evals go in
one read-only object as well, not in a variable per response.

### One writer per variable

Never let two tools write the same variable. In the default `PARALLEL` tool
execution mode, tools the model calls in the same step all start from the
same state, and each write replaces the variable's whole value. With one
`returns` object for the whole returns domain, the model called
`update_return_details(reason="damaged")` and
`check_return_pickup_availability` in one step, `returns` came out with
`availability_checked` set and `reason` empty, and 2 of 8 courier pickup runs
failed at booking. Changing a nested key in place
(`context.state["returns"]["reason"] = ...`) lost the write the same way.
Called in separate steps, both writes survived.

Per-record state can't be reset by another tool either, since that tool
would be a second writer. Store the record's ID with the state instead, and
compare it with the current record. The sample's `verify_order_zip` writes
`zip_check.verified_order_id`, `update_return_details` writes
`return_details.order_id`, and `submit_cancellation` writes
`canceled_order_id`. When the customer moves to a different order,
`lookup_order` only replaces `order`; the rest no longer matches, so the
chain starts over for the new order without any tool clearing anything:

```xml
{{% if not order.order_id or zip_check.verified_order_id != order.order_id %}}
<identify_order>...</identify_order>
{{% else %}}
...
{{% elif return_details.order_id != order.order_id or not return_details.reason %}}
- Ask why they're returning the {{order.item}}, then call {@TOOL: update_return_details} with `reason` ...
```

The owning tool starts fresh when its stored ID doesn't match the current
record, as `update_return_details` does.

### Declaring and writing objects

Declare each object with a type for every property and a default that lists
them all:

```json
{
  "name": "return_details",
  "description": "Written only by update_return_details: the courier pickup details collected for one order, and whether the customer confirmed the summary.",
  "schema": {
    "type": "OBJECT",
    "properties": {
      "order_id": {"type": "STRING"},
      "reason": {"type": "STRING"},
      "pickup_day": {"type": "STRING"},
      "summary_confirmed": {"type": "BOOLEAN"}
    },
    "default": {"order_id": "", "reason": "", "pickup_day": "", "summary_confirmed": false}
  }
}
```

The full default means the instruction never reads a missing key, and the
declared properties let `cxas lint` (V100 to V104) catch a misspelled property
or a name left over from a flat layout. `check_tool_visibility.py` reports a
property the instruction uses that isn't declared. `cxas lint` also reports a
variable written by more than one tool when tools run in parallel (V105, a
warning) and a tool that writes several flat variables (V106, info). Lint
still passes with these, so fix every V105. It counts assignments, nested
ones included, and `update()`, `setdefault()`, `pop()` and `del` on the
state. A flat key another system reads can have two writers if they never
run in the same step, such as a call outcome both the end-of-call and handoff
tools set. List it under `ignore` for V105 in `cxaslint.yaml` (and for V106
if that tool also writes other flat variables).

In the owning tool, read the object, change it and write the whole object
back:

```python
details = dict(context.state.get("return_details") or {})
details["reason"] = reason
details["summary_confirmed"] = False
context.state["return_details"] = details
```

Numbers inside objects come back as floats, so cast counters with `int()`
before comparing or adding. In the instruction, use dot access in conditions
and output tags: `{{% if not return_details.reason %}}`, `{{order.order_id}}`.
Use double braces only. A single-brace reference such as `{order.order_id}`
isn't substituted; CES leaves it in the instruction as written and sends the
whole object in a `<state_update>` part of the history, every property
included and formatted like `{order_id=1002, on_file_zip=98101}`, so on-file
data the model must not see reaches it. `check_tool_visibility.py` rejects
single-brace references to declared variables.

## Router tools

```python
DOMAIN_WORKFLOWS = {
    "order_support": (
        "check_order_status",
        "cancel_order",
        "text_order_summary",
    ),
    "returns": (
        "start_mail_return",
        "schedule_return_pickup",
    ),
}


def load_workflow(workflow_name: str, rationale: str) -> dict[str, Any]:
  """Loads the instructions for a workflow in the currently open domain.

  Args:
    workflow_name (str): Exact name of the workflow to load.
    rationale (str): Why this workflow is being loaded. Kept in the conversation
      history so later turns know what prompted it. One short sentence (max 15
      words) stating the customer's request or the tool result that led here,
      e.g. "Customer changed their mind and wants to cancel." Do not restate the
      workflow name or include personal data.
  """
  domain = context.state.get("current_domain") or ""
  if domain not in DOMAIN_WORKFLOWS:
    return {"status": "error", "error": "no_active_domain"}
  name = workflow_name.strip()
  if name not in DOMAIN_WORKFLOWS[domain]:
    for other_domain, workflows in DOMAIN_WORKFLOWS.items():
      if name in workflows:
        return {
            "status": "error",
            "error": "workflow_in_different_domain",
            "required_domain": other_domain,
        }
    return {
        "status": "error",
        "error": "invalid_workflow",
        "valid_workflows": list(DOMAIN_WORKFLOWS[domain]),
    }
  context.state["current_workflow"] = name
  return {"status": "ok", "current_domain": domain, "current_workflow": name}
```

`select_domain` has the same shape over `VALID_DOMAINS` and clears
`current_workflow` to `""`. Neither router tool returns a prose `"message"`, and
neither echoes `rationale` in the result; the call arguments already keep
`rationale` in the history.

Routers write only `current_domain` and `current_workflow`. Clearing a record's
state belongs in the tool that changes the record (`lookup_order` here), not in
`load_workflow`: an agent that cleared the selected order whenever its lookup workflow
loaded lost a verified order every time the model reloaded that workflow, and the
verification counter reset with it. Don't copy `rationale` into state or read it
in code; it's a note the model leaves for its later turns. When routing needs
context, such as whether the customer's "yes" is about the order a greeting
asked about, put a typed flag on the domain tool that uses it
(`lookup_order(use_greeted_order=True)`), so the router stays a plain switch.

## Workflow blocks: workflow rules, collected facts and one current step

Every workflow gets the same shape inside its `<workflow name="...">` block:

- `<workflow_rules>` (optional): rules that hold at every step of this workflow: when
  to switch to a sibling workflow, do's and don'ts that only apply here, and every
  tool the customer may need out of order. That means each tool that changes
  an earlier answer (an `update_...` intake tool for details given early or
  changed later) and each read-only lookup a customer may ask for early. Rules
  every workflow in the domain shares, like `lookup_order` for a different
  order, go in `<domain_rules>` instead. See
  [Going back to an earlier step](#going-back-to-an-earlier-step).
- `<collected>` (optional): a short list of **confirmed** facts, each wrapped
  in `{{% if ... %}}`, so the model doesn't ask for them again. Never list
  unverified on-file data (such as `order.on_file_zip` or an unconfirmed street
  address on the account); if the model can see an unverified value in the
  prompt, it can read it aloud before the customer verifies it. Never add a
  `<session_snapshot>` block dumping raw state variables
  (`order_id: {{order.order_id}}`); it duplicates what the template branches
  on and leaks internal flag names.
- `<current_step>`: one flat `{{% if ... %}} / {{% elif ... %}}` chain,
  ordered from the first prerequisite to the final state, so **only the active
  unfinished step** renders on any model call.

Render one step at a time by default. When every step is on screen, the tools
for steps the customer hasn't reached are visible too, and the model has to work
out from the history which step comes next; that's where it skips a confirmation
or submits early. Token count is the smaller cost: a short workflow whose steps have
no irreversible action or word-for-word script (ask two questions, then answer)
can list its steps together in one step. Gate a step whenever it leads to a
submit-style tool or a script. The sample's `schedule_return_pickup` workflow:

```xml
{{% elif current_workflow == 'schedule_return_pickup' %}}
<workflow name="schedule_return_pickup">
<workflow_rules>
- Whenever the customer gives or changes the return reason, pickup day, time window, or callback phone number before the pickup is booked, even at an earlier step or while reviewing the summary, call {@TOOL: update_return_details} with the details they gave. If the result includes `not_recorded`, explain why those details couldn't be saved yet.
- If the customer asks which pickup days or time windows are open, call {@TOOL: check_return_pickup_availability} at any point and share them. If it returns an error, finish the current step first.
</workflow_rules>
{{% if return_details.order_id == order.order_id and return_details.reason %}}
<collected>
Already collected, so don't ask for these again:
- Return reason: {{return_details.reason}}.
{{% if return_details.pickup_day %}}- Pickup day: {{return_details.pickup_day}}.{{% endif %}}
{{% if return_details.pickup_window %}}- Time window: {{return_details.pickup_window}}.{{% endif %}}
{{% if return_details.contact_phone %}}- Callback phone: {{return_details.contact_phone}}.{{% endif %}}
</collected>
{{% endif %}}
<current_step>
{{% if return_pickup.order_id == order.order_id %}}
- Return pickup {{return_pickup.confirmation_id}} is booked for {{return_pickup.pickup_day}} in the {{return_pickup.pickup_window}} window. If you just booked it, share the confirmation ID and the pickup window.
- The booking can't be changed here. If the customer wants to change or cancel it, offer to connect them with a representative.
...
{{% elif return_details.order_id != order.order_id or not return_details.reason %}}
- Ask why they're returning the {{order.item}}, then call {@TOOL: update_return_details} with `reason` (`damaged`, `wrong_item`, `changed_mind`, or `other`).
{{% elif availability_order_id != order.order_id %}}
- Call {@TOOL: check_return_pickup_availability} to get the open pickup days and time windows, then share them with the customer.
{{% elif not return_details.pickup_day or not return_details.pickup_window %}}
- Ask which of the open pickup days and time windows (`morning` or `afternoon`) the customer wants, then call {@TOOL: update_return_details} with `pickup_day` and `pickup_window`.
{{% elif not return_details.contact_phone %}}
- Ask for a 10-digit callback phone number for the courier, then call {@TOOL: update_return_details} with `contact_phone`.
- If it returns `missing_area_code`, ask for the full number with the area code. If it returns `invalid_phone`, ask for a valid 10-digit US phone number.
{{% elif not return_details.summary_confirmed %}}
- Read back the pickup in one sentence: order {{order.order_id}} ({{order.item}}), {{return_details.pickup_day}} in the {{return_details.pickup_window}} window, callback number {{return_details.contact_phone}}. Ask the customer to confirm so you can book it, and end your turn to wait for their answer.
- If they change a detail, call {@TOOL: update_return_details} with the change, then read back the updated summary.
- Once they confirm, call {@TOOL: submit_return_pickup} with `summary_confirmed=True`.
{{% else %}}
- The customer confirmed the summary. Call {@TOOL: submit_return_pickup} with `summary_confirmed=True` to book the pickup.
{{% endif %}}
</current_step>
</workflow>
```

Key details in this step chain:

- **Never write prose state checks on declared variables.** Do not write
  `If zip_verified is false, ask for the ZIP code` in prose; the model
  shouldn't evaluate session state flags itself. Branch on state variables
  with `{{% if ... %}}`, and use prose `If ...` inside a step only for fields
  of that step's tool response (`If it returns invalid_zip...`).
- **Write each branch so it makes sense right after the tool call that leads
  to it.** After a tool updates state, the next model call in the same turn
  already sees the new branch. When a step asks for an action that doesn't
  change anything the chain branches on, have the tool set a flag, or the next
  call is told to do it again. For an action on one order, store that order's
  number rather than `True`, so the flag doesn't carry over to a different
  order: the sample's `text_order_summary` workflow branches on
  `{{% elif sms_disclosure_played != order.order_id %}}` and
  `{{% elif sms_summary_sent != order.order_id %}}`.
- **Check the completed state near the top of the chain.**
  `submit_return_pickup` writes `return_pickup` with the order number. With
  `{{% if return_pickup.order_id == order.order_id %}}` as the first step, the
  turn after booking lands on the completed step instead of the summary step. `update_return_details` refuses edits once the pickup
  is booked, so the collected details can't drift from what was submitted.
- **Switching orders restarts the chain.** `lookup_order` only replaces
  `order`. Everything else about an order holds its order number
  (`zip_check.verified_order_id`, `return_details.order_id`,
  `canceled_order_id`), so it stops matching, `<identify_order>` renders
  again for the new order and then the workflow's chain starts over, without
  reloading the workflow.
  `zip_check.failed_attempts` counts failures for the whole conversation,
  because a count that resets on a switch lets a customer look up another
  order, come back, and guess again.
- **End the turn at confirmations.** A step that reads something back or asks
  the customer to choose says "and end your turn". Without it, models tend to
  run the lookup, the selection and the submit in one turn and answer the
  question for the customer. In one agent the model kept calling the select
  tool in the same turn as the lookup until the step said to describe one
  record, ask "Is that the one?", end the turn, and never call the select tool
  in the same turn as the lookup; after that it waited in 8 of 8 runs.
- **Workflow-only rules live in the workflow.** Safety warnings or things never to
  promise that only apply to one workflow go in its `<workflow_rules>`, which keeps
  `<constraints>` short and the rule out of every other turn.
- **Open-ended work can be one step.** Troubleshooting or a run of questions
  and answers doesn't need a state variable per exchange. Give the workflow one
  step that says how to go through it (one fix at a time, wait while the
  customer tries it) and how it ends: which tool or workflow comes next when it's
  resolved and when it isn't.
- **No realistic sample confirmation codes in instructions or docstrings.**
  Never write example codes like `"such as NQAA123456"` in `instruction.txt`
  or tool docstrings; when a lookup fails or the model gets confused, it can
  read the example code aloud to the customer as if it were real. Describe the
  format in words instead.

## Shared prerequisite block

Many agents make every workflow start the same way: find the record and verify the
customer. When that takes more than one tool call (a lookup, a verification with
retries, a second number to try, picking among several matches), write it once
instead of copying it into each workflow. Agents whose workflows don't share opening
steps don't need any of this.

There are two ways to write it once, and the right one depends on the agent. The
sample uses a shared block, `<identify_order>`, the branch right after
`<pending_handoff>`:

```xml
{{% elif current_workflow %}}
{{% if not order.order_id or zip_check.verified_order_id != order.order_id %}}
<identify_order>
Every workflow starts by finding the customer's order and verifying its shipping ZIP code. Keep the loaded workflow. Once the ZIP code is verified, the workflow's next step shows here.
<current_step>
...
</current_step>
</identify_order>

{{% else %}}
<domain_rules>...</domain_rules>
{{% if current_workflow == 'check_order_status' %}}
...
```

The customer's workflow stays loaded the whole time, so `<status>` still shows what
they asked for, and once `verify_order_zip` writes the order number to
`zip_check.verified_order_id` the next model call in the same turn gets that
workflow's first step. Each workflow's chain starts after the prerequisite and never
repeats it.

The other way is a separate lookup workflow that the other workflows load first and then
come back from: their first step says "no order is selected yet, load the lookup
workflow, then come back to this workflow", and the lookup workflow's done step loads the
workflow the customer asked for. Each request then costs a `load_workflow` to the lookup
and another back, and the model has to remember what the customer first asked
for. In return the lookup gets its own `<workflow_rules>` and its own line in
`<workflow_list>`. That suits a long identification flow (caller ID, a second
number, several matches, not found), a lookup the customer asks for on its own
("help with a different order"), or a domain where only some workflows need it.
Prefer the block when every workflow needs the same few steps and the customer never
asks for them alone.

Keep record-specific details out of the lookup's result until the customer is
verified. The sample's `lookup_order` returns only `found` and the order number
and keeps the item, status and delivery in state; `verify_order_zip` returns
them once the ZIP code matches, and the workflow steps render them from state.
Return them from a tool even though the steps already show them: when the
details only appeared in the instruction, `gemini-composite-v2` sometimes called
a tool that doesn't exist (`get_order_details`, `fetch_order_status`) to look
them up, which fails the turn.

When a lookup can return several records (orders by phone number, appointments
on an account), offer one at a time, ask "Is that the one?" and end the turn.
Then have a tool that selects the record take its ID, match it only against the
records the lookup stored in state, and on a miss return what the agent may read
out rather than the full list of IDs. Past a handful of matches, ask the
customer to narrow it down instead of reading them all.

## Going back to an earlier step

Customers change their minds: a different order number at the confirmation, a
new pickup day while hearing the summary, the real reason after the cancel went
through, or a question that belongs to a later step. A step chain handles this
without a "back" mechanism, because the chain is computed from state on every
model call. There is no step pointer to rewind. Going back means calling a tool
that changes an earlier answer, and the earlier step renders again on the next
model call in the same turn. Four rules keep that working:

1. **Steps gate instructions and irreversible actions, not corrections.** Name
   every tool that changes an earlier answer where it's visible at every step:
   `lookup_order` for a different order in `<domain_rules>`, because every
   workflow needs it, and `update_return_details` for details given early or
   changed later in that workflow's `<workflow_rules>`. Do the same for read-only
   lookups a customer may ask for early, like
   `check_return_pickup_availability`. Only submit-style tools
   (`submit_cancellation`, `create_mail_return`, `submit_return_pickup`) and
   word-for-word scripts stay inside their own step. When an edit tool is named
   only in its own step, the model sees its earlier calls in the history, calls
   it anyway, and CES fails the turn with "unexpected function call" (the
   customer hears a fallback such as "Hmm, I'm having trouble with that").
1. **Every edit clears what depended on the old value, and only that.** In the
   sample, `lookup_order` clears the old order's ZIP verification, collected
   details and completion flags when the order changes, and
   `update_return_details` resets `return_details.summary_confirmed` when a detail
   changes. Otherwise the chain keeps a stale flag and skips a step it should
   redo, which is worse than a visible error because nothing looks wrong. Two
   things must not be cleared by an edit: attempt counters, which only the
   verifying tool changes (or a switch hands out fresh guesses), and done flags
   that belong to another record. Scope each done flag to its record, by
   storing the record's ID (`sms_summary_sent` holds the order number) or by
   clearing it when the record changes; a plain `True` blocks a second booking
   for a different record. Add a column for what each correcting tool clears to
   the plan table, so it's decided before the code is written.
1. **Every done step says what can still change.** After the final action,
   either name the tool that can still change something, or say that nothing
   can and what to offer instead. In tests, done steps without that line got
   improvised handling (a transfer without asking, or a made-up reason why the
   change wasn't possible), while the done step that said "offer to connect
   them with a representative" was followed. That line depends on the agent's
   tools: the sample's done steps say the cancellation, the mail return and the
   booked pickup can't be changed because the sample has no tool for it, and an
   agent with a reschedule or amend tool names that tool there instead.
1. **A catch-all covers the rest.** The last rule in `<anytime_actions>` tells
   the model what to do when no domain or workflow covers the change: say so and
   offer a representative, instead of calling a tool it can't see. Keep it
   general. It's static, so the model applies it in every state, and an example
   such as "changing a request that was already submitted" would tell the model
   that submitted requests can't change, even in an agent that has a tool for
   it. Say what can't change in the done step where it's true.

Letting the model call a visible tool before its step is cheap when the tools
validate their prerequisites. In one test the model called
`verify_order_zip(postal_code="")` before the customer gave a ZIP code, got
`invalid_zip` back, and asked for it. Calling a hidden tool always fails the
turn. Make out-of-order tools safe to call and keep them visible, rather than
hiding them and relying on the model never to reach for them.

Test corrections the way you test the happy path: change the first answer at the
last step, change a detail while reviewing a summary, ask for a change after the
final action, and ask a later step's question early.

## Tool design: facts-only results, typed args, and state-backed actions

### 1. Return facts and status codes, never instructions or full-state echoes

Tool responses stay in `llm_request.contents` for the rest of the conversation.
When a tool returns prose instructions
(`"message": "Now ask the customer for their callback phone number"` or
`"next_step_guidance": "..."`), that text stays in the history on every later
turn and contradicts later steps when the customer changes their mind or
switches workflows.

- Return structured status codes and the data behind them
  (`{"status": "zip_mismatch", "verified": False, "attempts_remaining": 1}`),
  and let the active step in `instruction.txt` tell the model how to respond.

- Return the facts the agent will share in a tool result, even when a step
  also renders them from state. Models expect what they tell the customer to
  come from a tool call. When the sample's order details only appeared in the
  instruction, `gemini-composite-v2` called a lookup tool that doesn't exist
  in about 1 of 12 status checks, and rewording the step or the grounding
  constraint didn't stop it; once `verify_order_zip` returned the details, 16
  of 16 passed.

- In intake/update tools (`update_return_details`), return only the fields
  that call updated (`{"status": "updated", "updated": updated}`) plus
  `not_recorded` if co-batched fields were skipped because an earlier step
  (like `check_return_pickup_availability`) hasn't run yet. Do not echo the
  entire session state dictionary on every update call.

- Keep unverified on-file secrets out of tool return dicts. In the sample,
  `lookup_order` saves the on-file ZIP code in `order.on_file_zip` for
  `verify_order_zip` to check, and returns only `found` and the order number;
  the details come back from `verify_order_zip` once the ZIP code matches. If
  a tool looks up an account number or phone number from caller ID, store the
  full value in state for backend calls and return only a masked value (such
  as `account_last4`) to the model.

- Build every result from named fields. Returning a backend response as is, or
  spreading it into the result (`{"status": "ok", **data}`), puts every field
  it has in the history for the rest of the conversation, including on-file
  data nobody verified, and the result changes whenever the backend does.

- Fail closed on backend data as well as on missing prerequisites. An
  eligibility flag that's missing from the response means not eligible
  (`.get("is_eligible_for_cancel", False)`, never `True`), and success needs
  an explicit positive field, not just the absence of an error.

- Put business rules over looked-up data in code. Whether an order can be
  cancelled, whether a return is inside its window or which repair path a
  warranty allows is policy, not a conversational decision. Have the tool work
  it out and return a closed-set code (per item when items differ), and have
  the step say what to tell the customer for each code. Leave one or two
  simple conditions to a Jinja branch on state; a tool adds a model step. When
  the outcome needs facts only the customer can give (where they bought it,
  whether it was dropped), collect each one with a typed parameter and let the
  tool combine them, rather than writing a prose decision tree for the model
  to evaluate.

- Answer knowledge-base questions only from the result. Have the search tool
  return the answer text, a source title and `answer_found`, and give the step
  an explicit not-found branch: name the topic and offer a representative,
  never an answer from the model's own knowledge. Models fill a miss with
  plausible policy if the step doesn't say what to do.

### 2. Use explicit parameter types; never match phrases in code

Never inspect customer utterances or model replies with regexes, keyword lists,
or substring checks in callbacks or tools. If a tool needs a classification or a
yes/no decision, make that an explicitly typed tool parameter so the model
classifies what the customer meant:

- `bool` for confirmations and binary flags (`confirmed: bool = False`,
  `summary_confirmed: Optional[bool] = None`).
- `int` or `float` for counts and amounts.
- `Literal[...]` for closed sets
  (`reason: Literal["damaged", "wrong_item", "changed_mind", "other"]`,
  `pickup_window: Optional[Literal["morning", "afternoon"]] = None`).
- `Optional[T] = None` for optional fields instead of sentinel strings like
  `"none"` or `"skip"`, and never `Union[bool, str]`.

Tool code should only validate argument formats that require exact rules (such
as checking that a US ZIP code is 5 digits in `verify_order_zip`, or
distinguishing a 7-digit `missing_area_code` from `invalid_phone` in
`update_return_details`). Format errors should return a distinct status code
without counting against mismatch retry limits.

### 3. Read prerequisites from state in final action tools

Irreversible action tools (`submit_cancellation`, `create_mail_return`,
`submit_return_pickup`) should read the target `order.order_id` and collected fields
from `context.state` rather than trusting LLM-copied parameters, and fail closed
if any prerequisite (`zip_check.verified_order_id`, `availability_order_id`,
`return_details.summary_confirmed`) is missing.

Accept the final confirmation flag (`summary_confirmed: bool = False`) on the
submission tool itself as well as on `update_return_details`. That way, when the
customer says "Yes, book it", the model can call
`submit_return_pickup(summary_confirmed=True)` directly in one step without
needing two sequential tool calls or racing parallel state writes. Any edit to a
booking field in `update_return_details` resets
`return_details.summary_confirmed` to `False` so the updated summary is read back before
booking.

Once the action is done, an intake tool shouldn't change the collected details
on its own, or the details the instruction reads back stop matching what was
submitted. The sample has no way to change a booked pickup, so after booking
`update_return_details` and `submit_return_pickup` return
`pickup_already_booked`, and the completed step offers a representative. If your
backend can change a submitted request, add a tool that makes the change there
and updates state in the same call (a reschedule tool, for example), and name it
in the done step instead.

### 4. Tool-triggered handoffs via `pending_handoff_reason`

When a tool determines that the conversation must be handed off to a live
representative (for example, after two non-matching ZIP attempts in
`verify_order_zip`), it should not call `set_next_agent_actions` directly or
return a prose prompt. Instead:

1. The tool sets
   `context.state["pending_handoff_reason"] = "zip_verification_failed"` and
   returns `{"status": "verification_failed", "verified": False, "attempts_remaining": 0}`.

1. On the next model call in the same turn, the first branch of the workflow chain
   renders in place of the workflow block:

   ```xml
   {{% if pending_handoff_reason %}}
   <pending_handoff>
   A previous step requires a live representative (reason: `{{pending_handoff_reason}}`). Call {@TOOL: execute_live_agent_handover} right away without replying first, and pass a one-sentence `pre_transfer_message` letting the customer know you're connecting them.
   </pending_handoff>
   {{% elif current_workflow == 'check_order_status' %}}
   ...
   ```

   The workflow's current step doesn't render, so the model isn't told to ask for
   the ZIP code again and to transfer at the same time.

1. The model calls `execute_live_agent_handover`, which reads and clears
   `pending_handoff_reason` from state and queues the transfer message and
   `end_session`.

`execute_live_agent_handover` can also take a `conversation_summary` when
needed (what the customer wanted, what was done, what's still open). The model
already knows the conversation, so writing it costs a few dozen tokens on the
transfer turn, and the representative doesn't have to ask the customer to start
over. Store it in a `handoff_summary` session variable if your contact center
integration reads one; the generic starter keeps the 5 core variables and
returns the summary/reason directly in the tool output.

Not every limit has to end in a transfer. When the agent can carry on without
the fact (a guest flow, a self-service link), have the tool count the attempts
and branch the step on the count instead of setting `pending_handoff_reason`.

## Dynamic tool hiding

```python
TRANSFER_TOOLS = ("transfer_to_agent", "transferToAgent")


def _handle_dynamic_tool_hiding(
    callback_context: CallbackContext, llm_request: LlmRequest
) -> Optional[LlmResponse]:
  """Hides transfer tools and any tool not mentioned in the instruction."""
  config = llm_request.config
  if not (config and config.tools and config.system_instruction and config.system_instruction.parts):
    return None
  instruction = config.system_instruction.parts[0].text or ""
  for tool_decl in config.tools:
    for func_decl in tool_decl.function_declarations or []:
      if not func_decl.name:
        continue
      if func_decl.name not in TRANSFER_TOOLS and re.search(rf"\b{re.escape(func_decl.name)}\b", instruction):
        continue
      if config.excluded_tools is None or func_decl.name not in config.excluded_tools:
        config.hide_tool(func_decl.name)
  return None
```

- Always scan every `ToolDeclaration` in `config.tools` and hide
  `TRANSFER_TOOLS` (`transfer_to_agent`, `transferToAgent`) even if guardrails
  attached a `childAgents` transfer target.

- Match on word boundaries. The built-in `end_session` is a substring of
  `graceful_end_session`; a substring check would expose it whenever the
  goodbye tool is visible, and the model can then end the conversation without
  the goodbye message.
- CES does not strip `{{# ... #}}` or `{# ... #}` comments, so both the model
  and the callback see them verbatim, and tag names count too: a block called
  `<end_session>` keeps `end_session` visible on every turn.
- Any mention counts, not just `{@TOOL: name}`. A sentence like "answer from
  the get_appointments result" shows `get_appointments` in that branch, and
  the model can call it again mid-flow and replace what it found. Refer to an
  earlier result by what it holds ("the appointment you found"), and name a
  tool only as `{@TOOL: name}` where the model may call it.
  `check_tool_visibility.py` reports bare names.
- Static text decides what's visible at the start. Only `select_domain` and
  the tools named in `<anytime_actions>` belong there. An agent may need more
  than the goodbye and the handoff from every state (a transfer to another
  language, for example); name it in `<anytime_actions>` with its rule, not in
  `<constraints>`, so there's one rule per trigger.
- A workflow list stays visible while its domain is open, so a tool named like a
  workflow is visible before the workflow loads. The sample's `cancel_order` workflow uses
  a `submit_cancellation` tool for this reason.
- A tool is visible only while the rendered branch mentions it. If a branch
  drops the only mention of a tool the model used earlier, the model may call
  it anyway from the history and the platform fails the turn with "unexpected
  function call". Keep the tools that change earlier answers and the read-only
  lookups where every step sees them (`lookup_order` in `<domain_rules>`,
  `update_return_details` and `check_return_pickup_availability` in the workflow's
  `<workflow_rules>`) so the customer can switch orders, update a field or ask a
  question at any step, and keep the tool list rule at the end of
  `<workflow_list>`.
- Register every tool in the root agent's `tools` list, including the
  platform's `end_session` and the `set_next_agent_actions` helper. Hiding
  decides what the model sees per call.

## Deterministic actions

Use code only for the greeting, word-for-word text, and the goodbye or handoff.
Chaining workflow steps inside tools (a tool that queues the next tool, or one
that switches `current_workflow`) is rigid, and later turns see actions their
instructions don't explain.

The greeting is sent on the first model call of the conversation. It assumes the
conversation opens before the customer says anything, the way a phone call
connects or a chat window sends a start event.

If the greeting asks a question ("Are you calling about the order arriving
today?"), the question is already in the history as the agent's own reply, so
the model sees what it asked. Add rules only for answers it can't work out, such
as what to do with a bare "yes", and gate them with
`{{% if not current_domain %}}` so they disappear once the customer's request
is under way. Otherwise they stay in the prompt and compete with every later yes
or no question.

```python
GREETING = "Hi, thanks for contacting customer support. How can I help you today?"


def _handle_initial_greeting(callback_context, llm_request):
  """Sends the greeting on the first model call of the conversation."""
  if callback_context.state.get("played_greeting"):
    return None
  callback_context.state["played_greeting"] = True
  return LlmResponse.from_parts(parts=[Part.from_customized_response(content=GREETING)])
```

Exact wording goes through a tool that queues it with `set_next_agent_actions`,
a small Python tool that stores actions in the `next_agent_actions` state
variable:

```python
def set_next_agent_actions(customized_response=None, end_session=None) -> None:
  """Queues the agent's next reply and actions so they play without calling the model."""
  actions = context.state["next_agent_actions"] = {}
  if customized_response:
    actions["customized_response"] = customized_response
  if end_session:
    actions["end_session"] = end_session


def play_sms_legal_disclosure() -> dict[str, Any]:
  """Shares the text message terms word for word and asks the customer if we can text them.

  Call this directly without replying to the customer first.
  """
  order_id = (context.state.get("order") or {}).get("order_id") or ""
  if not order_id:
    return {"status": "error", "error": "no_active_order"}
  context.state["sms_disclosure_played"] = order_id
  tools.set_next_agent_actions({
      "customized_response": {"content": DISCLOSURE_TEXT, "disable_barge_in": True},
  })
  return {"status": "terms_shared", "order_number": order_id}
```

When the tool returns, the next model call is intercepted by the first callback
handler, which plays the queued actions without calling the model:

```python
def _handle_next_agent_actions(callback_context, llm_request):
  """Plays queued next_agent_actions without calling the model."""
  actions = callback_context.state.pop("next_agent_actions", None)
  if not actions:
    return None
  parts = []
  if response := actions.get("customized_response"):
    parts.append(Part.from_customized_response(**response))
  if end_session := actions.get("end_session"):
    # Part.from_end_session takes reason and escalated (not session_escalated).
    parts.append(Part.from_end_session(**end_session))
    # Latch end_session so follow-up streaming calls cannot hit the model.
    callback_context.state["next_agent_actions"] = {"end_session": end_session}
  return LlmResponse.from_parts(parts=parts)
```

`graceful_end_session(goodbye_message)` queues the goodbye with
`{"reason": "completed", "escalated": False}`, and
`execute_live_agent_handover(conversation_summary, reason, pre_transfer_message)` queues the message with `"escalated": True` so the
conversation counts as escalated. Both docstrings tell the model to call the
tool without replying first, so the customer doesn't get a reply and then a
separate goodbye. Gate follow-up steps on the state variable the tool sets (the
sample's `text_order_summary` workflow shows `send_sms_summary` only once
`sms_disclosure_played` holds the loaded order's number), and have the follow-up
tool check it too.

- The queued text can include values from state or a tool result, like an
  order number or a confirmation ID. What matters is that the model doesn't
  get to rephrase it. Don't return the text instead (`"phrase": ...` with "say
  it exactly as returned"): the model can still reword it, and the text sits
  in the history as tool output rather than as the agent's reply. Only the
  goodbye and handoff tools queue `end_session`.
- One tool calls another with `tools.<tool_name>({...})`, arguments in one
  dict, the way the sample's tools call `set_next_agent_actions`. The call
  returns a response object, and `.json()["result"]` is the other tool's
  return value. Code can call any registered tool, whether the model can see
  it or not. The nested call shows up under the outer tool in
  `cxas trace get`, but not as a separate call in the conversation history. To
  share logic between tools, put it in a helper tool, register it, and keep
  its name out of the instruction so the model never sees it.
  `check_tool_visibility.py` counts a tool as used when code calls it this way
  or a callback returns `Part.from_function_call(name="...")` for it.

## The callback

```python
def before_model_callback(callback_context, llm_request):
  """Runs the handlers in order and returns the first response one of them builds."""
  for handler in (
      _handle_next_agent_actions,
      _handle_initial_greeting,
      _handle_dynamic_tool_hiding,
  ):
    if (response := handler(callback_context, llm_request)) is not None:
      return response
  return None
```

Queued actions go first, the greeting second, and tool hiding last because it
only matters for calls that reach the model. One callback with several handlers
avoids the startup cost the platform adds per separate callback.

Never add `after_model_callbacks` to inspect or rewrite model replies with
regexes, and never append dynamic rule blocks to `system_instruction` inside
`before_model_callback`. Any rule that depends on session state belongs in
`instruction.txt` gated by `{{% if ... %}}`, where `check_tool_visibility.py`
can render and verify it.

## Platform gotchas

- **Template expressions in `{{ ... }}` output tags:** CES uses a restricted
  template engine (`FullTemplateEngine`). Inside `{{% if ... %}}` control
  blocks it supports `if`/`elif`/`else`, `and`, `or`, `not`, `in`, `==`, `!=`
  and dot access, but rejects `not in` (write `not a in ['x', 'y']`) and
  subscripts like `order['status']` (use `order.status`). Inside `{{ ... }}`
  output tags, CES **only** substitutes bare variables (`{{var}}`, `{{a.b}}`);
  expressions such as `{{ x or "none" }}`, `{{ x | default("none") }}`, or
  `{{ "a" if c else "b" }}` are not evaluated and are sent to the model as
  literal `{{ ... }}` code. Standard Python `jinja2` evaluates those
  expressions, so `check_tool_visibility.py` and `run_locally.py` explicitly
  flag non-bare `{{ ... }}` output tags and leave them literal when
  rendering. `check_tool_visibility.py` also synthesizes branch states from
  `{{% if ... %}}` / `{{% elif ... %}}` conditions (including dotted `OBJECT`
  properties) to catch hidden-branch regressions, undeclared `OBJECT`
  properties, returned-dict prose keys or `**x` spreads, router state
  violations, missing handoff reasons, and hardcoded sample confirmation codes.

- **Single-brace blocks and variables:** Single-brace `{var}` is never
  substituted, and single-brace control blocks (`{% if ... %}`) make the
  platform attach `<state_update>` notes to the start of the turn. Always use
  double-brace control blocks (`{{% if ... %}}`) and double-brace variables
  (`{{var}}`). Never write `{{var}}` inside a tool-call example in
  `instruction.txt` (such as `call tool(id='{{order.order_id}}')`) when `order.order_id`
  can be empty, because it renders as `call tool(id='')`.

- **`Part.from_end_session` arguments:** `Part.from_end_session` takes
  `reason` and `escalated`. Passing `session_escalated` raises a `TypeError`,
  the platform answers with a fallback line, and the queued action stays in
  state, so every later turn fails the same way until it's cleared. The
  `end_session` call it builds does carry `session_escalated`, which is why
  traces and `run_locally.py` show that name.

- **Variable declarations:** Declare every variable in `app.json`
  `variableDeclarations`. Undeclared tool-written variables are dropped
  between turns, and an undeclared variable in the instruction always renders
  empty, which silently flips its branch. `cxas lint` (V100) checks state
  reads and writes in code, and `check_tool_visibility.py` checks the
  variables the instruction uses. `NUMBER` variables, and numbers inside
  OBJECT variables, come back as floats. Group state into OBJECT variables
  (see [Session variables](#session-variables)).

- **`current_date`:** CES provides `current_date` without a declaration, in
  the app's time zone, rendered like `2026-10-16[America/New_York]`. The
  sample puts `Today's date is {{current_date}}.` at the top of `<status>`. Python tools
  run on UTC, so a tool that needs today's date should read
  `context.state["current_date"]` instead of calling `datetime.date.today()`.
  `cxas lint` (V100) only knows it's built in for the instruction, so don't
  declare it; turn V100 off for that tool's file in `cxaslint.yaml`:

  ```yaml
  per_file:
    # Reads current_date, which CES provides without a declaration.
    "tools/<name>/python_function/python_code.py":
      V100: "off"
  ```

  The local scripts fill `current_date` in from your machine's clock; pass it
  in `--state` to test a specific day.

- **Tool docstrings and JSON sync:** The model-facing tool description comes
  from the Python docstring. Keep docstrings focused on what the tool and its
  parameters mean rather than repeating conversation policy, and keep each
  tool JSON's `pythonFunction.description` in sync with
  `scripts/sync_tool_descriptions.py` (which creates missing `<tool>.json`
  wrappers automatically when run without `--check`).

- **Entry function ordering (T004):** Put each tool's entry function, named
  like the tool, first in `python_code.py` and helpers after it, or
  `cxas lint` warns (T004).

- **Linter configuration:** The starter's `cxaslint.yaml` turns off rules that
  don't fit this design (`I001`, `T001`, `T011`, `I012`, `A007`, `A009`,
  `T014`, with the reason next to each) and configures `options.V105.ignore` for
  framework keys (`current_workflow`, `pending_handoff_reason`, `next_agent_actions` in 2-level mode; `[pending_handoff_reason, next_agent_actions]` in `--single-level` mode because `load_workflow` is the sole writer of `current_workflow`).
  Keep it in the app directory; every other rule stays on, apart from per-file
  entries like the `current_date` one above.

- **Deployment propagation:** After `cxas push`, wait about a minute before
  testing. `cxas push` doesn't change an existing app's display name; rename
  it in the console.

## Sample agent

`resources/sample-agent` is a generic, domain-agnostic starter with one root
agent, `Support_Agent`, on `gemini-composite-v2`:

| Mode | Tools | Variables | Router pattern |
| ---- | ----- | --------- | -------------- |
| 2-level (default, `15+` workflows) | 6 (`select_domain`, `load_workflow`, `execute_live_agent_handover`, `graceful_end_session`, `set_next_agent_actions`, `end_session`) | 5 (`current_domain`, `current_workflow`, `next_agent_actions`, `played_greeting`, `pending_handoff_reason`) | `select_domain` (`live_agent`) -> `load_workflow` (`live_agent_escalation`) -> `execute_live_agent_handover` |
| 1-level (`--single-level`, `<= 12` workflows) | 5 (omits `select_domain`) | 4 (omits `current_domain`) | `load_workflow` (`live_agent_escalation`) -> `execute_live_agent_handover` |

In 2-level mode, `select_domain`, `graceful_end_session`, and
`execute_live_agent_handover` are always visible (from `<domain_list>` and
`<anytime_actions>`); `load_workflow` appears once a domain is selected. In
`--single-level` mode, `load_workflow`, `graceful_end_session`, and
`execute_live_agent_handover` are always visible. `set_next_agent_actions`
(compatibility helper) and `end_session` stay hidden from the model (along with
`TRANSFER_TOOLS`). `_handle_next_agent_actions` also latches `end_session` in
`next_agent_actions` so follow-up streaming calls cannot hit the model.
Add your domains, workflows, tools, and grouped `OBJECT` variables directly on
top of this starter without deleting any retail code.
