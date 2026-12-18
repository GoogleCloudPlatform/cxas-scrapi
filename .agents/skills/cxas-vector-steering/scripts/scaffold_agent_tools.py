# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0

"""Vector Steering Agent Scaffolder for CXAS SCRAPI (GECX / CES) and Google ADK.

Compiles `vector_steering.yaml` + `intents_catalog.yaml` into CES-schema-compliant:
  1. OpenAPI Toolset (`toolsets/<toolset_name>/`) with `$env_var` + `environment.json`
  2. Python Tool Wrapper (`tools/<classifier_tool_name>/`) with tenant isolation
  3. Anti-Hallucination Intent Setter (`tools/<update_intent_tool_name>/`)
  4. Steering Sub-Agent XML instruction (`steering_instruction_<modality>.txt`)
  5. `variable_declarations_snippet.json` (plus optional merge into `app.json`)
  6. Tool test suite YAML (`vector_steering_tool_tests.yaml`) for `cxas test-tools`
"""

from __future__ import annotations

import argparse
import json
import os
import pprint
import sys
import uuid
from pathlib import Path
from typing import Any

import yaml
from jinja2 import Environment, FileSystemLoader

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from config_loader import (  # noqa: E402
    DEFAULT_EXAMPLE_CONFIG,
    RESOURCES_DIR,
    IntentSpec,
    VectorSteeringConfig,
    discover_gecx_workspace_config,
    load_corpus_dataframe,
    load_intents_catalog,
    load_vector_steering_config,
    resolve_safe_path,
)


def _deterministic_uuid(namespace_key: str) -> str:
    return str(
        uuid.uuid5(uuid.NAMESPACE_DNS, f"vector_steering.ces.{namespace_key}")
    )


def build_openapi_schema_yaml(
    cfg: VectorSteeringConfig, server_url: str
) -> str:
    op_id = cfg.agent_integration["operation_id"]
    schema_obj: dict[str, Any] = {
        "openapi": "3.0.3",
        "info": {
            "title": "Vector Steering Vector Intent Classifier API",
            "version": "1.0.0",
            "description": (
                "Two-Tower Hybrid Vector Search intent classification "
                "microservice backed by Vertex AI Vector Search."
            ),
        },
        "servers": [
            {
                "url": server_url,
                "description": "Vector Steering Cloud Run / Gen2 Cloud Function Endpoint",
            }
        ],
        "paths": {
            "/classify": {
                "post": {
                    "summary": "Classify User Utterance via Vector Search",
                    "description": (
                        "Embeds user query and retrieves calibrated cosine "
                        "nearest-neighbor intents."
                    ),
                    "operationId": op_id,
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {
                                        "query": {
                                            "type": "string",
                                            "description": "Clean user utterance.",
                                        },
                                        "mode": {
                                            "type": "string",
                                            "description": "Mode ('multi' or 'single').",
                                        },
                                        "tenant_id": {
                                            "type": "string",
                                            "description": "Optional tenant ID.",
                                        },
                                        "session_id": {
                                            "type": "string",
                                            "description": "Optional session ID.",
                                        },
                                    },
                                    "required": ["query"],
                                }
                            }
                        },
                    },
                    "responses": {
                        "200": {
                            "description": "Structured classification response",
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "type": "object",
                                        "properties": {
                                            "intent": {"type": "string"},
                                            "confidence_score": {
                                                "type": "number",
                                                "format": "float",
                                            },
                                            "is_match_found": {
                                                "type": "boolean"
                                            },
                                            "requires_disambiguation": {
                                                "type": "boolean"
                                            },
                                            "disambiguation_delta": {
                                                "type": "number",
                                                "format": "float",
                                            },
                                            "top_matches": {
                                                "type": "array",
                                                "items": {
                                                    "type": "object",
                                                    "properties": {
                                                        "intent": {
                                                            "type": "string"
                                                        },
                                                        "confidence": {
                                                            "type": "number",
                                                            "format": "float",
                                                        },
                                                    },
                                                },
                                            },
                                        },
                                    }
                                }
                            },
                        },
                        "500": {"description": "Internal Server Error"},
                    },
                }
            }
        },
    }
    return yaml.safe_dump(schema_obj, sort_keys=False)


def build_intent_classifier_code(
    cfg: VectorSteeringConfig, catalog: dict[str, IntentSpec]
) -> str:
    fn_name = cfg.agent_integration["classifier_tool_name"]
    toolset_call = (
        f"{cfg.agent_integration['toolset_name']}_"
        f"{cfg.agent_integration['operation_id']}"
    )
    intent_var = cfg.agent_integration["intent_variable"]
    tenant_var = cfg.agent_integration["tenant_variable"]
    transfer_flag_var = cfg.agent_integration["agent_transfer_flag_variable"]
    transfer_reason_var = cfg.agent_integration[
        "agent_transfer_reason_variable"
    ]

    descriptions = {k: v.description for k, v in sorted(catalog.items())}
    allowed_tenants = {
        k: v.allowed_tenants
        for k, v in sorted(catalog.items())
        if v.allowed_tenants
    }
    excluded_tenants = {
        k: v.excluded_tenants
        for k, v in sorted(catalog.items())
        if v.excluded_tenants
    }
    suppressed_by_agent: dict[str, list[str]] = {}
    for intent_id, spec in sorted(catalog.items()):
        for agent_name in spec.suppress_in_agents:
            suppressed_by_agent.setdefault(agent_name, []).append(intent_id)

    return f'''from typing import Any

INTENT_DESCRIPTIONS: dict[str, str] = {pprint.pformat(descriptions, width=88, sort_dicts=True)}

INTENT_ALLOWED_TENANTS: dict[str, list[str]] = {pprint.pformat(allowed_tenants, width=88, sort_dicts=True)}

INTENT_EXCLUDED_TENANTS: dict[str, list[str]] = {pprint.pformat(excluded_tenants, width=88, sort_dicts=True)}

SUPPRESSED_INTENTS_BY_AGENT: dict[str, list[str]] = {pprint.pformat(suppressed_by_agent, width=88, sort_dicts=True)}

SIMILARITY_THRESHOLD: float = {cfg.similarity_threshold}
DISAMBIGUATION_DELTA: float = {cfg.disambiguation_delta}
SECONDARY_MATCH_FLOOR_OFFSET: float = {cfg.secondary_match_floor_offset}
SINGLE_MODE_MIN_CONFIDENCE: float = {cfg.single_mode_min_confidence}


def {fn_name}(query: str = "") -> dict[str, Any]:
    """Classifies customer utterances via Vector Steering Vertex AI Vector Search.

    Args:
        query (str): Clean user utterance or rephrased single-sentence query.

    Returns:
        dict[str, Any]: Classification result containing `intent`, `top_matches`
        with `intent_description`, `processed_action`, and `agent_action`.
    """
    clean_query = str(query or "").strip()
    if not clean_query:
        return {{
            "intent": "unknown",
            "confidence_score": 0.0,
            "is_match_found": False,
            "requires_disambiguation": False,
            "top_matches": [],
            "processed_action": "NO_MATCH",
            "agent_action": "EMPTY_QUERY: Ask the customer how you can assist today.",
        }}

    try:
        zd_state = context.variables.get("_vector_steering_state")
        if not isinstance(zd_state, dict):
            zd_state = {{}}
        else:
            zd_state = dict(zd_state)

        mode = str(zd_state.get("mode") or "").strip().lower()
        active_tenant = str(context.variables.get({tenant_var!r}, "") or "").strip().lower()
        session_id = str(getattr(context, "session_id", "") or "").strip()

        payload: dict[str, Any] = {{"query": clean_query}}
        if mode in ("single", "multi"):
            payload["mode"] = mode
        if active_tenant:
            payload["tenant_id"] = active_tenant
        if session_id:
            payload["session_id"] = session_id

        zd_state["last_query"] = clean_query
        res = tools.{toolset_call}(payload)
        try:
            data = res.json()
        except AttributeError:
            data = res

        if not isinstance(data, dict):
            data = {{}}

        if data.get("status") == "error" or "error" in data or data.get("errorCode") == "INTERNAL":
            err_detail = str(data.get("error_code") or data.get("error") or "UPSTREAM_API_ERROR")
            context.variables[{intent_var!r}] = ""
            zd_state["mode"] = ""
            zd_state["previous_top_intents"] = []
            context.variables["_vector_steering_state"] = zd_state
            return {{
                "intent": "unknown",
                "confidence_score": 0.0,
                "is_match_found": False,
                "requires_disambiguation": False,
                "top_matches": [],
                "processed_action": "ERROR_FALLBACK",
                "agent_action": f"INTENT_CLASSIFICATION_API_ERROR ({{err_detail}}): Ask user to clarify.",
            }}

        calling_agent = str(getattr(context, "agent_name", "") or "")
        suppressed_for_agent = set(SUPPRESSED_INTENTS_BY_AGENT.get(calling_agent, []))

        raw_matches = data.get("top_matches") or []
        filtered_matches: list[dict[str, Any]] = []
        any_filtered = False
        for match in raw_matches:
            if not isinstance(match, dict):
                any_filtered = True
                continue
            m_intent = str(match.get("intent") or "").strip()
            if not m_intent or m_intent in suppressed_for_agent:
                any_filtered = True
                continue
            if not _is_intent_allowed_for_tenant(m_intent, active_tenant):
                any_filtered = True
                continue
            enriched = dict(match)
            enriched["intent_description"] = INTENT_DESCRIPTIONS.get(m_intent, "")
            filtered_matches.append(enriched)

        data["top_matches"] = filtered_matches

        resolved_intent = str(data.get("intent") or "unknown").strip()
        if resolved_intent != "unknown" and (
            resolved_intent in suppressed_for_agent
            or not _is_intent_allowed_for_tenant(resolved_intent, active_tenant)
        ):
            any_filtered = True
            resolved_intent = "unknown"
            data["intent"] = "unknown"

        if not filtered_matches:
            resolved_intent = "unknown"
            data["intent"] = "unknown"
            data["confidence_score"] = 0.0
            data["is_match_found"] = False
            data["requires_disambiguation"] = False
        elif any_filtered:
            best_conf = float(filtered_matches[0].get("confidence", 0.0))
            is_match = best_conf >= SIMILARITY_THRESHOLD
            needs_disambig = False
            if is_match and len(filtered_matches) > 1:
                second_conf = float(filtered_matches[1].get("confidence", 0.0))
                score_diff = round(best_conf - second_conf, 4)
                second_floor = max(0.0, SIMILARITY_THRESHOLD - SECONDARY_MATCH_FLOOR_OFFSET)
                data["disambiguation_delta"] = score_diff
                if score_diff < DISAMBIGUATION_DELTA and second_conf >= second_floor:
                    needs_disambig = True
            data["confidence_score"] = best_conf
            data["is_match_found"] = is_match
            data["requires_disambiguation"] = needs_disambig
            if is_match and not needs_disambig:
                resolved_intent = str(filtered_matches[0]["intent"])
                data["intent"] = resolved_intent
            else:
                resolved_intent = "unknown"
                data["intent"] = "unknown"

        if mode == "single":
            prior_candidates = set(zd_state.get("previous_top_intents") or [])
            chosen_match = None
            for m in filtered_matches:
                if m["intent"] in prior_candidates and float(m.get("confidence", 0.0)) >= SINGLE_MODE_MIN_CONFIDENCE:
                    chosen_match = m
                    break
            if chosen_match is None and filtered_matches:
                if float(filtered_matches[0].get("confidence", 0.0)) >= SINGLE_MODE_MIN_CONFIDENCE:
                    chosen_match = filtered_matches[0]

            if chosen_match is not None:
                resolved_intent = str(chosen_match["intent"])
                context.variables[{intent_var!r}] = resolved_intent
                zd_state["no_match_count"] = 0
                data["intent"] = resolved_intent
                data["confidence_score"] = float(chosen_match.get("confidence", 0.0))
                data["is_match_found"] = True
                data["requires_disambiguation"] = False
                data["processed_action"] = "INTENT_SET"
                data["agent_action"] = f"INTENT_SET: Call update_intent with '{{resolved_intent}}'."
            else:
                context.variables[{intent_var!r}] = ""
                zd_state["no_match_count"] = int(zd_state.get("no_match_count", 0)) + 1
                data["intent"] = "unknown"
                data["is_match_found"] = False
                data["requires_disambiguation"] = False
                data["processed_action"] = "NO_MATCH"
                data["agent_action"] = "NO_MATCH: Ask the customer to clarify their request."

            zd_state["mode"] = ""
            zd_state["previous_top_intents"] = []
        else:
            is_match = bool(data.get("is_match_found", False))
            needs_disambig = bool(data.get("requires_disambiguation", False))

            if is_match and not needs_disambig and resolved_intent and resolved_intent != "unknown":
                context.variables[{intent_var!r}] = resolved_intent
                zd_state["no_match_count"] = 0
                zd_state["mode"] = ""
                zd_state["previous_top_intents"] = []
                data["processed_action"] = "INTENT_SET"
                data["agent_action"] = f"INTENT_SET: Call update_intent with '{{resolved_intent}}'."
            elif needs_disambig and filtered_matches:
                context.variables[{intent_var!r}] = ""
                zd_state["mode"] = "single"
                zd_state["previous_top_intents"] = [str(m["intent"]) for m in filtered_matches]
                data["processed_action"] = "DISAMBIGUATION_REQUIRED"
                data["agent_action"] = (
                    "DISAMBIGUATION_REQUIRED: Inspect candidate intent_description values "
                    "in top_matches and select via update_intent or ask one concise question."
                )
            else:
                context.variables[{intent_var!r}] = ""
                zd_state["mode"] = ""
                zd_state["previous_top_intents"] = []
                zd_state["no_match_count"] = int(zd_state.get("no_match_count", 0)) + 1
                data["processed_action"] = "NO_MATCH"
                data["agent_action"] = "NO_MATCH: Ask the customer to rephrase their request."

        final_intent = str(data.get("intent") or "unknown")
        data["intent_description"] = INTENT_DESCRIPTIONS.get(final_intent, "") if final_intent != "unknown" else ""
        context.variables["_vector_steering_state"] = zd_state
        return data

    except Exception as exc:
        print(f"Vector Steering {fn_name} unexpected error: {{exc}}")
        context.variables[{intent_var!r}] = ""
        context.variables[{transfer_flag_var!r}] = True
        context.variables[{transfer_reason_var!r}] = "Intent Classifier Runtime Error"
        return {{
            "status": "error",
            "intent": "unknown",
            "confidence_score": 0.0,
            "is_match_found": False,
            "requires_disambiguation": False,
            "top_matches": [],
            "processed_action": "ERROR_FALLBACK",
            "agent_action": "ERROR_FALLBACK: Apologize briefly and ask the customer to repeat.",
        }}


def _is_intent_allowed_for_tenant(intent_id: str, active_tenant: str) -> bool:
    if not intent_id:
        return False
    allowed = INTENT_ALLOWED_TENANTS.get(intent_id)
    if allowed and (not active_tenant or active_tenant not in allowed):
        return False
    excluded = INTENT_EXCLUDED_TENANTS.get(intent_id)
    if excluded and active_tenant and active_tenant in excluded:
        return False
    return True
'''


def build_update_intent_code(
    cfg: VectorSteeringConfig,
    catalog: dict[str, IntentSpec],
    valid_intents: list[str],
) -> str:
    fn_name = cfg.agent_integration["update_intent_tool_name"]
    intent_var = cfg.agent_integration["intent_variable"]
    tenant_var = cfg.agent_integration["tenant_variable"]
    sorted_intents = sorted(set(valid_intents))
    allowed_tenants = {
        k: v.allowed_tenants
        for k, v in sorted(catalog.items())
        if v.allowed_tenants
    }
    excluded_tenants = {
        k: v.excluded_tenants
        for k, v in sorted(catalog.items())
        if v.excluded_tenants
    }
    suppressed_by_agent: dict[str, list[str]] = {}
    for intent_id, spec in sorted(catalog.items()):
        for agent_name in spec.suppress_in_agents:
            suppressed_by_agent.setdefault(agent_name, []).append(intent_id)

    return f'''from typing import Any

VALID_INTENTS: set[str] = {pprint.pformat(set(sorted_intents), width=88)}

INTENT_ALLOWED_TENANTS: dict[str, list[str]] = {pprint.pformat(allowed_tenants, width=88, sort_dicts=True)}

INTENT_EXCLUDED_TENANTS: dict[str, list[str]] = {pprint.pformat(excluded_tenants, width=88, sort_dicts=True)}

SUPPRESSED_INTENTS_BY_AGENT: dict[str, list[str]] = {pprint.pformat(suppressed_by_agent, width=88, sort_dicts=True)}


def {fn_name}({intent_var}: str = "") -> dict[str, Any]:
    """Updates `{intent_var}` with strict allowlist & tenant/agent validation.

    Args:
        {intent_var} (str): Canonical intent identifier from `top_matches`.

    Returns:
        dict[str, Any]: Structured status dictionary containing `agent_action`.
    """
    try:
        cleaned = str({intent_var} or "").strip()
        zd_state = context.variables.get("_vector_steering_state")
        if not isinstance(zd_state, dict):
            zd_state = {{}}
        else:
            zd_state = dict(zd_state)

        if not cleaned or cleaned.lower() in ("null", "none"):
            context.variables[{intent_var!r}] = ""
            zd_state["mode"] = ""
            zd_state["previous_top_intents"] = []
            context.variables["_vector_steering_state"] = zd_state
            return {{
                "status": "success",
                "message": "{intent_var} reset.",
                "agent_action": "INTENT_RESET_COMPLETE",
            }}

        if cleaned not in VALID_INTENTS:
            return {{
                "status": "rejected",
                "message": f"Intent '{{cleaned}}' is not in VALID_INTENTS.",
                "agent_action": (
                    f"INVALID_INTENT_REJECTED: '{{cleaned}}' is not a valid canonical intent. "
                    "Only pass exact intent strings returned in top_matches."
                ),
            }}

        active_tenant = str(context.variables.get({tenant_var!r}, "") or "").strip().lower()
        calling_agent = str(getattr(context, "agent_name", "") or "")
        suppressed_for_agent = set(SUPPRESSED_INTENTS_BY_AGENT.get(calling_agent, []))
        if cleaned in suppressed_for_agent or not _is_intent_allowed_for_tenant(cleaned, active_tenant):
            return {{
                "status": "rejected",
                "message": f"Intent '{{cleaned}}' is not permitted for the active tenant or agent.",
                "agent_action": (
                    f"INTENT_ACCESS_DENIED: '{{cleaned}}' is not available for this caller. "
                    "Ask the customer how else you can help."
                ),
            }}

        context.variables[{intent_var!r}] = cleaned
        zd_state["mode"] = ""
        zd_state["previous_top_intents"] = []
        zd_state["no_match_count"] = 0
        context.variables["_vector_steering_state"] = zd_state

        return {{
            "status": "success",
            "intent": cleaned,
            "message": f"{intent_var} set to '{{cleaned}}'.",
            "agent_action": f"INTENT_UPDATED: {intent_var} is now '{{cleaned}}'.",
        }}
    except Exception as exc:
        print(f"Error in {fn_name}: {{exc}}")
        return {{
            "status": "error",
            "agent_action": "UPDATE_INTENT_ERROR: Retry or ask the user to confirm.",
        }}


def _is_intent_allowed_for_tenant(intent_id: str, active_tenant: str) -> bool:
    if not intent_id:
        return False
    allowed = INTENT_ALLOWED_TENANTS.get(intent_id)
    if allowed and (not active_tenant or active_tenant not in allowed):
        return False
    excluded = INTENT_EXCLUDED_TENANTS.get(intent_id)
    if excluded and active_tenant and active_tenant in excluded:
        return False
    return True
'''


def build_variable_declarations(
    cfg: VectorSteeringConfig,
) -> list[dict[str, Any]]:
    return [
        {
            "name": cfg.agent_integration["intent_variable"],
            "description": "Canonical customer intent resolved via Vector Steering vector router",
            "schema": {"type": "STRING", "default": ""},
        },
        {
            "name": cfg.agent_integration["tenant_variable"],
            "description": "Active tenant, brand, or customer tier identifier",
            "schema": {"type": "STRING", "default": ""},
        },
        {
            "name": cfg.agent_integration["agent_transfer_flag_variable"],
            "description": "Indicates whether live agent escalation has been triggered",
            "schema": {"type": "BOOLEAN", "default": False},
        },
        {
            "name": cfg.agent_integration["agent_transfer_reason_variable"],
            "description": "Diagnostic reason for live agent transfer",
            "schema": {"type": "STRING", "default": ""},
        },
        {
            "name": "_vector_steering_state",
            "description": "Structured Vector Steering disambiguation and retry tracking state",
            "schema": {
                "type": "OBJECT",
                "properties": {
                    "mode": {"type": "STRING"},
                    "last_query": {"type": "STRING"},
                    "previous_top_intents": {
                        "type": "ARRAY",
                        "items": {"type": "STRING"},
                    },
                    "no_match_count": {"type": "NUMBER"},
                    "last_callback_query": {"type": "STRING"},
                    "last_callback_result": {"type": "OBJECT"},
                },
            },
        },
    ]


def build_tool_tests_yaml(
    cfg: VectorSteeringConfig,
    sample_intent: str,
    *,
    restricted_intent: str | None = None,
) -> str:
    update_fn = cfg.agent_integration["update_intent_tool_name"]
    intent_var = cfg.agent_integration["intent_variable"]
    tenant_var = cfg.agent_integration["tenant_variable"]
    tests: list[dict[str, Any]] = [
        {
            "name": "update_intent_accepts_valid_canonical_intent",
            "tool": update_fn,
            "args": {intent_var: sample_intent},
            "expectations": {
                "response": [
                    {
                        "path": "$.result.status",
                        "operator": "equals",
                        "value": "success",
                    },
                    {
                        "path": "$.result.intent",
                        "operator": "equals",
                        "value": sample_intent,
                    },
                ],
                "variables": [
                    {
                        "path": f"$.{intent_var}",
                        "operator": "equals",
                        "value": sample_intent,
                    }
                ],
            },
        },
        {
            "name": "update_intent_rejects_hallucinated_intent",
            "tool": update_fn,
            "args": {intent_var: "invented_hallucinated_intent_xyz"},
            "expectations": {
                "response": [
                    {
                        "path": "$.result.status",
                        "operator": "equals",
                        "value": "rejected",
                    }
                ]
            },
        },
    ]
    if restricted_intent:
        tests.append(
            {
                "name": "update_intent_rejects_disallowed_tenant_intent",
                "tool": update_fn,
                "args": {intent_var: restricted_intent},
                "variables": {tenant_var: "unauthorized_tenant"},
                "expectations": {
                    "response": [
                        {
                            "path": "$.result.status",
                            "operator": "equals",
                            "value": "rejected",
                        }
                    ]
                },
            }
        )
    return yaml.safe_dump({"tests": tests}, sort_keys=False)


ALLOWED_ROUTING_MODES = (
    "auto",
    "callback_fast_route",
    "callback_inject",
    "tool_call",
)


def resolve_routing_mode(
    routing_mode: str, catalog: dict[str, IntentSpec]
) -> str:
    """Resolves `'auto'` to the lowest-latency callback mode for the catalog."""
    if routing_mode not in ALLOWED_ROUTING_MODES:
        raise ValueError(
            f"Unsupported routing_mode '{routing_mode}'. "
            f"Expected one of {ALLOWED_ROUTING_MODES}."
        )
    if routing_mode != "auto":
        return routing_mode
    has_targets = any(bool(spec.target_agent) for spec in catalog.values())
    return "callback_fast_route" if has_targets else "callback_inject"


def build_turn_evals_yaml(
    cfg: VectorSteeringConfig,
    catalog: dict[str, IntentSpec],
    *,
    max_cases: int = 25,
) -> str:
    """Builds a starter `cxas-scrapi` TurnEvals YAML suite from the intent catalog."""
    intent_var = cfg.agent_integration["intent_variable"]
    update_fn = cfg.agent_integration["update_intent_tool_name"]
    sample_phrases: dict[str, str] = {}
    if cfg.corpus_csv and os.path.exists(cfg.corpus_csv):
        df = load_corpus_dataframe(cfg.corpus_csv).dropna(
            subset=["intent", "phrase"]
        )
        for _, row in df.iterrows():
            intent_id = str(row["intent"]).strip()
            if intent_id not in sample_phrases:
                sample_phrases[intent_id] = str(row["phrase"]).strip()

    conversations: list[dict[str, Any]] = []
    for intent_id, spec in list(sorted(catalog.items()))[:max_cases]:
        utterance = sample_phrases.get(intent_id) or (
            f"I need help with {intent_id.replace('_', ' ')}"
        )
        expectations: list[dict[str, Any]]
        if spec.target_agent:
            expectations = [
                {"type": "agent_transfer", "value": spec.target_agent}
            ]
        else:
            expectations = [
                {"type": "tool_called", "value": update_fn},
                {"type": "tool_input", "value": {intent_var: intent_id}},
            ]
        case: dict[str, Any] = {
            "conversation": f"Route {intent_id}",
            "user": utterance,
            "expectations": expectations,
        }
        if spec.allowed_tenants:
            case["variables"] = {
                cfg.agent_integration["tenant_variable"]: spec.allowed_tenants[
                    0
                ]
            }
        conversations.append(case)

    conversations.append(
        {
            "conversation": "Out-of-domain safe rejection",
            "user": "What is the weather forecast on Mars tomorrow",
            "expectations": [{"type": "no_tools_called", "value": None}],
        }
    )

    payload = {
        "config": {"modality": "TEXT"},
        "conversations": conversations,
    }
    return yaml.safe_dump(payload, sort_keys=False)


def render_steering_instruction(
    cfg: VectorSteeringConfig,
    modality: str = "voice",
    routing_mode: str = "tool_call",
) -> str:
    templates_dir = RESOURCES_DIR / "templates"
    env = Environment(
        loader=FileSystemLoader(str(templates_dir)),
        autoescape=False,
        keep_trailing_newline=True,
    )
    if routing_mode in ("callback_inject", "callback_fast_route"):
        template_name = "steering_agent_callback.xml.j2"
    else:
        template_name = (
            "steering_agent_voice.xml.j2"
            if modality == "voice"
            else "steering_agent_chat.xml.j2"
        )
    template = env.get_template(template_name)
    return template.render(
        project_name=cfg.project_name,
        modality=modality,
        classifier_tool_name=cfg.agent_integration["classifier_tool_name"],
        update_intent_tool_name=cfg.agent_integration[
            "update_intent_tool_name"
        ],
        intent_variable=cfg.agent_integration["intent_variable"],
    )


def build_before_model_callback_code(
    cfg: VectorSteeringConfig,
    catalog: dict[str, IntentSpec],
    *,
    fast_route: bool = False,
) -> str:
    """Generates a CES `before_model_callback` for single-pass or zero-LLM fast routing."""
    cls_tool_name = cfg.agent_integration["classifier_tool_name"]
    toolset_name = cfg.agent_integration["toolset_name"]
    op_id = cfg.agent_integration["operation_id"]
    raw_openapi_tool_name = f"{toolset_name}_{op_id}"
    intent_var = cfg.agent_integration["intent_variable"]
    target_agents = {
        k: v.target_agent for k, v in sorted(catalog.items()) if v.target_agent
    }
    mode_label = (
        "callback_fast_route (0-LLM fast transfer + 1-LLM disambiguation)"
        if fast_route
        else "callback_inject (single-pass Top-3 candidate injection)"
    )

    return f'''"""Auto-generated CXAS Vector Steering before_model_callback ({mode_label}).

Eliminates the extra LLM tool-call round-trip by invoking `{cls_tool_name}`
directly inside `before_model_callback`, hiding `{cls_tool_name}` and the raw
OpenAPI toolset operation `{raw_openapi_tool_name}` from the model, and either
transferring immediately via `Part.from_agent_transfer` (when
`FAST_ROUTE_ENABLED` is True and a confident match maps to a target sub-agent)
or injecting only the Top-3 contrastive candidates into `system_instruction`.
"""

from typing import Optional

FAST_ROUTE_ENABLED: bool = {fast_route!r}
INTENT_TARGET_AGENTS: dict[str, str] = {pprint.pformat(target_agents, width=88, sort_dicts=True)}
_HIDDEN_TOOL_NAMES: tuple[str, ...] = ("{cls_tool_name}", "{raw_openapi_tool_name}")

_SKIP_EVENTS = ("<event>session start</event>",)


def _extract_latest_user_text(callback_context: CallbackContext) -> str:
    """Reads the latest user text or ASR transcript from CES callback_context."""
    try:
        parts = callback_context.get_last_user_input() or []
    except Exception:
        parts = []
    chunks: list[str] = []
    for part in parts:
        text = None
        if hasattr(part, "text_or_transcript"):
            text = part.text_or_transcript()
        elif hasattr(part, "text"):
            text = part.text
        if text:
            chunks.append(str(text).strip())
    return " ".join(c for c in chunks if c).strip()


def _hide_classifier_tools(llm_request: LlmRequest) -> None:
    """Hides vector retrieval tools (and raw agent transfers when deterministically routed)."""
    config = getattr(llm_request, "config", None)
    if not config or not getattr(config, "tools", None) or not hasattr(config, "hide_tool"):
        return
    excluded = set(getattr(config, "excluded_tools", None) or [])
    for tool_name in _HIDDEN_TOOL_NAMES:
        if tool_name not in excluded:
            config.hide_tool(tool_name)
    for tool_group in config.tools:
        for func_decl in getattr(tool_group, "function_declarations", None) or []:
            f_name = getattr(func_decl, "name", "") or ""
            if not f_name or f_name in excluded:
                continue
            is_raw_transfer = bool(INTENT_TARGET_AGENTS) and (
                f_name == "transfer_to_agent" or f_name.startswith("transfer_to_")
            )
            if (
                f_name in _HIDDEN_TOOL_NAMES
                or f_name.startswith("{toolset_name}")
                or is_raw_transfer
            ):
                config.hide_tool(f_name)


def _append_candidates_to_instruction(
    llm_request: LlmRequest, result: dict
) -> None:
    """Injects compact Top-3 vector candidates directly into `system_instruction`."""
    config = getattr(llm_request, "config", None)
    sys_instr = getattr(config, "system_instruction", None)
    parts = getattr(sys_instr, "parts", None)
    if not parts:
        return

    action = str(result.get("processed_action") or "NO_MATCH")
    resolved = str(result.get("intent") or "unknown")
    top_matches = result.get("top_matches") or []

    lines = [
        "",
        "<vector_steering_candidates>",
        f"processed_action: {{action}}",
        f"resolved_intent: {{resolved}}",
    ]
    for item in top_matches[:3]:
        i_name = item.get("intent", "")
        conf = item.get("confidence", 0.0)
        desc = item.get("intent_description", "")
        target_ag = INTENT_TARGET_AGENTS.get(i_name, "")
        target_suffix = f" | target_agent={{target_ag}}" if target_ag else ""
        lines.append(f"- {{i_name}} (confidence={{conf}}{{target_suffix}}): {{desc}}")
    lines.append("</vector_steering_candidates>")
    block = "\\n".join(lines)

    current_text = str(getattr(parts[0], "text", "") or "")
    if "<vector_steering_candidates>" in current_text:
        current_text = current_text.split("<vector_steering_candidates>")[0].rstrip()
    parts[0].text = current_text + block


def _is_post_tool_followup(llm_request: LlmRequest) -> bool:
    """Returns True when llm_request is a post-tool follow-up pass on the same turn."""
    contents = getattr(llm_request, "contents", None)
    if not contents:
        return False
    last_msg = contents[-1]
    parts = getattr(last_msg, "parts", None) or []
    for part in parts:
        if getattr(part, "function_response", None) is not None:
            return True
    return str(getattr(last_msg, "role", "") or "").lower() == "tool"


def before_model_callback(
    callback_context: CallbackContext, llm_request: LlmRequest
) -> Optional[LlmResponse]:
    """Runs vector retrieval pre-model to eliminate extra tool-call round-trips."""
    _hide_classifier_tools(llm_request)

    user_text = _extract_latest_user_text(callback_context)
    if not user_text or user_text.lower() in _SKIP_EVENTS:
        return None
    if user_text.startswith("<context>") and user_text.endswith("</context>"):
        return None

    state = callback_context.state
    zd_state = state.get("_vector_steering_state")
    if not isinstance(zd_state, dict):
        zd_state = {{}}
    else:
        zd_state = dict(zd_state)

    # Only reuse cached results on post-tool follow-up model passes within the
    # same turn (preventing stale cache hits when a user repeats text on a new turn).
    cached_query = zd_state.get("last_callback_query")
    cached_result = zd_state.get("last_callback_result")
    has_contents = bool(getattr(llm_request, "contents", None))
    is_same_turn_followup = (
        _is_post_tool_followup(llm_request) if has_contents else True
    )
    if (
        is_same_turn_followup
        and cached_query == user_text
        and isinstance(cached_result, dict)
    ):
        # Once update_intent resolves a canonical intent (in either callback_fast_route
        # or callback_inject), transfer deterministically to avoid an extra steering LLM call!
        current_intent = str(state.get({intent_var!r}) or "").strip()
        if current_intent and current_intent != "unknown":
            target_agent = INTENT_TARGET_AGENTS.get(current_intent)
            if target_agent:
                zd_state["last_callback_query"] = ""
                zd_state["last_callback_result"] = {{}}
                state["_vector_steering_state"] = zd_state
                return LlmResponse.from_parts(
                    parts=[Part.from_agent_transfer(agent=target_agent)]
                )
        _append_candidates_to_instruction(llm_request, cached_result)
        return None

    # Fresh user utterance: clear stale Intent before invoking vector lookup
    # while preserving `_vector_steering_state` (e.g. Turn-2 `mode="single"`).
    state[{intent_var!r}] = ""

    try:
        raw_res = tools.{cls_tool_name}({{"query": user_text}})
        try:
            parsed = raw_res.json()
        except AttributeError:
            parsed = raw_res
        if isinstance(parsed, dict) and isinstance(parsed.get("result"), dict):
            result = parsed["result"]
        elif isinstance(parsed, dict):
            result = parsed
        else:
            result = {{}}
    except Exception as exc:
        print(f"Vector Steering callback error: {{exc}}")
        return None

    # Re-read `_vector_steering_state` AFTER intent_classifier executes so we
    # never clobber `mode="single"`, `previous_top_intents`, or `no_match_count`.
    zd_state = state.get("_vector_steering_state")
    if not isinstance(zd_state, dict):
        zd_state = {{}}
    else:
        zd_state = dict(zd_state)

    action = str(result.get("processed_action") or "")
    resolved_intent = str(result.get("intent") or "unknown").strip()

    if action == "INTENT_SET" and resolved_intent and resolved_intent != "unknown":
        state[{intent_var!r}] = resolved_intent
        if FAST_ROUTE_ENABLED:
            target_agent = INTENT_TARGET_AGENTS.get(resolved_intent)
            if target_agent:
                zd_state["last_callback_query"] = ""
                zd_state["last_callback_result"] = {{}}
                state["_vector_steering_state"] = zd_state
                return LlmResponse.from_parts(
                    parts=[Part.from_agent_transfer(agent=target_agent)]
                )

    zd_state["last_callback_query"] = user_text
    zd_state["last_callback_result"] = {{
        "processed_action": result.get("processed_action", "NO_MATCH"),
        "intent": result.get("intent", "unknown"),
        "top_matches": (result.get("top_matches") or [])[:3],
    }}
    state["_vector_steering_state"] = zd_state

    _append_candidates_to_instruction(llm_request, result)
    return None
'''


def build_adk_tools_module(
    cfg: VectorSteeringConfig,
    catalog: dict[str, IntentSpec],
    valid_intents: list[str],
    server_url: str,
    modality: str = "voice",
) -> str:
    """Generates a standalone Google ADK Python tools module."""
    cls_fn = cfg.agent_integration["classifier_tool_name"]
    upd_fn = cfg.agent_integration["update_intent_tool_name"]
    intent_var = cfg.agent_integration["intent_variable"]
    tenant_var = cfg.agent_integration["tenant_variable"]
    descriptions = {k: v.description for k, v in sorted(catalog.items())}
    allowed_tenants = {
        k: v.allowed_tenants
        for k, v in sorted(catalog.items())
        if v.allowed_tenants
    }
    excluded_tenants = {
        k: v.excluded_tenants
        for k, v in sorted(catalog.items())
        if v.excluded_tenants
    }
    sorted_valid = sorted(set(valid_intents))
    steering_xml = render_steering_instruction(cfg, modality=modality)

    return f'''"""Auto-generated Vector Steering Google ADK Tools & Steering Instruction Module."""

from __future__ import annotations

import os
from collections.abc import Callable
from typing import Any

import requests

INTENT_DESCRIPTIONS: dict[str, str] = {pprint.pformat(descriptions, width=88, sort_dicts=True)}
INTENT_ALLOWED_TENANTS: dict[str, list[str]] = {pprint.pformat(allowed_tenants, width=88, sort_dicts=True)}
INTENT_EXCLUDED_TENANTS: dict[str, list[str]] = {pprint.pformat(excluded_tenants, width=88, sort_dicts=True)}
VALID_INTENTS: set[str] = {pprint.pformat(set(sorted_valid), width=88)}

SIMILARITY_THRESHOLD: float = {cfg.similarity_threshold}
DISAMBIGUATION_DELTA: float = {cfg.disambiguation_delta}
SECONDARY_MATCH_FLOOR_OFFSET: float = {cfg.secondary_match_floor_offset}
SINGLE_MODE_MIN_CONFIDENCE: float = {cfg.single_mode_min_confidence}
DEFAULT_CLASSIFIER_URL: str = {server_url!r}

STEERING_INSTRUCTION: str = {steering_xml!r}

_CUSTOM_POST_TRANSPORT: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None


def _is_intent_allowed_for_tenant(intent_id: str, active_tenant: str) -> bool:
    if not intent_id:
        return False
    allowed = INTENT_ALLOWED_TENANTS.get(intent_id)
    if allowed and (not active_tenant or active_tenant not in allowed):
        return False
    excluded = INTENT_EXCLUDED_TENANTS.get(intent_id)
    if excluded and active_tenant and active_tenant in excluded:
        return False
    return True


def _invoke_classifier_endpoint(payload: dict[str, Any]) -> dict[str, Any]:
    url = os.getenv("VECTOR_STEERING_CLASSIFIER_URL", DEFAULT_CLASSIFIER_URL).strip()
    if _CUSTOM_POST_TRANSPORT is not None:
        return _CUSTOM_POST_TRANSPORT(url, payload)

    from google.auth.transport.requests import Request  # noqa: PLC0415
    from google.oauth2 import id_token  # noqa: PLC0415

    token = id_token.fetch_id_token(Request(), url)
    resp = requests.post(
        f"{{url.rstrip('/')}}/classify",
        json=payload,
        headers={{"Authorization": f"Bearer {{token}}"}},
        timeout=5,
    )
    resp.raise_for_status()
    return resp.json()


def {cls_fn}(query: str = "", tool_context: Any = None) -> dict[str, Any]:
    """Classifies user utterance via Vector Steering Vector Search for Google ADK."""
    clean_query = str(query or "").strip()
    if not clean_query:
        return {{
            "intent": "unknown",
            "processed_action": "NO_MATCH",
            "agent_action": "EMPTY_QUERY: Ask the customer how you can assist today.",
        }}

    state = getattr(tool_context, "state", {{}}) if tool_context is not None else {{}}
    zd_state = dict(state.get("_vector_steering_state") or {{}})
    mode = str(zd_state.get("mode") or "").strip().lower()
    active_tenant = str(state.get({tenant_var!r}, "") or "").strip().lower()
    session_id = str(getattr(tool_context, "session_id", "") or "").strip()

    try:
        payload: dict[str, Any] = {{"query": clean_query}}
        if mode in ("single", "multi"):
            payload["mode"] = mode
        if active_tenant:
            payload["tenant_id"] = active_tenant
        if session_id:
            payload["session_id"] = session_id
        zd_state["last_query"] = clean_query
        data = dict(_invoke_classifier_endpoint(payload) or {{}})
    except Exception as exc:
        state[{intent_var!r}] = ""
        zd_state["mode"] = ""
        zd_state["previous_top_intents"] = []
        state["_vector_steering_state"] = zd_state
        return {{
            "status": "error",
            "intent": "unknown",
            "processed_action": "ERROR_FALLBACK",
            "agent_action": f"CLASSIFIER_UNAVAILABLE ({{type(exc).__name__}}): Ask user to clarify.",
        }}

    raw_matches = data.get("top_matches") or []
    filtered: list[dict[str, Any]] = []
    any_filtered = False
    for match in raw_matches:
        if not isinstance(match, dict):
            any_filtered = True
            continue
        m_intent = str(match.get("intent") or "").strip()
        if m_intent and _is_intent_allowed_for_tenant(m_intent, active_tenant):
            enriched = dict(match)
            enriched["intent_description"] = INTENT_DESCRIPTIONS.get(m_intent, "")
            filtered.append(enriched)
        else:
            any_filtered = True

    data["top_matches"] = filtered
    resolved = str(data.get("intent") or "unknown").strip()
    if resolved != "unknown" and not _is_intent_allowed_for_tenant(resolved, active_tenant):
        any_filtered = True
        resolved = "unknown"
        data["intent"] = "unknown"

    if not filtered:
        resolved = "unknown"
        data["intent"] = "unknown"
        data["confidence_score"] = 0.0
        data["is_match_found"] = False
        data["requires_disambiguation"] = False
    elif any_filtered:
        best_conf = float(filtered[0].get("confidence", 0.0))
        is_match = best_conf >= SIMILARITY_THRESHOLD
        needs_disambig = False
        if is_match and len(filtered) > 1:
            second_conf = float(filtered[1].get("confidence", 0.0))
            score_diff = round(best_conf - second_conf, 4)
            second_floor = max(0.0, SIMILARITY_THRESHOLD - SECONDARY_MATCH_FLOOR_OFFSET)
            data["disambiguation_delta"] = score_diff
            if score_diff < DISAMBIGUATION_DELTA and second_conf >= second_floor:
                needs_disambig = True
        data["confidence_score"] = best_conf
        data["is_match_found"] = is_match
        data["requires_disambiguation"] = needs_disambig
        if is_match and not needs_disambig:
            resolved = str(filtered[0]["intent"])
            data["intent"] = resolved
        else:
            resolved = "unknown"
            data["intent"] = "unknown"

    if mode == "single":
        prior_candidates = set(zd_state.get("previous_top_intents") or [])
        chosen_match = None
        for m in filtered:
            if m["intent"] in prior_candidates and float(m.get("confidence", 0.0)) >= SINGLE_MODE_MIN_CONFIDENCE:
                chosen_match = m
                break
        if chosen_match is None and filtered:
            if float(filtered[0].get("confidence", 0.0)) >= SINGLE_MODE_MIN_CONFIDENCE:
                chosen_match = filtered[0]

        if chosen_match is not None:
            resolved = str(chosen_match["intent"])
            state[{intent_var!r}] = resolved
            zd_state["no_match_count"] = 0
            data["intent"] = resolved
            data["confidence_score"] = float(chosen_match.get("confidence", 0.0))
            data["is_match_found"] = True
            data["requires_disambiguation"] = False
            data["processed_action"] = "INTENT_SET"
            data["agent_action"] = f"INTENT_SET: Call {upd_fn} with '{{resolved}}'."
        else:
            state[{intent_var!r}] = ""
            zd_state["no_match_count"] = int(zd_state.get("no_match_count", 0)) + 1
            data["intent"] = "unknown"
            data["is_match_found"] = False
            data["requires_disambiguation"] = False
            data["processed_action"] = "NO_MATCH"
            data["agent_action"] = "NO_MATCH: Ask the user to clarify their request."
        zd_state["mode"] = ""
        zd_state["previous_top_intents"] = []
    elif data.get("is_match_found") and not data.get("requires_disambiguation") and resolved != "unknown":
        state[{intent_var!r}] = resolved
        zd_state["no_match_count"] = 0
        zd_state["mode"] = ""
        zd_state["previous_top_intents"] = []
        data["processed_action"] = "INTENT_SET"
        data["agent_action"] = f"INTENT_SET: Call {upd_fn} with '{{resolved}}'."
    elif data.get("requires_disambiguation") and filtered:
        state[{intent_var!r}] = ""
        zd_state["mode"] = "single"
        zd_state["previous_top_intents"] = [str(m["intent"]) for m in filtered]
        data["processed_action"] = "DISAMBIGUATION_REQUIRED"
        data["agent_action"] = "DISAMBIGUATION_REQUIRED: Resolve via descriptions or ask 1 question."
    else:
        state[{intent_var!r}] = ""
        zd_state["mode"] = ""
        zd_state["previous_top_intents"] = []
        zd_state["no_match_count"] = int(zd_state.get("no_match_count", 0)) + 1
        data["processed_action"] = "NO_MATCH"
        data["agent_action"] = "NO_MATCH: Ask the user to rephrase their request."

    state["_vector_steering_state"] = zd_state
    return data


def {upd_fn}({intent_var}: str = "", tool_context: Any = None) -> dict[str, Any]:
    """Allowlist & tenant-enforced intent state updater for Google ADK agents."""
    state = getattr(tool_context, "state", {{}}) if tool_context is not None else {{}}
    cleaned = str({intent_var} or "").strip()
    if not cleaned:
        state[{intent_var!r}] = ""
        return {{"status": "success", "agent_action": "INTENT_RESET_COMPLETE"}}
    if cleaned not in VALID_INTENTS:
        return {{
            "status": "rejected",
            "agent_action": f"INVALID_INTENT_REJECTED: '{{cleaned}}' is not in VALID_INTENTS.",
        }}
    active_tenant = str(state.get({tenant_var!r}, "") or "").strip().lower()
    if not _is_intent_allowed_for_tenant(cleaned, active_tenant):
        return {{
            "status": "rejected",
            "agent_action": f"INTENT_ACCESS_DENIED: '{{cleaned}}' is not permitted for tenant '{{active_tenant}}'.",
        }}
    state[{intent_var!r}] = cleaned
    zd_state = dict(state.get("_vector_steering_state") or {{}})
    zd_state["mode"] = ""
    zd_state["previous_top_intents"] = []
    zd_state["no_match_count"] = 0
    state["_vector_steering_state"] = zd_state
    return {{"status": "success", "intent": cleaned, "agent_action": f"INTENT_UPDATED: {{cleaned}}"}}
'''


def _sync_environment_json(
    out_root: Path, toolset_name: str, resolved_url: str
) -> str:
    """Syncs toolset endpoint URL into CXAS SCRAPI `environment.json`."""
    env_json_path = out_root / "environment.json"
    env_data: dict[str, Any] = {}
    if env_json_path.is_file():
        env_data = json.loads(env_json_path.read_text(encoding="utf-8"))

    toolsets_section = env_data.setdefault("toolsets", {})
    placeholder_url = (
        resolved_url
        if resolved_url and not resolved_url.startswith("$")
        else "https://vector-steering-classifier-placeholder.a.run.app"
    )
    toolsets_section[toolset_name] = {
        "openApiToolset": {"url": placeholder_url}
    }
    env_json_path.write_text(
        json.dumps(env_data, indent=2) + "\n", encoding="utf-8"
    )
    return str(env_json_path)


def _wire_steering_agent_json(
    out_root: Path,
    agent_name: str,
    cls_tool_name: str,
    upd_tool_name: str,
    toolset_name: str,
    op_id: str,
    callback_rel_path: str | None = None,
    callback_description: str | None = None,
) -> str | None:
    """Registers Vector Steering tools, toolset, and optional callback on a CXAS sub-agent JSON."""
    agent_json_path = out_root / "agents" / agent_name / f"{agent_name}.json"
    if not agent_json_path.is_file():
        return None
    agent_data = json.loads(agent_json_path.read_text(encoding="utf-8"))
    tools_list: list[str] = list(agent_data.get("tools") or [])
    for t_name in (cls_tool_name, upd_tool_name):
        if t_name not in tools_list:
            tools_list.append(t_name)
    agent_data["tools"] = tools_list

    toolsets_list: list[dict[str, Any]] = list(agent_data.get("toolsets") or [])
    if not any(ts.get("toolset") == toolset_name for ts in toolsets_list):
        toolsets_list.append({"toolset": toolset_name, "toolIds": [op_id]})
    agent_data["toolsets"] = toolsets_list

    if callback_rel_path:
        cb_list: list[dict[str, Any]] = list(
            agent_data.get("beforeModelCallbacks") or []
        )
        if not any(cb.get("pythonCode") == callback_rel_path for cb in cb_list):
            cb_list.append(
                {
                    "pythonCode": callback_rel_path,
                    "description": callback_description
                    or "Vector Steering pre-model semantic retrieval callback.",
                }
            )
        agent_data["beforeModelCallbacks"] = cb_list

    agent_json_path.write_text(
        json.dumps(agent_data, indent=2) + "\n", encoding="utf-8"
    )
    return str(agent_json_path)


def scaffold_bundle(
    *,
    cfg: VectorSteeringConfig,
    catalog: dict[str, IntentSpec],
    output_dir: str,
    env_key: str = "dev",
    modality: str = "voice",
    target_platform: str = "gecx",
    routing_mode: str = "auto",
    merge_app_vars: bool = False,
    sync_env_json: bool = False,
    wire_steering_agent: str | None = None,
) -> dict[str, str]:
    """Generates GECX/CES or Google ADK integration files into `output_dir`."""
    effective_mode = resolve_routing_mode(routing_mode, catalog)
    out_root = Path(resolve_safe_path(output_dir))

    valid_intents = set(catalog.keys())
    if not valid_intents and cfg.corpus_csv and os.path.exists(cfg.corpus_csv):
        df = load_corpus_dataframe(cfg.corpus_csv).dropna(subset=["intent"])
        valid_intents.update(df["intent"].astype(str).str.strip().tolist())

    configured_url = "$env_var"
    if (
        env_key in cfg.environments
        and cfg.environments[env_key].cloud_function_url
    ):
        configured_url = cfg.environments[env_key].cloud_function_url

    if target_platform == "adk":
        out_root.mkdir(parents=True, exist_ok=True)
        adk_url = (
            configured_url
            if not configured_url.startswith("$")
            else "https://example-vector-steering-classifier.a.run.app"
        )
        adk_module_path = out_root / "vector_steering_adk_tools.py"
        adk_module_path.write_text(
            build_adk_tools_module(
                cfg, catalog, sorted(valid_intents), adk_url, modality=modality
            ),
            encoding="utf-8",
        )
        instr_path = out_root / f"steering_instruction_{modality}.txt"
        instr_path.write_text(
            render_steering_instruction(cfg, modality=modality),
            encoding="utf-8",
        )
        return {
            "adk_tools_module": str(adk_module_path),
            "steering_instruction": str(instr_path),
        }

    toolset_name = cfg.agent_integration["toolset_name"]
    cls_tool_name = cfg.agent_integration["classifier_tool_name"]
    upd_tool_name = cfg.agent_integration["update_intent_tool_name"]
    op_id = cfg.agent_integration["operation_id"]

    schema_server_url = "$env_var" if sync_env_json else configured_url

    toolset_dir = out_root / "toolsets" / toolset_name
    openapi_dir = toolset_dir / "open_api_toolset"
    openapi_dir.mkdir(parents=True, exist_ok=True)

    schema_path = openapi_dir / "open_api_schema.yaml"
    schema_path.write_text(
        build_openapi_schema_yaml(cfg, schema_server_url), encoding="utf-8"
    )

    toolset_json_path = toolset_dir / f"{toolset_name}.json"
    toolset_json = {
        "name": _deterministic_uuid(f"toolset.{toolset_name}"),
        "displayName": toolset_name,
        "openApiToolset": {
            "openApiSchema": (
                f"toolsets/{toolset_name}/open_api_toolset/open_api_schema.yaml"
            ),
            "apiAuthentication": {"serviceAgentIdTokenAuthConfig": {}},
        },
    }
    toolset_json_path.write_text(
        json.dumps(toolset_json, indent=2) + "\n", encoding="utf-8"
    )

    cls_dir = out_root / "tools" / cls_tool_name
    cls_py_dir = cls_dir / "python_function"
    cls_py_dir.mkdir(parents=True, exist_ok=True)

    cls_code_path = cls_py_dir / "python_code.py"
    cls_code_path.write_text(
        build_intent_classifier_code(cfg, catalog), encoding="utf-8"
    )

    cls_json_path = cls_dir / f"{cls_tool_name}.json"
    cls_json = {
        "name": _deterministic_uuid(f"tool.{cls_tool_name}"),
        "displayName": cls_tool_name,
        "executionType": "SYNCHRONOUS",
        "pythonFunction": {
            "name": cls_tool_name,
            "pythonCode": f"tools/{cls_tool_name}/python_function/python_code.py",
            "description": (
                "Classifies customer utterances via Vector Steering Vertex AI Vector "
                "Search, applies tenant isolation, and returns top candidate "
                "intents with descriptions and disambiguation flags."
            ),
        },
    }
    cls_json_path.write_text(
        json.dumps(cls_json, indent=2) + "\n", encoding="utf-8"
    )

    upd_dir = out_root / "tools" / upd_tool_name
    upd_py_dir = upd_dir / "python_function"
    upd_py_dir.mkdir(parents=True, exist_ok=True)

    upd_code_path = upd_py_dir / "python_code.py"
    upd_code_path.write_text(
        build_update_intent_code(cfg, catalog, sorted(valid_intents)),
        encoding="utf-8",
    )

    upd_json_path = upd_dir / f"{upd_tool_name}.json"
    upd_json = {
        "name": _deterministic_uuid(f"tool.{upd_tool_name}"),
        "displayName": upd_tool_name,
        "executionType": "SYNCHRONOUS",
        "pythonFunction": {
            "name": upd_tool_name,
            "pythonCode": f"tools/{upd_tool_name}/python_function/python_code.py",
            "description": (
                f"Updates `{cfg.agent_integration['intent_variable']}` with "
                "strict allowlist validation."
            ),
        },
    }
    upd_json_path.write_text(
        json.dumps(upd_json, indent=2) + "\n", encoding="utf-8"
    )

    # Write generated snippets outside `out_root` if `app.json` is present so we
    # never pollute a strict CXAS app root directory with unexported folders;
    # otherwise write under `out_root / "vector_steering_generated"`.
    app_json_path = out_root / "app.json"
    meta_dir = (
        out_root.parent / f".vector_steering_{out_root.name}"
        if app_json_path.is_file()
        else out_root / "vector_steering_generated"
    )
    meta_dir.mkdir(parents=True, exist_ok=True)

    instr_path = meta_dir / f"steering_instruction_{modality}.txt"
    instr_path.write_text(
        render_steering_instruction(
            cfg, modality=modality, routing_mode=effective_mode
        ),
        encoding="utf-8",
    )

    vars_decls = build_variable_declarations(cfg)
    vars_path = meta_dir / "variable_declarations_snippet.json"
    vars_path.write_text(
        json.dumps(vars_decls, indent=2) + "\n", encoding="utf-8"
    )

    unrestricted_intents = [
        k
        for k, spec in sorted(catalog.items())
        if not spec.allowed_tenants and not spec.excluded_tenants
    ]
    restricted_intents = [
        k for k, spec in sorted(catalog.items()) if spec.allowed_tenants
    ]
    sample_intent = (
        unrestricted_intents[0]
        if unrestricted_intents
        else (sorted(valid_intents)[0] if valid_intents else "order_status")
    )
    tests_path = meta_dir / "vector_steering_tool_tests.yaml"
    tests_path.write_text(
        build_tool_tests_yaml(
            cfg,
            sample_intent,
            restricted_intent=(
                restricted_intents[0] if restricted_intents else None
            ),
        ),
        encoding="utf-8",
    )

    turn_evals_path = meta_dir / "vector_steering_turn_evals.yaml"
    turn_evals_path.write_text(
        build_turn_evals_yaml(cfg, catalog), encoding="utf-8"
    )

    outputs: dict[str, str] = {
        "routing_mode": effective_mode,
        "toolset_json": str(toolset_json_path),
        "openapi_schema": str(schema_path),
        "classifier_tool_json": str(cls_json_path),
        "classifier_tool_code": str(cls_code_path),
        "update_intent_tool_json": str(upd_json_path),
        "update_intent_tool_code": str(upd_code_path),
        "steering_instruction": str(instr_path),
        "variable_declarations": str(vars_path),
        "tool_tests": str(tests_path),
        "turn_evals": str(turn_evals_path),
    }

    if merge_app_vars and app_json_path.is_file():
        app_data = json.loads(app_json_path.read_text(encoding="utf-8"))
        existing_decls = app_data.get("variableDeclarations") or []
        existing_names = {
            d.get("name") for d in existing_decls if isinstance(d, dict)
        }
        added = 0
        for decl in vars_decls:
            if decl["name"] not in existing_names:
                existing_decls.append(decl)
                added += 1
        if added > 0:
            app_data["variableDeclarations"] = existing_decls
            app_json_path.write_text(
                json.dumps(app_data, indent=2) + "\n", encoding="utf-8"
            )

    if sync_env_json or (out_root / "environment.json").is_file():
        outputs["environment_json"] = _sync_environment_json(
            out_root, toolset_name, configured_url
        )

    callback_rel_path: str | None = None
    callback_desc: str | None = None
    if effective_mode in ("callback_inject", "callback_fast_route"):
        fast_route = effective_mode == "callback_fast_route"
        cb_code = build_before_model_callback_code(
            cfg, catalog, fast_route=fast_route
        )
        callback_desc = (
            "Vector Steering zero-LLM fast transfer + single-pass disambiguation callback."
            if fast_route
            else "Vector Steering single-pass Top-3 candidate injection callback."
        )
        if wire_steering_agent:
            cb_slot = "vector_steering_before_model"
            cb_dir = (
                out_root
                / "agents"
                / wire_steering_agent
                / "before_model_callbacks"
                / cb_slot
            )
            cb_dir.mkdir(parents=True, exist_ok=True)
            cb_path = cb_dir / "python_code.py"
            cb_path.write_text(cb_code, encoding="utf-8")
            callback_rel_path = (
                f"agents/{wire_steering_agent}/before_model_callbacks/"
                f"{cb_slot}/python_code.py"
            )
            outputs["before_model_callback"] = str(cb_path)
        else:
            cb_path = meta_dir / f"before_model_callback_{effective_mode}.py"
            cb_path.write_text(cb_code, encoding="utf-8")
            outputs["before_model_callback"] = str(cb_path)

    if wire_steering_agent:
        wired = _wire_steering_agent_json(
            out_root,
            wire_steering_agent,
            cls_tool_name,
            upd_tool_name,
            toolset_name,
            op_id,
            callback_rel_path=callback_rel_path,
            callback_description=callback_desc,
        )
        if wired:
            outputs["wired_agent_json"] = wired

    return outputs


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Scaffold Vector Steering CXAS SCRAPI / ADK tools, toolsets, and prompt."
    )
    parser.add_argument(
        "--config",
        type=str,
        default=DEFAULT_EXAMPLE_CONFIG,
        help="Path to vector_steering.yaml",
    )
    parser.add_argument(
        "--catalog",
        type=str,
        default=None,
        help="Optional override path to intents_catalog.yaml",
    )
    parser.add_argument(
        "--app-dir",
        type=str,
        default=None,
        help="Target CXAS app directory (defaults to gecx-config.json app_dir)",
    )
    parser.add_argument(
        "--env",
        type=str,
        default="dev",
        help="Environment key for Cloud Function URL lookup",
    )
    parser.add_argument(
        "--modality",
        choices=["voice", "chat"],
        default=None,
        help="Target steering modality (auto-detected from gecx-config.json if omitted)",
    )
    parser.add_argument(
        "--target",
        choices=["gecx", "adk"],
        default="gecx",
        help="Target platform: 'gecx' (CXAS SCRAPI) or 'adk' (Google ADK)",
    )
    parser.add_argument(
        "--routing-mode",
        choices=list(ALLOWED_ROUTING_MODES),
        default="auto",
        help=(
            "Latency routing mode: 'auto' (default: picks callback_fast_route when "
            "target_agent mappings exist, else callback_inject), 'callback_fast_route' "
            "(0-LLM fast transfer + 1-pass disambiguation), 'callback_inject' "
            "(1-pass before_model_callback injection + deterministic post-update_intent "
            "transfer), or 'tool_call' (classic 2-pass LLM tool)"
        ),
    )
    parser.add_argument(
        "--merge-app-vars",
        action="store_true",
        help="Merge missing variableDeclarations into <app-dir>/app.json",
    )
    parser.add_argument(
        "--sync-env-json",
        action="store_true",
        help="Sync $env_var toolset URL into <app-dir>/environment.json",
    )
    parser.add_argument(
        "--wire-steering-agent",
        type=str,
        default=None,
        help="Optional CXAS sub-agent name to register tools and toolsets in",
    )
    args = parser.parse_args()

    ws_cfg = discover_gecx_workspace_config(".")
    app_dir = args.app_dir or str(ws_cfg.get("app_dir") or "").strip()
    if not app_dir:
        parser.error(
            "--app-dir is required when gecx-config.json does not specify app_dir."
        )

    modality = args.modality
    if not modality:
        raw_mod = str(ws_cfg.get("modality") or "voice").lower()
        modality = "voice" if raw_mod in ("audio", "voice") else "chat"

    cfg = load_vector_steering_config(args.config)
    catalog_path = args.catalog or cfg.intents_catalog_path
    catalog = load_intents_catalog(catalog_path)

    outputs = scaffold_bundle(
        cfg=cfg,
        catalog=catalog,
        output_dir=app_dir,
        env_key=args.env,
        modality=modality,
        target_platform=args.target,
        routing_mode=args.routing_mode,
        merge_app_vars=args.merge_app_vars,
        sync_env_json=args.sync_env_json,
        wire_steering_agent=args.wire_steering_agent,
    )

    print(
        f"Vector Steering {args.target.upper()} Agent Integration Bundle Generated:"
    )
    for label, path in outputs.items():
        print(f"  - {label:24s}: {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
