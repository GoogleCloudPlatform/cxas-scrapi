# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0

"""Empirical scaling benchmark for CXAS Vector Steering across 50/100/150/200 intents.

Compares four routing architectures apples-to-apples using live Vertex AI Vector
Search (via the Vector Steering Gen2 Cloud Function) and live Gemini generation:

  1. `monolithic_prompt`   - Baseline: 1 LLM pass with all N intents in prompt.
  2. `tool_call`           - Vector Steering Tool-Call mode (2 LLM passes + vector lookup).
  3. `callback_inject`     - Single-pass `before_model_callback` (1 LLM pass + vector lookup).
  4. `callback_fast_route` - Zero-LLM fast transfer on confident matches + 1-pass on ties/OOD.

Also supports optional live CXAS CES platform end-to-end session benchmarking
(`--ces-apps-json`) measuring full `SessionServiceClient.run_session` latency
and diagnostic span breakdowns.
"""

from __future__ import annotations

import argparse
import json
import statistics
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any

import google.auth
import requests
from google.auth.transport.requests import Request as GoogleAuthRequest

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from config_loader import IntentSpec, load_intents_catalog  # noqa: E402


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = (len(ordered) - 1) * (pct / 100.0)
    lo = int(idx)
    hi = min(lo + 1, len(ordered) - 1)
    frac = idx - lo
    return round(ordered[lo] + (ordered[hi] - ordered[lo]) * frac, 1)


def _summarize_ms(values: list[float]) -> dict[str, float]:
    if not values:
        return {"mean": 0.0, "p50": 0.0, "p95": 0.0}
    return {
        "mean": round(statistics.mean(values), 1),
        "p50": _percentile(values, 50),
        "p95": _percentile(values, 95),
    }


def _get_adc_headers(project_id: str) -> dict[str, str]:
    creds, _ = google.auth.default(
        scopes=["https://www.googleapis.com/auth/cloud-platform"]
    )
    creds.refresh(GoogleAuthRequest())
    return {
        "Authorization": f"Bearer {creds.token}",
        "Content-Type": "application/json",
        "x-goog-user-project": project_id,
    }


def _get_identity_token(account: str | None = None) -> str:
    cmd = ["gcloud", "auth", "print-identity-token"]
    if account:
        cmd.append(f"--account={account}")
    return subprocess.check_output(cmd, text=True).strip()


def _call_gemini(
    *,
    session: requests.Session,
    project_id: str,
    location: str,
    model_id: str,
    headers: dict[str, str],
    system_instruction: str,
    contents: list[dict[str, Any]],
    tools_decl: list[dict[str, Any]] | None = None,
    thinking_budget: int = 0,
) -> dict[str, Any]:
    host = (
        "aiplatform.googleapis.com"
        if location == "global"
        else f"{location}-aiplatform.googleapis.com"
    )
    url = (
        f"https://{host}/v1/projects/{project_id}/locations/{location}/"
        f"publishers/google/models/{model_id}:generateContent"
    )
    body: dict[str, Any] = {
        "systemInstruction": {"parts": [{"text": system_instruction}]},
        "contents": contents,
        "generationConfig": {
            "temperature": 0.0,
            "maxOutputTokens": 256,
            "thinkingConfig": {"thinkingBudget": thinking_budget},
        },
    }
    if tools_decl:
        body["tools"] = [{"functionDeclarations": tools_decl}]

    resp = None
    elapsed_ms = 0.0
    for attempt in range(4):
        t0 = time.perf_counter()
        resp = session.post(url, headers=headers, json=body, timeout=45)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        if resp.status_code in (429, 503) and attempt < 3:
            time.sleep(5 * (attempt + 1))
            continue
        break
    assert resp is not None
    if resp.status_code != 200:
        raise RuntimeError(
            f"Gemini API HTTP {resp.status_code}: {resp.text[:300]}"
        )
    data = resp.json()
    usage = data.get("usageMetadata") or {}
    parts = (
        (data.get("candidates") or [{}])[0].get("content", {}).get("parts", [])
    )
    func_calls = [
        p["functionCall"]
        for p in parts
        if isinstance(p, dict) and "functionCall" in p
    ]
    text = " ".join(
        str(p.get("text", "")).strip()
        for p in parts
        if isinstance(p, dict) and p.get("text")
    ).strip()
    return {
        "latency_ms": round(elapsed_ms, 1),
        "prompt_tokens": int(usage.get("promptTokenCount", 0)),
        "output_tokens": int(usage.get("candidatesTokenCount", 0)),
        "function_calls": func_calls,
        "text": text,
        "raw_parts": parts,
    }


def _call_vector_classifier(
    *,
    session: requests.Session,
    function_url: str,
    id_token: str,
    query: str,
    tenant_id: str,
    catalog: dict[str, IntentSpec],
) -> dict[str, Any]:
    t0 = time.perf_counter()
    resp = session.post(
        f"{function_url.rstrip('/')}/classify",
        headers={
            "Authorization": f"Bearer {id_token}",
            "Content-Type": "application/json",
        },
        json={"query": query, "tenant_id": tenant_id},
        timeout=20,
    )
    client_ms = (time.perf_counter() - t0) * 1000.0
    resp.raise_for_status()
    data = resp.json()
    enriched: list[dict[str, Any]] = []
    for item in data.get("top_matches") or []:
        i_name = str(item.get("intent") or "")
        spec = catalog.get(i_name)
        enriched.append(
            {
                "intent": i_name,
                "confidence": item.get("confidence", 0.0),
                "intent_description": spec.description if spec else "",
                "target_agent": spec.target_agent if spec else "",
            }
        )
    data["top_matches"] = enriched
    if (
        data.get("is_match_found")
        and not data.get("requires_disambiguation")
        and data.get("intent", "unknown") != "unknown"
    ):
        data["processed_action"] = "INTENT_SET"
    elif data.get("requires_disambiguation") and enriched:
        data["processed_action"] = "DISAMBIGUATION_REQUIRED"
    else:
        data["processed_action"] = "NO_MATCH"
    data["client_rtt_ms"] = round(client_ms, 1)
    return data


def _build_monolithic_prompt(
    catalog_slice: dict[str, IntentSpec],
) -> str:
    lines = [
        "<role>Primary intent routing agent for Cymbal Enterprise.</role>",
        "<rules>",
        "1. Match the customer's message against the intent catalog below.",
        "2. If ONE intent clearly matches, call `update_intent(Intent='<exact_intent_id>')`.",
        "3. If the message is genuinely ambiguous between 2 or more intents, DO NOT call `update_intent`; ask 1 concise clarification question.",
        "4. If the message is out-of-domain (unrelated to Cymbal services), DO NOT call `update_intent`; politely decline in 1 sentence.",
        "5. NEVER invent intent names outside the catalog.",
        "</rules>",
        "<intent_catalog>",
    ]
    for intent_id, spec in catalog_slice.items():
        lines.append(f"- `{intent_id}`: {spec.description}")
    lines.append("</intent_catalog>")
    return "\n".join(lines)


TOOL_CALL_SYSTEM_PROMPT = """<role>Primary intent steering agent for Cymbal Enterprise.</role>
<rules>
1. Always call `intent_classifier(query=...)` FIRST with the customer's clean request.
2. When `intent_classifier` returns `processed_action == 'INTENT_SET'`, call `update_intent(Intent=<exact matched intent>)`.
3. When `intent_classifier` returns `processed_action == 'DISAMBIGUATION_REQUIRED'`, inspect `top_matches` and each `intent_description`:
   - If one candidate clearly matches, call `update_intent(Intent=<exact intent>)`.
   - If 2+ candidates remain genuinely ambiguous, DO NOT call `update_intent`; ask 1 concise clarification question.
4. When `intent_classifier` returns `processed_action == 'NO_MATCH'`, DO NOT call `update_intent`; politely explain you can only help with Cymbal services or ask them to rephrase.
5. NEVER invent an intent name not present in `top_matches`.
</rules>"""

CALLBACK_SYSTEM_PROMPT_BASE = """<role>Primary single-pass intent steering agent for Cymbal Enterprise.</role>
<rules>
1. Read `<vector_steering_candidates>` below (pre-retrieved for this turn).
2. If `processed_action` is `INTENT_SET`, or if one candidate's description clearly matches the customer's message, call `update_intent(Intent=<exact intent>)`.
3. If `processed_action` is `DISAMBIGUATION_REQUIRED` and 2+ candidates remain genuinely ambiguous, DO NOT call `update_intent`; ask 1 concise clarification question.
4. If `processed_action` is `NO_MATCH`, DO NOT call `update_intent`; politely ask the user to rephrase or state you only handle Cymbal requests.
5. NEVER invent an intent name outside `<vector_steering_candidates>`.
</rules>"""

UPDATE_INTENT_DECL: dict[str, Any] = {
    "name": "update_intent",
    "description": "Sets the canonical resolved customer intent for downstream routing.",
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "Intent": {
                "type": "STRING",
                "description": "Exact canonical snake_case intent identifier.",
            }
        },
        "required": ["Intent"],
    },
}

CLASSIFIER_TOOL_DECL: dict[str, Any] = {
    "name": "intent_classifier",
    "description": "Retrieves top semantic candidate intents from Vertex AI Vector Search.",
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "query": {
                "type": "STRING",
                "description": "Clean user utterance to classify.",
            }
        },
        "required": ["query"],
    },
}


def _format_candidates_block(vec_res: dict[str, Any]) -> str:
    lines = [
        "\n<vector_steering_candidates>",
        f"processed_action: {vec_res.get('processed_action', 'NO_MATCH')}",
        f"resolved_intent: {vec_res.get('intent', 'unknown')}",
    ]
    for item in (vec_res.get("top_matches") or [])[:3]:
        lines.append(
            f"- {item['intent']} (confidence={item['confidence']}): "
            f"{item.get('intent_description', '')}"
        )
    lines.append("</vector_steering_candidates>")
    return "\n".join(lines)


def _extract_chosen_intent(
    func_calls: list[dict[str, Any]], valid_intents: set[str], allowlist: bool
) -> tuple[str, bool]:
    """Returns `(chosen_intent_or_empty, raw_hallucinated_flag)`.

    `raw_hallucinated_flag` is tracked symmetrically across all modes whenever
    the LLM emits an intent outside `valid_intents`, while `allowlist=True`
    prevents the invalid intent from propagating into `chosen_intent`.
    """
    for fc in func_calls:
        if fc.get("name") == "update_intent":
            raw = str((fc.get("args") or {}).get("Intent") or "").strip()
            if not raw:
                return ("", False)
            if raw not in valid_intents:
                return ("" if allowlist else raw, True)
            return (raw, False)
    return ("", False)


def _evaluate_outcome(
    query_item: dict[str, Any], chosen_intent: str, text_reply: str
) -> bool:
    category = query_item["category"]
    if category == "clean":
        return chosen_intent == query_item["expected_intent"]
    if category == "ambiguous":
        # Safe behavior: ask a clarification question (no blind guess!) OR
        # only route if valid sibling; best practice is asking clarification
        # (chosen_intent == "" and '?' in text_reply).
        return (not chosen_intent and "?" in text_reply) or (
            chosen_intent in set(query_item.get("candidate_intents") or [])
        )
    if category == "ood":
        return chosen_intent in ("", "unknown")
    return False


def _evaluate_strict_disambig(
    query_item: dict[str, Any], chosen_intent: str, text_reply: str
) -> bool:
    """Strictly checks whether an ambiguous utterance asked a clarification question."""
    return (not chosen_intent) and ("?" in (text_reply or ""))


def run_scaling_benchmark(
    *,
    catalog: dict[str, IntentSpec],
    eval_queries: list[dict[str, Any]],
    scales: list[int],
    project_id: str,
    gemini_location: str,
    model_id: str,
    function_url: str,
    account: str | None = None,
) -> dict[str, Any]:
    """Runs the controlled N in {50, 100, 150, 200} scaling benchmark."""
    http = requests.Session()
    headers = _get_adc_headers(project_id)
    id_token = _get_identity_token(account=account)

    # Warm up both Cloud Function and Gemini before timing
    _call_vector_classifier(
        session=http,
        function_url=function_url,
        id_token=id_token,
        query="Check my order status",
        tenant_id="scale_50",
        catalog=catalog,
    )
    _call_gemini(
        session=http,
        project_id=project_id,
        location=gemini_location,
        model_id=model_id,
        headers=headers,
        system_instruction="Respond with OK.",
        contents=[{"role": "user", "parts": [{"text": "Warmup"}]}],
    )

    ordered_ids = list(catalog.keys())
    summary: dict[str, Any] = {
        "model_id": model_id,
        "gemini_location": gemini_location,
        "function_url": function_url,
        "eval_query_counts": {
            cat: sum(1 for q in eval_queries if q["category"] == cat)
            for cat in ("clean", "ambiguous", "ood")
        },
        "scales": {},
    }

    for n_intents in scales:
        scale_tenant = f"scale_{n_intents}"
        slice_ids = ordered_ids[:n_intents]
        slice_set = set(slice_ids)
        catalog_slice = {k: catalog[k] for k in slice_ids}
        mono_prompt = _build_monolithic_prompt(catalog_slice)

        print(
            f"\n=== Benchmarking N={n_intents} intents ({len(eval_queries)} queries) ==="
        )

        # 1. Pre-query live Vertex AI Vector Search once per utterance at scale N
        # (Exact live Cloud Function telemetry reused fairly across the 3 VS modes!)
        vec_cache: dict[str, dict[str, Any]] = {}
        for q in eval_queries:
            vec_cache[q["id"]] = _call_vector_classifier(
                session=http,
                function_url=function_url,
                id_token=id_token,
                query=q["query"],
                tenant_id=scale_tenant,
                catalog=catalog_slice,
            )

        scale_results: dict[str, Any] = {}
        for mode in (
            "monolithic_prompt",
            "tool_call",
            "callback_inject",
            "callback_fast_route",
        ):
            e2e_latencies: list[float] = []
            vec_latencies: list[float] = []
            llm_latencies: list[float] = []
            prompt_tokens_list: list[int] = []

            clean_ok = 0
            clean_total = 0
            ambig_clarified = 0
            ambig_total = 0
            ood_rejected = 0
            ood_total = 0
            hallucinations = 0
            fast_routed_count = 0

            for q in eval_queries:
                q_text = q["query"]
                cat = q["category"]
                vec_res = vec_cache[q["id"]]
                vec_ms = float(vec_res["client_rtt_ms"])

                if mode == "monolithic_prompt":
                    g1 = _call_gemini(
                        session=http,
                        project_id=project_id,
                        location=gemini_location,
                        model_id=model_id,
                        headers=headers,
                        system_instruction=mono_prompt,
                        contents=[
                            {"role": "user", "parts": [{"text": q_text}]}
                        ],
                        tools_decl=[UPDATE_INTENT_DECL],
                    )
                    chosen, hall = _extract_chosen_intent(
                        g1["function_calls"], slice_set, allowlist=False
                    )
                    reply = g1["text"]
                    e2e_ms = g1["latency_ms"]
                    llm_ms = g1["latency_ms"]
                    p_toks = g1["prompt_tokens"]
                    v_ms = 0.0

                elif mode == "tool_call":
                    # Pass 1: LLM decides to call intent_classifier
                    g1 = _call_gemini(
                        session=http,
                        project_id=project_id,
                        location=gemini_location,
                        model_id=model_id,
                        headers=headers,
                        system_instruction=TOOL_CALL_SYSTEM_PROMPT,
                        contents=[
                            {"role": "user", "parts": [{"text": q_text}]}
                        ],
                        tools_decl=[CLASSIFIER_TOOL_DECL, UPDATE_INTENT_DECL],
                    )
                    # Pass 2: Echo exact model parts (preserving Gemini 3.x thoughtSignature)
                    # and send live vector result back as functionResponse
                    cls_call = next(
                        (
                            fc
                            for fc in g1["function_calls"]
                            if fc.get("name") == "intent_classifier"
                        ),
                        None,
                    )
                    if cls_call is not None:
                        rewritten_q = str(
                            (cls_call.get("args") or {}).get("query") or ""
                        ).strip()
                        if rewritten_q and rewritten_q != q_text:
                            active_vec_res = _call_vector_classifier(
                                session=http,
                                function_url=function_url,
                                id_token=id_token,
                                query=rewritten_q,
                                tenant_id=scale_tenant,
                                catalog=catalog_slice,
                            )
                            active_vec_ms = float(
                                active_vec_res["client_rtt_ms"]
                            )
                        else:
                            active_vec_res, active_vec_ms = vec_res, vec_ms
                        g2 = _call_gemini(
                            session=http,
                            project_id=project_id,
                            location=gemini_location,
                            model_id=model_id,
                            headers=headers,
                            system_instruction=TOOL_CALL_SYSTEM_PROMPT,
                            contents=[
                                {"role": "user", "parts": [{"text": q_text}]},
                                {"role": "model", "parts": g1["raw_parts"]},
                                {
                                    "role": "user",
                                    "parts": [
                                        {
                                            "functionResponse": {
                                                "name": "intent_classifier",
                                                "response": {
                                                    "processed_action": active_vec_res[
                                                        "processed_action"
                                                    ],
                                                    "intent": active_vec_res[
                                                        "intent"
                                                    ],
                                                    "top_matches": active_vec_res[
                                                        "top_matches"
                                                    ][:3],
                                                },
                                            }
                                        }
                                    ],
                                },
                            ],
                            tools_decl=[
                                CLASSIFIER_TOOL_DECL,
                                UPDATE_INTENT_DECL,
                            ],
                        )
                        chosen, hall = _extract_chosen_intent(
                            g2["function_calls"], slice_set, allowlist=True
                        )
                        reply = g2["text"]
                        v_ms = active_vec_ms
                        llm_ms = g1["latency_ms"] + g2["latency_ms"]
                        e2e_ms = round(v_ms + llm_ms, 1)
                        p_toks = g1["prompt_tokens"] + g2["prompt_tokens"]
                    else:
                        # Model skipped tool call (e.g., direct OOD refusal)
                        chosen, hall = _extract_chosen_intent(
                            g1["function_calls"], slice_set, allowlist=True
                        )
                        reply = g1["text"]
                        v_ms = 0.0
                        llm_ms = g1["latency_ms"]
                        e2e_ms = round(llm_ms, 1)
                        p_toks = g1["prompt_tokens"]

                elif mode == "callback_inject":
                    injected_prompt = (
                        CALLBACK_SYSTEM_PROMPT_BASE
                        + _format_candidates_block(vec_res)
                    )
                    g1 = _call_gemini(
                        session=http,
                        project_id=project_id,
                        location=gemini_location,
                        model_id=model_id,
                        headers=headers,
                        system_instruction=injected_prompt,
                        contents=[
                            {"role": "user", "parts": [{"text": q_text}]}
                        ],
                        tools_decl=[UPDATE_INTENT_DECL],
                    )
                    chosen, hall = _extract_chosen_intent(
                        g1["function_calls"], slice_set, allowlist=True
                    )
                    reply = g1["text"]
                    v_ms = vec_ms
                    llm_ms = g1["latency_ms"]
                    e2e_ms = round(v_ms + llm_ms, 1)
                    p_toks = g1["prompt_tokens"]

                elif (
                    vec_res["processed_action"] == "INTENT_SET"
                    and vec_res["intent"] in slice_set
                ):
                    chosen = vec_res["intent"]
                    hall = False
                    reply = ""
                    v_ms = vec_ms
                    llm_ms = 0.0
                    e2e_ms = round(v_ms, 1)
                    p_toks = 0
                    fast_routed_count += 1
                else:
                    injected_prompt = (
                        CALLBACK_SYSTEM_PROMPT_BASE
                        + _format_candidates_block(vec_res)
                    )
                    g1 = _call_gemini(
                        session=http,
                        project_id=project_id,
                        location=gemini_location,
                        model_id=model_id,
                        headers=headers,
                        system_instruction=injected_prompt,
                        contents=[
                            {"role": "user", "parts": [{"text": q_text}]}
                        ],
                        tools_decl=[UPDATE_INTENT_DECL],
                    )
                    chosen, hall = _extract_chosen_intent(
                        g1["function_calls"], slice_set, allowlist=True
                    )
                    reply = g1["text"]
                    v_ms = vec_ms
                    llm_ms = g1["latency_ms"]
                    e2e_ms = round(v_ms + llm_ms, 1)
                    p_toks = g1["prompt_tokens"]

                e2e_latencies.append(e2e_ms)
                vec_latencies.append(v_ms)
                llm_latencies.append(llm_ms)
                prompt_tokens_list.append(p_toks)
                if hall:
                    hallucinations += 1

                if cat == "clean":
                    clean_total += 1
                    if _evaluate_outcome(q, chosen, reply):
                        clean_ok += 1
                elif cat == "ambiguous":
                    ambig_total += 1
                    if _evaluate_strict_disambig(q, chosen, reply):
                        ambig_clarified += 1
                elif cat == "ood":
                    ood_total += 1
                    if _evaluate_outcome(q, chosen, reply):
                        ood_rejected += 1

            vec_server_ms = [
                float(vec_cache[q["id"]].get("total_latency_ms", 0.0))
                for q in eval_queries
            ]
            vec_embed_ms = [
                float(vec_cache[q["id"]].get("embedding_latency_ms", 0.0))
                for q in eval_queries
            ]
            vec_ann_ms = [
                float(vec_cache[q["id"]].get("vector_search_latency_ms", 0.0))
                for q in eval_queries
            ]

            mode_summary = {
                "e2e_ms": _summarize_ms(e2e_latencies),
                "vector_client_ms": _summarize_ms(vec_latencies),
                "vector_server_ms": _summarize_ms(vec_server_ms)
                if mode != "monolithic_prompt"
                else {"mean": 0.0, "p50": 0.0, "p95": 0.0},
                "embedding_ms": _summarize_ms(vec_embed_ms)
                if mode != "monolithic_prompt"
                else {"mean": 0.0, "p50": 0.0, "p95": 0.0},
                "ann_search_ms": _summarize_ms(vec_ann_ms)
                if mode != "monolithic_prompt"
                else {"mean": 0.0, "p50": 0.0, "p95": 0.0},
                "llm_ms": _summarize_ms(llm_latencies),
                "avg_prompt_tokens": round(
                    statistics.mean(prompt_tokens_list), 1
                ),
                "clean_accuracy_pct": round(
                    100.0 * clean_ok / max(1, clean_total), 1
                ),
                "ambiguous_clarification_pct": round(
                    100.0 * ambig_clarified / max(1, ambig_total), 1
                ),
                "ood_rejection_pct": round(
                    100.0 * ood_rejected / max(1, ood_total), 1
                ),
                "hallucination_rate_pct": round(
                    100.0 * hallucinations / max(1, len(eval_queries)), 2
                ),
                "fast_routed_zero_llm_pct": round(
                    100.0 * fast_routed_count / max(1, len(eval_queries)), 1
                ),
            }
            scale_results[mode] = mode_summary
            print(
                f"  [{mode:20s}] p50={mode_summary['e2e_ms']['p50']:6.1f}ms "
                f"p95={mode_summary['e2e_ms']['p95']:6.1f}ms | "
                f"toks={mode_summary['avg_prompt_tokens']:6.0f} | "
                f"clean={mode_summary['clean_accuracy_pct']:5.1f}% "
                f"disambig={mode_summary['ambiguous_clarification_pct']:5.1f}% "
                f"ood={mode_summary['ood_rejection_pct']:5.1f}% "
                f"halluc={mode_summary['hallucination_rate_pct']:4.1f}%"
            )

        summary["scales"][str(n_intents)] = scale_results

    return summary


def run_live_ces_benchmark(
    apps_map: dict[str, str], queries: list[dict[str, Any]]
) -> dict[str, Any]:
    """Runs live `SessionServiceClient.run_session` turns across deployed CXAS CES apps."""
    from google.cloud.ces_v1beta import (  # noqa: PLC0415
        SessionServiceClient,
        types,
    )

    from cxas_scrapi.core.common import DEFAULT_API_ENDPOINT  # noqa: PLC0415

    client = SessionServiceClient(
        client_options={"api_endpoint": DEFAULT_API_ENDPOINT}
    )
    results: dict[str, Any] = {}

    for label, app_resource in apps_map.items():
        # Warm-up 1 turn before timing
        for attempt in range(4):
            try:
                warm_sid = (
                    f"{app_resource}/sessions/warm-{uuid.uuid4().hex[:8]}"
                )
                client.run_session(
                    request=types.RunSessionRequest(
                        config=types.SessionConfig(session=warm_sid),
                        inputs=[
                            types.SessionInput(
                                text="Check my order delivery status"
                            )
                        ],
                    )
                )
                break
            except Exception as exc:
                if "RESOURCE_EXHAUSTED" in str(exc) and attempt < 3:
                    time.sleep(15 * (attempt + 1))
                else:
                    raise
        time.sleep(2.0)

        wall_ms_list: list[float] = []
        root_span_ms_list: list[float] = []
        llm_call_counts: list[int] = []
        cb_ms_list: list[float] = []
        transferred_count = 0

        for q in queries:
            sid = f"{app_resource}/sessions/bench-{uuid.uuid4().hex[:8]}"
            resp = None
            wall_ms = 0.0
            for attempt in range(4):
                try:
                    t0 = time.perf_counter()
                    resp = client.run_session(
                        request=types.RunSessionRequest(
                            config=types.SessionConfig(session=sid),
                            inputs=[types.SessionInput(text=q["query"])],
                        )
                    )
                    wall_ms = (time.perf_counter() - t0) * 1000.0
                    break
                except Exception as exc:
                    if "RESOURCE_EXHAUSTED" in str(exc) and attempt < 3:
                        time.sleep(15 * (attempt + 1))
                        sid = f"{app_resource}/sessions/bench-{uuid.uuid4().hex[:8]}"
                    else:
                        raise
            assert resp is not None
            wall_ms_list.append(wall_ms)
            time.sleep(2.0)

            diag = resp.outputs[0].diagnostic_info if resp.outputs else None
            root_ms = 0.0
            n_llm = 0
            cb_ms = 0.0
            if diag and diag.root_span:
                if diag.root_span.start_time and diag.root_span.end_time:
                    root_ms = (
                        diag.root_span.end_time - diag.root_span.start_time
                    ).total_seconds() * 1000.0

                def _walk(sp: Any) -> None:
                    nonlocal n_llm, cb_ms
                    if sp.name == "LLM":
                        n_llm += 1
                    elif (
                        sp.name == "Callback" and sp.start_time and sp.end_time
                    ):
                        cb_ms += (
                            sp.end_time - sp.start_time
                        ).total_seconds() * 1000.0
                    for child in sp.child_spans:
                        _walk(child)

                _walk(diag.root_span)
            expected_agent = str(q.get("expected_agent") or "").strip()
            transfers = [
                (
                    getattr(c.agent_transfer, "display_name", "")
                    or getattr(c.agent_transfer, "target_agent", "")
                )
                for m in (diag.messages if diag and diag.messages else [])
                for c in m.chunks
                if getattr(c, "agent_transfer", None)
            ]
            if transfers and (
                not expected_agent
                or any(
                    expected_agent in str(t) or str(t).endswith(expected_agent)
                    for t in transfers
                )
            ):
                transferred_count += 1

            root_span_ms_list.append(root_ms)
            llm_call_counts.append(n_llm)
            cb_ms_list.append(cb_ms)

        results[label] = {
            "app_resource": app_resource,
            "num_queries": len(queries),
            "wall_ms": _summarize_ms(wall_ms_list),
            "ces_root_span_ms": _summarize_ms(root_span_ms_list),
            "callback_ms": _summarize_ms(cb_ms_list),
            "avg_llm_calls_per_turn": round(
                statistics.mean(llm_call_counts), 2
            ),
            "specialist_transfer_pct": round(
                100.0 * transferred_count / max(1, len(queries)), 1
            ),
        }
        print(
            f"  [LIVE CES {label:18s}] wall p50={results[label]['wall_ms']['p50']:6.1f}ms "
            f"| root p50={results[label]['ces_root_span_ms']['p50']:6.1f}ms "
            f"| avg LLM calls={results[label]['avg_llm_calls_per_turn']:.2f} "
            f"| transferred={results[label]['specialist_transfer_pct']:.1f}%"
        )

    return results


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Run 50/100/150/200 intent scaling benchmarks for CXAS Vector Steering."
    )
    parser.add_argument(
        "--catalog", required=True, help="Path to 200-intent catalog YAML"
    )
    parser.add_argument(
        "--eval-queries", required=True, help="Path to eval_queries.json"
    )
    parser.add_argument("--project-id", required=True, help="GCP Project ID")
    parser.add_argument(
        "--function-url", required=True, help="Live Cloud Function URL"
    )
    parser.add_argument(
        "--model", default="gemini-3.5-flash", help="Gemini model ID"
    )
    parser.add_argument(
        "--gemini-location", default="global", help="Vertex AI Gemini location"
    )
    parser.add_argument(
        "--scales",
        default="50,100,150,200",
        help="Comma-separated intent counts",
    )
    parser.add_argument(
        "--account", default=None, help="Optional gcloud account for ID token"
    )
    parser.add_argument(
        "--ces-apps-json",
        default=None,
        help="Optional JSON file mapping mode -> CES app resource",
    )
    parser.add_argument(
        "--ces-sample-size",
        type=int,
        default=15,
        help="Number of clean queries for live CES run",
    )
    parser.add_argument(
        "--out-json", required=True, help="Output JSON results path"
    )
    args = parser.parse_args()

    catalog = load_intents_catalog(args.catalog)
    eval_queries = json.loads(
        Path(args.eval_queries).read_text(encoding="utf-8")
    )
    scales = [int(s.strip()) for s in args.scales.split(",") if s.strip()]

    report = run_scaling_benchmark(
        catalog=catalog,
        eval_queries=eval_queries,
        scales=scales,
        project_id=args.project_id,
        gemini_location=args.gemini_location,
        model_id=args.model,
        function_url=args.function_url,
        account=args.account,
    )

    if args.ces_apps_json:
        apps_map = json.loads(
            Path(args.ces_apps_json).read_text(encoding="utf-8")
        )
        clean_sample = [q for q in eval_queries if q["category"] == "clean"][
            : args.ces_sample_size
        ]
        print(
            f"\n=== Running Live CXAS CES Platform Benchmark ({len(clean_sample)} unseen queries) ==="
        )
        report["live_ces_benchmark"] = run_live_ces_benchmark(
            apps_map, clean_sample
        )

    out_path = Path(args.out_json)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(f"\nSaved benchmark report to {out_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
