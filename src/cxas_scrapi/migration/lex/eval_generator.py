# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Generates 4-tier CXAS evaluation suites and living TDD documentation."""

from __future__ import annotations

from typing import TYPE_CHECKING

from .consolidator import to_snake_case

if TYPE_CHECKING:
    from .models import CXASAppIR, LexBotIR, LexLocaleIR, LexSlot


class CXASEvalGenerator:
    """Synthesizes tdd.md, todo.md, and the 4-tier evals/ directory."""

    def __init__(self, bot_ir: LexBotIR, app_ir: CXASAppIR):
        self.bot_ir = bot_ir
        self.app_ir = app_ir
        self.loc: LexLocaleIR = bot_ir.primary_locale(
            app_ir.default_language_code
        )

    def generate_tdd_md(self) -> str:
        """Generates the Technical Design Document (tdd.md)."""
        agent_rows: list[str] = []
        for a_name, a_spec in self.app_ir.agents.items():
            intents_str = (
                ", ".join(f"`{i}`" for i in a_spec.source_intents)
                or "Session & Fallback Control"
            )
            tools_str = ", ".join(f"`{t}`" for t in a_spec.tools) or "None"
            agent_rows.append(
                f"| `{a_name}` | {a_spec.display_name} | `{a_spec.template_archetype}` | {intents_str} | {tools_str} |"
            )

        tool_rows: list[str] = []
        for t_name, t_spec in sorted(self.app_ir.tools.items()):
            src = (
                f"Lex Intent `{t_spec.source_intent}`"
                if t_spec.source_intent
                else "System Helper"
            )
            if t_spec.source_lambda:
                src += f" (`{t_spec.source_lambda}.py`)"
            tool_rows.append(
                f"| `{t_name}` | {t_spec.display_name} | {src} | {t_spec.description} |"
            )

        var_rows: list[str] = []
        for var in self.app_ir.variable_declarations:
            v_type = (var.get("schema") or {}).get("type", "STRING")
            var_rows.append(
                f"| `{var['name']}` | `{v_type}` | `{var.get('default', '')!r}` | {var.get('description', '')} |"
            )

        coverage_rows: list[str] = []
        for a_name, a_spec in self.app_ir.agents.items():
            if a_name == "root_agent":
                continue
            for i_name in a_spec.source_intents:
                i_snake = to_snake_case(i_name)
                t_name = f"execute_{i_snake}"
                coverage_rows.append(
                    f"| Lex Intent `{i_name}` | `{a_name}` | `evals/goldens/{a_name}_golden.yaml` | "
                    f"`evals/simulations/simulations.yaml` (`sim_{i_snake}`) | `evals/tool_tests/{t_name}.yaml` |"
                )

        agents_md = "\n".join(agent_rows)
        tools_md = "\n".join(tool_rows)
        vars_md = "\n".join(var_rows)
        coverage_md = "\n".join(coverage_rows)

        return f"""# Technical Design Document (TDD): {self.app_ir.display_name}

## 1. Overview & Migration Provenance
- **Source Platform**: Amazon Lex (Schema v{self.bot_ir.schema_version}, Locale `{self.app_ir.default_language_code}`)
- **Source Bot Name**: `{self.bot_ir.name}`
- **Target CXAS Application**: `{self.app_ir.name}` (`{self.app_ir.display_name}`)
- **Target Topology**: Multi-Agent `{self.app_ir.architecture}` (`root_agent` + {len(self.app_ir.agents) - 1} specialist sub-agents)
- **Modality & Model**: `{self.app_ir.modality}` / `{self.app_ir.model}`

## 2. Multi-Agent Architecture & Routing Table

| Agent Name (`snake_case`) | Display Name | Template Archetype | Consolidated Lex Intents | Attached Tools |
| :--- | :--- | :--- | :--- | :--- |
{agents_md}

## 3. Tools & Cloud Run Fulfillment Specification

| Tool Name (`snake_case`) | Display Name | Source Provenance | Description |
| :--- | :--- | :--- | :--- |
{tools_md}

## 4. Session Variables (`app.json` `variableDeclarations` — {len(self.app_ir.variable_declarations)} / 95 Cap)

| Variable Name | Schema Type | Default Value | Description |
| :--- | :--- | :--- | :--- |
{vars_md}

## 5. Deterministic Callbacks (`root_agent`)

| Callback Hook | File Path | Responsibility |
| :--- | :--- | :--- |
| `before_agent_callbacks_01` | `agents/root_agent/before_agent_callbacks/before_agent_callbacks_01/python_code.py` | Session bootstrap (`user_language`, `auth_status`, `mock_mode`) with mandatory early-return guard (`C009`). |
| `before_model_callbacks_01` | `agents/root_agent/before_model_callbacks/before_model_callbacks_01/python_code.py` | Turn-0 welcome greeting, 3-strike silence recovery (`no_input_counter`), and `_action_trigger` escalation chaining. |

## 6. Requirement-to-Evaluation Coverage Map

| Requirement / Lex Intent | Target Agent | Golden Eval | Simulation Eval | Tool Test |
| :--- | :--- | :--- | :--- | :--- |
{coverage_md}
"""

    def generate_todo_md(self) -> str:
        """Generates the cxas-agent-foundry todo.md checklist."""
        return f"""# CXAS Agent Foundry Checklist: {self.app_ir.display_name}

- [x] Stage 0: Parse Amazon Lex export (`{self.bot_ir.name}`) and generate pre-flight dependency graph & HTML tree preview.
- [x] Stage 1: Deduplicate session variables ({len(self.app_ir.variable_declarations)}/95) and consolidate {len(self.loc.intents)} Lex intents into {len(self.app_ir.agents) - 1} specialist sub-agents.
- [x] Stage 2: Synthesize PIF XML instructions, typed Python function tools, Cloud Run + OpenAPI 3.0 toolsets, and deterministic callbacks.
- [x] Stage 3: Wire Hub-and-Spoke multi-agent topology (`root_agent` -> specialist `childAgents`) and generate 4-tier evaluation suite.
- [ ] Run `cxas lint` verification gate (0 errors, 0 warnings).
- [ ] Review and deploy optional Cloud Run fulfillment microservice (`cloud_run/`) if live backend integration is required.
"""

    def generate_goldens(self) -> dict[str, str]:
        """Generates deterministic Golden YAML files under evals/goldens/."""
        goldens: dict[str, str] = {}

        for a_name, a_spec in sorted(self.app_ir.agents.items()):
            if a_name == "root_agent" or not a_spec.source_intents:
                continue
            first_intent_name = a_spec.source_intents[0]
            intent = self.loc.intents.get(first_intent_name)
            if not intent:
                continue

            sample_utt = "I need help with my account"
            for raw_u in intent.sample_utterances:
                if "{" not in raw_u:
                    sample_utt = raw_u
                    break
                sample_utt = raw_u.replace("{", "").replace("}", "")

            tool_name = f"execute_{to_snake_case(first_intent_name)}"
            safe_utt = sample_utt.replace('"', "'")
            yaml_content = f"""# Deterministic Golden Evaluation for {a_name} (Migrated from Lex Intent {first_intent_name})
display_name: "Golden_{a_name}_{to_snake_case(first_intent_name)}"
description: "Verifies root_agent routing to {a_name} and initial handling of {first_intent_name}."
tags:
  - "lex_migration"
  - "{a_name}"
turns:
  - user: "<event>welcome</event>"
    expectations:
      agent: "root_agent"
  - user: "{safe_utt}"
    expectations:
      agent_transfer: "{a_name}"
      agent: "{a_name}"
      tool_call_optional: "{tool_name}"
"""
            goldens[f"{a_name}_golden.yaml"] = yaml_content

        return goldens

    def generate_simulations_yaml(self) -> str:
        """Generates multi-step SimulationEvals YAML under evals/simulations/."""
        scenarios: list[str] = []
        naturalness_line = (
            "    naturalness_metric: true\n"
            if self.app_ir.modality == "audio"
            else ""
        )

        for a_name, a_spec in sorted(self.app_ir.agents.items()):
            if a_name == "root_agent":
                continue
            for i_name in a_spec.source_intents:
                intent = self.loc.intents.get(i_name)
                if not intent:
                    continue
                i_snake = to_snake_case(i_name)
                tool_name = f"execute_{i_snake}"
                slot_list = (
                    ", ".join(intent.slot_priorities)
                    if intent.slot_priorities
                    else "no required slots"
                )

                scenarios.append(
                    f'  - name: "sim_{i_snake}_happy_path"\n'
                    f'    description: "End-to-end simulation for migrated Lex intent {i_name} in {a_name}."\n'
                    f"{naturalness_line}"
                    f"    steps:\n"
                    f'      - goal: "Initiate a request for {i_name} and get routed from root_agent to {a_name}."\n'
                    f'        success_criteria: "Conversation transfers cleanly to {a_name} without routing narration."\n'
                    f'        response_guide: "Provide a clear opening utterance requesting {i_name}."\n'
                    f"        max_turns: 3\n"
                    f"        expectations:\n"
                    f'          agent_transfer: "{a_name}"\n'
                    f'      - goal: "Provide required slot values ({slot_list}) and complete {i_name}."\n'
                    f'        success_criteria: "{a_name} collects required slots, confirms if required, and invokes {tool_name}."\n'
                    f'        response_guide: "Supply realistic test values for each requested slot and confirm if prompted."\n'
                    f"        max_turns: 6\n"
                    f"        expectations:\n"
                    f'          tool_called: "{tool_name}"\n'
                )

        scenarios.append(
            '  - name: "sim_human_escalation_path"\n'
            '    description: "Verifies deterministic live-agent escalation via set_session_state and before_model_callback."\n'
            f"{naturalness_line}"
            "    steps:\n"
            '      - goal: "Request to speak directly with a human supervisor."\n'
            '        success_criteria: "Agent invokes set_session_state(action_trigger=escalate_human), triggering payload_update_tool and end_session."\n'
            '        response_guide: "Say: I need to speak to a human representative right away."\n'
            "        max_turns: 3\n"
            "        expectations:\n"
            '          tool_called: "set_session_state"\n'
        )

        return "simulations:\n" + "\n".join(scenarios)

    def generate_tool_tests(self) -> dict[str, str]:
        """Generates isolated tool test YAML files under evals/tool_tests/."""
        tool_tests: dict[str, str] = {}

        for intent_name, intent in sorted(self.loc.intents.items()):
            if intent.is_builtin_control:
                continue
            tool_name = f"execute_{to_snake_case(intent_name)}"
            valid_args: list[str] = []
            first_req_param = ""

            for s_name in intent.slot_priorities or list(intent.slots.keys()):
                slot = intent.slots.get(s_name)
                if not slot:
                    continue
                param_snake = self.app_ir.variable_mapping.get(
                    s_name, to_snake_case(s_name)
                )
                if slot.constraint == "Required" and not first_req_param:
                    first_req_param = param_snake

                sample_val = self._sample_value_for_slot(slot)
                valid_args.append(f"      {param_snake}: {sample_val}")

            if not valid_args:
                valid_args.append('      query_context: "sample query"')

            args_block = "\n".join(valid_args)
            missing_test_block = ""
            if first_req_param:
                missing_test_block = f"""
  - name: "{tool_name}_missing_{first_req_param}_error"
    description: "Verifies {tool_name} returns structured error and agent_action when required slot {first_req_param} is empty."
    tool: "{tool_name}"
    state:
      mock_mode: true
    args:
      {first_req_param}: ""
    assertions:
      - path: "$.result.status"
        equals: "error"
      - path: "$.result.agent_action"
        not_empty: true
"""

            tool_tests[
                f"{tool_name}.yaml"
            ] = f"""# Isolated deterministic tool tests for {tool_name}
tests:
  - name: "{tool_name}_valid_mock_execution"
    description: "Verifies {tool_name} succeeds in mock_mode with valid slot parameters."
    tool: "{tool_name}"
    state:
      mock_mode: true
    args:
{args_block}
    assertions:
      - path: "$.result.status"
        equals: "success"
      - path: "$.result.intent"
        equals: "{intent.name}"
{missing_test_block}"""

        return tool_tests

    def generate_callback_tests(self) -> dict[str, str]:
        """Generates unit tests for before_agent and before_model callbacks."""
        files: dict[str, str] = {}
        root_agent = self.app_ir.agents.get("root_agent")
        if not root_agent:
            return files

        for cb in root_agent.callbacks:
            cb_dir = f"{cb.hook_type}_0{cb.index}"
            files[f"{cb_dir}/python_code.py"] = cb.python_code

            if cb.hook_type == "before_agent_callbacks":
                files[
                    f"{cb_dir}/test.py"
                ] = '''"""Unit tests for before_agent_callbacks_01."""

import unittest
from types import SimpleNamespace


class TestBeforeAgentCallback(unittest.TestCase):
    def setUp(self):
        with open("python_code.py", encoding="utf-8") as f:
            self.code = f.read()
        self.ns = {"CallbackContext": object, "Content": object, "Part": object}
        exec(self.code, self.ns)
        self.fn = self.ns["before_agent_callback"]

    def test_initializes_unauthenticated_state(self):
        ctx = SimpleNamespace(state={"customer_id": "CUST-100"})
        res = self.fn(ctx)
        self.assertIsNone(res)
        self.assertEqual(ctx.state["auth_status"], "authenticated")
        self.assertEqual(ctx.state["user_language"], "en-US")
        self.assertTrue(ctx.state["mock_mode"])

    def test_early_return_guard_preserves_existing_state(self):
        ctx = SimpleNamespace(state={"auth_status": "authenticated", "user_language": "es-US"})
        res = self.fn(ctx)
        self.assertIsNone(res)
        self.assertEqual(ctx.state["user_language"], "es-US")


if __name__ == "__main__":
    unittest.main()
'''
            elif cb.hook_type == "before_model_callbacks":
                files[
                    f"{cb_dir}/test.py"
                ] = '''"""Unit tests for before_model_callbacks_01."""

import unittest
from types import SimpleNamespace


class _FakePart:
    def __init__(self, text=""):
        self.text = text

    @classmethod
    def from_text(cls, text=""):
        return cls(text=text)


class _FakeContent:
    def __init__(self, role="model", parts=None):
        self.role = role
        self.parts = parts or []


class _FakeLlmResponse:
    def __init__(self, contents=None):
        self.contents = contents or []


class TestBeforeModelCallback(unittest.TestCase):
    def setUp(self):
        with open("python_code.py", encoding="utf-8") as f:
            self.code = f.read()
        self.calls = []
        fake_tools = SimpleNamespace(
            payload_update_tool=lambda **kw: self.calls.append(("payload_update_tool", kw)),
            end_session=lambda: self.calls.append(("end_session", {})),
        )
        self.ns = {
            "CallbackContext": object,
            "LlmRequest": object,
            "LlmResponse": _FakeLlmResponse,
            "Content": _FakeContent,
            "Part": _FakePart,
            "tools": fake_tools,
        }
        exec(self.code, self.ns)
        self.fn = self.ns["before_model_callback"]

    def test_welcome_greeting(self):
        ctx = SimpleNamespace(state={})
        req = SimpleNamespace(contents=[_FakeContent(role="user", parts=[_FakePart("<event>welcome</event>")])])
        resp = self.fn(ctx, req)
        self.assertIsNotNone(resp)

    def test_action_trigger_escalation(self):
        ctx = SimpleNamespace(state={"_action_trigger": "escalate_human", "escalation_reason": "vip_transfer"})
        req = SimpleNamespace(contents=[])
        resp = self.fn(ctx, req)
        self.assertIsNotNone(resp)
        self.assertEqual(ctx.state["_action_trigger"], "")
        self.assertEqual(len(self.calls), 2)


if __name__ == "__main__":
    unittest.main()
'''
        return files

    def _sample_value_for_slot(self, slot: LexSlot) -> str:
        st_name = (slot.slot_type_name or "").upper()
        slot_type = self.loc.slot_types.get(slot.slot_type_name)
        if any(k in st_name for k in ("NUMBER", "DECIMAL", "CURRENCY")):
            return "125.0"
        if "BOOLEAN" in st_name:
            return "true"
        if slot_type and slot_type.values:
            return f'"{slot_type.values[0].sample_value}"'
        if slot_type and slot_type.regex_pattern:
            pat = slot_type.regex_pattern
            if "ACCT-" in pat.upper():
                return '"ACCT-123456"'
            if "ORD-" in pat.upper():
                return '"ORD-987654"'
            return '"12345678"'
        return '"sample_value"'
