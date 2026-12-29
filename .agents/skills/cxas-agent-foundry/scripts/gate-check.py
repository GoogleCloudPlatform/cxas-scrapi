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

"""Run the 6 build-verification gates against a deployed GECX app.

The gates encode the checks documented in references/build-verification.md.
Replaces the per-gate Python snippets the model used to re-derive on every build.

Usage:
  python scripts/gate-check.py
  python scripts/gate-check.py --skip-push       # Skip the lint+push round-trip in Gate 1
  python scripts/gate-check.py --multi-turn prompts.json  # Run Gate 6 with the given prompts
  python scripts/gate-check.py --json            # Print JSON result to stdout instead of pretty text
"""
import typing

import argparse
import datetime
import json
import os
from pathlib import Path
import subprocess
import sys
import uuid

from config import (
    add_env_arg,
    clean_env_arg,
    format_app_name,
    get_project_path,
    load_config,
)

USER_AGENT_EXTENSION = "skill/cxas-agent-foundry/gate-check"


# ---------- Gate runner helpers ----------


class GateResult:
    def __init__(self, gate: typing.Any, name: typing.Any) -> None:
        self.gate = gate
        self.name = name
        self.passed = None
        self.skipped = False
        self.findings = []
        self.warnings = []
        self.error = None

    def to_dict(self) -> typing.Any:
        status = (
            "skipped" if self.skipped else ("pass" if self.passed else "fail")
        )
        return {
            "gate": self.gate,
            "name": self.name,
            "status": status,
            "findings": self.findings,
            "warnings": self.warnings,
            "error": self.error,
        }


def _print_gate_header(gate: typing.Any, name: typing.Any) -> typing.Any:
    print(f"\n{'=' * 60}")
    print(f"  Gate {gate}: {name}")
    print(f"{'=' * 60}")


def _print_gate_footer(result: GateResult) -> typing.Any:
    if result.skipped:
        print("  → SKIPPED")
        return
    status = "PASS" if result.passed else "FAIL"
    print(f"  → {status}")
    for w in result.warnings:
        print(f"    WARN: {w}")
    if result.error:
        print(f"    ERROR: {result.error}")


# ---------- Gates ----------


def gate1_pull_lint_push(
    config: typing.Any,
    app_name: typing.Any,
    skip_push: typing.Any = False,
    *,
    allow_protected: bool = False,
    env_ref: typing.Optional[str] = None,
    resolved_env: typing.Any = None,
) -> GateResult:
    """Pull platform state, lint, optionally push, re-pull, re-lint."""
    r = GateResult(1, "Pull, Lint and Push")
    _print_gate_header(r.gate, r.name)

    project_dir = os.path.abspath(config["_project_dir"])
    effective_env_ref = env_ref or config.get("_env_ref")
    if effective_env_ref and resolved_env is None:
        from cxas_scrapi.utils.envs import (
            EnvError,
            guard_protected_mutation,
            load_env,
        )

        try:
            resolved_env = load_env(effective_env_ref, start_dir=project_dir)
            if resolved_env is not None:
                if not skip_push:
                    guard_protected_mutation(
                        resolved_env,
                        command="gate-check",
                        allow_protected=allow_protected,
                    )
                else:
                    print(resolved_env.format_banner())
        except EnvError as e:
            print(f"Error: {e}", file=sys.stderr)
            sys.exit(1)

    child_env_ref = effective_env_ref
    if (
        effective_env_ref
        and resolved_env is not None
        and (
            effective_env_ref.endswith((".yaml", ".yml", ".json"))
            or "/" in effective_env_ref
            or "\\" in effective_env_ref
            or effective_env_ref.startswith((".", "~"))
        )
    ):
        child_env_ref = str(resolved_env.source_path)

    has_configured_app_dir = bool(
        (resolved_env is not None and resolved_env.app_dir is not None)
        or config.get("app_dir")
    )
    raw_app_dir = (
        str(resolved_env.app_dir)
        if resolved_env is not None and resolved_env.app_dir is not None
        else config.get("app_dir", "cxas_app/")
    )
    app_dir = os.path.abspath(os.path.join(project_dir, raw_app_dir))
    parts = str(app_name).split("/")
    project_id = config.get("gcp_project_id") or (
        parts[1] if len(parts) >= 6 and parts[0] == "projects" else ""
    )
    location = config.get("location") or (
        parts[3] if len(parts) >= 6 and parts[2] == "locations" else ""
    )

    env = {
        k: v
        for k, v in os.environ.items()
        if k != "CXAS_ENV"
    }
    if project_id:
        env["GOOGLE_CLOUD_PROJECT"] = project_id

    # Resolve cxas binary
    cxas_bin = os.path.join(os.path.dirname(sys.executable), "cxas")
    if not os.path.isfile(cxas_bin) or not os.access(cxas_bin, os.X_OK):
        cxas_bin = "cxas"  # Fallback to PATH

    def _run(cmd: typing.Any, label: typing.Any) -> typing.Any:
        print(f"  $ {' '.join(cmd)}")
        try:
            result = subprocess.run(
                cmd, env=env, cwd=project_dir, capture_output=True, text=True
            )
            if result.returncode != 0:
                r.findings.append(
                    {
                        "step": label,
                        "stdout": result.stdout[-2000:],
                        "stderr": result.stderr[-2000:],
                    }
                )
                return False
            return True
        except FileNotFoundError:
            r.findings.append(
                {
                    "step": label,
                    "stdout": "",
                    "stderr": (
                        f"Error: '{cmd[0]}' command not found. "
                        "Ensure it is in your PATH or virtualenv."
                    ),
                }
            )
            return False

    # 1. Pull
    pull_cmd = [
        cxas_bin,
        "pull",
        app_name,
        "--project-id",
        project_id,
        "--location",
        location,
        "--target-dir",
        app_dir,
    ]
    if child_env_ref:
        pull_cmd = [cxas_bin, "pull", "--env", child_env_ref]
        if not has_configured_app_dir:
            resolved_app_dir = Path(app_dir).resolve()
            pull_cmd.extend(
                [
                    "--target-dir",
                    str(resolved_app_dir.parent),
                    "--app-dir-name",
                    resolved_app_dir.name,
                ]
            )
    if not _run(pull_cmd, "pull"):
        r.passed = False
        r.error = "Initial pull failed"
        _print_gate_footer(r)
        return r

    # 2. Lint
    lint_cmd = [cxas_bin, "lint", "--app-dir", app_dir]
    if (
        resolved_env is not None
        and resolved_env.env_file is not None
        and resolved_env.env_file.is_file()
    ):
        lint_cmd.extend(["--env-file", str(resolved_env.env_file)])
    lint_clean = _run(lint_cmd, "lint")

    if not lint_clean:
        r.warnings.append(
            "Initial lint found violations — fix locally then push"
        )

    # 3. Push (only if lint clean and not skipped)
    if lint_clean and not skip_push:
        push_cmd = [
            cxas_bin,
            "push",
            "--app-dir",
            app_dir,
            "--to",
            app_name,
            "--project-id",
            project_id,
            "--location",
            location,
        ]
        if child_env_ref:
            push_cmd = [cxas_bin, "push", "--env", child_env_ref]
            if not has_configured_app_dir:
                push_cmd.extend(["--app-dir", app_dir])
            if allow_protected:
                push_cmd.append("--allow-protected")
        if not _run(push_cmd, "push"):
            r.passed = False
            r.error = "Push failed"
            _print_gate_footer(r)
            return r

        # 4. Re-pull
        if not _run(pull_cmd, "re-pull"):
            r.passed = False
            r.error = "Re-pull failed"
            _print_gate_footer(r)
            return r

        # 5. Re-lint
        if not _run(lint_cmd, "re-lint"):
            r.passed = False
            r.error = (
                "Re-lint after push failed — drift between local and platform"
            )
            _print_gate_footer(r)
            return r

    r.passed = lint_clean
    if not lint_clean:
        r.error = "Lint not clean — run cxas lint and fix violations before continuing"
    _print_gate_footer(r)
    return r


def gate2_agent_hierarchy(app_name: typing.Any) -> GateResult:
    """Verify root agent and all sub-agents exist."""
    r = GateResult(2, "Agent hierarchy")
    _print_gate_header(r.gate, r.name)

    from cxas_scrapi.core.agents import Agents
    from cxas_scrapi.core.apps import Apps

    parts = app_name.split("/")
    project_id, location = parts[1], parts[3]

    try:
        apps = Apps(
            project_id=project_id,
            location=location,
            user_agent_extension=USER_AGENT_EXTENSION,
        )
        app = apps.get_app(app_name)
        agents_client = Agents(
            app_name=app_name, user_agent_extension=USER_AGENT_EXTENSION
        )
        agents_map = agents_client.get_agents_map(reverse=True)
        agents_by_resource = agents_client.get_agents_map(reverse=False)
    except Exception as e:
        r.passed = False
        r.error = f"Failed to fetch agents: {e}"
        _print_gate_footer(r)
        return r

    root_agent_display_name = agents_by_resource.get(app.root_agent) if app.root_agent else None
    print(f"  Root agent: {root_agent_display_name}")
    print(f"  Agents found: {len(agents_map)}")

    for name in agents_map:
        is_root = (name == root_agent_display_name)
        marker = " (ROOT)" if is_root else ""
        print(f"    - {name}{marker}")

    r.findings.append({
        "root_agent": root_agent_display_name,
        "agents": list(agents_map.keys()),
    })

    if not app.root_agent:
        r.passed = False
        r.error = "App has no root_agent set"
    elif root_agent_display_name not in agents_map:
        r.passed = False
        r.error = f"Root agent {app.root_agent} listed on app but not in agents list"
    else:
        r.passed = True

    _print_gate_footer(r)
    return r


def gate3_tool_associations(app_name: typing.Any) -> GateResult:
    """Verify tool associations; warn if root agent missing end_session."""
    r = GateResult(3, "Tool associations")
    _print_gate_header(r.gate, r.name)

    from cxas_scrapi.core.agents import Agents
    from cxas_scrapi.core.apps import Apps
    from cxas_scrapi.core.tools import Tools

    parts = app_name.split("/")
    project_id, location = parts[1], parts[3]

    try:
        apps = Apps(
            project_id=project_id,
            location=location,
            user_agent_extension=USER_AGENT_EXTENSION,
        )
        app = apps.get_app(app_name)
        agents_client = Agents(
            app_name=app_name, user_agent_extension=USER_AGENT_EXTENSION
        )
        agents_map = agents_client.get_agents_map(reverse=True)
        tools_client = Tools(
            app_name=app_name, user_agent_extension=USER_AGENT_EXTENSION
        )
        tools_map = {t.display_name: t.name for t in tools_client.list_tools()}
    except Exception as e:
        r.passed = False
        r.error = f"Failed to fetch tools/agents: {e}"
        _print_gate_footer(r)
        return r

    print(f"  Platform tools ({len(tools_map)}):")
    for name in tools_map:
        print(f"    - {name}")

    print(f"\n  Agent tool associations:")
    per_agent = {}
    end_session_warnings = []
    for agent_name, resource in agents_map.items():
        agent = agents_client.get_agent(resource)
        tool_ids = [t.split("/")[-1] for t in (agent.tools or [])]
        toolsets = [
            {
                "toolset": ts.toolset.split("/")[-1],
                "tool_ids": list(ts.tool_ids) if ts.tool_ids else [],
            }
            for ts in getattr(agent, "toolsets", [])
        ]
        per_agent[agent_name] = {"tools": tool_ids, "toolsets": toolsets}

        is_root = (resource == app.root_agent) or (
            agent_name
            == (app.root_agent.split("/")[-1] if app.root_agent else None)
        )
        has_end = any("end_session" in t for t in (agent.tools or []))
        flag = ""
        if is_root and not has_end:
            flag = "  WARNING: ROOT MISSING end_session"
            end_session_warnings.append(agent_name)
        if not has_end and not is_root:
            # Sub-agents should also have end_session per build-verification.md
            r.warnings.append(
                f"Sub-agent '{agent_name}' missing end_session in tools array"
            )

        tools_formatted = ", ".join(tool_ids) if tool_ids else "none"
        ts_formatted = []
        for ts in toolsets:
            name = ts["toolset"]
            if ts["tool_ids"]:
                ts_formatted_ids = ", ".join(ts["tool_ids"])
                ts_formatted.append(f"{name} ({ts_formatted_ids})")
            else:
                ts_formatted.append(f"{name} (none)")
        ts_str = ", ".join(ts_formatted) if ts_formatted else "none"

        print(
            f"    {agent_name}: tools=[{tools_formatted}] toolsets=[{ts_str}]{flag}"
        )

    r.findings.append(
        {
            "platform_tools": list(tools_map.keys()),
            "per_agent_tools": per_agent,
        }
    )

    if end_session_warnings:
        r.passed = False
        r.error = f"Root agent(s) missing end_session: {end_session_warnings}"
    else:
        r.passed = True

    _print_gate_footer(r)
    return r


def gate4_callback_inventory(app_name: typing.Any) -> GateResult:
    """Inventory callbacks per agent, plus check that local callback tests are discoverable."""
    r = GateResult(4, "Callback inventory + test discovery")
    _print_gate_header(r.gate, r.name)

    from cxas_scrapi.core.agents import Agents
    from cxas_scrapi.core.callbacks import Callbacks

    try:
        agents_client = Agents(
            app_name=app_name, user_agent_extension=USER_AGENT_EXTENSION
        )
        agents_map = agents_client.get_agents_map(reverse=True)
        cb_client = Callbacks(
            app_name=app_name, user_agent_extension=USER_AGENT_EXTENSION
        )
    except Exception as e:
        r.passed = False
        r.error = f"Failed to fetch callbacks: {e}"
        _print_gate_footer(r)
        return r

    inventory = {}
    total_callbacks = 0
    for agent_name, resource in agents_map.items():
        try:
            cbs = cb_client.list_callbacks(resource)
        except Exception as e:
            r.warnings.append(f"Failed to list callbacks for {agent_name}: {e}")
            continue
        agent_inv = {}
        for cb_type, cb_list in cbs.items():
            if cb_list:
                agent_inv[cb_type] = len(cb_list)
                total_callbacks += len(cb_list)
                print(f"  {agent_name}/{cb_type}: {len(cb_list)}")
        inventory[agent_name] = agent_inv

    r.findings.append(
        {"callbacks_per_agent": inventory, "total": total_callbacks}
    )

    # Check whether local callback tests are wired up correctly. The runner globs
    # evals/callback_tests/agents/<agent>/*_callbacks/<base>/test.py and SILENTLY
    # skips any test whose python_code.py isn't in the same dir. If the platform
    # has callbacks AND the user has authored tests under tests/, we expect at
    # least one discoverable test — otherwise the symlink/copy step (run via
    # scripts/sync-callbacks.py) was missed and the tests are dead.
    cb_tests_dir = get_project_path("evals", "callback_tests")
    tests_root = os.path.join(cb_tests_dir, "tests")
    agents_root = os.path.join(cb_tests_dir, "agents")

    authored_count = 0
    if os.path.isdir(tests_root):
        for dirpath, _dirs, files in os.walk(tests_root):
            if "test.py" in files:
                authored_count += 1

    discoverable_count = 0
    if os.path.isdir(agents_root):
        try:
            from cxas_scrapi.evals.callback_evals import CallbackEvals

            cb_runner = CallbackEvals()
            # Pass empty pytest args so we just enumerate, but the runner does
            # execute tests. To avoid a slow test-run inside gate-check, just
            # glob the symlinks ourselves using the same pattern SCRAPI uses.
            import glob as _glob

            pattern = os.path.join(
                agents_root, "*", "*_callbacks", "*", "test.py"
            )
            for tp in _glob.glob(pattern):
                td = os.path.dirname(tp)
                if os.path.isfile(os.path.join(td, "python_code.py")):
                    discoverable_count += 1
        except ImportError:
            r.warnings.append(
                "cxas_scrapi.evals.callback_evals not importable — skipping discoverability check"
            )

    r.findings.append(
        {
            "tests_authored": authored_count,
            "tests_discoverable_by_runner": discoverable_count,
        }
    )
    print(
        f"  Local callback tests: {authored_count} authored, {discoverable_count} discoverable"
    )

    if total_callbacks > 0 and authored_count > 0 and discoverable_count == 0:
        r.passed = False
        r.error = (
            f"{authored_count} test.py files exist under {tests_root} but NONE are discoverable by "
            f"test_all_callbacks_in_app_dir — the agents/.../python_code.py copies and test.py symlinks "
            f"are missing. Run: python scripts/sync-callbacks.py "
            f"(post-push) or python scripts/sync-callbacks.py --from-local <app_dir> (pre-push)."
        )
    elif authored_count > discoverable_count:
        r.warnings.append(
            f"{authored_count - discoverable_count} authored test(s) are not discoverable — "
            f"likely missing python_code.py or symlink under agents/. Re-run sync-callbacks.py."
        )
        r.passed = True
    else:
        r.passed = True
    _print_gate_footer(r)
    return r


def gate5_single_turn_smoke(app_name: typing.Any) -> GateResult:
    """Send 'Hello' and verify the agent responds without crashing."""
    r = GateResult(5, "Single-turn smoke test")
    _print_gate_header(r.gate, r.name)

    from cxas_scrapi.core.sessions import Sessions

    try:
        sessions = Sessions(
            app_name=app_name, user_agent_extension=USER_AGENT_EXTENSION
        )
        session_id = f"gate5-{uuid.uuid4().hex[:8]}"
        print(f"  session_id={session_id}, text='Hello'")
        result = sessions.run(session_id=session_id, text="Hello")
        sessions.parse_result(result)
    except Exception as e:
        r.passed = False
        r.error = f"Smoke test failed: {e}"
        _print_gate_footer(r)
        return r

    r.passed = True
    r.findings.append({"session_id": session_id, "status": "responded"})
    _print_gate_footer(r)
    return r


def gate6_multi_turn_smoke(app_name: typing.Any, prompts_file: typing.Any) -> GateResult:
    """Run a sequence of prompts in one session and check natural pacing."""
    r = GateResult(6, "Multi-turn smoke test")
    _print_gate_header(r.gate, r.name)

    if not prompts_file:
        r.skipped = True
        print("  Skipped — pass --multi-turn <prompts.json> to enable.")
        print("  Expected file format:")
        print(
            '    [{"text": "I need help with my account"}, {"text": "July 12, 1948"}, ...]'
        )
        _print_gate_footer(r)
        return r

    if not os.path.exists(prompts_file):
        r.passed = False
        r.error = f"Prompts file not found: {prompts_file}"
        _print_gate_footer(r)
        return r

    with open(prompts_file) as f:
        prompts = json.load(f)

    from cxas_scrapi.core.sessions import Sessions

    sessions = Sessions(
        app_name=app_name, user_agent_extension=USER_AGENT_EXTENSION
    )
    session_id = f"gate6-{uuid.uuid4().hex[:8]}"
    turns = []

    try:
        for i, prompt in enumerate(prompts):
            text = prompt["text"] if isinstance(prompt, dict) else prompt
            print(f"  Turn {i + 1}: '{text}'")
            result = sessions.run(session_id=session_id, text=text)
            sessions.parse_result(result)
            turns.append({"turn": i + 1, "text": text, "status": "responded"})
    except Exception as e:
        r.passed = False
        r.error = f"Multi-turn smoke test failed at turn {len(turns) + 1}: {e}"
        r.findings.append({"session_id": session_id, "completed_turns": turns})
        _print_gate_footer(r)
        return r

    r.passed = True
    r.findings.append({"session_id": session_id, "turns": turns})
    print("  Note: pacing must be verified by reading the printed responses —")
    print(
        "  agent should ask for ONE thing at a time, not dump all questions at once."
    )
    _print_gate_footer(r)
    return r


def _load_eval_metrics(eval_summary_path: str | None, config: dict) -> dict:
    """Load golden/sim pass rates and hallucination failure counts from a JSON
    summary file or latest eval-reports artifacts.
    """
    metrics: dict[str, typing.Any] = {
        "golden_pass_rate": None,
        "sim_pass_rate": None,
        "hallucination_failures": 0,
        "sources": [],
    }
    if eval_summary_path and os.path.isfile(eval_summary_path):
        with open(eval_summary_path, encoding="utf-8") as f:
            data = json.load(f)
        metrics["sources"].append(eval_summary_path)
        if "golden_pass_rate" in data:
            metrics["golden_pass_rate"] = float(data["golden_pass_rate"])
        if "sim_pass_rate" in data:
            metrics["sim_pass_rate"] = float(data["sim_pass_rate"])
        if "hallucination_failures" in data:
            metrics["hallucination_failures"] = int(data["hallucination_failures"])
        # Also support triage / combined summary structures
        goldens = data.get("goldens")
        if isinstance(goldens, dict) and metrics["golden_pass_rate"] is None:
            if "pass_rate" in goldens:
                rate = float(goldens["pass_rate"])
                metrics["golden_pass_rate"] = rate / 100.0 if rate > 1.0 else rate
            elif goldens.get("total"):
                metrics["golden_pass_rate"] = float(goldens.get("passed", 0)) / float(goldens["total"])
        sims = data.get("simulations") or data.get("sims")
        if isinstance(sims, dict) and metrics["sim_pass_rate"] is None:
            if "pass_rate" in sims:
                rate = float(sims["pass_rate"])
                metrics["sim_pass_rate"] = rate / 100.0 if rate > 1.0 else rate
            elif sims.get("total"):
                metrics["sim_pass_rate"] = float(sims.get("passed", 0)) / float(sims["total"])
        cats = data.get("categories") or data.get("failure_categories") or {}
        if isinstance(cats, dict) and "HALLUCINATION" in cats and not metrics["hallucination_failures"]:
            val = cats["HALLUCINATION"]
            metrics["hallucination_failures"] = len(val) if isinstance(val, list) else int(val)
        return metrics

    # Auto-discover latest sim_results*.json in <project>/eval-reports
    reports_dir = os.path.join(config.get("_project_dir", "."), "eval-reports")
    if os.path.isdir(reports_dir):
        sim_files = sorted(
            f for f in os.listdir(reports_dir)
            if f.startswith("sim_results") and f.endswith(".json")
        )
        if sim_files:
            latest = os.path.join(reports_dir, sim_files[-1])
            with open(latest, encoding="utf-8") as f:
                raw = json.load(f)
            results = raw.get("results", raw) if isinstance(raw, dict) else raw
            if isinstance(results, list) and results:
                passed = sum(1 for item in results if isinstance(item, dict) and item.get("passed"))
                metrics["sim_pass_rate"] = passed / len(results)
                metrics["sources"].append(latest)
    return metrics


def gate7_eval_readiness(
    config: dict,
    app_name: str,
    enabled: bool = False,
    eval_summary_path: str | None = None,
    min_golden_pass_rate: float | None = None,
    min_sim_pass_rate: float | None = None,
    max_hallucination_failures: int | None = None,
    require_hallucination_enabled: bool = False,
    min_tool_invocation_threshold: float | None = None,
) -> GateResult:
    """Gate 7: Production-readiness evaluation & threshold compliance gate."""
    r = GateResult(7, "Production-Readiness Evaluation Gate")
    _print_gate_header(r.gate, r.name)

    gate_cfg = config.get("prod_readiness_gate") or {}
    if not enabled and not eval_summary_path and not gate_cfg:
        r.skipped = True
        print("  Skipped (pass --eval-gate or configure prod_readiness_gate in gecx-config.json)")
        _print_gate_footer(r)
        return r

    eff_min_golden = (
        min_golden_pass_rate
        if min_golden_pass_rate is not None
        else float(gate_cfg.get("min_golden_pass_rate", 0.90))
    )
    eff_min_sim = (
        min_sim_pass_rate
        if min_sim_pass_rate is not None
        else float(gate_cfg.get("min_sim_pass_rate", 0.85))
    )
    eff_max_hall = (
        max_hallucination_failures
        if max_hallucination_failures is not None
        else int(gate_cfg.get("max_hallucination_failures", 0))
    )
    eff_req_hall = bool(
        require_hallucination_enabled
        or gate_cfg.get("require_hallucination_enabled", False)
    )
    eff_min_tool = (
        min_tool_invocation_threshold
        if min_tool_invocation_threshold is not None
        else gate_cfg.get("min_tool_invocation_threshold")
    )

    failures: list[dict[str, typing.Any]] = []
    metrics = _load_eval_metrics(eval_summary_path, config)

    if metrics["golden_pass_rate"] is None and metrics["sim_pass_rate"] is None:
        failures.append(
            {
                "check": "eval_results_present",
                "message": "No golden or simulation evaluation results found. Run evals or pass --eval-summary.",
            }
        )
    else:
        if metrics["golden_pass_rate"] is not None:
            print(
                f"  Golden pass rate: {metrics['golden_pass_rate']:.1%} "
                f"(min: {eff_min_golden:.1%})"
            )
            if metrics["golden_pass_rate"] < eff_min_golden:
                failures.append(
                    {
                        "check": "min_golden_pass_rate",
                        "actual": metrics["golden_pass_rate"],
                        "threshold": eff_min_golden,
                    }
                )
        if metrics["sim_pass_rate"] is not None:
            print(
                f"  Sim pass rate:    {metrics['sim_pass_rate']:.1%} "
                f"(min: {eff_min_sim:.1%})"
            )
            if metrics["sim_pass_rate"] < eff_min_sim:
                failures.append(
                    {
                        "check": "min_sim_pass_rate",
                        "actual": metrics["sim_pass_rate"],
                        "threshold": eff_min_sim,
                    }
                )
        hall_fails = metrics["hallucination_failures"]
        print(
            f"  Hallucination failures: {hall_fails} (max: {eff_max_hall})"
        )
        if hall_fails > eff_max_hall:
            failures.append(
                {
                    "check": "max_hallucination_failures",
                    "actual": hall_fails,
                    "threshold": eff_max_hall,
                }
            )

    if eff_req_hall or eff_min_tool is not None:
        try:
            from cxas_scrapi.core.apps import Apps

            parts = app_name.split("/")
            app = Apps(
                project_id=parts[1],
                location=parts[3],
                user_agent_extension=USER_AGENT_EXTENSION,
            ).get_app(app_name=app_name)
            t = app.evaluation_metrics_thresholds
            if eff_req_hall:
                if int(t.golden_hallucination_metric_behavior) != 2:
                    failures.append(
                        {
                            "check": "golden_hallucination_enabled",
                            "actual": int(t.golden_hallucination_metric_behavior),
                            "expected": 2,
                        }
                    )
                if int(t.scenario_hallucination_metric_behavior) != 2:
                    failures.append(
                        {
                            "check": "scenario_hallucination_enabled",
                            "actual": int(t.scenario_hallucination_metric_behavior),
                            "expected": 2,
                        }
                    )
            if eff_min_tool is not None:
                actual_tool = float(
                    t.golden_evaluation_metrics_thresholds.turn_level_metrics_thresholds.overall_tool_invocation_correctness_threshold
                    or 0.0
                )
                if actual_tool < float(eff_min_tool):
                    failures.append(
                        {
                            "check": "min_tool_invocation_threshold",
                            "actual": actual_tool,
                            "threshold": float(eff_min_tool),
                        }
                    )
        except Exception as e:
            failures.append(
                {
                    "check": "app_thresholds_fetch",
                    "message": str(e),
                }
            )

    r.findings = failures
    r.passed = len(failures) == 0
    if failures:
        r.error = f"{len(failures)} production-readiness check(s) failed"
    _print_gate_footer(r)
    return r


# ---------- Main ----------


def main() -> typing.Any:
    parser = argparse.ArgumentParser(
        description="Run the 6 build-verification gates (plus optional Gate 7 production-readiness eval gate) against a deployed GECX app."
    )
    parser.add_argument(
        "--skip-push",
        action="store_true",
        help="Skip the lint+push round-trip in Gate 1 (use when you only want to verify, not modify the platform)",
    )
    parser.add_argument(
        "--multi-turn",
        default=None,
        help="Path to a JSON file of prompts to run for Gate 6 (otherwise Gate 6 is skipped)",
    )
    parser.add_argument(
        "--eval-gate",
        action="store_true",
        default=False,
        help="Enable Gate 7 (Production-Readiness Evaluation Gate) enforcing pass-rate, hallucination, and tool-threshold minimums.",
    )
    parser.add_argument(
        "--eval-summary",
        default=None,
        help="Path to a JSON evaluation summary file for Gate 7 (implies --eval-gate).",
    )
    parser.add_argument(
        "--min-golden-pass-rate",
        type=float,
        default=None,
        help="Minimum golden pass rate (0.0-1.0) for Gate 7 (default: 0.90 or gecx-config.json).",
    )
    parser.add_argument(
        "--min-sim-pass-rate",
        type=float,
        default=None,
        help="Minimum simulation/milestone pass rate (0.0-1.0) for Gate 7 (default: 0.85 or gecx-config.json).",
    )
    parser.add_argument(
        "--max-hallucination-failures",
        type=int,
        default=None,
        help="Maximum allowed hallucination failures for Gate 7 (default: 0).",
    )
    parser.add_argument(
        "--require-hallucination-enabled",
        action="store_true",
        default=False,
        help="Require both golden and scenario hallucination metrics to be ENABLED on the app.",
    )
    parser.add_argument(
        "--min-tool-invocation-threshold",
        type=float,
        default=None,
        help="Minimum app-level overall_tool_invocation_correctness_threshold (0.0-1.0) for Gate 7.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print JSON result to stdout instead of pretty text",
    )
    parser.add_argument(
        "--save",
        default=None,
        help="Save JSON result to a specific path (default: <project>/eval-reports/gate-check-<timestamp>.json)",
    )
    add_env_arg(parser)
    parser.add_argument(
        "--allow-protected",
        action="store_true",
        default=False,
        help="Allow mutating an env marked protected: true (or set CXAS_ALLOW_PROTECTED=1)",
    )
    args = parser.parse_args()

    try:
        import cxas_scrapi  # noqa: F401
    except ImportError:
        print(
            "Error: cxas-scrapi is not installed. Activate venv (source .venv/bin/activate) and install cxas-scrapi first."
        )
        sys.exit(1)

    cli_env = clean_env_arg(args)
    config = load_config(env=cli_env)
    app_name = format_app_name(config)

    env_ref = cli_env or config.get("_env_ref")
    resolved_env = None
    if env_ref:
        from cxas_scrapi.utils.envs import (
            EnvError,
            guard_protected_mutation,
            load_env,
        )

        try:
            resolved_env = load_env(env_ref, start_dir=config["_project_dir"])
            if resolved_env is not None:
                if not args.skip_push:
                    guard_protected_mutation(
                        resolved_env,
                        command="gate-check",
                        allow_protected=args.allow_protected,
                    )
                else:
                    print(resolved_env.format_banner())
        except EnvError as e:
            print(f"Error: {e}", file=sys.stderr)
            sys.exit(1)

    print(f"\nGate-check for: {app_name}")

    results = [
        gate1_pull_lint_push(
            config,
            app_name,
            skip_push=args.skip_push,
            allow_protected=args.allow_protected,
            env_ref=env_ref,
            resolved_env=resolved_env,
        ),
        gate2_agent_hierarchy(app_name),
        gate3_tool_associations(app_name),
        gate4_callback_inventory(app_name),
        gate5_single_turn_smoke(app_name),
        gate6_multi_turn_smoke(app_name, args.multi_turn),
        gate7_eval_readiness(
            config,
            app_name,
            enabled=args.eval_gate,
            eval_summary_path=args.eval_summary,
            min_golden_pass_rate=args.min_golden_pass_rate,
            min_sim_pass_rate=args.min_sim_pass_rate,
            max_hallucination_failures=args.max_hallucination_failures,
            require_hallucination_enabled=args.require_hallucination_enabled,
            min_tool_invocation_threshold=args.min_tool_invocation_threshold,
        ),
    ]

    summary = {
        "app_name": app_name,
        "timestamp": datetime.datetime.utcnow().isoformat() + "Z",
        "gates": [r.to_dict() for r in results],
        "overall": {
            "passed": sum(1 for r in results if r.passed and not r.skipped),
            "failed": sum(1 for r in results if r.passed is False),
            "skipped": sum(1 for r in results if r.skipped),
            "all_pass": all((r.passed or r.skipped) for r in results),
        },
    }

    # Output JSON
    if args.save:
        out_path = args.save
    else:
        reports_dir = get_project_path("eval-reports")
        os.makedirs(reports_dir, exist_ok=True)
        ts = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        out_path = os.path.join(reports_dir, f"gate-check-{ts}.json")

    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    with open(out_path, "w") as f:
        json.dump(summary, f, indent=2, default=str)

    if args.json:
        print(json.dumps(summary, indent=2, default=str))
    else:
        print(f"\n{'=' * 60}")
        print(
            f"  Summary: {summary['overall']['passed']} passed, "
            f"{summary['overall']['failed']} failed, "
            f"{summary['overall']['skipped']} skipped"
        )
        print(
            f"  Result: {'ALL PASS' if summary['overall']['all_pass'] else 'FAILURES — see above'}"
        )
        print(f"  JSON saved to: {out_path}")
        print(f"{'=' * 60}\n")

    sys.exit(0 if summary["overall"]["all_pass"] else 1)


if __name__ == "__main__":
    main()
