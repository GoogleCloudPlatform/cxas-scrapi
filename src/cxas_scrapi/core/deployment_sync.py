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

"""Pull/push YAML synchronization for CES Deployment resources.

CES ``ImportApp`` / ``ExportApp`` archives do not include ``Deployment``
resources (which are managed via the separate CES Deployments API). This module
exports live deployments to ``<app_root>/deployments/<deployment_id>.yaml`` and
syncs local deployment YAMLs back via ``Deployments.create_deployment`` /
``Deployments.update_deployment``, while safely ignoring ``cxas build``'s local
channel-metadata YAML files.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml
from google.cloud.ces_v1beta import types
from google.protobuf.json_format import MessageToDict
from google.protobuf.message import Message as ProtoMessage
from pydantic import (
    BaseModel,
    Field,
    StrictBool,
    StrictInt,
    StrictStr,
    ValidationError,
    field_validator,
)

from cxas_scrapi.core.deployments import Deployments
from cxas_scrapi.utils.yaml_utils import (
    YAML_EXTENSIONS,
    Yaml12SafeLoader,
    assert_no_symlink_in_path,
)

if TYPE_CHECKING:
    from enum import Enum

_VOLATILE_DEPLOYMENT_KEYS = frozenset(
    {"name", "createTime", "updateTime", "etag"}
)
_DEPLOYMENT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_OPTIONAL_CREATE_KWARGS = (
    "channel_type",
    "modality",
    "theme",
    "web_widget_title",
    "security_settings",
    "profile_id",
    "disable_dtmf",
    "disable_barge_in_control",
    "persona_property",
    "noise_suppression_level",
    "traffic_split",
    "release_state",
    "allocation_ids",
)


def _validate_deployment_id(raw_id: Any, *, context: str) -> str:
    """Validate a deployment identifier to prevent path traversal."""
    if not isinstance(raw_id, str) or not raw_id.strip():
        raise ValueError(f"{context}: deploymentId must be a non-empty string.")
    if (
        raw_id != raw_id.strip()
        or ".." in raw_id
        or any(sep in raw_id for sep in ("/", "\\", "\x00", ":"))
        or not _DEPLOYMENT_ID_RE.match(raw_id)
    ):
        raise ValueError(
            f"{context}: invalid deploymentId {raw_id!r}; must match "
            f"{_DEPLOYMENT_ID_RE.pattern} without path separators or '..'."
        )
    return raw_id


def _extract_id_from_name(name: str) -> str | None:
    """Extract `<deployment_id>` from `projects/.../deployments/<id>`."""
    marker = "/deployments/"
    if marker in name:
        return name.rsplit(marker, 1)[-1]
    return None


def _deployment_to_raw_dict(deployment: Any) -> dict[str, Any]:
    """Convert a CES Deployment proto or mapping to a camelCase dict."""
    if isinstance(deployment, Mapping):
        return dict(deployment)
    pb = getattr(deployment, "_pb", deployment)
    if isinstance(pb, ProtoMessage):
        data = MessageToDict(pb, preserving_proto_field_name=False)
        profile = data.get("channelProfile")
        if isinstance(profile, dict):
            # Proto JSON elides false scalars. An absent YAML field means
            # "leave unchanged" to update_deployment's field mask.
            profile.setdefault("disableDtmf", False)
            profile.setdefault("disableBargeInControl", False)
        return data
    raise TypeError(
        "Expected a CES Deployment proto or mapping, "
        f"got {type(deployment).__name__}."
    )


def _is_build_metadata_deployment(data: Mapping[str, Any]) -> bool:
    """Return True when ``data`` is a ``cxas build`` channel-metadata YAML."""
    return (
        ("profileId" in data or "brandId" in data)
        and "deploymentId" not in data
        and "appVersion" not in data
        and "experimentConfig" not in data
    )


def _deployment_to_yaml_dict(deployment: Any) -> dict[str, Any]:
    """Convert a CES ``Deployment`` into a clean camelCase YAML dictionary.

    Extracts ``deploymentId`` from the resource ``name`` (or existing
    ``deploymentId`` field) and strips volatile server-managed envelope fields
    (``name``, ``createTime``, ``updateTime``, ``etag``).
    """
    raw = _deployment_to_raw_dict(deployment)
    raw_id = raw.get("deploymentId")
    if not raw_id and isinstance(raw.get("name"), str):
        raw_id = _extract_id_from_name(raw["name"])
    dep_id = _validate_deployment_id(raw_id, context="CES Deployment")

    cleaned: dict[str, Any] = {"deploymentId": dep_id}
    for key in (
        "displayName",
        "appVersion",
        "channelProfile",
        "experimentConfig",
    ):
        val = raw.get(key)
        if val is not None and val not in ("", {}):
            cleaned[key] = val

    for volatile in _VOLATILE_DEPLOYMENT_KEYS:
        cleaned.pop(volatile, None)
    return cleaned


def _resolve_deployments_dir(app_root: Path | str) -> tuple[Path, Path]:
    """Validate ``app_root`` and return ``(root, dep_dir)``."""
    raw_root = Path(app_root)
    if raw_root.is_symlink():
        raise ValueError(f"Symlinks are not permitted as app_root: {raw_root}")
    root = raw_root.resolve()
    if not root.is_dir():
        raise ValueError(f"App root directory does not exist: {root}")

    dep_dir = root / "deployments"
    if dep_dir.is_symlink():
        raise ValueError(
            f"Symlinks are not permitted in deployments directory: {dep_dir}"
        )
    if dep_dir.exists():
        if not dep_dir.is_dir():
            raise ValueError(
                f"Expected deployments directory, found file: {dep_dir}"
            )
        assert_no_symlink_in_path(dep_dir, root, label="deployments directory")
    return root, dep_dir


def _iter_deployment_entries(dep_dir: Path) -> list[Path]:
    """Return sorted entries of ``dep_dir``, rejecting any symlink."""
    entries = sorted(dep_dir.iterdir())
    for entry in entries:
        if entry.is_symlink():
            raise ValueError(
                f"Symlinks are not permitted in deployments directory: {entry}"
            )
    return entries


def export_deployments_to_dir(
    deployments_client: Any, app_root: Path | str
) -> list[Path]:
    """Export live CES Deployments to ``<app_root>/deployments/<id>.yaml``.

    Preserves existing ``cxas build`` channel-metadata YAMLs without deleting
    or pruning them, validates every ``deploymentId``, and rejects symlinks
    under ``<app_root>/deployments``.
    """
    _root, dep_dir = _resolve_deployments_dir(app_root)
    if dep_dir.exists():
        _iter_deployment_entries(dep_dir)

    live_deployments = deployments_client.list_deployments()
    payloads: list[tuple[str, dict[str, Any]]] = []
    seen_ids: set[str] = set()
    for dep in live_deployments:
        doc = _deployment_to_yaml_dict(dep)
        dep_id = doc["deploymentId"]
        if dep_id in seen_ids:
            raise ValueError(f"Duplicate deploymentId from CES API: {dep_id!r}")
        seen_ids.add(dep_id)
        payloads.append((dep_id, doc))

    payloads.sort(key=lambda item: item[0])
    if not payloads:
        return []

    dep_dir.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    for dep_id, doc in payloads:
        out_path = dep_dir / f"{dep_id}.yaml"
        assert_no_symlink_in_path(
            out_path, dep_dir, label="deployments directory"
        )
        out_path.write_text(
            yaml.safe_dump(
                doc,
                sort_keys=True,
                allow_unicode=True,
                default_flow_style=False,
            ),
            encoding="utf-8",
        )
        written.append(out_path)
    return written


def _resolve_enum_member(enum_cls: type[Enum], raw_value: Any) -> str:
    """Resolve an enum string by member name or wire value."""
    if not isinstance(raw_value, str) or not raw_value.strip():
        raise ValueError("must be a non-empty string")
    upper = raw_value.strip().upper()
    member = enum_cls.__members__.get(upper)
    if member is not None:
        return member.name
    for cand in enum_cls:
        if isinstance(cand.value, str) and cand.value.upper() == upper:
            return cand.name
    valid = sorted(
        {m.name for m in enum_cls} | {str(m.value) for m in enum_cls}
    )
    raise ValueError(f"invalid value {raw_value!r}; expected one of {valid}")


def _normalize_app_version(app_version: str, app_name: str | None) -> str:
    """Expand a bare version ID when ``app_name`` is set."""
    if app_version and not app_version.startswith("projects/") and app_name:
        return f"{app_name}/versions/{app_version}"
    return app_version


class _WidgetSecuritySpec(BaseModel):
    enable_public_access: StrictBool | None = Field(
        None, alias="enablePublicAccess"
    )
    enable_origin_check: StrictBool | None = Field(
        None, alias="enableOriginCheck"
    )
    allowed_origins: list[StrictStr] | None = Field(
        None, alias="allowedOrigins"
    )
    enable_recaptcha: StrictBool | None = Field(None, alias="enableRecaptcha")


class _WebWidgetSpec(BaseModel):
    security_settings: _WidgetSecuritySpec | None = Field(
        None, alias="securitySettings"
    )
    modality: str | None = None
    theme: str | None = None
    web_widget_title: StrictStr | None = Field(
        default=None, alias="webWidgetTitle"
    )

    @field_validator("modality", mode="before")
    @classmethod
    def _val_modality(cls, v: Any) -> str | None:
        if v is None:
            return None
        return _resolve_enum_member(Deployments.Modality, v)

    @field_validator("theme", mode="before")
    @classmethod
    def _val_theme(cls, v: Any) -> str | None:
        if v is None:
            return None
        return _resolve_enum_member(Deployments.Theme, v)


class _ChannelProfileSpec(BaseModel):
    profile_id: StrictStr | None = Field(None, alias="profileId")
    channel_type: str | None = Field(default=None, alias="channelType")
    disable_dtmf: StrictBool | None = Field(default=None, alias="disableDtmf")
    disable_barge_in_control: StrictBool | None = Field(
        default=None, alias="disableBargeInControl"
    )
    noise_suppression_level: str | None = Field(
        default=None, alias="noiseSuppressionLevel"
    )
    persona_property: str | None = Field(default=None, alias="personaProperty")
    web_widget_config: _WebWidgetSpec | None = Field(
        default=None, alias="webWidgetConfig"
    )

    @field_validator("channel_type", mode="before")
    @classmethod
    def _val_channel_type(cls, v: Any) -> str | None:
        if v is None:
            return None
        return _resolve_enum_member(Deployments.ChannelType, v)

    @field_validator("noise_suppression_level", mode="before")
    @classmethod
    def _val_noise_suppression(cls, v: Any) -> str | None:
        if v is None:
            return None
        if not isinstance(v, str) or not v.strip():
            raise ValueError("noiseSuppressionLevel must be a non-empty string")
        return Deployments.validate_noise_suppression_level(v.strip())

    @field_validator("persona_property", mode="before")
    @classmethod
    def _val_persona(cls, v: Any) -> str | None:
        if v is None:
            return None
        raw = v.get("persona") if isinstance(v, Mapping) else v
        return _resolve_enum_member(Deployments.Persona, raw)


class _TrafficAllocationSpec(BaseModel):
    id: StrictStr | None = None
    app_version: StrictStr = Field(alias="appVersion")
    traffic_percentage: StrictInt = Field(
        default=0, alias="trafficPercentage", ge=0, le=100
    )

    @field_validator("app_version")
    @classmethod
    def _val_non_empty(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("appVersion must be a non-empty string")
        return v


class _VersionReleaseSpec(BaseModel):
    state: str | None = None

    @field_validator("state")
    @classmethod
    def _val_release_state(cls, value: str) -> str:
        return _resolve_enum_member(types.ExperimentConfig.State, value)

    traffic_allocations: list[_TrafficAllocationSpec] | None = Field(
        default=None, alias="trafficAllocations"
    )


class _ExperimentConfigSpec(BaseModel):
    version_release: _VersionReleaseSpec | None = Field(
        default=None, alias="versionRelease"
    )


def _build_traffic_split(
    allocs: list[_TrafficAllocationSpec], app_name: str | None
) -> dict[str, int]:
    """Validate and normalize traffic allocations into ``{version: pct}``."""
    traffic_split: dict[str, int] = {}
    for alloc in allocs:
        ver = _normalize_app_version(alloc.app_version, app_name)
        if ver in traffic_split:
            raise ValueError(
                f"duplicate appVersion {ver!r} in trafficAllocations."
            )
        traffic_split[ver] = alloc.traffic_percentage
    if len(traffic_split) < 2:
        raise ValueError(
            "trafficAllocations requires at least two distinct app versions."
        )
    if sum(traffic_split.values()) != 100:
        raise ValueError(
            "trafficAllocations percentages must sum to 100 "
            f"(got {sum(traffic_split.values())})."
        )
    return traffic_split


class _DeploymentYamlSpec(BaseModel):
    display_name: StrictStr | None = Field(default=None, alias="displayName")
    app_version: StrictStr | None = Field(default=None, alias="appVersion")
    channel_profile: _ChannelProfileSpec | None = Field(
        default=None, alias="channelProfile"
    )
    experiment_config: _ExperimentConfigSpec | None = Field(
        default=None, alias="experimentConfig"
    )

    @field_validator("display_name")
    @classmethod
    def _val_display_name(cls, v: str | None) -> str | None:
        if v is not None and not v.strip():
            raise ValueError("displayName must be a non-empty string")
        return v

    def to_sync_fields(self, app_name: str | None) -> dict[str, Any]:
        """Flatten validated spec into ``Deployments`` API kwargs."""
        fields: dict[str, Any] = {}
        if self.display_name is not None:
            fields["display_name"] = self.display_name
        if self.app_version is not None:
            fields["app_version"] = _normalize_app_version(
                self.app_version, app_name
            )
        if self.channel_profile is not None:
            fields.update(
                self.channel_profile.model_dump(
                    exclude_none=True, exclude={"web_widget_config"}
                )
            )
            if self.channel_profile.web_widget_config is not None:
                fields.update(
                    self.channel_profile.web_widget_config.model_dump(
                        exclude_none=True
                    )
                )
        vr = (
            self.experiment_config.version_release
            if self.experiment_config is not None
            else None
        )
        if vr is not None and vr.traffic_allocations:
            fields["traffic_split"] = _build_traffic_split(
                vr.traffic_allocations, app_name
            )
            if vr.state is not None:
                fields["release_state"] = vr.state
            allocation_ids = {
                _normalize_app_version(a.app_version, app_name): a.id
                for a in vr.traffic_allocations
                if a.id is not None
            }
            if allocation_ids:
                fields["allocation_ids"] = allocation_ids
        return fields


def _load_deployment_yaml(path: Path) -> dict[str, Any]:
    """Read and parse one deployment YAML file into a root mapping."""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ValueError(
            f"Failed to read deployment file {path}: {exc}"
        ) from exc
    try:
        data = yaml.load(text, Loader=Yaml12SafeLoader)
    except yaml.YAMLError as exc:
        raise ValueError(
            f"Invalid YAML in deployment file {path}: {exc}"
        ) from exc

    if data is None:
        raise ValueError(f"Empty deployment YAML file: {path}")
    if not isinstance(data, dict):
        raise ValueError(
            f"Expected a YAML mapping at root of deployment file: {path}"
        )
    return data


def _parse_deployment_yaml_file(
    path: Path, app_name: str | None
) -> tuple[str, dict[str, Any]] | None:
    """Parse one deployment YAML file; returns None for build-metadata YAMLs."""
    data = _load_deployment_yaml(path)
    if _is_build_metadata_deployment(data):
        return None

    dep_id = _validate_deployment_id(
        data.get("deploymentId", path.stem), context=str(path)
    )
    try:
        spec = _DeploymentYamlSpec.model_validate(data)
        fields = spec.to_sync_fields(app_name)
    except (ValidationError, ValueError) as exc:
        raise ValueError(f"{path}: {exc}") from exc
    return dep_id, fields


def _collect_deployment_specs(
    dep_dir: Path, app_name: str | None
) -> tuple[list[tuple[str, dict[str, Any], Path]], list[str]]:
    """Parse every YAML in ``dep_dir`` into ``(specs, skipped_filenames)``."""
    skipped: list[str] = []
    specs: list[tuple[str, dict[str, Any], Path]] = []
    seen_ids: set[str] = set()
    for entry in _iter_deployment_entries(dep_dir):
        if not entry.is_file() or entry.suffix.lower() not in YAML_EXTENSIONS:
            continue
        assert_no_symlink_in_path(entry, dep_dir, label="deployments directory")
        parsed = _parse_deployment_yaml_file(entry, app_name)
        if parsed is None:
            skipped.append(entry.name)
            continue
        dep_id, fields = parsed
        if dep_id in seen_ids:
            raise ValueError(
                f"Duplicate deploymentId {dep_id!r} in deployments directory."
            )
        seen_ids.add(dep_id)
        specs.append((dep_id, fields, entry))
    return specs, skipped


def _require_create_fields(
    dep_id: str, fields: Mapping[str, Any], src_path: Path
) -> None:
    """Validate the fields required to create a brand-new deployment."""
    if not fields.get("display_name"):
        raise ValueError(
            f"{src_path}: displayName is required to create new "
            f"deployment {dep_id!r}."
        )
    if fields.get("app_version") is None and "traffic_split" not in fields:
        raise ValueError(
            f"{src_path}: appVersion (or experimentConfig traffic "
            f"split) is required to create new deployment {dep_id!r}."
        )


def validate_deployments_dir(app_root: Path | str) -> None:
    """Parse and validate ``<app_root>/deployments`` without any API calls.

    Lets ``cxas push --sync-deployments`` fail on a malformed deployment YAML
    before the app itself is uploaded.
    """
    _root, dep_dir = _resolve_deployments_dir(app_root)
    if dep_dir.exists():
        _collect_deployment_specs(dep_dir, None)


def sync_deployments_from_dir(
    deployments_client: Any, app_root: Path | str
) -> dict[str, list[str]]:
    """Sync ``<app_root>/deployments/*.{yaml,yml}`` via the CES Deployments API.

    Skips ``cxas build`` channel-metadata YAMLs cleanly (recording their
    filenames under ``"skipped"``), validates all deployment configs before
    issuing mutations, and calls ``update_deployment`` for existing IDs or
    ``create_deployment`` for new IDs.
    """
    _root, dep_dir = _resolve_deployments_dir(app_root)
    if not dep_dir.exists():
        return {"created": [], "updated": [], "skipped": []}

    app_name = getattr(deployments_client, "app_name", None)
    specs, skipped = _collect_deployment_specs(dep_dir, app_name)

    created: list[str] = []
    updated: list[str] = []
    if not specs:
        return {"created": created, "updated": updated, "skipped": skipped}

    existing_ids = {
        dep_id
        for dep in deployments_client.list_deployments()
        if (dep_id := _extract_id_from_name(getattr(dep, "name", "")))
    }

    # Pre-validate required fields for all new deployments before mutating.
    for dep_id, fields, src_path in specs:
        if dep_id not in existing_ids:
            _require_create_fields(dep_id, fields, src_path)

    for dep_id, fields, _src_path in specs:
        if dep_id in existing_ids:
            deployments_client.update_deployment(dep_id, **fields)
            updated.append(dep_id)
            continue
        create_kwargs: dict[str, Any] = {
            "deployment_id": dep_id,
            "display_name": fields["display_name"],
            "app_version": fields.get("app_version") or "",
        }
        for opt_key in _OPTIONAL_CREATE_KWARGS:
            if opt_key in fields:
                create_kwargs[opt_key] = fields[opt_key]
        deployments_client.create_deployment(**create_kwargs)
        created.append(dep_id)

    return {"created": created, "updated": updated, "skipped": skipped}


__all__ = [
    "export_deployments_to_dir",
    "sync_deployments_from_dir",
    "validate_deployments_dir",
]
