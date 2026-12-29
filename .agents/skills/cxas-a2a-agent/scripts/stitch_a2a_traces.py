#!/usr/bin/env python3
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
"""Offline A2A trace stitcher for CES and ADK orchestrators + GECX specialists.

Chains JSON trace exports from `cxas trace get --format json` (or an ADK
orchestrator hop log JSON) together with one or more GECX specialist traces
into a unified chronological conversation timeline, while flagging:

- COLLISION_SHARED_ID: orchestrator and specialist share the same
  conversation_id, or two distinct specialists share the same context_id.
- TURN_COUNT_MISMATCH: orchestrator dispatched N hops to a specialist
  context_id, but the specialist trace has M != N turns (storage overwrite or
  context_id reuse across calls).
- NONCE_MISMATCH: specialist echoed a different nonce than the orchestrator
  dispatched (stale envelope).
- UNMATCHED_HOP: orchestrator hop has no matching turn in the specialist trace.
"""

from __future__ import annotations

import argparse
import datetime
import json
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class Anomaly:
    """Single cross-app trace integrity finding."""

    severity: str  # "ERROR", "WARNING" or "INFO"
    code: str
    specialist: str
    message: str


@dataclass
class SpecialistTurn:
    """Normalized turn extracted from a specialist `cxas trace get` JSON."""

    specialist: str
    conversation_id: str
    turn: int
    start_time: str = ""
    end_time: str = ""
    duration_ms: float | None = None
    user_text: str = ""
    agent_text: str = ""
    nonce_in: str = ""
    nonce_out: str = ""
    tool_names: list[str] = field(default_factory=list)
    logs: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class OrchestratorHop:
    """Single A2A hop recorded by either a CES or ADK orchestrator."""

    turn: int
    specialist: str
    context_id: str
    nonce: str = ""
    echoed_nonce: str = ""
    task: str = ""
    spoken_response: str = ""
    outcome: str = ""
    t_send: str = ""
    t_recv: str = ""
    matched_specialist_turn: SpecialistTurn | None = None
    # How the specialist turn was joined: "nonce", "time" or "sequence".
    join: str = ""


def _load_json(path: Path) -> dict[str, Any]:
    with path.open(encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        raise ValueError(f"Expected JSON object in {path}")
    return data


def _as_int(value: Any, default: int = 0) -> int:
    """`value` as an int; `default` when it is missing or not a number."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _trace_logs(trace: dict[str, Any]) -> list[Any]:
    """Cloud Logging rows of a trace export.

    `cxas trace get --with-logs` writes them under `extras["Cloud Logs"]`; a
    top-level `logs` list is accepted too.
    """
    rows = trace.get("logs")
    if not isinstance(rows, list):
        extras = trace.get("extras")
        rows = extras.get("Cloud Logs") if isinstance(extras, dict) else None
    return rows if isinstance(rows, list) else []


def _parse_iso(ts: str) -> datetime.datetime | None:
    raw = str(ts or "").strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        return datetime.datetime.fromisoformat(raw)
    except ValueError:
        return None


def _find_nonce_recursive(obj: Any, *, key_hint: str = "") -> str:
    """Locate a `nonce` string inside nested dicts/JSON strings."""
    if isinstance(obj, str):
        s = obj.strip()
        if s.startswith("{") and "nonce" in s:
            try:
                return _find_nonce_recursive(json.loads(s), key_hint=key_hint)
            except json.JSONDecodeError:
                return ""
        return ""
    if isinstance(obj, dict):
        if key_hint and key_hint in obj:
            found = _find_nonce_recursive(obj[key_hint])
            if found:
                return found
        if isinstance(obj.get("nonce"), str) and obj["nonce"].strip():
            return obj["nonce"].strip()
        for val in obj.values():
            found = _find_nonce_recursive(val)
            if found:
                return found
    elif isinstance(obj, list):
        for item in obj:
            found = _find_nonce_recursive(item)
            if found:
                return found
    return ""


def _extract_specialist_turns(
    label: str, trace: dict[str, Any]
) -> tuple[str, list[SpecialistTurn]]:
    conv_id = str(
        trace.get("conversation_id")
        or str(trace.get("name") or "").rsplit("/", maxsplit=1)[-1]
    ).strip()

    entries_by_turn: dict[int, list[dict[str, Any]]] = {}
    for entry in trace.get("entries") or []:
        if not isinstance(entry, dict):
            continue
        t_idx = _as_int(entry.get("turn"))
        entries_by_turn.setdefault(t_idx, []).append(entry)

    metrics_by_turn: dict[int, dict[str, Any]] = {}
    for metric in trace.get("turn_metrics") or []:
        if isinstance(metric, dict):
            metrics_by_turn[_as_int(metric.get("turn"))] = metric

    all_logs = _trace_logs(trace)
    turn_indices = sorted(set(entries_by_turn) | set(metrics_by_turn))
    turns: list[SpecialistTurn] = []

    for t_idx in turn_indices:
        t_entries = entries_by_turn.get(t_idx, [])
        metric = metrics_by_turn.get(t_idx, {})

        user_parts: list[str] = []
        agent_parts: list[str] = []
        tool_names: list[str] = []
        nonce_in = ""
        nonce_out = ""

        for e in t_entries:
            kind = str(e.get("kind") or "")
            if kind == "user":
                txt = str(e.get("text") or "").strip()
                if txt:
                    user_parts.append(txt)
            elif kind == "agent":
                txt = str(e.get("text") or "").strip()
                if txt:
                    agent_parts.append(txt)
            elif kind == "tool_call":
                tname = str(e.get("name") or e.get("tool") or "").strip()
                if tname:
                    tool_names.append(tname)
                if not nonce_in:
                    nonce_in = _find_nonce_recursive(
                        e.get("args"), key_hint="a2a_in"
                    )
            elif kind == "tool_response" and not nonce_out:
                nonce_out = _find_nonce_recursive(
                    e.get("response"), key_hint="a2a_out"
                )

        raw_turn = metric.get("raw_turn")
        if not nonce_in and raw_turn:
            nonce_in = _find_nonce_recursive(raw_turn, key_hint="a2a_in")
        if not nonce_out and raw_turn:
            nonce_out = _find_nonce_recursive(raw_turn, key_hint="a2a_out")

        t_start = str(metric.get("start_time") or "")
        t_end = str(metric.get("end_time") or "")
        start_dt = _parse_iso(t_start)
        end_dt = _parse_iso(t_end)

        matched_logs: list[dict[str, Any]] = []
        if isinstance(all_logs, list) and start_dt and end_dt:
            lo = start_dt - datetime.timedelta(seconds=1)
            hi = end_dt + datetime.timedelta(seconds=1)
            for log_row in all_logs:
                if not isinstance(log_row, dict):
                    continue
                ldt = _parse_iso(str(log_row.get("timestamp") or ""))
                if ldt and lo <= ldt <= hi:
                    matched_logs.append(log_row)

        turns.append(
            SpecialistTurn(
                specialist=label,
                conversation_id=conv_id,
                turn=t_idx,
                start_time=t_start,
                end_time=t_end,
                duration_ms=metric.get("duration_ms"),
                user_text=" ".join(user_parts),
                agent_text=" ".join(agent_parts),
                nonce_in=nonce_in,
                nonce_out=nonce_out,
                tool_names=tool_names,
                logs=matched_logs,
            )
        )
    return conv_id, turns


def _extract_orchestrator_hops(
    orch_trace: dict[str, Any],
    specialist_labels: set[str],
    specialist_conv_ids: dict[str, str],
    tool_labels: dict[str, str] | None = None,
) -> tuple[str, list[OrchestratorHop]]:
    """Extract A2A hops from an ADK hop log or a CES orchestrator trace.

    In a CES trace a tool call is a hop when `tool_labels` names its tool, or
    when its arguments carry the A2A `task` / `contextId` and its tool name or
    contextId points at one specialist label (see `_match_specialist_label`).
    """
    # Case 1: ADK structured hop log (`{"orchestrator_session_id", "hops"}`).
    if isinstance(orch_trace.get("hops"), list):
        orch_id = str(
            orch_trace.get("orchestrator_session_id")
            or orch_trace.get("session_id")
            or orch_trace.get("conversation_id")
            or ""
        ).strip()
        hops: list[OrchestratorHop] = []
        for idx, raw in enumerate(orch_trace["hops"]):
            if not isinstance(raw, dict):
                continue
            spec = str(
                raw.get("specialist") or raw.get("specialist_app") or ""
            ).strip()
            ctx_id = str(
                raw.get("context_id") or raw.get("contextId") or ""
            ).strip()
            hops.append(
                OrchestratorHop(
                    turn=_as_int(raw.get("turn"), idx),
                    specialist=spec,
                    context_id=ctx_id,
                    nonce=str(raw.get("nonce") or "").strip(),
                    echoed_nonce=str(raw.get("echoed_nonce") or "").strip(),
                    task=str(raw.get("task") or "").strip(),
                    spoken_response=str(
                        raw.get("spoken_response") or ""
                    ).strip(),
                    outcome=str(raw.get("outcome") or "").strip(),
                    t_send=str(raw.get("t_send") or "").strip(),
                    t_recv=str(raw.get("t_recv") or "").strip(),
                )
            )
        return orch_id, hops

    # Case 2: CES orchestrator `cxas trace get --format json`.
    orch_id = str(
        orch_trace.get("conversation_id")
        or str(orch_trace.get("name") or "").rsplit("/", maxsplit=1)[-1]
    ).strip()

    conv_id_to_label = {
        cid: lbl for lbl, cid in specialist_conv_ids.items() if cid
    }
    metrics_by_turn = {
        _as_int(m.get("turn")): m
        for m in (orch_trace.get("turn_metrics") or [])
        if isinstance(m, dict)
    }
    named = dict(tool_labels or {})

    hops = []
    # Calls awaiting their response, per tool name, oldest first: two calls to
    # the same tool before either answers keep their own responses.
    pending_by_name: dict[str, list[OrchestratorHop]] = {}
    for entry in orch_trace.get("entries") or []:
        if not isinstance(entry, dict):
            continue
        kind = str(entry.get("kind") or "")
        turn_idx = _as_int(entry.get("turn"))
        metric = metrics_by_turn.get(turn_idx, {})

        if kind == "tool_call":
            tname = str(entry.get("name") or entry.get("tool") or "").strip()
            raw_args = entry.get("args")
            args = raw_args if isinstance(raw_args, dict) else {}
            ctx_id = str(
                args.get("contextId") or args.get("context_id") or ""
            ).strip()
            task = str(args.get("task") or "").strip()
            if tname in named:
                matched_label = named[tname]
            elif "task" in args or ctx_id:
                # Only an A2A call (task / contextId arguments) can be a hop;
                # any other orchestrator tool is not, whatever its name.
                matched_label = _match_specialist_label(
                    tname, ctx_id, specialist_labels, conv_id_to_label
                )
            else:
                matched_label = ""
            if not matched_label:
                continue
            hop = OrchestratorHop(
                turn=turn_idx,
                specialist=matched_label,
                context_id=ctx_id or specialist_conv_ids.get(matched_label, ""),
                nonce=_find_nonce_recursive(args, key_hint="a2a_in"),
                task=task,
                t_send=str(metric.get("start_time") or ""),
                t_recv=str(metric.get("end_time") or ""),
            )
            hops.append(hop)
            pending_by_name.setdefault(tname, []).append(hop)
        elif kind == "tool_response":
            tname = str(entry.get("name") or entry.get("tool") or "").strip()
            waiting = pending_by_name.get(tname) or []
            if not waiting:
                continue
            hop = waiting.pop(0)
            resp = entry.get("response")
            if isinstance(resp, dict):
                raw_msg = resp.get("message")
                msg = raw_msg if isinstance(raw_msg, dict) else {}
                resp_ctx = str(
                    msg.get("context_id")
                    or msg.get("contextId")
                    or resp.get("context_id")
                    or resp.get("contextId")
                    or ""
                ).strip()
                if resp_ctx and not hop.context_id:
                    hop.context_id = resp_ctx
                hop.echoed_nonce = _find_nonce_recursive(
                    resp, key_hint="a2a_out"
                )
                if not hop.spoken_response:
                    parts = msg.get("parts") or []
                    if isinstance(parts, list):
                        hop.spoken_response = " ".join(
                            str(p.get("text") or "").strip()
                            for p in parts
                            if isinstance(p, dict)
                            and str(p.get("text") or "").strip()
                        )
    return orch_id, hops


def _match_specialist_label(
    tool_name: str,
    context_id: str,
    specialist_labels: set[str],
    conv_id_to_label: dict[str, str],
) -> str:
    if context_id and context_id in conv_id_to_label:
        return conv_id_to_label[context_id]
    lowered = tool_name.lower()
    for lbl in sorted(specialist_labels):
        if lbl.lower() == lowered or lbl.lower() in lowered:
            return lbl
    return ""


def stitch(
    orch_trace: dict[str, Any],
    specialist_traces: dict[str, dict[str, Any]],
    tool_labels: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Stitch orchestrator and specialist traces and detect A2A anomalies.

    `tool_labels` maps an orchestrator tool name to a specialist label, for
    remote tools whose names do not contain the label.
    """
    anomalies: list[Anomaly] = []
    spec_conv_ids: dict[str, str] = {}
    spec_turns: dict[str, list[SpecialistTurn]] = {}

    for label, trace in specialist_traces.items():
        cid, turns = _extract_specialist_turns(label, trace)
        spec_conv_ids[label] = cid
        spec_turns[label] = turns

    orch_id, hops = _extract_orchestrator_hops(
        orch_trace, set(specialist_traces), spec_conv_ids, tool_labels
    )

    # Check 2: Session-ID collision across two distinct specialists.
    seen_cids: dict[str, str] = {}
    for label, cid in spec_conv_ids.items():
        if not cid:
            continue
        prev = seen_cids.get(cid)
        if prev is not None and prev != label:
            anomalies.append(
                Anomaly(
                    severity="ERROR",
                    code="COLLISION_SHARED_ID",
                    specialist=label,
                    message=(
                        f"Specialists '{prev}' and '{label}' share the same "
                        f"context_id/conversation_id '{cid}'; allocate "
                        "distinct app-prefixed contextIds per specialist."
                    ),
                )
            )
        else:
            seen_cids[cid] = label

    # Index available specialist turns for 1:1 matching.
    used_turns: dict[str, set[int]] = {lbl: set() for lbl in specialist_traces}
    hops_per_spec: dict[str, int] = {lbl: 0 for lbl in specialist_traces}

    for hop in hops:
        lbl = hop.specialist
        if lbl in hops_per_spec:
            hops_per_spec[lbl] += 1
        candidates = [
            t
            for t in spec_turns.get(lbl, [])
            if t.turn not in used_turns.get(lbl, set())
        ]
        matched: SpecialistTurn | None = None
        join = ""

        # Join 1: Exact nonce match.
        if hop.nonce:
            for cand in candidates:
                if hop.nonce in {cand.nonce_in, cand.nonce_out}:
                    matched, join = cand, "nonce"
                    break

        # Join 2: Timestamp window [t_send - 2s, t_recv + 2s].
        if matched is None:
            send_dt = _parse_iso(hop.t_send)
            recv_dt = _parse_iso(hop.t_recv) or send_dt
            if send_dt and recv_dt:
                lo = send_dt - datetime.timedelta(seconds=2)
                hi = recv_dt + datetime.timedelta(seconds=2)
                for cand in candidates:
                    cdt = _parse_iso(cand.start_time)
                    if cdt and lo <= cdt <= hi:
                        matched, join = cand, "time"
                        break

        # Join 3: Next unused sequential turn for that specialist.
        if matched is None and candidates:
            matched, join = candidates[0], "sequence"

        if matched is not None:
            used_turns[lbl].add(matched.turn)
            hop.matched_specialist_turn = matched
            hop.join = join
            effective_echo = hop.echoed_nonce or matched.nonce_out
            if hop.nonce and effective_echo and hop.nonce != effective_echo:
                anomalies.append(
                    Anomaly(
                        severity="ERROR",
                        code="NONCE_MISMATCH",
                        specialist=lbl,
                        message=(
                            f"Turn {hop.turn}: dispatched nonce '{hop.nonce}' "
                            f"!= echoed nonce '{effective_echo}' "
                            "(stale envelope)."
                        ),
                    )
                )
        else:
            anomalies.append(
                Anomaly(
                    severity="WARNING",
                    code="UNMATCHED_HOP",
                    specialist=lbl,
                    message=(
                        f"Turn {hop.turn}: orchestrator hop to '{lbl}' "
                        f"(context_id='{hop.context_id}', nonce='{hop.nonce}') "
                        "has no matching turn in the specialist trace."
                    ),
                )
            )

    # Check 3: Turn count drift per specialist.
    for label, turns in spec_turns.items():
        dispatched = hops_per_spec.get(label, 0)
        recorded = len(turns)
        if dispatched != recorded:
            anomalies.append(
                Anomaly(
                    severity="WARNING",
                    code="TURN_COUNT_MISMATCH",
                    specialist=label,
                    message=(
                        f"Orchestrator dispatched {dispatched} hop(s) to "
                        f"'{label}', but specialist trace has {recorded} "
                        "recorded turn(s) (possible storage overwrite or "
                        "context_id reuse)."
                    ),
                )
            )

    # Check 1: Session-ID shared by the orchestrator and a specialist. In
    # CES-to-CES (remoteAgentTool) the platform gives the specialist the
    # orchestrator's session ID, so a shared ID alone is expected (INFO). It
    # matters when stored turns are missing: with a turn-count mismatch on the
    # same specialist it is raised to WARNING.
    drifted = {
        a.specialist for a in anomalies if a.code == "TURN_COUNT_MISMATCH"
    }
    for label, cid in spec_conv_ids.items():
        if orch_id and cid and orch_id == cid:
            lost = label in drifted
            anomalies.append(
                Anomaly(
                    severity="WARNING" if lost else "INFO",
                    code="COLLISION_SHARED_ID",
                    specialist=label,
                    message=(
                        f"Orchestrator and specialist '{label}' share the same "
                        f"conversation_id '{cid}'"
                        + (
                            "; with the turn-count mismatch above, stored "
                            "turns were likely overwritten (same turn number "
                            "written by both apps, e.g. the specialist's "
                            "turn-1 [warm-up])."
                            if lost
                            else " (expected for CES-to-CES remoteAgentTool; "
                            "a problem only if stored turns go missing)."
                        )
                    ),
                )
            )

    return {
        "orchestrator_session_id": orch_id,
        "specialists": spec_conv_ids,
        "hops": [asdict(h) for h in hops],
        "anomalies": [asdict(a) for a in anomalies],
    }


def render_markdown(result: dict[str, Any]) -> str:
    """Render stitched timeline and anomalies as concise Markdown."""
    orch_sid = result.get("orchestrator_session_id") or "(unknown)"
    lines = [
        "# Stitched A2A Conversation Trace",
        "",
        f"- **Orchestrator session:** `{orch_sid}`",
    ]
    for lbl, cid in sorted((result.get("specialists") or {}).items()):
        cid_label = cid or "(unknown)"
        lines.append(f"- **Specialist `{lbl}` contextId:** `{cid_label}`")
    lines.append("")

    anomalies = result.get("anomalies") or []
    lines.append(f"## Integrity Checks ({len(anomalies)} finding(s))")
    lines.append("")
    if not anomalies:
        lines.append(
            "- No session-ID collisions, nonce mismatches, "
            "or turn count drift detected."
        )
    else:
        for a in anomalies:
            lines.append(
                f"- **[{a['severity']}] `{a['code']}` "
                f"(`{a['specialist']}`):** {a['message']}"
            )
    lines.append("")

    lines.append("## Chained Timeline")
    lines.append("")
    for hop in result.get("hops") or []:
        spec_turn = hop.get("matched_specialist_turn")
        nonce_label = hop["nonce"] or "-"
        lines.append(
            f"### Turn {hop['turn']} -> `{hop['specialist']}` "
            f"(contextId: `{hop['context_id']}`, nonce: `{nonce_label}`)"
        )
        lines.append(f"- **Task sent:** {hop['task'] or '(empty)'}")
        if hop.get("spoken_response"):
            lines.append(f"- **Relayed reply:** {hop['spoken_response']}")
        if hop.get("outcome"):
            lines.append(f"- **Outcome:** `{hop['outcome']}`")
        if spec_turn:
            dur = (
                f"{spec_turn['duration_ms']:.0f} ms"
                if isinstance(spec_turn.get("duration_ms"), (int, float))
                else "n/a"
            )
            tools = ", ".join(spec_turn.get("tool_names") or []) or "(none)"
            lines.append(
                f"- **Specialist turn {spec_turn['turn']}** "
                f"(duration: {dur}, tools: `{tools}`, "
                f"joined by: {hop.get('join') or 'n/a'})"
            )
            if spec_turn.get("agent_text"):
                lines.append(f"  - Specialist reply: {spec_turn['agent_text']}")
            if spec_turn.get("logs"):
                log_count = len(spec_turn["logs"])
                lines.append(f"  - Matched Cloud Logs: {log_count} entry(ies)")
        else:
            lines.append("- **Specialist turn:** *(unmatched)*")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _parse_spec_arg(items: list[str]) -> dict[str, Path]:
    mapping: dict[str, Path] = {}
    for item in items:
        if "=" not in item:
            raise argparse.ArgumentTypeError(
                f"Expected LABEL=PATH for --specialist, got '{item}'."
            )
        label, raw_path = item.split("=", maxsplit=1)
        mapping[label.strip()] = Path(raw_path.strip()).expanduser()
    return mapping


def _parse_tool_arg(items: list[str]) -> dict[str, str]:
    """{tool_name: label} from repeatable LABEL=TOOL_NAME arguments."""
    mapping: dict[str, str] = {}
    for item in items:
        if "=" not in item:
            raise argparse.ArgumentTypeError(
                f"Expected LABEL=TOOL_NAME for --tool, got '{item}'."
            )
        label, tool_name = item.split("=", maxsplit=1)
        mapping[tool_name.strip()] = label.strip()
    return mapping


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Stitch orchestrator and specialist A2A traces into one timeline."
        )
    )
    parser.add_argument(
        "--orchestrator",
        required=True,
        type=Path,
        help=(
            "Path to orchestrator trace JSON "
            "(`cxas trace get --format json` or ADK hop log)."
        ),
    )
    parser.add_argument(
        "--specialist",
        action="append",
        default=[],
        help="Specialist trace as LABEL=PATH (repeatable).",
    )
    parser.add_argument(
        "--tool",
        action="append",
        default=[],
        help=(
            "Orchestrator remote tool for a specialist as LABEL=TOOL_NAME "
            "(repeatable; needed when the tool name does not contain LABEL)."
        ),
    )
    parser.add_argument(
        "--format",
        choices=["md", "json"],
        default="md",
        help="Output format (default: md).",
    )
    args = parser.parse_args(argv)

    orch_trace = _load_json(args.orchestrator.expanduser())
    spec_paths = _parse_spec_arg(args.specialist)
    spec_traces = {lbl: _load_json(path) for lbl, path in spec_paths.items()}

    result = stitch(orch_trace, spec_traces, _parse_tool_arg(args.tool))
    if args.format == "json":
        print(json.dumps(result, indent=2))
    else:
        print(render_markdown(result))

    has_errors = any(a["severity"] == "ERROR" for a in result["anomalies"])
    return 1 if has_errors else 0


if __name__ == "__main__":
    sys.exit(main())
