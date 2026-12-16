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

"""CLI script for running CXAS SCRAPI evaluations."""

from __future__ import annotations

import argparse
import contextlib
import datetime
import json
import logging
import os
import re
import subprocess
import sys
import time
import uuid
from typing import TYPE_CHECKING, Any

from cxas_scrapi.cli.arc_cli import register as register_arc_subparser
from cxas_scrapi.cli.hot_patch_cli import (
    attach_hot_patch_args,
)
from cxas_scrapi.cli.hot_patch_cli import (
    register as register_hot_patch_subparsers,
)
from cxas_scrapi.cli.insights_cli import populate_insights_parser
from cxas_scrapi.cli.lock_cli import register as register_lock_subparsers
from cxas_scrapi.cli.redaction_cli import (
    register as register_redaction_subparser,
)
from cxas_scrapi.cli.resources_cli import (
    register as register_resources_subparsers,
)
from cxas_scrapi.cli.target_cli import (
    register as register_target_subparser,
)
from cxas_scrapi.cli.trace_cli import register as register_trace_subparser
from cxas_scrapi.cli.workspace_cli import (
    register as register_workspace_subparser,
)
from cxas_scrapi.utils.eval_utils import (
    COMBINED_REPORT_FILENAME,
    COMBINED_REPORT_JSON_FILENAME,
)

DEFAULT_MODEL = "gemini-3.1-flash-live"

if TYPE_CHECKING:
    import pandas as pd

    from cxas_scrapi.cli.app import (
        app_branch,
        app_create,
        app_delete,
        app_init,
        app_lint,
        app_pull,
        app_push,
        apps_get,
        apps_list,
    )
    from cxas_scrapi.cli.create_local import handle_local_create
    from cxas_scrapi.cli.llm_lint import llm_lint
    from cxas_scrapi.cli.versions_cli import (
        app_versions_compare,
        app_versions_create,
        app_versions_list,
    )
    from cxas_scrapi.core.github import init_github_action
    from cxas_scrapi.core.gitops import init_gitops
    from cxas_scrapi.utils.eval_utils import EvalUtils
else:
    from cxas_scrapi.cli.utils import LazyCallable

    app_branch = LazyCallable("cxas_scrapi.cli.app", "app_branch")
    app_create = LazyCallable("cxas_scrapi.cli.app", "app_create")
    app_delete = LazyCallable("cxas_scrapi.cli.app", "app_delete")
    app_init = LazyCallable("cxas_scrapi.cli.app", "app_init")
    app_lint = LazyCallable("cxas_scrapi.cli.app", "app_lint")
    app_pull = LazyCallable("cxas_scrapi.cli.app", "app_pull")
    app_push = LazyCallable("cxas_scrapi.cli.app", "app_push")
    apps_get = LazyCallable("cxas_scrapi.cli.app", "apps_get")
    apps_list = LazyCallable("cxas_scrapi.cli.app", "apps_list")
    handle_local_create = LazyCallable(
        "cxas_scrapi.cli.create_local", "handle_local_create"
    )
    llm_lint = LazyCallable("cxas_scrapi.cli.llm_lint", "llm_lint")
    app_versions_list = LazyCallable(
        "cxas_scrapi.cli.versions_cli", "app_versions_list"
    )
    app_versions_create = LazyCallable(
        "cxas_scrapi.cli.versions_cli", "app_versions_create"
    )
    app_versions_compare = LazyCallable(
        "cxas_scrapi.cli.versions_cli", "app_versions_compare"
    )
    init_github_action = LazyCallable(
        "cxas_scrapi.core.github", "init_github_action"
    )
    init_gitops = LazyCallable("cxas_scrapi.core.gitops", "init_gitops")

logger = logging.getLogger(__name__)


def export_eval(args: argparse.Namespace) -> None:
    """Handles the 'export' command."""
    from cxas_scrapi.core.evaluations import Evaluations, ExportFormat

    print(f"Exporting evaluation: {args.evaluation_id}")
    # Use app_name to init client. Eval ID might be full resource name.
    eval_client = Evaluations(app_name=args.app_name)

    try:
        format_enum = (
            ExportFormat(args.format.lower())
            if args.format
            else ExportFormat.YAML
        )
        exported_eval = eval_client.export_evaluation(
            args.evaluation_id,
            output_format=format_enum,
            output_path=args.output,
        )
        if args.output:
            print(f"Evaluation exported to {args.output}")
        else:
            print(exported_eval)

    except Exception as e:
        print(f"Failed to export evaluation: {e}")
        sys.exit(1)


def run_migration_dashboard(args: argparse.Namespace) -> None:
    """Handles the unified 'cxas migrate dfcx' command, routing to
    non-interactive run / optimize stages or the interactive TUI dashboard.
    """
    from cxas_scrapi.cli.migration_cli import (
        run_end_to_end,
        run_resume,
        run_stage_1,
        run_stage_2,
        run_stage_3,
    )

    if getattr(args, "run", False):
        # Validate E2E requirements
        if not (
            getattr(args, "source_agent_id", None)
            or getattr(args, "source_zip", None)
        ):
            print(
                "Error: You must provide either --source-agent-id or "
                "--source-zip for non-interactive --run."
            )
            sys.exit(1)
        if not getattr(args, "project_id", None):
            print(
                "Error: Target --project-id is required for "
                "non-interactive --run."
            )
            sys.exit(1)
        if not getattr(args, "target_name", None):
            print(
                "Error: Target --target-name is required for "
                "non-interactive --run."
            )
            sys.exit(1)

        run_end_to_end(args)

    elif getattr(args, "optimize", False):
        # Validate stage requirements
        if not getattr(args, "stage", None):
            print(
                "Error: You must specify a target --stage (1, 2, 3, "
                "or resume) when using --optimize."
            )
            sys.exit(1)

        # Set default flags
        args.yes = True  # optimize stage is non-interactive by default

        if args.stage == "1":
            if not getattr(args, "version_label", None):
                args.version_label = "0.0.3"
            run_stage_1(args)
        elif args.stage == "2":
            if not getattr(args, "version_label", None):
                args.version_label = "0.0.4"
            run_stage_2(args)
        elif args.stage == "3":
            if not getattr(args, "version_label", None):
                args.version_label = "0.0.5"
            run_stage_3(args)
        elif args.stage == "resume":
            args.yes = False  # resume is interactive picker
            run_resume(args)

    else:
        # Default: Interactive TUI Dashboard Mode
        from cxas_scrapi.cli.migration_cli import MigrationCLI  # noqa: PLC0415
        from cxas_scrapi.migration.dfcx_exporter import ConversationalAgentsAPI

        dashboard = MigrationCLI()
        cx_api = ConversationalAgentsAPI()
        dashboard.run(default_agent_name=args.default_agent_name, cx_api=cx_api)


def push_eval(args: argparse.Namespace) -> None:
    """Handles the 'push-eval' command."""
    import yaml

    from cxas_scrapi.core.evaluations import Evaluations
    from cxas_scrapi.utils.eval_utils import EvalUtils

    print(f"Pushing evaluation(s) from {args.file} to App: {args.app_name}")

    eval_client = Evaluations(app_name=args.app_name)
    eval_utils = EvalUtils(app_name=args.app_name)

    try:
        target = args.file
        evals = []
        if os.path.isdir(target):
            # Partition directory YAML files into milestone vs golden evals so
            # nested evals/contracts/*.yaml AND co-located golden evals both sync.
            milestone_files: list[str] = []
            golden_files: list[str] = []
            for root, _, files in os.walk(target):
                for fname in sorted(files):
                    if fname.endswith((".yaml", ".yml")):
                        fpath = os.path.join(root, fname)
                        is_milestone = False
                        try:
                            with open(fpath, encoding="utf-8") as f:
                                if EvalUtils.is_milestone_eval_data(
                                    yaml.safe_load(f)
                                ):
                                    is_milestone = True
                        except Exception:
                            pass
                        if is_milestone:
                            milestone_files.append(fpath)
                        else:
                            golden_files.append(fpath)

            if milestone_files:
                print(
                    "Detected Milestone evaluation(s) in directory. "
                    "Importing via REST..."
                )
                eval_utils.push_milestone_evals_from_yaml(
                    source=target,
                    app_name=args.app_name,
                    conflict_strategy="OVERWRITE",
                )
                print("Milestone evaluations pushed successfully.")
                if not golden_files:
                    return

            for fpath in golden_files:
                evals.extend(eval_utils.load_golden_evals_from_yaml(fpath))
            if not evals and milestone_files:
                return
        else:
            with open(args.file, encoding="utf-8") as f:
                raw_data = yaml.safe_load(f)

            if EvalUtils.is_milestone_eval_data(raw_data):
                print(
                    "Detected Milestone Evaluation format. Importing via REST..."
                )
                eval_utils.push_milestone_evals_from_yaml(
                    source=raw_data,
                    app_name=args.app_name,
                    conflict_strategy="OVERWRITE",
                )
                print("Milestone evaluations pushed successfully.")
                return

            evals = eval_utils.load_golden_evals_from_yaml(args.file)
        if not evals:
            print(f"No valid evaluations found in '{args.file}'.")
            sys.exit(1)

        prune = getattr(args, "prune", False)
        prune_tag = getattr(args, "prune_tag", None)
        dry_run = getattr(args, "dry_run", False)

        print(f"Parsed {len(evals)} evaluation(s). Syncing...")
        if prune or prune_tag or dry_run:
            summary = eval_client.sync_evaluations(
                evaluations=evals,
                app_name=args.app_name,
                prune=prune or bool(prune_tag),
                prune_tag=prune_tag,
                dry_run=dry_run,
            )
            for dname in summary.get("pushed", []):
                print(f"Synced: '{dname}'")
            for dname in summary.get("pruned", []):
                print(f"Pruned: '{dname}'")
        else:
            for eval_dict in evals:
                res = eval_client.update_evaluation(
                    evaluation=eval_dict, app_name=args.app_name
                )
                print(f"Pushed: '{res.display_name}' ({res.name})")

        print("\nPush complete.")

    except Exception as e:
        print(f"Failed to push evaluation(s): {e}")
        sys.exit(1)


def wait_for_evaluation_completion(
    eval_utils: EvalUtils,
    old_result_ids: list[str],
    app_name: str,
    expected_count: int = 1,
    timeout_seconds: int = 600,
) -> dict[str, pd.DataFrame]:
    """Waits for all new evaluation results to appear."""
    import pandas as pd

    print(f"Waiting for {expected_count} evaluation(s) to complete...")
    start_time = time.time()
    while time.time() - start_time < timeout_seconds:
        # Fetch current evaluation results
        try:
            df_dict = eval_utils.evals_to_dataframe()
            df_current = df_dict.get("summary", pd.DataFrame())
            if df_current.empty:
                time.sleep(5)
                continue

            # Find new runs
            current_result_ids = set(df_current["eval_result_id"].unique())
            new_ids = current_result_ids - set(old_result_ids)

            if new_ids and len(new_ids) >= expected_count:
                # Wait for ALL new runs to complete
                all_completed = True
                completed_results = []
                for run_id in new_ids:
                    df_new = df_current[df_current["eval_result_id"] == run_id]
                    exec_state = (
                        df_new["execution_state"].iloc[0]
                        if not df_new.empty
                        and "execution_state" in df_new.columns
                        else "COMPLETED"
                    )

                    if exec_state not in ("COMPLETED", "ERROR", "CANCELLED"):
                        all_completed = False
                        break

                    # Fetch trace (fall back to REST when gRPC proto omits scenario milestone details)
                    raw = None
                    with contextlib.suppress(Exception):
                        raw = eval_utils.eval_client.get_evaluation_result(
                            run_id
                        )
                    raw_dict = None
                    if isinstance(raw, dict):
                        raw_dict = raw
                    elif raw is not None:
                        with contextlib.suppress(Exception):
                            raw_dict = type(raw).to_dict(raw)

                    has_details = isinstance(raw_dict, dict) and (
                        bool(
                            (
                                raw_dict.get("golden_result")
                                or raw_dict.get("goldenResult")
                                or {}
                            ).get("turn_replay_results")
                            or (
                                raw_dict.get("golden_result")
                                or raw_dict.get("goldenResult")
                                or {}
                            ).get("turnReplayResults")
                        )
                        or bool(
                            (
                                raw_dict.get("scenario_result")
                                or raw_dict.get("scenarioResult")
                                or {}
                            ).get("milestone_results")
                            or (
                                raw_dict.get("scenario_result")
                                or raw_dict.get("scenarioResult")
                                or {}
                            ).get("milestoneResults")
                        )
                    )
                    if not has_details:
                        with contextlib.suppress(Exception):
                            rest_raw = eval_utils.eval_client.get_evaluation_result_rest(
                                run_id
                            )
                            if isinstance(rest_raw, dict) and any(
                                k in rest_raw
                                for k in (
                                    "scenarioResult",
                                    "scenario_result",
                                    "goldenResult",
                                    "golden_result",
                                )
                            ):
                                raw = rest_raw

                    if raw is not None:
                        completed_results.append(raw)

                if all_completed:
                    print(f"All {len(new_ids)} evaluations completed.")
                    return eval_utils.evals_to_dataframe(
                        results=completed_results
                    )

        except Exception as e:
            print(f"Error checking evaluation status: {e}")

        time.sleep(5)

    print("Timeout waiting for evaluation to complete.")
    sys.exit(1)


def filter_metrics_and_assess(
    df_dict_new_run: dict[str, pd.DataFrame],
    filter_auto_metrics: bool,
) -> bool:
    """Assesses the evaluation run and returns True if passed,
    False otherwise."""
    import pandas as pd

    passed = True

    df_new_run = df_dict_new_run.get("summary", pd.DataFrame())
    df_expectations = df_dict_new_run.get("expectations", pd.DataFrame())

    # Standard assessment: check standard status first
    # This might encompass semantic and hallucination metrics

    num_passed = 0
    num_failed = 0
    num_error = 0
    if not df_new_run.empty:
        for _, row in df_new_run.iterrows():
            eval_stat = str(row.get("evaluation_status", "")).upper()
            exec_stat = str(row.get("execution_state", "")).upper()

            if exec_stat in ("ERROR", "ERRORED") or eval_stat in (
                "ERROR",
                "ERRORED",
            ):
                num_error += 1
            elif eval_stat in ("PASS", "PASSED", "✅ PASSED"):
                num_passed += 1
            else:
                num_failed += 1

    overall_status = (
        "PASS"
        if num_failed == 0 and num_error == 0 and num_passed > 0
        else "FAIL"
        if (num_failed > 0 or num_error > 0)
        else "UNKNOWN"
    )

    print(f"\n--- Evaluation Status: {overall_status} ---")
    print(f"Passed: {num_passed}")
    print(f"Failed: {num_failed}")
    print(f"Errored: {num_error}")

    if filter_auto_metrics:
        print(
            "\n[Targeted Assessment] Filtering out automated LLM metrics "
            "(semantic similarity, hallucination)."
        )
        print("Focusing strictly on custom expectations and tool invocation.")

        if (
            not df_expectations.empty
            and "record_type" in df_expectations.columns
        ):
            expectation_rows = df_expectations[
                df_expectations["record_type"] == "summary_expectation"
            ]
        else:
            expectation_rows = pd.DataFrame()

        if not expectation_rows.empty:
            failed_expectations = expectation_rows[
                expectation_rows["not_met_count"] > 0
            ]
            if not failed_expectations.empty:
                print(
                    f"FAILED: {len(failed_expectations)} custom expectations "
                    "not met."
                )
                for _, row in failed_expectations.iterrows():
                    print(
                        f"  - Expectation: {row['expectation']} "
                        f"(Met: {row['met_count']}, "
                        f"Not Met: {row['not_met_count']})"
                    )
                passed = False
            else:
                print(
                    f"PASSED: All {len(expectation_rows)} custom expectations "
                    "met."
                )
        else:
            print("WARNING: No custom expectations found in this evaluation.")
            # Fallback: check basic tool execution result limit

    # Strict overall pass/fail based on the server constraints
    elif overall_status != "PASS":
        passed = False

    return passed


def run_eval(args: argparse.Namespace) -> None:
    """Handles the 'run' command."""
    import pandas as pd

    from cxas_scrapi.core.evaluations import Evaluations
    from cxas_scrapi.utils.eval_utils import EvalUtils
    from cxas_scrapi.utils.targets import (
        ENV_TARGET_VAR,
        TargetError,
        print_target_warnings,
        resolve_runtime_config,
    )

    runtime = None
    if (
        getattr(args, "target", None)
        or os.environ.get(ENV_TARGET_VAR, "").strip()
    ):
        try:
            runtime = resolve_runtime_config(
                getattr(args, "target", None),
                cli_overrides={
                    "app_name": getattr(args, "app_name", None),
                    "modality": getattr(args, "modality", None),
                },
            )
        except TargetError as e:
            print(f"Error: {e}", file=sys.stderr)
            sys.exit(1)

    if runtime is not None and runtime.target is not None:
        print_target_warnings(runtime.warnings)
        print(runtime.target.format_banner())
        if not getattr(args, "app_name", None) and runtime.app_name:
            args.app_name = runtime.app_name
        if not getattr(args, "modality", None) and runtime.modality:
            args.modality = runtime.modality

    if not getattr(args, "modality", None):
        args.modality = "text"

    if not getattr(args, "app_name", None):
        print(
            "Error: --app-name is required (or configure 'target' in a "
            "--target / CXAS_TARGET).",
            file=sys.stderr,
        )
        sys.exit(1)
    snapshot = bool(getattr(args, "snapshot", False))
    snapshot_label = getattr(args, "snapshot_label", None)
    if snapshot_label and not snapshot:
        from cxas_scrapi.collab.snapshot_testing import (
            LABEL_WITHOUT_SNAPSHOT_ERROR,
        )

        print(f"Error: {LABEL_WITHOUT_SNAPSHOT_ERROR}", file=sys.stderr)
        sys.exit(2)

    print(f"Triggering evaluation for App: {args.app_name}")
    eval_client = Evaluations(app_name=args.app_name)
    eval_utils = EvalUtils(app_name=args.app_name)

    eval_type = getattr(args, "eval_type", None)
    run_count = getattr(args, "run_count", None)

    # Determine which evaluations to run BEFORE freezing a snapshot so invalid
    # or empty selectors never create an unused snapshot version/deployment.
    evaluations_to_run = []
    if args.evaluation_id:
        evaluations_to_run.append(args.evaluation_id)
    elif args.display_name_prefix or args.tags:
        if args.display_name_prefix:
            print(
                "Fetching tests matching prefix: "
                f"'{args.display_name_prefix}'..."
            )
        elif args.tags:
            print(f"Fetching tests matching tags: {args.tags}...")
        all_evals = eval_client.list_evaluations(app_name=args.app_name)

        for eval_obj in all_evals:
            match = False

            if args.display_name_prefix and eval_obj.display_name.startswith(
                args.display_name_prefix
            ):
                match = True

            # Assuming tags are accessible as a
            # list/repeated field on the Evaluation
            # object
            if args.tags and hasattr(eval_obj, "tags"):  # noqa: SIM102
                # intersection of CLI tags and agent tags
                if any(t in eval_obj.tags for t in args.tags):
                    match = True

            if match:
                evaluations_to_run.append(eval_obj.name)

        evaluations_to_run = list(dict.fromkeys(evaluations_to_run))
        if not evaluations_to_run:
            print(
                "No matching tests found for the "
                "given prefix or tags. Aborting run."
            )
            sys.exit(0)

        print(f"Found {len(evaluations_to_run)} matching test(s) to run.")
    elif not eval_type:
        print(
            "Error: You must provide either --evaluation-id, "
            "--display-name-prefix, --tags, or --eval-type to "
            "specify which tests to run."
        )
        sys.exit(1)

    snap_ctx = None
    pinned_version: str | None = None
    if snapshot:
        from cxas_scrapi.collab.snapshot_testing import (
            begin_run,
            report_finish,
        )

        snap_ctx = begin_run(args.app_name, snapshot=True, label=snapshot_label)
        pinned_version = snap_ctx.pinned_version

    runs = getattr(args, "runs", 1) or getattr(args, "run_count", 1) or 1
    min_run_passes = getattr(args, "min_run_passes", None)
    min_pass_rate = getattr(args, "min_pass_rate", None)

    try:
        if runs > 1 or min_run_passes is not None or min_pass_rate is not None:
            from cxas_scrapi.utils.reporting import (
                load_golden_results,
                summarize_and_gate_evals,
            )

            run_ids: list[str] = []
            for run_idx in range(runs):
                loop_kwargs: dict[str, Any] = {
                    "evaluations": evaluations_to_run,
                    "app_name": args.app_name,
                    "modality": args.modality,
                    "golden_run_method": args.golden_run_method,
                }
                if pinned_version:
                    loop_kwargs["app_version"] = pinned_version
                op = eval_client.run_evaluation(**loop_kwargs)
                print(
                    f"Evaluation run {run_idx + 1}/{runs} triggered successfully."
                )
                if args.wait and op is not None:
                    res = op.result(timeout=600)
                    run_name = getattr(res, "evaluation_run", "") or getattr(
                        getattr(op, "metadata", None), "evaluation_run", ""
                    )
                    if run_name:
                        run_ids.append(run_name)

            if args.wait and run_ids:
                golden_results = load_golden_results(
                    run_ids,
                    args.app_name,
                    min_run_passes=min_run_passes or 1,
                )
                gate_summary = summarize_and_gate_evals(
                    golden_results=golden_results,
                    min_run_passes=min_run_passes or 1,
                    min_pass_rate=min_pass_rate,
                )
                all_passed = (
                    gate_summary["gate_passed"]
                    if min_pass_rate is not None
                    else (
                        gate_summary["passed_cases"]
                        == gate_summary["total_cases"]
                        and gate_summary["total_cases"] > 0
                    )
                )
                if all_passed:
                    print("\nFINAL RESULT: PASS")
                    sys.exit(0)
                print("\nFINAL RESULT: FAIL")
                sys.exit(1)
            return

        # Step 1: Capture existing evaluation runs to diff against later
        df_initial = eval_utils.evals_to_dataframe().get(
            "summary", pd.DataFrame()
        )
        old_result_ids = set()
        if not df_initial.empty and "eval_result_id" in df_initial.columns:
            old_result_ids = set(df_initial["eval_result_id"].unique())

        # Step 2: Trigger evaluation
        run_eval_kwargs: dict[str, Any] = {
            "evaluations": evaluations_to_run if evaluations_to_run else None,
            "app_name": args.app_name,
            "modality": args.modality,
            "golden_run_method": args.golden_run_method,
        }
        if pinned_version:
            run_eval_kwargs["app_version"] = pinned_version
        if eval_type is not None:
            run_eval_kwargs["eval_type"] = eval_type
        if run_count is not None:
            run_eval_kwargs["run_count"] = run_count
        eval_client.run_evaluation(**run_eval_kwargs)
        print("Evaluation triggered successfully based on CLI call.")

        # Step 3: Wait and backoff on pending evaluations.
        if args.wait:
            base_expected = len(evaluations_to_run)
            if (
                base_expected == 0
                and eval_type
                and isinstance(getattr(eval_client, "evals_map", None), dict)
            ):
                et_norm = str(eval_type).lower()
                if et_norm in (
                    "scenarios",
                    "scenario",
                    "milestone",
                    "milestones",
                ):
                    base_expected = len(
                        eval_client.evals_map.get("scenarios", {})
                    )
                elif et_norm in ("goldens", "golden"):
                    base_expected = len(
                        eval_client.evals_map.get("goldens", {})
                    )
                else:
                    base_expected = len(
                        eval_client.evals_map.get("goldens", {})
                    ) + len(eval_client.evals_map.get("scenarios", {}))
            runs_multiplier = (
                run_count if isinstance(run_count, int) and run_count > 1 else 1
            )
            expected_count = max(1, base_expected * runs_multiplier)
            df_new_run = wait_for_evaluation_completion(
                eval_utils,
                old_result_ids,
                args.app_name,
                expected_count=expected_count,
            )
            pass_status = filter_metrics_and_assess(
                df_new_run, args.filter_auto_metrics
            )

            if pass_status:
                print("\nFINAL RESULT: PASS")
                sys.exit(0)
            else:
                df_failures = df_new_run.get("failures", pd.DataFrame())
                if not df_failures.empty:
                    print("\n--- Failure Details ---")
                    grouped = df_failures.groupby("display_name", sort=False)
                    for disp, group_df in grouped:
                        is_err = any(
                            row.get("failure_type") == "System Engine Error"
                            for _, row in group_df.iterrows()
                        )
                        title_str = "Errored" if is_err else "Failed"
                        print(f"\n{disp} {title_str}")

                        sys_errors = group_df[
                            group_df["failure_type"] == "System Engine Error"
                        ]
                        normal_fails = group_df[
                            group_df["failure_type"] != "System Engine Error"
                        ]

                        for _, row in sys_errors.iterrows():
                            print(f"- {row.get('actual')}\n")

                        for _, row in normal_fails.iterrows():
                            idx = row.get("turn_index")
                            tba = f" (Turn {idx})" if pd.notnull(idx) else ""

                            print(f"- Type    : {row.get('failure_type')}{tba}")
                            print(f"- Expected: {row.get('expected')}")
                            print(f"- Actual  : {row.get('actual')}")

                            score = row.get("score")
                            if pd.notnull(score):
                                print(f"- Score   : {score}")
                            print()

                print("\nFINAL RESULT: FAIL")
                sys.exit(1)
    except Exception as e:
        print(f"Failed to run evaluation: {e}")
        sys.exit(1)
    finally:
        if snap_ctx is not None:
            with contextlib.suppress(Exception):
                report_finish(snap_ctx)


def _bq_dataset(value: str) -> str:
    """argparse type for a BigQuery dataset given as project.dataset."""
    from cxas_scrapi.utils.eval_bigquery import parse_dataset

    try:
        parse_dataset(value)
    except ValueError as e:
        raise argparse.ArgumentTypeError(str(e)) from e
    return value


def _positive_int(value: str) -> int:
    """argparse type for options that need a whole number of 1 or more."""
    try:
        number = int(value)
    except ValueError:
        number = 0
    if number < 1:
        raise argparse.ArgumentTypeError(f"{value!r} is not 1 or more")
    return number


def evals_trends_cmd(args: argparse.Namespace) -> None:
    """Handles 'cxas evals trends'."""
    from cxas_scrapi.utils.eval_trends import write_eval_trends_markdown

    try:
        path = write_eval_trends_markdown(
            bq_dataset=args.bq_dataset,
            output_path=args.output,
            days=args.days,
            suite_name=(args.suite_name or "").strip() or None,
            git_ref=(args.git_ref or "").strip() or None,
            min_tag_cases=args.min_tag_cases,
        )
    except Exception as e:  # noqa: BLE001
        print(f"Failed to generate the trends report: {e}")
        sys.exit(1)
    print(f"Trends report written to {path}")
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if args.github_step_summary and summary_path:
        with (
            open(path, encoding="utf-8") as src,
            open(summary_path, "a", encoding="utf-8") as dst,
        ):
            dst.write(src.read() + "\n")


def combined_evals_report_cmd(args: argparse.Namespace) -> None:
    """Handles the 'evals report' command."""
    from cxas_scrapi.utils.reporting import (  # noqa: PLC0415
        generate_combined_report_from_dir,
    )
    from cxas_scrapi.utils.targets import (  # noqa: PLC0415
        ENV_TARGET_VAR,
        TargetError,
        print_target_warnings,
        resolve_runtime_config,
    )

    runtime = None
    if (
        getattr(args, "target", None)
        or os.environ.get(ENV_TARGET_VAR, "").strip()
    ):
        try:
            runtime = resolve_runtime_config(
                getattr(args, "target", None),
                cli_overrides={
                    "app_name": getattr(args, "app_name", None),
                    "app_dir": getattr(args, "app_dir", None),
                    "modality": getattr(args, "modality", None),
                    "deployment_id": getattr(args, "deployment_id", None),
                },
            )
        except TargetError as e:
            print(f"Error: {e}", file=sys.stderr)
            sys.exit(1)

    if runtime is not None and runtime.target is not None:
        print_target_warnings(runtime.warnings)
        print(runtime.target.format_banner())
        if not getattr(args, "app_name", None) and runtime.app_name:
            args.app_name = runtime.app_name
        if not getattr(args, "app_dir", None) and runtime.app_dir:
            args.app_dir = runtime.app_dir
        if not getattr(args, "deployment_id", None) and runtime.deployment_id:
            args.deployment_id = runtime.deployment_id
        if not getattr(args, "modality", None) and runtime.modality:
            args.modality = runtime.modality

    if not getattr(args, "modality", None):
        args.modality = "text"

    output_dir = args.output_dir
    timestamp = None
    if getattr(args, "timestamped", False):
        timestamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")

    output_path = args.gcs_path or args.output

    include_list = args.include.split(",") if args.include else []
    filter_files_list = (
        args.filter_files.split(",")
        if getattr(args, "filter_files", None)
        else []
    )
    filter_tags_list = (
        args.filter_tags.split(",")
        if getattr(args, "filter_tags", None)
        else []
    )
    filter_names_list = (
        args.filter_names.split(",")
        if getattr(args, "filter_names", None)
        else []
    )
    exclude_files_list = (
        [x.strip() for x in args.exclude_files.split(",") if x.strip()]
        if getattr(args, "exclude_files", None)
        else []
    )
    sim_user_voices_list = (
        [x.strip() for x in args.sim_user_voices.split(",") if x.strip()]
        if getattr(args, "sim_user_voices", None)
        else []
    )

    if getattr(args, "input_dir", None):
        if args.tool_test_file == "evals/tool_tests/":
            args.tool_test_file = os.path.join(args.input_dir, "tool_tests/")
        if args.goldens_dir == "evals/goldens/":
            args.goldens_dir = os.path.join(args.input_dir, "goldens/")
        if args.simulation_dir == "evals/simulations/":
            args.simulation_dir = os.path.join(args.input_dir, "simulations/")

    sim_parallel = getattr(args, "sim_parallel", 5)
    golden_timeout = getattr(args, "golden_timeout", 600)

    progress_callback = None
    if getattr(args, "json_progress", False):

        def progress_callback(stage: str, current: int, total: int) -> None:
            import json
            import sys

            sys.stderr.write(
                json.dumps(
                    {
                        "progress": {
                            "stage": stage,
                            "current": current,
                            "total": total,
                        }
                    }
                )
                + "\n"
            )
            sys.stderr.flush()

    extra_report_kwargs = {}
    bg_snr_raw = getattr(args, "bg_noise_level", None) or getattr(
        args, "bg_noise_snr", None
    )
    if bg_snr_raw is not None:
        from cxas_scrapi.core.audio_transformer import parse_noise_snr

        extra_report_kwargs["bg_noise_snr"] = parse_noise_snr(bg_snr_raw)
    burst_snr_raw = getattr(args, "burst_noise_level", None) or getattr(
        args, "burst_noise_snr", None
    )
    if burst_snr_raw is not None:
        from cxas_scrapi.core.audio_transformer import parse_noise_snr

        extra_report_kwargs["burst_noise_snr"] = parse_noise_snr(burst_snr_raw)
    audio_analysis_metrics_list = (
        [x.strip() for x in args.audio_analysis_metrics.split(",") if x.strip()]
        if getattr(args, "audio_analysis_metrics", None)
        else []
    )
    if getattr(args, "audio_analysis", None) is not None:
        extra_report_kwargs["audio_analysis"] = args.audio_analysis
    if getattr(args, "trace_config", None):
        extra_report_kwargs["trace_config_path"] = args.trace_config
    if getattr(args, "audio_analysis_questions", None):
        extra_report_kwargs["audio_analysis_questions_path"] = (
            args.audio_analysis_questions
        )
    if audio_analysis_metrics_list:
        extra_report_kwargs["audio_analysis_metrics"] = (
            audio_analysis_metrics_list
        )
    if getattr(args, "infra_retries", 2) != 2:
        extra_report_kwargs["infra_retries"] = args.infra_retries
    if getattr(args, "retry_parallel", None) is not None:
        extra_report_kwargs["retry_parallel"] = args.retry_parallel
    if getattr(args, "retry_cooldown", 60.0) != 60.0:
        extra_report_kwargs["retry_cooldown"] = args.retry_cooldown
    if getattr(args, "golden_run_method", "STABLE") != "STABLE":
        extra_report_kwargs["golden_run_method"] = args.golden_run_method
    if getattr(args, "min_run_passes", None) is not None:
        extra_report_kwargs["min_run_passes"] = args.min_run_passes
    if getattr(args, "min_pass_rate", None) is not None:
        extra_report_kwargs["min_pass_rate"] = args.min_pass_rate
    if getattr(args, "gcs_bundle_uri", None):
        extra_report_kwargs["gcs_bundle_uri"] = args.gcs_bundle_uri
    if getattr(args, "suite_name", None):
        extra_report_kwargs["suite_name"] = args.suite_name
    if getattr(args, "github_step_summary", False):
        extra_report_kwargs["github_step_summary"] = True
    if exclude_files_list:
        extra_report_kwargs["exclude_files"] = exclude_files_list
    if sim_user_voices_list:
        extra_report_kwargs["sim_user_voices"] = sim_user_voices_list
    sim_user_tts_model = getattr(args, "sim_user_tts_model", None)
    if sim_user_tts_model is not None:
        extra_report_kwargs["sim_user_tts_model"] = sim_user_tts_model.strip()
    if getattr(args, "junit_xml", None):
        extra_report_kwargs["junit_xml"] = args.junit_xml
    if (
        getattr(args, "testsuite_prefix", "cxas_evals")
        and getattr(args, "testsuite_prefix", "cxas_evals") != "cxas_evals"
    ):
        extra_report_kwargs["testsuite_prefix"] = args.testsuite_prefix
    if getattr(args, "report_title", None):
        extra_report_kwargs["report_title"] = args.report_title
    if getattr(args, "dry_run", False):
        extra_report_kwargs["dry_run"] = True
    if getattr(args, "enriched_report", False):
        extra_report_kwargs["enriched_report"] = True
    if getattr(args, "recordings_bucket", None):
        extra_report_kwargs["recordings_bucket"] = args.recordings_bucket
    bq_create_dataset = getattr(args, "bq_create_dataset", False)
    bq_location = getattr(args, "bq_location", None)
    if getattr(args, "bq_dataset", None):
        if bq_create_dataset and not bq_location:
            # Checked before the evals run, not after.
            print(
                "Error: --bq-create-dataset requires --bq-location: the "
                "dataset location can't be changed after creation."
            )
            sys.exit(1)
        extra_report_kwargs["bq_dataset"] = args.bq_dataset
        if bq_create_dataset:
            extra_report_kwargs["bq_create_dataset"] = True
        if bq_location:
            extra_report_kwargs["bq_location"] = bq_location
    elif bq_create_dataset or bq_location:
        print(
            "Warning: --bq-create-dataset and --bq-location are ignored "
            "without --bq-dataset."
        )
    if getattr(args, "snapshot_label", None) and not getattr(
        args, "snapshot", False
    ):
        from cxas_scrapi.collab.snapshot_testing import (
            LABEL_WITHOUT_SNAPSHOT_ERROR,
        )

        print(f"Error: {LABEL_WITHOUT_SNAPSHOT_ERROR}", file=sys.stderr)
        sys.exit(2)
    if getattr(args, "snapshot", False):
        extra_report_kwargs["snapshot"] = True
    if getattr(args, "snapshot_label", None):
        extra_report_kwargs["snapshot_label"] = args.snapshot_label
    if any(
        k in extra_report_kwargs
        for k in (
            "min_run_passes",
            "min_pass_rate",
            "gcs_bundle_uri",
            "suite_name",
            "github_step_summary",
            "junit_xml",
        )
    ):
        extra_report_kwargs["return_gate_status"] = True

    report_res = generate_combined_report_from_dir(
        output_dir=output_dir,
        golden_run=args.golden_run,
        app_name=args.app_name,
        output_path=output_path,
        run=args.run,
        app_dir=args.app_dir,
        tool_test_file=args.tool_test_file,
        goldens_dir=args.goldens_dir,
        simulation_dir=args.simulation_dir,
        include=include_list,
        modality=args.modality,
        sim_user_model=args.sim_user_model,
        eval_model=args.eval_model,
        runs=args.runs,
        filter_files=filter_files_list,
        filter_tags=filter_tags_list,
        filter_names=filter_names_list,
        parallel=sim_parallel,
        golden_timeout=golden_timeout,
        bg_noise_file=getattr(args, "bg_noise_file", None),
        burst_noise_files=getattr(args, "burst_noise_files", "").split(",")
        if getattr(args, "burst_noise_files", None)
        else None,
        use_tool_fakes=getattr(args, "use_tool_fakes", False),
        timestamp=timestamp,
        expectations_only=getattr(args, "expectations_only", False),
        deployment_id=getattr(args, "deployment_id", None),
        progress_callback=progress_callback,
        capture_agent_audio=getattr(args, "capture_agent_audio", False),
        single_bidi_stream=getattr(args, "single_bidi_stream", False),
        skip_playback_wait=getattr(args, "skip_playback_wait", False),
        report_format=getattr(args, "format", "html") or "html",
        vertex_location=getattr(args, "vertex_location", "global") or "global",
        naturalness=getattr(args, "naturalness", None),
        **(
            {"platform_sims": True}
            if getattr(args, "platform_sims", False)
            else {}
        ),
        **extra_report_kwargs,
    )
    gate_summary = None
    if isinstance(report_res, tuple):
        actual_output_path, gate_summary = report_res
    else:
        actual_output_path = report_res
    print(f"Combined report generated at {actual_output_path}")
    if not getattr(args, "bq_dataset", None) and not getattr(
        args, "dry_run", False
    ):
        print(
            "Tip: add --bq-dataset <project.dataset> to keep a history of "
            "results in BigQuery, then run 'cxas evals trends' for pass-rate "
            "trends."
        )
    if (
        gate_summary is not None
        and getattr(args, "min_pass_rate", None) is not None
        and not gate_summary.get("gate_passed", True)
    ):
        sys.exit(1)


def test_tools(args: argparse.Namespace) -> None:
    """Handles the 'test-tools' command."""
    from cxas_scrapi.evals.tool_evals import ToolEvals

    print(
        f"Running tool tests for App: {args.app_name} "
        f"using file: {args.test_file}"
    )
    tool_evals = ToolEvals(app_name=args.app_name)

    try:
        test_cases = tool_evals.load_tool_test_cases_from_file(args.test_file)
        if not test_cases:
            print(f"No valid test cases found in {args.test_file}")
            sys.exit(1)

        results = tool_evals.run_tool_tests(test_cases, debug=args.debug)

        # Check overall status
        failed_count = sum(1 for r in results["status"] if r != "PASSED")

        if failed_count > 0:
            print(f"\nFINAL RESULT: FAIL ({failed_count} tools failed)")
            sys.exit(1)
        else:
            print(f"\nFINAL RESULT: PASS (All {len(results)} tools passed)")
            sys.exit(0)

    except Exception as e:
        print(f"Failed to run tool tests: {e}")
        sys.exit(1)


def test_callbacks(args: argparse.Namespace) -> None:
    """Handles the 'test-callbacks' command."""
    from cxas_scrapi.evals.callback_evals import CallbackEvals

    print(f"Running callback tests in App directory: {args.app_dir}")
    callback_evals = CallbackEvals()

    try:
        results = callback_evals.test_all_callbacks_in_app_dir(
            app_dir=args.app_dir,
            agent_name=args.agent_name,
            callback_type=args.callback_type,
            callback_name=args.callback_name,
            log_file=args.log_file,
            pytest_args=args.pytest_args,
        )
        if results.empty:
            print(f"No valid callback tests found in {args.app_dir}")
            sys.exit(1)

        # Check overall status
        failed_count = sum(1 for r in results["status"] if r != "PASSED")

        if failed_count > 0:
            print(f"\nFINAL RESULT: FAIL ({failed_count} callbacks failed)")
            sys.exit(1)
        else:
            print(f"\nFINAL RESULT: PASS (All {len(results)} callbacks passed)")
            sys.exit(0)

    except Exception as e:
        print(f"Failed to run callback tests: {e}")
        sys.exit(1)


def test_single_callback(args: argparse.Namespace) -> None:
    """Handles the 'test-single-callback' command."""
    from cxas_scrapi.evals.callback_evals import CallbackEvals

    print(
        f"Running single callback test for "
        f"Agent: {args.agent_name}, "
        f"Type: {args.callback_type}"
    )
    callback_evals = CallbackEvals()

    try:
        results = callback_evals.test_single_callback_for_agent(
            app_name=args.app_name,
            agent_name=args.agent_name,
            callback_type=args.callback_type,
            test_file_path=args.test_file_path,
            log_file=args.log_file,
            pytest_args=args.pytest_args,
        )
        if results.empty:
            print(f"No valid callback tests found at {args.test_file_path}")
            sys.exit(1)

        # Check overall status
        failed_count = sum(1 for r in results["status"] if r != "PASSED")

        if failed_count > 0:
            print(f"\nFINAL RESULT: FAIL ({failed_count} callbacks failed)")
            sys.exit(1)
        else:
            print(f"\nFINAL RESULT: PASS (All {len(results)} callbacks passed)")
            sys.exit(0)

    except Exception as e:
        print(f"Failed to run callback tests: {e}")
        sys.exit(1)


def _resolve_impact_eval_display_names(
    impact_json_path: str,
) -> set[str] | None:
    """Parse an impact manifest JSON into affected eval display names.

    Returns ``None`` to signal full-suite fallback when the file is missing,
    ``full_suite`` / ``shared_files_changed`` is true, or no eval names can be
    resolved from ``affected_evaluations``.
    """
    import yaml

    if not os.path.isfile(impact_json_path):
        print(
            f"Warning: Impact JSON '{impact_json_path}' not found; falling "
            "back to full evaluation suite."
        )
        return None
    try:
        with open(impact_json_path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError) as e:
        print(
            f"Warning: Could not parse impact JSON '{impact_json_path}': {e}; "
            "falling back to full evaluation suite."
        )
        return None
    if not isinstance(data, dict):
        return None
    if data.get("full_suite") or data.get("shared_files_changed"):
        print("Impact report indicates shared/root change; running full suite.")
        return None
    affected = data.get("affected_evaluations")
    if not isinstance(affected, list) or not affected:
        return None

    names: set[str] = set()
    for rel_path in affected:
        if not isinstance(rel_path, str) or not os.path.isfile(rel_path):
            continue
        try:
            with open(rel_path, encoding="utf-8") as ef:
                doc = yaml.safe_load(ef)
        except (OSError, yaml.YAMLError):
            continue
        if not isinstance(doc, dict):
            continue
        for key in ("conversations", "evals"):
            items = doc.get(key)
            if isinstance(items, list):
                for item in items:
                    if isinstance(item, dict):
                        dname = (
                            item.get("display_name")
                            or item.get("displayName")
                            or item.get("conversation")
                            or item.get("name")
                        )
                        if isinstance(dname, str) and dname:
                            names.add(dname)
        top_name = (
            doc.get("display_name")
            or doc.get("displayName")
            or doc.get("conversation")
            or doc.get("name")
        )
        if isinstance(top_name, str) and top_name:
            names.add(top_name)
    return names or None


def _has_yaml_files(directory: str) -> bool:
    for _, _, files in os.walk(directory):
        if any(f.endswith((".yaml", ".yml")) for f in files):
            return True
    return False


def ci_test(args: argparse.Namespace) -> None:
    """Handles the 'ci-test' command."""
    from cxas_scrapi.cli.app import app_lint, app_push
    from cxas_scrapi.core.apps import Apps
    from cxas_scrapi.core.evaluations import Evaluations
    from cxas_scrapi.utils.targets import (
        ENV_TARGET_VAR,
        TargetError,
        guard_protected_mutation,
        print_target_warnings,
        resolve_runtime_config,
    )

    runtime = None
    if (
        getattr(args, "target", None)
        or os.environ.get(ENV_TARGET_VAR, "").strip()
    ):
        try:
            runtime = resolve_runtime_config(
                getattr(args, "target", None),
                cli_overrides={
                    "project_id": getattr(args, "project_id", None),
                    "location": getattr(args, "location", None),
                    "app_dir": getattr(args, "app_dir", None),
                    "env_file": getattr(args, "env_file", None),
                    "modality": getattr(args, "modality", None),
                },
            )
            if runtime.target is not None:
                guard_protected_mutation(
                    runtime.target,
                    command="ci-test",
                    allow_protected=getattr(args, "allow_protected", False),
                )
        except TargetError as e:
            print(f"Error: {e}", file=sys.stderr)
            sys.exit(1)

    if runtime is not None and runtime.target is not None:
        print_target_warnings(runtime.warnings)
        if not getattr(args, "project_id", None) and runtime.project_id:
            args.project_id = runtime.project_id
        if not getattr(args, "location", None) and runtime.location:
            args.location = runtime.location
        if not getattr(args, "app_dir", None) and runtime.app_dir:
            args.app_dir = runtime.app_dir
        if not getattr(args, "env_file", None) and runtime.env_file:
            args.env_file = runtime.env_file

    resolved_modality = getattr(args, "modality", None) or (
        runtime.modality if runtime is not None else None
    )
    if not getattr(args, "app_dir", None):
        args.app_dir = "."

    if not getattr(args, "project_id", None) or not getattr(
        args, "location", None
    ):
        print(
            "Error: --project-id and --location are required (or configure "
            "'target' in a --target / CXAS_TARGET).",
            file=sys.stderr,
        )
        sys.exit(1)

    # Validate ci-test flags early before pushing any app
    raw_runs = getattr(args, "runs", 1)
    runs = int(raw_runs if raw_runs is not None else 1)
    if runs <= 0:
        print("Error: --runs must be >= 1.", file=sys.stderr)
        sys.exit(1)

    if getattr(args, "snapshot_label", None) and not getattr(
        args, "snapshot", False
    ):
        from cxas_scrapi.collab.snapshot_testing import (
            LABEL_WITHOUT_SNAPSHOT_ERROR,
        )

        print(f"Error: {LABEL_WITHOUT_SNAPSHOT_ERROR}", file=sys.stderr)
        sys.exit(1)

    evals_dir = getattr(args, "evals_dir", None)
    if evals_dir and not os.path.exists(evals_dir):
        print(
            f"Error: Evaluations path '{evals_dir}' does not exist.",
            file=sys.stderr,
        )
        sys.exit(1)

    # Pre-flight structural lint gate when --lint is set
    if getattr(args, "lint", False):
        print(f"\n--- Running Pre-flight Lint on {args.app_dir} ---")
        lint_args = argparse.Namespace(
            app_dir=args.app_dir,
            env_file=getattr(args, "env_file", None),
            model=None,
            model_only=False,
            fix=False,
            only=None,
            rule=None,
            json_output=False,
            list_rules=False,
            validate_only=False,
            agents=None,
            tools=None,
        )
        try:
            app_lint(lint_args)
        except SystemExit as lint_exit:
            if lint_exit.code not in (None, 0):
                print("Pre-flight lint failed. Aborting ci-test.")
                sys.exit(lint_exit.code)

    # Resolve cxas binary path relative to the current python interpreter
    cxas_bin = os.path.join(os.path.dirname(sys.executable), "cxas")
    if not os.path.isfile(cxas_bin) or not os.access(cxas_bin, os.X_OK):
        cxas_bin = "cxas"  # Fallback to PATH

    print("Starting CI Test Lifecycle...")

    if hasattr(args, "display_name") and args.display_name:
        temp_display_name = args.display_name
    else:
        temp_display_name = f"[CI] PR Test {uuid.uuid4().hex[:8]}"

    args.display_name = temp_display_name
    args.app_name = None  # Force create by default
    args._ci_test_ephemeral = True
    if runtime is not None and runtime.target is not None:
        args._target_already_guarded = True

    apps_client = Apps(project_id=args.project_id, location=args.location)

    existing_app = apps_client.get_app_by_display_name(temp_display_name)
    if existing_app:
        print(f"Found existing temp agent: {existing_app.name}. Updating...")
        args.app_name = existing_app.name

    temp_app_name = app_push(args)

    if not temp_app_name:
        print("Failed to get deployed temp app name. CI Test aborting.")
        sys.exit(1)

    # Scrub CXAS_TARGET from child subprocesses so they don't re-apply or
    # conflict with the target when invoked with explicit --app-name.
    subproc_env = os.environ.copy()
    subproc_env.pop(ENV_TARGET_VAR, None)

    snap_ctx = None
    try:
        # Optional: sync external evals/ (including evals/contracts/) before running
        if evals_dir and os.path.exists(evals_dir):
            if os.path.isfile(evals_dir) or _has_yaml_files(evals_dir):
                print(
                    f"\n--- Syncing Evaluations from {evals_dir} to "
                    f"{temp_app_name} ---"
                )
                push_eval(
                    argparse.Namespace(
                        app_name=temp_app_name,
                        file=evals_dir,
                        prune=False,
                        prune_tag=None,
                        dry_run=False,
                    )
                )
            else:
                print(
                    f"No evaluation YAML files found in '{evals_dir}'; "
                    "skipping sync."
                )

        # Optional: freeze snapshot once before running evals
        use_snapshot = bool(getattr(args, "snapshot", False))
        if use_snapshot:
            from cxas_scrapi.collab.snapshot_testing import begin_run

            snap_ctx = begin_run(
                temp_app_name,
                snapshot=True,
                label=getattr(args, "snapshot_label", None),
            )

        # Run test-tools
        test_file = os.path.join(args.app_dir, "tests", "tool_tests.yaml")
        if os.path.exists(test_file):
            print(f"\n--- Running Tool Tests on {temp_app_name} ---")
            cmd = [
                cxas_bin,
                "test-tools",
                "--app-name",
                temp_app_name,
                "--test-file",
                test_file,
            ]
            print(f"Executing: {' '.join(cmd)}")
            res = subprocess.run(cmd, check=False, env=subproc_env)
            if res.returncode != 0:
                print("Tool tests failed.")
                sys.exit(1)

        # Run evaluations
        print(f"\n--- Running Evaluations on {temp_app_name} ---")

        evals_client = Evaluations(app_name=temp_app_name)
        raw_tags = getattr(args, "tags", None) or []
        tag_filters: set[str] = set()
        for t in raw_tags:
            for part in str(t).split(","):
                if part.strip():
                    tag_filters.add(part.strip())

        impact_path = getattr(args, "evals_from_impact", None)
        impact_names = (
            _resolve_impact_eval_display_names(impact_path)
            if impact_path
            else None
        )

        all_eval_ids: list[str] = []
        if tag_filters or impact_names is not None:
            listed = evals_client.list_evaluations(app_name=temp_app_name)
            for ev in listed:
                ev_tags = set(getattr(ev, "tags", None) or [])
                ev_dname = getattr(ev, "display_name", "") or ""
                if tag_filters and not (ev_tags & tag_filters):
                    continue
                if impact_names is not None and ev_dname not in impact_names:
                    continue
                all_eval_ids.append(ev.name)
            if (
                not all_eval_ids
                and impact_names is not None
                and not tag_filters
            ):
                print(
                    "No synced evaluations matched impact report; falling "
                    "back to full suite."
                )
                all_eval_ids = [ev.name for ev in listed]
        else:
            evals_map = evals_client.get_evaluations_map()
            if evals_map and (
                evals_map.get("goldens") or evals_map.get("scenarios")
            ):
                all_eval_ids = list(
                    evals_map.get("goldens", {}).values()
                ) + list(evals_map.get("scenarios", {}).values())

        min_pass_rate = getattr(args, "min_pass_rate", None)
        min_run_passes = getattr(args, "min_run_passes", None)

        if not all_eval_ids:
            if (
                min_pass_rate is not None
                or min_run_passes is not None
                or tag_filters
            ):
                print(
                    "Error: No evaluations matched to gate "
                    "(failing closed because --min-pass-rate, --min-run-passes, "
                    "or --tags was specified).",
                    file=sys.stderr,
                )
                sys.exit(1)
            print("No evaluations found in the temp app. Skipping run_eval.")
        elif (
            runs > 1
            or min_pass_rate is not None
            or min_run_passes is not None
            or use_snapshot
        ):
            from cxas_scrapi.collab.snapshot_testing import (
                pinned_app_version,
            )
            from cxas_scrapi.utils.reporting import (
                load_golden_results,
                summarize_and_gate_evals,
            )

            pinned = snap_ctx.pinned_version if snap_ctx else None
            run_ids: list[str] = []
            with pinned_app_version(pinned):
                for run_idx in range(runs):
                    op = evals_client.run_evaluation(
                        evaluations=all_eval_ids,
                        app_name=temp_app_name,
                        modality=resolved_modality or "text",
                    )
                    print(
                        f"Batch evaluation run {run_idx + 1}/{runs} triggered."
                    )
                    if op is not None:
                        res_op = op.result(timeout=600)
                        run_name = getattr(
                            res_op, "evaluation_run", ""
                        ) or getattr(
                            getattr(op, "metadata", None),
                            "evaluation_run",
                            "",
                        )
                        if run_name:
                            run_ids.append(run_name)

            golden_results = load_golden_results(
                run_ids,
                temp_app_name,
                min_run_passes=min_run_passes or 1,
            )
            gate_summary = summarize_and_gate_evals(
                golden_results=golden_results,
                min_run_passes=min_run_passes or 1,
                min_pass_rate=min_pass_rate,
            )
            passed = (
                gate_summary["gate_passed"]
                if min_pass_rate is not None
                else (
                    gate_summary["passed_cases"] == gate_summary["total_cases"]
                    and gate_summary["total_cases"] > 0
                )
            )
            if not passed:
                print("\nFINAL RESULT: FAIL (ci-test batch gate failed)")
                sys.exit(1)
        else:
            for eval_id in all_eval_ids:
                cmd = [
                    cxas_bin,
                    "run",
                    "--app-name",
                    temp_app_name,
                    "--evaluation-id",
                    eval_id,
                    "--wait",
                    "--filter-auto-metrics",
                ]
                if resolved_modality:
                    cmd.extend(["--modality", resolved_modality])
                print(f"Executing: {' '.join(cmd)}")
                res = subprocess.run(cmd, check=False, env=subproc_env)
                if res.returncode != 0:
                    print(f"Evaluation '{eval_id}' failed.")
                    sys.exit(1)

        print(
            "\nCI Test Lifecycle Completed Successfully! "
            "Temp agent persists for review."
        )

    except Exception as e:
        print(f"Failed to execute CI Tests: {e}")
        sys.exit(1)
    finally:
        if snap_ctx is not None:
            from cxas_scrapi.collab.snapshot_testing import report_finish

            with contextlib.suppress(Exception):
                report_finish(snap_ctx)


def local_test(args: argparse.Namespace) -> None:
    """Handles the 'local-test' command."""

    agent_dir = os.path.abspath(args.app_dir)
    agent_name = (
        os.path.basename(agent_dir.rstrip(os.sep)).lower().replace(" ", "-")
    )
    tag = f"{agent_name}-local-test"

    print(f"Building Docker image for {agent_name}...")
    # Compilation requires executing from the root agent directory
    build_cmd = ["docker", "build", "-t", tag, agent_dir]
    if subprocess.call(build_cmd) != 0:
        print("Docker build failed.")
        sys.exit(1)

    print("Running tests in Docker container...")

    # Detect ADC
    home = os.path.expanduser("~")
    # Default gcloud location
    adc_path = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS")
    if not adc_path:
        adc_path = os.path.join(
            home, ".config/gcloud/application_default_credentials.json"
        )

    docker_cmd = [
        "docker",
        "run",
        "--rm",
        "-v",
        f"{agent_dir}:/workspace",
        "-w",
        "/workspace",
        "-e",
        f"PROJECT_ID={args.project_id}",
        "-e",
        f"LOCATION={args.location}",
    ]

    oauth_token = os.environ.get("CXAS_OAUTH_TOKEN")

    if oauth_token:
        print("Using provided CXAS_OAUTH_TOKEN.")
        docker_cmd.extend(["-e", "CXAS_OAUTH_TOKEN"])
    elif os.path.exists(adc_path):
        print(f"Mounting credentials from {adc_path}")
        docker_cmd.extend(
            [
                "-e",
                "GOOGLE_APPLICATION_CREDENTIALS=/tmp/keys/adc.json",
                "-v",
                f"{adc_path}:/tmp/keys/adc.json:ro",
            ]
        )
    else:
        print(
            "Warning: Application Default Credentials not found. "
            "Authentication may fail."
        )

    display_name = f"[Local] {agent_name}"

    # The command passed to the container
    inner_cmd = [
        tag,
        "ci-test",
        "--app-dir",
        "/workspace",
        "--project-id",
        args.project_id,
        "--location",
        args.location,
        "--display-name",
        display_name,
    ]

    env_file = getattr(args, "env_file", None)
    if env_file:
        inner_cmd.extend(["--env-file", env_file])

    docker_cmd.extend(inner_cmd)

    print(f"Executing: {' '.join(docker_cmd)}")
    sys.exit(subprocess.call(docker_cmd))


def run_session(args: argparse.Namespace) -> None:
    """Handles the 'run-session' command."""
    from cxas_scrapi import Sessions

    if not sys.stdin.isatty():
        msg = "ERROR: 'run-session' requires an interactive terminal."
        print(msg, file=sys.stderr)
        sys.exit(1)

    try:
        session_client = Sessions(args.app_name)
        session_id = session_client.create_session_id()

        while True:
            try:
                user_input = input()
            except (EOFError, KeyboardInterrupt):
                break

            if not user_input.strip():
                continue

            res = session_client.run(
                session_id=session_id,
                text=user_input,
                modality=args.modality,
                use_tool_fakes=args.use_tool_fakes,
            )
            session_client.parse_result(res)
    except Exception as e:
        print(f"Failed to run session: {e}")
        sys.exit(1)


def conversations_list(args: argparse.Namespace) -> None:
    """Lists conversations for an app."""
    from google.protobuf.json_format import MessageToDict

    from cxas_scrapi.core.apps import Apps
    from cxas_scrapi.core.common import Common
    from cxas_scrapi.core.conversation_history import ConversationHistory

    print(f"Listing conversations for App: {args.app_name}")

    # Extract and validate app_name
    app_name = Common._get_app_name(args.app_name)
    if not app_name:
        print(
            "Error: Invalid App Name format. Please use the full resource "
            "name in the format 'projects/.../locations/.../apps/...'"
        )
        sys.exit(1)

    project_id = Common._get_project_id(args.app_name)
    location = Common._get_location(args.app_name)

    apps_client = Apps(project_id=project_id, location=location)
    ch_client = ConversationHistory(
        app_name=args.app_name, creds=apps_client.creds
    )
    conversations = ch_client.list_conversations()

    conversations_dict = []
    for c in conversations:
        try:
            c_dict = MessageToDict(c._pb)
        except AttributeError:
            c_dict = MessageToDict(c)
        conversations_dict.append(c_dict)

    print(json.dumps(conversations_dict, indent=2))


def conversations_get(args: argparse.Namespace) -> None:
    """Gets details of a specific conversation."""
    from google.protobuf.json_format import MessageToDict

    from cxas_scrapi.core.apps import Apps
    from cxas_scrapi.core.common import Common
    from cxas_scrapi.core.conversation_history import ConversationHistory

    print(f"Getting conversation: {args.conversation_resource_name}")

    # Extract and validate app_name
    app_name = Common._get_app_name(args.conversation_resource_name)
    if not app_name:
        print(
            "Error: Invalid Conversation Resource Name format. Please use the "
            "full resource name in the format "
            "'projects/.../locations/.../apps/.../conversations/...'"
        )
        sys.exit(1)

    project_id = Common._get_project_id(args.conversation_resource_name)
    location = Common._get_location(args.conversation_resource_name)

    apps_client = Apps(project_id=project_id, location=location)
    ch_client = ConversationHistory(app_name=app_name, creds=apps_client.creds)
    conv = ch_client.get_conversation(
        conversation_id=args.conversation_resource_name
    )

    try:
        conv_dict = MessageToDict(conv._pb)
    except AttributeError:
        conv_dict = MessageToDict(conv)

    print(json.dumps(conv_dict, indent=2))


def deployments_list(args: argparse.Namespace) -> None:
    """Lists deployments for an app."""
    from google.protobuf.json_format import MessageToDict

    from cxas_scrapi.core.deployments import Deployments

    print(f"Listing deployments for App: {args.app_name}")

    deployments_client = Deployments(app_name=args.app_name)
    deployments = deployments_client.list_deployments()

    try:
        deployments_dict = []
        for d in deployments:
            try:
                d_dict = MessageToDict(d._pb)
            except AttributeError:
                d_dict = MessageToDict(d)
            deployments_dict.append(d_dict)
        print(json.dumps(deployments_dict, indent=2))
    except Exception:
        # Fallback to string representation if serialization fails
        print([str(d) for d in deployments])


def deployments_create(args: argparse.Namespace) -> None:
    """Creates a deployment."""
    from cxas_scrapi.core.deployments import Deployments

    print(f"Creating deployment {args.deployment_id} for App: {args.app_name}")

    traffic_split = None
    if getattr(args, "traffic_split", None):
        try:
            split_parts = args.traffic_split.split(",")
            traffic_split = {}
            for part in split_parts:
                k, v = part.split(":")
                traffic_split[k] = int(v)
        except Exception as e:
            print(f"Error parsing traffic-split: {e}")
            sys.exit(1)

    version_id = getattr(args, "version", None) or getattr(
        args, "version_id", None
    )
    if not version_id and not traffic_split:
        print(
            "Error: You must provide either `--version` (or `--version-id`)"
            " OR `--traffic-split`."
        )
        sys.exit(1)

    display_name = getattr(args, "display_name", None) or args.deployment_id
    channel_type = getattr(args, "channel_type", None) or "API"
    persona_property = getattr(args, "persona_property", None)
    noise_suppression_level = getattr(args, "noise_suppression_level", None)

    telephony_kwargs: dict[str, Any] = {}
    if getattr(args, "phone_number_type", None) is not None:
        telephony_kwargs["phone_number_type"] = args.phone_number_type
    if getattr(args, "country_code", None) is not None:
        telephony_kwargs["country_code"] = args.country_code
    if getattr(args, "telephony_region", None) is not None:
        telephony_kwargs["telephony_region"] = args.telephony_region

    deployments_client = Deployments(app_name=args.app_name)
    deployment = deployments_client.create_deployment(
        deployment_id=args.deployment_id,
        display_name=display_name,
        app_version=version_id,
        channel_type=channel_type,
        traffic_split=traffic_split,
        persona_property=persona_property,
        noise_suppression_level=noise_suppression_level,
        **telephony_kwargs,
    )
    print(f"Deployment created successfully: {deployment.name}")
    phone_info = Deployments.extract_phone_number(deployment)
    if isinstance(phone_info, dict):
        if phone_info.get("phone_number"):
            print(f"Provisioned phone number: {phone_info['phone_number']}")
        if phone_info.get("name"):
            print(f"Phone number resource: {phone_info['name']}")
        if phone_info.get("conversation_profile"):
            print(f"Conversation profile: {phone_info['conversation_profile']}")


def deployments_update(args: argparse.Namespace) -> None:
    """Updates deployment configuration and channel settings."""
    from cxas_scrapi.core.deployments import Deployments

    kwargs = {}
    if getattr(args, "display_name", None):
        kwargs["display_name"] = args.display_name
    version_id = getattr(args, "version", None) or getattr(
        args, "version_id", None
    )
    if version_id:
        kwargs["app_version"] = version_id
    if getattr(args, "channel_type", None):
        kwargs["channel_type"] = args.channel_type
    if getattr(args, "persona_property", None):
        kwargs["persona_property"] = args.persona_property
    if getattr(args, "noise_suppression_level", None):
        kwargs["noise_suppression_level"] = args.noise_suppression_level

    deployments_client = Deployments(app_name=args.app_name)
    deployment = deployments_client.update_deployment(
        deployment_id=args.deployment_id, **kwargs
    )
    print(f"Deployment updated successfully: {deployment.name}")


_VERSION_ID_RE = re.compile(
    r"^[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$"
)


def _looks_like_version_id(value: str) -> bool:
    """True for a bare version UUID or a full ``.../versions/<id>`` path."""
    if not value:
        return False
    if value.startswith("projects/") and "/versions/" in value:
        return True
    return bool(_VERSION_ID_RE.match(value))


def deployments_promote(args: argparse.Namespace) -> None:
    """Promotes app to live traffic."""
    from google.api_core.exceptions import NotFound

    from cxas_scrapi.cli.app import app_push
    from cxas_scrapi.core.deployments import Deployments
    from cxas_scrapi.utils.targets import (
        ENV_TARGET_VAR,
        TargetError,
        guard_env_target_conflict,
        guard_protected_mutation,
        print_target_warnings,
        resolve_runtime_config,
    )

    explicit_app_resource_name = getattr(args, "app_resource_name", None)
    explicit_app_name = getattr(args, "app_name", None)
    explicit_project_id = getattr(args, "project_id", None)
    explicit_location = getattr(args, "location", None)
    explicit_deployment_id = getattr(args, "deployment_id", None)
    explicit_live_deployment = getattr(
        args, "live_deployment_resource_name", None
    )
    explicit_app_dir = getattr(args, "app_dir", None)

    runtime = None
    target = None
    if (
        getattr(args, "target", None)
        or os.environ.get(ENV_TARGET_VAR, "").strip()
    ):
        start_dir = (
            explicit_app_dir
            if explicit_app_dir and os.path.isdir(explicit_app_dir)
            else None
        )
        try:
            runtime = resolve_runtime_config(
                getattr(args, "target", None),
                start_dir=start_dir,
                cli_overrides={
                    "project_id": explicit_project_id,
                    "location": explicit_location,
                    "app_name": explicit_app_name or explicit_app_resource_name,
                    "deployment_id": explicit_deployment_id,
                    "app_dir": explicit_app_dir,
                    "env_file": getattr(args, "env_file", None),
                },
            )
            target = runtime.target
            guard_env_target_conflict(
                target,
                explicit_selectors={
                    "--app-resource-name": explicit_app_resource_name,
                    "--app-name": explicit_app_name,
                    "--project-id": explicit_project_id,
                    "--location": explicit_location,
                    "--deployment-id": explicit_deployment_id,
                    "--live-deployment-resource-name": explicit_live_deployment,
                },
            )
            guard_protected_mutation(
                target,
                command="deployments promote",
                allow_protected=getattr(args, "allow_protected", False),
            )
        except TargetError as e:
            print(f"Error: {e}", file=sys.stderr)
            sys.exit(1)

    if target is not None and runtime is not None:
        print_target_warnings(runtime.warnings)
        if not getattr(args, "project_id", None) and runtime.project_id:
            args.project_id = runtime.project_id
        if not getattr(args, "location", None) and runtime.location:
            args.location = runtime.location
        if not getattr(args, "app_name", None) and runtime.app_name:
            args.app_name = runtime.app_name
        if not getattr(args, "app_resource_name", None) and runtime.app_name:
            args.app_resource_name = runtime.app_name
        if not getattr(args, "deployment_id", None) and runtime.deployment_id:
            args.deployment_id = runtime.deployment_id
        if not getattr(args, "app_dir", None) and runtime.app_dir:
            args.app_dir = runtime.app_dir
        if not getattr(args, "env_file", None) and runtime.env_file:
            args.env_file = runtime.env_file
        if (
            not getattr(args, "live_deployment_resource_name", None)
            and getattr(args, "app_resource_name", None)
            and getattr(args, "deployment_id", None)
        ):
            dep_id = args.deployment_id
            args.live_deployment_resource_name = (
                dep_id
                if str(dep_id).startswith("projects/")
                else f"{args.app_resource_name}/deployments/{dep_id}"
            )

    has_id = getattr(args, "deployment_id", None)
    has_split_or_ver = getattr(args, "version", None) or getattr(
        args, "traffic_split", None
    )
    if has_id and has_split_or_ver:
        app_name = args.app_name or getattr(args, "app_resource_name", None)
        print(
            f"Updating deployment {args.deployment_id} for App: {app_name}..."
        )
        deployments_client = Deployments(app_name=app_name)

        traffic_split = None
        if getattr(args, "traffic_split", None):
            try:
                split_parts = args.traffic_split.split(",")
                traffic_split = {}
                for part in split_parts:
                    k, v = part.split(":")
                    traffic_split[k] = int(v)
            except Exception as e:
                print(f"Error parsing traffic-split: {e}")
                sys.exit(1)

        kwargs = {}
        if getattr(args, "version", None):
            from cxas_scrapi.core.versions import Versions

            try:
                resolved_ver = Versions(app_name=app_name).resolve_version_name(
                    args.version
                )
            except Exception as e:  # noqa: BLE001
                if not _looks_like_version_id(args.version):
                    print(f"Error resolving version '{args.version}': {e}")
                    sys.exit(1)
                # Same as before version lookup existed: pass IDs and resource
                # paths straight through and let the Deployments API validate.
                print(
                    f"Warning: could not resolve version '{args.version}' "
                    f"({e}); using it as given."
                )
                resolved_ver = args.version
            kwargs["app_version"] = resolved_ver
        if traffic_split:
            kwargs["traffic_split"] = traffic_split

        try:
            deployments_client.update_deployment(
                deployment_id=args.deployment_id, **kwargs
            )
            print("Successfully updated deployment traffic.")
            return
        except Exception as e:
            print(f"Error updating deployment: {e}")
            sys.exit(1)

    if not all(
        [
            getattr(args, "app_resource_name", None),
            getattr(args, "app_dir", None),
            getattr(args, "live_deployment_resource_name", None),
        ]
    ):
        print(
            "Error: Missing required arguments. "
            "You must provide either `--deployment-id` with"
            " `--version`/`--traffic-split`, OR the legacy arguments: "
            "`--app-resource-name`, `--app-dir`, and "
            "`--live-deployment-resource-name`."
        )
        sys.exit(1)

    print(f"Promoting app {args.app_resource_name} to live traffic...")

    # Step 1: Push and create version
    push_args = argparse.Namespace(
        app_dir=args.app_dir,
        to=args.app_resource_name,
        app_name=None,
        display_name=None,
        env_file=getattr(args, "env_file", None),
        project_id=getattr(args, "project_id", None),
        location=getattr(args, "location", None),
        create_version=True,
        version_description=f"Promote {time.strftime('%Y%m%d%H%M%S')}",
        target=str(target.source_path) if target is not None else None,
        allow_protected=True,
        _target_already_guarded=target is not None,
    )

    try:
        print("Calling app_push directly...")
        app_name = app_push(push_args)
        if not app_name:
            print("Error: Push failed during promotion.")
            sys.exit(1)

        version_id = getattr(push_args, "created_version_name", None)
        if not version_id:
            print("Error: Could not get created version ID.")
            sys.exit(1)

        # Step 2: Update deployment
        deployment_id = args.live_deployment_resource_name.split(
            "/deployments/"
        )[-1]

        deployments_client = Deployments(app_name=args.app_resource_name)

        try:
            deployments_client.get_deployment(deployment_id=deployment_id)
        except NotFound:
            print(f"Error: Deployment '{deployment_id}' does not exist.")
            print(
                "`deployments promote` requires "
                "promoting an existing deployment."
            )
            print(
                "Please create the deployment first using `deployments create`."
            )
            sys.exit(1)

        print(
            f"Updating deployment {deployment_id} with version {version_id}..."
        )
        deployments_client.update_deployment(
            deployment_id=deployment_id, app_version=version_id
        )

        print("Successfully promoted agent to live traffic.")

    except Exception as e:
        print(f"Error during promotion: {e}")
        sys.exit(1)


def cmd_help(args: argparse.Namespace) -> None:
    """Handles the 'help' command."""
    parser = get_parser()
    if getattr(args, "help_command", None):
        with contextlib.suppress(SystemExit):
            parser.parse_args([args.help_command, "--help"])
    else:
        parser.print_help()


def get_parser() -> argparse.ArgumentParser:
    """Sets up the argument parser."""
    description = (
        "CXAS SCRAPI Command Line Interface — Full CI/CD Suite\n\n"
        "The cxas CLI puts the full power of CX Agent Studio in your\n"
        "terminal: pull/push apps, run evals, manage versions, analyze\n"
        "conversation traces, and lint configurations or prompts.\n\n"
        "--- Key Verification & Linting Tools — When to Run Which ---\n\n"
        "• cxas lint     : Fast, deterministic structural linter.\n"
        "                  Validates directory layout, YAML/JSON schemas,\n"
        "                  app.yaml/app.json correctness, & basic structure.\n"
        "                  When to run: Continuously during development,\n"
        "                  in pre-commit hooks, and as a first CI gate.\n\n"
        "• cxas llm-lint : AI semantic natural language prompt linter.\n"
        "                  Analyzes instructions (instruction.txt,\n"
        "                  global_instruction.txt, & dynamic callbacks)\n"
        "                  for clarity, tone, persona, & contradictions.\n"
        "                  When to run: When authoring prompt engineering,\n"
        "                  before code reviews, or during qualitative QA."
    )

    from cxas_scrapi.collab.snapshot_testing import add_snapshot_args

    parser = argparse.ArgumentParser(
        description=description,
        formatter_class=argparse.RawTextHelpFormatter,
    )

    parser.add_argument(
        "--oauth-token",
        help=(
            "Optional: OAuth token string for CES API authentication. "
            "Alternatively, set CXAS_OAUTH_TOKEN env var."
        ),
        required=False,
    )

    parser.add_argument(
        "--no-input",
        action="store_true",
        help=(
            "Disable all interactive prompts. Use this in CI/CD pipelines "
            "to prevent hanging on unexpected prompts."
        ),
    )

    def _add_project_location_args(
        subparser: argparse.ArgumentParser, required: bool = True
    ) -> None:
        """Helper to add standard GCP args to subparsers."""
        help_suffix = "" if required else " (Optional if using Display Name)"
        subparser.add_argument(
            "--project-id",
            required=required,
            help=f"The GCP Project ID.{help_suffix}",
        )
        subparser.add_argument(
            "--location",
            required=required,
            help=f"The GCP Location (e.g., global, us-central1).{help_suffix}",
        )

    def _add_target_args(
        subparser: argparse.ArgumentParser,
        *,
        include_allow_protected: bool = False,
    ) -> None:
        """Helper to add --target (and optionally --allow-protected)."""
        subparser.add_argument(
            "--target",
            default=None,
            help=(
                "Runtime target name (.cxas/targets/<name>.yml) or file path. "
                "Falls back to CXAS_TARGET env var."
            ),
        )
        if include_allow_protected:
            subparser.add_argument(
                "--allow-protected",
                action="store_true",
                default=False,
                help=(
                    "Allow mutating a target marked protected: true "
                    "(or set CXAS_ALLOW_PROTECTED=1)."
                ),
            )

    subparsers = parser.add_subparsers(
        title="Commands", dest="command", required=True
    )

    # Parser for 'migrate'
    parser_migrate = subparsers.add_parser("migrate", help="Migration tools.")
    migrate_subparsers = parser_migrate.add_subparsers(
        title="Migration Commands", dest="migrate_command", required=True
    )

    parser_migrate_dfcx = migrate_subparsers.add_parser(
        "dfcx",
        help=(
            "Launch the interactive DFCX migration TUI dashboard, or run "
            "non-interactive --run/--optimize flows."
        ),
        formatter_class=argparse.RawTextHelpFormatter,
    )

    # Mode selection group
    mode_group = parser_migrate_dfcx.add_mutually_exclusive_group(
        required=False
    )
    mode_group.add_argument(
        "--run",
        action="store_true",
        help="Run end-to-end scriptable DFCX→CXAS migration non-interactively.",
    )
    mode_group.add_argument(
        "--optimize",
        action="store_true",
        help=(
            "Run checkpoint-level optimization stages or resume menu "
            "non-interactively."
        ),
    )

    # General / TUI arguments
    default_name_ts = datetime.datetime.now().strftime("ma-%m%d-%H%M")
    parser_migrate_dfcx.add_argument(
        "--default-agent-name",
        default=default_name_ts,
        help=(
            "Default name for the target agent "
            f"(TUI Mode / Fallback, default: '{default_name_ts}')."
        ),
    )

    # E2E Migration Arguments (active when --run is specified)
    e2e_group = parser_migrate_dfcx.add_argument_group(
        "End-to-End Migration Options (--run)"
    )
    src_group = e2e_group.add_mutually_exclusive_group(required=False)
    src_group.add_argument(
        "--source-agent-id",
        help=(
            "The source DFCX Agent ID (projects/.../locations/.../agents/...)."
        ),
    )
    src_group.add_argument(
        "--source-zip",
        help="Path to a local DFCX agent export (.zip) file.",
    )
    e2e_group.add_argument(
        "--project-id",
        help=(
            "Target GCP Project ID for CXAS deployment "
            "(Required for non-interactive modes)."
        ),
    )
    e2e_group.add_argument(
        "--location",
        default="us",
        help="Target GCP Location for CXAS deployment (Default: 'us').",
    )
    e2e_group.add_argument(
        "--target-name",
        help="The display name prefix / bundle target for the migrated app.",
    )
    e2e_group.add_argument(
        "--env",
        choices=["PROD", "AUTOPUSH"],
        default="PROD",
        help="CXAS Environment to target (PROD or AUTOPUSH).",
    )
    e2e_group.add_argument(
        "--model",
        default=DEFAULT_MODEL,
        help=(
            "The Gemini model to use for translation & optimization "
            f"(Default: {DEFAULT_MODEL})."
        ),
    )
    e2e_group.add_argument(
        "--profile",
        choices=["standard", "direct", "custom"],
        default="standard",
        help=(
            "The E2E migration profile configuration:\n"
            "  * standard: standard best practices (dedup + N->M TUI "
            "consolidation + Stage 3 wiring)\n"
            "  * direct: baseline fast 1:1 transpile (no "
            "optimizations/consolidation)\n"
            "  * custom: allows overriding via individual switches below"
        ),
    )
    e2e_group.add_argument(
        "--no-optimize",
        action="store_true",
        help=(
            "DEPRECATED alias for --no-consolidate; kept for backward"
            " compatibility. Skip Stage 1 + Stage 2 + Stage 3 entirely."
        ),
    )
    e2e_group.add_argument(
        "--no-consolidate",
        action="store_true",
        help=(
            "Skip Stage 1/2/3 entirely. Produces a 1:1 transpile (every"
            " source flow becomes its own CXAS agent). Use only when you"
            " need the unoptimized form. Default: consolidate."
        ),
    )
    e2e_group.add_argument(
        "--persist-bundle",
        action="store_true",
        help=(
            "Custom Mode: Persist intermediate IR bundle JSON for "
            "stage-resumability."
        ),
    )
    e2e_group.add_argument(
        "--yes",
        "-y",
        action="store_true",
        help="Non-interactive mode: auto-confirm stages and operations.",
    )

    # Grouping confirmation gate (Phase 4 — opt-in until Phase 5 default flip)
    gate_group = parser_migrate_dfcx.add_argument_group(
        "Grouping Confirmation Gate"
    )
    gate_group.add_argument(
        "--no-web-confirm",
        action="store_true",
        help=(
            "Skip the HTML grouping-confirmation gate and fall back to the"
            " InquirerPy terminal TUI for grouping review."
        ),
    )
    gate_group.add_argument(
        "--auto-confirm-grouping",
        action="store_true",
        help=(
            "Accept Gemini's proposed grouping without showing the review"
            " gate. Intended for CI / scripted migrations."
        ),
    )
    gate_group.add_argument(
        "--web-confirm-host",
        default="127.0.0.1",
        help=(
            "Bind host for the review server. Use 0.0.0.0 to allow access"
            " from another machine. Default: 127.0.0.1"
        ),
    )
    gate_group.add_argument(
        "--web-confirm-port",
        type=int,
        default=0,
        help="Bind port for the review server. 0 picks an ephemeral port.",
    )
    gate_group.add_argument(
        "--web-confirm-timeout",
        type=int,
        default=1800,
        help=(
            "Seconds to wait for the user to confirm before aborting."
            " Default: 1800 (30 min)."
        ),
    )

    xprs_group = parser_migrate_dfcx.add_argument_group(
        "Agent xprs Designer (Experimental Feature Gate)"
    )
    xprs_group.add_argument(
        "--experimental-agent-xprs",
        action="store_true",
        help=(
            "Enable experimental Agent xprs interactive designer and background"
            " utterance harvesting (in progress, not fully connected)."
        ),
    )

    # Optimization/Checkpoint Arguments (active when --optimize is specified)
    opt_group = parser_migrate_dfcx.add_argument_group(
        "Optimization / Checkpoint Stage Options (--optimize)"
    )
    opt_group.add_argument(
        "--stage",
        choices=["1", "2", "3", "resume"],
        help=(
            "The specific optimization stage or resume menu to invoke "
            "(Required for --optimize)."
        ),
    )
    opt_group.add_argument(
        "--ir-bundle",
        help="Path to an existing <target>_ir.json bundle file.",
    )
    opt_group.add_argument(
        "--version-label",
        help=(
            "CXAS Version display_name to create after the stage "
            "(Default: '0.0.3' for stage 1, '0.0.4' for stage 2, "
            "'0.0.5' for stage 3)."
        ),
    )
    opt_group.add_argument(
        "--no-persist",
        action="store_true",
        help="Skip writing the updated bundle state back to disk.",
    )
    opt_group.add_argument(
        "--no-unit-tests",
        action="store_true",
        help=(
            "Stage 2: Skip deterministic unit-test goldens/scenarios "
            "generation."
        ),
    )
    opt_group.add_argument(
        "--no-lint",
        action="store_true",
        help=(
            "Stage 2: Skip running local post-deploy schema and practice "
            "linters."
        ),
    )
    opt_group.add_argument(
        "--no-report",
        action="store_true",
        help=(
            "Stage 2: Skip generating the detailed optimization markdown "
            "audit log."
        ),
    )
    opt_group.add_argument(
        "--architecture",
        choices=["hub-and-spoke", "original-hierarchy"],
        default="hub-and-spoke",
        help=(
            "Stage 3: Spoke-Hub architecture style mapping to compile "
            "child routing (Default: 'hub-and-spoke')."
        ),
    )

    parser_migrate_dfcx.set_defaults(func=run_migration_dashboard)

    # Parser for 'init-github-action'
    parser_init_gh = subparsers.add_parser(
        "init-github-action",
        help="Generate a GitHub Actions workflow file for testing the agent.",
    )
    parser_init_gh.add_argument(
        "--app-dir",
        help=(
            "Optional: The path to the app directory (e.g., 'pilot') "
            "to extract app_name and agent_name from app.yaml."
        ),
    )
    parser_init_gh.add_argument(
        "--app-name",
        help=(
            "Optional: The CXAS App ID (projects/.../apps/...). "
            "If missing, extracts from app_dir/app.yaml."
        ),
    )
    parser_init_gh.add_argument(
        "--agent-name",
        help=(
            "Optional: The name of the agent directory to scope the workflow "
            "to (e.g., 'pilot')."
        ),
    )

    parser_init_gh.add_argument(
        "--workload-identity-provider",
        help="Optional: GCP Workload Identity Provider string.",
    )
    parser_init_gh.add_argument(
        "--service-account",
        help="Optional: GCP Service Account email.",
    )
    parser_init_gh.add_argument(
        "--output",
        help=(
            "Optional: Override path where the workflow file will be saved. "
            "Defaults to .github/workflows/test_{agent_name}.yml"
        ),
    )

    _add_project_location_args(parser_init_gh, required=False)

    parser_init_gh.add_argument(
        "--branch",
        default="main",
        help=(
            "Optional: Target branch for deploy trigger (e.g. main). "
            "Defaults to 'main'."
        ),
    )
    parser_init_gh.add_argument(
        "--no-cleanup",
        action="store_true",
        help="Optional: Skip generation of the cleanup workflow.",
    )
    parser_init_gh.add_argument(
        "--install-hook",
        action="store_true",
        help=(
            "Optional: Install a git pre-push hook to run local-test "
            "automatically."
        ),
    )
    parser_init_gh.add_argument(
        "--auto-create-wif",
        action="store_true",
        help=(
            "Optional: Automatically create Workload "
            "Identity Pool, Provider, and Service "
            "Account on Google Cloud."
        ),
    )
    parser_init_gh.add_argument(
        "--wif-pool-name",
        default="github-actions-pool-scrapi",
        help="Optional: The name of the Workload Identity Pool to create/use.",
    )
    parser_init_gh.add_argument(
        "--github-repo",
        help=(
            "Optional: Override inferred GitHub repository (e.g., owner/repo)."
        ),
    )

    parser_init_gh.set_defaults(func=init_github_action)

    # Parser for 'init-gitops'
    parser_init_gitops = subparsers.add_parser(
        "init-gitops",
        help=(
            "Scaffold a developer-first GitOps repository (profiles, "
            "CODEOWNERS, env examples, and CI/CD pipelines for GitHub, "
            "GitLab, or GCP Secure Source Manager / Cloud Build)."
        ),
    )
    parser_init_gitops.add_argument(
        "--provider",
        choices=["github", "gitlab", "ssm"],
        default="github",
        help=(
            "CI/CD provider template to scaffold: github (GitHub Actions, "
            "default), gitlab (.gitlab-ci.yml), or ssm (GCP Secure Source "
            "Manager + Cloud Build)."
        ),
    )
    parser_init_gitops.add_argument(
        "--model",
        choices=["tags", "branches"],
        default="tags",
        help=(
            "Release promotion model: tags (SemVer tag-driven, default) or "
            "branches (adds scripts/promote.sh and weekly dev->qa promotion "
            "workflow)."
        ),
    )
    parser_init_gitops.add_argument(
        "--target-dir",
        default=".",
        help="Target directory to scaffold into (default: current directory).",
    )
    parser_init_gitops.add_argument(
        "--agent-name",
        default="cxas-agent",
        help="Logical name for the agent (used in profile app_id defaults).",
    )
    parser_init_gitops.add_argument(
        "--app-dir",
        default="src/agent",
        help="Relative path to the agent source directory (default: src/agent).",
    )
    parser_init_gitops.add_argument(
        "--workload-identity-provider",
        default=None,
        help="Optional GCP Workload Identity Provider resource name.",
    )
    parser_init_gitops.add_argument(
        "--service-account",
        default=None,
        help="Optional GCP Service Account email.",
    )
    parser_init_gitops.add_argument(
        "--force",
        action="store_true",
        default=False,
        help="Overwrite existing scaffolded files.",
    )
    _add_project_location_args(parser_init_gitops, required=False)
    parser_init_gitops.set_defaults(func=init_gitops)

    parser_evals = subparsers.add_parser("evals", help="Manage evaluations.")
    evals_subparsers = parser_evals.add_subparsers(dest="evals_command")
    parser_report = evals_subparsers.add_parser(
        "report",
        help="Generate combined report for golden + simulation results.",
    )
    parser_report.add_argument(
        "--output-dir",
        required=True,
        help="Directory containing eval results (sim_results.json, etc.).",
    )
    parser_report.add_argument(
        "--output",
        help=(
            f"Output path. Defaults to <evals-dir>/{COMBINED_REPORT_FILENAME} "
            f"(or {COMBINED_REPORT_JSON_FILENAME} with --format json)."
        ),
    )
    parser_report.add_argument(
        "--format",
        choices=["html", "json"],
        default="html",
        help=(
            "Output format for the combined report: 'html' (default) or "
            "'json' for a machine-readable report with the same data."
        ),
    )
    parser_report.add_argument(
        "--golden-run",
        help="Optional: Golden eval run ID to fetch from server.",
    )
    parser_report.add_argument(
        "--app-name",
        help="Optional: App resource name (projects/.../apps/...)",
    )
    parser_report.add_argument(
        "--run",
        action="store_true",
        help="Run evaluations before generating report.",
    )
    parser_report.add_argument(
        "--app-dir",
        help="Directory of the app (used for callback tests).",
    )
    parser_report.add_argument(
        "--input-dir",
        help=(
            "Base directory containing goldens/, simulations/, "
            "and tool_tests/ subdirectories."
        ),
    )
    parser_report.add_argument(
        "--tool-test-file",
        default="evals/tool_tests/",
        help="Path to tool test file or directory.",
    )
    parser_report.add_argument(
        "--goldens-dir",
        default="evals/goldens/",
        help="Path to goldens directory or file to push.",
    )
    parser_report.add_argument(
        "--simulation-dir",
        default="evals/simulations/",
        help="Path to simulation files directory.",
    )
    parser_report.add_argument(
        "--gcs-path",
        help="Optional: GCS path to store the combined report (starts with gs://).",
    )
    parser_report.add_argument(
        "--runs",
        type=int,
        default=1,
        help="Number of runs per golden and simulation test case.",
    )
    parser_report.add_argument(
        "--sim-parallel",
        type=int,
        default=5,
        help=(
            "Number of parallel worker sessions for simulations. Defaults to 5."
        ),
    )
    parser_report.add_argument(
        "--modality",
        choices=["text", "audio"],
        default=None,
        help="Evaluation execution modality (text or audio). Defaults to text.",
    )
    parser_report.add_argument(
        "--sim-user-model",
        help=(
            "Gemini model name to use for the simulated user "
            "(default: gemini-3.5-flash-lite)."
        ),
    )
    parser_report.add_argument(
        "--eval-model",
        help=(
            "Gemini model name to use for evaluating expectations "
            "(default: gemini-3.5-flash-lite)."
        ),
    )
    parser_report.add_argument(
        "--include",
        default="sims,goldens,tools,callbacks",
        help=(
            "Categories to include (comma-separated; one or more of sims, "
            "goldens, tools, callbacks, shadows; "
            "default: sims,goldens,tools,callbacks)."
        ),
    )
    parser_report.add_argument(
        "--filter-files",
        help="Optional: Comma-separated list of filenames to include.",
    )
    parser_report.add_argument(
        "--filter-tags",
        help="Optional: Comma-separated list of tags to include.",
    )
    parser_report.add_argument(
        "--golden-timeout",
        type=int,
        default=600,
        help="Timeout in seconds waiting for remote goldens. Defaults to 600.",
    )
    parser_report.add_argument(
        "--bg-noise-file",
        help=(
            "Optional: Path to continuous background noise audio file or preset "
            "(white, pink, brown, cafe, call_center, traffic, cross_talk, "
            "baby_crying, kids_noise, dog_barking, tv_radio, kitchen, wind)."
        ),
    )
    parser_report.add_argument(
        "--bg-noise-snr",
        type=str,
        default=None,
        help=(
            "Optional: Signal-to-noise ratio in dB or level ('LOW', 'MEDIUM', 'HIGH') "
            "for continuous background noise (default: 15.0 dB / MEDIUM)."
        ),
    )
    parser_report.add_argument(
        "--bg-noise-level",
        type=str,
        default=None,
        choices=["LOW", "MEDIUM", "HIGH", "low", "medium", "high"],
        help="Optional: Alias for --bg-noise-snr level ('LOW', 'MEDIUM', 'HIGH').",
    )
    parser_report.add_argument(
        "--burst-noise-files",
        help=(
            "Optional: Comma-separated list of paths to burst noise audio "
            "files."
        ),
    )
    parser_report.add_argument(
        "--burst-noise-snr",
        type=str,
        default=None,
        help=(
            "Optional: Signal-to-noise ratio in dB or level ('LOW', 'MEDIUM', 'HIGH') "
            "for burst noise (default: 5.0 dB / HIGH)."
        ),
    )
    parser_report.add_argument(
        "--burst-noise-level",
        type=str,
        default=None,
        choices=["LOW", "MEDIUM", "HIGH", "low", "medium", "high"],
        help="Optional: Alias for --burst-noise-snr level ('LOW', 'MEDIUM', 'HIGH').",
    )
    parser_report.add_argument(
        "--use-tool-fakes",
        action="store_true",
        help="Enable tool fakes (bypass real tool backends).",
    )
    parser_report.add_argument(
        "--timestamped",
        action="store_true",
        help="If set, nests the output files in a timestamped subdirectory.",
    )
    parser_report.add_argument(
        "--expectations-only",
        action="store_true",
        default=False,
        help=(
            "Evaluate test results using only expectations "
            "(ignore goal success_criteria)"
        ),
    )
    parser_report.add_argument(
        "--naturalness",
        action=argparse.BooleanOptionalAction,
        default=None,
        help=(
            "Force the naturalness metric on or off for every simulation. "
            "--naturalness grades every simulation even if the test case "
            "does not declare the metric. --no-naturalness skips grading "
            "even where a test case does declare it, which is useful when "
            "hill-climbing on correctness before tuning for naturalness. "
            "Omit the flag to let each test case decide."
        ),
    )
    parser_report.add_argument(
        "--audio-analysis",
        action=argparse.BooleanOptionalAction,
        default=None,
        help=(
            "Run comprehensive audio analysis (Gemini multimodal audio checks, "
            "signal-level acoustic & voice-drift metrics, and naturalness grading) "
            "and include the Audio Analysis tab in the report. Off by default."
        ),
    )
    parser_report.add_argument(
        "--trace-config",
        default=None,
        help=(
            "Optional path to a trace.yaml config file for audio analysis "
            "(custom audio metrics, questions file, Gemini model, or bucket override)."
        ),
    )
    parser_report.add_argument(
        "--audio-analysis-questions",
        default=None,
        help=(
            "Optional path to a JSON/JSON5/YAML scorecard template file with "
            "custom audio analysis questions."
        ),
    )
    parser_report.add_argument(
        "--audio-analysis-metrics",
        default=None,
        help=(
            "Optional comma-separated list of audio analysis metric names to "
            "run (built-in or custom)."
        ),
    )
    parser_report.add_argument(
        "--filter-names",
        help="Optional: Comma-separated list of evaluation names to include.",
    )
    parser_report.add_argument(
        "--json-progress",
        action="store_true",
        help="Output progress updates as JSON lines to stderr.",
    )
    parser_report.add_argument(
        "--deployment-id",
        default=None,
        help="Optional: Target a specific deployment ID for simulations.",
    )
    parser_report.add_argument(
        "--capture-agent-audio",
        action="store_true",
        help="Capture real-time agent output audio as WAV files",
    )
    parser_report.add_argument(
        "--single-bidi-stream",
        action="store_true",
        help="Keep one persistent bidi WebSocket open per audio simulation instead of one connection per turn.",
    )
    parser_report.add_argument(
        "--skip-playback-wait",
        action="store_true",
        help="Do not wait out the real-time playback duration of each agent response before sending the next user turn. Audio modality only.",
    )
    parser_report.add_argument(
        "--vertex-location",
        default="global",
        help="Vertex AI location for evaluation LLM models. Defaults to 'global'.",
    )
    parser_report.add_argument(
        "--platform-sims",
        action="store_true",
        default=False,
        help=(
            "Run platform-compatible simulations as Milestone evaluations on "
            "the CES platform."
        ),
    )
    parser_report.add_argument(
        "--min-run-passes",
        type=int,
        default=None,
        help="Minimum passing runs per case for k-of-N majority voting.",
    )
    parser_report.add_argument(
        "--min-pass-rate",
        type=float,
        default=None,
        help="Minimum fraction of cases (0.0-1.0) that must pass; exits 1 if below threshold or 0 cases ran.",
    )
    parser_report.add_argument(
        "--infra-retries",
        type=int,
        default=2,
        help=(
            "Number of automatic retries for simulations that fail due to "
            "infrastructure or inconclusive turns. Defaults to 2 (set to 0 to disable)."
        ),
    )
    parser_report.add_argument(
        "--retry-parallel",
        type=int,
        default=None,
        help=(
            "Worker parallelism during simulation retry waves. "
            "Defaults to max(1, sim_parallel // 2)."
        ),
    )
    parser_report.add_argument(
        "--retry-cooldown",
        type=float,
        default=60.0,
        help="Cooldown in seconds before each simulation retry wave. Defaults to 60.",
    )
    parser_report.add_argument(
        "--golden-run-method",
        choices=["STABLE", "NAIVE"],
        default="STABLE",
        help="Method used to replay golden evaluations (STABLE or NAIVE). Defaults to STABLE.",
    )
    parser_report.add_argument(
        "--gcs-bundle-uri",
        default=None,
        help="Optional GCS prefix (gs://bucket/path) to upload the report bundle and latest-<suite>.html pointer.",
    )
    parser_report.add_argument(
        "--suite-name",
        default=None,
        help="Optional suite identifier used for EVAL_STAMP-<suite>.txt, latest-<suite>.html, and step summaries.",
    )
    parser_report.add_argument(
        "--github-step-summary",
        action="store_true",
        default=False,
        help="Append a Markdown pass/fail table and report links to GITHUB_STEP_SUMMARY.",
    )
    parser_report.add_argument(
        "--exclude-files",
        default=None,
        help="Optional: Comma-separated list of file name substrings to exclude.",
    )
    parser_report.add_argument(
        "--sim-user-voices",
        default=None,
        help=(
            "Optional: Comma-separated list of TTS voice specs for simulated "
            "callers: regional Cloud TTS names (en-US-Journey-D), "
            "locale-tagged Gemini voices (fr-CA:Aoede), or bare multilingual "
            "Gemini voices (Puck)."
        ),
    )
    parser_report.add_argument(
        "--sim-user-tts-model",
        default=None,
        help=(
            "Optional: TTS model for simulated callers (e.g. "
            'gemini-3.8-flash-lite-tts). Pass an empty string ("") for plain '
            "Cloud TTS voices such as en-US-Standard-A, set with "
            "--sim-user-voices or a test case's voice_config. Defaults to "
            "the built-in model."
        ),
    )
    parser_report.add_argument(
        "--junit-xml",
        default=None,
        help="Optional path to write a JUnit XML report with per-scenario <testcase> results.",
    )
    parser_report.add_argument(
        "--testsuite-prefix",
        default="cxas_evals",
        help="Prefix for JUnit XML testsuite/classname attributes. Defaults to 'cxas_evals'.",
    )
    parser_report.add_argument(
        "--report-title",
        default=None,
        help="Optional custom title for the GCS index.html dashboard.",
    )
    parser_report.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Discover and filter evaluation files/cases locally without making GCP/CES API calls.",
    )
    parser_report.add_argument(
        "--enriched-report",
        action="store_true",
        default=False,
        help="Generate an enriched HTML report (<report>_enriched.html) with CES audio players and VAD dead-air analysis.",
    )
    parser_report.add_argument(
        "--recordings-bucket",
        default=None,
        help="Optional GCS bucket/URI override for CES call audio recordings used by --enriched-report.",
    )
    parser_report.add_argument(
        "--bq-dataset",
        type=_bq_dataset,
        default=None,
        help=(
            "Optional BigQuery dataset (project.dataset) to export results "
            "to (eval_runs / eval_results tables, created if missing). "
            "An export failure never changes the gate result."
        ),
    )
    parser_report.add_argument(
        "--bq-create-dataset",
        action="store_true",
        default=False,
        help="Create --bq-dataset if it doesn't exist (needs --bq-location).",
    )
    parser_report.add_argument(
        "--bq-location",
        default=None,
        help=(
            "BigQuery location (e.g. EU) used with --bq-create-dataset, or "
            "checked against the existing dataset."
        ),
    )
    add_snapshot_args(parser_report)
    _add_target_args(parser_report)
    parser_report.set_defaults(func=combined_evals_report_cmd)

    parser_trends = evals_subparsers.add_parser(
        "trends",
        help=(
            "Write a Markdown trends report (pass rate, new failures, "
            "longest-failing cases, tags, run time) from results exported "
            "with 'cxas evals report --bq-dataset'."
        ),
    )
    parser_trends.add_argument(
        "--bq-dataset",
        type=_bq_dataset,
        required=True,
        help="BigQuery dataset (project.dataset) holding the eval results.",
    )
    parser_trends.add_argument(
        "--days",
        type=_positive_int,
        default=30,
        help="Number of days to cover, today included, in UTC (default: 30).",
    )
    parser_trends.add_argument(
        "--suite-name",
        default=None,
        help="Only include runs of this suite.",
    )
    parser_trends.add_argument(
        "--git-ref",
        default=None,
        help=(
            "Only include runs with this recorded git ref "
            "(GITHUB_REF_NAME or CI_COMMIT_REF_NAME, for example 'main'; "
            "GitHub pull request runs are stored as '<number>/merge', "
            "local runs as 'local')."
        ),
    )
    parser_trends.add_argument(
        "--min-tag-cases",
        type=_positive_int,
        default=5,
        help=(
            "Don't report tags used by fewer than this many different "
            "cases (default: 5). The report says how many it left out."
        ),
    )
    parser_trends.add_argument(
        "--output",
        default="eval_trends.md",
        help="Output Markdown path (default: eval_trends.md).",
    )
    parser_trends.add_argument(
        "--github-step-summary",
        action="store_true",
        default=False,
        help="Also append the report to GITHUB_STEP_SUMMARY.",
    )
    parser_trends.set_defaults(func=evals_trends_cmd)

    parser_test_tools = subparsers.add_parser(
        "test-tools",
        help="Run local tool unit tests against the deployed agent.",
    )
    parser_test_tools.add_argument(
        "--app-name",
        required=True,
        help="The CXAS App ID (projects/.../locations/.../apps/...).",
    )
    parser_test_tools.add_argument(
        "--test-file",
        required=True,
        help="Path to the YAML/JSON file containing tool test definitions.",
    )
    parser_test_tools.add_argument(
        "--debug",
        action="store_true",
        help="Enable debug logging for tool executions.",
    )

    parser_test_tools.set_defaults(func=test_tools)

    # Parser for 'test-callbacks'
    parser_test_callbacks = subparsers.add_parser(
        "test-callbacks",
        help="Run local callback unit tests against the deployed agent.",
    )
    parser_test_callbacks.add_argument(
        "--app-dir",
        required=True,
        help="The path to the app directory.",
    )
    parser_test_callbacks.add_argument(
        "--agent-name",
        required=False,
        help="Optional: The name of the agent to run callback tests for.",
    )
    parser_test_callbacks.add_argument(
        "--callback-type",
        required=False,
        help="Optional: The type of callback to run tests for.",
    )
    parser_test_callbacks.add_argument(
        "--callback-name",
        required=False,
        help="Optional: The name of the callback to run tests for.",
    )
    parser_test_callbacks.add_argument(
        "--log-file",
        required=False,
        help="Optional: Path to a file to log pytest output to.",
    )
    parser_test_callbacks.add_argument(
        "--pytest-args",
        type=lambda s: [item for item in s.split(",")],
        help='Comma-separated list (e.g., "-v,-s")',
    )

    parser_test_callbacks.set_defaults(func=test_callbacks)

    # Parser for 'test-single-callback'
    parser_test_single_callback = subparsers.add_parser(
        "test-single-callback",
        help="Run local callback unit tests against the deployed agent.",
    )
    parser_test_single_callback.add_argument(
        "--app-name",
        required=True,
        help="The CXAS App ID (projects/.../locations/.../apps/...).",
    )
    parser_test_single_callback.add_argument(
        "--agent-name",
        required=True,
        help="Optional: The name of the agent to run callback tests for.",
    )
    parser_test_single_callback.add_argument(
        "--callback-type",
        required=True,
        help="Optional: The type of callback to run tests for.",
    )
    parser_test_single_callback.add_argument(
        "--test-file-path",
        required=True,
        help="Path to the test python file to run.",
    )
    parser_test_single_callback.add_argument(
        "--log-file",
        required=False,
        help="Optional: Path to a file to log pytest output to.",
    )
    parser_test_single_callback.add_argument(
        "--pytest-args",
        type=lambda s: [item for item in s.split(",")],
        help='Comma-separated list (e.g., "-v,-s")',
    )

    parser_test_single_callback.set_defaults(func=test_single_callback)

    # Parser for 'export'
    parser_export = subparsers.add_parser(
        "export", help="Export an evaluation to YAML or JSON format."
    )
    parser_export.add_argument(
        "--app-name",
        required=True,
        help="The CXAS App ID (projects/.../locations/.../apps/...).",
    )
    parser_export.add_argument(
        "--evaluation-id",
        required=True,
        help=(
            "The evaluation resource name "
            "(projects/.../locations/.../apps/.../evaluations/...)."
        ),
    )
    parser_export.add_argument(
        "--format",
        choices=["yaml", "json"],
        default="yaml",
        help="Export format (yaml or json). Defaults to yaml.",
    )
    parser_export.add_argument(
        "--output",
        help=(
            "Path to save the exported evaluation. "
            "If not provided, prints to stdout."
        ),
    )

    parser_export.set_defaults(func=export_eval)

    # Parser for 'push'
    parser_push_eval = subparsers.add_parser(
        "push-eval",
        help=(
            "Push Golden or Milestone/Simulation evaluation(s) from a YAML "
            "file or directory to the app."
        ),
    )
    parser_push_eval.add_argument(
        "--app-name",
        required=True,
        help="The CXAS App ID (projects/.../locations/.../apps/...).",
    )
    parser_push_eval.add_argument(
        "--file",
        required=True,
        help=(
            "Path to the YAML file or directory containing Golden "
            "(conversations:) or Milestone/Simulation (evals:) definitions."
        ),
    )
    parser_push_eval.add_argument(
        "--prune",
        action="store_true",
        default=False,
        help="Delete server evaluations not present in the local YAML definitions.",
    )
    parser_push_eval.add_argument(
        "--prune-tag",
        default=None,
        help="Only prune server evaluations that carry this tag and are absent from local YAML files.",
    )
    parser_push_eval.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Preview evaluation upsert and prune actions without mutating the server.",
    )
    parser_push_eval.set_defaults(func=push_eval)

    # Parser for 'run'
    parser_run = subparsers.add_parser(
        "run", help="Run an evaluation and assert results."
    )
    parser_run.add_argument(
        "--app-name",
        required=False,
        default=None,
        help="The CXAS App ID (projects/.../locations/.../apps/...).",
    )
    parser_run.add_argument(
        "--evaluation-id",
        required=False,
        help=(
            "The evaluation resource name "
            "(projects/.../locations/.../apps/.../evaluations/...)."
        ),
    )
    parser_run.add_argument(
        "--modality",
        choices=["text", "audio"],
        default=None,
        help="Evaluation execution modality (text or audio). Defaults to text.",
    )
    parser_run.add_argument(
        "--display-name-prefix",
        required=False,
        help="Run all tests whose display name starts with this string.",
    )
    parser_run.add_argument(
        "--tags",
        nargs="+",
        default=[],
        help=(
            "Space-separated list of tags. Runs tests "
            "containing any of these tags."
        ),
    )
    parser_run.add_argument(
        "--wait",
        action="store_true",
        help=(
            "Wait for evaluation to complete and return exit code 0 "
            "on pass or 1 on fail."
        ),
    )
    parser_run.add_argument(
        "--filter-auto-metrics",
        action="store_true",
        help=(
            "Filter out automated metrics (semantic similarity, "
            "hallucination) and only evaluate custom expectations."
        ),
    )
    parser_run.add_argument(
        "--golden-run-method",
        choices=["STABLE", "NAIVE"],
        default="STABLE",
        help=(
            "Method used to replay golden tests (STABLE or NAIVE). "
            "Defaults to STABLE."
        ),
    )
    parser_run.add_argument(
        "--eval-type",
        choices=["goldens", "scenarios", "all"],
        default=None,
        help=(
            "Run a specific type of evaluation ('goldens', 'scenarios', 'all')."
        ),
    )
    parser_run.add_argument(
        "--runs",
        type=int,
        default=1,
        help="Number of evaluation runs to execute for k-of-N reconciliation.",
    )
    parser_run.add_argument(
        "--run-count",
        type=int,
        default=None,
        help="Alias for --runs.",
    )
    parser_run.add_argument(
        "--min-run-passes",
        type=int,
        default=None,
        help="Minimum passing runs per evaluation for k-of-N voting.",
    )
    parser_run.add_argument(
        "--min-pass-rate",
        type=float,
        default=None,
        help="Minimum fraction of evaluations (0.0-1.0) that must pass; fails closed if 0 run.",
    )
    add_snapshot_args(parser_run)
    _add_target_args(parser_run)

    parser_run.set_defaults(func=run_eval)

    # Parser for 'run-session'
    parser_run_session = subparsers.add_parser(
        "run-session",
        help="Start an interactive text session with the agent.",
    )
    parser_run_session.add_argument(
        "modality",
        choices=["text"],
        help="Modality of the session.",
    )
    parser_run_session.add_argument(
        "app_name",
        help="The app name (projects/.../locations/.../apps/...).",
    )
    parser_run_session.add_argument(
        "--use-tool-fakes",
        action="store_true",
        default=False,
        help="Use fake tools for the session if available.",
    )
    parser_run_session.set_defaults(func=run_session)

    # Parser for 'ci-test'
    parser_ci_test = subparsers.add_parser(
        "ci-test", help="Runs standard integration tests on a temporary agent."
    )
    parser_ci_test.add_argument(
        "--app-dir",
        default=None,
        help=(
            "Path to the app directory to test. Defaults to target app_dir or "
            "current directory."
        ),
    )
    parser_ci_test.add_argument(
        "--display-name",
        help=(
            "Optional: Deterministic display name for the temp agent "
            "(e.g. [CI] PR-123). Overwrites existing."
        ),
    )
    parser_ci_test.add_argument(
        "--env-file",
        help=(
            "Path to a specific environment JSON "
            "file to include as environment.json."
        ),
    )
    parser_ci_test.add_argument(
        "--lint",
        action="store_true",
        default=False,
        help="Run `cxas lint` pre-flight against --app-dir before pushing.",
    )
    parser_ci_test.add_argument(
        "--evals-dir",
        default=None,
        help=(
            "Optional directory of evaluation YAML files (e.g. evals/ "
            "including evals/contracts/) to sync before running."
        ),
    )
    parser_ci_test.add_argument(
        "--tags",
        nargs="+",
        default=[],
        help="Filter evaluations by tag(s) (comma- or space-separated).",
    )
    parser_ci_test.add_argument(
        "--evals-from-impact",
        default=None,
        help=(
            "Optional path to a JSON impact manifest "
            "({'affected_evaluations': [...]}) to run only affected "
            "evaluations (falls back to full suite on shared edits)."
        ),
    )
    parser_ci_test.add_argument(
        "--runs",
        type=int,
        default=1,
        help="Number of batch evaluation runs for k-of-N gating (default: 1).",
    )
    parser_ci_test.add_argument(
        "--min-run-passes",
        type=int,
        default=None,
        help="Minimum passing runs per case for k-of-N voting.",
    )
    parser_ci_test.add_argument(
        "--min-pass-rate",
        type=float,
        default=None,
        help=(
            "Minimum fraction of evaluations (0.0-1.0) that must pass; "
            "enables batch gating via summarize_and_gate_evals."
        ),
    )
    _add_project_location_args(parser_ci_test, required=False)
    add_snapshot_args(parser_ci_test)
    _add_target_args(parser_ci_test, include_allow_protected=True)
    parser_ci_test.set_defaults(func=ci_test)

    # Parser for 'delete'
    parser_delete = subparsers.add_parser(
        "delete", help="Deletes a specified agent/app."
    )
    parser_delete.add_argument(
        "--app-name",
        help=(
            "The CXAS App ID (projects/.../locations/.../apps/...). "
            "Required if --display-name not provided."
        ),
    )
    parser_delete.add_argument(
        "--display-name",
        help=(
            "The Display Name of the app to delete. "
            "Required if --app-name not provided."
        ),
    )
    _add_project_location_args(parser_delete, required=False)
    parser_delete.add_argument(
        "--force",
        action="store_true",
        help="Force delete even if there are child resources.",
    )
    _add_target_args(parser_delete, include_allow_protected=True)
    parser_delete.set_defaults(func=app_delete)

    # Parser for 'local-test'
    parser_local_test = subparsers.add_parser(
        "local-test", help="Runs the agent tests locally using Docker."
    )
    parser_local_test.add_argument(
        "--app-dir",
        default=".",
        help="Path to the app directory. Defaults to current directory.",
    )
    parser_local_test.add_argument(
        "--env-file",
        help=(
            "Path to a specific environment JSON "
            "file to include as environment.json."
        ),
    )
    _add_project_location_args(parser_local_test)
    parser_local_test.set_defaults(func=local_test)

    # Parser for 'pull'
    parser_pull = subparsers.add_parser(
        "pull", help="Export an app to a local directory."
    )
    parser_pull.add_argument(
        "app",
        nargs="?",
        default=None,
        help="App Resource Name or Display Name (optional when using --target).",
    )
    parser_pull.add_argument(
        "--target-dir",
        default=None,
        help=(
            "Directory to extract to (defaults to the --target app_dir, "
            "else '.')."
        ),
    )
    parser_pull.add_argument(
        "--app-dir-name",
        default=None,
        help=(
            "Override the top-level folder name of the exported app inside "
            "--target-dir."
        ),
    )
    parser_pull.add_argument(
        "--version-id",
        default=None,
        help=(
            "Optional. Export a specific app version instead of the live app. "
            "Can be a version display name (e.g., 'v1.0'), a bare version ID "
            "(e.g., '001'), or a full resource name "
            "(e.g., 'projects/.../locations/.../apps/.../versions/001')."
        ),
    )
    parser_pull.add_argument(
        "--overwrite",
        action="store_true",
        help=(
            "Overwrite existing target directory data with exported data. "
            "Existing resources that do not have a matching display name in "
            "the exported app will be deleted."
        ),
    )
    parser_pull.add_argument(
        "--accept-target-overrides",
        action="store_true",
        default=False,
        help=(
            "When pulling with --target, allow remote values to overwrite "
            "keys managed by overrides.app.json / app.yaml instead of "
            "preserving local tracked values."
        ),
    )
    parser_pull.add_argument(
        "--branch",
        default=None,
        help=(
            "Create and switch to a new Git branch before pulling remote "
            "Console edits (requires a clean working tree)."
        ),
    )
    _add_project_location_args(parser_pull, required=False)
    _add_target_args(parser_pull)
    parser_pull.set_defaults(func=app_pull)

    # Parser for 'push'
    parser_push = subparsers.add_parser(
        "push", help="Import local files back to CXAS."
    )
    parser_push.add_argument(
        "--app-dir",
        default=None,
        help="Local app directory (defaults to target app_dir or '.').",
    )
    parser_push.add_argument(
        "--to", help="Target App Resource Name or Display Name."
    )
    parser_push.add_argument(
        "--env-file",
        help=(
            "Path to a specific environment JSON "
            "file to include as environment.json."
        ),
    )
    parser_push.add_argument(
        "--app-name",
        help="Target App ID to explicitly push to (v1beta API).",
    )
    parser_push.add_argument(
        "--display-name",
        help="Display name for a new App if --to is not provided.",
    )
    _add_project_location_args(parser_push, required=False)
    parser_push.add_argument(
        "--create-version",
        action="store_true",
        help="Create a version after successful push.",
    )
    parser_push.add_argument(
        "--version-name",
        help=(
            "Display name for the created version (used with --create-version)."
        ),
    )
    parser_push.add_argument(
        "--version-description",
        help="Description for the created version.",
    )
    parser_push.add_argument(
        "--overwrite",
        action="store_true",
        help=(
            "Overwrite existing data with imported data. Existing resources "
            "that do not have a matching display name in the imported app "
            "will be deleted"
        ),
    )
    attach_hot_patch_args(parser_push)
    parser_push.add_argument(
        "--with-lock",
        action="store_true",
        default=False,
        help=(
            "Atomically unlock -> push -> re-lock the target app (always "
            "re-locks even if the push fails)."
        ),
    )
    parser_push.add_argument(
        "--on-console-diff",
        choices=["fail", "warn", "overwrite"],
        default="warn",
        help=(
            "How to handle out-of-band CES edits detected since cxas.last_push "
            "(fail, warn, or overwrite). Defaults to warn."
        ),
    )
    parser_push.add_argument(
        "--fail-if-version-exists",
        action="store_true",
        default=False,
        help=(
            "Fail before pushing if --version-name already exists on the app, "
            "or if CES deduplicates version creation on an unchanged draft."
        ),
    )
    _add_target_args(parser_push, include_allow_protected=True)
    parser_push.set_defaults(func=app_push)

    # Parser for 'lint'
    parser_lint = subparsers.add_parser(
        "lint",
        help="Lint an app directory for best practices and structural issues.",
    )
    parser_lint.add_argument(
        "--app-dir",
        default=".",
        help="Path to the app directory to lint (default: current directory).",
    )
    parser_lint.add_argument(
        "--env-file",
        default=None,
        help=(
            "Optional: Path to an environment JSON file to validate '$env_var' "
            "placeholders against."
        ),
    )
    parser_lint.add_argument(
        "--model",
        type=str,
        default=None,
        help=(
            "Target model (e.g., gemini-composite-v2, gemini-3.1-flash-live, "
            "gemini-3-flash). If omitted, inferred from app.json."
        ),
    )
    parser_lint.add_argument(
        "--model-only",
        action="store_true",
        help=(
            "Run only model-specific rules for the target model "
            "(exclude model-agnostic rules)."
        ),
    )
    parser_lint.add_argument(
        "--fix",
        action="store_true",
        help="Show fix suggestions for each issue.",
    )
    parser_lint.add_argument(
        "--only",
        choices=[
            "instructions",
            "callbacks",
            "tools",
            "evals",
            "config",
            "structure",
            "schema",
        ],
        help="Only run a specific linter category.",
    )
    parser_lint.add_argument(
        "--rule",
        type=str,
        help="Run specific rules only (comma-separated IDs, e.g. I003,C005).",
    )
    parser_lint.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        help="Output results as JSON.",
    )
    parser_lint.add_argument(
        "--list-rules",
        action="store_true",
        help="List all available lint rules.",
    )
    parser_lint.add_argument(
        "--validate-only",
        action="store_true",
        help="Run only structure and config rules.",
    )
    parser_lint.add_argument(
        "--agents",
        help="Only discover/lint specific agents (comma-separated list).",
    )
    parser_lint.add_argument(
        "--tools",
        help="Only discover/lint specific tools (comma-separated list).",
    )
    parser_lint.add_argument(
        "--agent",
        help="Validate a single agent directory against CES schema.",
    )
    parser_lint.add_argument(
        "--tool",
        help="Validate a single tool directory against CES schema.",
    )
    parser_lint.add_argument(
        "--toolset",
        help="Validate a single toolset directory against CES schema.",
    )
    parser_lint.add_argument(
        "--guardrail",
        help="Validate a single guardrail directory against CES schema.",
    )
    parser_lint.add_argument(
        "--evaluation",
        help="Validate a single evaluation directory against CES schema.",
    )
    parser_lint.add_argument(
        "--evaluation-expectations",
        help=(
            "Validate a single evaluation expectations"
            " directory against CES schema."
        ),
    )
    parser_lint.set_defaults(func=app_lint)

    # Parser for 'llm-lint'
    parser_llm_lint = subparsers.add_parser(
        "llm-lint",
        help="Run AI-driven semantic linter on GECX sub-agent instructions.",
    )
    parser_llm_lint.add_argument(
        "--agent-dir",
        required=False,
        default=None,
        help="Path to the sub-agent directory containing instruction.txt.",
    )
    parser_llm_lint.add_argument(
        "--app-dir",
        required=False,
        default=None,
        help=(
            "Path to an app directory; iterates all sub-agents under "
            "<app-dir>/agents/* containing instruction.txt."
        ),
    )
    parser_llm_lint.add_argument(
        "--project-id",
        help="GCP Project ID (auto-detected if omitted).",
    )
    parser_llm_lint.add_argument(
        "--location",
        default=None,
        help="GCP location for Vertex AI queries (default: us-central1).",
    )
    parser_llm_lint.add_argument(
        "--model",
        default="gemini-2.5-flash",
        help="Gemini model name to use (default: gemini-2.5-flash).",
    )
    parser_llm_lint.add_argument(
        "--output",
        help="Optional path to write the markdown lint report.",
    )
    _add_target_args(parser_llm_lint)
    parser_llm_lint.set_defaults(func=llm_lint)

    # Parser for 'help'
    parser_help = subparsers.add_parser(
        "help", help="Show help for the CLI or a specific command."
    )
    parser_help.add_argument(
        "help_command",
        nargs="?",
        help="The command to show help for (e.g., lint, llm-lint, run).",
    )
    parser_help.set_defaults(func=cmd_help)

    # Parser for 'init'
    parser_init = subparsers.add_parser(
        "init",
        help="Initialize a project with CXAS agent development skills "
        "(.agents, .claude, .gemini, AGENTS.md, etc.).",
    )
    parser_init.add_argument(
        "--target-dir",
        default=".",
        help="Directory to install skills into (default: current directory).",
    )
    parser_init.add_argument(
        "--force",
        action="store_true",
        help="Overwrite existing files without prompting.",
    )
    parser_init.set_defaults(func=app_init)

    # Parser for 'create'
    parser_create = subparsers.add_parser("create", help="Create a new app.")
    parser_create.add_argument("name", help="Display name of the new app.")
    parser_create.add_argument(
        "--description", help="Description for the new app."
    )
    parser_create.add_argument(
        "--app-id", help="Optional specific app_id to use."
    )
    _add_project_location_args(parser_create)
    parser_create.set_defaults(func=app_create)

    # Parser for 'branch'
    parser_branch = subparsers.add_parser(
        "branch", help="Branch an app (pull -> create -> push)."
    )
    parser_branch.add_argument(
        "source", help="Source App Resource Name or Display Name."
    )
    parser_branch.add_argument(
        "--new-name", required=True, help="Display name of the new branch app."
    )
    parser_branch.add_argument(
        "--env-file",
        default=None,
        help=(
            "Optional: Path to a specific environment JSON file to include "
            "as environment.json when pushing the branched app."
        ),
    )
    _add_project_location_args(parser_branch)
    parser_branch.set_defaults(func=app_branch)

    # Subparsers for 'apps'
    parser_apps = subparsers.add_parser("apps", help="Manage apps (list, get).")
    apps_subparsers = parser_apps.add_subparsers(
        title="Apps Commands", dest="apps_command", required=True
    )

    parser_apps_list = apps_subparsers.add_parser("list", help="List all apps.")
    _add_project_location_args(parser_apps_list)
    parser_apps_list.set_defaults(func=apps_list)

    parser_apps_get = apps_subparsers.add_parser("get", help="Get app details.")
    parser_apps_get.add_argument(
        "app",
        help="App Resource Name or Display Name.",
    )
    _add_project_location_args(parser_apps_get, required=False)
    parser_apps_get.set_defaults(func=apps_get)

    # Subparsers for 'conversations'
    parser_convs = subparsers.add_parser(
        "conversations", help="Manage conversations (list, get)."
    )
    convs_subparsers = parser_convs.add_subparsers(
        title="Conversations Commands",
        dest="conversations_command",
        required=True,
    )

    parser_convs_list = convs_subparsers.add_parser(
        "list", help="List conversations for an app."
    )
    parser_convs_list.add_argument(
        "--app-name",
        required=True,
        help="The CXAS App ID (projects/.../locations/.../apps/...).",
    )
    parser_convs_list.set_defaults(func=conversations_list)

    parser_convs_get = convs_subparsers.add_parser(
        "get", help="Get conversation details."
    )
    parser_convs_get.add_argument(
        "conversation_resource_name",
        help="The conversation resource name.",
    )
    parser_convs_get.set_defaults(func=conversations_get)

    # Subparsers for 'deployments'
    parser_deps = subparsers.add_parser(
        "deployments",
        help="Manage deployments (list, create, update, promote).",
    )
    deps_subparsers = parser_deps.add_subparsers(
        title="Deployments Commands",
        dest="deployments_command",
        required=True,
    )

    parser_deps_list = deps_subparsers.add_parser(
        "list", help="List deployments for an app."
    )
    parser_deps_list.add_argument(
        "--app-name",
        required=True,
        help="The CXAS App ID (projects/.../locations/.../apps/...).",
    )
    parser_deps_list.set_defaults(func=deployments_list)

    parser_deps_create = deps_subparsers.add_parser(
        "create", help="Create a deployment."
    )
    parser_deps_create.add_argument(
        "--app-name",
        required=True,
        help="The CXAS App ID (projects/.../locations/.../apps/...).",
    )
    parser_deps_create.add_argument(
        "--deployment-id",
        required=True,
        help="Deployment ID for create_deployment.",
    )
    parser_deps_create.add_argument(
        "--version-id",
        required=False,
        help="Version ID for create_deployment.",
    )
    parser_deps_create.add_argument(
        "--version",
        required=False,
        help="Version ID for create_deployment.",
    )
    parser_deps_create.add_argument(
        "--display-name",
        required=False,
        help="Display name for the deployment.",
    )
    parser_deps_create.add_argument(
        "--channel-type",
        required=False,
        help="Channel type (e.g. API).",
    )
    parser_deps_create.add_argument(
        "--traffic-split",
        required=False,
        help=(
            "Either version or traffic split needs to be specified. Split "
            "traffic between multiple app versions by percentage, colon "
            "delimited. Traffic must sum to 100%%. Format: "
            "version_id1:traffic_percentage1,version_id2:traffic_percentage2 "
            '(e.g. "v1:90,v2:10").'
        ),
    )
    parser_deps_create.add_argument(
        "--persona-property",
        required=False,
        type=str.upper,
        choices=["CONCISE", "CHATTY"],
        help="Persona property for channel profile (e.g. CONCISE, CHATTY).",
    )
    parser_deps_create.add_argument(
        "--noise-suppression-level",
        required=False,
        type=str.lower,
        choices=["low", "moderate", "high", "very_high"],
        help="Noise suppression level for channel profile (e.g. low).",
    )
    parser_deps_create.add_argument(
        "--phone-number-type",
        required=False,
        type=str.upper,
        choices=["PSTN", "VIRTUAL"],
        help=(
            "Phone number type to provision for GOOGLE_TELEPHONY_PLATFORM "
            "deployments (PSTN or VIRTUAL)."
        ),
    )
    parser_deps_create.add_argument(
        "--country-code",
        required=False,
        type=int,
        help=(
            "ITU country calling code for PSTN phone numbers (e.g. 1 for US; "
            "defaults to 1). Requires --phone-number-type."
        ),
    )
    parser_deps_create.add_argument(
        "--telephony-region",
        required=False,
        help=(
            "GCP region to provision telephony resources in (e.g. "
            "europe-west1; defaults to deployment location). Requires "
            "--phone-number-type."
        ),
    )
    _add_project_location_args(parser_deps_create, required=False)
    parser_deps_create.set_defaults(func=deployments_create)

    parser_deps_update = deps_subparsers.add_parser(
        "update", help="Update deployment configuration and channel settings."
    )
    parser_deps_update.add_argument(
        "--app-name",
        required=True,
        help="The CXAS App ID (projects/.../locations/.../apps/...).",
    )
    parser_deps_update.add_argument(
        "--deployment-id",
        required=True,
        help="Deployment ID for update_deployment.",
    )
    parser_deps_update.add_argument(
        "--version-id",
        required=False,
        help="Version ID for update_deployment.",
    )
    parser_deps_update.add_argument(
        "--version",
        required=False,
        help="Version ID for update_deployment.",
    )
    parser_deps_update.add_argument(
        "--display-name",
        required=False,
        help="Display name for the deployment.",
    )
    parser_deps_update.add_argument(
        "--channel-type",
        required=False,
        help="Channel type (e.g. API).",
    )
    parser_deps_update.add_argument(
        "--persona-property",
        required=False,
        type=str.upper,
        choices=["CONCISE", "CHATTY"],
        help="Persona property for channel profile (e.g. CONCISE, CHATTY).",
    )
    parser_deps_update.add_argument(
        "--noise-suppression-level",
        required=False,
        type=str.lower,
        choices=["low", "moderate", "high", "very_high"],
        help="Noise suppression level for channel profile (e.g. low).",
    )
    _add_project_location_args(parser_deps_update, required=False)
    parser_deps_update.set_defaults(func=deployments_update)

    parser_deps_promote = deps_subparsers.add_parser(
        "promote", help="Promote app to live traffic."
    )
    parser_deps_promote.add_argument(
        "--app-resource-name",
        required=False,
        help="Fully qualified CXAS app resource name.",
    )
    parser_deps_promote.add_argument(
        "--app-dir",
        required=False,
        help="Path to the CXAS app directory.",
    )
    parser_deps_promote.add_argument(
        "--env-file",
        required=False,
        help=(
            "Optional: Path to a specific environment JSON file to include "
            "as environment.json during promotion push."
        ),
    )
    parser_deps_promote.add_argument(
        "--live-deployment-resource-name",
        required=False,
        help="Fully qualified live deployment resource name.",
    )
    parser_deps_promote.add_argument(
        "--app-name",
        required=False,
        help="The CXAS App ID.",
    )
    parser_deps_promote.add_argument(
        "--deployment-id",
        required=False,
        help="Deployment ID.",
    )
    parser_deps_promote.add_argument(
        "--version",
        required=False,
        help="Version ID to promote.",
    )
    parser_deps_promote.add_argument(
        "--traffic-split",
        required=False,
        help=(
            "Either version or traffic split needs to be specified. Split "
            "traffic between multiple app versions by percentage, colon "
            "delimited. Traffic must sum to 100%%. Format: "
            "version_id1:traffic_percentage1,version_id2:traffic_percentage2 "
            '(e.g. "v1:90,v2:10").'
        ),
    )
    _add_project_location_args(parser_deps_promote, required=False)
    _add_target_args(parser_deps_promote, include_allow_protected=True)
    parser_deps_promote.set_defaults(func=deployments_promote)

    # Subparsers for 'local'
    parser_local = subparsers.add_parser(
        "local", help="Local workspace operations."
    )
    local_subparsers = parser_local.add_subparsers(
        title="Local Commands", dest="local_command", required=True
    )

    parser_local_create = local_subparsers.add_parser(
        "create", help="Create local templates for CXAS components."
    )
    local_create_subparsers = parser_local_create.add_subparsers(
        title="Create Local Commands",
        dest="create_local_command",
        required=True,
    )

    parser_local_create_agent = local_create_subparsers.add_parser(
        "agent", help="Create local agent template."
    )
    parser_local_create_agent.add_argument(
        "name", help="Display name of the agent."
    )
    parser_local_create_agent.add_argument(
        "--app-dir", default=".", help="App directory."
    )
    parser_local_create_agent.set_defaults(func=handle_local_create)

    parser_local_create_tool = local_create_subparsers.add_parser(
        "tool", help="Create local tool template."
    )
    parser_local_create_tool.add_argument(
        "name", help="Display name of the tool."
    )
    parser_local_create_tool.add_argument(
        "tool_type", nargs="?", help="Type of tool (e.g., PYTHON)."
    )
    parser_local_create_tool.add_argument(
        "--add-to-agent", nargs="?", help="Agent to add the tool to."
    )
    parser_local_create_tool.add_argument(
        "--app-dir", default=".", help="App directory."
    )
    parser_local_create_tool.set_defaults(func=handle_local_create)

    parser_local_create_guardrail = local_create_subparsers.add_parser(
        "guardrail", help="Create local guardrail template."
    )
    parser_local_create_guardrail.add_argument(
        "name", help="Display name of the guardrail."
    )
    parser_local_create_guardrail.add_argument(
        "guardrail_type",
        nargs="?",
        default="llm_policy",
        help="Type of guardrail (default: llm_policy).",
    )
    parser_local_create_guardrail.add_argument(
        "--app-dir", default=".", help="App directory."
    )
    parser_local_create_guardrail.set_defaults(func=handle_local_create)

    # Subparsers for 'versions'
    parser_versions = subparsers.add_parser(
        "versions", help="Manage CXAS app versions (list, create, compare)."
    )
    versions_subparsers = parser_versions.add_subparsers(
        title="Versions Commands", dest="versions_command", required=True
    )

    parser_versions_list = versions_subparsers.add_parser(
        "list", help="List all deployed versions of an app."
    )
    parser_versions_list.add_argument(
        "--app-name",
        required=True,
        help="The CXAS App ID (projects/.../locations/.../apps/...).",
    )
    _add_project_location_args(parser_versions_list, required=False)
    parser_versions_list.set_defaults(func=app_versions_list)

    parser_versions_create = versions_subparsers.add_parser(
        "create", help="Create a new version snapshot of an app."
    )
    parser_versions_create.add_argument(
        "--app-name",
        required=True,
        help="The CXAS App ID (projects/.../locations/.../apps/...).",
    )
    parser_versions_create.add_argument(
        "--display-name",
        "-n",
        help="Display name for the version (default: auto-generated timestamp).",
    )
    parser_versions_create.add_argument(
        "--description",
        "-d",
        default="",
        help="Description for the version.",
    )
    parser_versions_create.add_argument(
        "--json",
        action="store_true",
        help="Output result as JSON.",
    )
    _add_project_location_args(parser_versions_create, required=False)
    parser_versions_create.set_defaults(func=app_versions_create)

    parser_versions_compare = versions_subparsers.add_parser(
        "compare",
        help="Compare two app versions and generate a human-readable diff.",
    )
    parser_versions_compare.add_argument(
        "--app-name",
        required=True,
        help="The CXAS App ID (projects/.../locations/.../apps/...).",
    )
    parser_versions_compare.add_argument(
        "--source",
        required=True,
        help="Source version ID (e.g., UUID).",
    )
    parser_versions_compare.add_argument(
        "--target",
        required=True,
        help="Target version ID (e.g., UUID).",
    )
    parser_versions_compare.add_argument(
        "--output",
        help="Optional path to save the Markdown/HTML comparison report.",
    )
    parser_versions_compare.add_argument(
        "--verbose",
        "-v",
        action="store_true",
        help=(
            "Print detailed line-by-line diff directly to the console using "
            "rich formatting."
        ),
    )
    parser_versions_compare.add_argument(
        "--web",
        action="store_true",
        help=(
            "Force generate a self-contained interactive HTML diff report "
            "instead of console text."
        ),
    )
    _add_project_location_args(parser_versions_compare, required=False)
    parser_versions_compare.set_defaults(func=app_versions_compare)

    # Subparsers for 'tools', 'callbacks', and 'variables'
    register_resources_subparsers(subparsers)

    # Subparsers for 'insights'
    parser_insights = subparsers.add_parser(
        "insights",
        help="Perform high-level CXAS Insights and Quality AI operations.",
        formatter_class=argparse.RawTextHelpFormatter,
    )
    populate_insights_parser(parser_insights)

    # Subparsers for 'trace' — observability/debugging for past conversations.
    register_trace_subparser(subparsers)

    # Subparsers for 'arc' — the CX Agent Studio AI assistant.
    register_arc_subparser(subparsers)

    # Subparser for 'watch' — live differential hot-patching on file save.
    register_hot_patch_subparsers(subparsers)

    # Subparsers for 'target' — runtime environment targets.
    register_target_subparser(subparsers)

    # Subparsers for 'app-lock', 'app-unlock', 'app-lock-status', and 'rollback'.
    register_lock_subparsers(subparsers)

    # Subparsers for 'workspace' — ephemeral GitOps workspaces.
    register_workspace_subparser(subparsers)

    # Subparsers for 'redaction' — verify logging redaction against a policy.
    register_redaction_subparser(subparsers)
    return parser


def main() -> None:
    parser = get_parser()
    args = parser.parse_args()

    if getattr(args, "oauth_token", None):
        os.environ["CXAS_OAUTH_TOKEN"] = args.oauth_token

    # Configure logging
    log_level = logging.INFO
    logging.basicConfig(
        level=log_level,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    )

    if hasattr(args, "func"):
        args.func(args)
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
