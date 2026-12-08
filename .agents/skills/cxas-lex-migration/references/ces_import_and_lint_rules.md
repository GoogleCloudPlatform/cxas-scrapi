# CES `ImportApp` & `cxas lint` Compliance Reference for Amazon Lex Migrations

This reference documents the schema, instruction, tool, callback, and voice invariants enforced by both `cxas lint` and the live Google Cloud CES `ImportApp` (`cxas push`) API.

______________________________________________________________________

## 1. Application & Agent Schema Rules (`A001–A005`, `V001–V005`, `V100–V104`)

1. **`app.json` Required Fields (`A001`, `A002`)**:
   - Must declare `"name"` (`snake_case`), `"displayName"`, `"rootAgent": "root_agent"`, and `"globalInstruction": "global_instruction.txt"`.
   - Omit empty `"clientCertificateSettings": {}` — including an empty object triggers `V001: Missing required fields for ClientCertificateSettings: ['tls_certificate', 'private_key']`.
1. **App-Level `modelSettings` for Composite Voice Models (`ImportApp` Field Violation)**:
   - `gemini-composite-v2` and `gemini-composite-v1` can **only** be set in `app.json`'s top-level `"modelSettings"`. Setting `"modelSettings": {"model": "gemini-composite-v2"}` inside child `agents/<agent>/<agent>.json` files fails `cxas push` with `400 [Field Violation] Field 'model_settings.model': The model gemini-composite-v2 can only be set at the app level`.
1. **Agent `displayName` & Reference Resolution (`A003`, `A004`, `S004`, `S007`)**:
   - In every `agents/<agent_name>/<agent_name>.json`, `"name"` and `"displayName"` must **both** equal the exact `snake_case` directory name (`"name": "root_agent", "displayName": "root_agent"`). CES `ImportApp` resolves `"rootAgent"`, `"childAgents"`, and `{@AGENT: <agent_name>}` against `"displayName"`; using a human-spaced `displayName` causes `400 Reference 'root_agent' of type 'ces.googleapis.com/Agent' not found`.
   - Each specialist sub-agent can have at most **1 parent** (`S007`).
1. **Session Variables & Predefined `current_date` (`V001`, `V100–V104`)**:
   - Each entry in `app.json` `"variableDeclarations"` supports **only** `"name"`, `"description"`, and `"schema"` (`{"type": "...", "description": "...", "required": []}`). Do **not** include a `"default"` key inside `variableDeclarations` (causes protobuf parse failure in `V001`).
   - Do **not** declare `"current_date"` in `variableDeclarations` — `current_date` is a platform-predefined variable automatically injected at runtime (`400 [Field Violation]: 'current_date' is a platform-predefined variable`).
   - Keep total declared variables strictly `<= 95`.

______________________________________________________________________

## 2. Instruction XML & Voice Rules (`I001–I016`, `CV201–CV216`)

1. **`global_instruction.txt` Structure (`I001`, `I014`, `CV216`)**:
   - Must include `<role>`, `<persona>`, `<constraints>`, and `<taskflow>` tags (`I001`), reference `{current_date}` (`I014`), and include `Affective_Delivery_and_Voice_Guidelines` when targeting `gemini-composite-v2` (`CV216`).
1. **Prohibited Tags (`I015`)**:
   - Never emit CamelCase tags (`<Agent>`, `<Role>`, `<Persona>`, `<Context>`) or internal reasoning/state tags (`<state>`, `<transition>`, `<state_update>`, `<context>`, `<reasoning>`, `<thought>`, `<internal>`, `<call_tool>`, `<variable_update>`).
1. **No Prose State Machines or Negative Triggers (`I004`, `I016`)**:
   - Never write negative conditions (`NOT`, `!=`) inside `<trigger>` (`I004`).
   - Never write prose retry counters (`{retry_count} == 2`) or `GOTO`/`STOP.` directives (`I016`). Use `"On the FIRST... On the SECOND..."` phrasing in instructions and manage `no_input_counter` in `before_model_callback`.
1. **Amazon Polly SSML to Composite v2 Conversion (`CV210–CV215`)**:
   - Convert `<break time="300ms"/>` to `<short pause>` (or `<long pause>` for `>=800ms`).
   - Convert `<prosody rate="slow">...</prosody>` to `<prosody rate="75%">...<prosody rate="100%">` (reset rate to `100%` instead of using a closing `</prosody>` tag per `CV213`).
   - Use canonical evaluated English angle-bracket tags (`<warm>`, `<empathetic>`, `<calm>`, `<short pause>`, `<long pause>`) per `CV211`.

______________________________________________________________________

## 3. Tool, Toolset & Callback Rules (`T001–T008`, `V004`, `C001–C009`)

1. **Python Function Tools (`T001–T008`, `S002`, `S006`, `A005`, `I013`)**:
   - In `tools/<tool_name>/<tool_name>.json`, `"name"`, `"displayName"`, and `"pythonFunction.name"` must all equal `<tool_name>` in `snake_case` (`T007`, `T008`).
   - Every tool function must use explicit typed parameters with non-`None` defaults (`param: str = ""`), include a docstring, and include at least one error return dict with `"agent_action"` (`T001`).
   - `root_agent.json` `"tools"` must include `"end_session"` (`A005`, `I013`).
1. **Cloud Run OpenAPI 3.0 Toolsets (`V004`)**:
   - In `toolsets/<name>/<name>.json`, `openApiToolset` must include `"apiAuthentication"` (e.g., `{"serviceAgentIdTokenAuthConfig": {}}`).
1. **Agent Callbacks (`C001–C009`, `S005`)**:
   - `before_agent_callback` must begin with an early-return guard (`if state.get("auth_status") and state.get("auth_status") != "unauthenticated": return None`) (`C009`) and only reference variables declared in `app.json` `variableDeclarations` (`V100`).
