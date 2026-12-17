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


"""High-level orchestration runner for CXAS evaluations."""

import contextlib
import glob
import json
import os
import time
import typing
from collections.abc import Callable

import pandas as pd
import yaml
from google.cloud.ces_v1beta.types import RunEvaluationOperationMetadata

from cxas_scrapi.collab import snapshot_testing
from cxas_scrapi.core.evaluations import Evaluations
from cxas_scrapi.evals.callback_evals import CallbackEvals
from cxas_scrapi.evals.shadow_evals import ShadowEvals
from cxas_scrapi.evals.simulation_evals import SimulationEvals
from cxas_scrapi.evals.tool_evals import ToolEvals
from cxas_scrapi.redaction.evals import (
    check_golden_results,
    golden_redaction_expectations,
)
from cxas_scrapi.utils.eval_utils import (
    CALLBACK_RESULTS_FILENAME,
    SHADOW_RESULTS_FILENAME,
    SIM_RESULTS_FILENAME,
    TOOL_RESULTS_FILENAME,
    EvalUtils,
    add_timestamp_suffix,
)
from cxas_scrapi.utils.gemini import resolve_gemini_location
from cxas_scrapi.utils.rate_limiter import RateLimiter


def _chunked(lst: typing.Any, n: typing.Any) -> typing.Any:
    for i in range(0, len(lst), n):
        yield lst[i : i + n]


def _filter_file_list(
    files: list[str],
    filter_files: list[str] | None = None,
    exclude_files: list[str] | None = None,
) -> list[str]:
    """Applies case-insensitive basename inclusion and exclusion filters."""
    out = list(files)
    if filter_files:
        out = [
            f
            for f in out
            if any(
                pattern.lower() in os.path.basename(f).lower()
                for pattern in filter_files
            )
        ]
    if exclude_files:
        out = [
            f
            for f in out
            if not any(
                pattern.lower() in os.path.basename(f).lower()
                for pattern in exclude_files
            )
        ]
    return out


def _discover_yaml_and_extra_files(
    dir_path: str,
    extra_exts: tuple[str, ...] = (".yml", ".json"),
) -> list[str]:
    """Discovers *.yaml via glob plus additional extensions on disk."""
    files = list(glob.glob(os.path.join(dir_path, "*.yaml")))
    existing_set = set(files)
    with contextlib.suppress(OSError):
        for entry in sorted(os.listdir(dir_path)):
            if entry.lower().endswith(extra_exts):
                full_path = os.path.join(dir_path, entry)
                if full_path not in existing_set and os.path.isfile(full_path):
                    files.append(full_path)
                    existing_set.add(full_path)
    return files


@snapshot_testing.cleanup_ephemeral_snapshots
def run_all_evals(
    app_name: str,
    modality: str = "text",
    sim_user_model: str | None = None,
    eval_model: str | None = None,
    runs: int = 1,
    goldens_dir: str | None = None,
    tool_test_file: str | None = None,
    simulation_dir: str | None = None,
    shadow_dir: str | None = None,
    app_dir: str | None = None,
    output_dir: str | None = None,
    filter_files: list[str] | None = None,
    exclude_files: list[str] | None = None,
    filter_tags: list[str] | None = None,
    filter_names: list[str] | None = None,
    parallel: int = 1,
    golden_parallel: int = 1,
    golden_timeout: int = 600,
    include: list[str] | None = None,
    rate_limiter: RateLimiter | None = None,
    bg_noise_file: str | None = None,
    bg_noise_snr: float | None = None,
    burst_noise_files: list[str] | None = None,
    burst_noise_snr: float | None = None,
    use_tool_fakes: bool = False,
    timestamp: str | None = None,
    expectations_only: bool = False,
    deployment_id: str | None = None,
    skip_playback_wait: bool = False,
    single_bidi_stream: bool = False,
    progress_callback: Callable[[str, int, int], None] | None = None,
    capture_agent_audio: bool = False,
    vertex_location: str | None = None,
    naturalness: bool | dict[str, typing.Any] | None = None,
    audio_analysis: bool = False,
    trace_config_path: str | None = None,
    audio_analysis_questions_path: str | None = None,
    audio_analysis_metrics: list[str] | None = None,
    infra_retries: int = 2,
    retry_parallel: int | None = None,
    retry_cooldown: float = 60.0,
    golden_run_method: str = "STABLE",
    platform_sims: bool = False,
    sim_user_voices: list[str] | None = None,
    sim_user_tts_model: str | None = None,
    snapshot: bool = False,
    snapshot_label: str | None = None,
    gemini_location: str | None = None,
) -> typing.Any:
    """Runs all evaluations and returns aggregated results.

    This high-level orchestration function decouples execution logic from pure
    HTML report generation. `gemini_location` (with `vertex_location` as a
    backwards-compatible alias) defaults to `GOOGLE_CLOUD_LOCATION` or
    `'global'`.

    With ``snapshot=True`` the app is first frozen into a version + a personal
    ``cxas-test-snapshot-<user>`` deployment and all session-based tests run
    against it. Results always carry a ``run_context`` stamp naming the app
    version used (or "draft (unfrozen)").
    """
    from cxas_scrapi.utils.reporting import (  # noqa: PLC0415
        _load_sim_test_cases,
    )

    vertex_location = resolve_gemini_location(gemini_location, vertex_location)
    run_ctx = snapshot_testing.begin_run(
        app_name,
        snapshot=snapshot,
        label=snapshot_label,
        deployment_id=deployment_id,
    )
    deployment_id = run_ctx.deployment_id

    if audio_analysis:
        if modality == "audio":
            capture_agent_audio = True
        if naturalness is None:
            naturalness = True

    if output_dir:
        os.makedirs(output_dir, exist_ok=True)

    results = {"callback": [], "tool": [], "golden": [], "simulation": []}
    if include and "shadows" in include:
        results["shadow"] = []

    include = include or ["sims", "goldens", "tools", "callbacks"]

    # 1. Platform goldens (Trigger async)
    evaluations_to_run = []
    # Goldens that opted into redaction checks: display name -> spec.
    golden_redaction: dict[str, dict[str, typing.Any]] = {}
    if "goldens" in include:
        if not goldens_dir:
            goldens_dir = "evals/goldens/"
        if app_name and os.path.exists(goldens_dir):
            eval_client = Evaluations(app_name=app_name)
            eval_utils = EvalUtils(app_name=app_name)

            if os.path.isdir(goldens_dir):
                golden_files = glob.glob(os.path.join(goldens_dir, "*.yaml"))
                print(
                    f"Found {len(golden_files)} golden files in {goldens_dir}"
                )
            else:
                golden_files = [goldens_dir]

            golden_files = _filter_file_list(
                golden_files, filter_files, exclude_files
            )

            for gf in golden_files:
                print(f"Pushing golden file {gf}")
                golden_redaction.update(golden_redaction_expectations(gf))
                evals = eval_utils.load_golden_evals_from_yaml(gf)
                for eval_dict in evals:
                    if filter_tags:
                        tags = eval_dict.get("tags", [])
                        if not any(t in filter_tags for t in tags):
                            continue
                    if filter_names:  # noqa: SIM102
                        if eval_dict.get("displayName") not in filter_names:
                            continue
                    res = eval_client.update_evaluation(
                        evaluation=eval_dict, app_name=app_name
                    )
                    if res.name not in evaluations_to_run:
                        evaluations_to_run.append(res.name)
        elif app_name and (filter_tags or filter_names):
            eval_client = Evaluations(app_name=app_name)
            for eval_obj in eval_client.list_evaluations(app_name=app_name):
                tag_ok = not filter_tags or any(
                    t in (getattr(eval_obj, "tags", None) or [])
                    for t in filter_tags
                )
                name_ok = not filter_names or (
                    getattr(eval_obj, "display_name", None) in filter_names
                    or getattr(eval_obj, "name", None) in filter_names
                )
                if (
                    tag_ok
                    and name_ok
                    and getattr(eval_obj, "name", None)
                    and eval_obj.name not in evaluations_to_run
                ):
                    evaluations_to_run.append(eval_obj.name)

    # 2. Callback tests (and standalone Python tool unit tests)
    if "callbacks" in include:
        if not app_dir and app_name:
            app_dir = f"cxas_app/{app_name.rsplit('/', 1)[-1]}"
        callback_evals: CallbackEvals | None = None
        dfs: list[typing.Any] = []
        if app_dir and os.path.exists(app_dir):
            print(f"Running callback tests in {app_dir}")
            if progress_callback:
                progress_callback("callbacks", 0, 1)
            callback_evals = CallbackEvals()
            run_ctx.mark_ran("callback")
            df = callback_evals.test_all_callbacks_in_app_dir(app_dir=app_dir)
            dfs.append(df)
            if progress_callback:
                progress_callback("callbacks", 1, 1)

        candidate_py_dirs: list[str] = []
        if tool_test_file:
            candidate_py_dirs.append(tool_test_file)
        else:
            candidate_py_dirs.append("evals/tool_tests/")
            if app_dir:
                candidate_py_dirs.append(
                    os.path.join(app_dir, "evals", "tool_tests")
                )

        seen_py_dirs: set[str] = set()
        for py_dir in candidate_py_dirs:
            norm_dir = os.path.abspath(py_dir)
            if norm_dir in seen_py_dirs:
                continue
            has_py_tests = False
            with contextlib.suppress(OSError):
                if (
                    os.path.isfile(py_dir)
                    and os.path.basename(py_dir).startswith("test_")
                    and py_dir.endswith(".py")
                ):
                    has_py_tests = True
                else:
                    for entry in os.listdir(py_dir):
                        if entry.startswith("test_") and entry.endswith(".py"):
                            has_py_tests = True
                            break
            if not has_py_tests:
                continue
            seen_py_dirs.add(norm_dir)
            if callback_evals is None:
                callback_evals = CallbackEvals()
            py_df = callback_evals.run_python_unit_tests_in_dir(
                py_dir,
                filter_files=filter_files,
                exclude_files=exclude_files,
            )
            if isinstance(py_df, pd.DataFrame) and not py_df.empty:
                dfs.append(py_df)

        if dfs:
            combined_df = (
                dfs[0] if len(dfs) == 1 else pd.concat(dfs, ignore_index=True)
            )
            results["callback"] = combined_df.to_dict(orient="records")

    # 3. Tool tests
    if "tools" in include:
        if not tool_test_file:
            tool_test_file = "evals/tool_tests/"
        if app_name and os.path.exists(tool_test_file):
            tool_evals = ToolEvals(app_name=app_name)

            if os.path.isdir(tool_test_file):
                tool_files = glob.glob(os.path.join(tool_test_file, "*.yaml"))
                print(
                    f"Found {len(tool_files)} tool test files "
                    f"in {tool_test_file}"
                )
            else:
                tool_files = [tool_test_file]

            tool_files = _filter_file_list(
                tool_files, filter_files, exclude_files
            )

            test_cases = []
            for tf in tool_files:
                print(f"Loading tool tests from {tf}")
                cases = tool_evals.load_tool_test_cases_from_file(tf)
                if filter_tags:
                    cases = [
                        c
                        for c in cases
                        if any(
                            t in filter_tags
                            for t in (
                                c.get("tags", [])
                                if isinstance(c, dict)
                                else (getattr(c, "tags", None) or [])
                            )
                        )
                    ]
                if filter_names:
                    cases = [
                        c
                        for c in cases
                        if (
                            (
                                c.get("name")
                                or c.get("display_name")
                                or c.get("test_name")
                            )
                            if isinstance(c, dict)
                            else (
                                getattr(c, "name", None)
                                or getattr(c, "display_name", None)
                            )
                        )
                        in filter_names
                    ]
                test_cases.extend(cases)

            if test_cases:
                print(f"Running {len(test_cases)} tool tests")
                if progress_callback:
                    progress_callback("tools", 0, 1)
                run_ctx.mark_ran("tool")
                df = tool_evals.run_tool_tests(test_cases)
                results["tool"] = df.to_dict(orient="records")
                if progress_callback:
                    progress_callback("tools", 1, 1)

    # 4. Local simulations
    if "sims" in include:
        if not simulation_dir:
            simulation_dir = "evals/simulations/"
        if app_name and os.path.exists(simulation_dir):
            is_sim_file = not os.path.isdir(
                simulation_dir
            ) and simulation_dir.lower().endswith((".yaml", ".yml", ".json"))
            if is_sim_file:
                sim_files = [simulation_dir]
            else:
                sim_files = _discover_yaml_and_extra_files(simulation_dir)
            sim_files = _filter_file_list(
                sim_files, filter_files, exclude_files
            )

            if sim_files:
                sim_eval_kwargs: dict[str, typing.Any] = {
                    "app_name": app_name,
                    "rate_limiter": rate_limiter,
                    "expectations_only": expectations_only,
                    "deployment_id": deployment_id,
                    "vertex_location": vertex_location,
                    "naturalness": naturalness,
                }
                if audio_analysis:
                    sim_eval_kwargs["audio_analysis"] = audio_analysis
                if sim_user_voices:
                    sim_eval_kwargs["sim_user_voices"] = sim_user_voices
                if sim_user_tts_model is not None:
                    sim_eval_kwargs["sim_user_tts_model"] = sim_user_tts_model
                if trace_config_path:
                    sim_eval_kwargs["trace_config_path"] = trace_config_path
                if audio_analysis_questions_path:
                    sim_eval_kwargs["audio_analysis_questions_path"] = (
                        audio_analysis_questions_path
                    )
                if audio_analysis_metrics:
                    sim_eval_kwargs["audio_analysis_metrics"] = (
                        audio_analysis_metrics
                    )
                sim_evals = SimulationEvals(**sim_eval_kwargs)
                test_cases = []
                for sf in sim_files:
                    cases = _load_sim_test_cases(sf)
                    if cases:
                        if filter_tags:
                            cases = [
                                c
                                for c in cases
                                if any(
                                    t in filter_tags for t in c.get("tags", [])
                                )
                            ]
                        if filter_names:
                            cases = [
                                c
                                for c in cases
                                if c.get("name") in filter_names
                            ]
                        test_cases.extend(cases)
                if test_cases:
                    print(
                        f"Running {len(test_cases)} simulations across "
                        f"{len(sim_files)} files"
                    )
                    sim_kwargs: dict[str, typing.Any] = {}
                    if infra_retries != 2:
                        sim_kwargs["infra_retries"] = infra_retries
                    if retry_parallel is not None:
                        sim_kwargs["retry_parallel"] = retry_parallel
                    if retry_cooldown != 60.0:
                        sim_kwargs["retry_cooldown"] = retry_cooldown
                    if audio_analysis:
                        sim_kwargs["audio_analysis"] = audio_analysis
                    if platform_sims:
                        sim_kwargs["run_on_platform"] = platform_sims
                        if run_ctx.pinned_version:
                            sim_kwargs["app_version"] = run_ctx.pinned_version
                    if sim_user_voices:
                        sim_kwargs["sim_user_voices"] = sim_user_voices
                    run_ctx.mark_ran("simulation")
                    with snapshot_testing.pinned_app_version(
                        run_ctx.pinned_version if platform_sims else None
                    ):
                        sim_results = sim_evals.run_simulations(
                            test_cases,
                            runs=runs,
                            parallel=parallel,
                            sim_user_model=sim_user_model,
                            eval_model=eval_model,
                            modality=modality,
                            background_noise_file=bg_noise_file,
                            bg_noise_snr=bg_noise_snr,
                            burst_noise_files=burst_noise_files,
                            burst_noise_snr=burst_noise_snr,
                            use_tool_fakes=use_tool_fakes,
                            skip_playback_wait=skip_playback_wait,
                            single_bidi_stream=single_bidi_stream,
                            progress_callback=lambda c, t: (
                                progress_callback("simulations", c, t)
                                if progress_callback
                                else None
                            ),
                            capture_agent_audio=capture_agent_audio,
                            naturalness=naturalness,
                            **sim_kwargs,
                        )
                    results["simulation"] = sim_results
                    if output_dir:
                        cases_path = os.path.join(
                            output_dir,
                            add_timestamp_suffix("sim_cases.yaml", timestamp),
                        )
                        with open(cases_path, "w", encoding="utf-8") as f:
                            yaml.safe_dump(
                                {"evals": test_cases},
                                f,
                                sort_keys=False,
                                allow_unicode=True,
                            )

    # 4b. Shadow evaluations
    if "shadows" in include:
        if not shadow_dir:
            shadow_dir = "evals/shadows/"
        if app_name and os.path.exists(shadow_dir):
            if os.path.isdir(shadow_dir):
                # Match `ShadowEvals.load_shadow_tests_from_dir`: recurse and
                # accept both YAML extensions.
                shadow_files = sorted(
                    f
                    for ext in ("*.yaml", "*.yml")
                    for f in glob.glob(
                        os.path.join(shadow_dir, "**", ext), recursive=True
                    )
                )
            else:
                shadow_files = [shadow_dir]
            shadow_files = _filter_file_list(
                shadow_files, filter_files, exclude_files
            )
            if shadow_files:
                shadow_evals = ShadowEvals(
                    app_name=app_name,
                    rate_limiter=rate_limiter,
                    # Expectations are mandatory on every shadow case and are
                    # the pass criteria; goals are only inferred guidance.
                    expectations_only=True,
                    deployment_id=deployment_id,
                    vertex_location=vertex_location,
                    naturalness=naturalness,
                )
                shadow_cases = []
                for sf in shadow_files:
                    cases = shadow_evals.load_shadow_test_cases_from_file(sf)
                    if filter_tags:
                        cases = [
                            c
                            for c in cases
                            if any(t in filter_tags for t in c.tags)
                        ]
                    if filter_names:
                        cases = [c for c in cases if c.name in filter_names]
                    shadow_cases.extend(cases)
                if shadow_cases:
                    shadow_modality = (
                        modality if modality != "text" else "audio"
                    )
                    run_ctx.mark_ran("shadow")
                    shadow_results = shadow_evals.run_shadow_evals(
                        shadow_cases,
                        runs=runs,
                        parallel=parallel,
                        sim_user_model=sim_user_model,
                        eval_model=eval_model,
                        modality=shadow_modality,
                        background_noise_file=bg_noise_file,
                        bg_noise_snr=bg_noise_snr,
                        burst_noise_files=burst_noise_files,
                        burst_noise_snr=burst_noise_snr,
                        use_tool_fakes=use_tool_fakes,
                        skip_playback_wait=skip_playback_wait,
                        single_bidi_stream=single_bidi_stream,
                        progress_callback=lambda c, t: (
                            progress_callback("shadows", c, t)
                            if progress_callback
                            else None
                        ),
                        capture_agent_audio=capture_agent_audio,
                        naturalness=naturalness,
                        artifacts_dir=(
                            os.path.join(
                                output_dir,
                                add_timestamp_suffix(
                                    "shadow_artifacts", timestamp
                                ),
                            )
                            if output_dir
                            else None
                        ),
                    )
                    results["shadow"] = shadow_results

    # 5. Platform goldens (Run and Wait in Batches)
    if "goldens" in include and evaluations_to_run:
        print(
            f"Running {len(evaluations_to_run)} evaluations in batches of "
            f"size {golden_parallel}..."
        )
        utils = EvalUtils(app_name=app_name)

        batches = list(_chunked(evaluations_to_run, golden_parallel))
        if progress_callback:
            progress_callback("goldens", 0, len(batches))
        for idx, batch in enumerate(batches):
            print(
                f"\n  [Batch {idx + 1}/{len(batches)}] "
                f"Triggering evaluations: {batch}"
            )
            run_eval_kwargs: dict[str, typing.Any] = {
                "evaluations": batch,
                "app_name": app_name,
                "modality": modality,
                "run_count": runs,
            }
            if golden_run_method != "STABLE":
                run_eval_kwargs["golden_run_method"] = golden_run_method
            if run_ctx.pinned_version:
                run_eval_kwargs["app_version"] = run_ctx.pinned_version
            run_ctx.mark_ran("golden")
            with snapshot_testing.pinned_app_version(run_ctx.pinned_version):
                operation = eval_client.run_evaluation(**run_eval_kwargs)

            # Resolve run name
            batch_run_name = None
            print("    Waiting for evaluation run name to resolve...")
            for i in range(12):
                time.sleep(10)
                refreshed = operation._refresh(None)
                meta = RunEvaluationOperationMetadata()
                meta._pb.ParseFromString(refreshed.metadata.value)
                if meta.evaluation_run:
                    batch_run_name = meta.evaluation_run
                    print(f"    Run name resolved: {batch_run_name}")
                    break
                print(f"    Waiting... ({(i + 1) * 10}s)")

            if batch_run_name:
                print(f"    Waiting for run {batch_run_name} to complete...")
                utils.wait_for_run_and_get_results(
                    run_name=batch_run_name, timeout_seconds=golden_timeout
                )
                from cxas_scrapi.utils.reporting import (  # noqa: PLC0415
                    load_golden_results,
                )

                batch_results = load_golden_results(batch_run_name, app_name)
                results["golden"].extend(batch_results)
                if progress_callback:
                    progress_callback("goldens", idx + 1, len(batches))
            else:
                print(
                    f"    ERROR: Failed to resolve run name for batch "
                    f"{idx + 1}. Skipping."
                )
    try:
        stamp = snapshot_testing.report_finish(run_ctx)
        snapshot_testing.stamp_results(results, stamp)
        if output_dir:
            snapshot_testing.write_run_context(output_dir, stamp, timestamp)
    except Exception as e:  # noqa: BLE001
        print(f"Warning: could not stamp app version on results: {e}")

    if output_dir:
        if results.get("callback"):
            pd.DataFrame(results["callback"]).to_csv(
                os.path.join(
                    output_dir,
                    add_timestamp_suffix(CALLBACK_RESULTS_FILENAME, timestamp),
                ),
                index=False,
            )
        if results.get("tool"):
            pd.DataFrame(results["tool"]).to_csv(
                os.path.join(
                    output_dir,
                    add_timestamp_suffix(TOOL_RESULTS_FILENAME, timestamp),
                ),
                index=False,
            )
        if results.get("simulation"):
            save_path = os.path.join(
                output_dir,
                add_timestamp_suffix(SIM_RESULTS_FILENAME, timestamp),
            )
            with open(save_path, "w", encoding="utf-8") as f:
                json.dump(results["simulation"], f, indent=2)
        if results.get("shadow"):
            save_path = os.path.join(
                output_dir,
                add_timestamp_suffix(SHADOW_RESULTS_FILENAME, timestamp),
            )
            with open(save_path, "w", encoding="utf-8") as f:
                json.dump(results["shadow"], f, indent=2)
        if results.get("golden"):
            ces_save_path = os.path.join(
                output_dir,
                add_timestamp_suffix("ces_results.json", timestamp),
            )
            with open(ces_save_path, "w", encoding="utf-8") as f:
                json.dump(results["golden"], f, indent=2, default=str)

        # Golden conversations are not redacted by the platform; replay the
        # opted-in ones through the app's DLP templates.
        if golden_redaction and results["golden"]:
            print(
                f"\nChecking redaction for {len(golden_redaction)} golden "
                "eval(s) via DLP replay..."
            )
            check_golden_results(app_name, results["golden"], golden_redaction)

    return results
