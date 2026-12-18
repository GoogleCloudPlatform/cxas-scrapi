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

"""Run pytest inside a CAS-style symlink-farm layout."""

from __future__ import annotations

import os
import pathlib
import shutil
import subprocess
import sys
import tempfile

# Tests that require non-packaged repo-root directories (.agents/, docs/,
# examples/) not present in the src/+tests/ runfiles tree.
_REPO_ROOT_IGNORE_PATHS = (
    # Imports .agents/skills/cxas-agent-foundry/scripts
    "tests/cxas_scrapi/cli/test_foundry_config.py",
    # Imports .agents/skills/cxas-loss-analysis/scripts
    "tests/cxas_scrapi/evals/test_fetch_losses.py",
    # Imports .agents/skills/cxas-self-steering-agent
    "tests/cxas_scrapi/skills/test_self_steering_end_session_latch.py",
    "tests/cxas_scrapi/skills/test_self_steering_guardrail_child_agents.py",
    # Imports .agents/skills/cxas-vector-steering/scripts
    "tests/cxas_scrapi/test_vector_steering_skill.py",
    # Imports .agents/skills/cxas-custom-dashboards/scripts
    "tests/cxas_scrapi/test_custom_dashboards_skill.py",
    # CXASAsyncArtifactBuilder.__init__ creates examples/migration_artifacts
    "tests/cxas_scrapi/migration/test_artifacts_builder.py",
    "tests/cxas_scrapi/migration/test_service.py",
)

_REPO_ROOT_K_EXCLUSIONS = (
    "not test_barge_in_example_yaml_validates_turn_and_simulation_schemas",
    "and not test_existing_example_yamls_validate_with_barge_in",
    "and not test_sim_runner_load_sim_templates",
    "and not test_sample_support_agent_template_lints_clean_on_composite_v2",
    "and not test_docs_and_foundry_callback_examples_avoid_partial_kwarg",
    "and not test_arc_cli_reference_markdown_is_in_sync",
    "and not test_foundry_config_respects_cxas_env_and_fallback",
)


def materialize_symlink_farm(
    repo_root: pathlib.Path,
    blobs_dir: pathlib.Path,
    runfiles_dir: pathlib.Path,
) -> int:
    """Copy source/test files into blobs/ and symlink them into runfiles/."""
    blobs_dir.mkdir(parents=True, exist_ok=True)
    runfiles_dir.mkdir(parents=True, exist_ok=True)

    idx = 0
    for top in ("src/cxas_scrapi", "tests"):
        src_root = repo_root / top
        for path in sorted(src_root.rglob("*")):
            if (
                not path.is_file()
                or "__pycache__" in path.parts
                or path.suffix == ".pyc"
            ):
                continue
            rel = path.relative_to(repo_root)
            blob = blobs_dir / f"{idx:06d}_{path.name}"
            shutil.copy2(path, blob)
            dest = runfiles_dir / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.symlink_to(blob)
            idx += 1
    return idx


def main(argv: list[str] | None = None) -> int:
    """Build the temporary symlink farm and execute pytest inside it."""
    extra_args = list(sys.argv[1:] if argv is None else argv)
    repo_root = pathlib.Path(__file__).resolve().parent.parent

    with tempfile.TemporaryDirectory(prefix="cxas_runfiles_") as tmp:
        tmp_path = pathlib.Path(tmp)
        blobs_dir = tmp_path / "blobs"
        runfiles_dir = tmp_path / "runfiles"
        count = materialize_symlink_farm(repo_root, blobs_dir, runfiles_dir)
        print(f"Materialized {count} symlinked files into {runfiles_dir}")

        env = os.environ.copy()
        env["PYTHONPATH"] = str(runfiles_dir / "src")

        cmd = [
            sys.executable,
            "-m",
            "pytest",
            "-o",
            "asyncio_default_fixture_loop_scope=function",
            "-n",
            "auto",
        ]
        has_target = any(not arg.startswith("-") for arg in extra_args)
        if has_target:
            cmd.extend(extra_args)
        else:
            cmd.append("tests/")
            for ignore_path in _REPO_ROOT_IGNORE_PATHS:
                cmd.append(f"--ignore={ignore_path}")
            cmd.extend(["-k", " ".join(_REPO_ROOT_K_EXCLUSIONS)])
            cmd.extend(extra_args)

        result = subprocess.run(cmd, cwd=runfiles_dir, env=env, check=False)
        return result.returncode


if __name__ == "__main__":
    raise SystemExit(main())
