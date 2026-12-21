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

"""Shared runtime environment resolution and config overlay engine.

Environments let developers and CI pipelines switch between different CXAS
deployments (personal sandboxes, dev, qa, prod) without mutating tracked files
in Git.

Directory layout:
- Shared envs live in ``envs/<name>/config.{yaml,yml,json}`` (precedence:
  ``.yaml`` > ``.yml`` > ``.json``) with optional auto-discovered sibling
  ``envs/<name>/environment.json``.
- Local sandboxes live in ``envs/.local/<name>.{yaml,yml,json}`` (and when
  ``<name>`` does not end in ``.local``, also ``<name>.local.{yaml,yml,json}``).

Discovery order for ``--env <ref>`` (or ``CXAS_ENV`` when ``--env`` is omitted):
1. Explicit file path (ends in ``.yaml``/``.yml``/``.json``, contains ``/`` or
   ``\\``, or starts with ``.`` / ``~``).
2. Named folder env ``<root>/envs/<name>/config.{yaml,yml,json}`` (active
   ``GECX_PROJECT`` / ``.active-project`` root first, then workspace root).
3. Local sandbox ``<root>/envs/.local/<name>.{yaml,yml,json}`` (or
   ``<name>.local.{yaml,yml,json}``).
"""

from __future__ import annotations

import copy
import difflib
import json
import logging
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

logger = logging.getLogger(__name__)

ENV_NAME_VAR = "CXAS_ENV"
ENV_PROJECT_VAR = "GECX_PROJECT"
ENV_ALLOW_PROTECTED_VAR = "CXAS_ALLOW_PROTECTED"
ENVS_REL_DIR = Path("envs")
LOCAL_ENVS_SUBDIR = ".local"
ENV_CONFIG_STEM = "config"
ENV_SIBLING_ENV_FILE = "environment.json"
ENV_EXTENSIONS = (".yaml", ".yml", ".json")

ALLOWED_TOP_LEVEL_KEYS = frozenset(
    {
        "extends",
        "description",
        "protected",
        "locked",
        "namespace",
        "gcp",
        "app_id",
        "display_name",
        "deployment_id",
        "app_dir",
        "env_file",
        "env_vars",
        "models",
        "distributions",
        "overrides",
    }
)
ALLOWED_GCP_KEYS = frozenset(
    {
        "project_id",
        "location",
    }
)
ALLOWED_MODELS_KEYS = frozenset({"default"})
ALLOWED_MODEL_TARGET_KEYS = frozenset({"agent", "guardrail", "data_store"})
ALLOWED_DISTRIBUTION_KEYS = frozenset(
    {"app_id", "gcp", "env_vars", "manifests", "deployments"}
)
ALLOWED_DEPLOYMENT_KEYS = frozenset(
    {"deployment_id", "channel", "modality", "model_settings"}
)
_REQUIRED_DEPLOYMENT_KEYS = ("deployment_id", "channel", "modality")
# Distribution brand / deployment keys become output path components.
_PATH_SAFE_KEY_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")
NAMESPACE_TOKEN = "${namespace}"
ALLOWED_OVERRIDE_FILES = frozenset(
    {
        "app.json",
        "app.yaml",
        "gecx-config.json",
    }
)
GECX_RESERVED_KEYS = frozenset(
    {
        "gcp_project_id",
        "location",
        "deployed_app_id",
        "deployment_id",
        "app_dir",
    }
)
REQUIRED_APP_CONFIG_KEYS = frozenset(
    {
        "displayName",
        "rootAgent",
    }
)
SECRET_KEY_SUBSTRINGS = (
    "api_key",
    "api-key",
    "apikey",
    "token",
    "secret",
    "password",
    "passwd",
    "private_key",
    "privatekey",
    "credential",
    "authorization",
)
# Keys that are safe despite containing a secret-like substring.
_SAFE_KEY_ALLOWLIST = frozenset(
    {
        "max_tokens",
        "max_output_tokens",
        "maxOutputTokens",
        "token_limit",
        "tokenLimit",
    }
)
_SAFE_KEY_SUFFIXES = (
    "secretversion",
    "secret_version",
    "secret-version",
)
_ENV_PLACEHOLDER_RE = re.compile(
    r"^\$(?:[A-Za-z_][A-Za-z0-9_]*|\{[A-Za-z_][A-Za-z0-9_]*\})$"
)


class EnvError(ValueError):
    """Base error raised when loading or validating a CXAS env."""


class EnvNotFoundError(EnvError):
    """Raised when a requested env name or file cannot be located."""


class EnvCycleError(EnvError):
    """Raised when env ``extends`` inheritance contains a cycle."""


class ProtectedEnvError(EnvError):
    """Raised when a local mutation runs against a ``protected: true`` env."""


@dataclass
class GcpConfig:
    """Canonical GCP project and location fields declared in an env."""

    project_id: str | None = None
    location: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize non-None GCP fields to a plain dict."""
        data: dict[str, Any] = {}
        if self.project_id is not None:
            data["project_id"] = self.project_id
        if self.location is not None:
            data["location"] = self.location
        return data


@dataclass
class DistributionDeploymentConfig:
    """One channel/modality deployment target under a distribution."""

    deployment_id: str
    channel: str
    modality: str
    model_settings: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize deployment config to a plain dict."""
        data: dict[str, Any] = {
            "deployment_id": self.deployment_id,
            "channel": self.channel,
            "modality": self.modality,
        }
        if self.model_settings is not None:
            data["model_settings"] = copy.deepcopy(self.model_settings)
        return data


@dataclass
class DistributionConfig:
    """One brand/profile distribution target declared in ``distributions:``."""

    app_id: str
    gcp: GcpConfig | None = None
    env_vars: dict[str, Any] = field(default_factory=dict)
    manifests: list[str] = field(default_factory=list)
    deployments: dict[str, DistributionDeploymentConfig] = field(
        default_factory=dict
    )

    def to_dict(self) -> dict[str, Any]:
        """Serialize distribution config to a plain dict."""
        data: dict[str, Any] = {
            "app_id": self.app_id,
            "manifests": list(self.manifests),
            "deployments": {
                k: v.to_dict() for k, v in self.deployments.items()
            },
        }
        if self.gcp is not None:
            data["gcp"] = self.gcp.to_dict()
        if self.env_vars:
            data["env_vars"] = copy.deepcopy(self.env_vars)
        return data


@dataclass
class ResolvedEnv:
    """Fully resolved, inheritance-merged runtime environment."""

    name: str
    source_path: Path
    project_root: Path
    source_kind: str = "cli"  # "cli" or "env"
    is_local: bool = False
    chain: list[Path] = field(default_factory=list)
    protected: bool = False
    locked: bool = False
    namespace: str | None = None
    gcp: GcpConfig = field(default_factory=GcpConfig)
    app_id: str | None = None
    app_id_explicitly_null: bool = False
    display_name: str | None = None
    deployment_id: str | None = None
    app_dir: Path | None = None
    env_file: Path | None = None
    env_file_source: str | None = None  # "explicit", "auto", or None
    env_vars: dict[str, Any] = field(default_factory=dict)
    models: dict[str, Any] = field(default_factory=dict)
    distributions: dict[str, DistributionConfig] = field(default_factory=dict)
    overrides: dict[str, dict[str, Any]] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    description: str | None = None
    workspace_root: Path | None = None
    _app_overrides: dict[str, Any] | None = field(default=None, repr=False)

    @property
    def project_id(self) -> str | None:
        """Shortcut for ``self.gcp.project_id``."""
        return self.gcp.project_id

    @property
    def location(self) -> str | None:
        """Shortcut for ``self.gcp.location``."""
        return self.gcp.location

    @property
    def app_resource_name(self) -> str | None:
        """Return ``projects/.../locations/.../apps/...`` when resolvable."""
        if self.app_id and self.app_id.startswith("projects/"):
            return self.app_id
        if self.gcp.project_id and self.gcp.location and self.app_id:
            return (
                f"projects/{self.gcp.project_id}"
                f"/locations/{self.gcp.location}"
                f"/apps/{self.app_id}"
            )
        return None

    @property
    def env_label(self) -> str:
        """Human-readable ``<project>/<location>/<app>`` label."""
        proj = self.gcp.project_id or "<unset-project>"
        loc = self.gcp.location or "<unset-location>"
        app = self.app_id or self.display_name or "<new-app>"
        return f"{proj}/{loc}/{app}"

    @property
    def app_overrides(self) -> dict[str, Any]:
        """Return merged app config overrides (``app.json`` / ``app.yaml``)."""
        if self._app_overrides is not None:
            return copy.deepcopy(self._app_overrides)
        return _merge_single_env_app_overrides(self.overrides)

    @property
    def gecx_config_overrides(self) -> dict[str, Any]:
        """Return ``overrides['gecx-config.json']`` dict (empty if absent)."""
        return copy.deepcopy(self.overrides.get("gecx-config.json", {}))

    def _should_drop_base_deployed_app_id(
        self,
        base_deployed_app_id: Any,
        *,
        base_project_id: Any = None,
        base_location: Any = None,
    ) -> bool:
        """Return True if base ``deployed_app_id`` must not be inherited."""
        if self.app_id is not None:
            return False
        if self.display_name or self.app_id_explicitly_null:
            return True
        parsed = _parse_full_app_resource_name(base_deployed_app_id)
        if parsed is not None:
            res_project, res_location, _ = parsed
            return bool(
                (
                    self.gcp.project_id is not None
                    and res_project != self.gcp.project_id
                )
                or (
                    self.gcp.location is not None
                    and res_location != self.gcp.location
                )
            )
        if (
            self.gcp.project_id is not None
            and isinstance(base_project_id, str)
            and base_project_id.strip()
            and base_project_id.strip() != self.gcp.project_id
        ):
            return True
        return bool(
            self.gcp.location is not None
            and isinstance(base_location, str)
            and base_location.strip()
            and base_location.strip() != self.gcp.location
        )

    def resolve_gecx_config(
        self,
        base_config: dict[str, Any] | None = None,
        *,
        warnings_out: list[str] | None = None,
    ) -> dict[str, Any]:
        """Merge ``gecx-config.json`` overrides and project env coordinates."""
        base = base_config or {}
        base_project_id = base.get("gcp_project_id")
        base_location = base.get("location")
        merged = deep_merge(
            base,
            self.gecx_config_overrides,
            warnings_out=warnings_out,
        )
        if self.gcp.project_id is not None:
            merged["gcp_project_id"] = self.gcp.project_id
        if self.gcp.location is not None:
            merged["location"] = self.gcp.location
        if self.app_id is not None:
            merged["deployed_app_id"] = self.app_id
        elif self._should_drop_base_deployed_app_id(
            merged.get("deployed_app_id"),
            base_project_id=base_project_id,
            base_location=base_location,
        ):
            merged.pop("deployed_app_id", None)
        if self.deployment_id is not None:
            merged["deployment_id"] = self.deployment_id
        if self.app_dir is not None:
            merged["app_dir"] = str(self.app_dir)
        return merged

    def format_banner(self) -> str:
        """Return mandatory 1-line banner printed before mutating CES."""
        return f"Env: {self.name} -> {self.env_label}"

    def to_dict(self) -> dict[str, Any]:
        """Serialize resolved env for ``cxas env show --json``."""
        data: dict[str, Any] = {
            "name": self.name,
            "source_path": str(self.source_path),
            "source_kind": self.source_kind,
            "is_local": self.is_local,
            "chain": [str(p) for p in self.chain],
            "project_root": str(self.project_root),
            "protected": self.protected,
            "locked": self.locked,
            "description": self.description,
            "gcp": self.gcp.to_dict(),
            "app_id": self.app_id,
            "display_name": self.display_name,
            "deployment_id": self.deployment_id,
            "app_dir": str(self.app_dir) if self.app_dir else None,
            "env_file": str(self.env_file) if self.env_file else None,
            "env_file_source": self.env_file_source,
            "overrides": copy.deepcopy(self.overrides),
            "warnings": list(self.warnings),
        }
        if self.namespace is not None:
            data["namespace"] = self.namespace
        if self.env_vars:
            data["env_vars"] = copy.deepcopy(self.env_vars)
        if self.models:
            data["models"] = copy.deepcopy(self.models)
        if self.distributions:
            data["distributions"] = {
                k: v.to_dict() for k, v in self.distributions.items()
            }
        return data


@dataclass
class ResolvedRuntimeConfig:
    """Unified runtime configuration shared across CLI commands & scripts."""

    project_root: Path
    env: ResolvedEnv | None = None
    project_id: str | None = None
    location: str | None = None
    app_id: str | None = None
    app_name: str | None = None
    display_name: str | None = None
    deployment_id: str | None = None
    app_dir: str | None = None
    env_file: str | None = None
    modality: str | None = None
    model: str | None = None
    gecx_config: dict[str, Any] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)


@dataclass
class EnvSummary:
    """Lightweight metadata returned by ``list_envs``."""

    name: str
    path: Path
    protected: bool = False
    locked: bool = False
    is_local: bool = False
    env_label: str = ""
    extends: str | None = None
    env_file: Path | None = None
    env_file_source: str | None = None
    error: str | None = None


def _parse_full_app_resource_name(
    value: Any,
) -> tuple[str, str, str] | None:
    """Return ``(project_id, location, app_id)`` for a full CES app name."""
    if not isinstance(value, str):
        return None
    parts = value.strip("/").split("/")
    if (
        len(parts) == 6
        and parts[0] == "projects"
        and parts[2] == "locations"
        and parts[4] == "apps"
        and parts[1]
        and parts[3]
        and parts[5]
    ):
        return parts[1], parts[3], parts[5]
    return None


def is_ci_environment() -> bool:
    """Return True when running inside a CI environment (``CI=true``/``1``)."""
    return os.environ.get("CI", "").strip().lower() in ("true", "1", "yes")


def is_protected_mutation_allowed_by_env() -> bool:
    """Return True when ``CXAS_ALLOW_PROTECTED`` is set to a truthy value."""
    return os.environ.get(ENV_ALLOW_PROTECTED_VAR, "").strip().lower() in (
        "1",
        "true",
        "yes",
    )


def _find_workspace_root(start_dir: Path) -> Path:
    """Walk up from ``start_dir`` looking for repo/workspace root markers.

    ``envs`` is intentionally excluded because individual sub-projects inside
    a multi-project workspace can have their own ``envs/`` directory.
    Home-level ``~/.claude`` and ``~/.gemini`` directories are ignored unless
    ``start_dir`` itself is ``$HOME``.
    """
    current = start_dir.resolve()
    home = Path.home().resolve()
    primary_markers = (".git", ".active-project", ".agents")
    home_ambiguous_markers = (".claude", ".gemini")
    for candidate in (current, *current.parents):
        if any((candidate / m).exists() for m in primary_markers):
            return candidate
        if (candidate != home or current == home) and any(
            (candidate / m).exists() for m in home_ambiguous_markers
        ):
            return candidate
    return current


def resolve_project_root(
    start_dir: str | Path | None = None,
) -> tuple[Path, Path]:
    """Return ``(project_root, workspace_root)`` respecting active project.

    Active project precedence:
    1. ``GECX_PROJECT`` environment variable (``<workspace>/<GECX_PROJECT>``).
    2. ``<workspace>/.active-project`` pointer file.
    3. Nearest ancestor containing ``gecx-config.json`` up to ``workspace``.
    4. ``workspace_root`` itself.
    """
    base = Path(start_dir).resolve() if start_dir else Path.cwd().resolve()
    workspace = _find_workspace_root(base)
    workspace_resolved = workspace.resolve()

    # 1. GECX_PROJECT env var
    env_project = os.environ.get(ENV_PROJECT_VAR, "").strip()
    if env_project:
        candidate = (workspace / env_project).resolve()
        if not candidate.is_relative_to(workspace_resolved):
            raise EnvError(
                f"{ENV_PROJECT_VAR}='{env_project}' escapes workspace root "
                f"'{workspace_resolved}'."
            )
        if candidate.is_dir():
            return candidate, workspace
        raise EnvError(
            f"{ENV_PROJECT_VAR}='{env_project}' points to non-existent "
            f"directory: {candidate}"
        )

    # 2. .active-project pointer file at workspace root
    pointer = workspace / ".active-project"
    if pointer.is_file():
        active_name = pointer.read_text(encoding="utf-8").strip()
        if active_name:
            candidate = (workspace / active_name).resolve()
            if not candidate.is_relative_to(workspace_resolved):
                raise EnvError(
                    f".active-project='{active_name}' escapes workspace root "
                    f"'{workspace_resolved}'."
                )
            if candidate.is_dir():
                return candidate, workspace

    # 3. Nearest ancestor with gecx-config.json (bounded by workspace)
    for candidate in (base, *base.parents):
        if (candidate / "gecx-config.json").is_file():
            return candidate, workspace
        if candidate == workspace:
            break

    return workspace, workspace


def _resolve_contained_path(
    raw: str,
    *,
    base_dir: Path,
    workspace_root: Path,
    field_name: str,
) -> Path:
    """Resolve ``raw`` without env-var expansion within workspace bounds."""
    expanded = os.path.expanduser(raw)
    path = Path(expanded)
    resolved = (
        path.resolve() if path.is_absolute() else (base_dir / path).resolve()
    )
    workspace_resolved = workspace_root.resolve()
    if not resolved.is_relative_to(workspace_resolved):
        raise EnvError(
            f"Env '{field_name}' path '{raw}' resolves outside workspace "
            f"root '{workspace_resolved}'."
        )
    return resolved


def _resolve_env_file_path(
    raw: str,
    *,
    declaring_dir: Path,
    project_root: Path,
    workspace_root: Path,
) -> Path:
    """Resolve explicit ``env_file`` relative to declaring dir, then project.

    No ``${ENV_VAR}`` expansion is performed, and the resolved path must remain
    within ``workspace_root``.
    """
    cand_decl = _resolve_contained_path(
        raw,
        base_dir=declaring_dir,
        workspace_root=workspace_root,
        field_name="env_file",
    )
    if cand_decl.is_file():
        return cand_decl

    expanded = os.path.expanduser(raw)
    path = Path(expanded)
    if path.is_absolute():
        return cand_decl

    cand_proj = (project_root / path).resolve()
    if cand_proj.is_relative_to(workspace_root.resolve()):
        return cand_proj
    return cand_decl


def _looks_like_explicit_path(env_ref: str) -> bool:
    """Return True if ``env_ref`` looks like a file path or filename."""
    return (
        env_ref.endswith(ENV_EXTENSIONS)
        or "/" in env_ref
        or "\\" in env_ref
        or env_ref.startswith((".", "~"))
    )


def _is_valid_folder_env_name(name: str) -> bool:
    """Return True if ``name`` is a safe single-segment folder env name."""
    return (
        bool(name)
        and not name.startswith(".")
        and "/" not in name
        and "\\" not in name
        and name not in (".", "..")
    )


def _is_valid_local_env_name(name: str) -> bool:
    """Return True if ``name`` is a safe local sandbox env name."""
    return (
        bool(name)
        and not name.startswith(".")
        and "/" not in name
        and "\\" not in name
        and name not in (".", "..")
        and name not in ("environment", ENV_SIBLING_ENV_FILE)
    )


def _is_folder_env_config(path: Path) -> bool:
    """Return True for a folder env ``<name>/config.{yaml,yml,json}``."""
    parent_name = path.parent.name
    if parent_name == LOCAL_ENVS_SUBDIR or parent_name.startswith("."):
        return False
    return any(path.name == f"{ENV_CONFIG_STEM}{ext}" for ext in ENV_EXTENSIONS)


def _is_local_env_path(path: Path) -> bool:
    """Return True if ``path`` lives directly inside an ``envs/.local/`` dir."""
    resolved = path.resolve()
    return (
        resolved.parent.name == LOCAL_ENVS_SUBDIR
        and resolved.parent.parent.name == ENVS_REL_DIR.name
    )


def _env_search_dirs(project_root: Path, workspace_root: Path) -> list[Path]:
    """Return ordered list of ``envs`` directories to search.

    Searches the active project's ``envs/`` first, then the shared repo /
    workspace root ``envs/`` (if distinct). Sibling project folders are never
    searched.
    """
    dirs: list[Path] = [project_root / ENVS_REL_DIR]
    if workspace_root.resolve() != project_root.resolve():
        dirs.append(workspace_root / ENVS_REL_DIR)
    return dirs


def _find_folder_env_in_dirs(
    name: str, resolved_search_dirs: list[Path]
) -> Path | None:
    """Look up ``<edir>/<name>/config.{yaml,yml,json}`` across search dirs."""
    if not _is_valid_folder_env_name(name):
        return None
    for edir in resolved_search_dirs:
        for ext in ENV_EXTENSIONS:
            candidate = (edir / name / f"{ENV_CONFIG_STEM}{ext}").resolve()
            if candidate.is_relative_to(edir) and candidate.is_file():
                return candidate
    return None


def _find_local_env_in_dirs(
    name: str, resolved_search_dirs: list[Path]
) -> Path | None:
    """Look up ``<edir>/.local/<name>[.local].{yaml,yml,json}`` across dirs."""
    if not _is_valid_local_env_name(name):
        return None
    stems = [name] if name.endswith(".local") else [name, f"{name}.local"]
    for edir in resolved_search_dirs:
        local_dir = (edir / LOCAL_ENVS_SUBDIR).resolve()
        if not local_dir.is_relative_to(edir):
            continue
        for stem in stems:
            for ext in ENV_EXTENSIONS:
                fname = f"{stem}{ext}"
                if fname == ENV_SIBLING_ENV_FILE:
                    continue
                candidate = (local_dir / fname).resolve()
                if candidate.is_relative_to(local_dir) and candidate.is_file():
                    return candidate
    return None


def find_env_file(
    env_ref: str,
    *,
    project_root: Path,
    workspace_root: Path,
    relative_to: Path | None = None,
    restrict_to_envs_dir: bool = False,
) -> Path:
    """Locate an env file by explicit path or logical name.

    When ``restrict_to_envs_dir=True`` (used for ``extends:``), the resolved
    path MUST stay inside one of the ``envs/`` search directories.
    """
    ref = env_ref.strip()
    if not ref:
        raise EnvNotFoundError("Env name cannot be empty.")

    search_dirs = _env_search_dirs(project_root, workspace_root)
    resolved_search_dirs = [d.resolve() for d in search_dirs]

    if restrict_to_envs_dir:
        raw_path = Path(ref)
        if raw_path.is_absolute() or ref.startswith("~"):
            raise EnvError(
                f"Env 'extends' path '{env_ref}' must be relative to "
                "envs/ (absolute paths are not allowed)."
            )

        def _is_within_envs_dir(candidate: Path) -> bool:
            return any(
                candidate.is_relative_to(edir) for edir in resolved_search_dirs
            )

        if _looks_like_explicit_path(ref):
            # Check relative to extending file's dir first (inside envs/)
            if relative_to is not None:
                rel_base = relative_to.resolve()
                if _is_within_envs_dir(rel_base):
                    rel_candidate = (rel_base / ref).resolve()
                    if not _is_within_envs_dir(rel_candidate):
                        raise EnvError(
                            f"Env 'extends' path '{env_ref}' escapes envs/."
                        )
                    if rel_candidate.is_file():
                        return rel_candidate

            for edir in resolved_search_dirs:
                candidate = (edir / ref).resolve()
                if not candidate.is_relative_to(edir):
                    raise EnvError(
                        f"Env 'extends' path '{env_ref}' escapes envs/."
                    )
                if candidate.is_file():
                    return candidate
        else:
            folder_hit = _find_folder_env_in_dirs(ref, resolved_search_dirs)
            if folder_hit is not None:
                return folder_hit
            local_hit = _find_local_env_in_dirs(ref, resolved_search_dirs)
            if local_hit is not None:
                return local_hit

        searched = ", ".join(str(d) for d in search_dirs)
        raise EnvNotFoundError(
            f"Env '{env_ref}' not found. Searched: {searched}"
        )

    # 1. Explicit file path (only when env_ref looks like a path/filename)
    if _looks_like_explicit_path(ref):
        expanded = os.path.expanduser(os.path.expandvars(ref))
        direct = Path(expanded)
        if direct.is_file():
            return direct.resolve()
        if relative_to is not None:
            rel_candidate = (relative_to / expanded).resolve()
            if rel_candidate.is_file():
                return rel_candidate
        proj_candidate = (project_root / expanded).resolve()
        if proj_candidate.is_file():
            return proj_candidate

        # Also check relative to envs/ and envs/.local/ for shorthand filenames
        for edir in resolved_search_dirs:
            candidate = (edir / ref).resolve()
            if candidate.is_relative_to(edir) and candidate.is_file():
                return candidate
            local_dir = (edir / LOCAL_ENVS_SUBDIR).resolve()
            if local_dir.is_relative_to(edir) and ref != ENV_SIBLING_ENV_FILE:
                local_candidate = (local_dir / ref).resolve()
                if (
                    local_candidate.is_relative_to(local_dir)
                    and local_candidate.is_file()
                    and local_candidate.name != ENV_SIBLING_ENV_FILE
                ):
                    return local_candidate
        raise EnvNotFoundError(f"Env file not found: '{env_ref}'.")

    # 2. Named folder env: <root>/envs/<name>/config.{yaml,yml,json}
    folder_hit = _find_folder_env_in_dirs(ref, resolved_search_dirs)
    if folder_hit is not None:
        return folder_hit

    # 3. Local sandbox: <root>/envs/.local/<name>[.local].{yaml,yml,json}
    local_hit = _find_local_env_in_dirs(ref, resolved_search_dirs)
    if local_hit is not None:
        return local_hit

    searched = ", ".join(str(d) for d in search_dirs)
    raise EnvNotFoundError(f"Env '{env_ref}' not found. Searched: {searched}")


def _load_structured_file(path: Path) -> Any:
    """Parse a YAML or JSON file."""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        raise EnvError(f"Failed to read '{path}': {e}") from e
    if path.suffix.lower() == ".json":
        try:
            return json.loads(text)
        except json.JSONDecodeError as e:
            raise EnvError(f"Invalid JSON in '{path}': {e}") from e
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as e:
        raise EnvError(f"Invalid YAML in '{path}': {e}") from e
    return {} if data is None else data


def _write_structured_file(path: Path, data: dict[str, Any]) -> None:
    """Write a dict back to JSON or YAML matching ``path.suffix``."""
    if path.suffix.lower() in (".yaml", ".yml"):
        path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    else:
        path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def _is_env_placeholder(value: Any) -> bool:
    """Return True if ``value`` is a ``$VAR`` / ``${VAR}`` placeholder."""
    return isinstance(value, str) and bool(
        _ENV_PLACEHOLDER_RE.match(value.strip())
    )


def _scan_secret_like_keys(
    data: Any,
    *,
    prefix: str,
    warnings_out: list[str],
) -> None:
    """Recursively warn on secret-like keys inside env overrides."""
    if isinstance(data, dict):
        for key, value in data.items():
            key_str = str(key)
            key_path = f"{prefix}.{key_str}" if prefix else key_str
            lower = key_str.lower()
            is_safe_key = (
                key_str in _SAFE_KEY_ALLOWLIST
                or lower in _SAFE_KEY_ALLOWLIST
                or lower.endswith(_SAFE_KEY_SUFFIXES)
            )
            if (
                not is_safe_key
                and any(tok in lower for tok in SECRET_KEY_SUBSTRINGS)
                and value is not None
                and not isinstance(value, (dict, list))
                and not _is_env_placeholder(value)
            ):
                msg = (
                    f"Potential secret key '{key_path}' found in env "
                    "overrides. Prefer 'env_file' or Secret Manager instead "
                    "of committing secrets to env files."
                )
                warnings_out.append(msg)
                logger.warning(msg)
            _scan_secret_like_keys(
                value, prefix=key_path, warnings_out=warnings_out
            )
    elif isinstance(data, list):
        for idx, item in enumerate(data):
            _scan_secret_like_keys(
                item, prefix=f"{prefix}[{idx}]", warnings_out=warnings_out
            )


def deep_merge(
    base: dict[str, Any],
    overlay: dict[str, Any],
    *,
    warn_on_list_replace: bool = True,
    preserve_nulls: bool = False,
    warnings_out: list[str] | None = None,
    _path: str = "",
) -> dict[str, Any]:
    """Recursively merge ``overlay`` onto a deep copy of ``base``.

    Semantics:
    - ``dict`` + ``dict``: merge recursively.
    - ``None`` (YAML ``null``): delete key from the merged dict (or keep as a
      ``None`` tombstone when ``preserve_nulls=True`` for overlay-on-overlay
      merges).
    - ``list``: replace entirely (emits a warning when replacing an existing
      list so users know lists are replaced rather than appended).
    - Scalars / mismatched types: replace.
    """
    result = copy.deepcopy(base)
    for key, value in overlay.items():
        key_path = f"{_path}.{key}" if _path else str(key)
        if value is None:
            if preserve_nulls:
                result[key] = None
            else:
                result.pop(key, None)
        elif isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = deep_merge(
                result[key],
                value,
                warn_on_list_replace=warn_on_list_replace,
                preserve_nulls=preserve_nulls,
                warnings_out=warnings_out,
                _path=key_path,
            )
        elif isinstance(value, dict):
            # Strip null tombstones unless preserving them for a later merge.
            merged_child = deep_merge(
                {},
                value,
                warn_on_list_replace=warn_on_list_replace,
                preserve_nulls=preserve_nulls,
                warnings_out=warnings_out,
                _path=key_path,
            )
            if merged_child or not value:
                result[key] = merged_child
        elif isinstance(value, list):
            if (
                warn_on_list_replace
                and key in result
                and isinstance(result[key], list)
            ):
                msg = (
                    f"Env override replaces list at '{key_path}' "
                    "(lists are replaced wholesale, not appended)."
                )
                logger.warning(msg)
                if warnings_out is not None:
                    warnings_out.append(msg)
            result[key] = copy.deepcopy(value)
        else:
            result[key] = copy.deepcopy(value)
    return result


def _validate_gcp_mapping(
    gcp_raw: Any, path: Path, *, prefix: str = "gcp"
) -> None:
    """Validate a ``gcp:`` mapping against ``ALLOWED_GCP_KEYS``."""
    if not isinstance(gcp_raw, dict):
        raise EnvError(f"Env '{path}': '{prefix}' must be a mapping.")
    unknown_gcp = sorted(set(gcp_raw.keys()) - ALLOWED_GCP_KEYS)
    if unknown_gcp:
        raise EnvError(
            f"Env '{path}': unsupported key(s) in '{prefix}': "
            f"{', '.join(unknown_gcp)}. Allowed: "
            f"{', '.join(sorted(ALLOWED_GCP_KEYS))}."
        )
    for gk, gv in gcp_raw.items():
        if gv is not None and not isinstance(gv, str):
            raise EnvError(
                f"Env '{path}': '{prefix}.{gk}' must be a string or null."
            )


def _validate_env_vars_mapping(
    raw_vars: Any, path: Path, *, prefix: str, warnings_out: list[str]
) -> None:
    """Validate an ``env_vars:`` mapping and scan for potential secrets."""
    if not isinstance(raw_vars, dict):
        raise EnvError(f"Env '{path}': '{prefix}' must be a mapping.")
    for key in raw_vars:
        if not isinstance(key, str) or not key.strip():
            raise EnvError(
                f"Env '{path}': '{prefix}' keys must be non-empty strings."
            )
    _scan_secret_like_keys(raw_vars, prefix=prefix, warnings_out=warnings_out)


def _validate_models_raw(models_raw: Any, path: Path) -> None:
    """Validate ``models:`` (``default.{agent,guardrail,data_store}``)."""
    if not isinstance(models_raw, dict):
        raise EnvError(f"Env '{path}': 'models' must be a mapping.")
    unknown = sorted(set(models_raw.keys()) - ALLOWED_MODELS_KEYS)
    if unknown:
        raise EnvError(
            f"Env '{path}': unsupported key(s) in 'models': "
            f"{', '.join(unknown)}. Allowed: "
            f"{', '.join(sorted(ALLOWED_MODELS_KEYS))}."
        )
    default_raw = models_raw.get("default")
    if default_raw is None:
        return
    if not isinstance(default_raw, dict):
        raise EnvError(f"Env '{path}': 'models.default' must be a mapping.")
    unknown_targets = sorted(
        set(default_raw.keys()) - ALLOWED_MODEL_TARGET_KEYS
    )
    if unknown_targets:
        raise EnvError(
            f"Env '{path}': unsupported key(s) in 'models.default': "
            f"{', '.join(unknown_targets)}. Allowed: "
            f"{', '.join(sorted(ALLOWED_MODEL_TARGET_KEYS))}."
        )
    for target, cfg in default_raw.items():
        if cfg is not None and not isinstance(cfg, dict):
            raise EnvError(
                f"Env '{path}': 'models.default.{target}' must be a mapping "
                "or null."
            )


def _validate_manifests_list(
    manifests_raw: Any, path: Path, prefix: str, *, require_non_empty: bool
) -> list[str]:
    """Validate ``manifests:`` list entries are non-empty strings."""
    if (
        not isinstance(manifests_raw, list)
        or (require_non_empty and not manifests_raw)
        or not all(isinstance(m, str) and m.strip() for m in manifests_raw)
    ):
        qual = (
            "non-empty list of non-empty"
            if require_non_empty
            else "list of non-empty"
        )
        raise EnvError(
            f"Env '{path}': '{prefix}.manifests' must be a {qual} strings."
        )
    return [m.strip() for m in manifests_raw]


def _validate_distribution_deployment_raw(
    dep_raw: Any, path: Path, prefix: str
) -> None:
    """Validate one raw entry under ``distributions.<brand>.deployments``."""
    if dep_raw is None:
        return
    if not isinstance(dep_raw, dict):
        raise EnvError(f"Env '{path}': '{prefix}' must be a mapping or null.")
    unknown = sorted(set(dep_raw.keys()) - ALLOWED_DEPLOYMENT_KEYS)
    if unknown:
        raise EnvError(
            f"Env '{path}': unsupported key(s) in '{prefix}': "
            f"{', '.join(unknown)}. Allowed: "
            f"{', '.join(sorted(ALLOWED_DEPLOYMENT_KEYS))}."
        )
    for str_key in _REQUIRED_DEPLOYMENT_KEYS:
        if str_key in dep_raw and (
            not isinstance(dep_raw[str_key], str)
            or not dep_raw[str_key].strip()
        ):
            raise EnvError(
                f"Env '{path}': '{prefix}.{str_key}' must be non-empty."
            )
    if (
        "model_settings" in dep_raw
        and dep_raw["model_settings"] is not None
        and not isinstance(dep_raw["model_settings"], dict)
    ):
        raise EnvError(
            f"Env '{path}': '{prefix}.model_settings' must be a mapping "
            "or null."
        )


def _validate_dist_manifests_and_deployments(
    dist_raw: dict[str, Any], path: Path, prefix: str
) -> None:
    """Validate ``manifests`` and ``deployments`` inside a distribution."""
    if "manifests" in dist_raw and dist_raw["manifests"] is not None:
        _validate_manifests_list(
            dist_raw["manifests"], path, prefix, require_non_empty=False
        )
    if "deployments" in dist_raw and dist_raw["deployments"] is not None:
        deps_raw = dist_raw["deployments"]
        if not isinstance(deps_raw, dict):
            raise EnvError(
                f"Env '{path}': '{prefix}.deployments' must be a mapping."
            )
        for ch_key, dep_raw in deps_raw.items():
            if not isinstance(ch_key, str) or not _PATH_SAFE_KEY_RE.fullmatch(
                ch_key
            ):
                raise EnvError(
                    f"Env '{path}': '{prefix}.deployments' key {ch_key!r} "
                    "must start with a letter or digit and contain only "
                    "letters, digits, '-' or '_'."
                )
            _validate_distribution_deployment_raw(
                dep_raw, path, f"{prefix}.deployments.{ch_key}"
            )


def _validate_distribution_raw(
    brand: Any,
    dist_raw: Any,
    path: Path,
    warnings_out: list[str],
) -> None:
    """Validate one raw ``distributions.<brand>`` block."""
    if not isinstance(brand, str) or not _PATH_SAFE_KEY_RE.fullmatch(brand):
        raise EnvError(
            f"Env '{path}': 'distributions' key {brand!r} must start with a "
            "letter or digit and contain only letters, digits, '-' or '_'."
        )
    if dist_raw is None:
        return
    prefix = f"distributions.{brand}"
    if not isinstance(dist_raw, dict):
        raise EnvError(f"Env '{path}': '{prefix}' must be a mapping or null.")
    unknown = sorted(set(dist_raw.keys()) - ALLOWED_DISTRIBUTION_KEYS)
    if unknown:
        raise EnvError(
            f"Env '{path}': unsupported key(s) in '{prefix}': "
            f"{', '.join(unknown)}. Allowed: "
            f"{', '.join(sorted(ALLOWED_DISTRIBUTION_KEYS))}."
        )
    if "app_id" in dist_raw and (
        not isinstance(dist_raw["app_id"], str)
        or not dist_raw["app_id"].strip()
    ):
        raise EnvError(
            f"Env '{path}': '{prefix}.app_id' must be a non-empty string."
        )
    if "gcp" in dist_raw and dist_raw["gcp"] is not None:
        _validate_gcp_mapping(dist_raw["gcp"], path, prefix=f"{prefix}.gcp")
    if "env_vars" in dist_raw and dist_raw["env_vars"] is not None:
        _validate_env_vars_mapping(
            dist_raw["env_vars"],
            path,
            prefix=f"{prefix}.env_vars",
            warnings_out=warnings_out,
        )
    _validate_dist_manifests_and_deployments(dist_raw, path, prefix)


def _validate_distributions_raw(
    dists_raw: Any, path: Path, warnings_out: list[str]
) -> None:
    """Validate ``distributions:`` mapping."""
    if not isinstance(dists_raw, dict):
        raise EnvError(f"Env '{path}': 'distributions' must be a mapping.")
    for brand, dist_raw in dists_raw.items():
        _validate_distribution_raw(brand, dist_raw, path, warnings_out)


def _validate_raw_env(
    raw: Any, path: Path, warnings_out: list[str]
) -> dict[str, Any]:
    """Validate structure, whitelists, and secret hygiene of a raw env."""
    if not isinstance(raw, dict):
        raise EnvError(
            f"Env '{path}' must be a YAML/JSON mapping, got "
            f"{type(raw).__name__}."
        )

    unknown_top = sorted(set(raw.keys()) - ALLOWED_TOP_LEVEL_KEYS)
    if unknown_top:
        raise EnvError(
            f"Env '{path}' contains unsupported top-level key(s): "
            f"{', '.join(unknown_top)}. Allowed keys: "
            f"{', '.join(sorted(ALLOWED_TOP_LEVEL_KEYS))}. "
            "Declare GCP settings under 'gcp:' (project_id, location) and "
            "app identifiers as top-level 'app_id:', 'display_name:', "
            "'deployment_id:'."
        )

    if (
        "extends" in raw
        and raw["extends"] is not None
        and (not isinstance(raw["extends"], str) or not raw["extends"].strip())
    ):
        raise EnvError(f"Env '{path}': 'extends' must be a non-empty string.")

    if (
        "description" in raw
        and raw["description"] is not None
        and not isinstance(raw["description"], str)
    ):
        raise EnvError(f"Env '{path}': 'description' must be a string or null.")

    for bool_field in ("protected", "locked"):
        if bool_field in raw and not isinstance(raw[bool_field], bool):
            raise EnvError(
                f"Env '{path}': '{bool_field}' must be a boolean (true/false)."
            )

    if (
        "namespace" in raw
        and raw["namespace"] is not None
        and (
            not isinstance(raw["namespace"], str)
            or not raw["namespace"].strip()
        )
    ):
        raise EnvError(
            f"Env '{path}': 'namespace' must be a non-empty string or null."
        )

    if "gcp" in raw and raw["gcp"] is not None:
        _validate_gcp_mapping(raw["gcp"], path)

    for str_field in ("app_id", "display_name", "deployment_id"):
        if (
            str_field in raw
            and raw[str_field] is not None
            and not isinstance(raw[str_field], str)
        ):
            raise EnvError(
                f"Env '{path}': '{str_field}' must be a string or null."
            )

    for path_field in ("app_dir", "env_file"):
        if (
            path_field in raw
            and raw[path_field] is not None
            and (
                not isinstance(raw[path_field], str)
                or not raw[path_field].strip()
            )
        ):
            raise EnvError(
                f"Env '{path}': '{path_field}' must be a non-empty "
                "string or null."
            )

    if "env_vars" in raw and raw["env_vars"] is not None:
        _validate_env_vars_mapping(
            raw["env_vars"],
            path,
            prefix="env_vars",
            warnings_out=warnings_out,
        )

    if "models" in raw and raw["models"] is not None:
        _validate_models_raw(raw["models"], path)

    if "distributions" in raw and raw["distributions"] is not None:
        _validate_distributions_raw(raw["distributions"], path, warnings_out)

    if "overrides" in raw and raw["overrides"] is not None:
        if not isinstance(raw["overrides"], dict):
            raise EnvError(f"Env '{path}': 'overrides' must be a mapping.")
        for filename, file_overlay in raw["overrides"].items():
            if filename not in ALLOWED_OVERRIDE_FILES:
                raise EnvError(
                    f"Env '{path}': override file '{filename}' is not "
                    f"allowed. Permitted files: "
                    f"{', '.join(sorted(ALLOWED_OVERRIDE_FILES))}."
                )
            if file_overlay is not None and not isinstance(file_overlay, dict):
                raise EnvError(
                    f"Env '{path}': overrides['{filename}'] must be a mapping."
                )
            if filename == "gecx-config.json" and isinstance(
                file_overlay, dict
            ):
                dup_keys = sorted(set(file_overlay.keys()) & GECX_RESERVED_KEYS)
                if dup_keys:
                    raise EnvError(
                        f"Env '{path}': do not set reserved key(s) "
                        f"{', '.join(dup_keys)} inside "
                        "overrides['gecx-config.json']; declare them under "
                        "'gcp:' (project_id, location) or top-level "
                        "'app_id:', 'deployment_id:', 'app_dir:' instead."
                    )
            if isinstance(file_overlay, dict):
                _scan_secret_like_keys(
                    file_overlay,
                    prefix=f"overrides.{filename}",
                    warnings_out=warnings_out,
                )

    return raw


def _env_name_from_path(path: Path) -> str:
    """Derive a clean env name from a config file path."""
    if _is_folder_env_config(path):
        return path.parent.name
    name = path.name
    for ext in ENV_EXTENSIONS:
        if name.endswith(ext):
            return name[: -len(ext)]
    return path.stem


def _merge_single_env_app_overrides(
    overrides: dict[str, Any],
) -> dict[str, Any]:
    """Merge ``app.json`` then ``app.yaml`` overrides for a single env."""
    merged: dict[str, Any] = {}
    for filename in ("app.json", "app.yaml"):
        file_overlay = overrides.get(filename)
        if isinstance(file_overlay, dict):
            merged = deep_merge(
                merged,
                file_overlay,
                warn_on_list_replace=False,
                preserve_nulls=True,
            )
    return merged


def _fold_app_override_layers(
    layers: list[dict[str, dict[str, Any]]],
) -> dict[str, Any]:
    """Fold per-env app override layers along the inheritance chain."""
    merged: dict[str, Any] = {}
    for layer in layers:
        layer_app = _merge_single_env_app_overrides(layer)
        if layer_app:
            merged = deep_merge(
                merged,
                layer_app,
                warn_on_list_replace=False,
                preserve_nulls=True,
            )
    return merged


def _extract_app_override_layer(
    overrides: dict[str, Any],
) -> dict[str, dict[str, Any]]:
    """Extract dict-valued ``app.json`` / ``app.yaml`` overrides."""
    layer: dict[str, dict[str, Any]] = {}
    for filename in ("app.json", "app.yaml"):
        file_overlay = overrides.get(filename)
        if isinstance(file_overlay, dict):
            layer[filename] = copy.deepcopy(file_overlay)
    return layer


def _load_env_chain(
    env_ref: str,
    *,
    project_root: Path,
    workspace_root: Path,
    seen: list[Path],
    relative_to: Path | None = None,
    restrict_to_envs_dir: bool = False,
) -> tuple[
    dict[str, Any],
    list[dict[str, dict[str, Any]]],
    list[Path],
    list[str],
    str,  # env_file_state: "unset" | "explicit" | "null"
    Path | None,  # env_file_declaring_dir
    bool,  # app_id_explicitly_null
]:
    """Recursively load an env and its ``extends`` parent (cycle-checked)."""
    path = find_env_file(
        env_ref,
        project_root=project_root,
        workspace_root=workspace_root,
        relative_to=relative_to,
        restrict_to_envs_dir=restrict_to_envs_dir,
    )
    if path in seen:
        cycle_paths = [*seen[seen.index(path) :], path]
        cycle_names = [_env_name_from_path(p) for p in cycle_paths]
        raise EnvCycleError(
            f"Env inheritance cycle detected: {' -> '.join(cycle_names)}"
        )

    warnings_out: list[str] = []
    raw = _validate_raw_env(_load_structured_file(path), path, warnings_out)
    own_overrides = raw.get("overrides") or {}
    own_app_layer = _extract_app_override_layer(own_overrides)
    own_app_id_explicitly_null = "app_id" in raw and raw["app_id"] is None

    if "env_file" in raw:
        if raw["env_file"] is None:
            own_env_file_state = "null"
            own_env_file_dir: Path | None = None
        else:
            own_env_file_state = "explicit"
            own_env_file_dir = path.parent
    else:
        own_env_file_state = "unset"
        own_env_file_dir = None

    parent_ref = raw.get("extends")
    if not parent_ref:
        return (
            raw,
            [own_app_layer],
            [path],
            warnings_out,
            own_env_file_state,
            own_env_file_dir,
            own_app_id_explicitly_null,
        )

    (
        parent_merged,
        parent_app_layers,
        parent_chain,
        parent_warnings,
        parent_env_file_state,
        parent_env_file_dir,
        parent_app_id_explicitly_null,
    ) = _load_env_chain(
        parent_ref,
        project_root=project_root,
        workspace_root=workspace_root,
        seen=[*seen, path],
        relative_to=path.parent,
        restrict_to_envs_dir=True,
    )

    merged: dict[str, Any] = copy.deepcopy(parent_merged)
    merged.pop("extends", None)

    for scalar_key in (
        "protected",
        "locked",
        "description",
        "namespace",
        "app_id",
        "display_name",
        "deployment_id",
        "app_dir",
    ):
        if scalar_key in raw:
            merged[scalar_key] = raw[scalar_key]

    app_id_explicitly_null = (
        own_app_id_explicitly_null
        if "app_id" in raw
        else parent_app_id_explicitly_null
    )

    if "env_file" in raw:
        merged["env_file"] = raw["env_file"]
        env_file_state = own_env_file_state
        env_file_declaring_dir = own_env_file_dir
    else:
        env_file_state = parent_env_file_state
        env_file_declaring_dir = parent_env_file_dir

    if "gcp" in raw:
        if raw["gcp"] is None:
            merged["gcp"] = {}
        else:
            merged["gcp"] = deep_merge(
                merged.get("gcp") or {},
                raw["gcp"],
                warn_on_list_replace=False,
            )

    for map_key in ("env_vars", "models", "distributions"):
        if map_key in raw:
            if raw[map_key] is None:
                merged[map_key] = {}
            else:
                merged[map_key] = deep_merge(
                    merged.get(map_key) or {},
                    raw[map_key],
                    warn_on_list_replace=False,
                )

    app_layers = copy.deepcopy(parent_app_layers)
    if "overrides" in raw and raw["overrides"] is not None:
        merged_overrides: dict[str, dict[str, Any]] = copy.deepcopy(
            merged.get("overrides") or {}
        )
        for fname, foverlay in raw["overrides"].items():
            if foverlay is None:
                merged_overrides.pop(fname, None)
                if fname in ("app.json", "app.yaml"):
                    for prev_layer in app_layers:
                        prev_layer.pop(fname, None)
            else:
                merged_overrides[fname] = deep_merge(
                    merged_overrides.get(fname, {}),
                    foverlay,
                    preserve_nulls=True,
                    warnings_out=warnings_out,
                    _path=f"overrides.{fname}",
                )
        merged["overrides"] = merged_overrides
        if own_app_layer:
            app_layers.append(own_app_layer)

    return (
        merged,
        app_layers,
        [*parent_chain, path],
        [*parent_warnings, *warnings_out],
        env_file_state,
        env_file_declaring_dir,
        app_id_explicitly_null,
    )


def _interpolate_namespace(
    app_id: Any, *, namespace: str | None, leaf_path: Path, brand: str
) -> str:
    """Validate and interpolate ``${namespace}`` in distribution ``app_id``."""
    if not isinstance(app_id, str) or not app_id.strip():
        raise EnvError(
            f"Env '{leaf_path}': distribution '{brand}' requires a non-empty "
            "'app_id'."
        )
    if NAMESPACE_TOKEN in app_id:
        if not namespace:
            raise EnvError(
                f"Env '{leaf_path}': distribution '{brand}.app_id' references "
                f"'{NAMESPACE_TOKEN}' but 'namespace' is not set."
            )
        resolved = app_id.replace(NAMESPACE_TOKEN, namespace)
    else:
        resolved = app_id
    if not resolved.strip():
        raise EnvError(
            f"Env '{leaf_path}': distribution '{brand}.app_id' resolved to "
            "an empty string."
        )
    return resolved


def _build_distribution_deployment(
    dep_raw: Any, *, leaf_path: Path, prefix: str
) -> DistributionDeploymentConfig:
    """Build and validate one ``DistributionDeploymentConfig``."""
    if not isinstance(dep_raw, dict):
        raise EnvError(f"Env '{leaf_path}': '{prefix}' must be a mapping.")
    fields: dict[str, str] = {}
    for req_key in _REQUIRED_DEPLOYMENT_KEYS:
        val = dep_raw.get(req_key)
        if not isinstance(val, str) or not val.strip():
            raise EnvError(
                f"Env '{leaf_path}': '{prefix}.{req_key}' is required and "
                "must be a non-empty string."
            )
        fields[req_key] = val.strip()
    raw_ms = dep_raw.get("model_settings")
    if raw_ms is not None and not isinstance(raw_ms, dict):
        raise EnvError(
            f"Env '{leaf_path}': '{prefix}.model_settings' must be a mapping "
            "or null."
        )
    return DistributionDeploymentConfig(
        deployment_id=fields["deployment_id"],
        channel=fields["channel"],
        modality=fields["modality"],
        model_settings=copy.deepcopy(raw_ms) if raw_ms is not None else None,
    )


def _build_distribution_configs(
    merged: dict[str, Any],
    *,
    namespace: str | None,
    leaf_path: Path,
) -> dict[str, DistributionConfig]:
    """Build and validate ``distributions:`` after inheritance merging."""
    raw_dists = merged.get("distributions")
    if not raw_dists:
        return {}
    if not isinstance(raw_dists, dict):
        raise EnvError(f"Env '{leaf_path}': 'distributions' must be a mapping.")
    result: dict[str, DistributionConfig] = {}
    for brand, dist_raw in raw_dists.items():
        if dist_raw is None:
            continue
        if not isinstance(dist_raw, dict):
            raise EnvError(
                f"Env '{leaf_path}': 'distributions.{brand}' must be a mapping."
            )
        app_id = _interpolate_namespace(
            dist_raw.get("app_id"),
            namespace=namespace,
            leaf_path=leaf_path,
            brand=brand,
        )
        gcp_raw = dist_raw.get("gcp")
        gcp_cfg = (
            GcpConfig(
                project_id=gcp_raw.get("project_id"),
                location=gcp_raw.get("location"),
            )
            if isinstance(gcp_raw, dict)
            else None
        )
        manifests = _validate_manifests_list(
            dist_raw.get("manifests"),
            leaf_path,
            f"distributions.{brand}",
            require_non_empty=True,
        )
        deps_raw = dist_raw.get("deployments")
        if not isinstance(deps_raw, dict) or not deps_raw:
            raise EnvError(
                f"Env '{leaf_path}': 'distributions.{brand}.deployments' must "
                "be a non-empty mapping."
            )
        deployments = {
            ch_key: _build_distribution_deployment(
                dep_raw,
                leaf_path=leaf_path,
                prefix=f"distributions.{brand}.deployments.{ch_key}",
            )
            for ch_key, dep_raw in deps_raw.items()
            if dep_raw is not None
        }
        if not deployments:
            raise EnvError(
                f"Env '{leaf_path}': 'distributions.{brand}.deployments' must "
                "contain at least one deployment."
            )
        env_vars = dist_raw.get("env_vars") or {}
        result[brand] = DistributionConfig(
            app_id=app_id,
            gcp=gcp_cfg,
            env_vars=copy.deepcopy(env_vars),
            manifests=manifests,
            deployments=deployments,
        )
    return result


def _load_env_with_roots(
    effective_ref: str,
    *,
    project_root: Path,
    workspace_root: Path,
    source_kind: str,
) -> ResolvedEnv:
    """Resolve and build a ``ResolvedEnv`` with precomputed roots."""
    (
        merged,
        app_layers,
        chain,
        warnings_out,
        env_file_state,
        env_file_declaring_dir,
        app_id_explicitly_null,
    ) = _load_env_chain(
        effective_ref,
        project_root=project_root,
        workspace_root=workspace_root,
        seen=[],
    )
    merged_app_overrides = _fold_app_override_layers(app_layers)

    leaf_path = chain[-1]
    is_local = _is_local_env_path(leaf_path)
    gcp_raw = merged.get("gcp") or {}
    gcp = GcpConfig(
        project_id=gcp_raw.get("project_id"),
        location=gcp_raw.get("location"),
    )

    app_dir_raw = merged.get("app_dir")
    app_dir = (
        _resolve_contained_path(
            app_dir_raw.strip(),
            base_dir=project_root,
            workspace_root=workspace_root,
            field_name="app_dir",
        )
        if isinstance(app_dir_raw, str) and app_dir_raw.strip()
        else None
    )

    env_file: Path | None = None
    env_file_source: str | None = None
    if env_file_state == "explicit":
        env_file_raw = merged.get("env_file")
        if isinstance(env_file_raw, str) and env_file_raw.strip():
            env_file = _resolve_env_file_path(
                env_file_raw.strip(),
                declaring_dir=env_file_declaring_dir or leaf_path.parent,
                project_root=project_root,
                workspace_root=workspace_root,
            )
            env_file_source = "explicit"
    elif env_file_state == "unset":
        for cfg_path in reversed(chain):
            if not _is_folder_env_config(cfg_path) or _is_local_env_path(
                cfg_path
            ):
                continue
            sibling = cfg_path.parent / ENV_SIBLING_ENV_FILE
            if sibling.is_file() or sibling.is_symlink():
                resolved_sibling = _resolve_contained_path(
                    ENV_SIBLING_ENV_FILE,
                    base_dir=cfg_path.parent,
                    workspace_root=workspace_root,
                    field_name="env_file",
                )
                if resolved_sibling.is_file():
                    env_file = resolved_sibling
                    env_file_source = "auto"
                    break

    overrides: dict[str, dict[str, Any]] = {}
    for fname, fdata in (merged.get("overrides") or {}).items():
        if isinstance(fdata, dict):
            overrides[fname] = fdata

    raw_ns = merged.get("namespace")
    namespace = (
        raw_ns.strip() if isinstance(raw_ns, str) and raw_ns.strip() else None
    )
    env_vars = copy.deepcopy(merged.get("env_vars") or {})
    models = copy.deepcopy(merged.get("models") or {})
    distributions = _build_distribution_configs(
        merged, namespace=namespace, leaf_path=leaf_path
    )

    return ResolvedEnv(
        name=_env_name_from_path(leaf_path),
        source_path=leaf_path,
        project_root=project_root,
        source_kind=source_kind,
        is_local=is_local,
        chain=chain,
        protected=bool(merged.get("protected", False)),
        locked=bool(merged.get("locked", False)),
        namespace=namespace,
        gcp=gcp,
        app_id=merged.get("app_id"),
        app_id_explicitly_null=app_id_explicitly_null,
        display_name=merged.get("display_name"),
        deployment_id=merged.get("deployment_id"),
        app_dir=app_dir,
        env_file=env_file,
        env_file_source=env_file_source,
        env_vars=env_vars,
        models=models,
        distributions=distributions,
        overrides=overrides,
        warnings=warnings_out,
        description=merged.get("description"),
        workspace_root=workspace_root,
        _app_overrides=merged_app_overrides,
    )


def load_env(
    env_ref: str | None = None,
    *,
    start_dir: str | Path | None = None,
) -> ResolvedEnv | None:
    """Resolve and load an env from CLI arg or ``CXAS_ENV`` env var.

    Returns ``None`` when neither ``env_ref`` nor ``CXAS_ENV`` is set.
    """
    source_kind = "cli"
    effective_ref = env_ref
    if not effective_ref:
        env_var_ref = os.environ.get(ENV_NAME_VAR, "").strip()
        if not env_var_ref:
            return None
        effective_ref = env_var_ref
        source_kind = "env"

    project_root, workspace_root = resolve_project_root(start_dir)
    return _load_env_with_roots(
        effective_ref,
        project_root=project_root,
        workspace_root=workspace_root,
        source_kind=source_kind,
    )


def list_envs(start_dir: str | Path | None = None) -> list[EnvSummary]:
    """List shared folder envs and local sandboxes for the active project."""
    project_root, workspace_root = resolve_project_root(start_dir)
    search_dirs = _env_search_dirs(project_root, workspace_root)
    seen_names: dict[str, tuple[Path, bool]] = {}

    # 1. Shared folder envs: envs/<dir>/config.{yaml,yml,json}
    for edir in search_dirs:
        if not edir.is_dir():
            continue
        edir_resolved = edir.resolve()
        for child in sorted(edir.iterdir()):
            if not child.is_dir() or child.name.startswith("."):
                continue
            name = child.name
            if name in seen_names:
                continue
            for ext in ENV_EXTENSIONS:
                cfg = child / f"{ENV_CONFIG_STEM}{ext}"
                if cfg.is_file():
                    resolved_cfg = cfg.resolve()
                    if resolved_cfg.is_relative_to(edir_resolved):
                        seen_names[name] = (resolved_cfg, False)
                        break

    # 2. Local sandboxes: envs/.local/*.{yaml,yml,json} (skip environment.json)
    for edir in search_dirs:
        local_dir = edir / LOCAL_ENVS_SUBDIR
        if not local_dir.is_dir():
            continue
        local_resolved = local_dir.resolve()
        if not local_resolved.is_relative_to(edir.resolve()):
            continue
        entries = sorted(local_dir.iterdir())
        for ext in ENV_EXTENSIONS:
            for entry in entries:
                if (
                    not entry.is_file()
                    or entry.name.startswith(".")
                    or entry.name == ENV_SIBLING_ENV_FILE
                    or not entry.name.endswith(ext)
                ):
                    continue
                name = _env_name_from_path(entry)
                if name not in seen_names:
                    resolved_entry = entry.resolve()
                    if resolved_entry.is_relative_to(local_resolved):
                        seen_names[name] = (resolved_entry, True)

    summaries: list[EnvSummary] = []
    for name in sorted(seen_names):
        path, is_local = seen_names[name]
        try:
            raw = _load_structured_file(path)
            extends = raw.get("extends") if isinstance(raw, dict) else None
            resolved = _load_env_with_roots(
                str(path),
                project_root=project_root,
                workspace_root=workspace_root,
                source_kind="cli",
            )
            summaries.append(
                EnvSummary(
                    name=name,
                    path=path,
                    protected=resolved.protected,
                    locked=resolved.locked,
                    is_local=is_local,
                    env_label=resolved.env_label,
                    extends=extends if isinstance(extends, str) else None,
                    env_file=resolved.env_file,
                    env_file_source=resolved.env_file_source,
                )
            )
        except EnvError as e:
            summaries.append(
                EnvSummary(
                    name=name,
                    path=path,
                    is_local=is_local,
                    error=str(e),
                )
            )
    return summaries


def validate_env(
    env_ref: str,
    *,
    start_dir: str | Path | None = None,
) -> tuple[ResolvedEnv | None, list[str], list[str]]:
    """Validate an env and return ``(resolved, errors, warnings)``."""
    errors: list[str] = []
    warnings_out: list[str] = []
    try:
        env = load_env(env_ref, start_dir=start_dir)
    except EnvError as e:
        return None, [str(e)], []

    if env is None:
        return None, ["No env specified."], []

    warnings_out.extend(env.warnings)

    if env.env_file is not None and not env.env_file.is_file():
        warnings_out.append(
            f"Configured env_file does not exist on disk: {env.env_file}"
        )
    if env.app_dir is not None and not env.app_dir.is_dir():
        warnings_out.append(
            f"Configured app_dir does not exist on disk: {env.app_dir}"
        )

    # Validate app overrides against local app.json / app.yaml if present.
    app_dir = env.app_dir or env.project_root
    app_cfg = _find_app_config_file(app_dir)
    if app_cfg is not None and env.app_overrides:
        try:
            base_data = _load_structured_file(app_cfg)
            if isinstance(base_data, dict):
                merge_app_config_data(
                    base_data,
                    env.app_overrides,
                    warnings_out=warnings_out,
                )
        except EnvError as e:
            errors.append(str(e))

    return env, errors, warnings_out


def guard_protected_mutation(
    env: ResolvedEnv | None,
    *,
    command: str,
    allow_protected: bool = False,
    print_banner: bool = True,
) -> None:
    """Print env banner and block mutations on ``protected: true``."""
    if env is None:
        return

    if print_banner:
        print(env.format_banner())
    if (
        env.protected
        and not allow_protected
        and not is_protected_mutation_allowed_by_env()
    ):
        raise ProtectedEnvError(
            f"Refusing to run '{command}' against protected env "
            f"'{env.name}' ({env.env_label}). "
            f"Pass --allow-protected or set {ENV_ALLOW_PROTECTED_VAR}=1 "
            "to proceed."
        )


def guard_env_var_conflict(
    env: ResolvedEnv | None,
    *,
    explicit_to: str | None = None,
    explicit_selectors: dict[str, str | None] | None = None,
) -> None:
    """Fail fast if explicit CLI selectors conflict with ``CXAS_ENV``."""
    if env is None or env.source_kind != "env":
        return

    conflicts: list[str] = []
    seen_selectors: set[str] = set()
    if explicit_to:
        seen_selectors.add("--to")
        conflicts.append(f"--to '{explicit_to}'")
    if explicit_selectors:
        for selector, value in explicit_selectors.items():
            if value and selector not in seen_selectors:
                seen_selectors.add(selector)
                conflicts.append(f"{selector} '{value}'")

    if conflicts:
        joined = ", ".join(conflicts)
        raise EnvError(
            f"Refusing to run with explicit {joined} while "
            f"env '{env.name}' is active via {ENV_NAME_VAR}. "
            "Pass --env explicitly or unset "
            f"{ENV_NAME_VAR} to avoid silently injecting env overrides "
            "and env_file onto another app."
        )


def _find_app_config_file(app_dir: str | Path) -> Path | None:
    """Return ``app.json`` or ``app.yaml`` inside ``app_dir``, or None."""
    root = Path(app_dir)
    for name in ("app.json", "app.yaml"):
        candidate = root / name
        if candidate.is_file():
            return candidate
    return None


def _validate_post_merge_app_config(
    base_inner: dict[str, Any],
    merged_inner: dict[str, Any],
    overlay_inner: dict[str, Any],
) -> None:
    """Ensure ``null`` overrides did not delete required app config keys."""
    for req_key in sorted(REQUIRED_APP_CONFIG_KEYS):
        if (
            req_key in overlay_inner
            and overlay_inner[req_key] is None
            and (req_key in base_inner or req_key not in merged_inner)
        ):
            raise EnvError(
                f"Env override cannot delete required app config key "
                f"'{req_key}' with null."
            )


def merge_app_config_data(
    base_data: dict[str, Any],
    app_overrides: dict[str, Any],
    *,
    warnings_out: list[str] | None = None,
) -> dict[str, Any]:
    """Pure in-memory merge of ``app_overrides`` onto ``base_data``.

    Transparently handles optional top-level ``"app"`` wrappers in either
    ``base_data`` or ``app_overrides``.
    """
    if not app_overrides:
        return copy.deepcopy(base_data)

    base_has_wrapper = isinstance(base_data.get("app"), dict)
    overlay_has_wrapper = isinstance(app_overrides.get("app"), dict)

    if base_has_wrapper and not overlay_has_wrapper:
        result = copy.deepcopy(base_data)
        merged_inner = deep_merge(
            base_data["app"],
            app_overrides,
            warnings_out=warnings_out,
            _path="app",
        )
        _validate_post_merge_app_config(
            base_data["app"], merged_inner, app_overrides
        )
        result["app"] = merged_inner
        return result

    if overlay_has_wrapper and not base_has_wrapper:
        unwrapped_overlay = app_overrides["app"]
        merged = deep_merge(
            base_data,
            unwrapped_overlay,
            warnings_out=warnings_out,
        )
        _validate_post_merge_app_config(base_data, merged, unwrapped_overlay)
        return merged

    merged = deep_merge(
        base_data,
        app_overrides,
        warnings_out=warnings_out,
    )
    if base_has_wrapper and overlay_has_wrapper:
        _validate_post_merge_app_config(
            base_data["app"], merged.get("app") or {}, app_overrides["app"]
        )
    else:
        _validate_post_merge_app_config(base_data, merged, app_overrides)
    return merged


def apply_app_overrides_in_dir(
    staged_dir: str | Path,
    env: ResolvedEnv | None,
) -> tuple[Path | None, list[str]]:
    """Apply ``env.app_overrides`` to staged ``app.json`` or ``app.yaml``.

    Intended to run inside ``_app_push``'s temp staging dir BEFORE
    ``resolve_app_env_variables_in_dir`` and ``resolve_env_booleans_in_dir``.
    """
    if env is None or not env.app_overrides:
        return None, []

    app_cfg = _find_app_config_file(staged_dir)
    if app_cfg is None:
        return None, []

    base_data = _load_structured_file(app_cfg)
    if not isinstance(base_data, dict):
        raise EnvError(
            f"Expected mapping in '{app_cfg}', got {type(base_data).__name__}."
        )

    warnings_out: list[str] = []
    merged = merge_app_config_data(
        base_data, env.app_overrides, warnings_out=warnings_out
    )
    _write_structured_file(app_cfg, merged)
    return app_cfg, warnings_out


def _serialize_for_diff(data: dict[str, Any], suffix: str) -> list[str]:
    if suffix.lower() in (".yaml", ".yml"):
        text = yaml.safe_dump(data, sort_keys=False)
    else:
        text = json.dumps(data, indent=2) + "\n"
    return text.splitlines(keepends=True)


def render_app_config_diff(
    app_dir: str | Path,
    env: ResolvedEnv,
) -> str:
    """Return a unified diff of ``app.json``/``app.yaml`` with overrides."""
    app_cfg = _find_app_config_file(app_dir)
    if app_cfg is None or not env.app_overrides:
        return ""
    base_data = _load_structured_file(app_cfg)
    if not isinstance(base_data, dict):
        return ""
    merged = merge_app_config_data(base_data, env.app_overrides)
    before = _serialize_for_diff(base_data, app_cfg.suffix)
    after = _serialize_for_diff(merged, app_cfg.suffix)
    diff = list(
        difflib.unified_diff(
            before,
            after,
            fromfile=f"a/{app_cfg.name}",
            tofile=f"b/{app_cfg.name} (env: {env.name})",
        )
    )
    return "".join(diff)


def render_gecx_config_diff(
    base_config_path: Path | None,
    env: ResolvedEnv,
) -> str:
    """Return a unified diff of ``gecx-config.json`` with env applied."""
    base_data: dict[str, Any] = {}
    label = "gecx-config.json"
    if base_config_path is not None and base_config_path.is_file():
        loaded = _load_structured_file(base_config_path)
        if isinstance(loaded, dict):
            base_data = loaded
    merged = env.resolve_gecx_config(base_data)
    before = _serialize_for_diff(base_data, ".json")
    after = _serialize_for_diff(merged, ".json")
    diff = list(
        difflib.unified_diff(
            before,
            after,
            fromfile=f"a/{label}",
            tofile=f"b/{label} (env: {env.name})",
        )
    )
    return "".join(diff)


# ---------------------------------------------------------------------------
# Safe `cxas pull --env` preservation helpers
# ---------------------------------------------------------------------------

_MISSING = object()


def _extract_overridden_snapshot(
    base_dict: dict[str, Any],
    overlay: dict[str, Any],
) -> dict[str, Any]:
    """Capture base values at the exact leaf paths touched by ``overlay``."""
    snap: dict[str, Any] = {}
    for key, oval in overlay.items():
        if isinstance(oval, dict):
            if isinstance(base_dict.get(key), dict):
                snap[key] = _extract_overridden_snapshot(base_dict[key], oval)
            elif key not in base_dict:
                snap[key] = _extract_overridden_snapshot({}, oval)
            else:
                snap[key] = copy.deepcopy(base_dict[key])
        elif key in base_dict:
            snap[key] = copy.deepcopy(base_dict[key])
        else:
            snap[key] = _MISSING
    return snap


def _restore_from_snapshot(
    pulled_dict: dict[str, Any],
    snap: dict[str, Any],
    overlay: dict[str, Any],
    *,
    prefix: str = "",
    restored_paths: list[str] | None = None,
) -> None:
    """Restore snapshotted base values onto ``pulled_dict`` in place."""
    if restored_paths is None:
        restored_paths = []
    for key, oval in overlay.items():
        if key not in snap:
            continue
        key_path = f"{prefix}.{key}" if prefix else str(key)
        sval = snap[key]
        if isinstance(oval, dict) and isinstance(sval, dict):
            if isinstance(pulled_dict.get(key), dict):
                had_keys_before = bool(pulled_dict[key])
                _restore_from_snapshot(
                    pulled_dict[key],
                    sval,
                    oval,
                    prefix=key_path,
                    restored_paths=restored_paths,
                )
                if had_keys_before and not pulled_dict[key]:
                    pulled_dict.pop(key, None)
            else:
                # Reconstruct only non-_MISSING base values without leaking
                # sentinel objects into pulled_dict.
                rebuilt: dict[str, Any] = {}
                _restore_from_snapshot(
                    rebuilt,
                    sval,
                    oval,
                    prefix=key_path,
                    restored_paths=restored_paths,
                )
                if rebuilt:
                    pulled_dict[key] = rebuilt
        elif sval is _MISSING:
            if key in pulled_dict:
                pulled_dict.pop(key, None)
                restored_paths.append(key_path)
        elif key not in pulled_dict or pulled_dict[key] != sval:
            pulled_dict[key] = copy.deepcopy(sval)
            restored_paths.append(key_path)


def snapshot_overridden_app_values(
    app_dir: str | Path,
    env: ResolvedEnv | None,
) -> dict[str, Any]:
    """Snapshot tracked base values in ``app.json``/``app.yaml`` before pull."""
    if env is None or not env.app_overrides:
        return {}
    app_cfg = _find_app_config_file(app_dir)
    if app_cfg is None:
        return {}
    try:
        base_data = _load_structured_file(app_cfg)
    except (EnvError, OSError):
        return {}
    if not isinstance(base_data, dict):
        return {}

    overrides = env.app_overrides
    base_inner = (
        base_data["app"]
        if isinstance(base_data.get("app"), dict)
        else base_data
    )
    overlay_inner = (
        overrides["app"]
        if isinstance(overrides.get("app"), dict)
        else overrides
    )
    return _extract_overridden_snapshot(base_inner, overlay_inner)


def restore_overridden_app_values(
    app_dir: str | Path,
    snapshot: dict[str, Any],
    env: ResolvedEnv | None,
) -> list[str]:
    """Restore base tracked values after ``cxas pull --env`` extracts."""
    if not snapshot or env is None or not env.app_overrides:
        return []
    app_cfg = _find_app_config_file(app_dir)
    if app_cfg is None:
        return []
    try:
        pulled_data = _load_structured_file(app_cfg)
    except (EnvError, OSError):
        return []
    if not isinstance(pulled_data, dict):
        return []

    overrides = env.app_overrides
    restored_paths: list[str] = []

    pulled_has_wrapper = isinstance(pulled_data.get("app"), dict)
    pulled_inner = pulled_data["app"] if pulled_has_wrapper else pulled_data
    overlay_inner = (
        overrides["app"]
        if isinstance(overrides.get("app"), dict)
        else overrides
    )
    snap_inner = (
        snapshot["app"]
        if isinstance(snapshot.get("app"), dict)
        and "app" not in overlay_inner
        and not any(k in snapshot for k in overlay_inner)
        else snapshot
    )
    prefix = "app" if pulled_has_wrapper else ""

    _restore_from_snapshot(
        pulled_inner,
        snap_inner,
        overlay_inner,
        prefix=prefix,
        restored_paths=restored_paths,
    )

    if restored_paths:
        _write_structured_file(app_cfg, pulled_data)
    return restored_paths


# ---------------------------------------------------------------------------
# Shared runtime config resolver
# ---------------------------------------------------------------------------


def resolve_runtime_config(
    env_name: str | None = None,
    *,
    start_dir: str | Path | None = None,
    base_gecx_config: dict[str, Any] | None = None,
    cli_overrides: dict[str, Any] | None = None,
) -> ResolvedRuntimeConfig:
    """Resolve runtime config from ``gecx-config.json``, env, and CLI.

    Precedence (lowest -> highest):
    1. ``gecx-config.json`` at active project root (or ``base_gecx_config``).
    2. Env (``--env`` or ``CXAS_ENV``), including ``extends``.
    3. Explicit ``cli_overrides`` (non-None values only).
    """
    env = load_env(env_name, start_dir=start_dir)
    if env is not None:
        project_root = env.project_root
        workspace_root = env.workspace_root or _find_workspace_root(
            project_root
        )
    else:
        project_root, workspace_root = resolve_project_root(start_dir)

    warnings_out: list[str] = list(env.warnings) if env else []

    if base_gecx_config is not None:
        gecx_cfg: dict[str, Any] = copy.deepcopy(base_gecx_config)
    else:
        gecx_path = project_root / "gecx-config.json"
        if gecx_path.is_file():
            try:
                loaded = _load_structured_file(gecx_path)
                gecx_cfg = loaded if isinstance(loaded, dict) else {}
            except (EnvError, OSError):
                gecx_cfg = {}
        else:
            gecx_cfg = {}

    if env is not None:
        gecx_cfg = env.resolve_gecx_config(gecx_cfg, warnings_out=warnings_out)

    cli = cli_overrides or {}

    project_id = (
        cli.get("project_id")
        or (env.gcp.project_id if env else None)
        or gecx_cfg.get("gcp_project_id")
    )
    location = (
        cli.get("location")
        or (env.gcp.location if env else None)
        or gecx_cfg.get("location")
    )
    app_id = (
        cli.get("app_id")
        or (env.app_id if env else None)
        or gecx_cfg.get("deployed_app_id")
    )
    display_name = cli.get("display_name") or (
        env.display_name if env else None
    )
    deployment_id = (
        cli.get("deployment_id")
        or (env.deployment_id if env else None)
        or gecx_cfg.get("deployment_id")
    )

    app_dir: str | None = cli.get("app_dir")
    if not app_dir:
        if env and env.app_dir is not None:
            app_dir = str(env.app_dir)
        elif gecx_cfg.get("app_dir"):
            app_dir = str(
                _resolve_contained_path(
                    str(gecx_cfg["app_dir"]).strip(),
                    base_dir=project_root,
                    workspace_root=workspace_root,
                    field_name="app_dir",
                )
            )

    env_file: str | None = cli.get("env_file")
    if not env_file and env and env.env_file is not None:
        env_file = str(env.env_file)

    modality = cli.get("modality") or gecx_cfg.get("modality")
    model = cli.get("model") or gecx_cfg.get("model")

    # Derive full app resource name if possible.
    app_name = cli.get("app_name")
    if not app_name:
        if app_id and str(app_id).startswith("projects/"):
            app_name = str(app_id)
        elif project_id and location and app_id:
            app_name = (
                f"projects/{project_id}/locations/{location}/apps/{app_id}"
            )

    # Keep resolved gecx_cfg consistent with CLI overrides.
    if project_id is not None:
        gecx_cfg["gcp_project_id"] = project_id
    if location is not None:
        gecx_cfg["location"] = location
    if app_id is not None:
        gecx_cfg["deployed_app_id"] = app_id
    if deployment_id is not None:
        gecx_cfg["deployment_id"] = deployment_id
    if modality is not None:
        gecx_cfg["modality"] = modality
    if model is not None:
        gecx_cfg["model"] = model
    if app_dir is not None:
        gecx_cfg["app_dir"] = app_dir

    return ResolvedRuntimeConfig(
        project_root=project_root,
        env=env,
        project_id=project_id,
        location=location,
        app_id=app_id,
        app_name=app_name,
        display_name=display_name,
        deployment_id=deployment_id,
        app_dir=app_dir,
        env_file=env_file,
        modality=modality,
        model=model,
        gecx_config=gecx_cfg,
        warnings=warnings_out,
    )


def print_env_warnings(warnings_list: list[str]) -> None:
    """Emit env warnings to stderr."""
    for warning in warnings_list:
        print(f"Warning: {warning}", file=sys.stderr)
