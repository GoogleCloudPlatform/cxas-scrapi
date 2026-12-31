---
title: Rule Reference
description: Complete reference for all CXAS linter rules, organized by category.
---

# Rule Reference

The CXAS linter has 50+ rules across 7 categories. This page documents every rule — what it checks, what triggers it, and how to fix it.

Severities shown are the defaults. You can override any rule's severity in `cxaslint.yaml`.

=== "I — Instructions"

    Rules in the `I` category check `instruction.txt` files for structural correctness, reference validity, and best-practice adherence.

    | ID | Name | Default | Description |
    |----|------|---------|-------------|
    | I003 | `excessive-if-else` | Warning | 3 or more `IF/ELSE` blocks in an instruction |
    | I004 | `negative-triggers` | Warning | Negative conditions in `<trigger>` elements |
    | I005 | `conditional-logic-block` | Warning | `<conditional_logic>` block used for intent classification |
    | I006 | `hardcoded-data` | Warning | Hardcoded phone numbers, prices, or other dynamic data |
    | I007 | `instruction-too-long` | Info | Instruction exceeds word count threshold (default 3000 words) |
    | I008 | `invalid-agent-ref` | Error | `{@AGENT: Name}` references an agent that doesn't exist |
    | I010 | `wrong-agent-syntax` | Error | Wrong agent reference syntax (e.g., `${AGENT:...}` instead of `{@AGENT:...}`) |
    | I011 | `wrong-tool-syntax` | Error | Wrong tool reference syntax (e.g., `{TOOL:...}` instead of `{@TOOL:...}`) |
    | I012 | `unused-tool-in-config` | Warning | Tool is in the agent's JSON config but never referenced in the instruction |
    | I014 | `missing-current-date` | Warning | Instruction (or global instruction) should reference `{current_date}` |
    | I015 | `banned-legacy-xml-tags` | Error | Instruction uses a banned legacy XML tag |
    | I016 | `prose-state-machine` | Warning | Instruction encodes a state machine in prose (named-step GOTOs, retry counters, STOP tokens, state writes, orchestrator `agent_action` traversal) |
    | I017 | `composite-v2-invalid-audio-tags` | Error | Invalid Composite v2 TTS markup (`</prosody>`, `<slow>`, `[tag]`, or translated tags) in instructions or callbacks (`gemini-composite-v2`) |
    | I018 | `composite-v2-normalization-scope` | Warning | Text normalization block lacks a `Scope:` guard excluding tool arguments (`gemini-composite-v2`) |
    | I019 | `live-audio-inline-tags` | Error | Inline TTS delivery tags emitted on native audio-to-audio (`live`) models |
    | I020 | `ces-jinja-subset-syntax` | Error | Instruction uses unsupported CES Jinja syntax (`not in`, `dict['key']` subscripts, or `{# ... #}` comments) |

    ---

    **I003 — excessive-if-else**

    Putting lots of `IF/ELSE` logic in instructions makes the LLM less reliable. LLMs are good at understanding intent, not at executing imperative logic trees. Move branching logic to callbacks.

    *Triggers:* 3 or more lines matching `IF ... ELSE` pattern (case-insensitive).

    *Fix:* Move deterministic branching into a `before_model_callback` or `after_model_callback`. Keep the instruction focused on goals, not conditional flows.

    ---

    **I004 — negative-triggers**

    Negative conditions in `<trigger>` elements confuse the LLM. "Trigger when NOT X" is harder for the model to reason about reliably than "Trigger when Y (the positive case)".

    *Triggers:* `<trigger>` element containing `NOT`, `is NOT`, or similar negations.

    *Fix:* Rewrite as a positive trigger. If you need to exclude a case, use a separate, earlier `<step>` that captures that case explicitly.

    ---

    **I005 — conditional-logic-block**

    `<conditional_logic>` blocks with priority-ordered conditionals are a pattern that confuses models because they require the model to evaluate conditions in order and pick the first match.

    *Triggers:* Presence of `<conditional_logic>` in the instruction.

    *Fix:* Use separate `<step>` elements with distinct triggers instead.

    ---

    **I006 — hardcoded-data**

    Phone numbers, prices, and other frequently-changing data in instructions create maintenance problems and risk the agent giving outdated information.

    *Triggers:* Patterns matching phone numbers or dollar amounts in non-template lines.

    *Fix:* Move dynamic data to tool responses. The agent should call a tool to get the current value, not read it from the instruction.

    *Configurable:* You can add custom patterns in `cxaslint.yaml` under `options.I006.patterns`.

    ---

    **I007 — instruction-too-long**

    Very long instructions tax the model's context window and can reduce reliability. Consider splitting into multiple sub-agents.

    *Triggers:* Word count exceeds the configured threshold (default: 3000 words).

    *Fix:* Split complex responsibilities into sub-agents. Each agent should have a focused, manageable instruction.

    *Configurable:* Set `options.I007.max_words` in `cxaslint.yaml`.

    ---

    **I008 — invalid-agent-ref**

    The `{@AGENT: Name}` syntax transfers control to another agent. If the referenced agent doesn't exist, the LLM can't transfer.

    *Triggers:* `{@AGENT: Name}` where `Name` doesn't match any agent in the app.

    *Fix:* Check the agent display name or resource name. The fix message lists available agents.

    ---

    **I010 — wrong-agent-syntax**

    Common wrong forms for agent references that look almost right but won't be recognized by the platform.

    *Triggers:* `${AGENT:...}`, `{AGENT:...}` (without `@`), or `${@AGENT:...}`.

    *Fix:* Use `{@AGENT: Display Name}` (with `@` sign, space after colon).

    ---

    **I011 — wrong-tool-syntax**

    Similar to I010, but for tool references.

    *Triggers:* `${TOOL:...}`, `{TOOL:...}`, or `${@TOOL:...}`.

    *Fix:* Use `{@TOOL: Tool Name}`.

    ---

    **I012 — unused-tool-in-config**

    If a tool is in the agent's JSON but never referenced in the instruction, the LLM doesn't know it can call the tool — which makes having it in the config pointless.

    *Triggers:* Tool appears in `agent.json`'s `tools` array but has no `{@TOOL: ...}` reference in `instruction.txt`.

    *Fix:* Either add `{@TOOL: tool_name}` to the instruction (with appropriate context), or remove the tool from the agent's config.

    ---

    **I014 — missing-current-date**

    Instructions should reference `{current_date}` or `{{current_date}}` so the agent knows the current date at runtime. This is important for date-sensitive tasks. If the global instruction or all agent instructions reference it, the warning is suppressed.

    *Triggers:* No `current_date` reference found in `instruction.txt` or `global_instruction.txt`.

    *Fix:* Add `{current_date}` or `{{current_date}}` to the instruction or global instruction.

    ---

    **I015 — banned-legacy-xml-tags**

    Instructions must not contain legacy CamelCase or state-machine XML tags that diverge from the canonical lowercase taskflow schema.

    *Triggers:* Presence of tags like `<Agent>`, `<Conversation_Schema>`, `<Persona>`, `<Role>`, `<General_Instruction>`, `<Context>`, `<state>`, `<transitions>`, or `<transition>`.

    *Fix:* Rewrite using the canonical lowercase taskflow schema: `<role>`, `<persona>`, `<primary_goal>`, `<constraints>`, `<guidelines>`, `<taskflow>`, `<subtask>`, `<step>`, `<trigger>`, `<action>`.

    ---

    **I016 — prose-state-machine**

    The single most damaging instruction anti-pattern: hand-building a finite-state machine inside the prompt and asking the LLM to execute it every turn. The model is made to read a counter variable, compare it to a literal, branch to a named step, write state back, and follow `agent_action` codes verbatim — control flow that an LLM executes unreliably and that belongs in deterministic code. This rule is a deterministic, multi-signal composite: it scores eleven independent surface forms (retry/attempt counters, `STOP.` halt tokens, `->` transitions, conditional "go to step X" dispatch edges, back-edge loops, `{var} == value` tests, UPPER_SNAKE state writes, `lookup_flag: "INIT"` orchestrator traversal, `follow the returned agent_action verbatim`, a "state machine" named in a step, and `IF`-on-result-code) grouped into four categories, and fires only on co-occurrence (or a single high-confidence marker) so that a well-designed, declarative instruction stays silent.

    *Triggers:* A high-confidence marker on its own (a retry-counter read/write, an UPPER_SNAKE state write, a `lookup_flag` enum, an `agent_action`-verbatim loop, or a "state machine" step name); **or** signals from ≥ 2 categories totalling ≥ 4 occurrences; **or** ≥ 3 strong control-flow edges (conditional jumps + loop back-edges). Plain forward navigation ("proceed to subtask conclusion") on its own never fires. Surface forms are kept disjoint from I003 and I005 so no line is double-reported. Content inside `<inline_example>` regions is ignored.

    *Fix:* Move the control flow out of the prompt. Put retry/attempt counters and failure limits in a `before_model`/`after_model` callback — keep retry state in Python (a `_retries` dict), never in a `{counter}` the LLM has to read and increment. Replace `Proceed to subtask X` / `Loop back to step Y` / `STOP` GOTOs, state-variable writes, and `IF`-on-`agent_action` dispatch with deterministic callback logic so code owns routing. Then rewrite the instruction to state the *goal*, not a transition table.

    *Configurable:* `options.I016.min_distinct_categories` (default 2), `options.I016.min_total` (default 4), `options.I016.min_strong_edges` (default 3).

=== "C — Callbacks"

    Rules in the `C` category check callback `python_code.py` files for naming conventions, correct signatures, and safe coding practices.

    | ID | Name | Default | Description |
    |----|------|---------|-------------|
    | C001 | `callback-fn-name` | Error | Callback function name must match callback type |
    | C002 | `callback-args` | Error | Callback must have correct argument count for its type |
    | C003 | `callback-camelcase` | Error | CES requires snake_case function names, not camelCase |
    | C004 | `callback-return-type` | Warning | Model callbacks should return `LlmResponse`, not `dict` |
    | C005 | `callback-hardcoded-phrases` | Warning | Hardcoded phrase lists for intent detection |
    | C006 | `callback-bare-except` | Warning | Bare `except:` without logging swallows errors silently |
    | C007 | `callback-tool-naming` | Info | Verify `tools.*` call uses correct naming convention |
    | C010 | `callback-python-syntax` | Error | Callback Python file must have valid syntax |
    | C011 | `state-none-assignment` | Warning | Session state keys should not be assigned `None` (callbacks and tools) |
    | C012 | `after-model-unreturned-response` | Error | `after_model_callback` mutates or constructs `LlmResponse` without returning it |
    | C018 | `callback-llm-response-traps` | Error | Catches `Part.from_text(partial=...)`, `Part.from_end_session(session_escalated=...)`, `partial=True` hazards, and empty `parts=[]` |
    | C019 | `sandbox-typing-and-imports` | Error | Unimported `typing` annotations, blocked sandbox HTTP/process imports, or `ThreadPoolExecutor` + `tools.*` (callbacks, tools, `python_lib/`, and bundled `_modules`) |
    | C025 | `shared-python-bundle-integrity` | Error | Validates `python_lib/` syntax and CXAS bundle blocks in entrypoints (experimental; requires `CXAS_EXPERIMENTAL_PROFILES=1`) |

    ---

    **C001 — callback-fn-name**

    Each callback type has a required entry function name. The platform looks for this specific function name when loading the callback.

    | Callback type | Required function name |
    |---------------|----------------------|
    | `before_model_callbacks` | `before_model_callback` |
    | `after_model_callbacks` | `after_model_callback` |
    | `before_agent_callbacks` | `before_agent_callback` |
    | `after_agent_callbacks` | `after_agent_callback` |
    | `before_tool_callbacks` | `before_tool_callback` |
    | `after_tool_callbacks` | `after_tool_callback` |

    *Fix:* Rename or add the entry function with the correct name.

    ---

    **C002 — callback-args**

    Each callback type has a required set of arguments. The platform passes specific objects; missing arguments cause runtime errors.

    | Callback type | Required arguments |
    |---------------|--------------------|
    | `before_model_callbacks` | `callback_context`, `llm_request` |
    | `after_model_callbacks` | `callback_context`, `llm_response` |
    | `before_agent_callbacks` | `callback_context` |
    | `after_agent_callbacks` | `callback_context` |
    | `before_tool_callbacks` | `tool`, `input`, `callback_context` |
    | `after_tool_callbacks` | `tool`, `input`, `callback_context`, `tool_response` |

    ---

    **C003 — callback-camelcase**

    CES requires all function names to be `snake_case`. Functions with camelCase names are silently ignored.

    *Triggers:* Any function definition using camelCase (e.g., `def injectContext():`).

    *Fix:* Rename to `inject_context`.

    ---

    **C004 — callback-return-type**

    Model callbacks (before/after model) should return `LlmResponse` or `None`, never a raw `dict`. Returning a dict causes unpredictable behavior.

    *Fix:* Use `return LlmResponse.from_parts(parts=[Part.from_text(text="...")])`.

    ---

    **C005 — callback-hardcoded-phrases**

    Hardcoded lists of phrases for intent detection in callbacks miss natural language variations. The LLM in the instruction is better at this.

    *Fix:* Keep intent detection in the instruction. Use callbacks for execution only.

    ---

    **C006 — callback-bare-except**

    A bare `except:` catches everything — including platform-internal exceptions that should propagate. Always catch specific exceptions or use `except Exception as e:` with logging.

    *Fix:* Replace `except:` with `except Exception as e: logging.error(...)`.

    ---

    **C010 — callback-python-syntax**

    Invalid Python syntax means the callback file can't be loaded. The platform silently fails to register callbacks with syntax errors.

    *Fix:* Fix the syntax error. Run `python -m py_compile python_code.py` locally to check.

    ---

    **C019 — sandbox-typing-and-imports**

    Catches CES Python sandbox load and runtime hazards across callbacks, Python tools, shared `python_lib/` source modules, and inline `CXAS BUNDLE` `_modules` tables embedded in built entrypoints.

    *Triggers:* An unimported legacy `typing` annotation (e.g. `Optional`, `Dict`, `List`, `Any`) without `from __future__ import annotations`, a blocked sandbox import (`requests`, `httpx`, `aiohttp`, `urllib3`, `urllib.request`, `socket`, `subprocess`), or `ThreadPoolExecutor` combined with synchronous `tools.*` calls.

    *Fix:* Import the annotation from `typing` (or use Python 3.10+ built-in generics / `from __future__ import annotations`), replace blocked HTTP clients with `from ces_requests import ces_requests`, and use `await asyncio.gather(async_tools.<name>(...), ...)` instead of `ThreadPoolExecutor`.

    ---

    **C025 — shared-python-bundle-integrity** *(experimental; requires `CXAS_EXPERIMENTAL_PROFILES=1`)*

    Validates shared Python modules under `python_lib/` for UTF-8 readability and compile-time syntax, and checks every callback/guardrail/tool entrypoint that imports `python_lib.*` at runtime (excluding `if TYPE_CHECKING:` blocks and `try: ... except ImportError:` imports) against its `# >>> CXAS BUNDLE` block written by `cxas build`.

    *Triggers:* Syntax/UTF-8 error or symlink in `python_lib/`, unbalanced or malformed bundle markers, a `python_lib` module the entrypoint needs (directly, via `from python_lib import <submodule>`, or transitively through a bundled module) that is missing from the bundle block, or a `python_lib.*` import with neither a bundle block nor a local `python_lib/` (`Error`); an unbundled `python_lib.*` import when local `python_lib/` exists, or a bundle whose module set or embedded sources differ from what `cxas build` would emit from `python_lib/` (`Warning`, re-run `cxas build`). The required module set is computed with the same import resolver `cxas build` uses.

    *Fix:* Fix syntax errors or run `cxas build` before deploying to CES.

=== "T — Tools"

    Rules in the `T` category check tool `python_code.py` files.

    | ID | Name | Default | Description |
    |----|------|---------|-------------|
    | T002 | `tool-docstring` | Warning | Tool missing docstring |
    | T003 | `tool-type-hints` | Info | Tool function arguments lack type hints |
    | T004 | `tool-fn-name` | Warning | Tool function name should match tool directory name |
    | T005 | `tool-high-cardinality` | Info | High-cardinality input arguments |
    | T006 | `tool-return-explosion` | Info | Tool returning excessive data |
    | T008 | `tool-displayname-unreferenced` | Warning | Tool displayName not referenced by any agent |
    | T009 | `tool-kwargs-signature` | Error | Tool function uses `**kwargs` |
    | T010 | `tool-python-syntax` | Error | Tool Python file must have valid syntax |
    | T011 | `tool-none-default` | Error | Tool parameter uses `None` as default value |
    | T012 | `tool-json-missing-description` | Error | Tool JSON configuration must include description |
    | T015 | `tool-entry-first-def` | Error | Entry tool function must be the first top-level `def` in `python_code.py` |
    | T016 | `tool-return-dict-annotation` | Warning | Python tool entry function should declare a `-> dict` return annotation |

    ---

    **T002 — tool-docstring**

    CES uses the tool's docstring as its description for the LLM. Without a docstring, the LLM has to guess when to call the tool based on its name alone.

    *Fix:* Add a descriptive docstring explaining when and how the LLM should use the tool.

    ---

    **T004 — tool-fn-name**

    The tool function name should match the directory name for consistency. CES uses the function name for certain routing.

    ---

    **T005 — tool-high-cardinality**

    Arguments like `timestamp`, `latitude/longitude`, or internal `session_id`/`request_id` values are hard for users to express, especially in voice mode.

    *Fix:* Design arguments that a human can express naturally (e.g., `region`, `category`, `last_n_days`).

    ---

    **T009 — tool-kwargs-signature**

    The platform silently drops tools that use `**kwargs` in their signature. Always use explicit named parameters.

    *Fix:* Replace `def my_tool(**kwargs):` with `def my_tool(param1: str = '', param2: str = '') -> dict:`.

    ---

    **T011 — tool-none-default**

    Parameters with `None` as a default value cause the platform to silently drop the tool during import. Use type-appropriate defaults instead.

    *Fix:* Change `def tool(name: str = None):` to `def tool(name: str = '') -> dict:`.

    ---

    **T012 — tool-json-missing-description**

    Tool JSON configuration must include a description (or, for `pythonFunction` tools, a docstring on the Python tool function). The LLM relies on this description to know when to call the tool.

    *Triggers:* The description field is missing or empty in the tool's JSON configuration (and, for `pythonFunction` tools, the Python tool function also lacks a docstring).

    *Fix:* Add a docstring to the Python tool function or a `'description'` key within the tool type object (`pythonFunction`, `remoteAgentTool`, `widgetTool`, etc.) in the tool's JSON file.

=== "E — Evals"

    Rules in the `E` category check golden and simulation YAML files.

    | ID | Name | Default | Description |
    |----|------|---------|-------------|
    | E001 | `eval-yaml-parse` | Error | Eval file must be valid YAML |
    | E002 | `eval-structure` | Error | Golden eval must have `conversations:` key |
    | E003 | `eval-tool-exists` | Warning | Tool calls in evals must reference existing tools |
    | E004 | `eval-session-param` | Warning | Session parameters should reference known variables |
    | E005 | `eval-duplicate-keys` | Error | Duplicate YAML keys (second overwrites first) |
    | E006 | `eval-no-mocks` | Warning | Golden with `tool_calls` but no `session_parameters` |
    | E007 | `eval-agent-not-string` | Error | Golden `agent` field must be a plain string, not a dict |
    | E008 | `eval-missing-agent` | Warning | Golden turn has `user` but no `agent` field |
    | E009 | `eval-sim-missing-tags` | Warning | Simulation eval missing `tags` field |
    | E010 | `eval-tool-test-wrong-key` | Error | Tool test uses `test_cases` instead of `tests` |
    | E011 | `eval-invalid-match-type` | Error | Invalid `$matchType` value in golden `tool_calls` |
    | E012 | `eval-shadow-structure` | Error | Shadow eval needs `conversation_id` and non-empty `expectations`, a valid `replay_mode`, and only known keys (unknown keys are warnings) |
    | E013 | `eval-simulation-structure` | Error | Simulation / CXAS 2.0 Milestone eval needs a `name`, a non-empty `steps` list, an actionable key per step (`goal`, `static_utterance`, or `event`), `inject_variables` only on step 1, and only known keys |

    ---

    **E006 — eval-no-mocks**

    A golden that exercises tool calls without mock session parameters will make real API calls during testing — unpredictable and slow. Provide `common_session_parameters` to mock tool responses.

    ---

    **E008 — eval-missing-agent**

    Every turn with a `user` field must have a corresponding `agent` field. Without it, the platform reports "UNEXPECTED RESPONSE" for any agent response, causing false failures.

    ---

    **E010 — eval-tool-test-wrong-key**

    SCRAPI expects tool test YAML to use `tests:` as the top-level list key. Using `test_cases:` causes all tests to be silently skipped — SCRAPI returns 0 tests with no error.

    *Fix:* Rename `test_cases:` to `tests:`.

    ---

    **E011 — eval-invalid-match-type**

    Valid `$matchType` values are: `ignore`, `semantic`, `contains`, `regexp`. Common typos like `regex` (should be `regexp`) or `fuzzy` (should be `semantic`) silently fall back to exact matching.

    ---

    **E012 — eval-shadow-structure**

    Applies to YAML files under `evals/shadows/`. Each shadow eval needs a `conversation_id` and at least one natural-language expectation. `replay_mode` (on the case or in `config:`) must be `hybrid` or `exact`. Unknown keys in a case or in the `config:` block are reported as warnings with a *did you mean* suggestion, because ShadowEvals would otherwise ignore them silently (for example `session_params` instead of `session_parameters`).

    ---

    **E013 — eval-simulation-structure**

    Applies to simulation and CXAS 2.0 Milestone evaluation YAML files under `evals/simulations/`. Each test case under `evals:` must define a `name` and a non-empty `steps` list where every step contains at least one actionable field (`goal`, `static_utterance`, or `event`), `inject_variables` only appears on step 1, `event` mappings specify `event` or `name`, and eval/step keys match the supported simulation and milestone schemas.

=== "A — Config"

    Rules in the `A` category check `app.json` and agent JSON configuration files.

    | ID | Name | Default | Description |
    |----|------|---------|-------------|
    | A001 | `config-json-parse` | Error | Config file must be valid JSON |
    | A002 | `config-required-fields` | Error | Config must have required fields (`name`, `displayName`) |
    | A003 | `config-tool-exists` | Error | Agent config references a non-existent tool |
    | A004 | `config-missing-instruction` | Error | Agent directory must have an `instruction.txt` file |
    | A005 | `config-root-missing-end-session` | Error | Root agent must have `end_session` tool |
    | A006 | `config-root-agent` | Error | App config must have a valid `rootAgent` pointing to an existing agent directory |
    | A013 | `composite-v2-speech-instruction` | Warning | Legacy Director's Notes in `synthesizeSpeechConfigs` or missing `voiceInstructionMode: "NO_INSTRUCTION"` on `gemini-composite-v2` |
    | A014 | `async-tool-missing-inactivity-timeout` | Error | Apps with `ASYNCHRONOUS` tools must configure `audioProcessingConfig.inactivityTimeout` |
    | A015 | `variable-count-limit` | Warning | App `variableDeclarations` exceeds 95 top-level variables (platform cap ~100) |
    | A016 | `llm-policy-guardrail-limit` | Warning | More than 10 enabled `llmPolicy` guardrails attached to an app |
    | A017 | `variable-defaults-and-env-vars` | Error | Validates `variableDeclarations` default types and cross-checks `"$env_var"` placeholders against `environment.json` |
    | A018 | `tool-and-toolset-env-vars` | Error | Validates `"$env_var"` placeholders across `tools/` and `toolsets/` manifests against `environment.json` |
    | A019 | `agent-composite-model-placement` | Error | Rejects `gemini-composite-*` models in agent-level `modelSettings.model` |

    ---

    **A003 — config-tool-exists**

    An agent JSON that lists a tool that doesn't exist in the app results in the agent having no access to that tool — silently, with no error from the platform.

    ---

    **A005 — config-root-missing-end-session**

    The root agent must have `end_session` in its `tools` array. Without it, the agent can never cleanly terminate a conversation.

    ---

    **A006 — config-root-agent**

    App configuration must have a valid `rootAgent` field in `app.json` pointing to an existing agent directory. It must be camelCase, a string, and the corresponding agent directory and JSON file must exist.

    *Triggers:* `root_agent` (snake_case) is used instead of `rootAgent`, `rootAgent` is missing or not a string, or the referenced agent directory/JSON is missing.

    *Fix:* Add or fix the `rootAgent` field in `app.json` and ensure the agent directory and config file exist.

    ---

    **A017 — variable-defaults-and-env-vars**

    Validates `variableDeclarations[].schema.default` types (`BOOLEAN`, `STRING`, `INTEGER`, `NUMBER`, `OBJECT`, `ARRAY`) in `app.json` / `app.yaml` and cross-validates `"$env_var"` placeholders against `environment.json` (or `--env-file` when provided).

    *Triggers:* A static `schema.default` does not match its declared `schema.type` (e.g. `"true"` on a `BOOLEAN`), `variableDeclarations` is placed at the top level of `environment.json` instead of under `app.variableDeclarations`, a `"$env_var"` variable is missing or has a mismatched type in `environment.json`, or `environment.json` overrides a variable that is undeclared or lacks `"default": "$env_var"` in `app.json`.

    *Fix:* Ensure `schema.default` values match the declared schema type, set `"default": "$env_var"` in `app.json` for environment-specific variables, and nest per-environment values under `app.variableDeclarations` in `environment.json`.

    ---

    **A018 — tool-and-toolset-env-vars**

    Cross-validates `"$env_var"` placeholders across all `tools/` and `toolsets/` manifests (including `connectorToolset.connection`, `mcpToolset.serverAddress` / `mcpTool.serverAddress`, `openApiTool` / `openApiToolset` schema URLs, `apiAuthentication.*`, `connectorTool.connection`, `dataStoreTool`, `fileSearchTool`, `remoteAgentTool`, `applicationIntegrationTool`, `enterpriseAgentTool`, and `googleSearchTool`) against `environment.json` (or `--env-file` when provided).

    *Triggers:* A tool or toolset declares `"$env_var"` (or references an OpenAPI schema containing `$env_var`), `environment.json` / `--env-file` is present, and the matching entry under `tools.<key>` / `toolsets.<key>` is missing, still `"$env_var"`, empty, or fails the expected GCP resource-name or HTTP/HTTPS URL format.

    *Fix:* Define the concrete environment-specific value under `tools.<displayName_or_dir>` or `toolsets.<displayName_or_dir>` in `environment.json` (or `--env-file`).

    ---

    **A019 - agent-composite-model-placement**

    CES only accepts `gemini-composite` / `gemini-composite-*` aliases (such as `gemini-composite-v1` and `gemini-composite-v2`) at the app level (`app.json` / `app.yaml` `modelSettings.model`). Setting a composite model (including `models/...` or `publishers/.../models/...` resource prefixes) inside an agent config (`agents/<name>/<name>.json` or `.yaml`) causes `cxas push` and agent update calls to fail with a server field violation.

    *Triggers:* Any non-app config sets `modelSettings.model` (or `model_settings.model`) to `gemini-composite` or `gemini-composite-*` (with or without a `models/` resource prefix).

    *Fix:* Move `modelSettings.model` to `app.json` and omit it from the agent config (or set a supported per-agent non-composite model override).

=== "S — Structure"

    Rules in the `S` category perform cross-reference checks between multiple files.

    | ID | Name | Default | Description |
    |----|------|---------|-------------|
    | S002 | `agent-tool-references` | Error | Instruction references tools not in the agent's tool list |
    | S003 | `callback-file-references` | Error | Agent JSON references callback files that don't exist |
    | S004 | `child-agent-references` | Error | Agent JSON references child agents that don't exist |
    | S005 | `strict-agent-path-layout` | Error | Agent config paths must be app-relative and prefixed with `agents/{agent_name}/` |
    | S006 | `strict-tool-path-layout` | Error | Tool config paths must be app-relative and prefixed with `tools/{tool_name}/` |
    | S007 | `sub-agent-single-parent` | Error | Sub-agents must have at most one parent agent (tree constraint) |
    | S008 | `singleton-guardrail-types` | Error | At most one guardrail of each singleton type (`llmPromptSecurity`) per app |
    | S009 | `guardrail-re2-quantifier-spacing` | Error | Guardrail `contentFilter` regex contains spaces inside RE2 repetition quantifiers (`{m, n}`) |
    | S010 | `app-resource-references` | Error | App JSON references guardrails or `globalInstruction` files that don't exist |
    | S011 | `agent-resource-references` | Error | Agent JSON references guardrails, toolsets, or `instruction` files that don't exist |
    | S012 | `tool-file-references` | Error | Tool JSON references `pythonCode` or `openApiSchema` files that don't exist |
    | S013 | `toolset-file-references` | Error | Toolset JSON references `openApiSchema` files that don't exist |
    | S014 | `eval-resource-dir-casing` | Error | Evaluation expectation and dataset directories must use camelCase (`evaluationExpectations/` and `evaluationDatasets/`) |
    | S020 | `openapi-schema-in-resource-dir` | Error | OpenAPI schema file placed directly under `tools/` or `toolsets/` instead of a resource subdirectory |

    These rules are similar to I009 and I013 but operate at a higher level, cross-referencing the agent JSON config against the local file system.

    ---

    **S008 — singleton-guardrail-types**

    The platform allows only one guardrail of certain types per app — currently `llmPromptSecurity`. The console UI enforces the limit, but the App Import API used by `cxas push` does not, so pushing duplicates leaves the app un-editable in the console ("Too many llm prompt security guardrails, the limit is 1").

    *Triggers:* More than one directory under `guardrails/` declares the same singleton guardrail type (`llmPromptSecurity` or `llm_prompt_security`).

    *Fix:* Keep a single guardrail of that type and remove the others.

    ---

    **S010 — app-resource-references**

    Validates that every guardrail referenced in `app.json` `guardrails` resolves to an existing guardrail directory/file stem or `displayName` under `guardrails/`, and that an explicit `globalInstruction` file path exists on disk.

    ---

    **S011 — agent-resource-references**

    Validates that every guardrail in `<agent>.json` `guardrails`, every toolset in `<agent>.json` `toolsets`, and any explicit `instruction` file path in `<agent>.json` exist on disk. Like `cxas push`/`cxas build`, `S011` resolves the `instruction` path app-root-first and then relative to the agent's own directory (so `instruction.txt` next to `<agent>.json` satisfies `S011`, though default-on `S005` still requires the `agents/<agent>/` prefix unless disabled or overridden).

    ---

    **S012 — tool-file-references**

    Validates that `pythonFunction.pythonCode` and `openApiTool.openApiSchema` file paths in `<tool>.json` exist on disk when non-inline paths are specified.

    ---

    **S013 — toolset-file-references**

    Validates that `openApiToolset.openApiSchema` file paths in `<toolset>.json` exist on disk when non-inline paths are specified.

    ---

    **S014 - eval-resource-dir-casing**

    Both `cxas push` and CES `ImportApp` archive only camelCase `evaluationExpectations/` and `evaluationDatasets/` directories at the app root and drop snake_case `evaluation_expectations/` and `evaluation_datasets/` folders.

    *Triggers:* `evaluation_expectations/` or `evaluation_datasets/` exists under the app root.

    *Fix:* Rename `evaluation_expectations/` to `evaluationExpectations/` and `evaluation_datasets/` to `evaluationDatasets/`.

    ---

    **S020 — openapi-schema-in-resource-dir**

    A file directly under `tools/` or `toolsets/` is an OpenAPI/Swagger schema (its top level has `openapi` or `swagger` and no tool/toolset keys such as `displayName` or `openApiTool`). A schema in a resource directory is not a resource: `cxas push`, `cxas package`, `cxas lint`, and `cxas build` treat it only as a schema referenced by a tool or toolset.

    *Triggers:* A flat `.json`/`.yaml`/`.yml` file in `tools/` or `toolsets/` (not in a resource subdirectory) that parses as an OpenAPI/Swagger document.

    *Fix:* Move the file into the referencing resource's directory (`tools/<tool_name>/` for `tools/`, or `toolsets/<toolset_name>/` for `toolsets/`, as S013 requires) and update the referencing `openApiSchema` path.

=== "V — Schema"

    Rules in the `V` category validate resource configs against the CES protobuf schema. These catch structural issues that would cause API errors on push.

    | ID | Name | Default | Description |
    |----|------|---------|-------------|
    | V001 | `schema-app-valid` | Error | App config conforms to CES proto schema |
    | V002 | `schema-agent-valid` | Error | Agent config conforms to CES proto schema |
    | V003 | `schema-tool-valid` | Error | Tool config conforms to CES proto schema |
    | V004 | `schema-toolset-valid` | Error | Toolset config conforms to CES proto schema |
    | V005 | `schema-guardrail-valid` | Error | Guardrail config conforms to CES proto schema |
    | V006 | `schema-evaluation-valid` | Error | Evaluation config conforms to CES proto schema |
    | V007 | `schema-eval-expectation-valid` | Error | Evaluation expectation config conforms to CES proto schema |
    | V008 | `schema-eval-dataset-valid` | Error | Evaluation dataset config conforms to CES proto schema |

    Schema validation catches issues like unknown fields, wrong types, and missing required fields — before you try to push and get a cryptic API error.

=== "V — Variables"

    Rules in the `V` category (Variables) validate state, instruction, and eval references against declared variables in `app.json` `variableDeclarations`.

    | ID | Name | Default | Description |
    |----|------|---------|-------------|
    | V100 | `variable-declared` | Error | State reads/writes (or eval refs) must reference a declared variable |
    | V101 | `variable-type-match` | Error | State write must match the declared schema type for the variable |
    | V102 | `nested-property-exists` | Error | Dotted state keys must resolve to declared OBJECT properties |
    | V103 | `no-stale-flat-var-regression` | Warning | Reference matches a nested property — likely a stale flat-variable reference |
    | V104 | `instruction-variable-ref` | Error | Instruction {var} references must resolve to a declared variable |
    | V105 | `variable-single-writer` | Warning | Each session variable should have one writer tool when tools run in parallel |
    | V106 | `tool-flat-variable-group` | Info | A tool that writes several flat variables should keep them in one OBJECT variable |

    ---

    **V100 — variable-declared**

    State reads/writes in callbacks/tools, or variable references in evals, must target a declared variable in `app.json`'s `variableDeclarations`. Undeclared variables cause silent failures at runtime.

    *Triggers:* Dotted path or flat name referenced but not found in `variableDeclarations`.

    *Fix:* Declare the variable under `variableDeclarations` in `app.json`.

    ---

    **V101 — variable-type-match**

    State writes in callbacks or tools must assign values that match the declared schema type for that variable.

    *Triggers:* Literal type of assigned value (e.g. integer) doesn't match the declared schema type (e.g. STRING).

    *Fix:* Assign a value of the correct type, or update the schema in `app.json`.

    ---

    **V102 — nested-property-exists**

    Dotted state keys must resolve to declared properties of `OBJECT` type variables.

    *Triggers:* Accessing a nested property (e.g. `obj.prop`) where `obj` is not an `OBJECT`, or `prop` is not declared in `obj`'s properties schema.

    *Fix:* Add the property to the schema in `app.json` or correct the code reference.

    ---

    **V103 — no-stale-flat-var-regression**

    Detects top-level state references or instruction template references that match a nested property, indicating a likely stale flat-variable reference that should be updated to the nested path.

    *Triggers:* Accessing `child` when it has been migrated to `parent.child` in the schema.

    *Fix:* Replace the flat reference with the dotted path (e.g. `parent.child`).

    ---

    **V104 — instruction-variable-ref**

    Instruction template references (e.g. `{var}`) must resolve to a declared variable. Unresolved references silently resolve to empty strings at runtime.

    *Triggers:* `{var}` reference where `var` is not declared or doesn't resolve.

    *Fix:* Declare the variable in `app.json` or fix the reference.

    ---

    **V105 — variable-single-writer**

    With the default `"toolExecutionMode": "PARALLEL"`, tools the model calls in the same step all start from the same session state, and each write replaces the variable's whole value. When two tools write the same variable (most visibly an OBJECT variable that several tools update), one tool's change can be lost. An agent's `before_tool` and `after_tool` callbacks count as writers too: they run once per tool call, alongside the other calls in the step, and their writes merge the same way. Other callbacks (such as `before_model`) finish before any tool in the step starts, so they don't count. The rule is skipped when `toolExecutionMode` is `SEQUENTIAL`.

    *Triggers:* A tool writes a declared top-level variable that another tool also writes. Writes include assignments (nested ones like `state["order"]["status"] = x` count for `order`), `update()`, `setdefault()`, `pop()` and `del`.

    *Fix:* Give each variable one writer tool. Keep the values a tool writes in its own variable, and store the record's ID with per-record state (for example `verified_order_id`) instead of resetting it from another tool. Switching to `SEQUENTIAL` also avoids the race, at the cost of latency when the model calls several slow tools in one step. To accept a known case, list the variable under `options: V105: ignore: [...]` in `cxaslint.yaml`.

    ---

    **V106 — tool-flat-variable-group**

    Every flat variable a tool writes is another top-level entry in `variableDeclarations`. A tool that writes several values (a lookup's record, an intake tool's slots) can keep them as properties of one OBJECT variable that only it writes.

    *Triggers:* A tool writes more than `max_flat_variables` (default 2) declared non-OBJECT variables.

    *Fix:* Move them into one OBJECT variable, declared with `properties` and a `default`, and write the whole object from that tool. Tune the threshold with `options: V106: max_flat_variables: N`, or exclude names with `ignore: [...]`.

=== "P — Profile-Based Build"

    Rules in the `P` category validate apps built by `cxas build` and are gated behind `CXAS_EXPERIMENTAL_PROFILES=1` (along with the `--manifests-dir`, `--profile`, and `--channel` flags on `cxas lint`). `P001` and `P004` use build profile context: profile, channel, and environment are read from `deployments/*.yaml` (or overridden with `--profile`/`--channel`), and manifests resolve in order `--manifests-dir` -> `envs/<name>/config.yaml` (or `envs/.local/<name>.yaml`) `distributions:` -> `manifests/profiles/` under the app, project root, or nearest ancestor. Without profile context those two rules are skipped cleanly.

    | ID | Name | Default | Description |
    |----|------|---------|-------------|
    | P001 | `brand-token-leak` | Error | Built app contains a sister profile's `display_name` or a token from `lint.forbidden_tokens` |
    | P002 | `agent-tool-count-cap` | Warning | Agent references more than `max_tools` tools (default 20) |
    | P003 | `unresolved-build-tags` | Error | Built app contains unresolved `@@...@@` placeholders or `{@start/end...}` conditional tags |
    | P004 | `pruned-resources-absent` | Error | Channel-disabled agents or tools are still present or referenced in the built app |
    | P005 | `pinned-ga-models` | Error | Explicit model slot uses an alias (`default`, `latest`, `auto`) or a deprecated `gemini-1.x` / `2.0` model |
    | P006 | `unreachable-agent` | Warning | Agent under `agents/` is not reachable from `app.json` `rootAgent` via `childAgents` or `transferRules` |

    ---

    **P001 — brand-token-leak**

    Prevents cross-profile text leaks in profile-based builds by scanning shipped text/config files (`.txt`, `.md`, `.json`, `.yaml`, `.yml`, `.py`, and extensionless OpenAPI schemas under archive roots and manifest-referenced paths) for sister profiles' identity values (`display_name`, `legal_entity`, `assistant_title`, `urls`, at least 4 characters and not contained in the target profile's own identity values) and any token listed in the target profile's `lint.forbidden_tokens`. When `lint.enforce_runtime_guardrail: true` is enabled on the profile, the build-synthesized `guardrails/profile_forbidden_tokens/profile_forbidden_tokens.json` file is exempt from `P001` (when `false`, it is scanned like any other file).

    *Triggers:* An identifier-bounded match (treating `_` as part of an identifier) for a sister profile's identity value or an explicit `lint.forbidden_tokens` entry.

    *Fix:* Replace hardcoded profile text in `core/` with `@@profile.*@@` tokens or move profile-specific copy into the appropriate profile manifest.

    ---

    **P002 — agent-tool-count-cap**

    Large tool lists degrade tool-selection accuracy and latency. Flags any agent whose `tools` list exceeds `max_tools`.

    *Triggers:* `len(agent["tools"]) > max_tools` (default: `20`).

    *Fix:* Split responsibilities across sub-agents or group related tools into toolsets.

    *Configurable:* Set `options.P002.max_tools` in `cxaslint.yaml`.

    ---

    **P003 — unresolved-build-tags**

    Catches unrendered build placeholders or conditional directives left behind in built output across shipped rendered files (`.txt`, `.md`, `.json`, `.yaml`, `.yml`, and extensionless OpenAPI schemas; skips `.py` files, which `cxas build` does not render). Runs on built outputs (directories containing `.cxas-build-output`, `.cxas-build-manifest.json`, or `deployments/*.yaml` profile metadata) or when explicit `--manifests-dir` / `--profile` / `--channel` flags are supplied, and skips raw `core/` source trees.

    *Triggers:* Any `@@...@@` token, unclosed `@@profile.*`/`@@env.*`/`@@routing.*`/`@@build.*` token, or `{@start/end(Channel|Profile|AgentEnabled|ToolEnabled)_...}` directive.

    *Fix:* Verify the placeholder key exists in the profile, policy, or environment manifest and rebuild with `cxas build`.

    ---

    **P004 — pruned-resources-absent**

    Verifies that agents and tools listed in `disabled_agents` / `disabled_tools` in `channel_policy.yaml` (whether bare IDs or path-prefixed like `agents/<id>` / `tools/<id>`) are completely removed from disk, `app.json`, `environment.json`, agent configs (including inline `instruction` strings), and `.txt`/`.md` instructions. CES platform system tools (`end_session`, `customize_response`) are exempt from custom-tool pruning checks.

    *Triggers:* A disabled agent or tool directory still exists, or is referenced in `app.json`, `environment.json`, an agent config, or an instruction file.

    *Fix:* Rebuild with `cxas build`, remove the stale reference from `core/`, or guard it with `{@startAgentEnabled_*}` / `{@startToolEnabled_*}`.

    ---

    **P005 — pinned-ga-models**

    Ensures explicit model fields across the three CES-applied slots (`app.json` & agent `modelSettings`, LLM guardrail `llmPolicy` / `llmPromptSecurity.customPolicy`, and enabled data-store `rewriterConfig` / `summarizationConfig`) are pinned to concrete, non-deprecated GA models (such as `gemini-2.5-flash` or `gemini-3.5-flash`).

    *Triggers:* An explicit `modelSettings.model` value is an alias (`default`, `latest`, `auto`, or contains `latest`) or matches a deprecated `gemini-1.x` or `gemini-2.0` model.

    *Fix:* Update the explicit `modelSettings.model` to a concrete GA model (for example `gemini-2.5-flash`), or remove it so `models.default.{agent,guardrail,data_store}` (for agents, `llmPolicy` guardrails, and enabled data-store subconfigs) or the CES default applies. For `app.json`, you can also override `modelSettings` via `distributions.<brand>.deployments.<channel>.model_settings`.

    ---

    **P006 — unreachable-agent**

    Walks the agent graph starting from `app.json` `rootAgent` via `childAgents` and `transferRules` to verify every agent manifest under `agents/` is reachable. Primarily catches grandchild or subtree agents left orphaned after channel pruning removes an intermediate agent.

    *Triggers:* An agent manifest under `agents/` cannot be reached from `rootAgent` through any chain of `childAgents` or `transferRules`.

    *Fix:* Reference the agent from a reachable agent's `childAgents` or `transferRules`, or add it to `disabled_agents` in `channel_policy.yaml`.
