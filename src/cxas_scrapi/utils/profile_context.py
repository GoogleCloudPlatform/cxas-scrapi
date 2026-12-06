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

"""Side-effect-free profile/channel context resolution for lint and CLI.

Loads ``cxas_scrapi.build.manifests`` on demand via ``importlib`` so callers
like ``cli/app.py`` can import this module at top level without pulling in
``cxas_scrapi.build`` when ``CXAS_EXPERIMENTAL_PROFILES`` is unset.
"""

from __future__ import annotations

import importlib
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml

from cxas_scrapi.utils.yaml_utils import load_yaml_12

if TYPE_CHECKING:
    from cxas_scrapi.build.manifests import Manifests
    from cxas_scrapi.utils.linter import LintContext

ProfileContextResult = tuple[
    "Manifests | None", str | None, str | None, str | None
]

__all__ = [
    "ProfileContextResult",
    "read_deployment_metadata",
    "resolve_profile_context_checked",
]


def read_deployment_metadata(app_root: Path) -> tuple[str | None, str | None]:
    """Read ``(profileId, channel)`` from ``deployments/*.yaml`` if present."""
    for dep in sorted(app_root.glob("deployments/*.yaml")):
        try:
            data = load_yaml_12(dep.read_text(encoding="utf-8")) or {}
        except (OSError, UnicodeDecodeError, yaml.YAMLError):
            continue
        if not isinstance(data, dict):
            continue
        raw_profile = data.get("profileId")
        raw_channel = data.get("channel")
        if isinstance(raw_profile, str) and raw_profile.strip():
            channel = (
                raw_channel.strip()
                if isinstance(raw_channel, str) and raw_channel.strip()
                else None
            )
            return raw_profile.strip(), channel
    return None, None


def _load_manifests_from_dir(manifests_dir: Path) -> Manifests:
    # Loaded dynamically so importing this module keeps cxas_scrapi.build
    # unloaded when CXAS_EXPERIMENTAL_PROFILES is disabled.
    manifests_mod = importlib.import_module("cxas_scrapi.build.manifests")
    return manifests_mod.load_manifests(manifests_dir)


def _manifest_error_type() -> type[Exception]:
    manifests_mod = importlib.import_module("cxas_scrapi.build.manifests")
    return manifests_mod.ManifestError


def _load_context_manifests(
    context: LintContext,
    app_root: Path,
    *,
    has_explicit_target: bool,
    search_ancestors: bool = False,
) -> tuple[Manifests | None, str | None]:
    if context.manifests_dir is not None:
        manifests_dir = Path(context.manifests_dir)
        if not manifests_dir.is_dir():
            return None, f"Manifests directory not found: {manifests_dir}"
        try:
            return _load_manifests_from_dir(manifests_dir), None
        except _manifest_error_type() as exc:
            return (
                None,
                f"Failed to load manifests from '{manifests_dir}': {exc}",
            )

    auto_candidates = [
        app_root / "manifests",
        context.project_root / "manifests",
    ]
    if search_ancestors:
        # `cxas build --out dist/ --all` writes dist/<profile>/<channel>/, so
        # the project's manifests/ normally sits a few levels above the bundle.
        auto_candidates.extend(
            parent / "manifests"
            for parent in app_root.resolve().parents
            if (parent / "manifests" / "profiles").is_dir()
        )
    manifests_dir = next((c for c in auto_candidates if c.is_dir()), None)
    if manifests_dir is None:
        err = (
            "--profile/--channel specified but no manifests directory was "
            "found (pass --manifests-dir)."
            if has_explicit_target
            else None
        )
        return None, err
    try:
        return _load_manifests_from_dir(manifests_dir), None
    except _manifest_error_type() as exc:
        err = (
            f"Failed to load manifests from '{manifests_dir}': {exc}"
            if has_explicit_target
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
    dep_profile, dep_channel = read_deployment_metadata(app_root)
    profile = explicit_profile or dep_profile
    channel = explicit_channel or dep_channel

    manifests, load_err = _load_context_manifests(
        context,
        app_root,
        has_explicit_target=bool(explicit_profile or explicit_channel),
        search_ancestors=dep_profile is not None,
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
        err = (
            f"Unknown profile '{profile}'. Known profiles: "
            f"{sorted(manifests.profiles)}"
            if explicit_profile or context.manifests_dir is not None
            else None
        )
        return None, profile, channel, err

    if explicit_channel is not None:
        policy = manifests.policies.get(profile)
        if policy is None or explicit_channel not in policy.channels:
            known = sorted(policy.channels) if policy else []
            return (
                None,
                profile,
                explicit_channel,
                (
                    f"Unknown channel '{explicit_channel}' for profile "
                    f"'{profile}'. Known channels: {known}"
                ),
            )

    return manifests, profile, channel, None


def resolve_profile_context_checked(
    context: LintContext,
) -> ProfileContextResult:
    """Resolve and cache ``(manifests, profile_id, channel, error_message)``.

    Explicitly supplied ``--manifests-dir``, ``--profile``, or ``--channel``
    flags never silently fall back or skip when missing/invalid; they return a
    non-None ``error_message`` so callers fail loudly.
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
