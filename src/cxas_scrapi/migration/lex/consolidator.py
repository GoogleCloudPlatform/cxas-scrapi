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

"""Stage 1: N->M intent consolidation and variable deduplication (<=95 cap)."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .models import LexBotIR, LexIntent, LexLocaleIR, LexSlot, LexSlotType

# Canonical CXAS specialist agent archetypes
TEMPLATE_ARCHETYPES: dict[str, dict[str, Any]] = {
    "authentication_agent": {
        "display_name": "Authentication & Account Verification Agent",
        "description": (
            "Handles caller identity verification, PIN/OTP validation, "
            "and account lookup."
        ),
        "keywords": {
            "auth",
            "identity",
            "login",
            "otp",
            "passcode",
            "pin",
            "security",
            "verification",
            "verify",
        },
    },
    "billing_agent": {
        "display_name": "Billing & Payments Specialist Agent",
        "description": (
            "Handles account balance inquiries, bill payments, autopay "
            "enrollment, and charge disputes."
        ),
        "keywords": {
            "autopay",
            "balance",
            "bill",
            "billing",
            "charge",
            "credit",
            "dispute",
            "fee",
            "invoice",
            "pay",
            "payment",
            "refund",
            "statement",
        },
    },
    "order_status_agent": {
        "display_name": "Order Management & Fulfillment Agent",
        "description": (
            "Handles order tracking, shipment status, order modifications, "
            "returns, and cancellations."
        ),
        "keywords": {
            "cancel",
            "delivery",
            "exchange",
            "order",
            "package",
            "purchase",
            "return",
            "shipment",
            "shipping",
            "track",
            "tracking",
        },
    },
    "technical_support_agent": {
        "display_name": "Technical Support & Troubleshooting Agent",
        "description": (
            "Handles service outages, device diagnostics, equipment restarts, "
            "and connectivity troubleshooting."
        ),
        "keywords": {
            "down",
            "internet",
            "issue",
            "modem",
            "outage",
            "reboot",
            "repair",
            "restart",
            "router",
            "signal",
            "slow",
            "tech",
            "technical",
            "troubleshoot",
            "wifi",
        },
    },
    "reservation_agent": {
        "display_name": "Appointments & Reservations Agent",
        "description": (
            "Handles technician appointment scheduling, rescheduling, "
            "booking, and reservation updates."
        ),
        "keywords": {
            "appointment",
            "book",
            "booking",
            "calendar",
            "reschedule",
            "reservation",
            "schedule",
            "technician",
            "visit",
            "window",
        },
    },
    "knowledge_agent": {
        "display_name": "Knowledge Base & FAQ Agent",
        "description": (
            "Answers general policy, FAQ, and product questions using "
            "grounded enterprise knowledge sources."
        ),
        "keywords": {
            "faq",
            "hours",
            "info",
            "information",
            "kendra",
            "policy",
            "qna",
            "question",
            "search",
        },
    },
    "escalation_agent": {
        "display_name": "Escalation & Live Agent Transfer Specialist",
        "description": (
            "Handles complex escalations, supervisor requests, and warm "
            "transfers to live human agents."
        ),
        "keywords": {
            "agent",
            "complaint",
            "escalate",
            "human",
            "representative",
            "supervisor",
            "transfer",
        },
    },
}

# Semantic synonyms for Stage 1 slot deduplication
SEMANTIC_SLOT_ALIASES: dict[str, str] = {
    "account_id": "account_number",
    "acct_num": "account_number",
    "acct_number": "account_number",
    "customer_account_number": "account_number",
    "order_num": "order_id",
    "order_number": "order_id",
    "pay_amount": "payment_amount",
    "amount_to_pay": "payment_amount",
    "bill_amount": "payment_amount",
    "pay_method": "payment_method",
    "payment_type": "payment_method",
    "phone": "phone_number",
    "callback_number": "phone_number",
    "zip": "zip_code",
    "postal_code": "zip_code",
}


def to_snake_case(raw: str) -> str:
    """Converts arbitrary CamelCase or punctuated identifiers to snake_case."""
    s0 = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", raw.strip())
    s1 = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", s0)
    return re.sub(r"[^a-zA-Z0-9]+", "_", s1).strip("_").lower()


@dataclass
class Stage1Result:
    """Output of Stage 1: N->M intent grouping and deduplicated variables."""

    grouping_manifest: dict[str, list[str]] = field(default_factory=dict)
    agent_metadata: dict[str, dict[str, str]] = field(default_factory=dict)
    variable_declarations: list[dict[str, Any]] = field(default_factory=list)
    variable_mapping: dict[str, str] = field(default_factory=dict)
    fallback_intent: LexIntent | None = None
    builtin_control_intents: list[LexIntent] = field(default_factory=list)
    dedup_notes: list[str] = field(default_factory=list)


class LexConsolidator:
    """Clusters Lex intents into CXAS sub-agents and deduplicates variables."""

    MAX_VARIABLES = 95

    def __init__(self, bot_ir: LexBotIR):
        self.bot_ir = bot_ir

    def run_stage_1(
        self,
        locale_id: str | None = None,
        grouping_json_path: str | None = None,
    ) -> Stage1Result:
        """Executes Stage 1 clustering and variable deduplication."""
        loc = self.bot_ir.primary_locale(locale_id or "en-US")
        result = Stage1Result()

        domain_intents: dict[str, LexIntent] = {}
        for intent_name, intent in sorted(loc.intents.items()):
            if intent.is_fallback:
                result.fallback_intent = intent
                result.builtin_control_intents.append(intent)
            elif intent.is_builtin_control:
                result.builtin_control_intents.append(intent)
            else:
                domain_intents[intent_name] = intent

        if grouping_json_path and os.path.isfile(grouping_json_path):
            with open(grouping_json_path, encoding="utf-8") as f:
                loaded = json.load(f)
            raw_groups = loaded.get("grouping_manifest", loaded)
            for agent_name, intent_list in raw_groups.items():
                snake_agent = to_snake_case(agent_name)
                valid_intents = [i for i in intent_list if i in domain_intents]
                if valid_intents:
                    result.grouping_manifest[snake_agent] = valid_intents
                    meta = TEMPLATE_ARCHETYPES.get(snake_agent, {})
                    result.agent_metadata[snake_agent] = {
                        "display_name": meta.get(
                            "display_name",
                            snake_agent.replace("_", " ").title(),
                        ),
                        "description": meta.get(
                            "description",
                            f"Specialist agent handling "
                            f"{', '.join(valid_intents)}.",
                        ),
                        "archetype": (
                            snake_agent
                            if snake_agent in TEMPLATE_ARCHETYPES
                            else "custom_domain_agent"
                        ),
                    }
        else:
            self._cluster_intents(domain_intents, result)

        self._deduplicate_variables(loc, result)
        return result

    def _cluster_intents(
        self,
        domain_intents: dict[str, LexIntent],
        result: Stage1Result,
    ) -> None:
        """Clusters Lex intents into CXAS specialist archetypes."""
        intent_to_group: dict[str, str] = {}

        for intent_name, intent in sorted(domain_intents.items()):
            if intent.is_knowledge_intent:
                intent_to_group[intent_name] = "knowledge_agent"
                continue

            corpus = " ".join(
                [
                    re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", intent_name),
                    intent.description,
                    " ".join(intent.sample_utterances[:15]),
                    " ".join(intent.slots.keys()),
                ]
            ).lower()
            words = set(re.findall(r"[a-z0-9]+", corpus))
            name_words = set(
                re.findall(
                    r"[a-z0-9]+",
                    re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", intent_name).lower(),
                )
            )

            best_archetype = "general_support_agent"
            best_score = 0
            for arch_name, arch_info in TEMPLATE_ARCHETYPES.items():
                overlap = len(words & arch_info["keywords"])
                name_overlap = len(name_words & arch_info["keywords"]) * 3
                score = overlap + name_overlap
                if score > best_score:
                    best_score = score
                    best_archetype = arch_name

            intent_to_group[intent_name] = best_archetype

        for intent_name, group_name in sorted(intent_to_group.items()):
            result.grouping_manifest.setdefault(group_name, []).append(
                intent_name
            )

        for group_name, intent_list in result.grouping_manifest.items():
            meta = TEMPLATE_ARCHETYPES.get(group_name)
            if meta:
                result.agent_metadata[group_name] = {
                    "display_name": meta["display_name"],
                    "description": meta["description"],
                    "archetype": group_name,
                }
            else:
                result.agent_metadata[group_name] = {
                    "display_name": "General Customer Support Agent",
                    "description": (
                        f"Specialist agent handling {', '.join(intent_list)}."
                    ),
                    "archetype": "general_support_agent",
                }

    def _deduplicate_variables(
        self, loc: LexLocaleIR, result: Stage1Result
    ) -> None:
        """Deduplicates Lex slots and attributes into <=95 CXAS variables."""
        # Note: 'current_date' is a platform-predefined variable populated at
        # runtime and must NOT be declared in variableDeclarations.
        canonical_vars: dict[str, dict[str, Any]] = {
            "auth_status": {
                "name": "auth_status",
                "description": (
                    "Current caller authentication state "
                    "(authenticated, pending, unauthenticated)."
                ),
                "schema": {
                    "type": "STRING",
                    "description": "Authentication status flag.",
                    "required": [],
                },
                "default": "unauthenticated",
            },
            "customer_id": {
                "name": "customer_id",
                "description": (
                    "Unique customer identifier populated during session "
                    "bootstrap or verification."
                ),
                "schema": {
                    "type": "STRING",
                    "description": "Customer identifier.",
                    "required": [],
                },
                "default": "",
            },
            "user_language": {
                "name": "user_language",
                "description": "Active BCP-47 language code for the session.",
                "schema": {
                    "type": "STRING",
                    "description": "BCP-47 locale string.",
                    "required": [],
                },
                "default": loc.locale_id,
            },
            "mock_mode": {
                "name": "mock_mode",
                "description": (
                    "Enables deterministic offline mock responses in Python "
                    "function tools."
                ),
                "schema": {
                    "type": "BOOLEAN",
                    "description": "True when running in mock/simulator mode.",
                    "required": [],
                },
                "default": True,
            },
            "no_input_counter": {
                "name": "no_input_counter",
                "description": (
                    "Consecutive silence/no-input turn counter managed by "
                    "before_model_callback."
                ),
                "schema": {
                    "type": "INTEGER",
                    "description": "Consecutive no-input count.",
                    "required": [],
                },
                "default": 0,
            },
            "unintelligible_counter": {
                "name": "unintelligible_counter",
                "description": (
                    "Consecutive fallback/unintelligible turn counter."
                ),
                "schema": {
                    "type": "INTEGER",
                    "description": "Consecutive unintelligible count.",
                    "required": [],
                },
                "default": 0,
            },
            "_action_trigger": {
                "name": "_action_trigger",
                "description": (
                    "Deterministic action trigger set by set_session_state "
                    "for before_model_callback."
                ),
                "schema": {
                    "type": "STRING",
                    "description": (
                        "Action trigger name (e.g. escalate_human)."
                    ),
                    "required": [],
                },
                "default": "",
            },
            "escalation_reason": {
                "name": "escalation_reason",
                "description": (
                    "Reason recorded when transferring the caller to a "
                    "human agent."
                ),
                "schema": {
                    "type": "STRING",
                    "description": "Reason for live-agent escalation.",
                    "required": [],
                },
                "default": "",
            },
        }

        for intent_name, intent in sorted(loc.intents.items()):
            for slot_name, slot in sorted(intent.slots.items()):
                raw_snake = to_snake_case(slot_name)
                canonical_name = SEMANTIC_SLOT_ALIASES.get(raw_snake, raw_snake)
                if canonical_name != raw_snake:
                    result.dedup_notes.append(
                        f"Merged slot '{slot_name}' (in {intent_name}) -> "
                        f"canonical variable '{canonical_name}'"
                    )
                result.variable_mapping[slot_name] = canonical_name
                result.variable_mapping[raw_snake] = canonical_name

                slot_type_obj = loc.slot_types.get(slot.slot_type_name)
                schema, default_val = self._slot_to_cxas_schema(
                    slot, slot_type_obj
                )

                if canonical_name not in canonical_vars:
                    desc = (
                        slot.description
                        or f"Captured value for {canonical_name} "
                        f"(from Lex slot {slot_name})."
                    )
                    if slot.obfuscated:
                        desc += " [PII-SENSITIVE: Masked in logs]"
                    canonical_vars[canonical_name] = {
                        "name": canonical_name,
                        "description": desc,
                        "schema": schema,
                        "default": default_val,
                    }

                for sub_name in slot.sub_slots:
                    sub_snake = to_snake_case(sub_name)
                    result.variable_mapping[sub_name] = (
                        f"{canonical_name}.{sub_snake}"
                    )

        for handler in self.bot_ir.lambda_handlers.values():
            attrs = set(
                handler.session_attributes_read
                + handler.session_attributes_written
            )
            for attr in sorted(attrs):
                attr_snake = SEMANTIC_SLOT_ALIASES.get(
                    to_snake_case(attr), to_snake_case(attr)
                )
                result.variable_mapping[attr] = attr_snake
                if (
                    attr_snake not in canonical_vars
                    and len(canonical_vars) < self.MAX_VARIABLES
                ):
                    canonical_vars[attr_snake] = {
                        "name": attr_snake,
                        "description": (
                            f"Session attribute '{attr}' referenced by "
                            f"AWS Lambda handler '{handler.name}'."
                        ),
                        "schema": {
                            "type": "STRING",
                            "description": f"Session attribute {attr_snake}.",
                            "required": [],
                        },
                        "default": "",
                    }

        for cflow in self.bot_ir.connect_flows:
            for attr, val in (cflow.get("attributes_set") or {}).items():
                attr_snake = to_snake_case(attr)
                result.variable_mapping[attr] = attr_snake
                if (
                    attr_snake not in canonical_vars
                    and len(canonical_vars) < self.MAX_VARIABLES
                ):
                    canonical_vars[attr_snake] = {
                        "name": attr_snake,
                        "description": (
                            f"Pre-call attribute '{attr}' set by Amazon "
                            "Connect contact flow."
                        ),
                        "schema": {
                            "type": "STRING",
                            "description": f"Connect attribute {attr_snake}.",
                            "required": [],
                        },
                        "default": str(val),
                    }

        all_var_items = list(canonical_vars.values())
        if len(all_var_items) > self.MAX_VARIABLES:
            overflow = all_var_items[self.MAX_VARIABLES - 1 :]
            kept = all_var_items[: self.MAX_VARIABLES - 1]
            props = {
                item["name"]: {
                    "type": "STRING",
                    "description": item["description"],
                }
                for item in overflow
            }
            kept.append(
                {
                    "name": "extended_slot_context",
                    "description": (
                        "Consolidated overflow slot bundle to stay under "
                        "the 95-variable cap."
                    ),
                    "schema": {
                        "type": "OBJECT",
                        "description": "Bundled slot properties.",
                        "properties": props,
                        "required": [],
                    },
                    "default": {},
                }
            )
            all_var_items = kept
            result.dedup_notes.append(
                f"Consolidated {len(overflow)} overflow variables into "
                "'extended_slot_context' OBJECT schema (<=95 cap)."
            )

        result.variable_declarations = all_var_items

    def _slot_to_cxas_schema(
        self, slot: LexSlot, slot_type: LexSlotType | None
    ) -> tuple[dict[str, Any], Any]:
        """Maps a LexSlot and LexSlotType into a CXAS variable schema."""
        st_name = (slot.slot_type_name or "").upper()
        parent_sig = (
            (slot_type.parent_signature if slot_type else "") or ""
        ).upper()

        if (
            "COMPOSITE" in st_name
            or "COMPOSITE" in parent_sig
            or slot.sub_slots
            or (slot_type and slot_type.sub_slots)
        ):
            props: dict[str, Any] = {}
            for sub_name in slot.sub_slots:
                props[to_snake_case(sub_name)] = {
                    "type": "STRING",
                    "description": f"Sub-slot {sub_name}",
                    "required": [],
                }
            if slot_type and slot_type.sub_slots:
                for sub_def in slot_type.sub_slots:
                    s_key = to_snake_case(sub_def.get("name", "field"))
                    props.setdefault(
                        s_key,
                        {
                            "type": "STRING",
                            "description": f"Composite field {s_key}",
                            "required": [],
                        },
                    )
            if not props:
                props = {
                    "street": {
                        "type": "STRING",
                        "description": "Street address",
                        "required": [],
                    },
                    "city": {
                        "type": "STRING",
                        "description": "City",
                        "required": [],
                    },
                    "zip_code": {
                        "type": "STRING",
                        "description": "ZIP or postal code",
                        "required": [],
                    },
                }
            return (
                {
                    "type": "OBJECT",
                    "description": (
                        slot.description or f"Composite object for {slot.name}."
                    ),
                    "properties": props,
                    "required": [],
                },
                {},
            )

        if slot.is_list:
            return (
                {
                    "type": "ARRAY",
                    "description": (
                        slot.description or f"List of values for {slot.name}."
                    ),
                    "items": {
                        "type": "STRING",
                        "description": "Item value",
                        "required": [],
                    },
                    "required": [],
                },
                [],
            )

        if any(
            k in st_name or k in parent_sig
            for k in ("NUMBER", "DECIMAL", "CURRENCY")
        ):
            default_num = (
                float(slot.default_value)
                if slot.default_value
                and slot.default_value.replace(".", "").isdigit()
                else 0.0
            )
            return (
                {
                    "type": "NUMBER",
                    "description": (
                        slot.description or f"Numeric value for {slot.name}."
                    ),
                    "required": [],
                },
                default_num,
            )

        if "BOOLEAN" in st_name or "CONFIRMATION" in st_name:
            return (
                {
                    "type": "BOOLEAN",
                    "description": (
                        slot.description or f"Boolean flag for {slot.name}."
                    ),
                    "required": [],
                },
                False,
            )

        schema: dict[str, Any] = {
            "type": "STRING",
            "description": slot.description or f"String value for {slot.name}.",
            "required": [],
        }
        if (
            slot_type
            and slot_type.values
            and slot_type.resolution_strategy == "TOP_RESOLUTION"
        ):
            enum_vals = [
                v.sample_value for v in slot_type.values if v.sample_value
            ]
            if enum_vals:
                schema["enum"] = enum_vals

        return schema, (
            slot.default_value if slot.default_value is not None else ""
        )
