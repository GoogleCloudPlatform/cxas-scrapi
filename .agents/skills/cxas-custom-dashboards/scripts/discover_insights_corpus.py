#!/usr/bin/env python3
"""Read-only live and offline corpus discovery for CX Insights Dashboards.

Inspects a target GCP project/location and/or a local CX Agent Studio (CES)
agent directory before authoring dashboards or AutoLabelingRules:
  - Auto-location probing across us, global, us-central1, europe-west1, eu
  - Existing dashboards (system readOnly vs custom editable)
  - Sampled conversations count, date span, mediums (CHAT vs PHONE_CALL)
  - Distinct agent_id / CES app breakdown (to isolate target apps)
  - Populated custom and system label keys and top values
  - QA Scorecards and populated question IDs/tags in conversation results
  - Issue models, phrase matchers, summaries, redaction, supervisor, and Agent
    Assist signals
  - CES turn/tool latency coverage
  - Auto-labeling rules and CorrelationConfig status
  - Local CES `app.json` variable scanner (`--agent-dir`, supports offline mode)
  - Optional live `:generativeInsights` SQL probes (`--probe-sql`)
  - Synthesized `recommended_dashboard_tabs` grounded in discovered signals
"""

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

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

import requests

try:
    import google.auth
    from google.auth.transport.requests import Request as GoogleAuthRequest
except ImportError:
    google = None  # type: ignore[assignment]
    GoogleAuthRequest = None  # type: ignore[assignment,misc]

DEFAULT_PROBE_LOCATIONS = ["us", "global", "us-central1", "europe-west1", "eu"]
CLOUD_PLATFORM_SCOPE = "https://www.googleapis.com/auth/cloud-platform"


def get_access_token() -> str:
    """Obtains an OAuth2 bearer token via env, ADC, or gcloud fallback."""
    env_token = os.environ.get("GOOGLE_ACCESS_TOKEN", "").strip()
    if env_token:
        return env_token

    if google is not None and GoogleAuthRequest is not None:
        try:
            creds, _ = google.auth.default(scopes=[CLOUD_PLATFORM_SCOPE])
            if not creds.valid or not creds.token:
                creds.refresh(GoogleAuthRequest())
            if creds.token:
                return str(creds.token)
        except Exception:  # noqa: BLE001, S110
            pass

    for cmd in (
        ["gcloud", "auth", "application-default", "print-access-token"],
        ["gcloud", "auth", "print-access-token"],
    ):
        try:
            token = subprocess.check_output(
                cmd, text=True, stderr=subprocess.DEVNULL
            ).strip()
            if token:
                return token
        except (subprocess.CalledProcessError, FileNotFoundError):
            continue

    raise RuntimeError(
        "Unable to obtain GCP access token. Set GOOGLE_ACCESS_TOKEN or run "
        "'gcloud auth application-default login'."
    )


class DiscoveryClient:
    """Read-only REST client for CX Insights v1."""

    def __init__(
        self,
        project_id: str,
        location: str = "us",
        token: str | None = None,
    ) -> None:
        self.project_id = project_id
        self.location = location
        self.parent = f"projects/{project_id}/locations/{location}"
        host = "contactcenterinsights.googleapis.com"
        if location and location != "global":
            self.base_url = f"https://{location}-{host}/v1"
        else:
            self.base_url = f"https://{host}/v1"
        self.token = token or get_access_token()
        self.session = requests.Session()

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.token}",
            "Content-Type": "application/json; charset=utf-8",
            "x-goog-user-project": self.project_id,
        }

    def get(
        self,
        path: str,
        params: dict[str, Any] | None = None,
        timeout: float = 60.0,
    ) -> dict[str, Any]:
        url = f"{self.base_url}/{path.lstrip('/')}"
        resp = self.session.get(
            url,
            headers=self._headers(),
            params=params,
            timeout=timeout,
        )
        if not resp.ok:
            raise RuntimeError(
                f"HTTP {resp.status_code} GET {url}: {resp.text[:400]}"
            )
        return resp.json() if resp.text else {}

    def post(
        self,
        path: str,
        data: dict[str, Any],
        timeout: float = 60.0,
    ) -> dict[str, Any]:
        url = f"{self.base_url}/{path.lstrip('/')}"
        resp = self.session.post(
            url,
            headers=self._headers(),
            json=data,
            timeout=timeout,
        )
        if not resp.ok:
            raise RuntimeError(
                f"HTTP {resp.status_code} POST {url}: {resp.text[:400]}"
            )
        return resp.json() if resp.text else {}


def scan_agent_dir(agent_dir: str | Path) -> dict[str, Any]:
    """Scans local CES agent directories for `app.json` variableDeclarations."""
    base = Path(agent_dir).expanduser().resolve()
    if not base.exists():
        raise FileNotFoundError(f"Agent path not found: {agent_dir}")

    app_files: list[Path] = []
    if base.is_file() and base.name == "app.json":
        app_files = [base]
    elif base.is_dir():
        direct = base / "app.json"
        app_files = (
            [direct] if direct.is_file() else sorted(base.rglob("app.json"))
        )

    apps_found: list[dict[str, Any]] = []
    variables_by_name: dict[str, dict[str, Any]] = {}
    warnings: list[str] = []

    for app_path in app_files:
        try:
            raw = json.loads(app_path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            warnings.append(f"Failed to parse {app_path}: {exc}")
            continue
        if not isinstance(raw, dict):
            continue

        app_name = str(raw.get("displayName") or app_path.parent.name)
        decls = raw.get("variableDeclarations") or []
        parsed_vars: list[dict[str, Any]] = []
        for var in decls:
            if not isinstance(var, dict):
                continue
            vname = str(var.get("name") or "").strip()
            if not vname:
                continue
            schema = var.get("schema") or {}
            vtype = str(schema.get("type") or "UNKNOWN").upper()
            vdefault = schema.get("default")
            has_non_empty_default = vdefault not in (None, "")
            suppression_risk = vtype == "STRING" and has_non_empty_default
            non_string_risk = vtype != "STRING"

            entry: dict[str, Any] = {
                "name": vname,
                "description": str(var.get("description") or ""),
                "type": vtype,
                "default": vdefault,
                "suppression_risk": suppression_risk,
                "non_string_get_session_params_risk": non_string_risk,
                "source_app": app_name,
            }
            parsed_vars.append(entry)
            if vname not in variables_by_name:
                variables_by_name[vname] = {**entry, "apps": [app_name]}
            else:
                variables_by_name[vname]["apps"].append(app_name)

            if suppression_risk:
                warnings.append(
                    f"Variable '{vname}' in '{app_name}' has non-empty default "
                    f"{vdefault!r}; Turn-1 inputs matching schema.default are "
                    'omitted from updated_variables. Prefer default: "" with '
                    "runtime fallback."
                )
            if non_string_risk:
                warnings.append(
                    f"Variable '{vname}' in '{app_name}' has type '{vtype}'; "
                    "non-scalar structs/lists return empty string in "
                    "get_session_params(). Export scalar STRING telemetry "
                    "variables or traverse updatedVariables in CEL."
                )

        apps_found.append(
            {
                "app_name": app_name,
                "app_json_path": str(app_path),
                "variable_count": len(parsed_vars),
                "variables": parsed_vars,
            }
        )

    return {
        "scanned_path": str(base),
        "apps_scanned": len(apps_found),
        "apps": apps_found,
        "unique_variables": list(variables_by_name.values()),
        "warnings": warnings,
    }


def auto_locate_project(
    project_id: str, locations: list[str] | None = None
) -> tuple[str, list[dict[str, Any]]]:
    """Probes candidate locations and chooses the active CX Insights region."""
    token = get_access_token()
    candidates = locations or DEFAULT_PROBE_LOCATIONS
    probe_results: list[dict[str, Any]] = []
    best_loc = candidates[0]
    best_score = (-1, -1, -1)

    for loc in candidates:
        client = DiscoveryClient(
            project_id=project_id, location=loc, token=token
        )
        entry: dict[str, Any] = {
            "location": loc,
            "conversations_sampled": 0,
            "custom_dashboards": 0,
            "auto_labeling_rules": 0,
            "status": "ok",
        }
        try:
            convs = client.get(
                f"{client.parent}/conversations",
                params={"pageSize": 25, "view": "BASIC"},
                timeout=20.0,
            ).get("conversations", [])
            entry["conversations_sampled"] = len(convs)
        except Exception as exc:  # noqa: BLE001
            entry["status"] = f"error: {exc}"
            probe_results.append(entry)
            continue

        try:
            dashes = client.get(
                f"{client.parent}/dashboards",
                params={"pageSize": 50},
                timeout=20.0,
            ).get("dashboards", [])
            entry["custom_dashboards"] = sum(
                1 for d in dashes if not d.get("readOnly", False)
            )
        except Exception:  # noqa: BLE001, S110
            pass

        try:
            rules = client.get(
                f"{client.parent}/autoLabelingRules",
                params={"pageSize": 50},
                timeout=20.0,
            ).get("autoLabelingRules", [])
            entry["auto_labeling_rules"] = len(rules)
        except Exception:  # noqa: BLE001, S110
            pass

        score = (
            int(entry["conversations_sampled"]),
            int(entry["custom_dashboards"]),
            int(entry["auto_labeling_rules"]),
        )
        if score > best_score:
            best_score = score
            best_loc = loc
        probe_results.append(entry)

    return best_loc, probe_results


def _run_generative_probe(
    client: DiscoveryClient, sql_query: str, label: str
) -> dict[str, Any]:
    """Executes one read-only :generativeInsights probe query."""
    spec = {
        "$schema": "https://vega.github.io/schema/vega-lite/v5.json",
        "data": {"values": []},
        "mark": "text",
        "encoding": {"text": {"field": "probe_val", "type": "quantitative"}},
    }
    body = {
        "location": client.parent,
        "sqlQuery": sql_query,
        "userProvidedChartSpec": spec,
    }
    try:
        op = client.post(
            f"{client.parent}:generativeInsights", body, timeout=45.0
        )
        deadline = time.monotonic() + 60.0
        while not op.get("done", False):
            if time.monotonic() >= deadline:
                return {"probe": label, "status": "timeout"}
            time.sleep(1.0)
            op = client.get(op["name"], timeout=30.0)
        if "error" in op:
            return {"probe": label, "status": "rpc_error", "error": op["error"]}
        meta = op.get("metadata", {})
        if meta.get("errorMessages"):
            return {
                "probe": label,
                "status": "sql_error",
                "errors": meta["errorMessages"],
            }
        rows: list[dict[str, Any]] = []
        for g in op.get("response", {}).get("generativeResponses", []):
            cs = g.get("chartSpec")
            if cs is not None:
                rows = cs.get("data", {}).get("values", [])
                break
        return {"probe": label, "status": "ok", "rows": rows[:5]}
    except Exception as exc:  # noqa: BLE001
        return {"probe": label, "status": "exception", "error": str(exc)}


def run_sql_probes(client: DiscoveryClient) -> dict[str, Any]:
    """Probes live {INSIGHT_DASH_VIEW} coverage across core nested fields."""
    queries = {
        "corpus_summary": (
            "SELECT "
            "COUNT(DISTINCT t.conversation_id) AS conversations, "
            "COUNTIF(t.turn_count > 0) AS non_empty_conversations, "
            "MIN(FORMAT_TIMESTAMP('%Y-%m-%d', t.conversation_start_time)) "
            "AS min_date, "
            "MAX(FORMAT_TIMESTAMP('%Y-%m-%d', t.conversation_start_time)) "
            "AS max_date "
            "FROM {INSIGHT_DASH_VIEW} AS t"
        ),
        "turn_and_tool_telemetry": (
            "SELECT "
            "COUNTIF(EXISTS(SELECT 1 FROM "
            "UNNEST(t.dialogflow_interaction_data) "
            "d WHERE d.end_to_end_latency_ms > 0)) AS convs_with_e2e_latency, "
            "COUNTIF(EXISTS(SELECT 1 FROM "
            "UNNEST(t.conversational_agent_tool_data) td "
            "WHERE td.total_invocation_count > 0)) AS convs_with_tool_data, "
            "COUNTIF(t.ces_redaction_data.turns_with_outcome_count > 0) "
            "AS convs_with_redaction_data "
            "FROM {INSIGHT_DASH_VIEW} AS t"
        ),
        "scorecards_summary": (
            "SELECT sc.qa_scorecard_id AS scorecard_id, "
            "COUNT(DISTINCT t.conversation_id) AS conversations "
            "FROM {INSIGHT_DASH_VIEW} AS t, "
            "UNNEST(t.qa_scorecard_results) AS sc "
            "GROUP BY 1 ORDER BY conversations DESC LIMIT 10"
        ),
        "agent_display_name_access": (
            "SELECT COUNTIF(adm.agent_display_name IS NOT NULL) "
            "AS rows_with_display_name "
            "FROM {INSIGHT_DASH_VIEW} AS t, "
            "UNNEST(t.agent_dimension_metadata) AS adm"
        ),
        "custom_labels_access": (
            "SELECT COUNT(DISTINCT t.conversation_id) "
            "AS convs_with_custom_labels "
            "FROM {INSIGHT_DASH_VIEW} AS t, "
            "UNNEST(t.custom_labels) AS l"
        ),
    }
    return {
        name: _run_generative_probe(client, sql, name)
        for name, sql in queries.items()
    }


def _build_recommended_tabs(report: dict[str, Any]) -> list[dict[str, Any]]:
    """Synthesizes dashboard tab recommendations from discovered signals."""
    tabs: list[dict[str, Any]] = []
    convs = int(report.get("sampled_conversations") or 0)
    tools = report.get("full_sample_tools_seen") or {}
    turns_lat = int(report.get("full_sample_turns_with_e2e_latency") or 0)
    qa_scorecards = report.get("full_sample_qa_scorecards") or {}
    custom_scorecards = report.get("custom_qa_scorecards") or []
    issues = report.get("full_sample_issues_seen") or {}
    issue_models = report.get("issue_models") or []
    phrases = report.get("full_sample_phrase_matchers_seen") or {}
    labels = report.get("populated_labels") or {}
    mediums = report.get("medium_breakdown") or {}
    corr_full = int(report.get("correlated_synthetic_full_conversations") or 0)
    redaction_turns = int(report.get("full_sample_redaction_turns") or 0)
    interventions = int(report.get("full_sample_interventions") or 0)
    aa_signals = report.get("full_sample_agent_assist_signals") or {}
    unbridged = report.get("unbridged_variables") or []

    tabs.append(
        {
            "tab_name": "Executive Overview",
            "priority": "required",
            "rationale": (
                f"Baseline volume, containment, sentiment, and duration "
                f"coverage across {convs} sampled conversation(s)."
            ),
            "suggested_charts": [
                "Containment Rate Hero / Scorecard",
                "Total Sessions & Daily Ramp",
                "Contained vs Escalated by Application",
                "Average Sentiment & Handle Time",
            ],
        }
    )

    if qa_scorecards or custom_scorecards:
        sc_preview = ", ".join(sorted(qa_scorecards.keys())[:4]) or str(
            len(custom_scorecards)
        )
        tabs.append(
            {
                "tab_name": "Quality AI Outcomes & Experience",
                "priority": "high",
                "rationale": f"Detected QA scorecards ({sc_preview}).",
                "suggested_charts": [
                    "Quality AI Conversation Outcome Distribution",
                    "Escalation Initiator & AI Aversion Breakdown",
                    "QAI Guardrails / Agent Quality Pass Rates",
                    "Application Quality Scorecard Table",
                ],
            }
        )

    if tools or turns_lat > 0:
        tabs.append(
            {
                "tab_name": "Tool Telemetry & Latency SLOs",
                "priority": "high",
                "rationale": (
                    f"Detected {len(tools)} distinct tool(s) and {turns_lat} "
                    "turn(s) with measured end-to-end latency."
                ),
                "suggested_charts": [
                    "E2E Turn Latency Percentiles (p50 / p90 / p95)",
                    "SLO Compliance (% Turns <= Target ms)",
                    "Tool Invocation Volume & Reliability Matrix",
                    "Critical Path Breakdown (E2E vs LLM vs Tool)",
                ],
            }
        )

    if (
        mediums.get("PHONE_CALL", 0) > 0
        or redaction_turns > 0
        or interventions > 0
    ):
        tabs.append(
            {
                "tab_name": "Voice, Redaction & Supervisor Health",
                "priority": "medium",
                "rationale": (
                    f"Voice calls={mediums.get('PHONE_CALL', 0)}, "
                    f"redaction turns={redaction_turns}, "
                    f"supervisor interventions={interventions}."
                ),
                "suggested_charts": [
                    "Silence Percentage & Voice Quality Breakdown",
                    "Redaction Health & Findings by Info Type",
                    "Runtime Supervisor Intervention Triggers",
                ],
            }
        )

    if issues or issue_models or phrases:
        tabs.append(
            {
                "tab_name": "Topic Drivers & Phrase Highlights",
                "priority": "medium",
                "rationale": (
                    f"Detected {len(issue_models)} issue model(s), "
                    f"{len(issues)} populated issue(s), and "
                    f"{len(phrases)} phrase matchers."
                ),
                "suggested_charts": [
                    "Top Contact Drivers by Volume & Escalation Share",
                    "Average Handle Time by Issue Category",
                    "Phrase Matcher Trigger Counts",
                ],
            }
        )

    if any(aa_signals.values()):
        tabs.append(
            {
                "tab_name": "Agent Assist Adoption & ROI",
                "priority": "medium",
                "rationale": f"Detected Agent Assist signals: {aa_signals}.",
                "suggested_charts": [
                    "Knowledge Assist Trigger & Click-Through Rate",
                    "Summarization Edit Distance & Adoption",
                    "AI Coach & Smart Reply Usage",
                ],
            }
        )

    builtin_labels = {
        "sessionContained",
        "sessionEscalated",
        "agentRoleType",
        "lastTransferSubAgentNames",
        "isRepeatedCallerConversation",
        "userIdentifier",
    }
    custom_only = [k for k in labels if k not in builtin_labels]
    if custom_only or corr_full > 0 or unbridged:
        tabs.append(
            {
                "tab_name": "Custom Cohorts & Correlation Explorer",
                "priority": (
                    "high" if (custom_only or corr_full > 0) else "planned"
                ),
                "rationale": (
                    f"Custom labels={custom_only[:6]}, correlated FULL "
                    f"rows={corr_full}, unbridged CES "
                    f"variables={len(unbridged)}."
                ),
                "suggested_charts": [
                    "Cohort Containment & Volume by Custom Label",
                    "Multi-Leg Correlated Session Lookup Table",
                ],
            }
        )

    return tabs


def discover_corpus(
    project_id: str,
    location: str,
    max_conversations: int = 300,
    full_detail_sample: int = 25,
    filter_str: str | None = None,
    probe_sql: bool = False,
    agent_dir: str | None = None,
) -> dict[str, Any]:
    """Collects live corpus signals and optional local CES variable metadata."""
    client = DiscoveryClient(project_id=project_id, location=location)
    parent = client.parent

    # 1. Existing Dashboards
    dashboards_raw = client.get(f"{parent}/dashboards").get("dashboards", [])
    dashboards_summary = [
        {
            "id": d.get("name", "").split("/")[-1],
            "displayName": d.get("displayName", ""),
            "readOnly": bool(d.get("readOnly", False)),
            "tabs": len(((d.get("rootContainer") or {}).get("widgets")) or []),
        }
        for d in dashboards_raw
    ]

    # 2. QA Scorecards, Issue Models, Phrase Matchers, Labeling & Correlation
    scorecards: list[dict[str, Any]] = []
    try:
        sc_raw = client.get(f"{parent}/qaScorecards").get("qaScorecards", [])
        scorecards = [
            {
                "id": s.get("name", "").split("/")[-1],
                "displayName": s.get("displayName", ""),
            }
            for s in sc_raw
        ]
    except Exception as exc:  # noqa: BLE001
        scorecards = [{"error": str(exc)}]

    issue_models: list[dict[str, Any]] = []
    try:
        im_raw = client.get(f"{parent}/issueModels").get("issueModels", [])
        issue_models = [
            {
                "id": m.get("name", "").split("/")[-1],
                "displayName": m.get("displayName", ""),
                "state": m.get("state", ""),
            }
            for m in im_raw
        ]
    except Exception:  # noqa: BLE001, S110
        pass

    phrase_matchers: list[dict[str, Any]] = []
    try:
        pm_raw = client.get(f"{parent}/phraseMatchers").get(
            "phraseMatchers", []
        )
        phrase_matchers = [
            {
                "id": p.get("name", "").split("/")[-1],
                "displayName": p.get("displayName", ""),
                "active": bool(p.get("active", False)),
            }
            for p in pm_raw
        ]
    except Exception:  # noqa: BLE001, S110
        pass

    auto_label_rules: list[dict[str, Any]] = []
    try:
        al_raw = client.get(f"{parent}/autoLabelingRules").get(
            "autoLabelingRules", []
        )
        auto_label_rules = [
            {
                "id": r.get("name", "").split("/")[-1],
                "labelKey": r.get("labelKey", ""),
                "active": bool(r.get("active", False)),
                "conditions_count": len(r.get("conditions") or []),
            }
            for r in al_raw
        ]
    except Exception:  # noqa: BLE001, S110
        pass

    correlation_status: dict[str, Any] = {"configured": False, "rules": []}
    try:
        cc = client.get(f"{parent}/correlationConfig")
        rules = (
            (cc.get("fullConversationConfig") or {}).get("correlationRules")
        ) or []
        correlation_status = {
            "configured": bool(rules),
            "rules": [
                {
                    "ruleId": r.get("ruleId", ""),
                    "active": bool(r.get("active", False)),
                    "joinKeyExpression": r.get("joinKeyExpression", ""),
                }
                for r in rules
            ],
        }
    except Exception:  # noqa: BLE001, S110
        pass

    # 3. Sample Conversations (BASIC view pagination up to max_conversations)
    convs: list[dict[str, Any]] = []
    page_token: str | None = None
    while len(convs) < max_conversations:
        batch_size = min(100, max_conversations - len(convs))
        params: dict[str, Any] = {"pageSize": batch_size, "view": "BASIC"}
        if filter_str:
            params["filter"] = filter_str
        if page_token:
            params["pageToken"] = page_token
        res = client.get(f"{parent}/conversations", params=params)
        items = res.get("conversations", [])
        convs.extend(items)
        page_token = res.get("nextPageToken")
        if not page_token or not items:
            break

    has_more = bool(page_token)
    medium_counts: Counter[str] = Counter()
    agent_counts: Counter[str] = Counter()
    agent_names: dict[str, str] = {}
    agent_types: dict[str, str] = {}
    label_keys: Counter[str] = Counter()
    label_samples: dict[str, Counter[str]] = defaultdict(Counter)
    start_times: list[str] = []
    correlated_full_count = 0
    correlation_types_seen: Counter[str] = Counter()

    for c in convs:
        medium_counts[c.get("medium") or "UNSPECIFIED"] += 1
        st = c.get("startTime") or c.get("createTime")
        if st:
            start_times.append(st)

        aid = c.get("agentId") or ""
        qm_agents = (c.get("qualityMetadata") or {}).get("agentInfo") or []
        if qm_agents:
            for a in qm_agents:
                ag_id = a.get("agentId") or aid or "UNKNOWN"
                agent_counts[ag_id] += 1
                if a.get("displayName"):
                    agent_names[ag_id] = a["displayName"]
                if a.get("agentType"):
                    agent_types[ag_id] = a["agentType"]
        elif aid:
            agent_counts[aid] += 1
        else:
            agent_counts["UNSPECIFIED"] += 1

        for k, v in (c.get("labels") or {}).items():
            label_keys[k] += 1
            if len(label_samples[k]) < 8:
                label_samples[k][str(v)] += 1

        corr_types = (c.get("correlationInfo") or {}).get(
            "correlationTypes"
        ) or []
        for ct in corr_types:
            correlation_types_seen[ct] += 1
        if "FULL" in corr_types and "SEGMENT" not in corr_types:
            correlated_full_count += 1

    # 4. Inspect FULL-view sample for QA results, issues, phrases, CES latency
    qa_tags: Counter[str] = Counter()
    qa_scorecards_seen: Counter[str] = Counter()
    issues_seen: Counter[str] = Counter()
    phrases_seen: Counter[str] = Counter()
    tools_seen: Counter[str] = Counter()
    turns_with_e2e_latency = 0
    turns_with_llm_latency = 0
    turns_with_tts_latency = 0
    summaries_present = 0
    redaction_turns = 0
    interventions_seen = 0
    aa_signals: Counter[str] = Counter()

    for c in convs[:full_detail_sample]:
        name = c.get("name")
        if not name:
            continue
        try:
            full_c = client.get(name, params={"view": "FULL"})
        except Exception:  # noqa: BLE001
            continue
        if full_c.get("latestSummary"):
            summaries_present += 1
        ces_iv = full_c.get("cesAgentInterventionAggregatedStatus") or {}
        if ces_iv.get("hasAgentIntervention"):
            interventions_seen += int(ces_iv.get("totalInterventionCount") or 1)

        analysis = full_c.get("latestAnalysis") or {}
        annot = analysis.get("analysisResult") or {}
        call_meta = annot.get("callAnalysisMetadata") or {}

        for sc in call_meta.get("qaScorecardResults") or []:
            sc_rev = str(sc.get("qaScorecardRevisionId") or "")
            sc_id = (
                sc_rev.rsplit("/qaScorecards/", maxsplit=1)[-1].split(
                    "/", maxsplit=1
                )[0]
                if "/qaScorecards/" in sc_rev
                else (sc_rev or "unknown")
            )
            qa_scorecards_seen[sc_id] += 1
            for ans in sc.get("qaAnswers") or []:
                for tag in ans.get("qaQuestionTags") or []:
                    qa_tags[tag] += 1

        for iss in (call_meta.get("issueModelResult") or {}).get(
            "issues"
        ) or []:
            iname = iss.get("displayName") or iss.get("issue")
            if iname:
                issues_seen[iname] += 1

        for pm_id, pm_data in (call_meta.get("phraseMatchers") or {}).items():
            pname = (
                pm_data.get("displayName")
                if isinstance(pm_data, dict)
                else None
            ) or pm_id
            phrases_seen[str(pname)] += 1

        for ra in full_c.get("runtimeAnnotations") or []:
            if ra.get("articleSuggestion"):
                aa_signals["article_suggestion"] += 1
            if ra.get("faqAnswer"):
                aa_signals["faq_answer"] += 1
            if ra.get("smartReply"):
                aa_signals["smart_reply"] += 1
            if ra.get("conversationSummarizationSuggestion"):
                aa_signals["summarization"] += 1

            ces = ra.get("cesTurnAnnotation") or {}
            if ces.get("endToEndLatencyMs") or ces.get("turnLatencyMs"):
                turns_with_e2e_latency += 1
            if ces.get("redactionOutcome") or ces.get("redactionHealth"):
                redaction_turns += 1
            for msg in ces.get("messages") or []:
                for ch in msg.get("chunks") or []:
                    if ch.get("llmLatencyMs"):
                        turns_with_llm_latency += 1
                    if ch.get("ttsLatencyMs"):
                        turns_with_tts_latency += 1
                    fc = ch.get("toolCall") or {}
                    tname = (
                        fc.get("displayName")
                        or ((fc.get("tool") or "").split("/")[-1])
                    )
                    if tname:
                        tools_seen[tname] += 1

    start_times.sort()
    report: dict[str, Any] = {
        "project_id": project_id,
        "location": location,
        "existing_dashboards": dashboards_summary,
        "sampled_conversations": len(convs),
        "has_more_conversations": has_more,
        "earliest_sampled_time": start_times[0] if start_times else None,
        "latest_sampled_time": start_times[-1] if start_times else None,
        "correlated_synthetic_full_conversations": correlated_full_count,
        "correlation_types_seen": dict(correlation_types_seen),
        "correlation_config": correlation_status,
        "medium_breakdown": dict(medium_counts),
        "agent_id_breakdown": [
            {
                "agent_id": aid,
                "display_name": agent_names.get(aid, ""),
                "agent_type": agent_types.get(aid, ""),
                "conversations": cnt,
            }
            for aid, cnt in agent_counts.most_common(25)
        ],
        "populated_labels": {
            k: {
                "count": cnt,
                "top_values": dict(label_samples[k].most_common(5)),
            }
            for k, cnt in label_keys.most_common(40)
        },
        "custom_qa_scorecards": scorecards,
        "issue_models": issue_models,
        "phrase_matchers": phrase_matchers,
        "auto_labeling_rules": auto_label_rules,
        "full_sample_inspected": min(len(convs), full_detail_sample),
        "full_sample_summaries_count": summaries_present,
        "full_sample_qa_scorecards": dict(qa_scorecards_seen.most_common(20)),
        "full_sample_qa_tags": dict(qa_tags.most_common(25)),
        "full_sample_issues_seen": dict(issues_seen.most_common(25)),
        "full_sample_phrase_matchers_seen": dict(phrases_seen.most_common(25)),
        "full_sample_tools_seen": dict(tools_seen.most_common(25)),
        "full_sample_turns_with_e2e_latency": turns_with_e2e_latency,
        "full_sample_turns_with_llm_latency": turns_with_llm_latency,
        "full_sample_turns_with_tts_latency": turns_with_tts_latency,
        "full_sample_redaction_turns": redaction_turns,
        "full_sample_interventions": interventions_seen,
        "full_sample_agent_assist_signals": dict(aa_signals),
    }

    if probe_sql:
        probes = run_sql_probes(client)
        report["sql_probes"] = probes
        report["restricted_view_detected"] = (
            probes.get("agent_display_name_access", {}).get("status")
            == "sql_error"
            or probes.get("custom_labels_access", {}).get("status")
            == "sql_error"
        )

    if agent_dir:
        local_scan = scan_agent_dir(agent_dir)
        bridged_keys = {
            r["labelKey"] for r in auto_label_rules if r.get("labelKey")
        }
        bridged_keys.update(label_keys.keys())
        unbridged = [
            v
            for v in local_scan["unique_variables"]
            if v["name"] not in bridged_keys
        ]
        report["local_agent_scan"] = local_scan
        report["unbridged_variables"] = unbridged

    report["recommended_dashboard_tabs"] = _build_recommended_tabs(report)
    return report


def main() -> int:
    """CLI entrypoint for live or offline corpus discovery."""
    parser = argparse.ArgumentParser(
        description=(
            "Discover live or local CES + CX Insights corpus shape "
            "before building dashboards."
        )
    )
    parser.add_argument(
        "--project-id",
        help="GCP Project ID (optional with --agent-dir --offline).",
    )
    parser.add_argument(
        "--location",
        help=(
            "CX Insights location (e.g. us, global, us-central1, "
            "europe-west1, eu)."
        ),
    )
    parser.add_argument(
        "--auto-locate",
        action="store_true",
        help=(
            "Probe us, global, us-central1, europe-west1, and eu to pick "
            "active region."
        ),
    )
    parser.add_argument(
        "--agent-dir",
        help=(
            "Optional local CES agent directory or app.json path to scan "
            "variableDeclarations."
        ),
    )
    parser.add_argument(
        "--offline",
        action="store_true",
        help=(
            "Run local --agent-dir variable scan offline without calling "
            "GCP APIs."
        ),
    )
    parser.add_argument(
        "--probe-sql",
        action="store_true",
        help=(
            "Execute lightweight :generativeInsights probes against "
            "{INSIGHT_DASH_VIEW}."
        ),
    )
    parser.add_argument(
        "--max-conversations",
        type=int,
        default=300,
        help="Max conversations to scan in BASIC view (default: 300).",
    )
    parser.add_argument(
        "--full-sample",
        type=int,
        default=25,
        help="Number of conversations to inspect in FULL view (default: 25).",
    )
    parser.add_argument(
        "--filter", help="Optional AIP-160 conversation filter."
    )
    parser.add_argument("--out", help="Optional path to write JSON report.")
    args = parser.parse_args()

    if args.offline or (args.agent_dir and not args.project_id):
        if not args.agent_dir:
            print("Error: --offline requires --agent-dir.", file=sys.stderr)
            return 1
        scan = scan_agent_dir(args.agent_dir)
        report: dict[str, Any] = {
            "mode": "offline_agent_scan",
            "local_agent_scan": scan,
            "unbridged_variables": scan["unique_variables"],
        }
        report["recommended_dashboard_tabs"] = _build_recommended_tabs(report)
    else:
        if not args.project_id:
            print(
                "Error: --project-id is required unless running offline "
                "--agent-dir scan.",
                file=sys.stderr,
            )
            return 1

        location_probe: list[dict[str, Any]] | None = None
        if args.auto_locate and not args.location:
            location, location_probe = auto_locate_project(args.project_id)
        else:
            location = args.location or "us"

        report = discover_corpus(
            project_id=args.project_id,
            location=location,
            max_conversations=args.max_conversations,
            full_detail_sample=args.full_sample,
            filter_str=args.filter,
            probe_sql=args.probe_sql,
            agent_dir=args.agent_dir,
        )
        if location_probe is not None:
            report["location_probe"] = location_probe

    formatted = json.dumps(report, indent=2)
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(formatted + "\n", encoding="utf-8")
        print(f"Wrote discovery report to {args.out}")
    print(formatted)
    return 0


if __name__ == "__main__":
    sys.exit(main())
