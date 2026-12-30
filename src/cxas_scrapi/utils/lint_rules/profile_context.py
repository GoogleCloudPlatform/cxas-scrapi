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

"""Shared profile/channel context resolution and file helpers for P001-P006.

Resolution order for build manifests:
1. Explicit ``--manifests-dir`` (fails loudly on error).
2. ``envs/<name>/config.yaml`` (or ``envs/.local/<name>.yaml``)
   ``distributions:`` resolved from the bundle's ``deployments/*.yaml``
   ``environment`` field via ``load_env`` + ``load_manifests_for_env``.
3. ``manifests/profiles/`` under the app, project root, or nearest ancestor of a
   built bundle (loaded via ``load_manifests``).
"""

from __future__ import annotations

import contextlib
import fnmatch
import json
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple

import yaml

from cxas_scrapi.build.manifests import (
    PROFILES_DIR_NAME,
    ManifestError,
    Manifests,
    load_manifests,
    load_manifests_for_env,
)
from cxas_scrapi.build.output_fs import collect_manifest_referenced_files
from cxas_scrapi.build.tokens import BuildError
from cxas_scrapi.core.app_tree import is_openapi_schema_document
from cxas_scrapi.core.packaging import VALID_ARCHIVE_ROOTS
from cxas_scrapi.utils.envs import (
    ENVS_REL_DIR,
    EnvError,
    EnvNotFoundError,
    find_env_file,
    load_env,
)
from cxas_scrapi.utils.yaml_utils import (
    APP_CONFIG_FILENAMES,
    CONFIG_EXTENSIONS,
    load_yaml_12,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

    from cxas_scrapi.utils.linter import LintContext

INSTRUCTION_TEXT_SUFFIXES: frozenset[str] = frozenset({".txt", ".md"})
_RENDERED_TEXT_SUFFIXES: frozenset[str] = INSTRUCTION_TEXT_SUFFIXES | frozenset(
    CONFIG_EXTENSIONS
)
_ALL_TEXT_SUFFIXES: frozenset[str] = _RENDERED_TEXT_SUFFIXES | {".py"}

FIELD_AGENTS: str = "agents"
FIELD_TOOLS: str = "tools"
FIELD_MODEL: str = "model"
FIELD_DISABLED: str = "disabled"

ProfileContextResult = tuple[
    Manifests | None, str | None, str | None, str | None
]


class DeploymentMetadata(NamedTuple):
    """Profile, channel, and environment read from ``deployments/*.yaml``."""

    profile_id: str | None = None
    channel: str | None = None
    environment: str | None = None


def _is_extensionless_openapi_file(path: Path) -> bool:
    if path.suffix:
        return False
    text = read_text_safe(path)
    if not text:
        return False
    stripped = text.lstrip()
    try:
        data = (
            json.loads(text)
            if stripped.startswith("{") and not stripped.startswith("{@")
            else load_yaml_12(text)
        )
    except (ValueError, yaml.YAMLError):
        return False
    return is_openapi_schema_document(data)


def _is_visible_rel_path(path: Path, base: Path) -> bool:
    return not any(
        part.startswith(".") or part == "__pycache__"
        for part in path.relative_to(base).parts
    )


def _iter_archive_root_files(app_root: Path) -> Iterator[Path]:
    for root_name in sorted(VALID_ARCHIVE_ROOTS):
        entry = app_root / root_name
        if entry.is_file():
            yield entry
        elif entry.is_dir():
            yield from (
                p
                for p in sorted(entry.rglob("*"))
                if p.is_file() and _is_visible_rel_path(p, entry)
            )


def _add_shipped_path(
    path: Path, root_res: Path, by_rel: dict[str, Path]
) -> None:
    if not path.is_file():
        return
    try:
        rel_key = path.resolve().relative_to(root_res).as_posix()
    except ValueError:
        return
    by_rel.setdefault(rel_key, path)


def _iter_shipped_app_files(app_root: Path) -> list[Path]:
    root_res = app_root.resolve()
    by_rel: dict[str, Path] = {}
    for path in _iter_archive_root_files(app_root):
        _add_shipped_path(path, root_res, by_rel)
    extra: set[Path] = set()
    with contextlib.suppress(BuildError, OSError):
        extra = collect_manifest_referenced_files(app_root)
    for path in sorted(extra):
        _add_shipped_path(path, root_res, by_rel)
    return [by_rel[key] for key in sorted(by_rel)]


def _is_ignored_by_context(path: Path, context: LintContext | None) -> bool:
    if context is None or not context.ignore_patterns:
        return False
    rel = rel_path(path, context)
    return any(fnmatch.fnmatch(rel, pat) for pat in context.ignore_patterns)


def iter_app_text_files(
    app_root: Path,
    *,
    include_python: bool = True,
    context: LintContext | None = None,
) -> Iterator[Path]:
    """Yield shipped text/config files inside ``app_root``.

    Restricts scanning to ``VALID_ARCHIVE_ROOTS`` and manifest-referenced
    files (matching ``packaging.py`` / ``brand_variables.py``), includes
    extensionless OpenAPI schemas, and respects ``cxaslint.yaml`` ``ignore``.
    """
    suffixes = _ALL_TEXT_SUFFIXES if include_python else _RENDERED_TEXT_SUFFIXES
    for path in _iter_shipped_app_files(app_root):
        if _is_ignored_by_context(path, context):
            continue
        if path.suffix.lower() in suffixes or _is_extensionless_openapi_file(
            path
        ):
            yield path


def read_text_safe(path: Path) -> str:
    """Read UTF-8 text from ``path``, returning empty string on I/O errors."""
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return ""


def find_app_config(app_root: Path) -> Path | None:
    """Return the preferred ``app.{json,yaml,yml}`` under ``app_root``."""
    return next(
        (
            cand
            for name in APP_CONFIG_FILENAMES
            if (cand := app_root / name).is_file()
        ),
        None,
    )


def find_resource_config(res_dir: Path) -> Path | None:
    """Find ``<res_dir>/<res_dir.name>.{json,yaml,yml}`` (preferring JSON)."""
    return next(
        (
            cand
            for suffix in CONFIG_EXTENSIONS
            if (cand := res_dir / f"{res_dir.name}{suffix}").is_file()
        ),
        None,
    )


def is_flat_config(entry: Path) -> bool:
    """Return True when ``entry`` is a flat JSON/YAML config file."""
    return (
        entry.is_file()
        and entry.suffix.lower() in CONFIG_EXTENSIONS
        and bool(entry.stem)
    )


def rel_path(path: Path, context: LintContext) -> str:
    """Format ``path`` relative to ``context.project_root`` when possible."""
    try:
        return str(path.relative_to(context.project_root))
    except ValueError:
        return str(path)


def line_of(text: str, index: int) -> int:
    """Return 1-based line number of character ``index`` in ``text``."""
    return text.count("\n", 0, index) + 1


def _non_empty_str(raw: Any) -> str | None:
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return None


def _read_deployment_metadata(app_root: Path) -> DeploymentMetadata:
    for dep in sorted(app_root.glob("deployments/*.yaml")):
        try:
            data = load_yaml_12(dep.read_text(encoding="utf-8")) or {}
        except (OSError, UnicodeDecodeError, yaml.YAMLError):
            continue
        if not isinstance(data, dict):
            continue
        profile = _non_empty_str(data.get("profileId"))
        if profile is not None:
            return DeploymentMetadata(
                profile_id=profile,
                channel=_non_empty_str(data.get("channel")),
                environment=_non_empty_str(data.get("environment")),
            )
    return DeploymentMetadata()


def _find_env_project_root(
    app_root: Path,
    project_root: Path,
    env_name: str,
    *,
    search_ancestors: bool,
) -> Path | None:
    if "\x00" in env_name:
        return None
    seen: set[Path] = set()
    candidates = [app_root, project_root]
    if search_ancestors:
        candidates.extend(app_root.resolve().parents)
    for cand in candidates:
        resolved = cand.resolve()
        if resolved in seen or not resolved.is_dir():
            continue
        seen.add(resolved)
        try:
            env_file = find_env_file(
                env_name, project_root=resolved, workspace_root=resolved
            )
        except (EnvNotFoundError, ValueError, OSError):
            continue
        if env_file.resolve().is_relative_to(
            (resolved / ENVS_REL_DIR).resolve()
        ):
            return resolved
    return None


def _load_env_distribution_manifests(
    app_root: Path,
    project_root: Path,
    env_name: str | None,
    *,
    search_ancestors: bool,
) -> tuple[Manifests | None, str | None]:
    if not env_name:
        return None, None
    env_root = _find_env_project_root(
        app_root, project_root, env_name, search_ancestors=search_ancestors
    )
    if env_root is None:
        return None, None
    try:
        resolved = load_env(env_name, project_root=env_root)
        if resolved is None or not resolved.distributions:
            return None, None
        return load_manifests_for_env(resolved.project_root, resolved), None
    except (EnvError, ManifestError) as exc:
        return None, f"Failed to load manifests for env '{env_name}': {exc}"


def _find_manifests_dir(
    app_root: Path, project_root: Path, *, search_ancestors: bool
) -> Path | None:
    candidates = [app_root / "manifests", project_root / "manifests"]
    if search_ancestors:
        # `cxas build --out dist/ --all` writes dist/<profile>/<channel>/, so
        # the project's manifests/ normally sits a few levels above the bundle.
        candidates.extend(
            parent / "manifests" for parent in app_root.resolve().parents
        )
    return next(
        (c for c in candidates if (c / PROFILES_DIR_NAME).is_dir()),
        None,
    )


def _load_context_manifests(
    context: LintContext,
    app_root: Path,
    *,
    has_explicit_target: bool,
    has_bundle_profile: bool,
    dep_env: str | None = None,
) -> tuple[Manifests | None, str | None]:
    if context.manifests_dir is not None:
        raw_dir = str(context.manifests_dir)
        if not raw_dir.strip() or "\x00" in raw_dir:
            return None, "Manifests directory must be a valid non-empty path."
        manifests_dir = Path(context.manifests_dir)
        if not manifests_dir.is_dir():
            return None, f"Manifests directory not found: {manifests_dir}"
        try:
            return load_manifests(manifests_dir), None
        except ManifestError as exc:
            return (
                None,
                f"Failed to load manifests from '{manifests_dir}': {exc}",
            )

    env_manifests, env_err = _load_env_distribution_manifests(
        app_root,
        context.project_root,
        dep_env,
        search_ancestors=has_bundle_profile,
    )
    if env_manifests is not None or env_err is not None:
        return env_manifests, env_err

    manifests_dir = _find_manifests_dir(
        app_root, context.project_root, search_ancestors=has_bundle_profile
    )
    if manifests_dir is None:
        err = (
            "--profile/--channel specified but no manifests directory was "
            "found (pass --manifests-dir)."
            if has_explicit_target
            else None
        )
        return None, err
    try:
        return load_manifests(manifests_dir), None
    except ManifestError as exc:
        err = (
            f"Failed to load manifests from '{manifests_dir}': {exc}"
            if has_explicit_target or has_bundle_profile
            else None
        )
        return None, err


def _parse_explicit_flag(raw: Any, label: str) -> tuple[str | None, str | None]:
    if raw is None:
        return None, None
    if not isinstance(raw, str) or not raw.strip():
        return None, f"{label} must be a non-empty string."
    return raw.strip(), None


def _resolve_profile_context_uncached(
    context: LintContext,
) -> ProfileContextResult:
    explicit_profile, prof_err = _parse_explicit_flag(
        context.profile_id, "Profile ID"
    )
    if prof_err:
        return None, None, None, prof_err
    explicit_channel, chan_err = _parse_explicit_flag(
        context.channel, "Channel"
    )
    if chan_err:
        return None, explicit_profile, None, chan_err

    app_root = context.app_root or context.project_root
    dep = _read_deployment_metadata(app_root)
    profile = explicit_profile or dep.profile_id
    channel = explicit_channel or dep.channel

    manifests, load_err = _load_context_manifests(
        context,
        app_root,
        has_explicit_target=bool(explicit_profile or explicit_channel),
        has_bundle_profile=dep.profile_id is not None,
        dep_env=dep.environment,
    )
    if manifests is None:
        return None, profile, channel, load_err

    if not profile:
        err = (
            "Could not determine profile ID from deployments/*.yaml "
            "(pass --profile)."
            if context.manifests_dir is not None or explicit_channel
            else None
        )
        return None, None, channel, err

    if profile not in manifests.profiles:
        return (
            None,
            profile,
            channel,
            (
                f"Unknown profile '{profile}'. Known profiles: "
                f"{sorted(manifests.profiles)}"
            ),
        )

    if channel is not None:
        policy = manifests.policies.get(profile)
        if policy is None or channel not in policy.channels:
            known = sorted(policy.channels) if policy else []
            return (
                None,
                profile,
                channel,
                (
                    f"Unknown channel '{channel}' for profile "
                    f"'{profile}'. Known channels: {known}"
                ),
            )

    return manifests, profile, channel, None


def resolve_profile_context_checked(
    context: LintContext,
) -> ProfileContextResult:
    """Resolve and cache ``(manifests, profile_id, channel, error_message)``.

    Explicitly supplied ``--manifests-dir``, ``--profile``, or ``--channel``
    flags — and broken env/manifest files for a built profile bundle — never
    silently fall back or skip; they return a non-None ``error_message`` so
    callers fail loudly.
    """
    cache_key = (
        context.manifests_dir,
        context.profile_id,
        context.channel,
        context.app_root or context.project_root,
    )
    cached = context.resolved_profile_context
    if cached is not None and cached[0] == cache_key:
        return cached[1]
    result = _resolve_profile_context_uncached(context)
    context.resolved_profile_context = (cache_key, result)
    return result
