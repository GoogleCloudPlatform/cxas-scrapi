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

"""CXAS 2.0 Agent Foundry scaffolder and built-in linter verification gate."""

from __future__ import annotations

import ast
import json
import os
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from .dep_analyzer import LexDependencyAnalyzer
from .eval_generator import CXASEvalGenerator

if TYPE_CHECKING:
    from .models import CXASAppIR, LexBotIR


@dataclass
class LintFinding:
    """Represents a single lint validation check result."""

    rule_id: str
    severity: str
    file_path: str
    message: str


@dataclass
class LintReport:
    """Summary of built-in linter checks on the generated workspace."""

    errors: list[LintFinding] = field(default_factory=list)
    warnings: list[LintFinding] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        """Returns True when there are zero errors and zero warnings."""
        return len(self.errors) == 0 and len(self.warnings) == 0


class CXASFoundryScaffolder:
    """Emits a cxas-agent-foundry + cxas-scrapi 2.0 workspace and lints it."""

    def __init__(
        self,
        bot_ir: LexBotIR,
        app_ir: CXASAppIR,
        output_root: str,
        project_id: str = "your-gcp-project",
        location: str = "us",
        deployed_app_id: str | None = None,
    ):
        self.bot_ir = bot_ir
        self.app_ir = app_ir
        self.output_root = os.path.abspath(output_root)
        self.project_id = project_id
        self.location = location
        self.deployed_app_id = deployed_app_id
        self.workspace_dir = os.path.join(self.output_root, self.app_ir.name)
        self.cxas_app_dir = os.path.join(
            self.workspace_dir, "cxas_app", self.app_ir.name
        )

    def scaffold(self, preview_only: bool = False) -> dict[str, Any]:
        """Writes workspace files (or pre-flight preview only)."""
        os.makedirs(self.workspace_dir, exist_ok=True)
        dep_analyzer = LexDependencyAnalyzer(self.bot_ir)

        preview_html_path = os.path.join(
            self.workspace_dir, f"{self.app_ir.name}_tree_preview.html"
        )
        with open(preview_html_path, "w", encoding="utf-8") as f:
            f.write(
                dep_analyzer.render_html_preview(
                    self.app_ir.grouping_manifest, self.app_ir.variable_mapping
                )
            )

        grouping_json_path = os.path.join(
            self.workspace_dir, f"{self.app_ir.name}_grouping.json"
        )
        with open(grouping_json_path, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "app_name": self.app_ir.name,
                    "grouping_manifest": self.app_ir.grouping_manifest,
                    "variable_mapping": self.app_ir.variable_mapping,
                },
                f,
                indent=2,
            )

        ir_json_path = os.path.join(
            self.workspace_dir, f"{self.app_ir.name}_ir.json"
        )
        with open(ir_json_path, "w", encoding="utf-8") as f:
            json.dump(self.app_ir.to_scrapi_ir_bundle(self.bot_ir), f, indent=2)

        if preview_only:
            return {
                "workspace_dir": self.workspace_dir,
                "preview_html": preview_html_path,
                "grouping_json": grouping_json_path,
                "ir_json": ir_json_path,
                "preview_only": True,
            }

        gecx_cfg_path = os.path.join(self.workspace_dir, "gecx-config.json")
        with open(gecx_cfg_path, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "gcp_project_id": self.project_id,
                    "location": self.location,
                    "app_name": self.app_ir.display_name,
                    "app_dir": f"cxas_app/{self.app_ir.name}",
                    "deployed_app_id": self.deployed_app_id,
                    "model": self.app_ir.model,
                    "modality": self.app_ir.modality,
                    "architecture": self.app_ir.architecture,
                },
                f,
                indent=2,
            )

        eval_gen = CXASEvalGenerator(self.bot_ir, self.app_ir)
        with open(
            os.path.join(self.workspace_dir, "tdd.md"), "w", encoding="utf-8"
        ) as f:
            f.write(eval_gen.generate_tdd_md())
        with open(
            os.path.join(self.workspace_dir, "todo.md"), "w", encoding="utf-8"
        ) as f:
            f.write(eval_gen.generate_todo_md())

        os.makedirs(self.cxas_app_dir, exist_ok=True)
        app_json = self._build_app_json()
        with open(
            os.path.join(self.cxas_app_dir, "app.json"), "w", encoding="utf-8"
        ) as f:
            json.dump(app_json, f, indent=2)

        with open(
            os.path.join(self.cxas_app_dir, "global_instruction.txt"),
            "w",
            encoding="utf-8",
        ) as f:
            f.write(self.app_ir.global_instruction)

        for a_name, a_spec in self.app_ir.agents.items():
            agent_dir = os.path.join(self.cxas_app_dir, "agents", a_name)
            os.makedirs(agent_dir, exist_ok=True)

            with open(
                os.path.join(agent_dir, "instruction.txt"),
                "w",
                encoding="utf-8",
            ) as f:
                f.write(a_spec.instruction_xml)

            before_agent_list: list[dict[str, Any]] = []
            before_model_list: list[dict[str, Any]] = []
            for cb in a_spec.callbacks:
                cb_folder = f"{cb.hook_type}_0{cb.index}"
                cb_rel_path = (
                    f"agents/{a_name}/{cb.hook_type}/{cb_folder}/python_code.py"
                )
                cb_abs_dir = os.path.join(agent_dir, cb.hook_type, cb_folder)
                os.makedirs(cb_abs_dir, exist_ok=True)
                with open(
                    os.path.join(cb_abs_dir, "python_code.py"),
                    "w",
                    encoding="utf-8",
                ) as f:
                    f.write(cb.python_code)

                entry = {
                    "pythonCode": cb_rel_path,
                    "disabled": False,
                    "description": cb.description,
                }
                if cb.hook_type == "before_agent_callbacks":
                    before_agent_list.append(entry)
                elif cb.hook_type == "before_model_callbacks":
                    before_model_list.append(entry)

            agent_json: dict[str, Any] = {
                "name": a_spec.name,
                "displayName": a_spec.name,
                "description": a_spec.description,
                "instruction": f"agents/{a_name}/instruction.txt",
                "tools": list(a_spec.tools),
            }
            if a_spec.toolsets:
                agent_json["toolsets"] = a_spec.toolsets
            if a_spec.child_agents:
                agent_json["childAgents"] = list(a_spec.child_agents)
            if before_agent_list:
                agent_json["beforeAgentCallbacks"] = before_agent_list
            if before_model_list:
                agent_json["beforeModelCallbacks"] = before_model_list

            with open(
                os.path.join(agent_dir, f"{a_name}.json"), "w", encoding="utf-8"
            ) as f:
                json.dump(agent_json, f, indent=2)

        for t_name, t_spec in self.app_ir.tools.items():
            tool_dir = os.path.join(self.cxas_app_dir, "tools", t_name)
            py_dir = os.path.join(tool_dir, "python_function")
            os.makedirs(py_dir, exist_ok=True)

            with open(
                os.path.join(py_dir, "python_code.py"), "w", encoding="utf-8"
            ) as f:
                f.write(t_spec.python_code)

            tool_json = {
                "name": t_spec.name,
                "displayName": t_spec.display_name,
                "executionType": "SYNCHRONOUS",
                "pythonFunction": {
                    "name": t_spec.name,
                    "pythonCode": f"tools/{t_name}/python_function/python_code.py",
                    "description": t_spec.description,
                },
            }
            with open(
                os.path.join(tool_dir, f"{t_name}.json"), "w", encoding="utf-8"
            ) as f:
                json.dump(tool_json, f, indent=2)

        for ts_name, ts_spec in self.app_ir.toolsets.items():
            ts_dir = os.path.join(self.cxas_app_dir, "toolsets", ts_name)
            oa_dir = os.path.join(ts_dir, "open_api_toolset")
            os.makedirs(oa_dir, exist_ok=True)

            with open(
                os.path.join(oa_dir, "open_api_schema.yaml"),
                "w",
                encoding="utf-8",
            ) as f:
                f.write(ts_spec.openapi_yaml)

            ts_json = {
                "name": ts_spec.name,
                "displayName": ts_spec.name,
                "description": ts_spec.description,
                "executionType": "SYNCHRONOUS",
                "openApiToolset": {
                    "openApiSchema": f"toolsets/{ts_name}/open_api_toolset/open_api_schema.yaml",
                    "ignoreUnknownFields": True,
                    "apiAuthentication": {
                        "serviceAgentIdTokenAuthConfig": {},
                    },
                },
            }
            with open(
                os.path.join(ts_dir, f"{ts_name}.json"), "w", encoding="utf-8"
            ) as f:
                json.dump(ts_json, f, indent=2)

            if ts_spec.cloud_run_service_dir and ts_spec.cloud_run_files:
                cr_abs_dir = os.path.join(
                    self.workspace_dir, ts_spec.cloud_run_service_dir
                )
                os.makedirs(cr_abs_dir, exist_ok=True)
                for fname, content in ts_spec.cloud_run_files.items():
                    fpath = os.path.join(cr_abs_dir, fname)
                    with open(fpath, "w", encoding="utf-8") as f:
                        f.write(content)
                    if fname.endswith(".sh"):
                        os.chmod(fpath, 0o755)

        evals_dir = os.path.join(self.workspace_dir, "evals")
        goldens_dir = os.path.join(evals_dir, "goldens")
        sims_dir = os.path.join(evals_dir, "simulations")
        tool_tests_dir = os.path.join(evals_dir, "tool_tests")
        cb_tests_dir = os.path.join(evals_dir, "callback_tests")
        for target_dir in (
            goldens_dir,
            sims_dir,
            tool_tests_dir,
            cb_tests_dir,
        ):
            os.makedirs(target_dir, exist_ok=True)

        for g_fname, g_yaml in eval_gen.generate_goldens().items():
            with open(
                os.path.join(goldens_dir, g_fname), "w", encoding="utf-8"
            ) as f:
                f.write(g_yaml)

        with open(
            os.path.join(sims_dir, "simulations.yaml"), "w", encoding="utf-8"
        ) as f:
            f.write(eval_gen.generate_simulations_yaml())

        for tt_fname, tt_yaml in eval_gen.generate_tool_tests().items():
            with open(
                os.path.join(tool_tests_dir, tt_fname), "w", encoding="utf-8"
            ) as f:
                f.write(tt_yaml)

        for cb_rel, cb_content in eval_gen.generate_callback_tests().items():
            cb_full = os.path.join(cb_tests_dir, cb_rel)
            os.makedirs(os.path.dirname(cb_full), exist_ok=True)
            with open(cb_full, "w", encoding="utf-8") as f:
                f.write(cb_content)

        lint_report = self.lint_workspace()
        report_md_path = os.path.join(
            self.workspace_dir, f"{self.app_ir.name}_migration_report.md"
        )
        with open(report_md_path, "w", encoding="utf-8") as f:
            f.write(self._build_migration_report_md(lint_report))

        return {
            "workspace_dir": self.workspace_dir,
            "cxas_app_dir": self.cxas_app_dir,
            "preview_html": preview_html_path,
            "grouping_json": grouping_json_path,
            "ir_json": ir_json_path,
            "migration_report": report_md_path,
            "lint_passed": lint_report.passed,
            "lint_errors": len(lint_report.errors),
            "lint_warnings": len(lint_report.warnings),
        }

    def _build_app_json(self) -> dict[str, Any]:
        synth_configs: dict[str, Any] = {}
        for lang in self.app_ir.supported_language_codes:
            synth_configs[lang] = {
                "voice": (
                    f"{lang}-Chirp3-HD-Aoede"
                    if lang.startswith("en-")
                    else f"{lang}-Standard-A"
                ),
                "speakingRate": 1.0,
            }

        return {
            "name": self.app_ir.name,
            "displayName": self.app_ir.display_name,
            "description": self.app_ir.description,
            "rootAgent": "root_agent",
            "globalInstruction": "global_instruction.txt",
            "languageSettings": {
                "defaultLanguageCode": self.app_ir.default_language_code,
                "supportedLanguageCodes": self.app_ir.supported_language_codes,
                "enableMultilingualSupport": (
                    len(self.app_ir.supported_language_codes) > 1
                ),
            },
            "audioProcessingConfig": {
                "synthesizeSpeechConfigs": synth_configs,
                "inactivityTimeout": "10s",
                "bargeInConfig": {
                    "bargeInAwareness": True,
                },
            },
            "loggingSettings": {
                "redactionConfig": {
                    "enableRedaction": True,
                },
                "audioRecordingConfig": {},
                "bigqueryExportSettings": {
                    "enabled": False,
                },
                "cloudLoggingSettings": {
                    "enableCloudLogging": True,
                },
                "conversationLoggingSettings": {
                    "disableConversationLogging": False,
                },
            },
            "modelSettings": {
                "model": self.app_ir.model,
                "temperature": 1.0
                if "composite-v2" in self.app_ir.model
                else 0.2,
            },
            "evaluationSettings": {
                "goldenEvaluationToolCallBehaviour": "FAKE",
                "scenarioConversationInitiator": "USER",
            },
            "locked": False,
            "toolExecutionMode": "PARALLEL",
            "variableDeclarations": [
                {
                    "name": v["name"],
                    "description": v.get("description", ""),
                    "schema": v.get(
                        "schema",
                        {"type": "STRING", "description": "", "required": []},
                    ),
                }
                for v in self.app_ir.variable_declarations
            ],
        }

    # ------------------------------------------------------------------------
    # Built-in CXAS 2.0 Linter Engine (Enforces A/S/I/T/V/C/CV2 Rules)
    # ------------------------------------------------------------------------

    def lint_workspace(self) -> LintReport:
        """Validates the generated cxas_app/ directory against CXAS rules."""
        report = LintReport()
        app_json_path = os.path.join(self.cxas_app_dir, "app.json")
        if not os.path.isfile(app_json_path):
            report.errors.append(
                LintFinding("A000", "ERROR", app_json_path, "Missing app.json")
            )
            return report

        with open(app_json_path, encoding="utf-8") as f:
            app_data = json.load(f)

        if not app_data.get("name") or not app_data.get("displayName"):
            report.errors.append(
                LintFinding(
                    "A001",
                    "ERROR",
                    app_json_path,
                    "app.json requires both 'name' and 'displayName'.",
                )
            )

        var_decls = app_data.get("variableDeclarations") or []
        declared_vars = {v.get("name") for v in var_decls if v.get("name")} | {
            "current_date"
        }
        if len(var_decls) > 95:
            report.errors.append(
                LintFinding(
                    "V100",
                    "ERROR",
                    app_json_path,
                    f"variableDeclarations ({len(var_decls)}) exceeds 95 cap.",
                )
            )
        for var in var_decls:
            schema = var.get("schema") or {}
            if "required" not in schema or "description" not in schema:
                report.warnings.append(
                    LintFinding(
                        "V005",
                        "WARNING",
                        app_json_path,
                        f"Variable {var.get('name')} schema missing required/description.",
                    )
                )

        global_instr_path = os.path.join(
            self.cxas_app_dir,
            app_data.get("globalInstruction", "global_instruction.txt"),
        )
        global_text = ""
        if os.path.isfile(global_instr_path):
            with open(global_instr_path, encoding="utf-8") as f:
                global_text = f.read()
            if (
                "{current_date}" not in global_text
                and "{{current_date}}" not in global_text
            ):
                report.warnings.append(
                    LintFinding(
                        "I014",
                        "WARNING",
                        global_instr_path,
                        "Missing {current_date} in global_instruction.txt.",
                    )
                )
            if (
                self.app_ir.modality == "audio"
                and "composite-v2" in self.app_ir.model
                and "Affective_Delivery_and_Voice_Guidelines" not in global_text
            ):
                report.warnings.append(
                    LintFinding(
                        "CV216",
                        "WARNING",
                        global_instr_path,
                        "Missing Affective_Delivery_and_Voice_Guidelines.",
                    )
                )

        agents_root = os.path.join(self.cxas_app_dir, "agents")
        parent_counts: dict[str, int] = {}
        prohibited_i015_tags = {
            "Agent",
            "Role",
            "Persona",
            "Context",
            "Guidelines",
            "Constraints",
            "Taskflow",
            "Subtask",
            "Step",
            "Trigger",
            "Action",
            "Examples",
            "state",
            "transition",
            "transitions",
            "state_update",
            "context",
            "reasoning",
            "thought",
            "internal",
            "call_tool",
            "parameter_update",
            "variable_update",
            "voice_lock",
            "voice_output",
        }

        for a_name in sorted(os.listdir(agents_root)):
            a_dir = os.path.join(agents_root, a_name)
            if not os.path.isdir(a_dir):
                continue
            a_json_path = os.path.join(a_dir, f"{a_name}.json")
            if not os.path.isfile(a_json_path):
                report.errors.append(
                    LintFinding(
                        "A003", "ERROR", a_dir, f"Missing {a_name}.json"
                    )
                )
                continue
            with open(a_json_path, encoding="utf-8") as f:
                a_data = json.load(f)

            if a_data.get("name") != a_name or not a_data.get("displayName"):
                report.errors.append(
                    LintFinding(
                        "A003",
                        "ERROR",
                        a_json_path,
                        "Agent JSON requires matching snake_case 'name' and 'displayName'.",
                    )
                )
            expected_instr_rel = f"agents/{a_name}/instruction.txt"
            if a_data.get("instruction") != expected_instr_rel:
                report.errors.append(
                    LintFinding(
                        "A004",
                        "ERROR",
                        a_json_path,
                        f"Agent 'instruction' must be '{expected_instr_rel}'.",
                    )
                )

            for child in a_data.get("childAgents") or []:
                parent_counts[child] = parent_counts.get(child, 0) + 1
                if not os.path.isdir(os.path.join(agents_root, child)):
                    report.errors.append(
                        LintFinding(
                            "S004",
                            "ERROR",
                            a_json_path,
                            f"childAgent '{child}' directory does not exist.",
                        )
                    )

            for cb_key, expected_fn in (
                ("beforeAgentCallbacks", "before_agent_callback"),
                ("beforeModelCallbacks", "before_model_callback"),
            ):
                for cb_entry in a_data.get(cb_key) or []:
                    rel_code = cb_entry.get("pythonCode", "")
                    abs_code = os.path.join(self.cxas_app_dir, rel_code)
                    if not rel_code.startswith(
                        f"agents/{a_name}/"
                    ) or not os.path.isfile(abs_code):
                        report.errors.append(
                            LintFinding(
                                "S005",
                                "ERROR",
                                a_json_path,
                                f"Invalid callback pythonCode path: {rel_code}",
                            )
                        )
                    else:
                        with open(abs_code, encoding="utf-8") as cf:
                            cb_src = cf.read()
                        if f"def {expected_fn}(" not in cb_src:
                            report.errors.append(
                                LintFinding(
                                    "C001",
                                    "ERROR",
                                    abs_code,
                                    f"Callback missing 'def {expected_fn}(' signature.",
                                )
                            )
                        if (
                            expected_fn == "before_agent_callback"
                            and 'state.get("auth_status")' not in cb_src
                        ):
                            report.warnings.append(
                                LintFinding(
                                    "C009",
                                    "WARNING",
                                    abs_code,
                                    "before_agent_callback missing early-return guard.",
                                )
                            )

            instr_abs = os.path.join(self.cxas_app_dir, expected_instr_rel)
            if os.path.isfile(instr_abs):
                with open(instr_abs, encoding="utf-8") as inf:
                    instr_text = inf.read()

                for bad_tag in prohibited_i015_tags:
                    if re.search(
                        rf"</?{re.escape(bad_tag)}\b[^>]*>", instr_text
                    ):
                        report.errors.append(
                            LintFinding(
                                "I015",
                                "ERROR",
                                instr_abs,
                                f"Prohibited XML tag <{bad_tag}> detected.",
                            )
                        )

                for trig_match in re.finditer(
                    r"<trigger>(.*?)</trigger>", instr_text, re.DOTALL
                ):
                    trig_body = trig_match.group(1)
                    if re.search(r"\bNOT\b|!=", trig_body):
                        report.warnings.append(
                            LintFinding(
                                "I004",
                                "WARNING",
                                instr_abs,
                                f"Negative condition in <trigger>: {trig_body.strip()}",
                            )
                        )

                ref_tools = set(
                    re.findall(r"\{@TOOL:\s*([a-zA-Z0-9_]+)\s*\}", instr_text)
                )
                decl_tools = set(a_data.get("tools") or [])
                if ref_tools != decl_tools and ref_tools - {
                    "end_session"
                } != decl_tools - {"end_session"}:
                    report.errors.append(
                        LintFinding(
                            "S002",
                            "ERROR",
                            a_json_path,
                            f"Tool mismatch between instruction.txt ({sorted(ref_tools)}) and {a_name}.json ({sorted(decl_tools)}).",
                        )
                    )

                for var_m in re.finditer(r"\{([a-z_][a-z0-9_]*)\}", instr_text):
                    v_name = var_m.group(1)
                    if v_name not in declared_vars:
                        report.errors.append(
                            LintFinding(
                                "V100",
                                "ERROR",
                                instr_abs,
                                f"Undeclared variable '{{{v_name}}}' in instruction.txt.",
                            )
                        )

        for child, count in parent_counts.items():
            if count > 1:
                report.errors.append(
                    LintFinding(
                        "S007",
                        "ERROR",
                        agents_root,
                        f"Child agent '{child}' has {count} parents (max 1 allowed).",
                    )
                )

        tools_root = os.path.join(self.cxas_app_dir, "tools")
        if os.path.isdir(tools_root):
            for t_name in sorted(os.listdir(tools_root)):
                t_dir = os.path.join(tools_root, t_name)
                if not os.path.isdir(t_dir):
                    continue
                t_json_path = os.path.join(t_dir, f"{t_name}.json")
                with open(t_json_path, encoding="utf-8") as tf:
                    t_data = json.load(tf)
                expected_py_rel = (
                    f"tools/{t_name}/python_function/python_code.py"
                )
                py_fn = t_data.get("pythonFunction") or {}
                if (
                    py_fn.get("pythonCode") != expected_py_rel
                    or py_fn.get("name") != t_name
                ):
                    report.errors.append(
                        LintFinding(
                            "S006",
                            "ERROR",
                            t_json_path,
                            f"Tool JSON pythonCode/name mismatch for {t_name}.",
                        )
                    )
                py_abs = os.path.join(self.cxas_app_dir, expected_py_rel)
                with open(py_abs, encoding="utf-8") as pf:
                    py_src = pf.read()
                try:
                    tree = ast.parse(py_src)
                    fn_nodes = [
                        n
                        for n in tree.body
                        if isinstance(n, ast.FunctionDef) and n.name == t_name
                    ]
                    if not fn_nodes:
                        report.errors.append(
                            LintFinding(
                                "T001",
                                "ERROR",
                                py_abs,
                                f"Tool file must define 'def {t_name}(...)'.",
                            )
                        )
                    else:
                        fn_node = fn_nodes[0]
                        if not ast.get_docstring(fn_node):
                            report.warnings.append(
                                LintFinding(
                                    "T002",
                                    "WARNING",
                                    py_abs,
                                    f"Tool function '{t_name}' missing docstring.",
                                )
                            )
                        if fn_node.args.kwarg is not None:
                            report.errors.append(
                                LintFinding(
                                    "T004",
                                    "ERROR",
                                    py_abs,
                                    f"Tool function '{t_name}' uses prohibited **kwargs.",
                                )
                            )
                except SyntaxError as exc:
                    report.errors.append(
                        LintFinding(
                            "T000", "ERROR", py_abs, f"SyntaxError: {exc}"
                        )
                    )

        return report

    def _build_migration_report_md(self, lint_report: LintReport) -> str:
        loc = self.bot_ir.primary_locale(self.app_ir.default_language_code)
        status_badge = (
            "PASSED (0 Errors, 0 Warnings)"
            if lint_report.passed
            else f"ISSUES ({len(lint_report.errors)} Errors, {len(lint_report.warnings)} Warnings)"
        )
        notes_md = "\n".join(f"- {n}" for n in self.app_ir.migration_notes)

        return f"""# Amazon Lex to CXAS 2.0 Migration Report: `{self.app_ir.display_name}`

- **Source Bot**: `{self.bot_ir.name}` (Amazon Lex Schema v{self.bot_ir.schema_version}, Locale `{loc.locale_id}`)
- **Target CXAS App**: `cxas_app/{self.app_ir.name}`
- **Target Topology**: Multi-Agent `{self.app_ir.architecture}` (`root_agent` + {len(self.app_ir.agents) - 1} specialist sub-agents)
- **Modality & Model**: `{self.app_ir.modality}` / `{self.app_ir.model}`
- **CXAS 2.0 Linter Gate Status**: **{status_badge}**

## Consolidation & Transformation Summary
{notes_md}

## Generated Artifacts
- **Pre-Flight Topology Preview**: `{self.app_ir.name}_tree_preview.html`
- **Persistent IRBundle (`cxas-scrapi` compatible)**: `{self.app_ir.name}_ir.json`
- **Intent Grouping Manifest**: `{self.app_ir.name}_grouping.json`
- **Technical Design Document**: `tdd.md`
- **CXAS Application Bundle**: `cxas_app/{self.app_ir.name}/`
- **Cloud Run Microservice & OpenAPI 3.0 Toolset**: `cloud_run/{self.app_ir.name}_lambda_service/`
- **4-Tier Evaluation Suite**: `evals/` (`goldens/`, `simulations/`, `tool_tests/`, `callback_tests/`)
"""
