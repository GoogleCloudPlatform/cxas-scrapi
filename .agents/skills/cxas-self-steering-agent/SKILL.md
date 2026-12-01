---
name: cxas-self-steering-agent
description: >-
  Builds and refactors self-steering CXAS (CES, GECX) conversational agents for
  chat or voice, where the model runs the whole conversation like a contact
  center agent: one root agent, Jinja progressive disclosure (domains and
  workflows loaded through select_domain and load_workflow, or single-level
  load_workflow for up to 12 workflows, plus dynamic tool hiding) and
  deterministic actions (greeting, verbatim text, goodbye and live agent
  handoff through `next_agent_actions`). Ships a generic 6-tool / 5-variable
  starter agent (5-tool / 4-variable with `--single-level`) to build from. Use
  when creating a new CXAS agent, adding domains, workflows or tools to an
  agent built this way, replacing a steering agent with sub-agents or a single
  big prompt, or finding out why such an agent sees or calls the wrong tool.
---

# CXAS self-steering agent

This skill builds self-steering CXAS agents. Treat the model like a capable
person on a support team: give it the power to run the whole conversation and
the awareness to know where it is and why, and set up its job so it can do both.
There's no steering agent and no code making decisions behind the model's back;
the agent steers itself. Progressive disclosure and deterministic actions are
the two main techniques, built from a Jinja instruction template, Python tools,
session state and one small callback on top of the loop CXAS runs.

The skill bundles a generic starter agent
([resources/sample-agent](resources/sample-agent)) with 6 registered tools and
5 declared variables (`5` tools and `4` variables with `--single-level`, zero
domain-specific tools to delete) and these scripts:

- `scripts/scaffold_from_sample.py` copies the starter into a new app
  directory (2-level `select_domain` + `load_workflow` by default, or 1-level
  `load_workflow` with `--single-level`).
- `scripts/check_tool_visibility.py` automatically detects 2-level
  (`select_domain` + `load_workflow`), 1-level (`load_workflow`), and legacy
  (`open_playbook` + `load_task`) topologies, renders the instruction across
  domains, workflows, and synthesized `{{% if ... %}}` branches, lists the tools
  the model can see, and catches template and tool anti-patterns `cxas lint`
  misses.
- `scripts/sync_tool_descriptions.py` copies tool docstrings into tool JSON
  files and creates missing `<tool>.json` wrappers automatically.
- `scripts/run_locally.py` runs tools and the callback on your machine.
- `scripts/run_conversation.py` runs a test conversation against the deployed
  app.

Read [references/guide.md](references/guide.md) before designing or changing an
agent, and see
[references/terminology_benchmark.md](references/terminology_benchmark.md) for
the multi-model Gemini metaprompting study and live CES A/B benchmark comparing
2-level `select_domain` + `load_workflow`, 1-level `load_workflow`, and legacy
`open_playbook` + `load_task`.

## Before you start

- Install the CXAS SDK and CLI, which also brings in `jinja2`: `pip install cxas-scrapi` (use the workspace's virtual environment if it has one).
- Creating an app, pushing and testing call the CES API, so log in first:
  `gcloud auth application-default login`. Building and checking locally don't
  need it.
- Know the GCP project and CES location (for example `us`) the app lives in.

## Rules

1. **The model steers the conversation.** Treat it like a capable person on a
   support team. It makes every conversational decision: what the customer
   needs, which domain to select, which workflow to load, what to ask, which
   tool to call, when to read a disclosure, and when to hand off or say
   goodbye. Give it the power to act (a tool for everything the agent might do,
   including ending the conversation and transferring) and the awareness to act
   well (where it is, what it can do right now, and why it did what it did
   before). Code never makes a conversational decision behind its back: never
   run regex, keyword, or substring checks on customer utterances or model
   replies in callbacks or tools to decide intent, trigger transfers, or
   override tool arguments. Give tools explicitly typed parameters (`bool` for
   confirmations, `int`/`float` for counts, `Literal[...]` for closed sets,
   `Optional[...] = None` for optional fields) so the model classifies what the
   customer meant, and only validate argument formats (digit count, date
   format) in tool code.
1. **One root agent, no sub-agents.** A sub-agent handoff reaches the model as
   `transfer_to_agent(agent_name: "...")` plus history lines like `[Other Agent] said: ...`, so the model announces "transfers" the customer never
   asked about. Keep one agent and swap workflow instructions inside it. If the
   app attaches platform guardrails with a `transferAgent` in `childAgents`,
   keep `transfer_to_agent` and `transferToAgent` hidden in the callback so
   the root model cannot call them directly.
1. **Progressive disclosure (2-level vs. `--single-level`).** Choose 1-level or
   2-level based on workflow count:
   - **1-level (`<= 12` total workflows, `--single-level`)**: Omit
     `<domain_list>` and `select_domain`; use a single always-visible
     `<workflow_list>` and `load_workflow`. Eliminating the outer hop cuts
     Turn-1 latency and router hops substantially while keeping dynamic tool
     hiding intact.
   - **2-level (`15+` workflows across multiple business domains, default)**:
     Keep `instruction.txt` as flat top-level blocks, static ones first:
     `<role>`, `<constraints>`, `<anytime_actions>`, and `<domain_list>`. Then
     come state-dependent blocks: `<workflow_list>` (the selected domain's
     workflows, rendered whenever `current_domain` is set), `<status>` (today's
     date, selected domain, and loaded workflow), `<pending_handoff>` if a tool
     sets `pending_handoff_reason`, a shared prerequisite block when multiple
     workflows start with the same steps, and otherwise `<domain_rules>` (rules
     every workflow in the domain shares, such as switching workflows or
     records) followed by one `<workflow name="...">` block.
   - Never hide `<domain_list>` once a domain is selected or `<workflow_list>`
     once a workflow is loaded; the model needs both to switch when the
     customer changes the subject or has a second request. When several
     workflows start with the same steps (finding and verifying the record),
     write them once in a shared prerequisite block or dedicated prerequisite
     workflow. Group related use cases into domains with a few workflows each,
     and keep each list short so the model never picks from a long menu.
1. **Router tools.** `select_domain(domain_name, rationale)` and
   `load_workflow(workflow_name, rationale)` check exact names (no aliases),
   return structured status and valid names on a miss, and set the state
   variable. `select_domain` clears `current_workflow` (and `--single-level`
   omits `select_domain` and checks `VALID_WORKFLOWS` directly in
   `load_workflow`). The required one-sentence `rationale` stays in the
   history so later turns know why the step happened. Routers write only
   `current_domain` and `current_workflow`: they never set or clear domain
   state (the tool that changes a record clears what depended on it, so a stray
   reload can't wipe a verified record) and never read `rationale`. If routing
   needs context, such as "this is about the item from the greeting", put a
   typed flag on the domain tool that uses it.
1. **Branch with Jinja, not prose, and render one step at a time.**
   - Use double-brace control tags (`{{% if ... %}}`, `{{% elif ... %}}`,
     `{{% else %}}`, `{{% endif %}}`) so the model sees only the branch that
     applies without injecting `<state_update>` blocks into the conversation
     history.
   - Give every `<workflow>` block the same shape: optional `<workflow_rules>`
     (rules for every step of this workflow, including do's and don'ts that only
     apply here), an optional `<collected>` list of confirmed facts in plain
     sentences (never unverified on-file records or a raw
     `<session_snapshot>` variable dump), and a `<current_step>` block with
     one flat `{{% if ... %}} / {{% elif ... %}}` chain, so **only the active
     unfinished step** renders on any model call. A short workflow whose steps
     have no irreversible action or word-for-word script can list its steps
     together in one step; gate a step whenever it leads to a submit-style
     tool or a script, so the model can't reach it early.
   - Steps gate instructions and irreversible actions, not corrections. The
     chain is computed from state on every model call, so going back means
     calling a tool that changes an earlier answer, and the earlier step then
     renders again on the next call. Put every tool that changes an earlier
     answer (a lookup that switches the record, an `update_...` intake tool)
     and every read-only lookup a customer may ask for early in
     `<workflow_rules>`, so it's visible at every step. Keep only submit-style
     actions and word-for-word scripts inside their own step. An edit tool
     named only in its own step gets called anyway from the history, and CES
     fails the turn with "unexpected function call".
   - Every edit clears what depended on the old value (switching orders
     clears the old order's verification and collected details, and changing
     a booking detail resets `summary_confirmed`), so the chain goes back to
     the first step that needs redoing instead of skipping it. Clear only
     what depended on it: never reset an attempt counter outside the tool
     that verifies (the sample counts ZIP failures for the whole
     conversation, so switching orders can't start the count over), and scope
     every done flag to its record by storing the record's ID or clearing the
     flag when the record changes.
   - A step that asks the customer to confirm or choose says "and end your
     turn", so the model waits instead of answering for them. Never call a
     selection or submit tool in the same turn as the lookup that produced
     the choices.
   - Every done step says what can still change and with which tool, or, when
     the agent has no tool for it, that it can't and what to offer instead.
     Without that line the model improvises, for example transferring without
     asking or making up why a change isn't possible.
   - Never write prose state checks (`If zip_verified is false...`) on
     session state variables; branch with `{{% if ... %}}` instead. Only
     fields of the current step's tool result
     (`If it returns invalid_zip...`) belong in prose inside that step.
   - In output tags, CES only substitutes bare variables (`{{var}}`,
     `{{a.b}}`), never expressions like `{{ x or "none" }}` or
     `{{ "a" if c else "b" }}` (which CES sends to the model as literal code)
     and never single-brace `{var}`. Never put `{{var}}` inside tool-call
     examples (`f(arg='{{x}}')`) where an empty `x` renders as `f(arg='')`,
     and never write realistic sample confirmation codes
     (`such as NQAA123456`) in instructions or docstrings because the model
     can read them aloud to customers as real data.
   - Do not put `{{# ... #}}` or `{# ... #}` comments in `instruction.txt`:
     the platform leaves them in the prompt sent to the model and callback.
1. **Tools return facts and status codes, never instructions, full-state
   echoes, or unmasked secrets.**
   - Facts the agent shares (order details, dates, confirmation codes) come
     back in a tool result, not only in the rendered instruction. A step may
     also show them from state, but when the only source was the instruction,
     `gemini-composite-v2` sometimes invented a lookup tool to fetch them and
     failed the turn.
   - Tool responses stay in `llm_request.contents` for the rest of the
     conversation. Never return prose coaching keys (`message`,
     `instructions`, `next_step_guidance`, `wrap_up_guidance`) telling the
     model what to say or do next; put behavior rules in `instruction.txt`.
   - Intake/update tools (`update_...`) return only the fields updated in
     that call (plus `not_recorded` when co-batched fields were skipped
     because an earlier gate wasn't complete), never a full state dump.
   - Keep unverified on-file data (such as `order.on_file_zip` or full account
     numbers) in session state for verification tools to check, and return
     only verified flags or masked values (such as `last4`) to the model. The
     sample's `lookup_order` returns only whether the order exists, and
     `verify_order_zip` returns the order's details once the ZIP code
     matches.
   - Build results from named fields. Never return a raw backend payload or
     spread one into the result (`**data`), and fail closed on backend data:
     eligibility flags default to `False`, and success needs an explicit
     positive field.
   - When the customer picks one of several looked-up records, the tool that
     selects it takes the ID, matches it only against the records the lookup
     stored in state, and on a miss returns what the agent may read out (such
     as masked labels), not the full list of IDs.
   - Final action tools (`submit_cancellation`, `submit_return_pickup`) read
     the target ID and collected fields from validated session state rather
     than trusting LLM-copied arguments, fail closed when prerequisites are
     missing, and accept the final confirmation flag (`confirmed=True` or
     `summary_confirmed=True`) directly so a single-turn confirm-and-submit
     call cannot race. Reset `summary_confirmed` when any booking detail is
     edited, and check the completed state near the top of the step chain so
     resetting `summary_confirmed` after booking can't bring the summary step
     back. Once the action is done, an intake tool must not change the
     collected details on its own, or state drifts from what was submitted:
     either refuse (the sample returns `pickup_already_booked` because it has
     no way to change a booking), or, if the backend can change a submitted
     request, add a tool that changes it there and updates state in the same
     call, and name that tool in the done step.
1. **Few session variables, grouped by the tool that writes them.** Every
   slot, flag and counter declared as its own top-level variable makes an app
   grow by hundreds of variables that are hard to read, review and migrate.
   - Store only what a `{{% if %}}` branch, a rendered fact or a later tool
     needs. Don't copy into state what a tool result already gave the model,
     and don't add a flag for something a branch can test directly.
   - Each tool that writes several values keeps them in one OBJECT variable
     that only it writes: the record a lookup tool found (the sample's
     `order`), the slots an intake tool collects (`return_details`), the
     result of a submit tool (`return_pickup`). A tool that writes one value
     can keep a flat variable. So objects are capped by the number of tools
     that write state.
   - Never let two tools write the same variable. In the default `PARALLEL`
     tool execution mode, tools the model calls in the same step all start
     from the same state, and each write replaces the variable's whole value,
     so one write is lost. A per-domain object written by every tool in the
     domain loses writes this way.
   - Instead of having one tool reset another tool's state when the record
     changes, store the record's ID with the state and compare it:
     `zip_check.verified_order_id == order.order_id`,
     `return_details.order_id == order.order_id`. State from another order
     simply stops matching.
   - Keep variables flat for routing (`current_domain`, `current_workflow`), the
     skill's plumbing (`next_agent_actions`, `played_greeting`,
     `pending_handoff_reason`, `handoff_summary`), and keys another system
     reads as session parameters, such as reporting or telephony keys. Make
     those STRING, since `get_session_params` ignores objects and non-strings.
     If two tools that never run in the same step set one of those keys, list
     it under V105 `ignore` in `cxaslint.yaml`.
   - `cxas lint` reports a variable written by more than one tool in
     `PARALLEL` mode (V105, a warning) and a tool writing several flat
     variables (V106, info). Lint still passes with them, so fix every V105.
   - Data loaded at session start that no tool owns goes in one object only
     the session-start or `before_model` callback writes. `before_tool` and
     `after_tool` callbacks run per tool call and race like tools, so V105
     counts them as writers. Eval mocks go in one read-only object.
   - Declare each OBJECT with `properties` (a type for each) and a `default`
     that lists every property, so the instruction never reads a missing key
     and `cxas lint` (V100 to V104) catches a misspelled property or a name
     left over from a flat layout.
   - The owning tool reads the object, changes it and writes the whole object
     back; never change a nested value in place. Numbers inside objects come
     back as floats, so cast counters with `int()`. The instruction uses dot
     access: `{{% if return_details.reason %}}`, `{{order.order_id}}`.
1. **Anytime actions.** `<anytime_actions>` is static and names
   `{@TOOL: graceful_end_session}` and `{@TOOL: execute_live_agent_handover}`
   (plus any other action that must work from any state, such as a transfer to
   another language), so the agent can end the conversation or transfer in one
   model call from any state without selecting a domain. Rules for these tools
   live only here, never in `<role>` or `<constraints>`, so each
   trigger has one rule. If a domain sends transfers somewhere else, gate the
   anytime line off with `{{% if %}}` instead of writing "follow the domain's
   rule instead". `execute_live_agent_handover` takes a required
   `conversation_summary` (what the customer wanted, what was done, what's
   still open) for the representative. `<anytime_actions>` also holds the
   wrap-up rule: ask whether there's anything else once the customer has what
   they asked for, and give a next step first when the agent couldn't help.
   When a tool decides a transfer is required (such as after too many
   verification mismatches), it sets `pending_handoff_reason` in state. The
   first branch of the workflow chain, `{{% if pending_handoff_reason %}}`, then
   renders a `<pending_handoff>` block in place of the workflow, so the model gets
   one instruction (transfer now) rather than a transfer rule next to a workflow
   step, and `execute_live_agent_handover` reads and clears
   `pending_handoff_reason`. `<anytime_actions>` also holds a catch-all: when
   the customer wants a change that no domain or workflow covers, the model says
   so and offers a representative instead of calling a tool that isn't in its
   list. Keep the catch-all free of domain examples. It's static, so an example
   like "such as changing a submitted request" tells the model that submitted
   requests can't change, even in an agent that has a tool for it. Say what
   can't change in the done step where it's true.
1. **Dynamic tool hiding.** The callback hides every tool whose name has no
   word-boundary match in the rendered instruction. Only `select_domain` (or
   `load_workflow` in `--single-level` mode) and
   the tools named in `<anytime_actions>` may be named in static text. Name a
   tool only as `{@TOOL: name}` and only where the model may call it; a bare
   name in prose ("the lookup_order result") shows the tool in that branch too.
   Never put a tool name in a tag name (`<end_session>` would expose the
   built-in `end_session` tool on every turn) or an unstripped comment, never
   give a domain or workflow the same name as a tool, and mention a tool in every
   branch where the model may need it. Keep the "Your tool list only has the
   tools for the loaded workflow..." rule at the end of `<workflow_list>`.
1. **Deterministic actions only where they matter.** Use code for the greeting,
   for text that must be word for word (a tool that sets a state flag and
   writes `context.state["next_agent_actions"]` directly, or calls
   `tools.set_next_agent_actions` as a compatibility helper), and for the
   goodbye and live agent handoff (a tool that queues the message together
   with `end_session`, which `_handle_next_agent_actions` latches across
   follow-up streaming calls). The model still decides when to call the tool,
   the result says what happened, and the text lands in the history as the
   agent's own reply. A tool never returns text for the model to repeat
   (`phrase`, `script`, "say it exactly as returned"), and only the goodbye and
   handoff tools queue `end_session`. Don't chain workflow steps inside tools
   or switch `current_workflow` from code; later turns can't explain actions their
   instructions don't mention.
1. **One small callback.** A single `before_model_callback` runs
   `_handle_next_agent_actions`, `_handle_initial_greeting`, and
   `_handle_dynamic_tool_hiding`, in that order (scanning all `config.tools`
   declarations and hiding `TRANSFER_TOOLS` too). Never add
   `after_model_callbacks` to inspect or rewrite model replies, and never
   append dynamic rule blocks to `system_instruction` in
   `before_model_callback` (gate rules with `{{% if ... %}}` in
   `instruction.txt` instead).

## Build an agent

1. Get a CES app ID. Create one with `cxas create --project-id <project> --location <location> <display-name>` (the app ID is the last part of the
   app name it prints), or use an existing app you own. Never push over an app
   someone else is using.

1. Copy the sample into a new app directory (pass `--single-level` when the
   agent has `<= 12` workflows and doesn't need an outer domain layer):

   ```bash
   python3 <skill-dir>/scripts/scaffold_from_sample.py \
     --target-dir cxas_app/<app-dir> --app-id <app-id> \
     --project-id <project> --agent-name <Root_Agent_Name> [--single-level]
   ```

1. Plan before editing files. Write a table with one row per workflow (its
   domain if 2-level, the steps in its `<current_step>` chain, the tools each
   step uses, the state each tool sets and the variable it lives in (the tool's
   own object or a flat variable), the tool that changes each earlier answer and
   the state it clears, and what can still change once the workflow is done).
   Steps that several workflows share go in one row for the shared prerequisite
   block. Show it to the user before writing files, unless they asked you to go
   ahead without checking in. Name domains and workflows differently from
   tools.

1. Edit `agents/<Root_Agent_Name>/instruction.txt`. Keep the blocks, their
   order and their tag names (`<role>`, `<constraints>`,
   `<anytime_actions>`, `<domain_list>` (2-level only), `<workflow_list>`,
   `<status>`, `<pending_handoff>`, any shared prerequisite block when workflows
   share steps, `<domain_rules>`, and one `<workflow name="...">` block per
   workflow with `<workflow_rules>`, `<collected>` and `<current_step>` inside)
   but rewrite their content for the new agent: the business and use cases in
   `<role>`, `Today's date is {{current_date}}.` in `<status>` if anything
   depends on dates, its rules in `<constraints>`, and your domains, workflows,
   and step chains. Also change `GREETING` in
   `agents/<Root_Agent_Name>/before_model_callbacks/before_model_callbacks_01/python_code.py`
   and the `description` in `agents/<Root_Agent_Name>/<Root_Agent_Name>.json`.

1. Update the router tools to match the instruction exactly: `VALID_DOMAINS`
   in `tools/select_domain/python_function/python_code.py` and
   `DOMAIN_WORKFLOWS` (or `VALID_WORKFLOWS` with `--single-level`) in
   `tools/load_workflow/python_function/python_code.py`. Replace the starter's
   `rationale` examples in both docstrings with ones from your domain.

1. Add your domain tools and variables on top of the generic starter (there are
   no retail tools or variables to delete). Keep `select_domain` (omitted in
   `--single-level`), `load_workflow`, `graceful_end_session`,
   `execute_live_agent_handover`, `set_next_agent_actions`, and `end_session`,
   along with the starter variables (`current_domain` omitted in `--single-level`,
   `current_workflow`, `next_agent_actions`, `played_greeting`, and
   `pending_handoff_reason`). Declare your tools' state the same way: one
   OBJECT per tool that writes several values, a flat variable for a tool that
   writes one. Reword the docstring and default message of
   `execute_live_agent_handover` if the handoff goes to someone other than a
   representative. Write each new tool in the same shape as a sample tool
   (`tools/<name>/python_function/python_code.py` plus
   `tools/<name>/<name>.json`, entry function first), add it to the `tools`
   list, and declare every state variable and object property it reads or
   writes in `app.json` `variableDeclarations`. Then sync the descriptions:
   `python3 <skill-dir>/scripts/sync_tool_descriptions.py cxas_app/<app-dir>`
   (which creates missing `<tool>.json` wrappers automatically when only
   `python_code.py` exists, and updates existing `pythonFunction.description`
   fields from each entry function's docstring).

1. Check before pushing:

   ```bash
   cxas lint --app-dir cxas_app/<app-dir>
   python3 <skill-dir>/scripts/check_tool_visibility.py cxas_app/<app-dir>
   python3 <skill-dir>/scripts/run_locally.py cxas_app/<app-dir> callback \
     'select_domain={"domain_name": "<domain>", "rationale": "test"}' \
     'load_workflow={"workflow_name": "<workflow>", "rationale": "test"}' callback \
     '<tool>={"<arg>": "<value>"}' callback
   ```

   Keep the starter's `cxaslint.yaml`; it turns off only the rules that
   don't fit this design and keeps `options.V105.ignore` for framework keys
   (`current_workflow`, `pending_handoff_reason`, `next_agent_actions` in
   2-level mode; `[pending_handoff_reason, next_agent_actions]` in
   `--single-level` mode).
   `check_tool_visibility.py` automatically detects 2-level, 1-level, and
   legacy topologies, synthesizes branch states from `{{% if ... %}}` /
   `{{% elif ... %}}` conditions (including `pending_handoff_reason` and dotted
   `OBJECT` properties), and fails on a missing `load_workflow` / `load_task`,
   undeclared instruction variables or `OBJECT` properties, single-brace
   control tags or variables, non-bare `{{ ... }}` output expressions, `not in`
   and subscripts, Jinja comments, hidden domain/workflow lists,
   `<session_snapshot>` state dumps, prose state checks on declared variables,
   hardcoded sample confirmation codes, tools returning coaching prose or text
   to repeat (`message`, `instructions`, `phrase`), spreading dicts (`**x`),
   missing handoff `reason` handling, `afterModelCallbacks`, names shared by a
   domain/workflow and a tool, router lists that don't match the instruction,
   routers writing other state or reading `rationale`, tool names outside
   `{@TOOL: ...}` or in `<role>`, `<context>`, or `<constraints>`, tools
   visible at the start that `<anytime_actions>` doesn't name, registered tools
   nothing uses, and a visible `end_session` or `set_next_agent_actions`. To
   check branches that depend on other state, pass `--state '{"current_domain": "...", "current_workflow": "...", ...}'`
   and add `--print` to read the rendered instruction. `run_locally.py` walks
   one flow per workflow through the real tool and callback code, so Python errors
   show up now instead of after a push. The first `callback` step plays the
   greeting, and each later one prints the tools the model would get next. The
   script doesn't stop you from calling a tool the last callback step hid, so
   follow the visible tools it prints.

1. Push:

   ```bash
   cxas push --app-dir cxas_app/<app-dir> --project-id <project> \
     --location <location> \
     --to projects/<project>/locations/<location>/apps/<app-id> --overwrite
   ```

   Wait about a minute before testing; a session that starts right after a push
   can still run the previous version.

1. Test the greeting, one request per domain/workflow, a goodbye, and a
   handoff. Run a scripted text conversation, then read the stored
   conversation to check the tool calls, results and state changes, not only
   the replies:

   ```bash
   python3 <skill-dir>/scripts/run_conversation.py \
     projects/<project>/locations/<location>/apps/<app-id> \
     "Hi." "<first request>" "<follow-up>" "That's all, thanks."
   cxas trace get <session-id> \
     --app-name projects/<project>/locations/<location>/apps/<app-id> --format text
   ```

   The first message gets the greeting. The stored conversation can take up to
   a minute to show up. The CXAS console simulator works too.

   Test corrections too: change the first answer at the last step, change a
   detail while reviewing a summary, ask for a change after the final action,
   and ask a later step's question early. A reply like "Hmm, I'm having trouble
   with that" usually means the model called a tool the current step hides.

## Add to an existing agent

To add a domain, workflow or tool to an agent built this way, work in its app
directory and skip the parts of "Build an agent" that only apply to a new agent:
copying the sample (step 2), rewriting the whole instruction (step 4), and
updating starter defaults.

1. Plan the new workflows as in step 3, together with the existing workflows
   that share tools or state with them.
1. Add each new workflow to its domain's lines in `<workflow_list>`, to
   `DOMAIN_WORKFLOWS` (or `VALID_WORKFLOWS` in `--single-level` mode), and as a
   new `{{% elif current_workflow == '...' %}}` branch holding its own
   `<workflow name="...">` block (it starts after the shared prerequisite block,
   so it doesn't repeat those steps), and mention the new request in that
   domain's line in `<domain_list>`. A new domain in 2-level mode also needs a
   line in `<domain_list>`, its own branch in `<workflow_list>`, and an entry
   in `VALID_DOMAINS`. Update `<role>` if the agent now covers more.
1. Write new tools as in step 6. Name a submit-style tool only in the step that
   uses it, and put tools that change earlier answers or look things up in the
   workflow's `<workflow_rules>`.
1. Check, push and test as in steps 7 to 9.

## When the model sees or calls the wrong tool

The model only sees what is in `llm_request` for that turn: the rendered system
instruction, the visible tool declarations, and `llm_request.contents`.

1. Find the turn in the stored conversation (`cxas trace get`, as in step 9)
   and work out the state at that point: `current_domain`, `current_workflow`,
   and the variables the instruction branches on.
1. Render that state with `check_tool_visibility.py --state '{...}' --print` to
   read the exact instruction and tool list the model had. A tool that
   shouldn't be visible is named somewhere in that text, often in a shared
   block, an unstripped Jinja comment, or a branch that covers more states than
   intended. If the tool belongs there, check whether an earlier tool response
   in `contents` returned stale coaching prose or whether two steps rendered at
   once.
1. Fix the instruction, tool docstring, or tool return fields rather than
   adding callback heuristics, reproduce the flow with `run_locally.py`, and
   run the checks in step 7 again.

## Checklist

- [ ] The root agent has no `afterModelCallbacks`, and `GREETING`, the agent
  `description`, `<role>`, `<domain_list>` (2-level), `<workflow_list>`, and
  domain `<workflow>` blocks are customized for the agent.
- [ ] `VALID_DOMAINS` (2-level) and `DOMAIN_WORKFLOWS` / `VALID_WORKFLOWS`
  match the instruction exactly, and `<domain_list>` and `<workflow_list>` stay
  visible while a workflow is loaded.
- [ ] Only `select_domain` (or `load_workflow` in `--single-level` mode) and
  the tools named in `<anytime_actions>` are named in static text, and every
  tool is named as `{@TOOL: name}`; no Jinja comments in `instruction.txt` and
  no tool names in tag names; no domain or workflow shares a tool's name.
- [ ] Steps several workflows share are written once (a prerequisite block or
  a dedicated workflow), and the router tools write only `current_domain` and
  `current_workflow`.
- [ ] Every `<workflow>` block has the same shape (`<workflow_rules>`,
  `<collected>`, `<current_step>`), and its `<current_step>` is one flat
  `{{% if ... %}} / {{% elif ... %}}` chain, so only one step renders at a
  time.
- [ ] Tools that change an earlier answer, and read-only lookups a customer
  may ask for early, are named in `<workflow_rules>`; every edit clears what
  depended on the old value, and no tool but the verifier resets an attempt
  counter; confirm and choose steps end the turn; every done step says what
  can still change.
- [ ] State-dependent rules use double-brace `{{% if ... %}}` blocks (never
  prose state checks or `<session_snapshot>` dumps), and output tags use bare
  `{{var}}` variables (never `{{ x or "none" }}` or `{var}`).
- [ ] Tools use explicitly typed parameters (`bool`, `int`/`float`,
  `Literal[...]`, `Optional[...] = None`), return structured status codes and
  facts built from named fields (no `message` or coaching prose, no text to
  repeat, no raw payloads or full-state echoes, no unmasked secrets), and
  never run regex or phrase checks on utterances or model replies.
- [ ] Every variable the instruction or tools use is declared in `app.json`.
  Each variable has one writer tool, a tool that writes several values keeps
  them in one OBJECT declared with `properties` and a full `default`, and
  per-record state holds the record's ID instead of being reset by another
  tool.
- [ ] Tool JSON descriptions match the docstrings (`sync_tool_descriptions.py --check`).
- [ ] `cxas lint` passes with no V105 warnings, `check_tool_visibility.py`
  reports no problems, and a `run_locally.py` flow per workflow runs without
  errors.
