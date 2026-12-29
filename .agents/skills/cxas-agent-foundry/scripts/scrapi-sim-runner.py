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

"""LLM-User Simulation eval runner using cxas-scrapi.

Extends SimulationEvals to support session variables, multi-step goals,
and proper handling of agent-terminated sessions.

Usage:
  python scripts/scrapi-sim-runner.py run [--priority P0] [--runs 3]
  python scripts/scrapi-sim-runner.py run --eval outage_voice_current --verbose
  python scripts/scrapi-sim-runner.py convert [--priority P0]
  python scripts/scrapi-sim-runner.py list
"""

import argparse
import json
import os
import sys
import time
import typing
from datetime import datetime
from typing import Any

import yaml
from config import (
    add_env_arg,
    clean_env_arg,
    gemini_location_kwarg,
    get_project_path,
    load_app_name,
    load_config,
    resolve_gemini_location_from_config,
)

from cxas_scrapi.core.audio_transformer import parse_noise_snr
from cxas_scrapi.evals.simulation_evals import (
    _DEFAULT_SIM_USER_MODEL,
    LLMUserConversation,
    SimulationEvals,
)
from cxas_scrapi.utils.reporting import (
    _load_sim_test_cases,
    generate_html_report,
)

USER_AGENT_EXTENSION = "skill/cxas-agent-foundry/scrapi-sim-runner"


EVALS_YAML = get_project_path("evals", "scenarios", "scenarios.yaml")
SIM_EVALS_YAML = get_project_path("evals", "simulations", "simulations.yaml")
SIM_TESTS_DIR = get_project_path("evals", "simulations")
REPORTS_DIR = get_project_path("eval-reports")

_DEFAULT_MODEL = _DEFAULT_SIM_USER_MODEL
_DEFAULT_EVAL_MODEL = "gemini-3-flash-preview"


def load_yaml() -> typing.Any:
    if not os.path.exists(EVALS_YAML):
        return {"meta": {}, "evals": []}
    with open(EVALS_YAML) as f:
        return yaml.safe_load(f) or {"meta": {}, "evals": []}


def load_sim_templates() -> typing.Any:
    """Load sim eval templates from simulations.yaml."""
    if not os.path.exists(SIM_EVALS_YAML):
        return {}

    cases = _load_sim_test_cases(SIM_EVALS_YAML)
    with open(SIM_EVALS_YAML) as f:
        data = yaml.safe_load(f) or {}
    common_expectations = (
        data.get("common_expectations", []) if isinstance(data, dict) else []
    )

    res = {}
    for c in cases:
        if isinstance(c, dict) and "name" in c:
            c_copy = c.copy()
            if common_expectations:
                spec = [
                    x
                    for x in c_copy.get("expectations", [])
                    if x not in common_expectations
                ]
                c_copy["expectations"] = spec + common_expectations
            res[c_copy["name"]] = c_copy
    return res


def get_app_name(env: typing.Optional[str] = None) -> typing.Any:
    return load_app_name(env=env)


def build_test_case(ev: dict[str, Any]) -> dict[str, Any] | None:
    """Build a sim test case from sim template.

    Variables come from simulations.yaml.
    """
    name = ev["name"]
    templates = load_sim_templates()

    if name not in templates:
        return None

    template = templates[name].copy()
    template["metadata"] = {
        "prd_id": ev.get("prd_id", ""),
        "priority": ev.get("priority", ""),
        "severity": ev.get("severity", ""),
    }
    return template


class EnhancedSimRunner(SimulationEvals):
    """Extended SimulationEvals that defaults initial utterance to 'Hi'."""

    def simulate_conversation(
        self,
        test_case: dict[str, Any],
        sim_user_model: str | None = _DEFAULT_SIM_USER_MODEL,
        eval_model: str | None = _DEFAULT_EVAL_MODEL,
        session_id: str | None = None,
        console_logging: bool = True,
        modality: str = "text",
        capture_agent_audio: bool = False,
        background_noise_file: str | None = None,
        bg_noise_snr: float | None = None,
        burst_noise_files: list[str] | None = None,
        burst_noise_snr: float | None = None,
        use_tool_fakes: bool = False,
        voice_config: dict[str, Any] | None = None,
        initial_utterance: str = "Hi",
        **kwargs: Any,
    ) -> LLMUserConversation:
        return super().simulate_conversation(
            test_case=test_case,
            sim_user_model=sim_user_model,
            eval_model=eval_model,
            session_id=session_id,
            console_logging=console_logging,
            modality=modality,
            capture_agent_audio=capture_agent_audio,
            background_noise_file=background_noise_file,
            bg_noise_snr=bg_noise_snr,
            burst_noise_files=burst_noise_files,
            burst_noise_snr=burst_noise_snr,
            use_tool_fakes=use_tool_fakes,
            voice_config=voice_config,
            initial_utterance=initial_utterance,
            **kwargs,
        )


def _parse_priorities(priority: typing.Any) -> typing.Any:
    """Parse a priority arg like 'P0' or 'P0,P1,P2' into an upper-cased set."""
    if not priority:
        return None
    return {p.strip().upper() for p in priority.split(",") if p.strip()}


def filter_evals(
    evals: typing.Any, priority: typing.Any = None, tag: typing.Any = None
) -> typing.Any:
    prios = _parse_priorities(priority)
    if prios:
        filtered = []
        for e in evals:
            # Check both 'priority' field and 'tags' list for priority matching
            tags = e.get("tags", [])
            prio_field = e.get("priority", "")
            tag_set = {t.upper() for t in tags}
            tags_match = bool(tags and prios.intersection(tag_set))
            if (prio_field and prio_field.upper() in prios) or tags_match:
                filtered.append(e)
            elif not prio_field and not tags:
                # No priority info at all — include with warning
                filtered.append(e)
        evals = filtered
    if tag:
        evals = [e for e in evals if tag in e.get("tags", [])]
    return evals


# --- Commands ---


def cmd_list(args: typing.Any) -> typing.Any:
    """List available sim test cases."""
    data = load_yaml()
    templates = load_sim_templates()
    evals = filter_evals(
        data.get("evals", []), args.priority, getattr(args, "tag", None)
    )

    print(f"{'Eval Name':45s} {'Has Template':14s} {'Priority':10s}")
    print("-" * 70)
    for ev in evals:
        has = "Yes" if ev["name"] in templates else "No"
        print(f"  {ev['name']:43s} {has:14s} {ev.get('priority', '-'):10s}")

    covered = sum(1 for e in evals if e["name"] in templates)
    print(f"\n{covered}/{len(evals)} evals have sim templates")


def cmd_convert(args: typing.Any) -> typing.Any:
    """Export sim test cases to JSON files."""
    data = load_yaml()

    output_dir = args.output or SIM_TESTS_DIR
    os.makedirs(output_dir, exist_ok=True)

    evals = filter_evals(
        data.get("evals", []), args.priority, getattr(args, "tag", None)
    )

    all_tests = []
    for ev in evals:
        tc = build_test_case(ev)
        if not tc:
            continue
        all_tests.append(tc)
        filepath = os.path.join(output_dir, f"{tc['name']}.json")
        with open(filepath, "w") as f:
            json.dump(tc, f, indent=2)

    combined = os.path.join(output_dir, "_all_tests.json")
    with open(combined, "w") as f:
        json.dump(all_tests, f, indent=2)

    print(f"Wrote {len(all_tests)} test cases to {output_dir}/")


def cmd_run(args: typing.Any) -> typing.Any:
    """Run sim evals against the live agent."""
    data = load_yaml()
    env_ref = clean_env_arg(args)
    app_name = get_app_name(env=env_ref)
    cfg = load_config(env=env_ref)

    templates = load_sim_templates()

    if args.eval:
        # When specific evals are requested, source directly from
        # simulations.yaml
        test_cases = []
        for name in args.eval:
            if name in templates:
                t = templates[name]
                test_cases.append(
                    {
                        "name": name,
                        "steps": t["steps"],
                        "expectations": t.get("expectations", []),
                        "audio_expectations": t.get("audio_expectations", []),
                        "session_parameters": t.get("session_parameters", {}),
                        "metadata": {},
                    }
                )
    else:
        # Otherwise, filter scenario evals that have sim templates
        evals = filter_evals(
            data.get("evals", []), args.priority, getattr(args, "tag", None)
        )
        test_cases = []
        for ev in evals:
            tc = build_test_case(ev)
            if tc:
                test_cases.append(tc)
        # Also include sim-only evals matching the filter
        for name, t in templates.items():
            if any(tc["name"] == name for tc in test_cases):
                continue
            tags = t.get("tags", [])
            if args.priority:
                prios = _parse_priorities(args.priority)
                if tags and not prios.intersection({tg.upper() for tg in tags}):
                    continue
                if not tags:
                    print(
                        f"  WARNING: sim '{name}' has no tags — including "
                        "anyway (add tags for proper filtering)"
                    )
            tag_filter = getattr(args, "tag", None)
            if tag_filter and tag_filter not in tags:
                continue
            test_cases.append(
                {
                    "name": name,
                    "steps": t["steps"],
                    "expectations": t.get("expectations", []),
                    "audio_expectations": t.get("audio_expectations", []),
                    "session_parameters": t.get("session_parameters", {}),
                    "metadata": {},
                }
            )

    if not test_cases:
        print("No matching evals with sim templates found.")
        return

    sim_user_model = (
        getattr(args, "sim_user_model", None)
        or args.model
        or _DEFAULT_SIM_USER_MODEL
    )
    eval_model = (
        getattr(args, "eval_model", None) or args.model or _DEFAULT_EVAL_MODEL
    )
    modality = args.channel or "text"
    runs = args.runs or 1
    parallel = args.parallel or 1

    model_desc = (
        f"sim_user: {sim_user_model}, judge: {eval_model}"
        if sim_user_model != eval_model
        else f"model: {sim_user_model}"
    )
    print(
        f"Running {len(test_cases)} evals x {runs} runs "
        f"({modality}, {model_desc})"
    )
    if parallel > 1:
        print(f"Parallelism: {parallel} concurrent sessions")
    print(f"App: {app_name}\n")

    _batch_start = time.time()
    bg_noise = getattr(args, "background_noise", None)
    bg_snr_raw = getattr(args, "bg_noise_level", None) or getattr(
        args, "bg_noise_snr", None
    )
    bg_snr = None
    if bg_snr_raw is not None:
        bg_snr = parse_noise_snr(bg_snr_raw)
    burst_snr_raw = getattr(args, "burst_noise_level", None) or getattr(
        args, "burst_noise_snr", None
    )
    burst_snr = None
    if burst_snr_raw is not None:
        burst_snr = parse_noise_snr(burst_snr_raw)
    burst_files = None
    if getattr(args, "burst_noise_files", None):
        burst_files = [
            f.strip() for f in args.burst_noise_files.split(",") if f.strip()
        ]

    gemini_location = resolve_gemini_location_from_config(
        getattr(args, "gemini_location", None), cfg
    )
    sim = EnhancedSimRunner(
        app_name=app_name,
        user_agent_extension=USER_AGENT_EXTENSION,
        expectations_only=args.expectations_only,
        deployment_id=args.deployment_id,
        **gemini_location_kwarg(SimulationEvals.__init__, gemini_location),
    )
    all_results = sim.run_simulations(
        test_cases=test_cases,
        runs=runs,
        parallel=parallel,
        sim_user_model=sim_user_model,
        eval_model=eval_model,
        modality=modality,
        verbose=args.verbose,
        use_tool_fakes=args.use_tool_fakes,
        capture_agent_audio=args.capture_agent_audio,
        background_noise_file=bg_noise,
        bg_noise_snr=bg_snr,
        burst_noise_files=burst_files,
        burst_noise_snr=burst_snr,
    )

    # Summary
    print(f"\n{'=' * 60}")
    total = len(all_results)
    passed = sum(1 for r in all_results if r.get("passed"))
    errors = sum(1 for r in all_results if "error" in r)
    pct = 100 * passed / total if total else 0
    print(f"Overall: {passed}/{total} ({pct:.1f}%) | Errors: {errors}\n")

    eval_stats = {}
    for r in all_results:
        n = r["name"]
        if n not in eval_stats:
            eval_stats[n] = {"pass": 0, "total": 0}
        eval_stats[n]["total"] += 1
        if r.get("passed"):
            eval_stats[n]["pass"] += 1

    for name, s in sorted(
        eval_stats.items(), key=lambda x: x[1]["pass"] / max(x[1]["total"], 1)
    ):
        score = f"{s['pass']}/{s['total']}"
        marker = " <<<" if s["pass"] < s["total"] else ""
        print(f"  {score:>5}  {name}{marker}")

    # Capture wall clock time
    wall_clock_s = round(time.time() - _batch_start, 1)
    print(f"\nWall clock: {wall_clock_s}s")

    # Save results + generate report
    os.makedirs(REPORTS_DIR, exist_ok=True)
    ts = datetime.now().strftime("%Y-%m-%d_%H%M")

    report_model_label = (
        f"{sim_user_model} (sim) / {eval_model} (judge)"
        if sim_user_model != eval_model
        else sim_user_model
    )

    # Wrap results with metadata
    output = {
        "wall_clock_s": wall_clock_s,
        "parallel": parallel,
        "modality": modality,
        "model": args.model or sim_user_model,
        "sim_user_model": sim_user_model,
        "eval_model": eval_model,
        "results": all_results,
    }
    json_path = os.path.join(REPORTS_DIR, f"sim_results_{ts}.json")
    with open(json_path, "w") as f:
        json.dump(output, f, indent=2, default=str)

    report_path = getattr(args, "gcs_report_path", None) or os.path.join(
        REPORTS_DIR, f"sim_report_{ts}.html"
    )
    generate_html_report(
        all_results,
        report_path,
        modality,
        report_model_label,
        app_name,
        wall_clock_s=wall_clock_s,
    )
    print(f"\nResults: {json_path}")
    print(f"Report:  {report_path}")


def main() -> typing.Any:
    try:
        import cxas_scrapi  # noqa: F401, PLC0415
    except ImportError:
        print(
            "Error: cxas-scrapi not installed. Activate venv "
            "(source .venv/bin/activate) and install cxas-scrapi first."
        )
        sys.exit(1)

    parser = argparse.ArgumentParser(
        description="LLM-User Simulation eval runner (SCRAPI)"
    )
    add_env_arg(parser)
    sub = parser.add_subparsers(dest="command")

    p_list = sub.add_parser("list", help="List available sim test cases")
    add_env_arg(p_list, suppress_default=True)
    p_list.add_argument("--priority", default=None)
    p_list.add_argument(
        "--tag", default=None, help="Filter by tag (e.g. outage, escalation)"
    )

    p_convert = sub.add_parser("convert", help="Export sim test cases to JSON")
    add_env_arg(p_convert, suppress_default=True)
    p_convert.add_argument("--priority", default=None)
    p_convert.add_argument("--tag", default=None, help="Filter by tag")
    p_convert.add_argument("--output", default=None)

    p_run = sub.add_parser("run", help="Run sim evals against live agent")
    add_env_arg(p_run, suppress_default=True)
    p_run.add_argument("--priority", default=None)
    p_run.add_argument(
        "--tag", default=None, help="Filter by tag (e.g. outage, escalation)"
    )
    p_run.add_argument(
        "--eval",
        action="append",
        default=None,
        help="Eval name (can specify multiple)",
    )
    p_run.add_argument("--channel", default="text", choices=["text", "audio"])
    p_run.add_argument(
        "--model",
        default=None,
        help="Default Gemini model for simulated user and evaluation judge",
    )
    p_run.add_argument(
        "--sim-user-model",
        default=None,
        help=(
            "Gemini model name to use for the simulated user "
            "(overrides --model; defaults to gemini-3.5-flash-lite)"
        ),
    )
    p_run.add_argument(
        "--eval-model",
        default=None,
        help=(
            "Gemini model name to use for evaluating expectations "
            "(overrides --model; defaults to gemini-3-flash-preview)"
        ),
    )
    p_run.add_argument("--runs", type=int, default=1)
    p_run.add_argument(
        "--parallel",
        type=int,
        default=1,
        help="Number of concurrent sessions (default: 1)",
    )
    p_run.add_argument("--verbose", action="store_true")
    p_run.add_argument(
        "--use-tool-fakes",
        action="store_true",
        default=False,
        help="Use fake tools if available",
    )
    p_run.add_argument(
        "--expectations-only",
        action="store_true",
        default=False,
        help=(
            "Evaluate test results using only expectations "
            "(ignore goal success_criteria)"
        ),
    )
    p_run.add_argument(
        "--capture-agent-audio",
        action="store_true",
        default=False,
        help="Capture real-time agent output audio as WAV files",
    )
    p_run.add_argument(
        "--gcs-report-path",
        type=str,
        default=None,
        help="GCS URI to upload report to (e.g. gs://bucket/report.html)",
    )
    p_run.add_argument(
        "--deployment-id",
        type=str,
        default=None,
        help="Target a specific deployment ID",
    )
    p_run.add_argument(
        "--background-noise",
        type=str,
        default=None,
        help="Optional: Continuous background noise preset or audio file path.",
    )
    p_run.add_argument(
        "--bg-noise-snr",
        type=str,
        default=None,
        help=(
            "Optional: SNR in dB or level ('LOW', 'MEDIUM', 'HIGH') for "
            "background noise (default: 15.0 dB / MEDIUM)."
        ),
    )
    p_run.add_argument(
        "--bg-noise-level",
        type=str,
        default=None,
        choices=["LOW", "MEDIUM", "HIGH", "low", "medium", "high"],
        help=(
            "Optional: Alias for --bg-noise-snr level "
            "('LOW', 'MEDIUM', 'HIGH')."
        ),
    )
    p_run.add_argument(
        "--burst-noise-files",
        type=str,
        default=None,
        help="Optional: Comma-separated list of burst noise audio file paths.",
    )
    p_run.add_argument(
        "--burst-noise-snr",
        type=str,
        default=None,
        help=(
            "Optional: SNR in dB or level ('LOW', 'MEDIUM', 'HIGH') for "
            "burst noise (default: 5.0 dB / HIGH)."
        ),
    )
    p_run.add_argument(
        "--burst-noise-level",
        type=str,
        default=None,
        choices=["LOW", "MEDIUM", "HIGH", "low", "medium", "high"],
        help=(
            "Optional: Alias for --burst-noise-snr level "
            "('LOW', 'MEDIUM', 'HIGH')."
        ),
    )
    p_run.add_argument(
        "--gemini-location",
        type=str,
        default=None,
        help=(
            "Google Cloud location for simulated user, judge, and TTS Gemini "
            "models (defaults to GOOGLE_CLOUD_LOCATION, gecx-config.json "
            "gemini_location, or 'global')."
        ),
    )

    args = parser.parse_args()
    commands = {"list": cmd_list, "convert": cmd_convert, "run": cmd_run}
    if args.command in commands:
        commands[args.command](args)
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
