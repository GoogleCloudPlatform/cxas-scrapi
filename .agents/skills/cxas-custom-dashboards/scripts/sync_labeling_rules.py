#!/usr/bin/env python3
"""Validate, test, list, pull, diff, push, and backfill CX Insights rules.

Declarative CLI for CX Insights (`v1`):
  - `AutoLabelingRule` (`projects/{p}/locations/{l}/autoLabelingRules`)
  - `CorrelationConfig` (`projects/{p}/locations/{l}/correlationConfig`)

Authentication uses `GOOGLE_ACCESS_TOKEN`, `google.auth.default()`, or
`gcloud` fallback, and sends `x-goog-user-project` for quota attribution.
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
import copy
import http
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import requests
import yaml
from requests.adapters import HTTPAdapter
from urllib3.util import Retry

try:
    import google.auth
    from google.auth.transport.requests import Request as GoogleAuthRequest
except ImportError:
    google = None  # type: ignore[assignment]
    GoogleAuthRequest = None  # type: ignore[assignment,misc]

RULE_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
VALID_LABEL_KEY_TYPES = {
    "LABEL_KEY_TYPE_UNSPECIFIED",
    "LABEL_KEY_TYPE_CUSTOM",
    "LABEL_KEY_TYPE_SYSTEM",
}

UNVERIFIED_CEL_HELPERS = (
    "containsSubAgent(",
    "hasSessionParam(",
    "hasCallerSentiment(",
    "hasAgentSentiment(",
    "hasEntity(",
    "hasIntent(",
)

CLOUD_PLATFORM_SCOPE = "https://www.googleapis.com/auth/cloud-platform"

TRANSIENT_HTTP_CODES = (
    http.HTTPStatus.TOO_MANY_REQUESTS,
    http.HTTPStatus.INTERNAL_SERVER_ERROR,
    http.HTTPStatus.BAD_GATEWAY,
    http.HTTPStatus.SERVICE_UNAVAILABLE,
    http.HTTPStatus.GATEWAY_TIMEOUT,
)

PLACEHOLDER_PROJECT_IDS = {
    "",
    "your-gcp-project-id",
    "your_gcp_project_id",
    "your-project-id",
    "project_id",
}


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


class LabelingClient:
    """REST client for CX Insights AutoLabelingRule & CorrelationConfig."""

    def __init__(self, project_id: str, location: str = "us") -> None:
        if (
            not project_id
            or project_id.strip().lower() in PLACEHOLDER_PROJECT_IDS
        ):
            raise ValueError(
                f"Invalid placeholder project_id {project_id!r}. Pass a real "
                "GCP project via --project-id or update project_id in YAML."
            )
        self.project_id = project_id
        self.location = location
        self.parent = f"projects/{project_id}/locations/{location}"
        host = "contactcenterinsights.googleapis.com"
        if location and location != "global":
            self.base_url = f"https://{location}-{host}/v1"
        else:
            self.base_url = f"https://{host}/v1"

        self.session = requests.Session()
        retry = Retry(
            total=5,
            backoff_factor=1.0,
            status_forcelist=TRANSIENT_HTTP_CODES,
            allowed_methods=("GET", "PATCH"),
        )
        self.session.mount("https://", HTTPAdapter(max_retries=retry))
        self._token: str | None = None

    def _headers(self) -> dict[str, str]:
        if not self._token:
            self._token = get_access_token()
        return {
            "Authorization": f"Bearer {self._token}",
            "Content-Type": "application/json; charset=utf-8",
            "x-goog-user-project": self.project_id,
        }

    def request(
        self,
        method: str,
        path: str,
        data: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        timeout: float = 60.0,
        retry_transient_post: bool = False,
    ) -> Any:
        url = f"{self.base_url}/{path.lstrip('/')}"
        attempts = 4 if (method == "POST" and retry_transient_post) else 1
        transient_vals = {int(c) for c in TRANSIENT_HTTP_CODES}
        resp: requests.Response | None = None
        for attempt in range(attempts):
            resp = self.session.request(
                method=method,
                url=url,
                headers=self._headers(),
                json=data,
                params=params,
                timeout=timeout,
            )
            if resp.status_code == 401 and not os.environ.get(
                "GOOGLE_ACCESS_TOKEN"
            ):
                self._token = get_access_token()
                resp = self.session.request(
                    method=method,
                    url=url,
                    headers=self._headers(),
                    json=data,
                    params=params,
                    timeout=timeout,
                )
            if (
                method == "POST"
                and retry_transient_post
                and resp.status_code in transient_vals
                and attempt < attempts - 1
            ):
                time.sleep(float(2**attempt))
                continue
            break

        assert resp is not None
        if not resp.ok:
            raise RuntimeError(
                f"HTTP {resp.status_code} {method} {url}: {resp.text}"
            )
        if resp.status_code == 204 or not resp.text:
            return None
        return resp.json()

    def list_rules(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        token: str | None = None
        while True:
            params: dict[str, Any] = {"pageSize": 100}
            if token:
                params["pageToken"] = token
            data = self.request(
                "GET", f"{self.parent}/autoLabelingRules", params=params
            )
            out.extend(data.get("autoLabelingRules", []))
            token = data.get("nextPageToken")
            if not token:
                return out

    def create_rule(
        self, rule_id: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        return self.request(
            "POST",
            f"{self.parent}/autoLabelingRules",
            data=payload,
            params={"autoLabelingRuleId": rule_id},
        )

    def update_rule(
        self,
        name: str,
        payload: dict[str, Any],
        update_mask: list[str] | str | None = None,
    ) -> dict[str, Any]:
        body = {**payload, "name": name}
        if isinstance(update_mask, (list, tuple)):
            mask = ",".join(update_mask)
        elif isinstance(update_mask, str) and update_mask:
            mask = update_mask
        else:
            mask = (
                "active,displayName,description,labelKeyType,"
                "labelKey,conditions"
            )
        return self.request(
            "PATCH",
            name,
            data=body,
            params={"updateMask": mask},
        )

    def delete_rule(self, name_or_id: str) -> None:
        name = (
            name_or_id
            if name_or_id.startswith("projects/")
            else f"{self.parent}/autoLabelingRules/{name_or_id}"
        )
        self.request("DELETE", name)

    def test_rule(
        self, conversation: dict[str, Any], rule: dict[str, Any]
    ) -> dict[str, Any]:
        return self.request(
            "POST",
            f"{self.parent}/autoLabelingRules:test",
            data={"conversation": conversation, "autoLabelingRule": rule},
            retry_transient_post=True,
        )

    def list_conversations(
        self,
        filter_str: str | None = None,
        max_conversations: int = 100,
    ) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        token: str | None = None
        while len(out) < max_conversations:
            batch_size = min(100, max_conversations - len(out))
            params: dict[str, Any] = {"pageSize": batch_size, "view": "BASIC"}
            if filter_str:
                params["filter"] = filter_str
            if token:
                params["pageToken"] = token
            data = self.request(
                "GET", f"{self.parent}/conversations", params=params
            )
            items = data.get("conversations", [])
            out.extend(items)
            token = data.get("nextPageToken")
            if not token or not items:
                break
        return out

    def get_conversation(self, name: str) -> dict[str, Any]:
        target = (
            name
            if name.startswith("projects/")
            else f"{self.parent}/conversations/{name}"
        )
        return self.request("GET", target, params={"view": "FULL"})

    def patch_conversation_labels(
        self, name: str, labels: dict[str, str]
    ) -> dict[str, Any]:
        target = (
            name
            if name.startswith("projects/")
            else f"{self.parent}/conversations/{name}"
        )
        return self.request(
            "PATCH",
            target,
            data={"name": target, "labels": labels},
            params={"updateMask": "labels"},
        )

    def get_correlation_config(self) -> dict[str, Any]:
        try:
            return self.request("GET", f"{self.parent}/correlationConfig") or {}
        except RuntimeError as exc:
            if "HTTP 404" in str(exc):
                return {}
            raise

    def update_correlation_config(
        self, full_conversation_config: dict[str, Any]
    ) -> dict[str, Any]:
        name = f"{self.parent}/correlationConfig"
        body = {
            "name": name,
            "fullConversationConfig": full_conversation_config,
        }
        return self.request(
            "PATCH",
            name,
            data=body,
            params={"updateMask": "fullConversationConfig"},
        )

    def test_correlation_config(
        self,
        full_conversation_config: dict[str, Any],
        conversations: list[dict[str, Any]] | None = None,
        filter_str: str | None = None,
        max_sample_count: int = 100,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "location": self.parent,
            "correlationConfig": {
                "fullConversationConfig": full_conversation_config,
            },
        }
        if conversations is not None:
            body["conversations"] = {"conversations": conversations}
        elif filter_str:
            body["filter"] = filter_str
            body["maxSampleCount"] = max_sample_count
        else:
            body["maxSampleCount"] = max_sample_count

        op = self.request(
            "POST",
            f"{self.parent}:testCorrelationConfig",
            data=body,
            retry_transient_post=True,
        )
        deadline = time.monotonic() + 90.0
        while not op.get("done", False):
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f"Timed out waiting for LRO {op.get('name')}"
                )
            time.sleep(1.0)
            op = self.request("GET", op["name"])
        return op


def _get_rules_list(data: dict[str, Any]) -> list[dict[str, Any]]:
    rules = data.get("auto_labeling_rules")
    if rules is None:
        rules = data.get("autolabeling_rules")
    if rules is None:
        rules = data.get("autoLabelingRules")
    return rules if isinstance(rules, list) else []


def _get_corr_section(data: dict[str, Any]) -> dict[str, Any] | None:
    cc = data.get("correlation_config") or data.get("correlationConfig")
    return cc if isinstance(cc, dict) else None


def _normalize_rule(rule: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    label_key = str(rule.get("label_key") or rule.get("labelKey") or "").strip()
    rule_id = str(
        rule.get("rule_id")
        or rule.get("ruleId")
        or (
            rule.get("name", "").split("/")[-1]
            if rule.get("name")
            else label_key
        )
    ).strip()
    display_name = str(
        rule.get("display_name") or rule.get("displayName") or rule_id
    )
    desc = str(rule.get("description") or "")
    active = bool(rule.get("active", True))
    key_type = str(
        rule.get("label_key_type")
        or rule.get("labelKeyType")
        or "LABEL_KEY_TYPE_CUSTOM"
    ).upper()

    conds: list[dict[str, str]] = []
    for c in rule.get("conditions") or []:
        if isinstance(c, dict):
            conds.append(
                {
                    "condition": str(c.get("condition") or ""),
                    "value": str(c.get("value") or ""),
                }
            )

    payload = {
        "displayName": display_name,
        "description": desc,
        "active": active,
        "labelKeyType": key_type,
        "labelKey": label_key,
        "conditions": conds,
    }
    return rule_id, payload


def _normalize_correlation_config(
    corr: dict[str, Any],
) -> dict[str, Any]:
    fcc = (
        corr.get("full_conversation_config")
        or corr.get("fullConversationConfig")
        or {}
    )
    raw_rules = (
        fcc.get("correlation_rules") or fcc.get("correlationRules") or []
    )
    rules_out: list[dict[str, Any]] = []
    for r in raw_rules:
        if not isinstance(r, dict):
            continue
        entry: dict[str, Any] = {
            "ruleId": str(r.get("rule_id") or r.get("ruleId") or "").strip(),
            "active": bool(r.get("active", True)),
            "joinKeyExpression": str(
                r.get("join_key_expression") or r.get("joinKeyExpression") or ""
            ),
        }
        constraint = str(
            r.get("constraint_expression")
            or r.get("constraintExpression")
            or ""
        ).strip()
        if constraint:
            entry["constraintExpression"] = constraint
        rules_out.append(entry)
    return {"correlationRules": rules_out}


def validate_labeling_dict(data: dict[str, Any]) -> tuple[list[str], list[str]]:
    """Validates AutoLabelingRule and CorrelationConfig YAML structure & CEL."""
    errors: list[str] = []
    warnings: list[str] = []
    if not isinstance(data, dict):
        return ["YAML root must be a dictionary."], warnings

    rules = _get_rules_list(data)
    corr = _get_corr_section(data)
    if not rules and corr is None:
        errors.append(
            "YAML must define 'auto_labeling_rules' and/or "
            "'correlation_config'."
        )
        return errors, warnings

    seen_ids: set[str] = set()
    seen_keys: set[str] = set()
    for idx, rule in enumerate(rules):
        ctx = f"auto_labeling_rules[{idx}]"
        if not isinstance(rule, dict):
            errors.append(f"{ctx}: rule must be a dictionary.")
            continue

        rid, payload = _normalize_rule(rule)
        if not rid:
            errors.append(f"{ctx}: missing 'rule_id' or 'label_key'.")
        elif not RULE_ID_RE.match(rid):
            errors.append(
                f"{ctx} ('{rid}'): invalid rule_id; must match "
                "`^[a-zA-Z0-9_-]{1,64}$`."
            )
        if rid in seen_ids:
            errors.append(f"{ctx}: duplicate rule_id '{rid}'.")
        seen_ids.add(rid)

        lkey = payload["labelKey"]
        if not lkey:
            errors.append(f"{ctx} ('{rid}'): missing 'label_key'.")
        elif len(lkey) > 128:
            errors.append(f"{ctx} ('{rid}'): label_key exceeds 128 chars.")
        if lkey in seen_keys:
            errors.append(f"{ctx}: duplicate label_key '{lkey}'.")
        seen_keys.add(lkey)

        if payload["labelKeyType"] not in VALID_LABEL_KEY_TYPES:
            errors.append(
                f"{ctx} ('{rid}'): invalid label_key_type "
                f"'{payload['labelKeyType']}'."
            )
        elif (
            payload["labelKeyType"] == "LABEL_KEY_TYPE_CUSTOM"
            and rid
            and lkey
            and rid != lkey
        ):
            warnings.append(
                f"{ctx} ('{rid}'): Insights custom AutoLabelingRule resource "
                f"ID conventionally matches label_key ('{lkey}')."
            )

        conds = payload["conditions"]
        if not conds:
            errors.append(f"{ctx} ('{rid}'): 'conditions' must be non-empty.")
            continue

        for cidx, cond in enumerate(conds):
            if not cond["value"].strip():
                errors.append(
                    f"{ctx} ('{rid}').conditions[{cidx}]: missing CEL 'value'."
                )
            for expr_field in ("condition", "value"):
                expr = cond[expr_field]
                for helper in UNVERIFIED_CEL_HELPERS:
                    if helper in expr:
                        errors.append(
                            f"{ctx} ('{rid}').conditions[{cidx}].{expr_field}: "
                            f"uses non-existent CEL helper '{helper}...)'; use "
                            "verified helpers (`get_session_params`, "
                            "`get_last_subagent`, `runtimeAnnotations`, or "
                            "`transcript.transcriptSegments`)."
                        )
                if "get_last_session_param(" in expr:
                    warnings.append(
                        f"{ctx} ('{rid}').conditions[{cidx}].{expr_field}: "
                        "`get_last_session_param()` is rollout-dependent and "
                        "may return `undeclared reference` in production; "
                        "prefer `get_session_params(...)` for STRING or "
                        "chunk traversal on `updatedVariables` for typed vars."
                    )
        if conds[-1]["condition"].strip():
            warnings.append(
                f"{ctx} ('{rid}'): no trailing fallback (`condition: \"\"`). "
                "Unmatched conversations remain unlabeled."
            )

    if corr is not None:
        fcc = corr.get("full_conversation_config") or corr.get(
            "fullConversationConfig"
        )
        if not isinstance(fcc, dict):
            errors.append(
                "correlation_config: missing 'full_conversation_config' dict."
            )
        else:
            raw_rules = fcc.get("correlation_rules") or fcc.get(
                "correlationRules"
            )
            if not isinstance(raw_rules, list):
                errors.append(
                    "correlation_config.full_conversation_config: "
                    "'correlation_rules' must be a list."
                )
            else:
                seen_corr_ids: set[str] = set()
                for cidx, crule in enumerate(raw_rules):
                    cctx = f"correlation_rules[{cidx}]"
                    if not isinstance(crule, dict):
                        errors.append(f"{cctx}: must be a dictionary.")
                        continue
                    crid = str(
                        crule.get("rule_id") or crule.get("ruleId") or ""
                    ).strip()
                    jkey = str(
                        crule.get("join_key_expression")
                        or crule.get("joinKeyExpression")
                        or ""
                    ).strip()
                    if not crid:
                        errors.append(f"{cctx}: missing 'rule_id'.")
                    elif crid in seen_corr_ids:
                        errors.append(f"{cctx}: duplicate rule_id '{crid}'.")
                    seen_corr_ids.add(crid)
                    if not jkey:
                        errors.append(
                            f"{cctx} ('{crid}'): missing 'join_key_expression'."
                        )

    return errors, warnings


def load_labeling_yaml(file_path: str | Path) -> dict[str, Any]:
    """Loads and validates a labeling rules YAML file."""
    path = Path(file_path)
    if not path.exists():
        raise FileNotFoundError(f"Labeling YAML not found: {file_path}")
    with open(path, encoding="utf-8") as f:
        data = yaml.safe_load(f)
    if not isinstance(data, dict):
        raise ValueError(f"Expected mapping at YAML root in {file_path}.")
    errors, warnings = validate_labeling_dict(data)
    for w in warnings:
        print(f"[WARN] {w}", file=sys.stderr)
    if errors:
        raise ValueError("Validation failed:\n - " + "\n - ".join(errors))
    return data


def _norm_conditions(
    conds: list[dict[str, Any]] | None,
) -> list[dict[str, str]]:
    return [
        {
            "condition": str(c.get("condition") or ""),
            "value": str(c.get("value") or ""),
        }
        for c in (conds or [])
    ]


def _changed_rule_fields(
    remote: dict[str, Any], local: dict[str, Any]
) -> list[str]:
    changed: list[str] = []
    for field in (
        "displayName",
        "description",
        "active",
        "labelKeyType",
        "labelKey",
    ):
        if field == "active":
            if bool(remote.get("active", False)) != bool(
                local.get("active", False)
            ):
                changed.append("active")
        elif (remote.get(field) or "") != (local.get(field) or ""):
            changed.append(field)
    if _norm_conditions(remote.get("conditions")) != _norm_conditions(
        local.get("conditions")
    ):
        changed.append("conditions")
    return changed


def _norm_corr_rules_for_diff(
    rules: list[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for r in rules or []:
        entry: dict[str, Any] = {
            "ruleId": str(r.get("ruleId") or ""),
            "active": bool(r.get("active", False)),
            "joinKeyExpression": str(r.get("joinKeyExpression") or ""),
        }
        c = str(r.get("constraintExpression") or "").strip()
        if c:
            entry["constraintExpression"] = c
        out.append(entry)
    return out


def cmd_list(client: LabelingClient) -> int:
    """Lists remote autoLabelingRules and correlationConfig."""
    rules = client.list_rules()
    print(f"Found {len(rules)} AutoLabelingRule(s) in {client.parent}:")
    for r in rules:
        rid = r.get("name", "").rsplit("/", 1)[-1]
        print(
            f"  - {rid} (labelKey={r.get('labelKey')}, "
            f"active={r.get('active')}, "
            f"conditions={len(r.get('conditions') or [])})"
        )
    cc = client.get_correlation_config()
    crules = (
        (cc.get("fullConversationConfig") or {}).get("correlationRules")
    ) or []
    print(
        f"\nCorrelationConfig ({client.parent}/correlationConfig): "
        f"{len(crules)} rule(s)"
    )
    for cr in crules:
        print(
            f"  - {cr.get('ruleId')} (active={cr.get('active')}, "
            f"joinKey={cr.get('joinKeyExpression')})"
        )
    return 0


def cmd_pull(client: LabelingClient, out_path: str) -> int:
    """Exports remote AutoLabelingRules and CorrelationConfig to YAML."""
    rules = client.list_rules()
    cc = client.get_correlation_config()
    exported_rules: list[dict[str, Any]] = []
    for r in rules:
        rid = r.get("name", "").rsplit("/", 1)[-1]
        entry: dict[str, Any] = {
            "rule_id": rid,
            "display_name": r.get("displayName", rid),
            "description": r.get("description", ""),
            "active": bool(r.get("active", True)),
            "label_key_type": r.get("labelKeyType", "LABEL_KEY_TYPE_CUSTOM"),
            "label_key": r.get("labelKey", rid),
            "conditions": _norm_conditions(r.get("conditions")),
        }
        exported_rules.append(entry)

    out_dict: dict[str, Any] = {
        "version": "1.0",
        "project_id": client.project_id,
        "location": client.location,
        "auto_labeling_rules": exported_rules,
    }
    crules = (
        (cc.get("fullConversationConfig") or {}).get("correlationRules")
    ) or []
    if crules:
        out_dict["correlation_config"] = {
            "full_conversation_config": {
                "correlation_rules": [
                    {
                        "rule_id": cr.get("ruleId", ""),
                        "active": bool(cr.get("active", True)),
                        "join_key_expression": cr.get("joinKeyExpression", ""),
                        **(
                            {
                                "constraint_expression": cr[
                                    "constraintExpression"
                                ]
                            }
                            if cr.get("constraintExpression")
                            else {}
                        ),
                    }
                    for cr in crules
                ]
            }
        }

    p = Path(out_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        yaml.safe_dump(
            out_dict,
            f,
            sort_keys=False,
            default_flow_style=False,
            allow_unicode=True,
        )
    print(
        f"Exported {len(exported_rules)} auto_labeling_rule(s) and "
        f"{len(crules)} correlation rule(s) to {out_path}"
    )
    return 0


def _compute_diff(
    data: dict[str, Any], client: LabelingClient
) -> dict[str, Any]:
    remote_rules = client.list_rules()
    remote_by_id: dict[str, dict[str, Any]] = {}
    remote_ids_by_label_key: dict[str, list[str]] = {}
    for r in remote_rules:
        rid = r.get("name", "").rsplit("/", 1)[-1]
        if rid:
            remote_by_id[rid] = r
            lkey = str(r.get("labelKey") or "")
            remote_ids_by_label_key.setdefault(lkey, []).append(rid)

    to_create: list[tuple[str, dict[str, Any]]] = []
    to_update: list[tuple[str, str, dict[str, Any], list[str]]] = []
    unchanged: list[str] = []
    seen_ids: set[str] = set()

    for rule in _get_rules_list(data):
        rid, local = _normalize_rule(rule)
        has_explicit_id = bool(
            rule.get("rule_id") or rule.get("ruleId") or rule.get("name")
        )
        if rid not in remote_by_id and not has_explicit_id:
            # Match console-created numeric rule IDs uniquely by labelKey.
            candidates = [
                cand
                for cand in remote_ids_by_label_key.get(local["labelKey"], [])
                if cand not in seen_ids
            ]
            if len(candidates) == 1:
                rid = candidates[0]

        seen_ids.add(rid)
        if rid not in remote_by_id:
            to_create.append((rid, local))
        else:
            changed = _changed_rule_fields(remote_by_id[rid], local)
            if changed:
                to_update.append(
                    (rid, remote_by_id[rid]["name"], local, changed)
                )
            else:
                unchanged.append(rid)

    to_delete = [
        r["name"]
        for rid, r in remote_by_id.items()
        if rid not in seen_ids and r.get("name")
    ]

    corr = _get_corr_section(data)
    corr_action = "none"
    local_corr_cfg: dict[str, Any] | None = None
    if corr is not None:
        local_corr_cfg = _normalize_correlation_config(corr)
        remote_cc = client.get_correlation_config()
        remote_crules = _norm_corr_rules_for_diff(
            (remote_cc.get("fullConversationConfig") or {}).get(
                "correlationRules"
            )
        )
        local_crules = _norm_corr_rules_for_diff(
            local_corr_cfg.get("correlationRules")
        )
        if not remote_cc and local_crules:
            corr_action = "create_or_update"
        elif remote_crules != local_crules:
            corr_action = "update"
        else:
            corr_action = "unchanged"

    lines = ["=== CX Insights AutoLabelingRules & CorrelationConfig Diff ==="]
    for rid, local in to_create:
        lines.append(
            f"  [+] CREATE rule '{rid}' (labelKey={local['labelKey']})"
        )
    for rid, _, local, fields in to_update:
        lines.append(
            f"  [~] UPDATE rule '{rid}' "
            f"(labelKey={local['labelKey']}, fields={','.join(fields)})"
        )
    for rid in unchanged:
        lines.append(f"  [=] MATCH  rule '{rid}'")
    for name in to_delete:
        lines.append(
            f"  [-] REMOTE rule '{name.rsplit('/', 1)[-1]}' not in YAML "
            "(preserved unless --force)"
        )
    if corr is not None:
        lines.append(f"  [CorrelationConfig] status={corr_action}")

    return {
        "to_create": to_create,
        "to_update": to_update,
        "to_delete": to_delete,
        "unchanged": unchanged,
        "corr_action": corr_action,
        "local_corr_cfg": local_corr_cfg,
        "report": "\n".join(lines),
    }


def cmd_push(
    data: dict[str, Any],
    client: LabelingClient,
    dry_run: bool = False,
    force: bool = False,
) -> int:
    """Applies creates, updates, and optional deletions to CX Insights."""
    diff = _compute_diff(data, client)
    print(diff["report"])
    if dry_run:
        print("\n[Dry Run] Validation passed; no remote mutations executed.")
        return 0

    for rid, payload in diff["to_create"]:
        created = client.create_rule(rid, payload)
        print(
            f"  Created: {created.get('name')} (active={created.get('active')})"
        )

    for _, name, payload, fields in diff["to_update"]:
        updated = client.update_rule(name, payload, update_mask=fields)
        print(
            f"  Updated: {updated.get('name')} (active={updated.get('active')})"
        )

    if diff["to_delete"]:
        if force:
            for name in diff["to_delete"]:
                client.delete_rule(name)
                print(f"  Deleted: {name}")
        else:
            print(
                f"\n[Info] Preserved {len(diff['to_delete'])} remote rule(s) "
                "not listed in YAML (pass --force to delete)."
            )

    if (
        diff["corr_action"] in ("create_or_update", "update")
        and diff["local_corr_cfg"] is not None
    ):
        res = client.update_correlation_config(diff["local_corr_cfg"])
        rules = (
            (res.get("fullConversationConfig") or {}).get("correlationRules")
        ) or []
        print(f"  Updated CorrelationConfig: {len(rules)} rule(s)")

    return 0


def _default_sample_conversation(medium: str = "chat") -> dict[str, Any]:
    is_phone = medium.lower() == "phone"
    return {
        "turnCount": 6,
        "duration": "95s",
        "medium": "PHONE_CALL" if is_phone else "CHAT",
        "runtimeAnnotations": [
            {
                "createTime": "2026-11-15T12:00:00Z",
                "cesTurnAnnotation": {
                    "messages": [
                        {
                            "role": "virtual_agent",
                            "chunks": [
                                {
                                    "updatedVariables": {
                                        "correlation_id": (
                                            "CORR-20261115-SAMPLE1"
                                        ),
                                        "customer_tier": "platinum",
                                        "auth_level": "verified",
                                        "ingress_channel": (
                                            "voice_sip_east"
                                            if is_phone
                                            else "web_chat"
                                        ),
                                        "intent_category": "order_status",
                                        "caller_ani": "+15550100001",
                                        "profile_phone_number": "+15550100001",
                                    }
                                },
                                {"toolCall": {"displayName": "lookup_order"}},
                            ],
                        }
                    ]
                },
            }
        ],
        "transcript": {
            "transcriptSegments": [
                {
                    "text": "Can you check my recent order status?",
                    "segmentParticipant": {"role": "END_USER"},
                }
            ]
        },
    }


def cmd_test(
    data: dict[str, Any],
    client: LabelingClient,
    sample_file: str | None = None,
    medium: str = "chat",
) -> int:
    """Tests rules via autoLabelingRules:test and :testCorrelationConfig."""
    if sample_file:
        sample_conv = json.loads(Path(sample_file).read_text(encoding="utf-8"))
    else:
        sample_conv = _default_sample_conversation(medium=medium)

    print(f"Testing rules against {client.parent}/autoLabelingRules:test...")
    for rule in _get_rules_list(data):
        rid, payload = _normalize_rule(rule)
        res = client.test_rule(sample_conv, payload)
        if "labelResult" in res:
            print(
                f"  [TEST] {rid} ({payload['labelKey']}) -> "
                f"labelResult={res['labelResult']!r}"
            )
        else:
            print(f"  [TEST] {rid} -> {json.dumps(res)}")

    corr = _get_corr_section(data)
    if corr is not None:
        local_corr = _normalize_correlation_config(corr)
        print(
            f"Testing correlation_config against "
            f"{client.parent}:testCorrelationConfig..."
        )
        res = client.test_correlation_config(
            local_corr, conversations=[copy.deepcopy(sample_conv)]
        )
        print(
            f"  [TEST CorrelationConfig] -> "
            f"{json.dumps(res.get('response') or res)}"
        )

    return 0


def cmd_backfill(
    data: dict[str, Any],
    client: LabelingClient,
    filter_str: str | None = None,
    max_conversations: int = 100,
    only_rule: str | None = None,
    dry_run: bool = False,
) -> int:
    """Evaluates rules via :test on historical conversations and patches labels.

    Useful on projects where BulkAnalyzeConversations does not retroactively
    trigger AutoLabelingRule evaluation. Merges updated keys into existing
    `conversation.labels` without deleting unrelated labels.
    """
    active_rules: list[tuple[str, dict[str, Any]]] = []
    for raw in _get_rules_list(data):
        rid, payload = _normalize_rule(raw)
        if not payload.get("active", True):
            continue
        if only_rule and only_rule not in (rid, payload["labelKey"]):
            continue
        active_rules.append((rid, payload))

    if not active_rules:
        raise ValueError(f"No active rules matched (only_rule={only_rule!r}).")

    convs = client.list_conversations(
        filter_str=filter_str, max_conversations=max_conversations
    )
    print(
        f"Backfilling {len(active_rules)} active rule(s) across "
        f"{len(convs)} sampled conversation(s) in {client.parent}..."
    )

    updated = 0
    unchanged = 0
    errors = 0

    for conv_stub in convs:
        name = str(conv_stub.get("name") or "")
        if not name:
            continue
        try:
            full_conv = client.get_conversation(name)
            existing_labels = dict(full_conv.get("labels") or {})
            merged_labels = dict(existing_labels)

            for _, payload in active_rules:
                res = client.test_rule(full_conv, payload)
                val = res.get("labelResult")
                if isinstance(val, str) and val != "":
                    merged_labels[payload["labelKey"]] = val

            if merged_labels == existing_labels:
                unchanged += 1
                continue

            changed_keys = [
                f"{k}={merged_labels[k]!r}"
                for k in sorted(merged_labels)
                if merged_labels[k] != existing_labels.get(k)
            ]
            short_id = name.rsplit("/", 1)[-1]
            if dry_run:
                print(
                    f"  [DRY-RUN] {short_id}: would set "
                    f"{', '.join(changed_keys)}"
                )
            else:
                client.patch_conversation_labels(name, merged_labels)
                print(f"  [PATCHED] {short_id}: {', '.join(changed_keys)}")
            updated += 1
        except Exception as exc:  # noqa: BLE001
            errors += 1
            print(f"  [ERROR] {name}: {exc}", file=sys.stderr)

    print(
        f"\nBackfill Summary: updated={updated}, unchanged={unchanged}, "
        f"errors={errors}, dry_run={dry_run}"
    )
    return 1 if errors else 0


def parse_args() -> argparse.Namespace:
    """Parses CLI arguments for rule validation, testing, sync, backfill."""
    parser = argparse.ArgumentParser(
        description=(
            "Validate, test, list, pull, diff, push, and backfill CX Insights "
            "labeling & correlation rules."
        )
    )
    sub = parser.add_subparsers(dest="command", required=True)

    val_p = sub.add_parser(
        "validate", help="Run offline YAML and CEL safety validation."
    )
    val_p.add_argument("--file", default="labeling_rules.yaml")

    list_p = sub.add_parser(
        "list", help="List remote autoLabelingRules and correlationConfig."
    )
    list_p.add_argument("--project-id")
    list_p.add_argument("--location", default="us")
    list_p.add_argument("--file")

    pull_p = sub.add_parser(
        "pull", help="Export remote rules and correlationConfig to YAML."
    )
    pull_p.add_argument("--project-id", required=True)
    pull_p.add_argument("--location", default="us")
    pull_p.add_argument("--out", default="labeling_rules.yaml")

    diff_p = sub.add_parser(
        "diff", help="Diff local YAML against remote GCP project."
    )
    diff_p.add_argument("--file", default="labeling_rules.yaml")
    diff_p.add_argument("--project-id")
    diff_p.add_argument("--location")

    push_p = sub.add_parser(
        "push", help="Push local YAML rules and correlationConfig."
    )
    push_p.add_argument("--file", default="labeling_rules.yaml")
    push_p.add_argument("--project-id")
    push_p.add_argument("--location")
    push_p.add_argument("--dry-run", action="store_true")
    push_p.add_argument(
        "--force",
        action="store_true",
        help="Delete remote autoLabelingRules missing from local YAML.",
    )

    test_p = sub.add_parser(
        "test", help="Test local rules via :test and :testCorrelationConfig."
    )
    test_p.add_argument("--file", default="labeling_rules.yaml")
    test_p.add_argument("--project-id")
    test_p.add_argument("--location")
    test_p.add_argument(
        "--sample-file",
        help="Optional JSON file containing a sample Conversation.",
    )
    test_p.add_argument(
        "--medium",
        choices=("chat", "phone"),
        default="chat",
        help="Built-in sample conversation medium when --sample-file is unset.",
    )

    backfill_p = sub.add_parser(
        "backfill",
        help=(
            "Evaluate rules via :test against historical conversations and "
            "patch conversation.labels."
        ),
    )
    backfill_p.add_argument("--file", default="labeling_rules.yaml")
    backfill_p.add_argument("--project-id")
    backfill_p.add_argument("--location")
    backfill_p.add_argument(
        "--filter", help="Optional AIP-160 conversation filter."
    )
    backfill_p.add_argument(
        "--max-conversations",
        type=int,
        default=100,
        help="Max conversations to evaluate (default: 100).",
    )
    backfill_p.add_argument(
        "--only-rule",
        help="Optional rule_id or label_key filter.",
    )
    backfill_p.add_argument("--dry-run", action="store_true")

    return parser.parse_args()


def _resolve_proj_loc(
    args: argparse.Namespace, data: dict[str, Any] | None = None
) -> tuple[str, str]:
    proj = getattr(args, "project_id", None) or (data or {}).get("project_id")
    loc = (
        getattr(args, "location", None) or (data or {}).get("location") or "us"
    )
    if not proj:
        raise ValueError("Specify --project-id or set project_id in YAML.")
    return str(proj), str(loc)


def main() -> int:
    """CLI entrypoint."""
    args = parse_args()

    if args.command == "validate":
        data = load_labeling_yaml(args.file)
        rules = _get_rules_list(data)
        corr = _get_corr_section(data)
        corr_count = (
            len(_normalize_correlation_config(corr).get("correlationRules", []))
            if corr is not None
            else 0
        )
        print(
            f"[OK] {args.file}: auto_labeling_rules={len(rules)}, "
            f"correlation_rules={corr_count}"
        )
        return 0

    if args.command == "list":
        data = (
            yaml.safe_load(Path(args.file).read_text(encoding="utf-8"))
            if args.file
            else None
        )
        proj, loc = _resolve_proj_loc(
            args, data if isinstance(data, dict) else None
        )
        return cmd_list(LabelingClient(project_id=proj, location=loc))

    if args.command == "pull":
        return cmd_pull(
            LabelingClient(project_id=args.project_id, location=args.location),
            args.out,
        )

    data = load_labeling_yaml(args.file)
    proj, loc = _resolve_proj_loc(args, data)
    client = LabelingClient(project_id=proj, location=loc)

    if args.command == "diff":
        print(_compute_diff(data, client)["report"])
        return 0

    if args.command == "test":
        return cmd_test(
            data,
            client,
            sample_file=args.sample_file,
            medium=args.medium,
        )

    if args.command == "backfill":
        return cmd_backfill(
            data,
            client,
            filter_str=args.filter,
            max_conversations=args.max_conversations,
            only_rule=args.only_rule,
            dry_run=args.dry_run,
        )

    return cmd_push(data, client, dry_run=args.dry_run, force=args.force)


if __name__ == "__main__":
    sys.exit(main())
