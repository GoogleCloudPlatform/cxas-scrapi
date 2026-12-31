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

"""PR #613 distribution, model, and env-var schema & validation for ``envs``."""

from __future__ import annotations

import copy
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from cxas_scrapi.utils.env_types import (
    EnvError,
    GcpConfig,
    scan_secret_like_keys,
    validate_gcp_mapping,
)

if TYPE_CHECKING:
    from pathlib import Path

ALLOWED_MODEL_TARGET_KEYS = frozenset({"agent", "guardrail", "data_store"})
ALLOWED_MODELS_KEYS = frozenset({"default"}) | ALLOWED_MODEL_TARGET_KEYS
ALLOWED_DISTRIBUTION_KEYS = frozenset(
    {"app_id", "gcp", "env_vars", "manifests", "deployments", "draft_member"}
)
ALLOWED_DEPLOYMENT_KEYS = frozenset(
    {"deployment_id", "channel", "modality", "model_settings"}
)
REQUIRED_DEPLOYMENT_KEYS = ("deployment_id", "channel", "modality")
# Distribution brand / deployment keys become output path components.
PATH_SAFE_KEY_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")
NAMESPACE_TOKEN = "${namespace}"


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
    draft_member: str | None = None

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
        if self.draft_member is not None:
            data["draft_member"] = self.draft_member
        return data


def validate_env_vars_mapping(
    raw_vars: Any,
    path: Path,
    *,
    prefix: str,
    warnings_out: list[str],
) -> None:
    """Validate an ``env_vars:`` mapping and scan for potential secrets."""
    if not isinstance(raw_vars, dict):
        raise EnvError(f"Env '{path}': '{prefix}' must be a mapping.")
    for key in raw_vars:
        if not isinstance(key, str) or not key.strip():
            raise EnvError(
                f"Env '{path}': '{prefix}' keys must be non-empty strings."
            )
    scan_secret_like_keys(raw_vars, prefix=prefix, warnings_out=warnings_out)


def _validate_models_default(default_raw: Any, path: Path) -> None:
    if not isinstance(default_raw, dict):
        raise EnvError(f"Env '{path}': 'models.default' must be a mapping.")
    unknown_targets = sorted(
        str(k) for k in (set(default_raw.keys()) - ALLOWED_MODEL_TARGET_KEYS)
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


def validate_models_raw(models_raw: Any, path: Path) -> None:
    """Validate ``models:`` direct pins and ``default.*`` soft defaults."""
    if not isinstance(models_raw, dict):
        raise EnvError(f"Env '{path}': 'models' must be a mapping.")
    unknown = sorted(
        str(k) for k in (set(models_raw.keys()) - ALLOWED_MODELS_KEYS)
    )
    if unknown:
        raise EnvError(
            f"Env '{path}': unsupported key(s) in 'models': "
            f"{', '.join(unknown)}. Allowed: "
            f"{', '.join(sorted(ALLOWED_MODELS_KEYS))}."
        )
    for slot in sorted(ALLOWED_MODEL_TARGET_KEYS):
        val = models_raw.get(slot)
        if val is not None and (not isinstance(val, str) or not val.strip()):
            raise EnvError(
                f"Env '{path}': 'models.{slot}' must be a non-empty string "
                "or null."
            )
    default_raw = models_raw.get("default")
    if default_raw is not None:
        _validate_models_default(default_raw, path)


def _validate_manifests_list(
    manifests_raw: Any,
    path: Path,
    prefix: str,
    *,
    require_non_empty: bool,
) -> list[str]:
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
    for str_key in REQUIRED_DEPLOYMENT_KEYS:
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


def _resolve_draft_member(
    raw_draft: Any,
    deployments: dict[str, DistributionDeploymentConfig] | None,
    *,
    path: Path,
    prefix: str,
) -> str | None:
    if raw_draft is None:
        return None
    if not isinstance(raw_draft, str) or not raw_draft.strip():
        raise EnvError(
            f"Env '{path}': '{prefix}.draft_member' must be a "
            "non-empty string or null."
        )
    draft_member = raw_draft.strip()
    if deployments is not None and draft_member not in deployments:
        known = ", ".join(sorted(deployments))
        raise EnvError(
            f"Env '{path}': '{prefix}.draft_member' ({draft_member!r}) "
            f"must match a declared deployment key (known: {known})."
        )
    return draft_member


def _check_unique_deployment_ids(
    deployments: dict[str, DistributionDeploymentConfig],
    *,
    leaf_path: Path,
    prefix: str,
) -> None:
    seen: dict[str, str] = {}
    for ch_key, dep_cfg in deployments.items():
        if dep_cfg.deployment_id in seen:
            raise EnvError(
                f"Env '{leaf_path}': '{prefix}.deployments' declares "
                f"duplicate deployment_id {dep_cfg.deployment_id!r} on "
                f"'{seen[dep_cfg.deployment_id]}' and '{ch_key}'."
            )
        seen[dep_cfg.deployment_id] = ch_key


def _validate_dist_manifests_and_deployments(
    dist_raw: dict[str, Any], path: Path, prefix: str
) -> None:
    _resolve_draft_member(
        dist_raw.get("draft_member"), None, path=path, prefix=prefix
    )
    if "manifests" in dist_raw and dist_raw["manifests"] is not None:
        _validate_manifests_list(
            dist_raw["manifests"],
            path,
            prefix,
            require_non_empty=False,
        )
    if "deployments" in dist_raw and dist_raw["deployments"] is not None:
        deps_raw = dist_raw["deployments"]
        if not isinstance(deps_raw, dict):
            raise EnvError(
                f"Env '{path}': '{prefix}.deployments' must be a mapping."
            )
        for ch_key, dep_raw in deps_raw.items():
            if not isinstance(ch_key, str) or not PATH_SAFE_KEY_RE.fullmatch(
                ch_key
            ):
                raise EnvError(
                    f"Env '{path}': '{prefix}.deployments' key {ch_key!r} "
                    "must start with a letter or digit and contain only "
                    "letters, digits, '-' or '_'."
                )
            _validate_distribution_deployment_raw(
                dep_raw,
                path,
                f"{prefix}.deployments.{ch_key}",
            )


def _validate_distribution_raw(
    brand: Any,
    dist_raw: Any,
    path: Path,
    warnings_out: list[str],
) -> None:
    if not isinstance(brand, str) or not PATH_SAFE_KEY_RE.fullmatch(brand):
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
        validate_gcp_mapping(dist_raw["gcp"], path, prefix=f"{prefix}.gcp")
    if "env_vars" in dist_raw and dist_raw["env_vars"] is not None:
        validate_env_vars_mapping(
            dist_raw["env_vars"],
            path,
            prefix=f"{prefix}.env_vars",
            warnings_out=warnings_out,
        )
    _validate_dist_manifests_and_deployments(dist_raw, path, prefix)


def validate_distributions_raw(
    dists_raw: Any,
    path: Path,
    warnings_out: list[str],
) -> None:
    """Validate ``distributions:`` mapping."""
    if not isinstance(dists_raw, dict):
        raise EnvError(f"Env '{path}': 'distributions' must be a mapping.")
    for brand, dist_raw in dists_raw.items():
        _validate_distribution_raw(brand, dist_raw, path, warnings_out)


def _interpolate_namespace(
    app_id: Any,
    *,
    namespace: str | None,
    leaf_path: Path,
    brand: str,
) -> str:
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
    dep_raw: Any,
    *,
    leaf_path: Path,
    prefix: str,
) -> DistributionDeploymentConfig:
    if not isinstance(dep_raw, dict):
        raise EnvError(f"Env '{leaf_path}': '{prefix}' must be a mapping.")
    fields: dict[str, str] = {}
    for req_key in REQUIRED_DEPLOYMENT_KEYS:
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


def build_distribution_configs(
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
        dist_prefix = f"distributions.{brand}"
        _check_unique_deployment_ids(
            deployments, leaf_path=leaf_path, prefix=dist_prefix
        )
        draft_member = _resolve_draft_member(
            dist_raw.get("draft_member"),
            deployments,
            path=leaf_path,
            prefix=dist_prefix,
        )
        env_vars = dist_raw.get("env_vars") or {}
        result[brand] = DistributionConfig(
            app_id=app_id,
            gcp=gcp_cfg,
            env_vars=copy.deepcopy(env_vars),
            manifests=manifests,
            deployments=deployments,
            draft_member=draft_member,
        )
    return result
