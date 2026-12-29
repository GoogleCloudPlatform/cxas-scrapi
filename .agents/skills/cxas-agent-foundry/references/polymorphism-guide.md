# Greenfield Polymorphism & Consolidation Guide

> **Conditional load:** Read this guide **only** when a greenfield request or requirements source covers 2+ brands/tenants, modalities, or channels, or when an approved TDD selects **Option 1 (`1 Runtime Polymorphic App`)**. Single-brand, single-channel builds do not need this file.

## Contents

- [Scope and Non-Goals](#scope-and-non-goals)
- [Supported Polymorphism Axes](#supported-polymorphism-axes)
- [3-Way Architecture Decision Matrix](#3-way-architecture-decision-matrix)
- [Hard-Blocker Checklist](#hard-blocker-checklist)
- [Runtime Polymorphic Scaffolding Contract (Option 1 Only)](#runtime-polymorphic-scaffolding-contract-option-1-only)

---

## Scope and Non-Goals

This guide defines two greenfield controls inside the PRD -> TDD -> Scaffold workflow:

1. **A 3-way reuse vs. isolation decision gate** during discovery and TDD authoring (before any scaffolding begins).
2. **A lightweight Runtime Polymorphic Scaffolding Contract** applied **only** when **Option 1 (`1 Runtime Polymorphic App`)** is approved in `tdd.md`.

**Non-goals:**
- **Brownfield Voice + Chat export merging:** This guide targets greenfield design from requirements, not merging two pre-existing exported apps.
- **Single-agent topic progressive disclosure:** When a single-brand, single-channel agent needs dynamic per-topic instruction loading to manage context size, use the `cxas-self-steering-agent` skill instead.
- **Compile-time packaging automation:** Option 2 is documented below as a repository layout pattern (shared `core/` + per-target overlays) compatible with current `main`, without assuming any separate compile-time CLI subcommand or flag.

---

## Supported Polymorphism Axes

Use double-brace static template blocks (`{{% if ... %}}`) and built-in modality/channel block tags for instruction branching so diverging text resolves at template-render time with `0`-byte `<state_update>` conversation-history bloat (unlike single-brace `{var}` references, which track state updates in history).

| Axis | Variable / Source | Template Syntax | Notes & Invalid Forms |
|------|-------------------|-----------------|-----------------------|
| **Modality** | `_session.modality` (`VOICE` / `TEXT`) | `{@startModality_Voice}...{@endModality_Voice}`<br>`{@startModality_Text}...{@endModality_Text}` | Translates to `{{% if _session.modality == 'VOICE' %}}` / `'TEXT'`. **Invalid:** `{@startModality_Audio}`. |
| **Channel** | `_session.channel` | `{@startChannel_<Channel>}...{@endChannel_<Channel>}` | Translates to `{{% if _session.channel == '<ENUM>' %}}`. Valid names: `API` (`API`), `WEB_UI` / alias `WebWidget` (`WEB_UI`), `GoogleTelephonyPlatform` (`GOOGLE_TELEPHONY_PLATFORM`), `GoogleCCaaSVoice` (`CONTACT_CENTER_AS_A_SERVICE`), `GoogleCCaaSChat` (`CONTACT_CENTER_AS_A_SERVICE_CHAT`), `Twilio` (`TWILIO`), `Five9` (`FIVE9`), `AudioCodes` (`CONTACT_CENTER_INTEGRATION`), `Whatsapp` / `WhatsApp` (`WHATSAPP`), `Instagram` (`INSTAGRAM`), `RCS` (`RCS`). **Invalid:** `{@startChannel_Telephony}`. |
| **Brand / Tenant / LOB** | Custom `snake_case` variable (e.g., `brand`, companion `brand_name`) | `{{% if brand == 'brand_a' %}}` / `{{% elif brand == 'brand_b' %}}` / `{{% else %}}` / `{{% endif %}}` and `{{ brand_name }}` | Format `{{% if ... %}}` blocks across multiple lines. Use `{{ brand_name | default("...", true) }}` whenever a variable could be missing, `null`, or empty. Produces `0`-byte `<state_update>` history bloat vs. single-brace `{var}`. |
| **Segment / Region / Locale / Auth / Time** | Custom `snake_case` session variables (e.g., `tier`, `region`, `locale`, `is_authenticated`) | `{{% if ... %}}` and `in_time_window(start_sec, end_sec)` | `in_time_window(start_sec, end_sec)` takes 2 integer Unix epoch-second bounds forming the half-open interval `[start, end)`. Either bound — but **not** both — may be `null`. Non-integer strings (e.g., `"09:00"`) or `start >= end` silently return `false`. |

---

## 3-Way Architecture Decision Matrix

Estimate **shared core `%`** across journeys, tools, and policies (using an explicit overlap table in `tdd.md`), then evaluate the [Hard-Blocker Checklist](#hard-blocker-checklist). Every combination of shared-core `%` and hard blockers maps deterministically to one outcome:

| Shared Core (journeys, tools, policies) | Hard Blockers | Recommended Architecture | Topology & Criteria |
|-----------------------------------------|---------------|--------------------------|---------------------|
| **`>= 60%`** | **0** | **Option 1: `1 Runtime Polymorphic App`** | **1 repo -> 1 live CES app.** Requires zero hard isolation blockers, `<= 95` total declared top-level variables (`A015`), and `<= 2–3` polymorphism axes. |
| **`40% to < 60%` (`[40%, 60%)`)** | **0** | **Borderline (Option 1 vs. Option 2)** | **Requires user confirmation.** Surface the trade-off (single-app operational simplicity vs. overlay isolation and lower prompt branching) in `Open questions:` before scaffolding. |
| **`>= 40%`** | **1+** *(core shareable)* | **Option 2: `1 Shared Core -> N Compiled Apps`** | **1 shared `core/` repo -> N separate live CES apps** via compile-time build/overlays. Use when blockers are present (separate release schedules, tenant/data/IAM boundaries, incompatible models where per-app overlay `modelSettings` suffice, `> 95` combined variables, or `> 3` axes) yet `core/` remains shareable. |
| **`>= 40%`** | **1+** *(core not shareable)* | **Option 3: `N Separate Apps`** | **Separate repos -> separate live CES apps.** Use when incompatible models or compliance regimes prevent sharing a common `core/`. |
| **`< 40%`** | **0 or 1+** | **Option 3: `N Separate Apps`** | **Separate repos -> separate live CES apps.** Use when backends, journeys, or policies diverge heavily, or when incompatible models/compliance regimes apply. |

### Option 2 Pattern: Shared `core/` Repo -> N Compiled Apps

When Option 2 is selected, keep shared logic in a single repository using a compile-time overlay structure rather than runtime branching in one live app:

- `core/` — shared sub-agents, neutral instruction templates, shared Python tools, and common callbacks.
- `overlays/<target>/` — per-brand or per-channel overrides (for example, separate `app.json` `modelSettings`, backend credentials/toolsets, tenant-specific variables, and target-only policies or tools).
- Assembly step — materialize one standalone CXAS app directory per target in CI or a local script (using standard file merging/templating) and lint/deploy each resulting app independently.

**Scaffolding guard for Options 2 and 3:** When an approved TDD selects Option 2 or Option 3, `agents/scaffolder.md` must scaffold **only** the explicitly requested single-target app (or record the multi-app split in `unresolved`). Never silently collapse multiple brands or isolated tenants into one unapproved live app.

---

## Hard-Blocker Checklist

Answer every item in the TDD's **Consolidation & Polymorphism Assessment**. **Any `"Yes"` rules out Option 1 (`1 Runtime Polymorphic App`).**

| # | Hard Isolation / Complexity Blocker | If `"Yes"`, Route To |
|---|-------------------------------------|----------------------|
| 1 | **Strict tenant / PII / PCI or IAM isolation** (data, logs, or access controls cannot share one live CES app) | Option 2 (if `>= 40%` shared core and compliance allows shared `core/`) or Option 3 |
| 2 | **Separate backend auth / credentials** (distinct service accounts, secrets, or tenant-scoped API endpoints that must not coexist in one app) | Option 2 (if `>= 40%` shared core) or Option 3 |
| 3 | **Independent release cadences / SLAs / owners** (teams must deploy, roll back, or version targets independently) | Option 2 (if `>= 40%` shared core) or Option 3 |
| 4 | **Incompatible models or voice/language requirements** (targets require different `modelSettings.model`, e.g., composite vs. native audio-to-audio, or conflicting voice/language stacks) | **Option 2** if `>= 40%` shared core and per-app overlay `modelSettings` suffice; **Option 3** if model or compliance differences prevent sharing `core/` |
| 5 | **Combined `variableDeclarations > 95`** (exceeds the 95-variable safety ceiling in lint rule `A015`; platform ceiling is ~100 and total serialized state must stay `< 256 KB`) | Option 2 (if `>= 40%` shared core) or Option 3 |
| 6 | **Excessive nesting (`> 3` polymorphism axes)** (combinatorial branching degrades instruction clarity and eval maintainability) | Option 2 (if `>= 40%` shared core) or Option 3 |

---

## Runtime Polymorphic Scaffolding Contract (Option 1 Only)

Apply all rules below **only** when `tdd.md` explicitly approves **Option 1 (`1 Runtime Polymorphic App`)**.

### 1. Instruction Structure & Template Syntax

- **Keep top-level lowercase XML tags static:** `<role>`, `<persona>`, `<constraints>`, and `<taskflow>` must sit outside conditional blocks. Wrap **only** diverging clauses, steps, or constraints inside `{@startModality_*}`, `{@startChannel_*}`, or `{{% if ... %}}` blocks.
- **Use neutral verbs in shared prose:** Outside modality blocks, prefer modality-neutral phrasing (`provide`, `share`, `confirm`, `ask for`) rather than voice-only (`read aloud`, `say on the phone`) or text-only (`click`, `tap`, `type into the box`) verbs.
- **Format `{{% if ... %}}` as multi-line blocks:** Put `{{% if ... %}}`, `{{% elif ... %}}`, `{{% else %}}`, and `{{% endif %}}` on their own lines. Repeated single-line `if ... else` expressions can trigger lint warning `I003`.
- **Gate scoped tool references:** Place `{@TOOL: <tool_name>}` only inside the **owning agent's** `instruction.txt` (never in `global_instruction.txt`) and inside the matching modality or brand block (`voice_only` in `VOICE`, `text_only` in `TEXT`, `brand:<x>` in `{{% if brand == '<x>' %}}`).

### 2. Variables & Reserved Platform Builtins

- **Never declare reserved platform variables** in `app.json` `variableDeclarations`:
  - `_session`
  - `current_date`
  - `session_metadata`
- **Stay within the variable ceiling:** Keep total top-level `variableDeclarations <= 95` (`A015`; total serialized state `< 256 KB`). Every declared variable must have a description and supported `schema.type` (`STRING`, `BOOLEAN`, `INTEGER`, `NUMBER`, `OBJECT`, `ARRAY`).
- **Reference `{{current_date}}` with no inner spaces** (lint rule `I014` matches `{current_date}` or `{{current_date}}`, not `{{ current_date }}`).
- **Declare all custom branching, companion, and guard variables:** Declare `brand`, any derived companion variables (e.g., `brand_name`), and the initialization-guard flag (e.g., `_brand_initialized`) in `app.json` `variableDeclarations` (`V100`).
- **Assign typed non-`None` values:** Never assign `state[key] = None` (`C011` / `V101`); use type-matching values such as `""` or `"true"`.
- **Use `callback_context.state`:** Prefer `state = callback_context.state` in callbacks so variable-reference lint rules inspect every read and write.
- **Document override rules in the TDD:** Distinguish caller-passable input-with-fallback variables (such as `brand`, which callers and evals may pass in session variables) from purely callback-derived variables (such as `brand_name` and `_brand_initialized`, which should be marked `"NEVER override in evals"`).

### 3. Supported Jinja Filters & Built-in Functions

- **Supported pipe filters (strictly these three, positional arguments only):**
  - `length` — e.g., `{{ items | length }}`
  - `upper` — e.g., `{{ brand | upper }}`
  - `default` — positional args only (never keyword args such as `boolean=true`):
    - `{{ var | default("fallback") }}` — substitutes when missing or `null`
    - `{{ var | default("fallback", true) }}` — substitutes when missing, `null`, or falsy/empty (`""`, `0`, `false`, `[]`)
  - **Null/missing warning:** Bare `{{ var }}` leaves literal braces in the rendered prompt when a variable is missing or `null` unless `| default("...", true)` is attached.
- **Supported built-in functions:** `length(...)`, `default(...)`, and `in_time_window(start_sec, end_sec)` (2 integer Unix epoch-second bounds, half-open `[start, end)`, either bound—but not both—may be `null`; non-integer strings like `"09:00"` or `start >= end` silently return `false`).
- **Unsupported syntax to avoid (`I020`):**
  - `not in` — rewrite as `not (item in collection)`
  - Bracket string-key subscripts `dict['key']` — use dot notation `obj.field`
  - Jinja comments `{# ... #}` — omit comments from instruction templates

### 4. Callback Lifecycle & Variable Derivation (`before_agent_callback`)

CES executes each turn in this order:

`before_agent_callback` -> **instruction template rendering** -> `before_model_callback` -> **LLM invocation** -> `after_model_callback`

- **Derive custom `brand` / segment variables in `before_agent_callback`**, **not** `before_model_callback`, so instruction templates render with the resolved values on Turn 1 (avoiding a 1-turn template-render lag).
- **Guard with a dedicated initialization flag** (e.g., `_brand_initialized`), **not** `if state.get("brand"): return None`, so companion variables like `brand_name` are still set when a caller supplies `brand` in session input.
- **Precedence:** Honor pre-populated session input (`state.get("brand")`) -> fall back to `session_metadata` (`meta.get("brand")`) -> validate against known values -> fall back to a safe default.
- **Attachment:** Attach to the root agent, **plus** any sub-agent that can be invoked directly via `SessionConfig.entryAgent`.
- **Imports (`C019`):** Explicitly write `from typing import Optional`. Do **not** import auto-provided sandbox globals (`CallbackContext`, `Content`, `LlmRequest`, `LlmResponse`, `Part`).

```python
from typing import Optional

VALID_BRANDS = {
    "home": "Home Store",
    "outlet": "Outlet Store",
}


def before_agent_callback(callback_context: CallbackContext) -> Optional[Content]:
  """Derives brand and companion display name once per session."""
  state = callback_context.state
  if state.get("_brand_initialized") == "true":
    return None

  raw_brand = str(state.get("brand") or "").strip().lower()
  if not raw_brand:
    meta = state.get("session_metadata")
    if isinstance(meta, dict):
      raw_brand = str(meta.get("brand") or "").strip().lower()

  brand = raw_brand if raw_brand in VALID_BRANDS else "home"
  state["brand"] = brand
  state["brand_name"] = VALID_BRANDS[brand]
  state["_brand_initialized"] = "true"
  return None
```

*(Declare `brand`, `brand_name`, and `_brand_initialized` as `STRING` in `app.json` `variableDeclarations` per `V100` and assign non-`None` strings per `C011`/`V101`.)*

### 5. Consolidated Tool Masking (`before_model_callback`)

Root's `before_model_callback` does **not** run during sub-agent turns. For **each agent** that holds any scoped (`voice_only`, `text_only`, or `brand:<x>`) tool, attach **one consolidated `before_model_callback`** that masks both modality-only and brand-only tools via `llm_request.config.hide_tool(...)` (do not split masking across multiple callbacks on the same agent):

- **Guard missing config:** Check `if llm_request.config is None: return None` (via `config = getattr(llm_request, "config", None)`).
- **Use the short tool name only:** Pass the tool's **short function/display name** (e.g., `"render_summary_card"`) or `{toolset}_{operationId}` for OpenAPI toolsets — **never** a full resource path (`projects/.../tools/...`), which silently no-ops.
- **Per-model-call scope:** `hide_tool()` applies only to the current model call and is **not** persisted across turns, so evaluate it on every `before_model_callback` invocation.
- **Fail-closed, independent predicates:** Do **not** early-return when `modality` is empty or unexpected. Evaluate `modality != "VOICE"`, `modality != "TEXT"`, and `brand != "<target>"` independently so unexpected/missing state hides scoped tools rather than exposing them (matching `{@startModality_*}` template evaluation).
- **Deduplicate against `config.excluded_tools`:** Skip tool names already present in `config.excluded_tools`.
- **Imports (`C019`):** Explicitly include `from typing import Optional`; do **not** import auto-provided sandbox globals.

```python
from typing import Optional

VOICE_ONLY_TOOLS = ("collect_dtmf_input",)
TEXT_ONLY_TOOLS = ("render_summary_card",)
BRAND_B_ONLY_TOOLS = ("check_brand_b_policy",)


def before_model_callback(
    callback_context: CallbackContext,
    llm_request: LlmRequest,
) -> Optional[LlmResponse]:
  """Masks modality-only and brand-only tools for the current model call."""
  config = getattr(llm_request, "config", None)
  if config is None:
    return None

  state = callback_context.state
  session = state.get("_session", {})
  modality = str(session.get("modality") or "").upper() if isinstance(session, dict) else ""
  brand = str(state.get("brand") or "").strip().lower()

  to_hide = []
  if modality != "VOICE":
    to_hide.extend(VOICE_ONLY_TOOLS)
  if modality != "TEXT":
    to_hide.extend(TEXT_ONLY_TOOLS)
  if brand != "brand_b":
    to_hide.extend(BRAND_B_ONLY_TOOLS)

  excluded = set(getattr(config, "excluded_tools", None) or ())
  for tool_name in to_hide:
    if tool_name not in excluded:
      llm_request.config.hide_tool(tool_name)
      excluded.add(tool_name)
  return None
```

*(Keep `hide_tool()` strictly for scoping tools in polymorphic apps — never use it to prevent empty-arg tool calls; see `references/gecx-design-guide.md`.)*

### 6. Mixed-Modality Output Inspection (`after_model_callback`)

In any `after_model_callback` inspecting outputs across voice and text sessions:

- Use `part.text_or_transcript()` rather than `part.text` (in audio sessions, model text may arrive as an audio transcript rather than `part.text`).
- Explicitly `return` the modified `llm_response` or a newly built `LlmResponse.from_parts(...)` whenever mutating or constructing a response (`C012`). Return `None` only when leaving the response unchanged.

```python
from typing import Optional


def after_model_callback(
    callback_context: CallbackContext,
    llm_response: LlmResponse,
) -> Optional[LlmResponse]:
  """Inspects mixed voice/text output safely via text_or_transcript()."""
  content = getattr(llm_response, "content", None)
  if content is None or not content.parts:
    return None

  has_spoken_text = any(
      (part.text_or_transcript() or "").strip() for part in content.parts
  )
  if not has_spoken_text and any(
      part.has_function_call("end_session") for part in content.parts
  ):
    updated_parts = [Part.from_text(text="Thank you. Goodbye.")] + list(content.parts)
    return LlmResponse.from_parts(parts=updated_parts)
  return None
```

### 7. Voice vs. Text Formatting, TTS Tags & Widget Isolation

- **Voice/TTS tags strictly inside `VOICE` blocks:** Place inline delivery tags (`<prosody rate="...">`, `<warm>`, etc.) exclusively inside `{@startModality_Voice}...{@endModality_Voice}`.
  - On `gemini-composite-v2`, use **opening-only** English angle brackets (`<warm>`, `<prosody rate="64%">`; reset pace on a subsequent sentence with `<prosody rate="100%">`). Never emit closing tags like `</prosody>`, unsupported tags like `<slow>`, or square-bracket tags like `[warm]` (`I017`).
  - On native audio-to-audio live models (such as `gemini-3.1-flash-live`), inline TTS delivery tags are **prohibited** (`I019`).
- **Markdown and widgets strictly inside `TEXT` blocks:** Keep markdown bullets, formatting, raw URLs, and rich UI widgets/cards exclusively inside `{@startModality_Text}...{@endModality_Text}`.
- **Explicit voice prohibition for text-only widgets:** Whenever an agent or app defines text-only widgets/cards, add an explicit rule inside the `VOICE` block prohibiting rendering, calling, or referencing those widgets/cards (and markdown/raw URLs) in voice responses.

Example (static top-level XML, diverging clauses only):

```xml
<role>
  You are a customer support specialist for {{ brand_name | default("Home Store", true) }}.
  Today's date is {{current_date}}.
</role>

<constraints>
  - Confirm order details clearly before submitting any account change.
{{% if brand == 'outlet' %}}
  - Apply the 14-day return window and verify clearance eligibility via {@TOOL: check_clearance_policy} before approving a return.
{{% elif brand == 'home' %}}
  - Apply the 30-day return window for standard purchases.
{{% else %}}
  - Apply the 30-day return window for standard purchases.
{{% endif %}}
{@startModality_Voice}
  - Keep responses concise and natural for spoken delivery. Use opening-only delivery tags such as <warm> or <prosody rate="64%"> (reset with <prosody rate="100%">) on gemini-composite-v2.
  - Do NOT use markdown bullets or raw URLs, and do NOT invoke, mention, or attempt to display visual cards or text-only widgets in voice sessions.
  - When collecting numeric entries via keypad, call {@TOOL: collect_dtmf_input}.
{@endModality_Voice}
{@startModality_Text}
  - Use concise markdown bullets for multi-item summaries and display visual summaries with {@TOOL: render_summary_card}.
{@endModality_Text}
</constraints>
```

### 8. Deployment, Evaluation & Policy-Drift Expectations

- **Deployments:** Create **one deployment per channel/modality** (for example, one telephony/voice deployment and one web-chat/text deployment pointing at the single live CES app) so channel metadata and audio configs resolve cleanly.
- **Evaluation coverage:** Cover **every `(brand x modality)` combination** in the TDD Coverage Map and eval suite (e.g., `brand_a x VOICE`, `brand_a x TEXT`, `brand_b x VOICE`, `brand_b x TEXT`), verifying brand-specific policies, modality formatting isolation, and absence of cross-brand/cross-modality tool calls. Include a fallback check where optional caller-supplied `brand` is omitted.
- **Policy-drift flagging:** When requirements contain differing rules across brands or channels (e.g., different return windows, fee thresholds, or escalation paths), flag the difference in the TDD's `Open questions:` for explicit user confirmation — never silently guess whether drift is intentional or accidental.

### 9. `gecx-config.json` Compatibility (Phase 1)

Even when building an omnichannel (`voice + text`) Option 1 app, **keep `gecx-config.json`'s `modality` (and `default_channel`) set to `"audio"` or `"text"`** (do **not** set `"omnichannel"`). Current foundry scripts enforce single-modality values:

- `scripts/setup-project.py` and `scripts/configure.py` enforce `--modality choices=["audio", "text"]`.
- `scripts/run-evals.py` and `scripts/scrapi-eval-runner.py` enforce `args.channel == modality` (and `scrapi-eval-runner.py` / `scripts/scrapi-sim-runner.py` enforce `--channel choices=["text", "audio"]`).

Script-level unblock for `"omnichannel"` in `gecx-config.json` is deferred to Phase 2.
