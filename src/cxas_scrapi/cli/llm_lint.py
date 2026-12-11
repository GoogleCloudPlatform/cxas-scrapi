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
"""CLI subcommand for AI-driven semantic linter on GECX instructions."""

import argparse
import ast
import json
import os
import sys
from pathlib import Path

import yaml

from cxas_scrapi.prompts import LLM_LINT_SYSTEM_PROMPT, LLM_LINT_USER_PROMPT
from cxas_scrapi.utils.gemini import GeminiGenerate
from cxas_scrapi.utils.targets import (
    TargetError,
    load_target,
    print_target_warnings,
)

# CES multi-region codes that are NOT valid Vertex AI regional endpoints.
_CES_ONLY_LOCATIONS = frozenset({"us", "eu"})


def discover_agent_callbacks(agent_dir: Path) -> list[tuple[str, Path]]:
    """Discovers all dynamic instruction callbacks for a given agent directory.

    Returns:
        A list of tuples: (callback_display_name, callback_file_path)
    """
    callbacks = []
    callback_types = [
        "before_agent_callbacks",
        "after_agent_callbacks",
        "before_model_callbacks",
        "after_model_callbacks",
        "before_tool_callbacks",
        "after_tool_callbacks",
    ]
    for cb_type in callback_types:
        cb_dir = agent_dir / cb_type
        if cb_dir.exists() and cb_dir.is_dir():
            for item in sorted(cb_dir.iterdir()):
                if item.is_dir():
                    code_file = item / "python_code.py"
                    if code_file.exists():
                        display_name = f"{cb_type}/{item.name}"
                        callbacks.append((display_name, code_file))
    return callbacks


def get_callback_output_path(base_path: Path, callback_name: str) -> Path:
    """Generates output file path for a callback's lint report."""
    clean_cb_name = callback_name.replace("/", "_")
    if base_path.suffix:
        return base_path.with_name(
            f"{base_path.stem}_{clean_cb_name}{base_path.suffix}"
        )
    return base_path.with_name(f"{base_path.name}_{clean_cb_name}.md")


def extract_dynamic_instructions(file_path: Path) -> dict[str, str]:
    """Parses Python file to extract state -> instruction dictionary mappings.

    Focuses only on top-level (module-level) constant dictionaries where the
    variable name includes "instruction" (case-insensitive).
    """
    dynamic_instructions = {}
    try:
        tree = ast.parse(file_path.read_text(encoding="utf-8"))
        for node in tree.body:
            if isinstance(node, ast.Assign) and len(node.targets) == 1:
                target = node.targets[0]
                if isinstance(target, ast.Name):
                    var_name = target.id
                    if "instruction" in var_name.lower():  # noqa: SIM102
                        if isinstance(node.value, ast.Dict):
                            keys = node.value.keys
                            values = node.value.values
                            for k, v in zip(keys, values, strict=True):
                                if isinstance(k, ast.Constant) and isinstance(  # noqa: SIM102
                                    v, ast.Constant
                                ):
                                    if isinstance(k.value, str) and isinstance(
                                        v.value, str
                                    ):
                                        dynamic_instructions[k.value] = v.value
    except Exception as e:
        print(
            f"Warning: Failed to parse AST of {file_path}: {e}", file=sys.stderr
        )
    return dynamic_instructions


def _load_structured_file(path: Path) -> dict | None:
    """Load a JSON or YAML file as a dictionary, or return None on error."""
    try:
        raw = path.read_text(encoding="utf-8")
        data = (
            yaml.safe_load(raw)
            if path.suffix in (".yaml", ".yml")
            else json.loads(raw)
        )
        return data if isinstance(data, dict) else None
    except (json.JSONDecodeError, yaml.YAMLError, OSError):
        return None


def _resolve_child_agent_label(agents_dir: Path, child_ref: str) -> str:
    """Return child agent identifier with its displayName when it differs."""
    candidates = [agents_dir / child_ref]
    normalized = child_ref.replace(" ", "_")
    if normalized != child_ref:
        candidates.append(agents_dir / normalized)

    for child_dir in candidates:
        for ext in (".json", ".yaml"):
            cfg_path = child_dir / f"{child_dir.name}{ext}"
            if not cfg_path.exists():
                continue
            cfg = _load_structured_file(cfg_path)
            if not cfg:
                continue
            display_name = cfg.get("displayName") or cfg.get("display_name")
            if (
                isinstance(display_name, str)
                and display_name
                and display_name != child_ref
            ):
                return f'{child_ref} (displayName: "{display_name}")'
            return child_ref
    return child_ref


def _collect_schema_paths(prefix: str, schema: object, out: list[str]) -> None:
    """Recursively append dotted property paths from a JSON/CES schema dict."""
    if not isinstance(schema, dict):
        return
    props = schema.get("properties")
    if not isinstance(props, dict):
        return
    for prop in sorted(props):
        full_path = f"{prefix}.{prop}"
        out.append(full_path)
        _collect_schema_paths(full_path, props[prop], out)


def build_agent_config_context(agent_dir: Path) -> str:
    """Builds a summary of declared tools, child agents, and app variables.

    Reads ``<agent_dir>/<agent_dir.name>.json`` (or ``.yaml``) for ``tools``
    and ``childAgents``, and walks up to ``app.json`` / ``app.yaml`` for
    ``variableDeclarations``. Returns an empty string when no config files
    exist so callers without config files keep the exact base prompt.
    """
    context_lines: list[str] = []

    agent_cfg_path = next(
        (
            p
            for ext in (".json", ".yaml")
            if (p := agent_dir / f"{agent_dir.name}{ext}").exists()
        ),
        None,
    )
    if agent_cfg_path is not None:
        agent_data = _load_structured_file(agent_cfg_path)
        if agent_data is not None:
            tools = agent_data.get("tools")
            if isinstance(tools, list):
                context_lines.append(
                    f"Declared Agent Tools: {', '.join(map(str, tools)) or '(none)'}"
                )
            child_agents = (
                agent_data.get("childAgents")
                if "childAgents" in agent_data
                else agent_data.get("child_agents")
            )
            if isinstance(child_agents, list):
                labels = [
                    _resolve_child_agent_label(agent_dir.parent, str(c))
                    for c in child_agents
                ]
                context_lines.append(
                    f"Declared Child Agents: {', '.join(labels) or '(none)'}"
                )

    current_dir = agent_dir.resolve()
    while current_dir != current_dir.parent:
        app_cfg_path = next(
            (
                p
                for name in ("app.json", "app.yaml")
                if (p := current_dir / name).exists()
            ),
            None,
        )
        if app_cfg_path is not None:
            app_data = _load_structured_file(app_cfg_path)
            if app_data is not None:
                var_decls = (
                    app_data.get("variableDeclarations")
                    if "variableDeclarations" in app_data
                    else app_data.get("variable_declarations")
                )
                if isinstance(var_decls, list):
                    var_names: list[str] = []
                    for decl in var_decls:
                        if not isinstance(decl, dict):
                            continue
                        name = decl.get("name")
                        if not isinstance(name, str) or not name:
                            continue
                        var_names.append(name)
                        _collect_schema_paths(
                            name, decl.get("schema"), var_names
                        )
                    context_lines.append(
                        f"Declared App Variables: {', '.join(var_names) or '(none)'}"
                    )
            break
        current_dir = current_dir.parent

    if not context_lines:
        return ""

    return (
        "\n--- BEGIN AGENT CONFIG CONTEXT ---\n"
        + "\n".join(context_lines)
        + "\n--- END AGENT CONFIG CONTEXT ---\n"
    )


def resolve_gcp_credentials(
    agent_dir: Path,
    cli_project_id: str | None = None,
    cli_location: str | None = None,
) -> tuple[str, str]:
    """Resolves the GCP project ID and location using multiple fallback methods.

    Checks:
    1. Explicit CLI arguments.
    2. Standard environment variables.
    3. Walk up from agent directory to locate gecx-config.json.
    4. Root level gecx-config.json.

    Args:
        agent_dir: Path to the agent directory.
        cli_project_id: Project ID from CLI args if provided.
        cli_location: Location/region from CLI args if provided.

    Returns:
        A tuple containing (project_id, location).
    """
    project_id = cli_project_id
    location = cli_location

    # 2. Check environment variables
    if not project_id:
        project_id = os.environ.get("PROJECT_ID") or os.environ.get(
            "GOOGLE_CLOUD_PROJECT"
        )
    if not location:
        env_loc = os.environ.get("LOCATION") or os.environ.get("REGION")
        # CES multi-regions (us/eu) are not valid Vertex AI regions; ignore
        # them here so a CES-oriented LOCATION=us doesn't break llm-lint.
        if env_loc and env_loc.lower() not in _CES_ONLY_LOCATIONS:
            location = env_loc

    # 3. Search for gecx-config.json by walking up from the agent directory
    current_dir = agent_dir.resolve()
    while current_dir != current_dir.parent:
        config_path = current_dir / "gecx-config.json"
        if config_path.exists():
            try:
                with open(config_path, encoding="utf-8") as f:
                    config_data = json.load(f)
                    if not project_id:
                        project_id = config_data.get("gcp_project_id")
                    if not location:
                        cfg_loc = config_data.get("vertex_location") or (
                            config_data.get("location")
                        )
                        if (
                            isinstance(cfg_loc, str)
                            and cfg_loc.lower() not in _CES_ONLY_LOCATIONS
                        ):
                            location = cfg_loc
            except (json.JSONDecodeError, OSError) as e:
                print(
                    f"Warning: Failed to parse config at {config_path}: {e}",
                    file=sys.stderr,
                )
            break
        current_dir = current_dir.parent

    # 4. Try default fallback paths if still not resolved
    if not project_id or not location:
        # Walk up from current working directory to find root level config
        repo_root = Path.cwd()
        while repo_root != repo_root.parent:
            repo_config = repo_root / "gecx-config.json"
            if repo_config.exists():
                try:
                    with open(repo_config, encoding="utf-8") as f:
                        config_data = json.load(f)
                        if not project_id:
                            project_id = config_data.get("gcp_project_id")
                        if not location:
                            cfg_loc = config_data.get("vertex_location") or (
                                config_data.get("location")
                            )
                            if (
                                isinstance(cfg_loc, str)
                                and cfg_loc.lower() not in _CES_ONLY_LOCATIONS
                            ):
                                location = cfg_loc
                except (json.JSONDecodeError, OSError):
                    pass
                break
            repo_root = repo_root.parent

    # Standard GECX default location if still None
    if not location or location == "<YOUR_GCP_REGION>":
        location = "us-central1"

    if not project_id or project_id == "<YOUR_GCP_PROJECT_ID>":
        print(
            "Error: GCP Project ID could not be resolved. Please provide "
            "either --project-id, set PROJECT_ID environment variable, "
            "or configure gecx-config.json in your project directory.",
            file=sys.stderr,
        )
        sys.exit(1)

    return project_id, location


def _lint_single_agent(
    agent_dir_arg: str,
    *,
    project_id_arg: str | None,
    location_arg: str | None,
    model_name: str,
    output_arg: str | None,
) -> tuple[int, bool]:
    """Run LLM lint for a single agent directory.

    Returns ``(exit_code, skipped_empty)`` without calling ``sys.exit`` on
    empty ``instruction.txt`` so multi-agent sweeps can continue.
    """
    agent_path = Path(agent_dir_arg)

    if not agent_path.exists():
        print(
            f"Error: Agent directory '{agent_dir_arg}' does not exist.",
            file=sys.stderr,
        )
        return 1, False

    instruction_file = agent_path / "instruction.txt"
    if not instruction_file.exists():
        print(
            f"Error: Could not find instruction.txt in '{agent_dir_arg}'.",
            file=sys.stderr,
        )
        return 1, False

    # Search for global_instruction.txt by walking up from the agent directory
    global_instruction_content = None
    global_instruction_file = None
    current_dir = agent_path.resolve()
    while current_dir != current_dir.parent:
        p = current_dir / "global_instruction.txt"
        if p.exists():
            global_instruction_file = p
            break
        if (
            (current_dir / "app.json").exists()
            or (current_dir / "app.yaml").exists()
            or (current_dir / "gecx-config.json").exists()
        ):
            # Stop walking up once we hit app root markers
            p = current_dir / "global_instruction.txt"
            if p.exists():
                global_instruction_file = p
            break
        current_dir = current_dir.parent

    print("------------------------------------------------------------")
    print(f"LLM LINTER — Starting analysis for agent: {agent_path.name}")
    print("------------------------------------------------------------")

    # Resolve Credentials
    project_id, location = resolve_gcp_credentials(
        agent_path, project_id_arg, location_arg
    )
    print(f"GCP Project : {project_id}")
    print(f"GCP Location: {location}")
    print(f"Gemini Model: {model_name}")
    if global_instruction_file:
        print(f"Global Inst : {global_instruction_file.resolve()}")

    # Load instruction content
    try:
        with open(instruction_file, encoding="utf-8") as f:
            instruction_content = f.read()
    except OSError as e:
        print(f"Error reading instruction.txt: {e}", file=sys.stderr)
        return 1, False

    if not instruction_content.strip():
        print(
            f"Warning: instruction.txt in '{agent_dir_arg}' is empty.",
            file=sys.stderr,
        )
        return 0, True

    # Load global instruction content if found
    if global_instruction_file:
        try:
            with open(global_instruction_file, encoding="utf-8") as f:
                global_instruction_content = f.read()
        except OSError as e:
            print(
                f"Warning: Failed to read global_instruction.txt: {e}",
                file=sys.stderr,
            )

    # Initialize Gemini
    print("Initializing Gemini Client...")
    gemini_client = GeminiGenerate(
        project_id=project_id,
        location=location,
        model_name=model_name,
    )

    callbacks = discover_agent_callbacks(agent_path)
    if callbacks:
        print(
            f"Found {len(callbacks)} dynamic instruction "
            "callback(s) to analyze."
        )

    # --- Run Base Lint ---
    config_context = build_agent_config_context(agent_path)
    user_prompt = (
        LLM_LINT_USER_PROMPT.format(
            global_instruction_content=global_instruction_content or "",
            instruction_content=instruction_content,
            dynamic_instruction_content="",
        )
        + config_context
    )

    print(
        "Running semantic review for base instructions using Gemini "
        "(this may take a few seconds)..."
    )
    report = gemini_client.generate(
        prompt=user_prompt,
        system_prompt=LLM_LINT_SYSTEM_PROMPT,
    )

    if not report:
        print("Error: Failed to generate report from Gemini.", file=sys.stderr)
        return 1, False

    print("\n============================================================")
    print("LINT REPORT GENERATED (Base)")
    print("============================================================\n")
    print(report)

    # Determine base output path
    if output_arg:
        output_path = Path(output_arg)
    else:
        output_path = agent_path / "llm_lint_report.md"

    try:
        with open(output_path, "w", encoding="utf-8") as f:
            f.write(report)
        print("\n------------------------------------------------------------")
        print(f"Successfully saved base report to: {output_path}")
        print("------------------------------------------------------------")
    except OSError as e:
        print(
            f"Warning: Failed to save base report file to {output_path}: {e}",
            file=sys.stderr,
        )

    # --- Run Callback Lints ---
    for cb_display, cb_path in callbacks:
        print(f"\nAnalyzing dynamic instruction callback: {cb_display}...")

        # Attempt to extract state -> instruction dictionary mapping
        dynamic_dis = extract_dynamic_instructions(cb_path)

        if dynamic_dis:
            is_recommended_cb = cb_display.startswith("before_agent_callbacks/")
            if not is_recommended_cb:
                warning_msg = (
                    "Warning: Dynamic instructions found in "
                    f"'{cb_display}'.\n"
                    "The recommended place to include dynamic instructions "
                    "is only in 'before_agent_callbacks'. Please move "
                    "these dynamic instructions to a "
                    "'before_agent_callbacks' callback."
                )
                print(warning_msg, file=sys.stderr)

            print(
                f"Found {len(dynamic_dis)} dynamic state "
                "instruction(s) inside callback."
            )
            for state_name, state_instruction in sorted(dynamic_dis.items()):
                print(f"  - Linting state: {state_name}...")

                user_prompt = (
                    LLM_LINT_USER_PROMPT.format(
                        global_instruction_content=global_instruction_content
                        or "",
                        instruction_content=instruction_content,
                        dynamic_instruction_content=state_instruction,
                    )
                    + config_context
                )

                cb_report = gemini_client.generate(
                    prompt=user_prompt,
                    system_prompt=LLM_LINT_SYSTEM_PROMPT,
                )

                if cb_report:
                    if not is_recommended_cb:
                        warning_md = (
                            "> [!WARNING]\n"
                            "> **LINTER WARNING**: Dynamic instructions "
                            f"are declared in `{cb_display}`.\n"
                            "> The recommended place to include dynamic "
                            "instructions is only in "
                            "`before_agent_callbacks`.\n"
                            "> Please move these dynamic instructions to a "
                            "`before_agent_callbacks` callback.\n\n"
                        )
                        cb_report = warning_md + cb_report

                    # Use f"{cb_display}/{state_name}" so
                    # get_callback_output_path replaces slashes properly
                    cb_output_path = get_callback_output_path(
                        output_path, f"{cb_display}/{state_name}"
                    )
                    try:
                        with open(cb_output_path, "w", encoding="utf-8") as f:
                            f.write(cb_report)
                        print(
                            "    Successfully saved state report to: "
                            f"{cb_output_path}"
                        )
                    except OSError as e:
                        print(
                            "    Warning: Failed to save state report to "
                            f"{cb_output_path}: {e}",
                            file=sys.stderr,
                        )
                else:
                    print(
                        "    Error: Failed to generate report from Gemini "
                        f"for state: {state_name}",
                        file=sys.stderr,
                    )

    return 0, False


def llm_lint(args: argparse.Namespace) -> None:
    """Executes the main linter flow."""
    target = None
    try:
        target = load_target(getattr(args, "target", None))
    except TargetError as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)

    if target is not None:
        print_target_warnings(target.warnings)
        print(target.format_banner())
        if not getattr(args, "project_id", None) and target.target.project_id:
            args.project_id = target.target.project_id
        # Never map CES multi-regions ('us'/'eu') into Vertex AI --location;
        # only honor an explicit vertex_location from gecx-config overrides.
        if not getattr(args, "location", None):
            vloc = target.gecx_config_overrides.get("vertex_location")
            if (
                isinstance(vloc, str)
                and vloc
                and vloc.lower() not in _CES_ONLY_LOCATIONS
            ):
                args.location = vloc

    agent_dir_arg = getattr(args, "agent_dir", None)
    explicit_app_dir = getattr(args, "app_dir", None)
    app_dir_arg = explicit_app_dir
    if (
        not agent_dir_arg
        and not app_dir_arg
        and target is not None
        and target.app_dir
    ):
        app_dir_arg = str(target.app_dir)

    if not agent_dir_arg and app_dir_arg:
        candidate_dir = Path(app_dir_arg)
        if not candidate_dir.exists():
            print(
                f"Error: App directory '{app_dir_arg}' does not exist.",
                file=sys.stderr,
            )
            sys.exit(1)
        if (candidate_dir / "instruction.txt").is_file():
            agent_dir_arg = str(candidate_dir)
        elif (candidate_dir / "agents").is_dir():
            subdirs = [
                d
                for d in sorted((candidate_dir / "agents").iterdir())
                if d.is_dir() and (d / "instruction.txt").is_file()
            ]
            if not subdirs:
                print(
                    f"Error: No sub-agents with instruction.txt found under "
                    f"'{candidate_dir / 'agents'}'.",
                    file=sys.stderr,
                )
                sys.exit(1)
            if len(subdirs) == 1 and not explicit_app_dir:
                agent_dir_arg = str(subdirs[0])
            else:
                print(
                    f"Discovered {len(subdirs)} sub-agent(s) under "
                    f"{candidate_dir / 'agents'}."
                )
                # In --app-dir mode, --output names a directory: each
                # sub-agent's report goes to <output>/<agent>/llm_lint_report.md
                # (callback reports sit beside it). Without --output, reports
                # stay next to each agent's instruction.txt.
                output_root = getattr(args, "output", None)
                failed = False
                for sub_dir in subdirs:
                    sub_output = None
                    if output_root:
                        sub_output_dir = Path(output_root) / sub_dir.name
                        sub_output_dir.mkdir(parents=True, exist_ok=True)
                        sub_output = str(sub_output_dir / "llm_lint_report.md")
                    rc, _ = _lint_single_agent(
                        str(sub_dir),
                        project_id_arg=getattr(args, "project_id", None),
                        location_arg=getattr(args, "location", None),
                        model_name=getattr(args, "model", "gemini-2.5-flash"),
                        output_arg=sub_output,
                    )
                    if rc != 0:
                        failed = True
                if failed:
                    sys.exit(1)
                return

    if not agent_dir_arg:
        print(
            "Error: --agent-dir or --app-dir is required.",
            file=sys.stderr,
        )
        sys.exit(1)

    rc, skipped_empty = _lint_single_agent(
        agent_dir_arg,
        project_id_arg=getattr(args, "project_id", None),
        location_arg=getattr(args, "location", None),
        model_name=getattr(args, "model", "gemini-2.5-flash"),
        output_arg=getattr(args, "output", None),
    )
    if rc != 0:
        sys.exit(rc)
    if skipped_empty:
        sys.exit(0)
