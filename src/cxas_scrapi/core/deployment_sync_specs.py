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

"""YAML specs, version guards, and channel mappings for deployment sync."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Annotated, Any

from google.cloud.ces_v1beta import types
from google.protobuf.json_format import MessageToDict
from google.protobuf.message import Message as ProtoMessage
from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    StrictStr,
)
from pydantic.alias_generators import to_camel

from cxas_scrapi.core.contracts import (
    CHANNEL_PROFILE_TYPES,
    DEPLOYMENTS_SEGMENT,
    VERSIONS_SEGMENT,
    reject_draft_app_version,
)
from cxas_scrapi.core.deployments import Deployments

if TYPE_CHECKING:
    from enum import Enum
    from pathlib import Path

__all__ = [
    "DEPLOYMENT_ID_RE",
    "MODALITY_TO_WEB_WIDGET",
    "OPTIONAL_CREATE_KWARGS",
    "BrandDeploymentSyncResult",
    "BrandUploadGroup",
    "DeploymentYamlSpec",
    "DistributionMemberArtifact",
    "deployment_to_yaml_dict",
    "extract_deployment_id",
    "normalize_app_version",
    "resolve_channel_create_kwargs",
    "validate_deployment_id",
]

DEPLOYMENT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
_PROJECTS_PREFIX = "projects/"
_EXPORT_KEYS = (
    "displayName",
    "appVersion",
    "channelProfile",
    "experimentConfig",
)
_CH, _MOD = Deployments.ChannelType, Deployments.Modality
MODALITY_TO_WEB_WIDGET: dict[str, str] = {
    "TEXT": _MOD.CHAT_ONLY.value,
    "AUDIO": _MOD.VOICE_ONLY.value,
    "MULTIMODAL": _MOD.CHAT_AND_VOICE.value,
}
OPTIONAL_CREATE_KWARGS = (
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


@dataclass(frozen=True)
class DistributionMemberArtifact:
    """One built distribution member artifact bound to a CES deployment."""

    dep_key: str
    deployment_id: str
    channel: str
    modality: str
    zip_path: Path
    zip_sha256: str
    display_name: str | None = None


@dataclass(frozen=True)
class BrandUploadGroup:
    """One unique-SHA archive upload shared by one or more deployments."""

    zip_sha256: str
    zip_path: Path
    members: tuple[DistributionMemberArtifact, ...]


@dataclass(frozen=True)
class BrandDeploymentSyncResult:
    """Outcome of syncing all deployments for one distribution brand."""

    brand: str
    app_name: str
    upload_order: tuple[str, ...]
    versions_by_sha: dict[str, str]
    created: list[str]
    updated: list[str]
    draft_member: str | None


def extract_deployment_id(name: str) -> str | None:
    """Extract the trailing deployment ID from a CES resource name."""
    seg = DEPLOYMENTS_SEGMENT
    return name.rsplit(seg, 1)[-1] if seg in name else None


def _deployment_to_raw_dict(dep: Any) -> dict[str, Any]:
    if isinstance(dep, Mapping):
        return dict(dep)
    if not isinstance(pb := getattr(dep, "_pb", dep), ProtoMessage):
        raise TypeError(
            f"Expected Deployment proto or mapping, got {type(dep).__name__}."
        )
    data = MessageToDict(pb, preserving_proto_field_name=False)
    if isinstance(profile := data.get("channelProfile"), dict):
        profile.setdefault("disableDtmf", False)
        profile.setdefault("disableBargeInControl", False)
    return data


def deployment_to_yaml_dict(dep: Any) -> dict[str, Any]:
    """Convert a CES Deployment proto or mapping into a clean YAML dict."""
    raw = _deployment_to_raw_dict(dep)
    raw_id = raw.get("deploymentId")
    if not raw_id and isinstance(raw.get("name"), str):
        raw_id = extract_deployment_id(raw["name"])
    doc: dict[str, Any] = {
        "deploymentId": validate_deployment_id(raw_id, context="CES Deployment")
    }
    for key in _EXPORT_KEYS:
        if (val := raw.get(key)) is not None and val not in ("", {}):
            doc[key] = val
    return doc


def validate_deployment_id(raw_id: Any, *, context: str) -> str:
    """Validate a deployment identifier to prevent path traversal."""
    if not isinstance(raw_id, str) or not raw_id.strip():
        raise ValueError(f"{context}: deploymentId must be a non-empty string.")
    if ".." in raw_id or not DEPLOYMENT_ID_RE.match(raw_id):
        raise ValueError(f"{context}: invalid deploymentId {raw_id!r}.")
    return raw_id


def normalize_app_version(app_version: str, app_name: str | None) -> str:
    """Reject draft versions and expand bare IDs when ``app_name`` is set."""
    s = reject_draft_app_version(app_version)
    if s and not s.startswith(_PROJECTS_PREFIX) and app_name:
        return f"{app_name}{VERSIONS_SEGMENT}{s}"
    return s


def resolve_enum_member(enum_cls: type[Enum], raw_value: Any) -> str:
    """Resolve an enum string by member name or wire value."""
    if not isinstance(raw_value, str) or not raw_value.strip():
        raise ValueError("must be a non-empty string")
    upper = raw_value.strip().upper()
    for cand in enum_cls:
        if cand.name == upper or (
            isinstance(cand.value, str) and cand.value.upper() == upper
        ):
            return cand.name
    valid = sorted(
        {m.name for m in enum_cls} | {str(m.value) for m in enum_cls}
    )
    raise ValueError(f"invalid value {raw_value!r}; expected one of {valid}")


def resolve_channel_create_kwargs(
    channel: str, modality: str
) -> dict[str, str]:
    """Map distribution ``channel`` and ``modality`` to API kwargs."""
    ch = CHANNEL_PROFILE_TYPES.get(channel.strip().upper())
    if ch is None:
        raise ValueError(f"Unsupported channel {channel!r}.")
    kw = {"channel_type": ch}
    if ch == _CH.WEB_UI.value:
        mod = MODALITY_TO_WEB_WIDGET.get(modality.strip().upper())
        if mod is None:
            raise ValueError(f"Unsupported WEB_UI modality {modality!r}.")
        kw["modality"] = mod
    return kw


def _opt_enum(enum_cls: type[Enum]) -> Any:
    return BeforeValidator(
        lambda v: None if v is None else resolve_enum_member(enum_cls, v)
    )


def _val_noise(v: Any) -> str | None:
    if v is None:
        return None
    if not isinstance(v, str) or not v.strip():
        raise ValueError("noiseSuppressionLevel must be a non-empty string")
    return Deployments.validate_noise_suppression_level(v.strip())


def _val_persona(v: Any) -> str | None:
    if v is None:
        return None
    if isinstance(v, Mapping):
        if extra := sorted(set(v) - {"persona"}):
            raise ValueError(f"personaProperty unexpected field(s): {extra}")
        v = v.get("persona")
    return resolve_enum_member(Deployments.Persona, v)


def _val_app_ver(v: str) -> str:
    if not v.strip():
        raise ValueError("appVersion must be a non-empty string")
    return reject_draft_app_version(v)


def _val_display_name(v: str) -> str:
    if not v.strip():
        raise ValueError("displayName must be a non-empty string")
    return v


_AppVerStr = Annotated[StrictStr, AfterValidator(_val_app_ver)]
_DisplayStr = Annotated[StrictStr, AfterValidator(_val_display_name)]
_ModStr = Annotated[str | None, _opt_enum(_MOD)]
_ThemeStr = Annotated[str | None, _opt_enum(Deployments.Theme)]
_ChanStr = Annotated[str | None, _opt_enum(_CH)]
_NoiseStr = Annotated[str | None, BeforeValidator(_val_noise)]
_PersonaStr = Annotated[str | None, BeforeValidator(_val_persona)]
_StateStr = Annotated[str | None, _opt_enum(types.ExperimentConfig.State)]


class _CamelModel(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, extra="forbid")


class WidgetSecuritySpec(_CamelModel):
    enable_public_access: StrictBool | None = None
    enable_origin_check: StrictBool | None = None
    allowed_origins: list[StrictStr] | None = None
    enable_recaptcha: StrictBool | None = None


class WebWidgetSpec(_CamelModel):
    security_settings: WidgetSecuritySpec | None = None
    modality: _ModStr = None
    theme: _ThemeStr = None
    web_widget_title: StrictStr | None = None


class ChannelProfileSpec(_CamelModel):
    profile_id: StrictStr | None = None
    channel_type: _ChanStr = None
    disable_dtmf: StrictBool | None = None
    disable_barge_in_control: StrictBool | None = None
    noise_suppression_level: _NoiseStr = None
    persona_property: _PersonaStr = None
    web_widget_config: WebWidgetSpec | None = None

    def to_sync_fields(self) -> dict[str, Any]:
        fields = self.model_dump(
            exclude_none=True, exclude={"web_widget_config"}
        )
        if self.web_widget_config is not None:
            fields.update(self.web_widget_config.model_dump(exclude_none=True))
        return fields


class TrafficAllocationSpec(_CamelModel):
    id: StrictStr | None = None
    app_version: _AppVerStr
    traffic_percentage: StrictInt = Field(0, ge=0, le=100)


def build_traffic_split(
    allocs: list[TrafficAllocationSpec], app_name: str | None
) -> dict[str, int]:
    """Validate and normalize traffic allocations into ``{version: pct}``."""
    split: dict[str, int] = {}
    for a in allocs:
        if (ver := normalize_app_version(a.app_version, app_name)) in split:
            err = f"duplicate appVersion {ver!r} in trafficAllocations."
            raise ValueError(err)
        split[ver] = a.traffic_percentage
    if len(split) < 2:
        raise ValueError("trafficAllocations requires at least two versions.")
    if (total := sum(split.values())) != 100:
        raise ValueError(f"trafficAllocations must sum to 100 (got {total}).")
    return split


class VersionReleaseSpec(_CamelModel):
    state: _StateStr = None
    traffic_allocations: list[TrafficAllocationSpec] | None = None

    def to_sync_fields(self, app_name: str | None) -> dict[str, Any]:
        if not self.traffic_allocations:
            return {}
        split = build_traffic_split(self.traffic_allocations, app_name)
        fields: dict[str, Any] = {"traffic_split": split}
        if self.state is not None:
            fields["release_state"] = self.state
        if ids := {
            normalize_app_version(a.app_version, app_name): a.id
            for a in self.traffic_allocations
            if a.id is not None
        }:
            fields["allocation_ids"] = ids
        return fields


class ExperimentConfigSpec(_CamelModel):
    version_release: VersionReleaseSpec | None = None


class DeploymentYamlSpec(_CamelModel):
    deployment_id: StrictStr | None = None
    display_name: _DisplayStr | None = None
    app_version: _AppVerStr | None = None
    channel_profile: ChannelProfileSpec | None = None
    experiment_config: ExperimentConfigSpec | None = None

    def to_sync_fields(self, app_name: str | None) -> dict[str, Any]:
        fields: dict[str, Any] = {}
        if self.display_name is not None:
            fields["display_name"] = self.display_name
        if self.app_version is not None:
            fields["app_version"] = normalize_app_version(
                self.app_version, app_name
            )
        if self.channel_profile is not None:
            fields.update(self.channel_profile.to_sync_fields())
        if (ec := self.experiment_config) and ec.version_release is not None:
            fields.update(ec.version_release.to_sync_fields(app_name))
        return fields
