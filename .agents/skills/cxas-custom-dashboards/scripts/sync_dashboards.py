#!/usr/bin/env python3
"""Validate, verify, diff, push, pull, list, and delete CX Insights Dashboards.

Standalone GitOps CLI (uses `google-auth`, `gcloud` ADC, or
`GOOGLE_ACCESS_TOKEN`, plus `requests` and `pyyaml`) for CX Insights (`v1`).

Key production safeguards built in:
  - Enforces hyphenated `dashboard_id` (`^[a-z]([a-z0-9-]{0,61}[a-z0-9])?$`).
  - Propagates dashboard-level `date_range` and `filter` to tabs missing
    overrides while warning when tabs omit explicit `date_range`.
  - Validates `{INSIGHT_DASH_VIEW}` SQL usage (catches backticked view names,
    `{INSIGHT_DASH_VIEW}` inside string literals, and reserved `rows`/`nulls`
    CTE aliases; warns on `FROM conversations` or `d.tool_data.tool_succeeded`).
  - Enforces `TABLE` widgets use `mark: "text"` with `col1..colN` encodings
    and full encoding `type` validation.
  - Enforces Vega-Lite v5/v6 strict contract on `layer` and single-mark specs:
    explicit `type` on `field`/`datum` channels (except `xOffset`/`yOffset`),
    child-layer `params` only (never top-level on `layer`), and
    transform-derived field recognition during live `verify`.
  - `verify`: Executes every chart's SQL query and Vega-Lite spec live via
    `POST .../v1/projects/{project}/locations/{location}:generativeInsights`.
  - `diff` / `push`: Idempotent declarative sync (`--only-dashboard`,
    `--dry-run`, and non-destructive by default unless `--force` is passed).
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
import datetime as dt
import difflib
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

DASHBOARD_ID_RE = re.compile(r"^[a-z]([a-z0-9-]{0,61}[a-z0-9])?$")
FROM_CONVERSATIONS_RE = re.compile(
    r"\bFROM\s+`?conversations`?\b", re.IGNORECASE
)
BACKTICK_DASH_VIEW_RE = re.compile(r"`\{INSIGHT_DASH_VIEW\}`")
RESERVED_CTE_ALIAS_RE = re.compile(
    r"(?:\bWITH|,)\s+(?:rows|nulls)\s+AS\s*\(", re.IGNORECASE
)
TOOL_DATA_SUCCEEDED_RE = re.compile(
    r"\btool_data\b.*\btool_succeeded\b|\btool_succeeded\b.*\btool_data\b",
    re.IGNORECASE | re.DOTALL,
)
SINGLE_QUOTED_SQL_RE = re.compile(r"'(?:\\.|''|[^'\\])*'")

CLOUD_PLATFORM_SCOPE = "https://www.googleapis.com/auth/cloud-platform"

VALID_VISUALIZATION_TYPES = {
    "CHART_VISUALIZATION_TYPE_UNSPECIFIED",
    "BAR",
    "LINE",
    "AREA",
    "PIE",
    "SCATTER",
    "TABLE",
    "SCORE_CARD",
    "SUNBURST",
    "GAUGE",
    "SANKEY",
}

VALID_TIME_UNITS = {
    "TIME_UNIT_UNSPECIFIED",
    "DAY",
    "WEEK",
    "MONTH",
    "QUARTER",
    "YEAR",
}

GENERATIVE_INSIGHTS_REQUEST_TYPE = (
    "type.googleapis.com/google.cloud.contactcenterinsights.v1."
    "GenerativeInsightsRequest"
)

SERVER_ONLY_FIELDS = {
    "containerId",
    "name",
    "createTime",
    "updateTime",
    "action",
    "chartType",
    "readOnly",
}

TRANSIENT_HTTP_CODES = {
    int(http.HTTPStatus.TOO_MANY_REQUESTS),
    int(http.HTTPStatus.INTERNAL_SERVER_ERROR),
    int(http.HTTPStatus.BAD_GATEWAY),
    int(http.HTTPStatus.SERVICE_UNAVAILABLE),
    int(http.HTTPStatus.GATEWAY_TIMEOUT),
}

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


class InsightsClient:
    """REST client for CX Insights v1 Dashboards."""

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
        # Only retry idempotent GET/PATCH automatically; read-only POST
        # (:generativeInsights) handles transient retries explicitly.
        retries = Retry(
            total=5,
            backoff_factor=1.0,
            status_forcelist=list(TRANSIENT_HTTP_CODES),
            allowed_methods=["GET", "PATCH"],
        )
        self.session.mount("https://", HTTPAdapter(max_retries=retries))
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
        timeout: float = 90.0,
        retry_transient_post: bool = False,
    ) -> Any:
        url = f"{self.base_url}/{path.lstrip('/')}"
        attempts = 4 if (method == "POST" and retry_transient_post) else 1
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
                and resp.status_code in TRANSIENT_HTTP_CODES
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

    def list_dashboards(
        self, parent: str | None = None, page_size: int = 100
    ) -> list[dict[str, Any]]:
        target_parent = parent or self.parent
        results: list[dict[str, Any]] = []
        page_token: str | None = None
        while True:
            params: dict[str, Any] = {"pageSize": page_size}
            if page_token:
                params["pageToken"] = page_token
            res = self.request(
                "GET", f"{target_parent}/dashboards", params=params
            )
            results.extend(res.get("dashboards", []))
            page_token = res.get("nextPageToken")
            if not page_token:
                break
        return results

    def get_dashboard(self, name_or_id: str) -> dict[str, Any]:
        name = (
            name_or_id
            if name_or_id.startswith("projects/")
            else f"{self.parent}/dashboards/{name_or_id}"
        )
        return self.request("GET", name)

    def create_dashboard(
        self,
        dashboard: dict[str, Any],
        dashboard_id: str | None = None,
        parent: str | None = None,
    ) -> dict[str, Any]:
        target_parent = parent or self.parent
        params = {"dashboardId": dashboard_id} if dashboard_id else None
        return self.request(
            "POST",
            f"{target_parent}/dashboards",
            data=dashboard,
            params=params,
        )

    def update_dashboard(
        self,
        name: str,
        dashboard: dict[str, Any],
        update_mask: str | list[str],
    ) -> dict[str, Any]:
        target_name = (
            name
            if name.startswith("projects/")
            else f"{self.parent}/dashboards/{name}"
        )
        mask_str = (
            ",".join(update_mask)
            if isinstance(update_mask, (list, tuple))
            else update_mask
        )
        return self.request(
            "PATCH",
            target_name,
            data=dashboard,
            params={"updateMask": mask_str},
        )

    def delete_dashboard(self, name_or_id: str) -> None:
        name = (
            name_or_id
            if name_or_id.startswith("projects/")
            else f"{self.parent}/dashboards/{name_or_id}"
        )
        self.request("DELETE", name)

    def run_generative_insights(
        self,
        sql_query: str,
        chart_spec: dict[str, Any] | None = None,
        filter_str: str | None = None,
        poll_interval_sec: float = 1.0,
        max_wait_sec: float = 90.0,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "location": self.parent,
            "sqlQuery": sql_query,
        }
        if chart_spec is not None:
            body["userProvidedChartSpec"] = chart_spec
        if filter_str:
            body["filter"] = filter_str

        op = self.request(
            "POST",
            f"{self.parent}:generativeInsights",
            data=body,
            retry_transient_post=True,
        )
        deadline = time.monotonic() + max_wait_sec
        while not op.get("done", False):
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f"Timed out waiting for LRO {op.get('name')}"
                )
            time.sleep(poll_interval_sec)
            op = self.request("GET", op["name"])
        return op


def _extract_transform_aliases(transforms: Any) -> set[str]:
    """Collects field names created by Vega-Lite transforms."""
    aliases: set[str] = set()
    if not isinstance(transforms, list):
        return aliases
    for item in transforms:
        if not isinstance(item, dict):
            continue
        if isinstance(item.get("as"), str) and item["as"].strip():
            aliases.add(item["as"].strip())
        elif isinstance(item.get("as"), list):
            for name in item["as"]:
                if isinstance(name, str) and name.strip():
                    aliases.add(name.strip())
        if isinstance(item.get("fold"), list) and "as" not in item:
            aliases.update({"key", "value"})
        if isinstance(item.get("flatten"), list) and "as" not in item:
            for name in item["flatten"]:
                if isinstance(name, str) and name.strip():
                    aliases.add(name.strip())
        for agg_key in ("aggregate", "joinaggregate", "window"):
            if isinstance(item.get(agg_key), list):
                for op in item[agg_key]:
                    if isinstance(op, dict) and isinstance(op.get("as"), str):
                        aliases.add(op["as"].strip())
    return aliases


def _collect_all_transform_aliases(spec: dict[str, Any]) -> set[str]:
    aliases = _extract_transform_aliases(spec.get("transform"))
    for layer in spec.get("layer") or []:
        if isinstance(layer, dict):
            aliases.update(_collect_all_transform_aliases(layer))
    return aliases


def _extract_encoding_fields(spec: dict[str, Any] | None) -> list[str]:
    """Extracts column field names referenced in Vega-Lite encoding blocks."""
    if not isinstance(spec, dict):
        return []
    fields: list[str] = []

    def _scan_enc(enc: Any) -> None:
        if not isinstance(enc, dict):
            return
        for ch_val in enc.values():
            items = ch_val if isinstance(ch_val, list) else [ch_val]
            for item in items:
                if isinstance(item, dict):
                    f = item.get("field")
                    if isinstance(f, str) and f and f not in fields:
                        fields.append(f)

    def _walk(node: dict[str, Any]) -> None:
        _scan_enc(node.get("encoding"))
        for layer in node.get("layer") or []:
            if isinstance(layer, dict):
                _walk(layer)

    _walk(spec)
    return fields


def _validate_encoding_map(
    encoding: Any, context: str, errors: list[str]
) -> None:
    if not isinstance(encoding, dict):
        errors.append(f"{context}: 'encoding' must be a dictionary.")
        return
    for channel, cfg in encoding.items():
        items = cfg if isinstance(cfg, list) else [cfg]
        for idx, item in enumerate(items):
            if not isinstance(item, dict):
                continue
            ch_ctx = f"{context}.encoding.{channel}" + (
                f"[{idx}]" if isinstance(cfg, list) else ""
            )
            # xOffset/yOffset default to nominal in Vega-Lite; explicit type
            # prevents runtime TypeError in Vega-Lite v6 when field/datum set.
            if (
                channel not in ("xOffset", "yOffset")
                and ("field" in item or "datum" in item)
                and "type" not in item
            ):
                errors.append(
                    f"{ch_ctx}: encoding with 'field' or 'datum' must "
                    "declare 'type'."
                )


def _validate_child_params(
    params: Any, context: str, errors: list[str]
) -> None:
    if not isinstance(params, list) or not params:
        errors.append(
            f"{context}: child-layer 'params' must be a non-empty list."
        )
        return
    for idx, p in enumerate(params):
        if not isinstance(p, dict) or not str(p.get("name") or "").strip():
            errors.append(
                f"{context}.params[{idx}]: param must be a dictionary with "
                "'name'."
            )


def _validate_layer_list(
    layers: Any,
    context: str,
    errors: list[str],
    warnings: list[str],
) -> None:
    if not isinstance(layers, list) or not layers:
        errors.append(f"{context}: 'layer' must be a non-empty list.")
        return
    for idx, sub in enumerate(layers):
        l_ctx = f"{context}.layer[{idx}]"
        if not isinstance(sub, dict):
            errors.append(f"{l_ctx}: layer entry must be a dictionary.")
            continue
        if "mark" not in sub and "layer" not in sub:
            errors.append(f"{l_ctx}: missing 'mark' or nested 'layer'.")
        if "params" in sub:
            if "layer" in sub:
                errors.append(
                    f"{l_ctx}: attach 'params' on a leaf child layer with "
                    "'mark', not on a nested 'layer' group."
                )
            else:
                _validate_child_params(sub["params"], l_ctx, errors)
        if "encoding" in sub:
            _validate_encoding_map(sub["encoding"], l_ctx, errors)
        if "layer" in sub:
            _validate_layer_list(sub["layer"], l_ctx, errors, warnings)


def _validate_chart_spec(
    spec: Any,
    vis_type: str,
    context: str,
    errors: list[str],
    warnings: list[str],
) -> None:
    if not isinstance(spec, dict) or not spec:
        errors.append(
            f"{context}: generative_insights.chart_spec must be non-empty."
        )
        return

    if "data" in spec and not isinstance(spec["data"], (dict, list)):
        errors.append(
            f"{context}: chart_spec 'data' must be an object or list."
        )

    # Vega v5 native specs (e.g. GAUGE using signals/scales/marks) are valid.
    schema_url = str(spec.get("$schema") or "")
    if "/vega/" in schema_url and "marks" in spec:
        return

    has_mark = "mark" in spec
    has_layer = "layer" in spec
    has_vconcat = "vconcat" in spec
    has_hconcat = "hconcat" in spec

    if not any((has_mark, has_layer, has_vconcat, has_hconcat)):
        errors.append(
            f"{context}: chart_spec must define top-level 'mark', 'layer', "
            "'vconcat', or 'hconcat'."
        )
        return

    if has_mark:
        if "encoding" not in spec:
            errors.append(
                f"{context}: top-level 'mark' requires top-level 'encoding'."
            )
        else:
            if str(vis_type).upper() == "TABLE":
                mark = spec.get("mark")
                mark_type = mark.get("type") if isinstance(mark, dict) else mark
                enc = spec.get("encoding") or {}
                if (
                    mark_type == "table"
                    or not isinstance(enc, dict)
                    or not any(str(k).startswith("col") for k in enc)
                ):
                    errors.append(
                        f"{context}: TABLE chart must use Vega-Lite "
                        '`mark: "text"` with `encoding: {col1: ..., '
                        'col2: ...}` (Console rejects `mark: "table"`).'
                    )
            _validate_encoding_map(spec["encoding"], context, errors)

    if has_layer:
        if "params" in spec:
            errors.append(
                f"{context}: place interactive 'params' on a single child "
                "layer rather than top-level 'layer' to avoid duplicate "
                "signal names."
            )
        _validate_layer_list(spec.get("layer"), context, errors, warnings)

    for concat_key in ("vconcat", "hconcat"):
        if concat_key in spec:
            if not isinstance(spec[concat_key], list):
                errors.append(f"{context}: '{concat_key}' must be a list.")
            else:
                warnings.append(
                    f"{context}: '{concat_key}' may have limited support in "
                    "Console responsive containers; prefer top-level 'layer'."
                )


def _validate_date_range(dr: Any, context: str, errors: list[str]) -> None:
    if not isinstance(dr, dict):
        errors.append(f"{context}: 'date_range' must be a dictionary.")
        return
    rel = dr.get("relative") or dr.get("relativeDateRange")
    abs_range = dr.get("absolute") or dr.get("absoluteDateRange")
    if not rel and not abs_range:
        errors.append(
            f"{context}: 'date_range' must specify 'relative' or 'absolute'."
        )
        return
    if rel is not None:
        if not isinstance(rel, dict):
            errors.append(f"{context}: 'relative' date range must be a dict.")
        else:
            unit = str(rel.get("unit", "")).upper()
            if unit and unit not in VALID_TIME_UNITS:
                errors.append(
                    f"{context}: invalid time unit '{unit}'. "
                    f"Must be one of {sorted(VALID_TIME_UNITS)}."
                )


def _validate_sql_query(
    sql: str,
    context: str,
    errors: list[str],
    warnings: list[str],
    allow_conversations_table: bool,
) -> None:
    if BACKTICK_DASH_VIEW_RE.search(sql):
        errors.append(
            f"{context}: write `{{INSIGHT_DASH_VIEW}}` without backticks."
        )
    for lit in SINGLE_QUOTED_SQL_RE.findall(sql):
        if "{INSIGHT_DASH_VIEW}" in lit:
            errors.append(
                f"{context}: do not place literal `{{INSIGHT_DASH_VIEW}}` "
                "inside a SQL string literal (backend substitutes every "
                "occurrence)."
            )
            break
    if RESERVED_CTE_ALIAS_RE.search(sql):
        errors.append(
            f"{context}: avoid reserved BigQuery CTE aliases `rows` or `nulls`."
        )
    if TOOL_DATA_SUCCEEDED_RE.search(sql):
        warnings.append(
            f"{context}: per-turn `d.tool_data.tool_succeeded` can be empty "
            "or false on CES turns; prefer `t.conversational_agent_tool_data`."
        )
    if not allow_conversations_table:
        if FROM_CONVERSATIONS_RE.search(sql):
            warnings.append(
                f"{context}: SQL uses `FROM conversations`, which fails on "
                "standard CX Insights projects. Use "
                "`FROM {INSIGHT_DASH_VIEW} AS t`."
            )
        elif "{INSIGHT_DASH_VIEW}" not in sql:
            warnings.append(
                f"{context}: SQL does not reference `{{INSIGHT_DASH_VIEW}}`."
            )


def _validate_chart(
    chart: Any,
    context: str,
    errors: list[str],
    warnings: list[str],
    allow_conversations_table: bool = False,
) -> None:
    if not isinstance(chart, dict):
        errors.append(f"{context}: chart must be a dictionary.")
        return

    disp = chart.get("display_name") or chart.get("displayName")
    if not disp:
        errors.append(f"{context}: chart missing 'display_name'.")
    elif len(str(disp)) > 100:
        errors.append(f"{context}: chart displayName exceeds 100 characters.")

    vis_type_raw = (
        chart.get("chart_visualization_type")
        or chart.get("chartVisualizationType")
        or chart.get("visualization_type")
    )
    vis_type = str(vis_type_raw).upper() if vis_type_raw else ""
    if not vis_type:
        errors.append(f"{context}: missing 'chart_visualization_type'.")
    elif vis_type not in VALID_VISUALIZATION_TYPES:
        errors.append(
            f"{context}: invalid chart_visualization_type '{vis_type_raw}'."
        )

    width = chart.get("width")
    if isinstance(width, int) and width > 8:
        warnings.append(
            f"{context} ('{disp}'): width={width} exceeds the 8-column CX "
            "Insights grid; clamp to 1..8."
        )

    ds = chart.get("data_source") or chart.get("dataSource")
    if not isinstance(ds, dict):
        errors.append(f"{context}: 'data_source' must be a dictionary.")
        return

    gen = ds.get("generative_insights") or ds.get("generativeInsights")
    if isinstance(gen, dict):
        sql = str(gen.get("sql_query") or gen.get("sqlQuery") or "")
        if not sql.strip():
            errors.append(
                f"{context} ('{disp}'): generative_insights missing "
                "'sql_query'."
            )
        else:
            _validate_sql_query(
                sql,
                f"{context} ('{disp}')",
                errors,
                warnings,
                allow_conversations_table,
            )
        spec = gen.get("chart_spec") or gen.get("chartSpec")
        height = chart.get("height")
        if (
            isinstance(spec, dict)
            and "layer" in spec
            and isinstance(height, int)
            and height == 1
        ):
            warnings.append(
                f"{context} ('{disp}'): layered chart has height=1, which "
                "triggers compact scorecard truncation; set height >= 2."
            )
        _validate_chart_spec(
            spec,
            vis_type,
            f"{context} ('{disp}')",
            errors,
            warnings,
        )


def _validate_container(
    container: Any,
    context: str,
    is_root: bool,
    has_top_date_range: bool,
    errors: list[str],
    warnings: list[str],
    allow_conversations_table: bool = False,
) -> None:
    if not isinstance(container, dict):
        errors.append(f"{context}: container must be a dictionary.")
        return

    disp = container.get("display_name") or container.get("displayName")
    if not disp:
        errors.append(f"{context}: container missing 'display_name'.")
    elif len(str(disp)) > 100:
        errors.append(
            f"{context}: container displayName '{disp}' exceeds 100 chars."
        )

    dr = container.get("date_range") or container.get("dateRangeConfig")
    if dr is not None:
        _validate_date_range(dr, context, errors)

    widgets = container.get("widgets")
    if widgets is not None and not isinstance(widgets, list):
        errors.append(f"{context}: 'widgets' must be a list.")
        return

    if is_root:
        if not widgets:
            errors.append(f"{context}: root_container must contain >= 1 tab.")
            return
        for idx, w in enumerate(widgets):
            if not isinstance(w, dict) or (
                "container" not in w and "Container" not in w
            ):
                errors.append(
                    f"{context}: root widget #{idx} must be a container (tab)."
                )
            else:
                sub_c = w.get("container") or w.get("Container")
                tab_dr = (
                    sub_c.get("date_range") or sub_c.get("dateRangeConfig")
                    if isinstance(sub_c, dict)
                    else None
                )
                if has_top_date_range and tab_dr is None:
                    tname = (
                        (
                            sub_c.get("display_name")
                            or sub_c.get("displayName")
                            or f"Tab #{idx}"
                        )
                        if isinstance(sub_c, dict)
                        else f"Tab #{idx}"
                    )
                    warnings.append(
                        f"{context} -> '{tname}': top-level dashboard "
                        "`date_range` is ignored by the backend; set "
                        "`date_range` directly on each Tab container "
                        "(push will propagate top-level defaults onto tabs)."
                    )
                _validate_container(
                    sub_c,
                    f"{context} -> Tab #{idx}",
                    False,
                    False,
                    errors,
                    warnings,
                    allow_conversations_table,
                )
    else:
        for idx, w in enumerate(widgets or []):
            if not isinstance(w, dict):
                errors.append(f"{context}: widget #{idx} must be a dict.")
                continue
            if "container" in w or "Container" in w:
                sub_c = w.get("container") or w.get("Container")
                _validate_container(
                    sub_c,
                    f"{context} -> Section #{idx}",
                    False,
                    False,
                    errors,
                    warnings,
                    allow_conversations_table,
                )
            elif "chart" in w or "Chart" in w:
                chart = w.get("chart") or w.get("Chart")
                _validate_chart(
                    chart,
                    f"{context} -> Chart #{idx}",
                    errors,
                    warnings,
                    allow_conversations_table,
                )
            elif "chart_reference" in w or "chartReference" in w:
                ref = w.get("chart_reference") or w.get("chartReference")
                if not isinstance(ref, str) or not ref:
                    errors.append(
                        f"{context}: widget #{idx} empty chart_reference."
                    )
            else:
                errors.append(
                    f"{context}: widget #{idx} must specify container, chart, "
                    "or chart_reference."
                )


def _get_dashboard_id(dashboard_dict: dict[str, Any], idx: int = 0) -> str:
    return str(
        dashboard_dict.get("dashboard_id")
        or dashboard_dict.get("dashboardId")
        or (
            dashboard_dict.get("name", "").split("/")[-1]
            if dashboard_dict.get("name")
            else None
        )
        or dashboard_dict.get("display_name")
        or dashboard_dict.get("displayName")
        or f"dashboard-{idx}"
    )


def validate_dashboards_dict(
    data: dict[str, Any], allow_conversations_table: bool = False
) -> tuple[list[str], list[str]]:
    """Validates a dashboards YAML dict against CX Insights rules."""
    errors: list[str] = []
    warnings: list[str] = []
    if not isinstance(data, dict):
        return ["YAML root must be a dictionary."], warnings

    dashboards = data.get("dashboards")
    if dashboards is None:
        if "root_container" in data or "rootContainer" in data:
            dashboards = [data]
        else:
            return [
                "YAML must contain 'dashboards' list or a single dashboard."
            ], warnings

    if not isinstance(dashboards, list) or not dashboards:
        return ["'dashboards' must be a non-empty list."], warnings

    seen_ids: set[str] = set()
    for idx, dash in enumerate(dashboards):
        if not isinstance(dash, dict):
            errors.append(f"Dashboard index {idx} must be a dictionary.")
            continue
        dash_id = _get_dashboard_id(dash, idx=idx)
        if dash_id in seen_ids:
            errors.append(f"Duplicate dashboard_id: '{dash_id}'")
        seen_ids.add(dash_id)

        if not DASHBOARD_ID_RE.match(dash_id):
            errors.append(
                f"Dashboard '{dash_id}' has invalid dashboard_id; must match "
                "`^[a-z]([a-z0-9-]{0,61}[a-z0-9])?$` (lowercase letters, "
                "digits, and hyphens only; underscores are rejected by GCP)."
            )

        disp = dash.get("display_name") or dash.get("displayName")
        if not disp:
            errors.append(f"Dashboard '{dash_id}' missing 'display_name'.")
        elif len(str(disp)) > 100:
            errors.append(
                f"Dashboard '{dash_id}' display_name exceeds 100 chars."
            )

        dr = dash.get("date_range") or dash.get("dateRangeConfig")
        if dr is not None:
            _validate_date_range(dr, f"Dashboard '{dash_id}'", errors)

        root_c = dash.get("root_container") or dash.get("rootContainer")
        if not root_c:
            errors.append(f"Dashboard '{dash_id}' missing 'root_container'.")
        else:
            _validate_container(
                root_c,
                f"Dashboard '{dash_id}'",
                True,
                dr is not None,
                errors,
                warnings,
                allow_conversations_table,
            )
    return errors, warnings


def load_dashboards_yaml(
    file_path: str | Path, allow_conversations_table: bool = False
) -> dict[str, Any]:
    """Loads and validates a dashboards YAML file."""
    path = Path(file_path)
    if not path.exists():
        raise FileNotFoundError(f"Dashboards YAML not found: {file_path}")
    with open(path, encoding="utf-8") as f:
        data = yaml.safe_load(f)
    if not isinstance(data, dict):
        raise ValueError(f"Expected mapping at YAML root in {file_path}.")
    errors, warnings = validate_dashboards_dict(
        data, allow_conversations_table=allow_conversations_table
    )
    for w in warnings:
        print(f"[WARN] {w}", file=sys.stderr)
    if errors:
        raise ValueError(
            "Schema validation failed:\n - " + "\n - ".join(errors)
        )
    return data


def _filter_local_dashboards(
    data: dict[str, Any], only_dashboard: str | None
) -> dict[str, Any]:
    if not only_dashboard:
        return data
    dashboards = data.get("dashboards") or [data]
    matched = [
        d
        for i, d in enumerate(dashboards)
        if _get_dashboard_id(d, i) == only_dashboard
    ]
    if not matched:
        available = [_get_dashboard_id(d, i) for i, d in enumerate(dashboards)]
        raise ValueError(
            f"Dashboard '{only_dashboard}' not found in YAML. "
            f"Available: {', '.join(available)}"
        )
    out = copy.deepcopy(data)
    out["dashboards"] = matched
    return out


def _normalize_date_range(dr: dict[str, Any]) -> dict[str, Any]:
    rel = dr.get("relative") or dr.get("relativeDateRange")
    abs_range = dr.get("absolute") or dr.get("absoluteDateRange")
    if rel and isinstance(rel, dict):
        return {
            "relativeDateRange": {
                "quantity": int(rel.get("quantity", 7)),
                "unit": str(rel.get("unit", "DAY")).upper(),
            }
        }
    if abs_range and isinstance(abs_range, dict):
        return {"absoluteDateRange": copy.deepcopy(abs_range)}
    return copy.deepcopy(dr)


def _api_date_range_to_yaml(dr: dict[str, Any]) -> dict[str, Any]:
    rel = dr.get("relativeDateRange") or dr.get("relative")
    abs_range = dr.get("absoluteDateRange") or dr.get("absolute")
    if rel and isinstance(rel, dict):
        return {
            "relative": {
                "quantity": int(rel.get("quantity", 7)),
                "unit": str(rel.get("unit", "DAY")).upper(),
            }
        }
    if abs_range and isinstance(abs_range, dict):
        return {"absolute": copy.deepcopy(abs_range)}
    return copy.deepcopy(dr)


def _normalize_chart(chart_dict: dict[str, Any]) -> dict[str, Any]:
    vis_type = (
        chart_dict.get("chart_visualization_type")
        or chart_dict.get("chartVisualizationType")
        or chart_dict.get("visualization_type")
        or "CHART_VISUALIZATION_TYPE_UNSPECIFIED"
    )
    payload: dict[str, Any] = {
        "chartVisualizationType": str(vis_type).upper(),
    }
    disp = chart_dict.get("display_name") or chart_dict.get("displayName")
    if disp:
        payload["displayName"] = disp
    desc = chart_dict.get("description")
    if desc:
        payload["description"] = desc
    if chart_dict.get("width") is not None:
        payload["width"] = int(chart_dict["width"])
    if chart_dict.get("height") is not None:
        payload["height"] = int(chart_dict["height"])
    if chart_dict.get("filter"):
        payload["filter"] = chart_dict["filter"]
    dr = chart_dict.get("date_range") or chart_dict.get("dateRangeConfig")
    if dr:
        payload["dateRangeConfig"] = _normalize_date_range(dr)

    ds = chart_dict.get("data_source") or chart_dict.get("dataSource")
    if isinstance(ds, dict):
        gen = ds.get("generative_insights") or ds.get("generativeInsights")
        if isinstance(gen, dict):
            sql = gen.get("sql_query") or gen.get("sqlQuery", "")
            raw_spec = gen.get("chart_spec") or gen.get("chartSpec", {})
            spec = copy.deepcopy(raw_spec) if isinstance(raw_spec, dict) else {}
            if "$schema" not in spec:
                spec["$schema"] = (
                    "https://vega.github.io/schema/vega-lite/v5.json"
                )
            if "data" not in spec:
                spec["data"] = {"values": []}
            req = copy.deepcopy(
                gen.get("request")
                or {"@type": GENERATIVE_INSIGHTS_REQUEST_TYPE}
            )
            payload["dataSource"] = {
                "generativeInsights": {
                    "request": req,
                    "chartSpec": spec,
                    "sqlQuery": sql,
                }
            }
            if gen.get("sql_comparison_key") or gen.get("sqlComparisonKey"):
                payload["dataSource"]["generativeInsights"][
                    "sqlComparisonKey"
                ] = gen.get("sql_comparison_key") or gen.get("sqlComparisonKey")
        elif "query_metrics" in ds or "queryMetrics" in ds:
            payload["dataSource"] = {
                "queryMetrics": copy.deepcopy(
                    ds.get("query_metrics") or ds.get("queryMetrics")
                )
            }
        else:
            payload["dataSource"] = copy.deepcopy(ds)
    return payload


def _normalize_container(container_dict: dict[str, Any]) -> dict[str, Any]:
    payload: dict[str, Any] = {}
    disp = container_dict.get("display_name") or container_dict.get(
        "displayName"
    )
    if disp:
        payload["displayName"] = disp
    desc = container_dict.get("description")
    if desc:
        payload["description"] = desc
    if container_dict.get("width") is not None:
        payload["width"] = int(container_dict["width"])
    if container_dict.get("height") is not None:
        payload["height"] = int(container_dict["height"])
    if container_dict.get("filter"):
        payload["filter"] = container_dict["filter"]
    dr = container_dict.get("date_range") or container_dict.get(
        "dateRangeConfig"
    )
    if dr:
        payload["dateRangeConfig"] = _normalize_date_range(dr)

    widgets: list[dict[str, Any]] = []
    for w in container_dict.get("widgets", []):
        if not isinstance(w, dict):
            continue
        w_out: dict[str, Any] = {}
        if "container" in w or "Container" in w:
            w_out["container"] = _normalize_container(
                w.get("container") or w.get("Container")
            )
        elif "chart" in w or "Chart" in w:
            w_out["chart"] = _normalize_chart(w.get("chart") or w.get("Chart"))
        elif "chart_reference" in w or "chartReference" in w:
            w_out["chartReference"] = w.get("chart_reference") or w.get(
                "chartReference"
            )
        if w.get("filter"):
            w_out["filter"] = w["filter"]
        widgets.append(w_out)
    payload["widgets"] = widgets
    return payload


def yaml_dashboard_to_api_payload(
    dashboard_dict: dict[str, Any],
) -> tuple[str, dict[str, Any]]:
    """Converts a YAML dashboard dict to a CX Insights API payload."""
    dash_id = _get_dashboard_id(dashboard_dict)
    payload: dict[str, Any] = {
        "displayName": (
            dashboard_dict.get("display_name")
            or dashboard_dict.get("displayName")
            or dash_id
        )
    }
    if dashboard_dict.get("description") is not None:
        payload["description"] = dashboard_dict["description"]
    if dashboard_dict.get("filter"):
        payload["filter"] = dashboard_dict["filter"]
    dr = dashboard_dict.get("date_range") or dashboard_dict.get(
        "dateRangeConfig"
    )
    if dr:
        payload["dateRangeConfig"] = _normalize_date_range(dr)
    root_c = dashboard_dict.get("root_container") or dashboard_dict.get(
        "rootContainer"
    )
    if isinstance(root_c, dict):
        payload["rootContainer"] = _normalize_container(root_c)
        # Propagate top-level dateRangeConfig and filter onto tab containers
        # omitting overrides because the backend drops top-level settings.
        inherited_dr = payload.get("dateRangeConfig")
        inherited_filter = payload.get("filter")
        for widget in payload["rootContainer"].get("widgets", []):
            tab_container = widget.get("container")
            if not isinstance(tab_container, dict):
                continue
            if inherited_dr and "dateRangeConfig" not in tab_container:
                tab_container["dateRangeConfig"] = copy.deepcopy(inherited_dr)
            if inherited_filter and "filter" not in tab_container:
                tab_container["filter"] = inherited_filter
    return dash_id, payload


def _canonicalize_for_diff(obj: Any) -> Any:
    if isinstance(obj, dict):
        cleaned: dict[str, Any] = {}
        for k, v in obj.items():
            if k in SERVER_ONLY_FIELDS:
                continue
            if k == "dateRangeConfig" and isinstance(v, dict):
                cleaned[k] = _normalize_date_range(v)
                continue
            if k == "sqlQuery" and isinstance(v, str):
                cleaned[k] = v.strip()
                continue
            cleaned[k] = _canonicalize_for_diff(v)
        return cleaned
    if isinstance(obj, list):
        return [_canonicalize_for_diff(x) for x in obj]
    return obj


def _api_chart_to_yaml(chart: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if chart.get("displayName"):
        out["display_name"] = chart["displayName"]
    if chart.get("description"):
        out["description"] = chart["description"]
    if chart.get("chartVisualizationType"):
        out["chart_visualization_type"] = chart["chartVisualizationType"]
    if chart.get("width") is not None:
        out["width"] = int(chart["width"])
    if chart.get("height") is not None:
        out["height"] = int(chart["height"])
    if chart.get("filter"):
        out["filter"] = chart["filter"]
    if isinstance(chart.get("dateRangeConfig"), dict):
        out["date_range"] = _api_date_range_to_yaml(chart["dateRangeConfig"])

    ds = chart.get("dataSource")
    if isinstance(ds, dict):
        if isinstance(ds.get("generativeInsights"), dict):
            gen = ds["generativeInsights"]
            gen_out: dict[str, Any] = {}
            if gen.get("sqlQuery") is not None:
                gen_out["sql_query"] = str(gen["sqlQuery"]).strip()
            if isinstance(gen.get("chartSpec"), dict):
                gen_out["chart_spec"] = copy.deepcopy(gen["chartSpec"])
            if gen.get("sqlComparisonKey"):
                gen_out["sql_comparison_key"] = gen["sqlComparisonKey"]
            out["data_source"] = {"generative_insights": gen_out}
        elif isinstance(ds.get("queryMetrics"), dict):
            out["data_source"] = {
                "query_metrics": copy.deepcopy(ds["queryMetrics"])
            }
        else:
            out["data_source"] = copy.deepcopy(ds)
    return out


def _api_container_to_yaml(container: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if container.get("displayName"):
        out["display_name"] = container["displayName"]
    if container.get("description"):
        out["description"] = container["description"]
    if container.get("width") is not None:
        out["width"] = int(container["width"])
    if container.get("height") is not None:
        out["height"] = int(container["height"])
    if container.get("filter"):
        out["filter"] = container["filter"]
    if isinstance(container.get("dateRangeConfig"), dict):
        out["date_range"] = _api_date_range_to_yaml(
            container["dateRangeConfig"]
        )

    widgets_out: list[dict[str, Any]] = []
    for w in container.get("widgets", []):
        if not isinstance(w, dict):
            continue
        w_yaml: dict[str, Any] = {}
        if isinstance(w.get("container"), dict):
            w_yaml["container"] = _api_container_to_yaml(w["container"])
        elif isinstance(w.get("chart"), dict):
            w_yaml["chart"] = _api_chart_to_yaml(w["chart"])
        elif w.get("chartReference"):
            w_yaml["chart_reference"] = w["chartReference"]
        if w.get("filter"):
            w_yaml["filter"] = w["filter"]
        if w_yaml:
            widgets_out.append(w_yaml)
    out["widgets"] = widgets_out
    return out


def diff_dashboards(
    local_data: dict[str, Any],
    remote_dashboards: list[dict[str, Any]],
    only_dashboard: str | None = None,
) -> dict[str, Any]:
    """Compares local YAML dashboards against remote dashboards in GCP."""
    local_dashboards = local_data.get("dashboards") or [local_data]
    remote_by_id: dict[str, dict[str, Any]] = {}
    for d in remote_dashboards:
        name = d.get("name", "")
        did = name.split("/")[-1] if name else d.get("displayName", "")
        if did:
            remote_by_id[did] = d

    to_create: list[tuple[str, dict[str, Any]]] = []
    to_update: list[tuple[str, dict[str, Any], list[str], str]] = []
    unchanged: list[str] = []
    seen_ids: set[str] = set()

    for d in local_dashboards:
        dash_id, payload = yaml_dashboard_to_api_payload(d)
        if dash_id not in remote_by_id:
            to_create.append((dash_id, payload))
            continue

        seen_ids.add(dash_id)
        remote = remote_by_id[dash_id]
        remote_name = remote.get("name", "")
        changed_fields: list[str] = []

        if payload.get("displayName") != remote.get("displayName"):
            changed_fields.append("displayName")
        if (payload.get("description") or "") != (
            remote.get("description") or ""
        ):
            # Send "" explicitly so UpdateDashboard clears remote text.
            payload.setdefault("description", "")
            changed_fields.append("description")

        # UpdateDashboard only accepts displayName, description, and
        # rootContainer in updateMask; tab containers hold filter/date_range.
        local_root = _canonicalize_for_diff(payload.get("rootContainer"))
        remote_root = _canonicalize_for_diff(remote.get("rootContainer"))
        if local_root != remote_root:
            changed_fields.append("rootContainer")

        if changed_fields:
            to_update.append((dash_id, payload, changed_fields, remote_name))
        else:
            unchanged.append(dash_id)

    to_delete = (
        []
        if only_dashboard
        else [
            r.get("name", "")
            for did, r in remote_by_id.items()
            if did not in seen_ids
            and r.get("name")
            and not r.get("readOnly", False)
        ]
    )

    report_lines = ["=== CX Insights Configurable Dashboards Diff ==="]
    if not to_create and not to_update and not to_delete:
        report_lines.append(
            f"All {len(unchanged)} dashboard(s) match remote state: "
            f"{', '.join(unchanged)}"
        )
    else:
        if to_create:
            report_lines.append(f"\n[+] To Create ({len(to_create)}):")
            for did, p in to_create:
                tabs = len(p.get("rootContainer", {}).get("widgets", []))
                report_lines.append(
                    f"  + {did} (displayName='{p.get('displayName')}', "
                    f"tabs={tabs})"
                )
        if to_update:
            report_lines.append(f"\n[~] To Update ({len(to_update)}):")
            for did, p, fields, _ in to_update:
                report_lines.append(f"  ~ {did} (changed: {', '.join(fields)})")
                if "rootContainer" in fields:
                    l_lines = json.dumps(
                        _canonicalize_for_diff(p.get("rootContainer", {})),
                        indent=2,
                        sort_keys=True,
                    ).splitlines()
                    r_lines = json.dumps(
                        _canonicalize_for_diff(
                            remote_by_id.get(did, {}).get("rootContainer", {})
                        ),
                        indent=2,
                        sort_keys=True,
                    ).splitlines()
                    for line in list(
                        difflib.unified_diff(
                            r_lines,
                            l_lines,
                            fromfile="remote",
                            tofile="local",
                            lineterm="",
                        )
                    )[:20]:
                        report_lines.append(f"      {line}")
        if to_delete:
            report_lines.append(
                f"\n[-] Remote custom dashboards NOT in YAML "
                f"({len(to_delete)}, preserved unless --force):"
            )
            for name in to_delete:
                report_lines.append(f"  - {name}")
        if unchanged:
            report_lines.append(
                f"\n[=] Unchanged ({len(unchanged)}): {', '.join(unchanged)}"
            )

    return {
        "to_create": to_create,
        "to_update": to_update,
        "to_delete": to_delete,
        "unchanged": unchanged,
        "report": "\n".join(report_lines),
    }


def _days_from_date_range(dr: Any, default_days: int | None) -> int | None:
    if not isinstance(dr, dict):
        return default_days
    rel = dr.get("relativeDateRange") or dr.get("relative")
    if not isinstance(rel, dict):
        return default_days
    unit = str(rel.get("unit", "")).upper()
    qty = int(rel.get("quantity", 7))
    multipliers = {"DAY": 1, "WEEK": 7, "MONTH": 30, "QUARTER": 90, "YEAR": 365}
    return qty * multipliers[unit] if unit in multipliers else default_days


def _collect_charts(
    container: dict[str, Any],
    tab_name: str,
    inherited_days: int | None,
    out: list[tuple[str, dict[str, Any], int | None]],
) -> None:
    days = _days_from_date_range(
        container.get("dateRangeConfig") or container.get("date_range"),
        inherited_days,
    )
    for w in container.get("widgets", []):
        if "container" in w or "Container" in w:
            sub = w.get("container") or w.get("Container")
            _collect_charts(sub, tab_name, days, out)
        elif "chart" in w or "Chart" in w:
            chart = w.get("chart") or w.get("Chart")
            c_days = _days_from_date_range(
                chart.get("dateRangeConfig") or chart.get("date_range"), days
            )
            out.append((tab_name, chart, c_days))


def _relative_start_filter(days: int) -> str:
    cutoff = (
        dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)
    ).strftime("%Y-%m-%dT%H:%M:%SZ")
    return f'start_time >= "{cutoff}"'


def cmd_verify(args: argparse.Namespace) -> int:
    """Executes every chart query live via :generativeInsights."""
    data = load_dashboards_yaml(
        args.file, allow_conversations_table=args.allow_conversations_table
    )
    data = _filter_local_dashboards(data, getattr(args, "dashboard_id", None))
    proj = args.project_id or data.get("project_id")
    loc = args.location or data.get("location", "us")
    if not proj:
        print("Error: Specify --project-id or set project_id in YAML.")
        return 1

    client = InsightsClient(project_id=proj, location=loc)
    dashboards = data.get("dashboards") or [data]
    failures = 0
    total = 0

    for d in dashboards:
        dash_id, payload = yaml_dashboard_to_api_payload(d)
        top_days = _days_from_date_range(payload.get("dateRangeConfig"), None)
        charts: list[tuple[str, dict[str, Any], int | None]] = []
        root = payload.get("rootContainer", {})
        for tab_widget in root.get("widgets", []):
            tab = tab_widget.get("container", {})
            tab_name = tab.get("displayName", "Tab")
            _collect_charts(tab, tab_name, top_days, charts)

        print(
            f"Verifying {len(charts)} chart(s) in '{dash_id}' against "
            f"{client.parent}:generativeInsights..."
        )
        for idx, (tab_name, chart, c_days) in enumerate(charts, start=1):
            title = chart.get("displayName", f"Chart #{idx}")
            if args.chart and args.chart.lower() not in title.lower():
                continue

            total += 1
            vis_type = chart.get("chartVisualizationType", "UNKNOWN")
            gen = chart.get("dataSource", {}).get("generativeInsights", {})
            sql = gen.get("sqlQuery", "")
            spec = gen.get("chartSpec")
            eff_days = args.last_days if args.last_days is not None else c_days
            filter_parts: list[str] = []
            if eff_days and not args.no_date_filter:
                filter_parts.append(_relative_start_filter(eff_days))
            if payload.get("filter"):
                filter_parts.append(str(payload["filter"]))
            if chart.get("filter"):
                filter_parts.append(str(chart["filter"]))
            if getattr(args, "filter", None):
                filter_parts.append(str(args.filter))
            filt = " AND ".join(filter_parts) if filter_parts else None

            try:
                op = client.run_generative_insights(
                    sql_query=sql,
                    chart_spec=spec,
                    filter_str=filt,
                )
                if "error" in op:
                    failures += 1
                    print(
                        f"  [FAIL] ({idx:02d}) [{tab_name}] {title} "
                        f"({vis_type}) -> RPC error: {op['error']}"
                    )
                    continue
                meta = op.get("metadata", {})
                if meta.get("errorMessages"):
                    failures += 1
                    print(
                        f"  [FAIL] ({idx:02d}) [{tab_name}] {title} "
                        f"({vis_type}) -> {meta['errorMessages']}"
                    )
                    continue
                resp = op.get("response", {})
                rows: list[Any] | None = None
                for g in resp.get("generativeResponses", []):
                    cs = g.get("chartSpec")
                    if cs is not None:
                        rows = cs.get("data", {}).get("values", [])
                        break
                if rows is None:
                    failures += 1
                    print(
                        f"  [FAIL] ({idx:02d}) [{tab_name}] {title} "
                        f"({vis_type}) -> No chartSpec returned in response: "
                        f"{resp}"
                    )
                    continue
                if len(rows) == 0 and not args.allow_empty:
                    failures += 1
                    print(
                        f"  [FAIL] ({idx:02d}) [{tab_name}] {title} "
                        f"({vis_type}) -> 0 rows returned"
                    )
                    continue
                if rows:
                    if vis_type == "SCORE_CARD" and all(
                        v is None for v in rows[0].values()
                    ):
                        failures += 1
                        print(
                            f"  [FAIL] ({idx:02d}) [{tab_name}] {title} "
                            f"({vis_type}) -> SCORE_CARD row is all null: "
                            f"{rows[0]}"
                        )
                        continue
                    if isinstance(spec, dict):
                        derived = _collect_all_transform_aliases(spec)
                        row_keys = set(rows[0].keys())
                        expected_fields = _extract_encoding_fields(spec)
                        missing_cols = [
                            f
                            for f in expected_fields
                            if f not in row_keys and f not in derived
                        ]
                        if missing_cols:
                            failures += 1
                            print(
                                f"  [FAIL] ({idx:02d}) [{tab_name}] {title} "
                                f"({vis_type}) -> Vega encoding fields "
                                f"{missing_cols} missing from SQL columns "
                                f"{list(rows[0].keys())}"
                            )
                            continue

                sample = rows[0] if rows else {}
                print(
                    f"  [OK]   ({idx:02d}) [{tab_name}] {title} ({vis_type}) "
                    f"| rows={len(rows)} | row0={sample}"
                )
            except Exception as exc:  # noqa: BLE001
                failures += 1
                print(
                    f"  [FAIL] ({idx:02d}) [{tab_name}] {title} ({vis_type}) "
                    f"-> {exc}"
                )

    print(
        f"\nVerification Summary: {total - failures}/{total} charts passed, "
        f"{failures} failed."
    )
    return 1 if failures else 0


def _api_to_yaml_dict(
    remote_dashboards: list[dict[str, Any]], project_id: str, location: str
) -> dict[str, Any]:
    exported: list[dict[str, Any]] = []
    for d in remote_dashboards:
        if d.get("readOnly", False):
            continue
        name = d.get("name", "")
        dash_id = name.split("/")[-1] if name else d.get("displayName", "dash")
        entry: dict[str, Any] = {
            "dashboard_id": dash_id,
            "display_name": d.get("displayName", dash_id),
        }
        if d.get("description"):
            entry["description"] = d["description"]
        if d.get("filter"):
            entry["filter"] = d["filter"]
        if isinstance(d.get("dateRangeConfig"), dict):
            entry["date_range"] = _api_date_range_to_yaml(d["dateRangeConfig"])
        if isinstance(d.get("rootContainer"), dict):
            entry["root_container"] = _api_container_to_yaml(d["rootContainer"])
        exported.append(entry)
    return {
        "version": "1.0",
        "project_id": project_id,
        "location": location,
        "dashboards": exported,
    }


def parse_args() -> argparse.Namespace:
    """Parses CLI arguments for dashboard validation, verification, and sync."""
    parser = argparse.ArgumentParser(
        description=(
            "Validate, verify, diff, push, pull, list, and delete CX Insights "
            "Dashboards."
        )
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    val_p = subparsers.add_parser(
        "validate",
        help="Run offline YAML schema & Vega-Lite contract checks.",
    )
    val_p.add_argument("--file", default="dashboards.yaml")
    val_p.add_argument(
        "--only-dashboard", "--dashboard-id", dest="only_dashboard"
    )
    val_p.add_argument("--allow-conversations-table", action="store_true")

    verify_p = subparsers.add_parser(
        "verify",
        help="Execute all chart SQL queries live via :generativeInsights.",
    )
    verify_p.add_argument("--file", default="dashboards.yaml")
    verify_p.add_argument("--project-id")
    verify_p.add_argument("--location")
    verify_p.add_argument(
        "--dashboard-id", "--only-dashboard", dest="dashboard_id"
    )
    verify_p.add_argument("--chart", help="Substring filter on chart title.")
    verify_p.add_argument(
        "--last-days",
        type=int,
        help="Override N days lookback filter for verification.",
    )
    verify_p.add_argument(
        "--no-date-filter",
        action="store_true",
        help="Run SQL without relative start_time filter.",
    )
    verify_p.add_argument(
        "--allow-empty",
        action="store_true",
        help="Do not fail verification if a valid SQL query returns 0 rows.",
    )
    verify_p.add_argument(
        "--allow-conversations-table",
        action="store_true",
        help="Suppress warning when using `FROM conversations`.",
    )
    verify_p.add_argument(
        "--filter",
        help=(
            "Additional AIP-160 filter appended to :generativeInsights "
            "requests."
        ),
    )

    diff_p = subparsers.add_parser(
        "diff", help="Diff local YAML against remote CX Insights project."
    )
    diff_p.add_argument("--file", default="dashboards.yaml")
    diff_p.add_argument("--project-id")
    diff_p.add_argument("--location")
    diff_p.add_argument(
        "--only-dashboard", "--dashboard-id", dest="only_dashboard"
    )
    diff_p.add_argument("--allow-conversations-table", action="store_true")

    push_p = subparsers.add_parser(
        "push", help="Deploy local YAML dashboards to CX Insights."
    )
    push_p.add_argument("--file", default="dashboards.yaml")
    push_p.add_argument("--project-id")
    push_p.add_argument("--location")
    push_p.add_argument(
        "--only-dashboard", "--dashboard-id", dest="only_dashboard"
    )
    push_p.add_argument("--dry-run", action="store_true")
    push_p.add_argument("--allow-conversations-table", action="store_true")
    push_p.add_argument(
        "--force",
        action="store_true",
        help="Delete non-readOnly remote dashboards absent from YAML.",
    )

    pull_p = subparsers.add_parser(
        "pull", help="Export remote custom dashboards to YAML."
    )
    pull_p.add_argument("--project-id", required=True)
    pull_p.add_argument("--location", default="us")
    pull_p.add_argument("--out", default="pulled_dashboards.yaml")

    list_p = subparsers.add_parser(
        "list", help="List all dashboards in a CX Insights project."
    )
    list_p.add_argument("--project-id", required=True)
    list_p.add_argument("--location", default="us")

    del_p = subparsers.add_parser(
        "delete", help="Delete a custom dashboard by ID or resource name."
    )
    del_p.add_argument("--project-id", required=True)
    del_p.add_argument("--location", default="us")
    del_p.add_argument("--dashboard-id", required=True)

    return parser.parse_args()


def main() -> int:
    """CLI entrypoint."""
    args = parse_args()

    if args.command == "validate":
        data = load_dashboards_yaml(
            args.file, allow_conversations_table=args.allow_conversations_table
        )
        data = _filter_local_dashboards(data, args.only_dashboard)
        dashboards = data.get("dashboards") or [data]
        for d in dashboards:
            did, payload = yaml_dashboard_to_api_payload(d)
            charts: list[tuple[str, dict[str, Any], int | None]] = []
            for tab_w in payload.get("rootContainer", {}).get("widgets", []):
                tab = tab_w.get("container", {})
                _collect_charts(tab, tab.get("displayName", "Tab"), 60, charts)
            tab_cnt = len(payload.get("rootContainer", {}).get("widgets", []))
            print(
                f"[OK] {did}: displayName={payload.get('displayName')!r}, "
                f"tabs={tab_cnt}, charts={len(charts)}"
            )
        return 0

    if args.command == "verify":
        return cmd_verify(args)

    if args.command == "list":
        client = InsightsClient(
            project_id=args.project_id, location=args.location
        )
        for d in client.list_dashboards():
            did = d.get("name", "").split("/")[-1]
            ro = "readOnly" if d.get("readOnly") else "custom"
            print(f"{did:40s} [{ro:8s}]  {d.get('displayName', '')}")
        return 0

    if args.command == "delete":
        client = InsightsClient(
            project_id=args.project_id, location=args.location
        )
        client.delete_dashboard(args.dashboard_id)
        print(f"Deleted {client.parent}/dashboards/{args.dashboard_id}")
        return 0

    if args.command == "pull":
        client = InsightsClient(
            project_id=args.project_id, location=args.location
        )
        remote = client.list_dashboards()
        out_dict = _api_to_yaml_dict(remote, args.project_id, args.location)
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        with open(args.out, "w", encoding="utf-8") as f:
            yaml.safe_dump(
                out_dict,
                f,
                sort_keys=False,
                default_flow_style=False,
                allow_unicode=True,
            )
        print(
            f"Exported {len(out_dict['dashboards'])} custom dashboard(s) to "
            f"{args.out}"
        )
        return 0

    data = load_dashboards_yaml(
        args.file,
        allow_conversations_table=getattr(
            args, "allow_conversations_table", False
        ),
    )
    only_dash = getattr(args, "only_dashboard", None)
    data = _filter_local_dashboards(data, only_dash)
    proj = args.project_id or data.get("project_id")
    loc = args.location or data.get("location", "us")
    if not proj:
        print("Error: Specify --project-id or set project_id in YAML.")
        return 1

    client = InsightsClient(project_id=proj, location=loc)
    remote = client.list_dashboards()
    diff = diff_dashboards(data, remote, only_dashboard=only_dash)
    print(diff["report"])

    if args.command == "diff":
        return 0

    if args.dry_run:
        print("\n[Dry Run] Validation passed; no remote mutations executed.")
        return 0

    created: list[str] = []
    for dash_id, payload in diff["to_create"]:
        print(f"Creating dashboard '{dash_id}' in {client.parent}...")
        res = client.create_dashboard(dashboard=payload, dashboard_id=dash_id)
        dash_url = (
            f"https://ccai.cloud.google.com/insights/projects/{proj}"
            f"/locations/{loc}/configurable-dashboards/{dash_id}/view/0"
        )
        print(f"  Created: {res.get('name')}")
        print(f"  Console: {dash_url}")
        created.append(dash_id)

    updated: list[str] = []
    for dash_id, payload, fields, remote_name in diff["to_update"]:
        print(
            f"Updating dashboard '{dash_id}' ({remote_name}) "
            f"[mask={','.join(fields)}]..."
        )
        res = client.update_dashboard(
            name=remote_name, dashboard=payload, update_mask=fields
        )
        dash_url = (
            f"https://ccai.cloud.google.com/insights/projects/{proj}"
            f"/locations/{loc}/configurable-dashboards/{dash_id}/view/0"
        )
        print(f"  Updated: {res.get('name')}")
        print(f"  Console: {dash_url}")
        updated.append(dash_id)

    deleted: list[str] = []
    if diff["to_delete"]:
        if args.force:
            for remote_name in diff["to_delete"]:
                print(f"Deleting dashboard '{remote_name}'...")
                client.delete_dashboard(remote_name)
                deleted.append(remote_name)
        else:
            print(
                f"\n[Info] Preserved {len(diff['to_delete'])} existing remote "
                "dashboard(s) not listed in YAML (pass --force to delete)."
            )

    print(
        f"\nPush Complete: created={len(created)}, updated={len(updated)}, "
        f"deleted={len(deleted)}, unchanged={len(diff['unchanged'])}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
