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

"""Lint discovery: locates the app root and its lintable files."""

from pathlib import Path

from cxas_scrapi.core.app_tree import is_flat_openapi_schema
from cxas_scrapi.utils.lint_context import (
    configured_model,
    dir_name_to_display,
    find_resource_config_file,
)
from cxas_scrapi.utils.yaml_utils import (
    APP_CONFIG_FILENAMES,
    CONFIG_EXTENSIONS,
    load_config_dict,
)

__all__ = ["Discovery"]

_CALLBACK_TYPES = (
    "before_model_callbacks",
    "after_model_callbacks",
    "before_agent_callbacks",
    "after_agent_callbacks",
    "before_tool_callbacks",
    "after_tool_callbacks",
)


def _agent_callbacks(agent_dir: Path) -> list[tuple[str, str, Path]]:
    """Return ``(cb_type, cb_name, python_code.py)`` for one agent directory.

    Supports ``<agent>/<cb_type>/<name>/python_code.py`` and the flattened
    ``<agent>/<cb_type>_<name>/python_code.py`` layout; each code file is
    reported once.
    """
    found: list[tuple[str, str, Path]] = []
    seen: set[Path] = set()
    for cb_type in _CALLBACK_TYPES:
        cb_dir = agent_dir / cb_type
        if not cb_dir.exists():
            continue
        for cb in sorted(cb_dir.iterdir()):
            code = cb / "python_code.py"
            if code.exists() and code not in seen:
                seen.add(code)
                found.append((cb_type, cb.name, code))
    for d in sorted(agent_dir.iterdir()):
        if not d.is_dir():
            continue
        cb_type = next(
            (t for t in _CALLBACK_TYPES if d.name.startswith(f"{t}_")), None
        )
        code = d / "python_code.py"
        if cb_type is not None and code.exists() and code not in seen:
            seen.add(code)
            found.append((cb_type, d.name, code))
    return found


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

    _APP_CONFIG_NAMES = APP_CONFIG_FILENAMES

    def _find_app_root(self) -> Path | None:
        """Find the actual app root directory.

        Handles two layouts:
        - Direct: ``app_dir`` itself contains ``app.json``, ``app.yaml``,
          or ``app.yml``
        - Nested: ``app_dir/<name>/`` contains the app (gecx-skills convention)
        """
        if not self.app_dir.exists():
            return None
        if any(
            (self.app_dir / name).exists() for name in self._APP_CONFIG_NAMES
        ):
            return self.app_dir
        for d in self.app_dir.iterdir():
            if d.is_dir() and not d.name.startswith("."):  # noqa: SIM102
                if any((d / name).exists() for name in self._APP_CONFIG_NAMES):
                    return d
        return None

    def discover_global_instruction(self) -> Path | None:
        """Return path to ``global_instruction.txt`` if it exists."""
        if not self.app_root:
            return None
        p = self.app_root / "global_instruction.txt"
        return p if p.exists() else None

    def discover_agents(self) -> dict[str, Path]:
        """Return ``{dir_name: instruction_or_config_path}`` for all agents."""
        if not self.app_root:
            return {}
        agents_dir = self.app_root / "agents"
        if not agents_dir.exists():
            return {}
        result = {}
        for d in sorted(agents_dir.iterdir()):
            if d.is_dir():
                if (
                    self.limit_agents is not None
                    and d.name not in self.limit_agents
                ):
                    continue
                inst = d / "instruction.txt"
                if inst.exists():
                    result[d.name] = inst
                else:
                    cfg_file = find_resource_config_file(d)
                    if cfg_file is not None:
                        result[d.name] = cfg_file
        return result

    @staticmethod
    def _resolve_tool_dir_entry(tool_dir: Path) -> Path | None:
        code = tool_dir / "python_function" / "python_code.py"
        if code.exists():
            return code
        cfg = find_resource_config_file(tool_dir)
        if cfg is not None:
            return cfg
        for ext in CONFIG_EXTENSIONS:
            matches = sorted(tool_dir.glob(f"*{ext}"))
            if matches:
                return matches[0]
        return None

    def discover_tools(self) -> dict[str, Path]:
        """Return ``{tool_name: code_or_manifest_path}`` for all tools."""
        if not self.app_root:
            return {}
        tools_dir = self.app_root / "tools"
        if not tools_dir.exists():
            return {}
        result: dict[str, Path] = {}
        for entry in sorted(tools_dir.iterdir()):
            if entry.name.startswith("."):
                continue
            if entry.is_dir():
                if (
                    self.limit_tools is not None
                    and entry.name not in self.limit_tools
                ):
                    continue
                target = self._resolve_tool_dir_entry(entry)
                if target is not None:
                    result[entry.name] = target
            elif (
                entry.is_file()
                and entry.suffix.lower() in CONFIG_EXTENSIONS
                and entry.stem
                and (self.limit_tools is None or entry.stem in self.limit_tools)
                and not is_flat_openapi_schema(entry, tools_dir)
            ):
                result.setdefault(entry.stem, entry)
        return result

    def discover_callbacks(self) -> list[tuple[str, str, str, Path]]:
        """Return ``[(agent_name, cb_type, cb_name, code_path), ...]``."""
        if not self.app_root:
            return []
        agents_dir = self.app_root / "agents"
        if not agents_dir.exists():
            return []
        result: list[tuple[str, str, str, Path]] = []
        for agent_dir in sorted(agents_dir.iterdir()):
            if not agent_dir.is_dir() or (
                self.limit_agents is not None
                and agent_dir.name not in self.limit_agents
            ):
                continue
            result.extend(
                (agent_dir.name, cb_type, cb_name, code)
                for cb_type, cb_name, code in _agent_callbacks(agent_dir)
            )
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
        for name in self._APP_CONFIG_NAMES:
            p = self.app_root / name
            if p.exists():
                return p
        return None

    def discover_app_model(self) -> str | None:
        """Return model specified in app config under ``modelSettings``."""
        app_cfg = self.discover_app_config()
        if not app_cfg or not app_cfg.exists():
            return None
        return configured_model(load_config_dict(app_cfg) or {})

    def discover_agent_configs(self) -> dict[str, Path]:
        """Return ``{agent_name: config_path}`` for all agent configs."""
        if not self.app_root:
            return {}
        agents_dir = self.app_root / "agents"
        if not agents_dir.exists():
            return {}
        result = {}
        for d in sorted(agents_dir.iterdir()):
            if d.is_dir():
                if (
                    self.limit_agents is not None
                    and d.name not in self.limit_agents
                ):
                    continue
                cfg_file = find_resource_config_file(d)
                if cfg_file is not None:
                    result[d.name] = cfg_file
        return result

    def discover_agent_models(self) -> dict[str, str]:
        """Return ``{agent_name: model}`` for agents with ``modelSettings``."""
        configs = self.discover_agent_configs()
        result = {}
        for name, path in configs.items():
            model = configured_model(load_config_dict(path) or {})
            if model:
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

    def discover_tool_configs(self) -> dict[str, Path]:
        """Return ``{name: dir_or_file_path}`` for tool dirs and flat tools."""
        result = self._discover_resource_dirs("tools")
        if not self.app_root:
            return result
        tools_dir = self.app_root / "tools"
        if not tools_dir.is_dir():
            return result
        for entry in sorted(tools_dir.iterdir()):
            if (
                not entry.name.startswith(".")
                and entry.is_file()
                and entry.suffix.lower() in CONFIG_EXTENSIONS
                and entry.stem
                and not is_flat_openapi_schema(entry, tools_dir)
            ):
                result.setdefault(entry.stem, entry)
        return result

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
        return dir_name_to_display(dir_name)
