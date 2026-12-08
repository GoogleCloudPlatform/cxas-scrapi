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

"""IR models for Amazon Lex (V2 & V1) and CXAS 2.0 migration bundles."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass
class LexMessageVariant:
    """Message variant in a Lex prompt (PlainText, SSML, Card, Custom)."""

    content_type: str
    content: str
    title: str | None = None
    subtitle: str | None = None
    image_url: str | None = None
    buttons: list[dict[str, str]] = field(default_factory=list)
    variations: list[dict[str, str]] = field(default_factory=list)


@dataclass
class LexPromptSpec:
    """Represents a Lex promptSpecification block."""

    messages: list[LexMessageVariant] = field(default_factory=list)
    max_retries: int = 2
    allow_interrupt: bool = True
    message_selection_strategy: str = "Random"


@dataclass
class LexDialogAction:
    """Represents a Lex dialogAction transition."""

    action_type: str
    slot_to_elicit: str | None = None
    target_intent: str | None = None
    suppress_next_message: bool | None = None
    session_attributes: dict[str, str] = field(default_factory=dict)


@dataclass
class LexConditionalBranch:
    """Represents a branch inside a Lex conditionalSpecification."""

    name: str
    expression: str
    next_step: LexDialogAction = field(
        default_factory=lambda: LexDialogAction(action_type="EndConversation")
    )
    response: LexPromptSpec | None = None
    is_default: bool = False


@dataclass
class LexContext:
    """Represents a Lex inputContext or outputContext."""

    name: str
    time_to_live_seconds: int | None = None
    turns_to_live: int | None = None


@dataclass
class LexSlotTypeValue:
    """Enumeration value and synonyms in a Lex SlotType."""

    sample_value: str
    synonyms: list[str] = field(default_factory=list)


@dataclass
class LexSlotType:
    """Represents a custom or extended SlotType in Amazon Lex."""

    name: str
    identifier: str = ""
    description: str = ""
    parent_signature: str | None = None
    resolution_strategy: str = "ORIGINAL_VALUE"
    regex_pattern: str | None = None
    values: list[LexSlotTypeValue] = field(default_factory=list)
    sub_slots: list[dict[str, str]] = field(default_factory=list)


@dataclass
class LexSlot:
    """Represents a slot on an Amazon Lex Intent."""

    name: str
    slot_type_name: str
    identifier: str = ""
    description: str = ""
    constraint: str = "Required"
    priority: int = 100
    obfuscated: bool = False
    default_value: str | None = None
    is_list: bool = False
    prompt_spec: LexPromptSpec | None = None
    sample_utterances: list[str] = field(default_factory=list)
    capture_response: LexPromptSpec | None = None
    capture_next_step: LexDialogAction | None = None
    capture_conditional: list[LexConditionalBranch] = field(
        default_factory=list
    )
    failure_response: LexPromptSpec | None = None
    failure_next_step: LexDialogAction | None = None
    elicitation_code_hook_enabled: bool = False
    sub_slots: dict[str, LexSlot] = field(default_factory=dict)


@dataclass
class LexIntent:
    """Represents an Amazon Lex V2 or V1 Intent."""

    name: str
    identifier: str = ""
    description: str = ""
    parent_signature: str | None = None
    sample_utterances: list[str] = field(default_factory=list)
    slots: dict[str, LexSlot] = field(default_factory=dict)
    slot_priorities: list[str] = field(default_factory=list)
    initial_response: LexPromptSpec | None = None
    initial_response_next_step: LexDialogAction | None = None
    initial_response_conditional: list[LexConditionalBranch] = field(
        default_factory=list
    )
    dialog_code_hook_enabled: bool = False
    fulfillment_code_hook_enabled: bool = False
    fulfillment_success_response: LexPromptSpec | None = None
    fulfillment_failure_response: LexPromptSpec | None = None
    fulfillment_next_step: LexDialogAction | None = None
    confirmation_prompt: LexPromptSpec | None = None
    declination_response: LexPromptSpec | None = None
    confirmation_next_step: LexDialogAction | None = None
    confirmation_conditional: list[LexConditionalBranch] = field(
        default_factory=list
    )
    declination_next_step: LexDialogAction | None = None
    declination_conditional: list[LexConditionalBranch] = field(
        default_factory=list
    )
    closing_response: LexPromptSpec | None = None
    closing_next_step: LexDialogAction | None = None
    input_contexts: list[LexContext] = field(default_factory=list)
    output_contexts: list[LexContext] = field(default_factory=list)
    kendra_configuration: dict[str, Any] | None = None
    qna_configuration: dict[str, Any] | None = None

    @property
    def is_fallback(self) -> bool:
        """Returns True when the intent is Amazon Lex's fallback intent."""
        return (
            self.parent_signature == "AMAZON.FallbackIntent"
            or self.name.lower() == "fallbackintent"
        )

    @property
    def is_builtin_control(self) -> bool:
        """Returns True for built-in Lex control/navigation intents."""
        return self.parent_signature in (
            "AMAZON.FallbackIntent",
            "AMAZON.CancelIntent",
            "AMAZON.StopIntent",
            "AMAZON.RepeatIntent",
            "AMAZON.HelpIntent",
        ) or self.name.lower() in (
            "fallbackintent",
            "cancelintent",
            "repeatintent",
            "helpintent",
        )

    @property
    def is_knowledge_intent(self) -> bool:
        """Returns True when the intent is backed by a knowledge search source."""
        return (
            self.parent_signature
            in (
                "AMAZON.KendraSearchIntent",
                "AMAZON.QnAIntent",
                "AMAZON.BedrockKnowledgeBaseIntent",
            )
            or bool(self.kendra_configuration)
            or bool(self.qna_configuration)
        )


@dataclass
class LexLambdaHandler:
    """Ingested AWS Lambda fulfillment or dialog validation handler."""

    name: str
    file_path: str
    language: str
    source_code: str
    handled_intents: list[str] = field(default_factory=list)
    extracted_functions: list[dict[str, Any]] = field(default_factory=list)
    session_attributes_read: list[str] = field(default_factory=list)
    session_attributes_written: list[str] = field(default_factory=list)
    slots_accessed: list[str] = field(default_factory=list)
    external_dependencies: list[str] = field(default_factory=list)
    requires_cloud_run: bool = False


@dataclass
class LexLocaleIR:
    """Represents a BotLocale inside an Amazon Lex V2 bot."""

    locale_id: str
    raw_locale_id: str = "en_US"
    description: str = ""
    nlu_confidence_threshold: float = 0.40
    voice_id: str | None = None
    voice_engine: str | None = None
    intents: dict[str, LexIntent] = field(default_factory=dict)
    slot_types: dict[str, LexSlotType] = field(default_factory=dict)
    custom_vocabulary: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class LexBotIR:
    """Top-level Intermediate Representation of an Amazon Lex V2/V1 Bot."""

    name: str
    identifier: str = ""
    description: str = ""
    schema_version: str = "2.0"
    idle_session_ttl_seconds: int = 300
    child_directed: bool = False
    locales: dict[str, LexLocaleIR] = field(default_factory=dict)
    lambda_handlers: dict[str, LexLambdaHandler] = field(default_factory=dict)
    connect_flows: list[dict[str, Any]] = field(default_factory=list)

    def primary_locale(self, preferred: str = "en-US") -> LexLocaleIR:
        """Returns the preferred locale or the first available locale."""
        if preferred in self.locales:
            return self.locales[preferred]
        for loc in self.locales.values():
            return loc
        return LexLocaleIR(locale_id=preferred)

    def to_dict(self) -> dict[str, Any]:
        """Serializes the Lex bot IR to a plain dictionary."""
        return asdict(self)


# ============================================================================
# CXAS 2.0 Target IR Models
# ============================================================================


@dataclass
class CXASToolSpec:
    """Specification for a CXAS Python Function Tool."""

    name: str
    display_name: str
    description: str
    python_code: str
    parameters_schema: dict[str, Any] = field(default_factory=dict)
    response_schema: dict[str, Any] = field(default_factory=dict)
    source_intent: str | None = None
    source_lambda: str | None = None


@dataclass
class CXASToolsetSpec:
    """Specification for a CXAS OpenAPI 3.0 Toolset backed by Cloud Run."""

    name: str
    display_name: str
    description: str
    openapi_yaml: str
    tool_ids: list[str] = field(default_factory=list)
    cloud_run_service_dir: str | None = None
    cloud_run_files: dict[str, str] = field(default_factory=dict)


@dataclass
class CXASCallbackSpec:
    """Specification for a CXAS Agent Callback."""

    hook_type: str
    index: int
    description: str
    python_code: str


@dataclass
class CXASSubAgentSpec:
    """Specification for a CXAS Agent (root_agent or specialist child)."""

    name: str
    display_name: str
    description: str
    instruction_xml: str
    tools: list[str] = field(default_factory=list)
    toolsets: list[dict[str, Any]] = field(default_factory=list)
    child_agents: list[str] = field(default_factory=list)
    callbacks: list[CXASCallbackSpec] = field(default_factory=list)
    source_intents: list[str] = field(default_factory=list)
    template_archetype: str | None = None


@dataclass
class CXASAppIR:
    """Complete CXAS 2.0 Application Intermediate Representation."""

    name: str
    display_name: str
    description: str
    default_language_code: str = "en-US"
    supported_language_codes: list[str] = field(default_factory=list)
    modality: str = "audio"
    model: str = "gemini-composite-v2"
    architecture: str = "hub-and-spoke"
    global_instruction: str = ""
    variable_declarations: list[dict[str, Any]] = field(default_factory=list)
    guardrails: list[str] = field(default_factory=list)
    agents: dict[str, CXASSubAgentSpec] = field(default_factory=dict)
    tools: dict[str, CXASToolSpec] = field(default_factory=dict)
    toolsets: dict[str, CXASToolsetSpec] = field(default_factory=dict)
    grouping_manifest: dict[str, list[str]] = field(default_factory=dict)
    migration_notes: list[str] = field(default_factory=list)
    variable_mapping: dict[str, str] = field(default_factory=dict)

    def to_scrapi_ir_bundle(
        self, source_bot: LexBotIR | None = None
    ) -> dict[str, Any]:
        """Serializes into the canonical IRBundle JSON structure."""
        ir_agents: dict[str, Any] = {}
        for agent_name, spec in self.agents.items():
            ir_agents[agent_name] = {
                "name": spec.name,
                "display_name": spec.display_name,
                "description": spec.description,
                "instruction": spec.instruction_xml,
                "tools": list(spec.tools),
                "toolsets": list(spec.toolsets),
                "child_agents": list(spec.child_agents),
                "source_intents": list(spec.source_intents),
                "template_archetype": spec.template_archetype,
                "before_agent_callbacks": [
                    {
                        "description": cb.description,
                        "python_code": cb.python_code,
                    }
                    for cb in spec.callbacks
                    if cb.hook_type == "before_agent_callbacks"
                ],
                "before_model_callbacks": [
                    {
                        "description": cb.description,
                        "python_code": cb.python_code,
                    }
                    for cb in spec.callbacks
                    if cb.hook_type == "before_model_callbacks"
                ],
            }

        ir_tools: dict[str, Any] = {}
        for tool_name, tspec in self.tools.items():
            ir_tools[tool_name] = {
                "name": tspec.name,
                "display_name": tspec.display_name,
                "description": tspec.description,
                "python_code": tspec.python_code,
                "parameters_schema": tspec.parameters_schema,
                "response_schema": tspec.response_schema,
                "source_intent": tspec.source_intent,
                "source_lambda": tspec.source_lambda,
            }

        return {
            "schema_version": "2.0",
            "source_platform": "amazon_lex",
            "app_name": self.name,
            "display_name": self.display_name,
            "description": self.description,
            "modality": self.modality,
            "model": self.model,
            "architecture": self.architecture,
            "default_language_code": self.default_language_code,
            "supported_language_codes": self.supported_language_codes,
            "global_instruction": self.global_instruction,
            "variable_declarations": self.variable_declarations,
            "variable_mapping": self.variable_mapping,
            "grouping_manifest": self.grouping_manifest,
            "agents": ir_agents,
            "tools": ir_tools,
            "toolsets": {
                k: {
                    "name": v.name,
                    "display_name": v.display_name,
                    "description": v.description,
                    "tool_ids": v.tool_ids,
                    "cloud_run_service_dir": v.cloud_run_service_dir,
                }
                for k, v in self.toolsets.items()
            },
            "migration_notes": self.migration_notes,
            "source_summary": {
                "bot_name": (
                    source_bot.name if source_bot else self.display_name
                ),
                "lex_schema_version": (
                    source_bot.schema_version if source_bot else "2.0"
                ),
                "locales": (
                    list(source_bot.locales.keys())
                    if source_bot
                    else [self.default_language_code]
                ),
            },
        }
