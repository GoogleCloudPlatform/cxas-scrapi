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


"""CXAS Agent Linter — framework, configuration, discovery, and runner.

Rule-based linting engine for validating CXAS agent apps against best
practices and structural requirements.  Inspired by pylint/ruff: rules
are first-class objects with IDs, configurable severity, per-file
overrides, and decorator-based auto-registration.

Configuration lives in ``cxaslint.yaml``.
"""

import ast
import fnmatch
import json
import sys
import tempfile
import typing
import warnings
from abc import ABC, abstractmethod
from collections import defaultdict
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path

import yaml

from cxas_scrapi.utils.app_workspace import (
    _MAX_AGENT_CYCLES,  # noqa: F401
    APP_CONFIG_NAMES,
    COMPOSITE_V2_MODELS,  # noqa: F401
    CONFIG_EXTENSIONS,
    DEFAULT_ENV_FILENAME,  # noqa: F401
    FIELD_CHILD_AGENTS,
    FIELD_DISPLAY_NAME,
    FIELD_MODEL_SETTINGS,
    FIELD_OPEN_API_SCHEMA,  # noqa: F401
    FIELD_OPEN_API_TOOL,  # noqa: F401
    FIELD_OPEN_API_TOOLSET,  # noqa: F401
    FIELD_ROOT_AGENT,  # noqa: F401
    LIVE_AUDIO_MODELS,  # noqa: F401
    NON_VOICE_MODALITIES,  # noqa: F401
    VOICE_CHANNEL_TYPES,  # noqa: F401
    VOICE_MODALITIES,  # noqa: F401
    VOICE_MODELS,  # noqa: F401
    AgentGraph,  # noqa: F401
    AppWorkspace,
    LocalResource,  # noqa: F401
    ToolsetResolution,  # noqa: F401
    ToolsetValidationBehavior,
    _build_agent_ref_resolver,
    _find_cycles,  # noqa: F401
    _find_dir_config,
    _iter_subdirs,
    _load_app_config,  # noqa: F401
    _load_config_dict,
    collect_attached_guardrails,  # noqa: F401
    discover_deployment_files,  # noqa: F401
    discover_local_resources,  # noqa: F401
    discover_openapi_schema_paths,  # noqa: F401
    extract_resource_ref_candidates,  # noqa: F401
    get_field,
    get_toolset_tools,
    is_voice_app,  # noqa: F401
    match_local_resources,  # noqa: F401
    normalize_path,
    parse_config_content,  # noqa: F401
    rel_to_project,
    resolve_agent_graph,  # noqa: F401
    resolve_app_root,
    resolve_safe_app_file,  # noqa: F401
)
from cxas_scrapi.utils.env_vars import (
    ENV_VAR_PLACEHOLDER,  # noqa: F401
)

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
    - target: which file type or scope this rule operates on (used by
      target-dispatched rules such as ``structure``, ``schema``, or
      whole-app rules). Values include ``"app"``, ``"app_config"``,
      ``"instruction"``, ``"agent_config"``, ``"tool_config"``,
      ``"toolset_config"``, ``"guardrail_config"``.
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
# Dedup key is (rule_id, category) so the same id may register under
# multiple categories (e.g. V100 across callbacks/tools/evals) while
# repeated imports of the same rule still no-op.
_REGISTERED_IDS: set[tuple[str, str]] = set()


def rule(
    category: str,
    models: list[str] | str | None = None,
) -> typing.Any:
    """Class decorator that auto-registers a Rule into its category.

    Duplicate ``(rule_id, category)`` pairs are silently ignored so
    that repeated imports (or test-time ``@rule`` usage) never produce
    duplicates. The same ``rule_id`` MAY register under different
    categories — useful for cross-surface rules.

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
        key = (instance.id, category)
        if key not in _REGISTERED_IDS:
            _REGISTERED_IDS.add(key)
            _RULE_REGISTRY[category].append(instance)
        return cls

    return decorator


def get_registered_rules() -> dict[str, list[Rule]]:
    """Return all auto-registered rules, keyed by category."""
    return dict(_RULE_REGISTRY)


def reset_registry() -> None:
    """Clear all registered rules.  Use in tests to get a clean state."""
    _RULE_REGISTRY.clear()
    _REGISTERED_IDS.clear()


# ── Lint Context ─────────────────────────────────────────────────────────


@dataclass
class LintContext:
    """Shared context passed to rules for cross-referencing."""

    project_root: Path
    app_dir: Path
    evals_dir: Path
    model: str | None = None
    agent_models: dict[str, str] = field(default_factory=dict)
    all_agent_names: set = field(default_factory=set)
    all_agent_display_names: set = field(default_factory=set)
    all_tool_names: set = field(default_factory=set)
    all_tool_dirs: dict = field(default_factory=dict)
    platform_tools: set = field(
        default_factory=lambda: {"end_session", "customize_response"}
    )
    options: dict = field(default_factory=dict)
    bypass_tool_prefixes: set = field(default_factory=set)
    app_root: Path | None = None
    env_file: Path | None = None
    agent_to_parents: dict[str, set[str]] = field(
        default_factory=lambda: defaultdict(set)
    )
    _workspace_cache: dict[Path, AppWorkspace] = field(
        default_factory=dict, init=False, repr=False, compare=False
    )

    @property
    def workspace(self) -> AppWorkspace | None:
        """Lazily return the cached ``AppWorkspace`` for this context."""
        root = self.app_root or self.app_dir
        if root is None:
            return None
        return self.workspace_for(root)

    def workspace_for(self, app_root: Path) -> AppWorkspace:
        """Return a cached ``AppWorkspace`` for ``app_root``.

        The cache key is the resolved path so equivalent relative, absolute,
        and ``..``-containing spellings share one workspace.
        """
        key = normalize_path(app_root)
        ws = self._workspace_cache.get(key)
        if ws is None:
            ws = AppWorkspace(app_root)
            self._workspace_cache[key] = ws
        return ws

    def get_workspace(self, fallback_path: Path | None = None) -> AppWorkspace:
        """Resolve an app root and return its cached ``AppWorkspace``."""
        root = (
            resolve_app_root(fallback_path, self)
            if fallback_path is not None
            else (self.app_root or self.app_dir)
        )
        return self.workspace_for(root)

    @property
    def all_known_tools(self) -> set:
        return self.all_tool_names | self.platform_tools

    def get_model_for_agent(self, agent_name: str) -> str | None:
        """Get agent-configured model (or fallback to app-level model)."""
        return self.agent_models.get(agent_name, self.model)

    def get_model_for_file(self, file_path: Path) -> str | None:
        """Resolve the effective model for a specific file."""
        if self.app_root:
            try:
                rel = file_path.resolve().relative_to(self.app_root.resolve())
                parts = rel.parts
                if len(parts) >= 2 and parts[0] == "agents":
                    agent_name = parts[1]
                    return self.get_model_for_agent(agent_name)
            except ValueError:
                pass
        return self.model


def safe_ast_parse(content: str) -> ast.Module | None:
    """Parse Python source into an AST, returning None on syntax/null errors."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            return ast.parse(content)
    except (SyntaxError, ValueError):
        return None


def _normalize_glob_path(path: str) -> str:
    """Normalize slashes and strip leading ``./`` segments for glob matching."""
    normalized = path.replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized


# ── Rule Registry ────────────────────────────────────────────────────────


class RuleRegistry:
    """Holds all registered rules and applies config overrides.

    Internally keyed by ``(rule_id, category)`` so the same id may
    appear under multiple categories. ``get(rule_id)`` returns the
    first match by id for back-compat with callers that expect
    unique ids (V001-V007 single-resource validation).
    """

    def __init__(self) -> None:
        self._rules: dict[tuple[str, str], Rule] = {}

    def register(self, rule_obj: Rule) -> None:
        self._rules[(rule_obj.id, rule_obj.category)] = rule_obj

    def register_all(self, rules: list[Rule]) -> None:
        for r in rules:
            self.register(r)

    def get(self, rule_id: str) -> Rule | None:
        for (rid, _cat), r in self._rules.items():
            if rid == rule_id:
                return r
        return None

    def all_rules(self) -> list[Rule]:
        return sorted(self._rules.values(), key=lambda r: (r.id, r.category))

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

    def list_rules(
        self, model: str | None = None, model_only: bool = False
    ) -> None:
        """Print all registered rules, optionally filtered by model."""
        current_cat = ""
        if model:
            rules = self.rules_for_model(model, model_only=model_only)
        elif model_only:
            rules = [r for r in self.all_rules() if r.models]
        else:
            rules = self.all_rules()

        for r in rules:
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

    @staticmethod
    def _lookup_rule_override(
        overrides: dict[str, typing.Any], rule_obj: Rule
    ) -> Severity | None:
        if rule_obj.id in overrides:
            return Severity.from_str(overrides[rule_obj.id])
        if rule_obj.name and rule_obj.name in overrides:
            return Severity.from_str(overrides[rule_obj.name])
        return None

    def get_per_file_severity_override(
        self, rule_obj: Rule, file_path: str = ""
    ) -> Severity | None:
        """Return a matching ``per_file`` severity override, or None."""
        norm_path = _normalize_glob_path(file_path)
        for pattern, overrides in self.per_file.items():
            if not isinstance(overrides, dict):
                continue
            if fnmatch.fnmatch(norm_path, _normalize_glob_path(pattern)):
                sev = self._lookup_rule_override(overrides, rule_obj)
                if sev is not None:
                    return sev
        return None

    def has_enabled_per_file_override(self, rule_obj: Rule) -> bool:
        """Return True if any ``per_file`` entry enables ``rule_obj``."""
        for overrides in self.per_file.values():
            if not isinstance(overrides, dict):
                continue
            sev = self._lookup_rule_override(overrides, rule_obj)
            if sev is not None and sev != Severity.OFF:
                return True
        return False

    def get_global_severity_override(self, rule_obj: Rule) -> Severity | None:
        """Return a rule-level severity override from ``rules:``, or None."""
        if rule_obj.id in self.rules:
            return self.rules[rule_obj.id]
        if rule_obj.name and rule_obj.name in self.rules:
            return self.rules[rule_obj.name]
        return None

    def get_severity_override(
        self, rule_obj: Rule, file_path: str = ""
    ) -> Severity | None:
        """Return an explicit configured severity override, or None."""
        per_file = self.get_per_file_severity_override(rule_obj, file_path)
        if per_file is not None:
            return per_file
        return self.get_global_severity_override(rule_obj)

    def get_severity(self, rule_obj: Rule, file_path: str = "") -> Severity:
        """Get the effective severity for a rule.

        Considers per-file overrides.
        """
        override = self.get_severity_override(rule_obj, file_path)
        if override is not None:
            return override

        return rule_obj.default_severity

    def is_ignored(self, file_path: str) -> bool:
        """Check if a file matches any ignore pattern."""
        norm_path = _normalize_glob_path(file_path)
        return any(
            fnmatch.fnmatch(norm_path, _normalize_glob_path(p))
            for p in self.ignore
        )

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


class Discovery:
    """Discovers agents, tools, callbacks, evals, and configs.

    Scans an app directory for all resources.
    """

    def __init__(
        self,
        app_dir: Path,
        evals_dir: Path,
        limit_agents: set[str] | None = None,
        limit_tools: set[str] | None = None,
    ) -> None:
        self.app_dir = app_dir
        self.evals_dir = evals_dir
        self.limit_agents = limit_agents
        self.limit_tools = limit_tools
        self.app_root = self._find_app_root()

    def _find_app_root(self) -> Path | None:
        """Find the actual app root directory.

        Handles two layouts:
        - Direct: ``app_dir`` itself contains ``app.{json,yaml,yml}``
        - Nested: ``app_dir/<name>/`` contains the app (gecx-skills convention)
        """
        if not self.app_dir.exists():
            return None
        if any((self.app_dir / name).exists() for name in APP_CONFIG_NAMES):
            return self.app_dir
        for d in sorted(self.app_dir.iterdir()):
            if (
                not d.is_symlink()
                and d.is_dir()
                and not d.name.startswith(".")
                and any((d / name).exists() for name in APP_CONFIG_NAMES)
            ):
                return d
        return None

    def discover_global_instruction(self) -> Path | None:
        """Return path to ``global_instruction.txt`` if it exists."""
        if not self.app_root:
            return None
        p = self.app_root / "global_instruction.txt"
        return p if p.exists() else None

    def _iter_agent_dirs(self) -> list[Path]:
        if not self.app_root:
            return []
        return [
            d
            for d in _iter_subdirs(self.app_root / "agents")
            if self.limit_agents is None or d.name in self.limit_agents
        ]

    def discover_agents(self) -> dict[str, Path]:
        """Return ``{dir_name: instruction_or_config_path}`` for all agents."""
        result = {}
        for d in self._iter_agent_dirs():
            inst = d / "instruction.txt"
            target = inst if inst.exists() else _find_dir_config(d)
            if target is not None:
                result[d.name] = target
        return result

    def discover_tools(self) -> dict[str, Path]:
        """Return ``{tool_name: code_path}`` for all tools."""
        if not self.app_root:
            return {}
        result = {}
        for d in _iter_subdirs(self.app_root / "tools"):
            if self.limit_tools is not None and d.name not in self.limit_tools:
                continue
            py_fn_dir = d / "python_function"
            code = py_fn_dir / "python_code.py"
            if (
                not py_fn_dir.is_symlink()
                and code.is_file()
                and not code.is_symlink()
            ):
                result[d.name] = code
                continue
            dir_cfg = _find_dir_config(d)
            if dir_cfg is not None:
                result[d.name] = dir_cfg
                continue
            for ext in CONFIG_EXTENSIONS:
                cfg_files = [
                    p
                    for p in sorted(d.glob(f"*{ext}"))
                    if p.is_file() and not p.is_symlink()
                ]
                if cfg_files:
                    result[d.name] = cfg_files[0]
                    break
        return result

    def discover_callbacks(self) -> list[tuple[str, str, str, Path]]:
        """Return ``[(agent_name, cb_type, cb_name, code_path), ...]``."""
        result: list[tuple[str, str, str, Path]] = []
        seen_paths: set[Path] = set()
        cb_types = (
            "before_model_callbacks",
            "after_model_callbacks",
            "before_agent_callbacks",
            "after_agent_callbacks",
            "before_tool_callbacks",
            "after_tool_callbacks",
        )

        def _add_cb(agent_name: str, cb_type: str, cb_dir: Path) -> None:
            code = cb_dir / "python_code.py"
            if (
                code.is_file()
                and not code.is_symlink()
                and code not in seen_paths
            ):
                seen_paths.add(code)
                result.append((agent_name, cb_type, cb_dir.name, code))

        for agent_dir in self._iter_agent_dirs():
            for cb_type in cb_types:
                for cb in _iter_subdirs(agent_dir / cb_type):
                    _add_cb(agent_dir.name, cb_type, cb)
            for d in _iter_subdirs(agent_dir):
                for cb_type in cb_types:
                    if d.name.startswith(f"{cb_type}_"):
                        _add_cb(agent_dir.name, cb_type, d)
                        break
        return result

    def discover_evals(self) -> dict[str, Path]:
        """Return ``{filename: path}`` for all eval YAMLs."""
        result = {}
        if not self.evals_dir.exists():
            return result
        for yaml_path in sorted(self.evals_dir.rglob("*.yaml")):
            rel = str(yaml_path.relative_to(self.evals_dir))
            result[rel] = yaml_path
        return result

    def discover_app_config(self) -> Path | None:
        """Return path to ``app.json``, ``app.yaml``, or ``app.yml``."""
        if not self.app_root:
            return None
        for name in APP_CONFIG_NAMES:
            p = self.app_root / name
            if p.is_file() and not p.is_symlink():
                return p
        return None

    def discover_app_model(self) -> str | None:
        """Return model specified in app config under ``modelSettings``."""
        app_cfg = self.discover_app_config()
        if not app_cfg:
            return None
        data = _load_config_dict(app_cfg)
        if not data:
            return None
        model_settings = get_field(data, FIELD_MODEL_SETTINGS)
        if isinstance(model_settings, dict):
            model = model_settings.get("model")
            if isinstance(model, str):
                return model
        return None

    def discover_agent_configs(self) -> dict[str, Path]:
        """Return ``{agent_name: config_path}`` for all agent configs."""
        result = {}
        for d in self._iter_agent_dirs():
            cfg_file = _find_dir_config(d)
            if cfg_file is not None:
                result[d.name] = cfg_file
        return result

    def discover_agent_models(self) -> dict[str, str]:
        """Return ``{agent_name: model}`` for agents with ``modelSettings``."""
        configs = self.discover_agent_configs()
        result = {}
        for name, path in configs.items():
            data = _load_config_dict(path)
            if not data:
                continue
            model_settings = get_field(data, FIELD_MODEL_SETTINGS)
            if not isinstance(model_settings, dict):
                continue
            model = model_settings.get("model")
            if isinstance(model, str) and model:
                result[name] = model
        return result

    def _discover_resource_dirs(self, subdir: str) -> dict[str, Path]:
        """Return ``{name: dir_path}`` for subdirs.

        Scans ``app_root/<subdir>/``.
        """
        if not self.app_root:
            return {}
        parent = self.app_root / subdir
        if not parent.exists():
            return {}
        return {d.name: d for d in sorted(parent.iterdir()) if d.is_dir()}

    def discover_toolsets(self) -> dict[str, Path]:
        return self._discover_resource_dirs("toolsets")

    def discover_guardrails(self) -> dict[str, Path]:
        return self._discover_resource_dirs("guardrails")

    def discover_evaluations(self) -> dict[str, Path]:
        return self._discover_resource_dirs("evaluations")

    def discover_evaluation_expectations(self) -> dict[str, Path]:
        return self._discover_resource_dirs("evaluationExpectations")

    def discover_evaluation_datasets(self) -> dict[str, Path]:
        return self._discover_resource_dirs("evaluationDatasets")

    def dir_name_to_display(self, dir_name: str) -> str:
        """Convert directory name to display name."""
        return dir_name.replace("_", " ")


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

    registry = RuleRegistry()
    for _category, rules in get_registered_rules().items():
        registry.register_all(rules)
    return registry


def _build_agent_parent_and_display_maps(
    known_agent_names: set[str],
    agent_configs: dict[str, Path],
    discovery: Discovery,
) -> tuple[dict[str, set[str]], set[str]]:
    """Load agent configs and return ``(agent_to_parents, display_names)``."""
    loaded_configs: dict[str, dict[str, typing.Any]] = {}
    for agent_name, config_path in agent_configs.items():
        loaded = _load_config_dict(config_path)
        if loaded is not None:
            loaded_configs[agent_name] = loaded

    resolve_agent_ref = _build_agent_ref_resolver(
        known_agent_names, loaded_configs
    )
    agent_to_parents: dict[str, set[str]] = defaultdict(set)
    for parent_name, agent_config in loaded_configs.items():
        child_agents = get_field(agent_config, FIELD_CHILD_AGENTS)
        if not isinstance(child_agents, list):
            continue
        for child_ref in child_agents:
            child_name = resolve_agent_ref(child_ref)
            if child_name:
                agent_to_parents[child_name].add(parent_name)

    display_names = {
        discovery.dir_name_to_display(name) for name in known_agent_names
    }
    for agent_config in loaded_configs.values():
        disp = get_field(agent_config, FIELD_DISPLAY_NAME)
        if isinstance(disp, str) and disp.strip():
            display_names.add(disp.strip())

    return agent_to_parents, display_names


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

    all_tool_names = set(tools.keys())
    bypass_tool_prefixes = set()
    app_root = discovery.app_root

    if app_root:
        for ts_name in toolsets:
            res = get_toolset_tools(app_root, ts_name)
            if res.behavior == ToolsetValidationBehavior.BYPASS:
                bypass_tool_prefixes.add(f"{ts_name}_")
            elif res.tools:
                all_tool_names.update(res.tools)

    agent_configs = discovery.discover_agent_configs()
    known_agent_names = set(agents.keys()) | set(agent_configs.keys())
    agent_to_parents, all_agent_display_names = (
        _build_agent_parent_and_display_maps(
            known_agent_names, agent_configs, discovery
        )
    )

    resolved_model = (
        model_override or config.model or discovery.discover_app_model()
    )
    agent_models = discovery.discover_agent_models()

    return LintContext(
        project_root=project_root,
        app_dir=discovery.app_dir,
        evals_dir=discovery.evals_dir,
        model=resolved_model,
        agent_models=agent_models,
        all_agent_names=known_agent_names,
        all_agent_display_names=all_agent_display_names,
        all_tool_names=all_tool_names,
        all_tool_dirs={name: path.parent for name, path in tools.items()},
        options=config.options,
        bypass_tool_prefixes=bypass_tool_prefixes,
        app_root=app_root,
        env_file=env_file,
        agent_to_parents=agent_to_parents,
    )


def _normalize_result_file(
    result_file: str, rel: str, context: LintContext
) -> str:
    """Return a project-relative normalized path for glob/override matching."""
    if not result_file:
        return _normalize_glob_path(rel)
    p = Path(result_file)
    if p.is_absolute():
        return _normalize_glob_path(rel_to_project(p, context))
    return _normalize_glob_path(result_file)


def _resolve_emitted_result(
    config: LintConfig,
    rule_obj: Rule,
    result: LintResult,
    rel: str,
    context: LintContext,
    *,
    require_per_file_match: bool = False,
) -> LintResult | None:
    """Apply ignore patterns and per-file severity overrides to a finding."""
    target_file = _normalize_result_file(result.file, rel, context)
    if config.is_ignored(target_file):
        return None
    per_file = config.get_per_file_severity_override(rule_obj, target_file)
    if require_per_file_match:
        if per_file is None or per_file == Severity.OFF:
            return None
        result.severity = per_file
        return result
    effective_override = (
        per_file
        if per_file is not None
        else config.get_global_severity_override(rule_obj)
    )
    if effective_override == Severity.OFF:
        return None
    if effective_override is not None:
        result.severity = effective_override
    return result


def _lint_files(
    rules: list[Rule],
    files: dict[str, Path],
    config: LintConfig,
    context: LintContext,
    report: LintReport,
) -> None:
    """Apply ``rules`` to a set of discovered files or directories."""
    for _name, file_path in files.items():
        rel = str(file_path.relative_to(context.project_root))
        if config.is_ignored(rel):
            continue
        file_model = context.get_model_for_file(file_path)
        if file_path.is_file():
            try:
                content = file_path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
        else:
            content = ""
        for rule_obj in rules:
            if not rule_obj.is_applicable_for_model(file_model):
                continue
            override = config.get_severity_override(rule_obj, rel)
            effective_sev = (
                override if override is not None else rule_obj.default_severity
            )
            ran_only_for_per_file = effective_sev == Severity.OFF
            if (
                ran_only_for_per_file
                and not config.has_enabled_per_file_override(rule_obj)
            ):
                continue
            for result in rule_obj.check(file_path, content, context):
                resolved = _resolve_emitted_result(
                    config,
                    rule_obj,
                    result,
                    rel,
                    context,
                    require_per_file_match=ran_only_for_per_file,
                )
                if resolved is not None:
                    report.add(resolved)


def _lint_app_rules(
    rules: list[Rule],
    app_root: Path,
    config: LintConfig,
    context: LintContext,
    report: LintReport,
) -> None:
    """Apply whole-app ``target="app"`` rules once against ``app_root``.

    ``ignore`` and ``per_file`` rules are evaluated strictly against each
    emitted ``LintResult.file`` path so ignoring or overriding ``app.json``
    never suppresses findings emitted for other files (e.g. ``tools/**``,
    ``guardrails/**``, ``environment.json``).
    """
    rel = rel_to_project(app_root, context)
    app_model = context.model
    for rule_obj in rules:
        if not rule_obj.is_applicable_for_model(app_model):
            continue
        global_override = config.get_global_severity_override(rule_obj)
        effective_sev = (
            global_override
            if global_override is not None
            else rule_obj.default_severity
        )
        ran_only_for_per_file = effective_sev == Severity.OFF
        if ran_only_for_per_file and not config.has_enabled_per_file_override(
            rule_obj
        ):
            continue
        for result in rule_obj.check(app_root, "", context):
            resolved = _resolve_emitted_result(
                config,
                rule_obj,
                result,
                rel,
                context,
                require_per_file_match=ran_only_for_per_file,
            )
            if resolved is not None:
                report.add(resolved)


def _build_target_files(
    discovery: Discovery,
    instruction_files: dict[str, Path],
) -> dict[str, dict[str, Path]]:
    """Collect target-keyed file maps for structure and schema rules."""
    app_cfg = discovery.discover_app_config()
    return {
        "app_config": {"app": app_cfg} if app_cfg else {},
        "instruction": instruction_files,
        "agent_config": discovery.discover_agent_configs(),
        "tool_config": discovery._discover_resource_dirs("tools"),
        "toolset_config": discovery.discover_toolsets(),
        "guardrail_config": discovery.discover_guardrails(),
        "evaluation_config": discovery.discover_evaluations(),
        "eval_expectation_config": (
            discovery.discover_evaluation_expectations()
        ),
        "eval_dataset_config": discovery.discover_evaluation_datasets(),
    }


def _dispatch_targeted_rules(
    target_dispatched: list[Rule],
    instruction_files: dict[str, Path],
    config: LintConfig,
    context: LintContext,
    discovery: Discovery,
    report: LintReport,
) -> None:
    """Group and dispatch target-scoped rules (including ``target="app"``)."""
    target_files = _build_target_files(discovery, instruction_files)
    by_target: dict[str, list[Rule]] = {}
    for r in target_dispatched:
        by_target.setdefault(r.target, []).append(r)

    for target_name, rules in by_target.items():
        if target_name == "app":
            if discovery.app_root is not None:
                _lint_app_rules(
                    rules, discovery.app_root, config, context, report
                )
            continue
        files = target_files.get(target_name, {})
        if files:
            _lint_files(rules, files, config, context, report)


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

    def _get_rules(category: str) -> list[Rule]:
        if categories and category not in categories:
            return []
        return [
            r
            for r in registry.rules_for_category(category)
            if (not specific_rules or r.id in specific_rules)
            and (not model_only or bool(r.models))
        ]

    def _split_targeted(category: str) -> tuple[list[Rule], list[Rule]]:
        cat_rules = _get_rules(category)
        return (
            [r for r in cat_rules if not r.target],
            [r for r in cat_rules if r.target],
        )

    target_dispatched: list[Rule] = []

    # Instructions — instruction.txt files + global_instruction.txt
    instruction_files = {
        k: v
        for k, v in discovery.discover_agents().items()
        if v.name == "instruction.txt"
    }
    global_inst = discovery.discover_global_instruction()
    if global_inst:
        instruction_files["global_instruction"] = global_inst
    inst_rules, inst_targeted = _split_targeted("instructions")
    target_dispatched.extend(inst_targeted)
    _lint_files(inst_rules, instruction_files, config, context, report)

    # Callbacks
    cb_files = {
        f"{agent}_{cb_type}_{cb_name}": code_path
        for agent, cb_type, cb_name, code_path in discovery.discover_callbacks()
    }
    cb_rules, cb_targeted = _split_targeted("callbacks")
    target_dispatched.extend(cb_targeted)
    _lint_files(cb_rules, cb_files, config, context, report)

    # Tools
    tool_rules, tool_targeted = _split_targeted("tools")
    target_dispatched.extend(tool_targeted)
    _lint_files(tool_rules, discovery.discover_tools(), config, context, report)

    # Evals
    eval_rules, eval_targeted = _split_targeted("evals")
    target_dispatched.extend(eval_targeted)
    _lint_files(eval_rules, discovery.discover_evals(), config, context, report)

    # Config — app config + agent configs
    config_rules, config_targeted = _split_targeted("config")
    target_dispatched.extend(config_targeted)
    if config_rules:
        app_cfg = discovery.discover_app_config()
        config_files = {"app": app_cfg} if app_cfg else {}
        config_files.update(discovery.discover_agent_configs())
        _lint_files(config_rules, config_files, config, context, report)

    # Target-dispatched rules (structure, schema, and targeted rules from
    # any category, e.g. app/app_config-targeted tool/callback/config rules).
    target_dispatched.extend(_get_rules("structure"))
    target_dispatched.extend(_get_rules("schema"))
    if target_dispatched:
        _dispatch_targeted_rules(
            target_dispatched,
            instruction_files,
            config,
            context,
            discovery,
            report,
        )
