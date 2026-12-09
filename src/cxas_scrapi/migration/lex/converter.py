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

"""Stages 2 & 3: PIF XML instruction, callback, and topology compiler."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

from .consolidator import LexConsolidator, to_snake_case
from .lambda_translator import LambdaToCXASTranslator
from .models import CXASAppIR, CXASCallbackSpec, CXASSubAgentSpec
from .ssml_and_voice import (
    format_prompt_spec_for_cxas,
    normalize_lex_placeholders,
)

if TYPE_CHECKING:
    from .consolidator import Stage1Result
    from .models import (
        CXASToolSpec,
        LexBotIR,
        LexDialogAction,
        LexIntent,
        LexLocaleIR,
    )


class LexToCXASConverter:
    """Compiles LexBotIR + Stage1Result into a cxas lint-clean CXASAppIR."""

    def __init__(
        self,
        bot_ir: LexBotIR,
        target_name: str | None = None,
        modality: str = "audio",
        model: str = "gemini-composite-v2",
        architecture: str = "hub-and-spoke",
        lambda_target: str = "both",
        cloud_run_base_url: str = "https://lex-fulfillment-service-uc.a.run.app",
        grouping_json_path: str | None = None,
    ):
        self.bot_ir = bot_ir
        self.raw_target_name = target_name or bot_ir.name or "LexMigratedAgent"
        self.app_snake_name = to_snake_case(self.raw_target_name)
        self.modality = modality
        self.model = model
        self.architecture = architecture
        self.lambda_target = lambda_target
        self.cloud_run_base_url = cloud_run_base_url
        self.grouping_json_path = grouping_json_path

    def convert(self) -> CXASAppIR:
        """Runs Stage 1 consolidation and compiles agents, tools, and hooks."""
        loc = self.bot_ir.primary_locale()
        consolidator = LexConsolidator(self.bot_ir)
        stage1 = consolidator.run_stage_1(
            loc.locale_id, self.grouping_json_path
        )

        translator = LambdaToCXASTranslator(
            bot_ir=self.bot_ir,
            variable_mapping=stage1.variable_mapping,
            lambda_target=self.lambda_target,
            cloud_run_base_url=self.cloud_run_base_url,
        )

        all_tools: dict[str, CXASToolSpec] = translator.generate_system_tools()
        intent_to_tool: dict[str, str] = {}

        for intent_name, intent in sorted(loc.intents.items()):
            if intent.is_builtin_control:
                continue
            tool_spec = translator.generate_intent_tool(intent, loc)
            all_tools[tool_spec.name] = tool_spec
            intent_to_tool[intent_name] = tool_spec.name

        toolsets = {}
        cr_toolset = translator.generate_cloud_run_and_toolset(
            self.app_snake_name, loc
        )
        if cr_toolset:
            toolsets[cr_toolset.name] = cr_toolset

        global_instruction = self._build_global_instruction(loc, stage1)

        agents: dict[str, CXASSubAgentSpec] = {}
        child_agent_names = sorted(stage1.grouping_manifest.keys())

        intent_owner_map: dict[str, str] = {}
        for g_name, i_list in stage1.grouping_manifest.items():
            for i_name in i_list:
                intent_owner_map[i_name] = g_name

        for agent_name in child_agent_names:
            intent_names = stage1.grouping_manifest[agent_name]
            meta = stage1.agent_metadata.get(agent_name, {})
            spec = self._build_specialist_agent(
                agent_name=agent_name,
                display_name=meta.get(
                    "display_name", agent_name.replace("_", " ").title()
                ),
                description=meta.get(
                    "description", f"Specialist agent for {agent_name}."
                ),
                archetype=meta.get("archetype", agent_name),
                intent_names=intent_names,
                loc=loc,
                stage1=stage1,
                intent_to_tool=intent_to_tool,
                intent_owner_map=intent_owner_map,
                cr_toolset_name=cr_toolset.name if cr_toolset else None,
            )
            agents[agent_name] = spec

        root_spec = self._build_root_agent(
            child_agent_names=child_agent_names,
            agents=agents,
            loc=loc,
            stage1=stage1,
        )
        agents = {"root_agent": root_spec, **agents}

        supported_langs = sorted(self.bot_ir.locales.keys()) or [loc.locale_id]
        migration_notes = list(stage1.dedup_notes)
        migration_notes.append(
            f"Consolidated {len(loc.intents)} Lex intents into "
            f"{len(child_agent_names)} specialist sub-agents under root_agent."
        )
        if cr_toolset:
            migration_notes.append(
                f"Generated Google Cloud Run microservice "
                f"({cr_toolset.cloud_run_service_dir}) and OpenAPI 3.0 "
                f"toolset ({cr_toolset.name})."
            )

        return CXASAppIR(
            name=self.app_snake_name,
            display_name=self.raw_target_name,
            description=(
                self.bot_ir.description
                or f"Migrated from Amazon Lex bot {self.bot_ir.name}."
            ),
            default_language_code=loc.locale_id,
            supported_language_codes=supported_langs,
            modality=self.modality,
            model=self.model,
            architecture=self.architecture,
            global_instruction=global_instruction,
            variable_declarations=stage1.variable_declarations,
            agents=agents,
            tools=all_tools,
            toolsets=toolsets,
            grouping_manifest=stage1.grouping_manifest,
            migration_notes=migration_notes,
            variable_mapping=stage1.variable_mapping,
        )

    def _build_global_instruction(
        self, loc: LexLocaleIR, stage1: Stage1Result
    ) -> str:
        """Synthesizes global_instruction.txt with I001, I014, and CV216."""
        pii_vars: list[str] = []
        for intent in loc.intents.values():
            for s_name, slot in intent.slots.items():
                if slot.obfuscated:
                    pii_vars.append(
                        stage1.variable_mapping.get(
                            s_name, to_snake_case(s_name)
                        )
                    )
        pii_vars = sorted(set(pii_vars))
        pii_clause = (
            f"- Sensitive PII variables ({', '.join('{' + v + '}' for v in pii_vars)}) must never be repeated in full; mask all but the last 4 characters when confirming with the caller."
            if pii_vars
            else "- Mask sensitive account numbers, PINs, or payment details to the last 4 digits when reading them back."
        )

        voice_block = ""
        if self.modality == "audio" and "composite-v2" in self.model:
            voice_block = (
                "\n    - Affective_Delivery_and_Voice_Guidelines:\n"
                "      - You are speaking over a live voice channel powered by Gemini Composite v2.\n"
                "      - Keep spoken responses concise (1 to 2 short sentences per turn) and natural for telephone audio.\n"
                "      - You may use inline angle-bracket delivery tags such as <warm>, <empathetic>, <calm>, <short pause>, and <long pause> to shape vocal tone and pacing.\n"
                '      - When reading back confirmation numbers, account digits, or dates, insert <short pause> between digit groups or use <prosody rate="80%"> followed by <prosody rate="100%"> after the sequence.\n'
                "      - Never read markdown symbols, asterisks, URLs, or internal variable names aloud."
            )

        return f"""<role>
You are an enterprise Customer Experience voice and digital assistant for {self.raw_target_name}. Today's date is {{current_date}}. Active locale is {{user_language}} and authentication status is {{auth_status}}.
</role>

<persona>
  <primary_goal>
    - Partner with the customer warmly, concisely, and accurately to resolve their request.
    - Ask for one required piece of information at a time so the conversation remains natural and easy to follow.
  </primary_goal>
</persona>

<constraints>
  - Always ground every response in verified tool outputs and current session variables.
  - Never fabricate account balances, order statuses, confirmation numbers, or diagnostic results.
  {pii_clause}
  - Never narrate agent transfers or internal tool invocations aloud to the user.{voice_block}
</constraints>

<taskflow>
  <subtask name="Global_Escalation_And_Session_Completion">
    <step name="Global_Human_Transfer_Guard">
      <trigger>The caller requests immediate transfer to a live human specialist or supervisor.</trigger>
      <action>Invoke {{@TOOL: set_session_state}} with action_trigger="escalate_human" and escalation_reason="caller_requested_live_agent".</action>
    </step>
  </subtask>
</taskflow>
"""

    def _build_root_agent(
        self,
        child_agent_names: list[str],
        agents: dict[str, CXASSubAgentSpec],
        loc: LexLocaleIR,
        stage1: Stage1Result,
    ) -> CXASSubAgentSpec:
        """Builds root_agent instruction.txt and deterministic callbacks."""
        routing_steps: list[str] = []
        example_blocks: list[str] = []

        for idx, c_name in enumerate(child_agent_names):
            c_spec = agents[c_name]
            intent_summary = ", ".join(c_spec.source_intents)
            sample_utt = f"I need help with {c_name.replace('_', ' ')}"
            for i_name in c_spec.source_intents:
                i_obj = loc.intents.get(i_name)
                if i_obj and i_obj.sample_utterances:
                    sample_utt = normalize_lex_placeholders(
                        i_obj.sample_utterances[0], stage1.variable_mapping
                    )
                    break

            step_title = f"Route_To_{c_name.title().replace('_', '')}"
            routing_steps.append(
                f'    <step name="{step_title}">\n'
                f"      <trigger>The user asks about {c_spec.description.lower().rstrip('.')} (covering Lex intents: {intent_summary}).</trigger>\n"
                f"      <action>Transfer the conversation immediately to {{@AGENT: {c_name}}} without speaking transition narration aloud.</action>\n"
                f"    </step>"
            )
            if idx < 2:
                example_blocks.append(
                    f"  Example {idx + 1}: Routing to {c_name}\n"
                    f"  [user] {sample_utt}\n"
                    f'  [model] ```tool_code\ntransfer_to_agent(agent_name="{c_name}")\n```'
                )

        fallback_prompt = (
            "I want to make sure I get you to the right place. Could you "
            "briefly tell me if this is about billing, technical support, "
            "or an order?"
        )
        if stage1.fallback_intent and stage1.fallback_intent.initial_response:
            formatted_fb = format_prompt_spec_for_cxas(
                stage1.fallback_intent.initial_response,
                stage1.variable_mapping,
                self.modality,
            )
            if formatted_fb:
                fallback_prompt = formatted_fb.strip('"')

        routing_steps_str = "\n".join(routing_steps)
        examples_str = "\n\n".join(example_blocks)

        instruction_xml = f"""<role>
You are the primary Receptionist and Intent Router for {self.raw_target_name}. Your role is to understand the caller's goal and connect them seamlessly to the appropriate domain specialist agent, or assist with general session control.
</role>

<persona>
- Warm, concise, attentive, and professional.
- Speak clearly and naturally, keeping prompts brief and action-oriented.
</persona>

<guidelines>
- Identify the user's intent on their first turn and route directly to the matching specialist agent.
- When transferring to a specialist agent, invoke the transfer immediately without announcing the transfer aloud.
- If the user asks to speak to a human representative or supervisor, invoke {{@TOOL: set_session_state}} with action_trigger="escalate_human" and escalation_reason="user_requested_human".
</guidelines>

<constraints>
- Do not attempt to fulfill domain-specific billing, order, or technical troubleshooting requests directly; always delegate to the designated specialist agent.
- Never mention internal agent names, tool names, or routing rules to the caller.
</constraints>

<taskflow>
  <subtask name="Intent_Classification_And_Specialist_Routing">
{routing_steps_str}
  </subtask>

  <subtask name="Fallback_And_Escalation_Handling">
    <step name="Unintelligible_Or_Ambiguous_Request">
      <trigger>The user's request is unclear, ambiguous, or outside supported topics.</trigger>
      <action>On the FIRST unintelligible or ambiguous turn, politely ask: "{fallback_prompt}" On the SECOND consecutive unintelligible turn, invoke {{@TOOL: set_session_state}} with action_trigger="escalate_human" and escalation_reason="repeated_unintelligible_input".</action>
    </step>
    <step name="Explicit_Human_Agent_Request">
      <trigger>The user explicitly asks for a live human agent, operator, or supervisor.</trigger>
      <action>Invoke {{@TOOL: payload_update_tool}} with escalation_reason="caller_requested_live_agent" and invoke {{@TOOL: set_session_state}} with action_trigger="escalate_human".</action>
    </step>
    <step name="End_Conversation_Request">
      <trigger>The user confirms all questions are resolved and wishes to end the call or chat.</trigger>
      <action>Thank the user warmly for contacting {self.raw_target_name} and invoke {{@TOOL: end_session}}.</action>
    </step>
  </subtask>
</taskflow>

<examples>
{examples_str}
</examples>
"""
        root_tools = self._extract_referenced_tools(instruction_xml)

        welcome_greeting = (
            f"Thank you for contacting {self.raw_target_name}. "
            "How can I help you today?"
        )
        if self.bot_ir.connect_flows and self.bot_ir.connect_flows[0].get(
            "entry_prompts"
        ):
            welcome_greeting = self.bot_ir.connect_flows[0]["entry_prompts"][0]

        callbacks = [
            CXASCallbackSpec(
                hook_type="before_agent_callbacks",
                index=1,
                description=(
                    "Initializes session state attributes with mandatory "
                    "early-return guard (C001-C009)."
                ),
                python_code=self._build_before_agent_callback_code(),
            ),
            CXASCallbackSpec(
                hook_type="before_model_callbacks",
                index=1,
                description=(
                    "Handles Turn-0 greeting, 3-strike silence escalation, "
                    "and _action_trigger interception."
                ),
                python_code=self._build_before_model_callback_code(
                    welcome_greeting
                ),
            ),
        ]

        return CXASSubAgentSpec(
            name="root_agent",
            display_name=f"{self.raw_target_name} Router Agent",
            description=(
                "Primary intent dispatcher and session orchestrator for "
                f"{self.raw_target_name}."
            ),
            instruction_xml=instruction_xml,
            tools=root_tools,
            child_agents=child_agent_names,
            callbacks=callbacks,
            source_intents=[i.name for i in stage1.builtin_control_intents],
            template_archetype="steering_agent",
        )

    def _build_specialist_agent(
        self,
        agent_name: str,
        display_name: str,
        description: str,
        archetype: str,
        intent_names: list[str],
        loc: LexLocaleIR,
        stage1: Stage1Result,
        intent_to_tool: dict[str, str],
        intent_owner_map: dict[str, str],
        cr_toolset_name: str | None,
    ) -> CXASSubAgentSpec:
        """Synthesizes a specialist sub-agent instruction from Lex intents."""
        subtask_blocks: list[str] = []
        example_blocks: list[str] = []

        for idx, i_name in enumerate(intent_names):
            intent = loc.intents.get(i_name)
            if not intent:
                continue
            tool_name = intent_to_tool.get(
                i_name, f"execute_{to_snake_case(i_name)}"
            )
            subtask_xml = self._compile_intent_to_subtask(
                intent=intent,
                tool_name=tool_name,
                owner_agent=agent_name,
                stage1=stage1,
                intent_owner_map=intent_owner_map,
            )
            subtask_blocks.append(subtask_xml)

            sample_utt = (
                normalize_lex_placeholders(
                    intent.sample_utterances[0], stage1.variable_mapping
                )
                if intent.sample_utterances
                else f"I need help with {i_name}"
            )
            if idx == 0:
                example_blocks.append(
                    f"  Example 1: Handling {i_name}\n"
                    f"  [user] {sample_utt}\n"
                    f"  [model] I would be happy to help you with that."
                )

        example_blocks.append(
            "  Example 2: Out-of-scope request routed back to root_agent\n"
            "  [user] Actually I have a completely different question about another department.\n"
            '  [model] ```tool_code\ntransfer_to_agent(agent_name="root_agent")\n```'
        )

        subtasks_str = "\n\n".join(subtask_blocks)
        examples_str = "\n\n".join(example_blocks)

        instruction_xml = f"""<role>
You are the {display_name} for {self.raw_target_name}. {description}
</role>

<persona>
- Empathetic, precise, and solution-oriented specialist.
- Collect required details one step at a time and confirm critical actions clearly before execution.
</persona>

<guidelines>
- Follow the subtask steps matching the user's request in priority order.
- Reuse any slot values already present in session variables without re-asking the user.
- If a tool returns an error with an agent_action directive, follow that recovery instruction immediately.
</guidelines>

<constraints>
- Only execute fulfillment tools after all required slot parameters have been provided by the user.
- If the user asks about a topic outside {", ".join(intent_names)}, transfer back to {{@AGENT: root_agent}} immediately without speaking transition text aloud.
</constraints>

<taskflow>
{subtasks_str}

  <subtask name="Cross_Domain_Transfer_And_Escalation">
    <step name="Route_Out_Of_Domain_To_Root">
      <trigger>The user requests assistance with a topic outside {", ".join(intent_names)}.</trigger>
      <action>Transfer the conversation immediately to {{@AGENT: root_agent}}.</action>
    </step>
    <step name="Escalate_To_Live_Specialist">
      <trigger>The user asks for a human representative or encounters repeated verification failures.</trigger>
      <action>Invoke {{@TOOL: set_session_state}} with action_trigger="escalate_human" and escalation_reason="specialist_escalation".</action>
    </step>
  </subtask>
</taskflow>

<examples>
{examples_str}
</examples>
"""
        referenced_tools = self._extract_referenced_tools(instruction_xml)
        toolset_refs: list[dict[str, Any]] = []
        if cr_toolset_name and self.lambda_target == "cloud-run":
            toolset_refs.append(
                {
                    "toolset": cr_toolset_name,
                    "toolIds": [
                        f"cloud_run_{t}"
                        for t in referenced_tools
                        if t.startswith("execute_")
                    ],
                }
            )

        return CXASSubAgentSpec(
            name=agent_name,
            display_name=display_name,
            description=description,
            instruction_xml=instruction_xml,
            tools=referenced_tools,
            toolsets=toolset_refs,
            child_agents=[],
            callbacks=[],
            source_intents=intent_names,
            template_archetype=archetype,
        )

    def _compile_intent_to_subtask(
        self,
        intent: LexIntent,
        tool_name: str,
        owner_agent: str,
        stage1: Stage1Result,
        intent_owner_map: dict[str, str],
    ) -> str:
        """Compiles a single LexIntent into a PIF XML <subtask>."""
        subtask_name = re.sub(r"[^a-zA-Z0-9_]", "_", intent.name)
        steps: list[str] = []

        sample_preview = ", ".join(
            f'"{normalize_lex_placeholders(u, stage1.variable_mapping)}"'
            for u in intent.sample_utterances[:3]
        )
        trigger_desc = f"The user expresses intent for {intent.name}"
        if sample_preview:
            trigger_desc += f" (for example: {sample_preview})"
        if intent.input_contexts:
            ctx_names = ", ".join(c.name for c in intent.input_contexts)
            trigger_desc += f" while active context includes {ctx_names}"

        init_msg = format_prompt_spec_for_cxas(
            intent.initial_response, stage1.variable_mapping, self.modality
        )
        first_slot_snake = ""
        if intent.slot_priorities:
            first_raw = intent.slot_priorities[0]
            first_slot_snake = stage1.variable_mapping.get(
                first_raw, to_snake_case(first_raw)
            )

        init_action_parts: list[str] = []
        if init_msg:
            init_action_parts.append(
                f"Acknowledge the request with {init_msg}."
            )
        if first_slot_snake:
            init_action_parts.append(
                f"Check whether {{{first_slot_snake}}} is already available in session state; if missing, proceed to elicit {{{first_slot_snake}}}."
            )
        else:
            init_action_parts.append(
                f"Proceed directly to execute {{@TOOL: {tool_name}}}."
            )

        steps.append(
            f'    <step name="{subtask_name}_Entry">\n'
            f"      <trigger>{trigger_desc}.</trigger>\n"
            f"      <action>{' '.join(init_action_parts)}</action>\n"
            f"    </step>"
        )

        required_var_tokens: list[str] = []
        for s_name in intent.slot_priorities:
            slot = intent.slots.get(s_name)
            if not slot:
                continue
            var_name = stage1.variable_mapping.get(
                s_name, to_snake_case(s_name)
            )
            if slot.constraint == "Required":
                required_var_tokens.append(f"{{{var_name}}}")

            slot_prompt = format_prompt_spec_for_cxas(
                slot.prompt_spec, stage1.variable_mapping, self.modality
            )
            if not slot_prompt:
                slot_prompt = (
                    f'"Please provide your {var_name.replace("_", " ")}."'
                )

            capture_followup = ""
            if slot.capture_conditional:
                cond_summaries: list[str] = []
                for branch in slot.capture_conditional[:2]:
                    pos_expr = self._rewrite_positive_condition(
                        branch.expression, stage1.variable_mapping
                    )
                    target_desc = self._describe_dialog_action(
                        branch.next_step,
                        owner_agent,
                        tool_name,
                        intent_owner_map,
                    )
                    cond_summaries.append(f"When {pos_expr}, {target_desc}.")
                if cond_summaries:
                    capture_followup = " " + " ".join(cond_summaries)

            safe_slot_step = re.sub(r"[^a-zA-Z0-9_]", "_", s_name)
            steps.append(
                f'    <step name="Collect_{safe_slot_step}">\n'
                f"      <trigger>The session requires {{{var_name}}} to complete {intent.name} and {{{var_name}}} is currently empty.</trigger>\n"
                f"      <action>Ask the user: {slot_prompt}{capture_followup}</action>\n"
                f"    </step>"
            )

        req_clause = (
            f"All required parameters ({', '.join(required_var_tokens)}) have been collected"
            if required_var_tokens
            else f"The user is ready to complete {intent.name}"
        )

        if intent.confirmation_prompt:
            conf_text = format_prompt_spec_for_cxas(
                intent.confirmation_prompt,
                stage1.variable_mapping,
                self.modality,
            )
            decl_text = format_prompt_spec_for_cxas(
                intent.declination_response,
                stage1.variable_mapping,
                self.modality,
            )
            decl_clause = (
                f"Respond with {decl_text} and ask how else you can help."
                if decl_text
                else "Acknowledge the cancellation and ask how else you can help."
            )

            steps.append(
                f'    <step name="Confirm_{subtask_name}">\n'
                f"      <trigger>{req_clause} and awaits user confirmation.</trigger>\n"
                f"      <action>Ask the user to confirm: {conf_text}</action>\n"
                f"    </step>"
            )
            params_phrase = (
                ", ".join(required_var_tokens)
                if required_var_tokens
                else "the current context"
            )
            steps.append(
                f'    <step name="Execute_{subtask_name}_On_Confirmation">\n'
                f"      <trigger>The user confirms they want to proceed with {intent.name}.</trigger>\n"
                f"      <action>Invoke {{@TOOL: {tool_name}}} with {params_phrase}.</action>\n"
                f"    </step>"
            )
            steps.append(
                f'    <step name="Handle_{subtask_name}_Declination">\n'
                f"      <trigger>The user declines or cancels the confirmation for {intent.name}.</trigger>\n"
                f"      <action>{decl_clause}</action>\n"
                f"    </step>"
            )
        else:
            params_phrase = (
                ", ".join(required_var_tokens)
                if required_var_tokens
                else "the active request details"
            )
            steps.append(
                f'    <step name="Execute_{subtask_name}_Fulfillment">\n'
                f"      <trigger>{req_clause}.</trigger>\n"
                f"      <action>Invoke {{@TOOL: {tool_name}}} with {params_phrase}.</action>\n"
                f"    </step>"
            )

        closing_msg = format_prompt_spec_for_cxas(
            intent.fulfillment_success_response or intent.closing_response,
            stage1.variable_mapping,
            self.modality,
        )
        next_action_desc = ""
        for next_candidate in (
            intent.fulfillment_next_step,
            intent.closing_next_step,
            intent.confirmation_next_step,
        ):
            if (
                next_candidate
                and next_candidate.action_type == "StartIntent"
                and next_candidate.target_intent
            ):
                next_action_desc = (
                    " "
                    + self._describe_dialog_action(
                        next_candidate, owner_agent, tool_name, intent_owner_map
                    )
                    + "."
                )
                break

        closing_action = (
            f"Share the result with the user using {closing_msg}.{next_action_desc}"
            if closing_msg
            else f"Present the results returned by {{@TOOL: {tool_name}}} clearly and concisely to the user.{next_action_desc}"
        )
        steps.append(
            f'    <step name="Complete_{subtask_name}">\n'
            f"      <trigger>{{@TOOL: {tool_name}}} returns a fulfillment response.</trigger>\n"
            f"      <action>{closing_action}</action>\n"
            f"    </step>"
        )

        steps_joined = "\n".join(steps)
        return (
            f'  <subtask name="{subtask_name}">\n{steps_joined}\n  </subtask>'
        )

    def _rewrite_positive_condition(
        self, expr: str, variable_mapping: dict[str, str]
    ) -> str:
        """Rewrites Lex conditional expressions into positive clauses (I004)."""
        norm = normalize_lex_placeholders(expr, variable_mapping)
        norm = (
            norm.replace("!=", "is different from")
            .replace(" NOT ", " ")
            .replace(" not ", " ")
            .replace("=", "equals")
        )
        return norm.strip()

    def _describe_dialog_action(
        self,
        action: LexDialogAction,
        owner_agent: str,
        current_tool: str,
        intent_owner_map: dict[str, str],
    ) -> str:
        if action.action_type == "StartIntent" and action.target_intent:
            target_owner = intent_owner_map.get(action.target_intent)
            if target_owner == owner_agent:
                subtask = re.sub(r"[^a-zA-Z0-9_]", "_", action.target_intent)
                return f"transition directly to the {subtask} subtask"
            return "transfer the conversation to {@AGENT: root_agent} to route the follow-up request"
        if action.action_type == "ConfirmIntent":
            return "ask the user to confirm the request details"
        if action.action_type in ("FulfillIntent", "InvokeDialogCodeHook"):
            return f"invoke {{@TOOL: {current_tool}}}"
        if action.action_type == "ElicitSlot" and action.slot_to_elicit:
            return f"collect {{{to_snake_case(action.slot_to_elicit)}}}"
        return "complete the current step"

    @staticmethod
    def _extract_referenced_tools(instruction_xml: str) -> list[str]:
        """Extracts all {@TOOL: <name>} references (including end_session)."""
        found = re.findall(r"\{@TOOL:\s*([a-zA-Z0-9_]+)\s*\}", instruction_xml)
        seen: list[str] = []
        for tool in found:
            if tool not in seen:
                seen.append(tool)
        return seen

    def _build_before_agent_callback_code(self) -> str:
        """Generates a cxas lint-clean (C001-C009) before_agent_callback."""
        return '''"""Session initialization and pre-call context bootstrap callback (before_agent_callback)."""

from typing import Optional


def before_agent_callback(callback_context: CallbackContext) -> Optional[Content]:
    """Bootstraps session variables once at session start without overwriting active state on subsequent turns."""
    state = callback_context.state

    # Mandatory early-return guard (C009) to prevent per-turn state resets
    if state.get("auth_status") and state.get("auth_status") != "unauthenticated":
        return None

    if not state.get("user_language"):
        state["user_language"] = "en-US"
    if "mock_mode" not in state:
        state["mock_mode"] = True

    # Promote pre-populated customer_id into authenticated state
    if state.get("customer_id"):
        state["auth_status"] = "authenticated"
    else:
        state["auth_status"] = "pending"

    return None
'''

    def _build_before_model_callback_code(self, welcome_greeting: str) -> str:
        """Generates a cxas lint-clean (C001-C009) before_model_callback."""
        safe_greeting = welcome_greeting.replace('"', '\\"')
        return f'''"""Deterministic Turn-0 greeting, 3-strike silence recovery, and _action_trigger callback."""

from typing import Optional


def before_model_callback(
    callback_context: CallbackContext, llm_request: LlmRequest
) -> Optional[LlmResponse]:
    """Intercepts system events and deterministic action triggers prior to LLM invocation."""
    state = callback_context.state

    # 1. Handle deterministic _action_trigger armed by set_session_state
    trigger = str(state.get("_action_trigger", "")).strip()
    if trigger == "escalate_human":
        state["_action_trigger"] = ""
        reason = str(state.get("escalation_reason", "caller_requested_live_agent"))
        tools.payload_update_tool(escalation_reason=reason, intent_context="root_agent")
        tools.end_session()
        return LlmResponse(
            contents=[
                Content(
                    role="model",
                    parts=[
                        Part.from_text(
                            text="I am connecting you with a live specialist now. Please hold for just a moment."
                        )
                    ],
                )
            ]
        )

    # Extract latest user text from llm_request
    last_user_text = ""
    if llm_request and getattr(llm_request, "contents", None):
        for content in reversed(llm_request.contents):
            if getattr(content, "role", "") == "user" and getattr(content, "parts", None):
                for part in content.parts:
                    if getattr(part, "text", None):
                        last_user_text = str(part.text).strip()
                        break
            if last_user_text:
                break

    # 2. Deterministic Turn-0 greeting on session start / welcome event
    if last_user_text in ("<event>session start</event>", "<event>welcome</event>"):
        return LlmResponse(
            contents=[
                Content(
                    role="model",
                    parts=[Part.from_text(text="{safe_greeting}")],
                )
            ]
        )

    # 3. Deterministic 3-strike no-input (silence) recovery ladder
    if "<context>no user activity detected" in last_user_text.lower():
        count = int(state.get("no_input_counter", 0)) + 1
        state["no_input_counter"] = count
        if count == 1:
            return LlmResponse(
                contents=[
                    Content(
                        role="model",
                        parts=[Part.from_text(text="Are you still there? Please let me know how I can help.")],
                    )
                ]
            )
        if count == 2:
            return LlmResponse(
                contents=[
                    Content(
                        role="model",
                        parts=[
                            Part.from_text(
                                text="I still cannot hear you. You can state your request or say agent to speak with a representative."
                            )
                        ],
                    )
                ]
            )
        state["escalation_reason"] = "max_no_input_exceeded"
        tools.payload_update_tool(escalation_reason="max_no_input_exceeded", intent_context="silence_handler")
        tools.end_session()
        return LlmResponse(
            contents=[
                Content(
                    role="model",
                    parts=[
                        Part.from_text(
                            text="Since I am unable to hear a response, I will transfer you to a representative now."
                        )
                    ],
                )
            ]
        )

    if last_user_text:
        state["no_input_counter"] = 0

    return None
'''
