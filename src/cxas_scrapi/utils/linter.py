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


"""CXAS Agent Linter — framework, configuration, and runner.

File discovery lives in :mod:`cxas_scrapi.utils.lint_discovery`.

Rule-based linting engine for validating CXAS agent apps against best
practices and structural requirements.  Inspired by pylint/ruff: rules
are first-class objects with IDs, configurable severity, per-file
overrides, and decorator-based auto-registration.

Configuration lives in ``cxaslint.yaml``.
"""

import fnmatch
import json
import sys
import tempfile
import typing
from abc import ABC, abstractmethod
from collections import defaultdict
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path, PurePosixPath

import yaml

from cxas_scrapi.utils.feature_flags import is_profiles_enabled
from cxas_scrapi.utils.lint_context import (
    CES_PLATFORM_SYSTEM_TOOLS,
    RESOURCE_CATEGORIES,
    LintContext,
    ToolsetResolution,
    ToolsetValidationBehavior,
    as_list,
    build_agent_graph,
    collect_known_tool_names,
    configured_model,
    dir_name_to_display,
    extract_variable_schema,
    get_toolset_tools,
    scan_category_manifests,
)
from cxas_scrapi.utils.lint_discovery import Discovery
from cxas_scrapi.utils.yaml_utils import load_config_dict

__all__ = [
    "CES_PLATFORM_SYSTEM_TOOLS",
    "SINGLE_RESOURCE_RULES",
    "Discovery",
    "LintConfig",
    "LintContext",
    "LintReport",
    "LintResult",
    "Rule",
    "RuleRegistry",
    "Severity",
    "ToolsetResolution",
    "ToolsetValidationBehavior",
    "as_list",
    "build_context",
    "build_registry",
    "get_registered_rules",
    "get_toolset_tools",
    "reset_registry",
    "rule",
    "run_rules",
]


# ── Severity ─────────────────────────────────────────────────────────────


class Severity(Enum):
    ERROR = "error"
    WARNING = "warning"
    INFO = "info"
    OFF = "off"

    @classmethod
    def from_str(cls, s: typing.Any) -> "Severity":
        # YAML parses bare ``off`` as boolean False
        if isinstance(s, bool):
            return cls.OFF if not s else cls.ERROR
        return cls(str(s).lower())


# ── Lint Result ──────────────────────────────────────────────────────────


@dataclass
class LintResult:
    file: str
    rule_id: str
    severity: Severity
    message: str
    line: int | None = None
    fix_suggestion: str = ""

    def __str__(self) -> typing.Any:
        prefix = {"error": "E", "warning": "W", "info": "I"}[
            self.severity.value
        ]
        loc = self.file
        if self.line:
            loc += f":{self.line}"
        return f"  [{prefix}] {loc} [{self.rule_id}] {self.message}"

    def to_dict(self) -> dict:
        return {
            "file": self.file,
            "line": self.line,
            "severity": self.severity.value,
            "rule_id": self.rule_id,
            "message": self.message,
            "fix_suggestion": self.fix_suggestion,
        }


# ── Lint Report ──────────────────────────────────────────────────────────


@dataclass
class LintReport:
    results: list = field(default_factory=list)

    @property
    def errors(self) -> typing.Any:
        return [r for r in self.results if r.severity == Severity.ERROR]

    @property
    def warnings(self) -> typing.Any:
        return [r for r in self.results if r.severity == Severity.WARNING]

    def add(self, result: LintResult) -> None:
        self.results.append(result)

    def add_all(self, results: list) -> None:
        self.results.extend(results)

    def print_summary(self, show_fixes: typing.Any = False) -> None:
        if not self.results:
            print("\n  All checks passed.")
            return

        for r in sorted(self.results, key=lambda x: (x.severity.value, x.file)):
            print(str(r))
            if show_fixes and r.fix_suggestion:
                print(f"         Fix: {r.fix_suggestion}")

        info_count = len(self.results) - len(self.errors) - len(self.warnings)
        print(
            f"\n  {len(self.errors)} error(s), "
            f"{len(self.warnings)} warning(s), "
            f"{info_count} info"
        )

    def to_json(self) -> str:
        return json.dumps([r.to_dict() for r in self.results], indent=2)

    def print_report(
        self, json_output: bool = False, show_fixes: bool = False
    ) -> None:
        """Print lint results without exiting."""
        if json_output:
            print(self.to_json())
        else:
            print("\n" + "=" * 60)
            print("LINT RESULTS")
            print("=" * 60)
            self.print_summary(show_fixes=show_fixes)

            if self.errors:
                print(f"\nLint FAILED with {len(self.errors)} error(s).")
            else:
                print("\nLint PASSED (no errors).")

    def print_and_exit(
        self, json_output: bool = False, show_fixes: bool = False
    ) -> None:
        """Print results and exit with code 1 if errors, 0 otherwise."""
        self.print_report(json_output=json_output, show_fixes=show_fixes)
        sys.exit(1 if self.errors else 0)


# ── Rule Base Class ──────────────────────────────────────────────────────


class Rule(ABC):
    """Base class for all lint rules.

    Each rule has:
    - id: unique identifier (e.g., "I001")
    - name: human-readable name
    - description: what the rule checks
    - default_severity: severity when not overridden by config
    - category: set by the @rule decorator
    - target: which file type this rule operates on (used by the
      ``structure`` category to dispatch rules to the right files).
      Values: ``"app_config"``, ``"instruction"``, ``"agent_config"``.
      Rules that don't set ``target`` receive the default files for
      their category.
    - models: optional list of model names/patterns this rule applies to.
      If None or empty, the rule is model-agnostic and applies to all models.
    """

    id: str = ""
    name: str = ""
    description: str = ""
    default_severity: Severity = Severity.WARNING
    category: str = ""
    target: str = ""
    models: list[str] | None = None
    experimental: bool = False

    def is_applicable_for_model(self, model: str | None) -> bool:
        """Check if this rule is applicable for the given model.

        If `models` is None or empty, the rule is model-agnostic and
        applies to all models.
        If `models` is specified, it returns True only if `model` is
        provided and exactly matches one of the specified models
        (case-insensitive).
        """
        if not self.models:
            return True
        if not model:
            return False
        model_lower = model.strip().lower()
        return any(
            target.strip().lower() == model_lower for target in self.models
        )

    @abstractmethod
    def check(
        self, file_path: Path, content: str, context: "LintContext"
    ) -> list[LintResult]:
        """Run this rule against a file. Returns list of LintResults."""
        ...

    def make_result(
        self,
        file: str,
        message: str,
        severity: Severity | None = None,
        line: int | None = None,
        fix: str = "",
    ) -> LintResult:
        return LintResult(
            file=file,
            rule_id=self.id,
            severity=severity or self.default_severity,
            message=message,
            line=line,
            fix_suggestion=fix,
        )


# ── Decorator-Based Auto-Registration ───────────────────────────────────

_RULE_REGISTRY: dict[str, list[Rule]] = defaultdict(list)
# Dedup key is (rule_id, category, target) so the same id may register across
# multiple categories or targets (e.g. C019 on callbacks, tools, python_lib)
# while repeated imports of the same rule still no-op.
_REGISTERED_IDS: set[tuple[str, str, str]] = set()


def rule(
    category: str,
    models: list[str] | str | None = None,
) -> typing.Any:
    """Class decorator that auto-registers a Rule into its category.

    Duplicate ``(rule_id, category, target)`` tuples are silently ignored so
    that repeated imports (or test-time ``@rule`` usage) never produce
    duplicates. The same ``rule_id`` MAY register under different
    categories or targets — useful for cross-surface rules.

    Usage::

        @rule("config")
        class InvalidJson(Rule):
            id = "A001"
            ...

        @rule("instructions", models=["gemini-composite-v1"])
        class CompositeSpecificRule(Rule):
            id = "C001"
            ...
    """

    def decorator(cls) -> typing.Any:  # noqa: ANN001
        cls.category = category
        if models is not None:
            cls.models = [models] if isinstance(models, str) else list(models)
        elif isinstance(getattr(cls, "models", None), str):
            cls.models = [cls.models]
        instance = cls()
        key = (instance.id, category, instance.target)
        if key not in _REGISTERED_IDS:
            _REGISTERED_IDS.add(key)
            _RULE_REGISTRY[category].append(instance)
        return cls

    return decorator


def _is_rule_active(rule_obj: Rule) -> bool:
    """Return True when a rule is active under current feature flags."""
    return not rule_obj.experimental or is_profiles_enabled()


def get_registered_rules() -> dict[str, list[Rule]]:
    """Return all active auto-registered rules, keyed by category."""
    return {
        cat: active
        for cat, rules in _RULE_REGISTRY.items()
        if (active := [r for r in rules if _is_rule_active(r)])
    }


def reset_registry() -> None:
    """Clear all registered rules.  Use in tests to get a clean state."""
    _RULE_REGISTRY.clear()
    _REGISTERED_IDS.clear()


# ── Rule Registry ────────────────────────────────────────────────────────


class RuleRegistry:
    """Holds all registered rules and applies config overrides.

    Internally keyed by ``(rule_id, category, target)`` so the same id may
    appear under multiple categories or dispatch targets. ``get(rule_id)``
    returns the first match by id for back-compat with callers that expect
    unique ids (V001-V007 single-resource validation).
    """

    def __init__(self) -> None:
        self._rules: dict[tuple[str, str, str], Rule] = {}

    def register(self, rule_obj: Rule) -> None:
        self._rules[(rule_obj.id, rule_obj.category, rule_obj.target)] = (
            rule_obj
        )

    def register_all(self, rules: list[Rule]) -> None:
        for r in rules:
            self.register(r)

    def get(self, rule_id: str) -> Rule | None:
        for (rid, _cat, _target), r in self._rules.items():
            if rid == rule_id and _is_rule_active(r):
                return r
        return None

    def all_rules(self) -> list[Rule]:
        return [
            r
            for r in sorted(
                self._rules.values(),
                key=lambda r: (r.id, r.category, r.target),
            )
            if _is_rule_active(r)
        ]

    def rules_for_category(self, category: str) -> list[Rule]:
        return [r for r in self.all_rules() if r.category == category]

    def rules_for_model(
        self, model: str, model_only: bool = False
    ) -> list[Rule]:
        """Return rules applicable to a specific model.

        If `model_only` is True, returns only rules that are specific to
        that model (i.e. rules with non-empty `models` that match).
        If `model_only` is False, returns all rules applicable to that model
        (including model-agnostic rules).
        """
        if model_only:
            return [
                r
                for r in self.all_rules()
                if r.models and r.is_applicable_for_model(model)
            ]
        return [r for r in self.all_rules() if r.is_applicable_for_model(model)]

    def _select_listed_rules(
        self, model: str | None, model_only: bool
    ) -> list[Rule]:
        if model:
            rules = self.rules_for_model(model, model_only=model_only)
        elif model_only:
            rules = [r for r in self.all_rules() if r.models]
        else:
            rules = self.all_rules()
        deduped: dict[tuple[str, str], Rule] = {}
        for r in rules:
            deduped.setdefault((r.id, r.category), r)
        return list(deduped.values())

    def list_rules(
        self, model: str | None = None, model_only: bool = False
    ) -> None:
        """Print all registered rules, optionally filtered by model."""
        current_cat = ""
        for r in self._select_listed_rules(model, model_only):
            if r.category != current_cat:
                current_cat = r.category
                print(f"\n  {current_cat.upper()}")
            sev = r.default_severity.value.upper()
            model_info = f" [models: {', '.join(r.models)}]" if r.models else ""
            print(
                f"    {r.id}  [{sev:7s}]{model_info}  {r.name}: {r.description}"
            )


# ── Configuration ────────────────────────────────────────────────────────


@dataclass
class LintConfig:
    """Linter configuration loaded from ``cxaslint.yaml``."""

    app_dir: str = "."
    evals_dir: str = "evals/"
    model: str | None = None
    rules: dict[str, Severity] = field(default_factory=dict)
    options: dict[str, dict] = field(default_factory=dict)
    ignore: list[str] = field(default_factory=list)
    per_file: dict[str, dict[str, str]] = field(default_factory=dict)

    @classmethod
    def find_project_root(cls, app_dir: Path, max_parents: int = 3) -> Path:
        """Find nearest ancestor lint/project config within repo/home bounds."""
        app_dir = app_dir.resolve()
        markers = ("cxaslint.yaml", "gecx-config.json")
        if (
            any((app_dir / m).is_file() for m in markers)
            or (app_dir / ".git").exists()
        ):
            return app_dir
        temp_root = Path(tempfile.gettempdir()).resolve()
        try:
            stop_dirs = {temp_root, Path.home().resolve()}
        except RuntimeError:
            stop_dirs = {temp_root}
        for parent in app_dir.parents[:max_parents]:
            if parent in stop_dirs:
                break
            if any((parent / m).is_file() for m in markers):
                return parent
            if (parent / ".git").exists():
                break
        return app_dir

    @classmethod
    def load(cls, project_root: Path) -> "LintConfig":
        config = cls()

        lint_config_path = project_root / "cxaslint.yaml"
        if lint_config_path.exists():
            with open(lint_config_path) as f:
                data = yaml.safe_load(f) or {}

            config.app_dir = data.get("app_dir", config.app_dir)
            config.evals_dir = data.get("evals_dir", config.evals_dir)
            config.model = data.get("model", config.model)

            for rule_id, severity_str in (data.get("rules") or {}).items():
                config.rules[rule_id] = Severity.from_str(severity_str)

            config.options = data.get("options") or {}
            config.ignore = data.get("ignore") or []
            config.per_file = data.get("per_file") or {}

        # Fall back to gecx-config.json for app_dir if not set by cxaslint.yaml
        if config.app_dir == ".":
            gecx_config_path = project_root / "gecx-config.json"
            if gecx_config_path.exists():
                with open(gecx_config_path) as f:
                    gecx = json.load(f)
                config.app_dir = gecx.get("app_dir", config.app_dir)

        return config

    def get_per_file_severity_override(
        self, rule_obj: Rule, file_path: str = ""
    ) -> Severity | None:
        """Return an explicit ``per_file`` severity override, or None."""
        for pattern, overrides in self.per_file.items():
            if fnmatch.fnmatch(file_path, pattern):  # noqa: SIM102
                if rule_obj.id in overrides:
                    return Severity.from_str(overrides[rule_obj.id])
        return None

    def get_severity_override(
        self, rule_obj: Rule, file_path: str = ""
    ) -> Severity | None:
        """Return an explicit configured severity override, or None."""
        per_file = self.get_per_file_severity_override(rule_obj, file_path)
        if per_file is not None:
            return per_file

        if rule_obj.id in self.rules:
            return self.rules[rule_obj.id]

        return None

    def get_severity(self, rule_obj: Rule, file_path: str = "") -> Severity:
        """Get the effective severity for a rule.

        Considers per-file overrides.
        """
        override = self.get_severity_override(rule_obj, file_path)
        if override is not None:
            return override

        return rule_obj.default_severity

    def may_apply_to_any_file(self, rule_obj: Rule) -> bool:
        """Whether a rule is on globally or configured in any ``per_file``."""
        return self.get_severity(rule_obj) != Severity.OFF or any(
            overrides and rule_obj.id in overrides
            for overrides in self.per_file.values()
        )

    def is_ignored(self, file_path: str) -> bool:
        """Check if a file matches any ignore pattern."""
        return any(fnmatch.fnmatch(file_path, p) for p in self.ignore)

    def get_options(self, rule_id: str) -> dict:
        """Get rule-specific options."""
        return self.options.get(rule_id, {})


# ── Discovery ────────────────────────────────────────────────────────────

AGENT_CONFIG_SUFFIXES: tuple[str, ...] = (".json", ".yaml", ".yml")


def find_agent_config(agent_dir: Path, name: str | None = None) -> Path | None:
    """Return the first matching config file in ``agent_dir``."""
    stem = name or agent_dir.name
    for suffix in AGENT_CONFIG_SUFFIXES:
        candidate = agent_dir / f"{stem}{suffix}"
        if candidate.is_file():
            return candidate
    return None


def load_structured_config(
    file_path: Path, content: str | None = None
) -> dict[str, typing.Any] | None:
    """Load a JSON or YAML mapping from ``file_path`` (or ``content``)."""
    try:
        text = (
            file_path.read_text(encoding="utf-8")
            if content is None
            else content
        )
        data = (
            yaml.safe_load(text)
            if file_path.suffix in (".yaml", ".yml")
            else json.loads(text)
        )
    except (json.JSONDecodeError, yaml.YAMLError, OSError):
        return None
    return data if isinstance(data, dict) else None


# ``Rule.target`` of rules dispatched once per app, on the app config file.
APP_CONFIG_TARGET = "app_config"

# Maps CLI per-resource flags to their schema rule IDs.
SINGLE_RESOURCE_RULES = {
    "agent": "V002",
    "tool": "V003",
    "toolset": "V004",
    "guardrail": "V005",
    "evaluation": "V006",
    "evaluation_expectations": "V007",
    "evaluation_datasets": "V008",
}


# ── Runner ───────────────────────────────────────────────────────────────


def build_registry() -> RuleRegistry:
    """Build the rule registry by importing all rule modules.

    Importing ``cxas_scrapi.utils.lint_rules`` triggers the ``@rule``
    decorator on every rule class, populating ``_RULE_REGISTRY``.  We
    then copy those into a ``RuleRegistry`` for config-aware lookups.
    """
    import cxas_scrapi.utils.lint_rules  # noqa: F401,PLC0415

    if is_profiles_enabled():
        import cxas_scrapi.utils.lint_rules.profiles  # noqa: F401,PLC0415

    registry = RuleRegistry()
    for _category, rules in get_registered_rules().items():
        registry.register_all(rules)
    return registry


def build_context(
    project_root: Path,
    config: LintConfig,
    discovery: Discovery,
    model_override: str | None = None,
    env_file: Path | None = None,
) -> LintContext:
    """Build the shared lint context from discovered app resources."""
    agents = discovery.discover_agents()
    tools = discovery.discover_tools()
    toolsets = discovery.discover_toolsets()
    app_root = discovery.app_root

    # Pre-populate parsed app config and category manifests once per lint run
    app_cfg_path = discovery.discover_app_config()
    parsed_app_cfg = (
        (load_config_dict(app_cfg_path) or {})
        if app_cfg_path is not None
        else {}
    )
    resource_manifests = (
        {
            cat: scan_category_manifests(app_root, cat)
            for cat in RESOURCE_CATEGORIES
        }
        if app_root is not None
        else {}
    )

    all_tool_names, bypass_tool_prefixes = collect_known_tool_names(
        tools,
        resource_manifests.get("tools", {}),
        toolsets,
        app_root,
        discovery.limit_tools,
    )

    agent_to_parents, agent_models = build_agent_graph(
        agents, resource_manifests.get("agents", {}), discovery.limit_agents
    )
    resolved_model = (
        model_override or config.model or configured_model(parsed_app_cfg)
    )

    return LintContext(
        project_root=project_root,
        app_dir=discovery.app_dir,
        evals_dir=discovery.evals_dir,
        model=resolved_model,
        agent_models=agent_models,
        all_agent_names=set(agents.keys()),
        all_agent_display_names={dir_name_to_display(name) for name in agents},
        all_tool_names=all_tool_names,
        all_tool_dirs={name: path.parent for name, path in tools.items()},
        options=config.options,
        bypass_tool_prefixes=bypass_tool_prefixes,
        app_root=app_root,
        env_file=env_file,
        agent_to_parents=agent_to_parents,
        app_config=parsed_app_cfg,
        variable_schema=extract_variable_schema(parsed_app_cfg),
        resource_manifests=resource_manifests,
    )


def _instruction_files(discovery: Discovery) -> dict[str, Path]:
    files = {
        k: v
        for k, v in discovery.discover_agents().items()
        if v.name == "instruction.txt"
    }
    global_inst = discovery.discover_global_instruction()
    if global_inst:
        files["global_instruction"] = global_inst
    return files


def _callback_files(discovery: Discovery) -> dict[str, Path]:
    return {
        f"{agent}_{cb_type}_{cb_name}": code_path
        for agent, cb_type, cb_name, code_path in (
            discovery.discover_callbacks()
        )
    }


def _config_files(discovery: Discovery) -> dict[str, Path]:
    files: dict[str, Path] = {}
    app_cfg = discovery.discover_app_config()
    if app_cfg:
        files["app"] = app_cfg
    files.update(discovery.discover_agent_configs())
    return files


def _should_run(
    rule_obj: Rule,
    categories: list[str] | None,
    specific_rules: set[str] | None,
    model_only: bool,
) -> bool:
    if not _is_rule_active(rule_obj):
        return False
    if specific_rules and rule_obj.id not in specific_rules:
        return False
    if model_only and not rule_obj.models:
        return False
    return not (categories and rule_obj.category not in categories)


@dataclass(frozen=True)
class _RuleRunner:
    """Applies rules to files, honouring ignores and severity overrides."""

    config: LintConfig
    context: LintContext
    report: LintReport

    def lint_files(self, rules: list[Rule], files: dict[str, Path]) -> None:
        """Apply ``rules`` to discovered files/directories (no-op if empty)."""
        if not rules:
            return
        for file_path in files.values():
            rel = str(file_path.relative_to(self.context.project_root))
            active_rules = rules
            if self.config.is_ignored(rel):
                # Whole-app rules still report on files that are not ignored.
                active_rules = [
                    r for r in rules if r.target == APP_CONFIG_TARGET
                ]
                if not active_rules:
                    continue
            content = ""
            if file_path.is_file():
                try:
                    content = file_path.read_text(encoding="utf-8")
                except (OSError, UnicodeDecodeError):
                    continue
            self._check_file(active_rules, file_path, rel, content)

    def _normalize_result_file(self, res_file: str) -> str:
        path = Path(res_file)
        if not path.is_absolute():
            return res_file.replace("\\", "/")
        root = self.context.project_root
        # Prefer the unresolved path so a symlinked config keeps its own name.
        if not path.is_relative_to(root):
            path, root = path.resolve(), root.resolve()
        try:
            return path.relative_to(root).as_posix()
        except ValueError:
            return res_file

    def _apply_result_overrides(
        self,
        rule_obj: Rule,
        result: LintResult,
        rel: str,
        override: Severity | None,
    ) -> bool:
        rel_posix = rel.replace("\\", "/")
        res_file = self._normalize_result_file(result.file)
        if res_file and res_file != rel_posix:
            if self.config.is_ignored(res_file):
                return False
            res_override = self.config.get_per_file_severity_override(
                rule_obj, res_file
            )
            if res_override is not None:
                override = res_override
            elif rule_obj.target == APP_CONFIG_TARGET and not (
                PurePosixPath(rel_posix).is_relative_to(res_file)
                or PurePosixPath(res_file).is_relative_to(rel_posix)
            ):
                # Whole-app rules are only dispatched on app.json, so its
                # override must not apply to findings in other files.
                override = self.config.get_severity_override(rule_obj, res_file)
        elif self.config.is_ignored(rel_posix):
            return False
        if (override or rule_obj.default_severity) == Severity.OFF:
            return False
        if override is not None:
            result.severity = override
        return True

    def _check_file(
        self, rules: list[Rule], file_path: Path, rel: str, content: str
    ) -> None:
        file_model = self.context.get_model_for_file(file_path)
        for rule_obj in rules:
            if not rule_obj.is_applicable_for_model(file_model):
                continue
            if not self.config.may_apply_to_any_file(rule_obj):
                continue
            override = self.config.get_severity_override(rule_obj, rel)
            for result in rule_obj.check(file_path, content, self.context):
                if self._apply_result_overrides(
                    rule_obj, result, rel, override
                ):
                    self.report.add(result)


def _target_files(discovery: Discovery) -> dict[str, dict[str, Path]]:
    """Files per ``Rule.target`` for target-dispatched rules."""
    files: dict[str, dict[str, Path]] = {
        APP_CONFIG_TARGET: {},
        "instruction": _instruction_files(discovery),
        "agent_config": discovery.discover_agent_configs(),
        "tool_config": discovery.discover_tool_configs(),
        "toolset_config": discovery.discover_toolsets(),
        "guardrail_config": discovery.discover_guardrails(),
        "evaluation_config": discovery.discover_evaluations(),
        "eval_expectation_config": discovery.discover_evaluation_expectations(),
        "eval_dataset_config": discovery.discover_evaluation_datasets(),
        "python_lib": discovery.discover_python_lib(),
    }
    app_cfg = discovery.discover_app_config()
    if app_cfg:
        files[APP_CONFIG_TARGET] = {"app": app_cfg}
    return files


def _lint_targets(
    target_dispatched: list[Rule], discovery: Discovery, runner: _RuleRunner
) -> None:
    """Run target-dispatched rules (structure, schema, ``target``-ed rules)."""
    files = _target_files(discovery)
    by_target: dict[str, list[Rule]] = {}
    for r in target_dispatched:
        by_target.setdefault(r.target, []).append(r)
    for target_name, rules in by_target.items():
        if target_name == "tool_config":
            # Schema rules validate whole tool dirs; the rest see the configs.
            runner.lint_files(
                [r for r in rules if r.category != "schema"], files[target_name]
            )
            runner.lint_files(
                [r for r in rules if r.category == "schema"],
                discovery.discover_tool_dirs(),
            )
        else:
            runner.lint_files(rules, files.get(target_name, {}))


def run_rules(
    registry: RuleRegistry,
    config: LintConfig,
    context: LintContext,
    discovery: Discovery,
    report: LintReport,
    categories: list[str] | None = None,
    specific_rules: set[str] | None = None,
    model_only: bool = False,
) -> None:
    """Run lint rules against discovered files."""
    runner = _RuleRunner(config, context, report)

    def get_rules(category: str) -> list[Rule]:
        return [
            r
            for r in registry.rules_for_category(category)
            if _should_run(r, categories, specific_rules, model_only)
        ]

    # Plain rules run on their category's files; ``target``-ed ones are
    # deferred to target dispatch below.
    target_dispatched: list[Rule] = []
    plain_sources: list[tuple[str, typing.Callable[[], dict[str, Path]]]] = [
        ("instructions", lambda: _instruction_files(discovery)),
        ("callbacks", lambda: _callback_files(discovery)),
        ("tools", discovery.discover_tools),
        ("evals", discovery.discover_evals),
        ("config", lambda: _config_files(discovery)),
    ]
    for category, files_fn in plain_sources:
        cat_rules = get_rules(category)
        target_dispatched.extend(r for r in cat_rules if r.target)
        plain_rules = [r for r in cat_rules if not r.target]
        if plain_rules:
            runner.lint_files(plain_rules, files_fn())

    target_dispatched.extend(get_rules("structure"))
    target_dispatched.extend(get_rules("schema"))
    if target_dispatched:
        _lint_targets(target_dispatched, discovery, runner)
