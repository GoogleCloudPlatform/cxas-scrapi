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
from google.protobuf.json_format import MessageToDict
from google.protobuf.message import Message as ProtoMessage

from cxas_scrapi.core.deployments import Deployments
from cxas_scrapi.utils.yaml_utils import Yaml12SafeLoader

if TYPE_CHECKING:
    from enum import Enum

_VOLATILE_DEPLOYMENT_KEYS = frozenset(
    {"name", "createTime", "updateTime", "etag"}
)
_DEPLOYMENT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_YAML_EXTS = frozenset({".yaml", ".yml"})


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


def _assert_safe_dir_entry(path: Path, root: Path, *, label: str) -> None:
    """Reject symlinks and paths resolving outside ``root``."""
    resolved_root = root.resolve()
    curr = path
    checked: list[Path] = []
    while True:
        checked.append(curr)
        if curr in (root, resolved_root, curr.parent):
            break
        curr = curr.parent
    for node in checked:
        if node.is_symlink():
            raise ValueError(f"Symlinks are not permitted in {label}: {node}")
    resolved = path.resolve()
    if resolved != resolved_root and resolved_root not in resolved.parents:
        raise ValueError(f"Path escapes {label} ({resolved_root}): {path}")


def _extract_id_from_name(name: str) -> str | None:
    """Extract `<deployment_id>` from `projects/.../deployments/<id>`."""
    marker = "/deployments/"
    if marker in name:
        return name.rsplit(marker, 1)[-1]
    return None


def _enum_to_str(value: Any) -> str | None:
    if value is None:
        return None
    if hasattr(value, "name") and isinstance(value.name, str):
        return value.name
    if isinstance(value, str):
        return value
    return str(value)


_STRING_FIELDS = (
    ("name", "name"),
    ("deployment_id", "deploymentId"),
    ("display_name", "displayName"),
    ("app_version", "appVersion"),
)
_WEB_WIDGET_ENUM_FIELDS = (("modality", "modality"), ("theme", "theme"))
_OPTIONAL_CREATE_KWARGS = (
    "channel_type",
    "modality",
    "theme",
    "web_widget_title",
    "disable_dtmf",
    "disable_barge_in_control",
    "persona_property",
    "noise_suppression_level",
    "traffic_split",
)


def _web_widget_to_dict(wwc: Any) -> dict[str, Any]:
    if isinstance(wwc, Mapping):
        return dict(wwc)
    out: dict[str, Any] = {}
    for attr, key in _WEB_WIDGET_ENUM_FIELDS:
        val = _enum_to_str(getattr(wwc, attr, None))
        if val:
            out[key] = val
    title = getattr(wwc, "web_widget_title", None)
    if isinstance(title, str) and title:
        out["webWidgetTitle"] = title
    return out


def _channel_profile_to_dict(cp: Any) -> dict[str, Any]:
    if isinstance(cp, Mapping):
        return dict(cp)
    out: dict[str, Any] = {}
    ch_type = _enum_to_str(getattr(cp, "channel_type", None))
    if ch_type:
        out["channelType"] = ch_type
    if getattr(cp, "disable_dtmf", False):
        out["disableDtmf"] = True
    if getattr(cp, "disable_barge_in_control", False):
        out["disableBargeInControl"] = True
    nsl = getattr(cp, "noise_suppression_level", None)
    if isinstance(nsl, str) and nsl:
        out["noiseSuppressionLevel"] = nsl
    pp = getattr(cp, "persona_property", None)
    if pp is not None:
        persona = (
            pp.get("persona")
            if isinstance(pp, Mapping)
            else _enum_to_str(getattr(pp, "persona", None))
        )
        if persona:
            out["personaProperty"] = {"persona": persona}
    wwc = getattr(cp, "web_widget_config", None)
    if wwc is not None:
        wwc_dict = _web_widget_to_dict(wwc)
        if wwc_dict:
            out["webWidgetConfig"] = wwc_dict
    return out


def _experiment_config_to_dict(exp: Any) -> dict[str, Any]:
    if isinstance(exp, Mapping):
        return dict(exp)
    if hasattr(exp, "_pb") and isinstance(exp._pb, ProtoMessage):
        return MessageToDict(exp._pb, preserving_proto_field_name=False)
    vr = getattr(exp, "version_release", None)
    if vr is None:
        return {}
    allocs_out: list[dict[str, Any]] = []
    for alloc in getattr(vr, "traffic_allocations", ()) or ():
        a_ver = getattr(alloc, "app_version", None)
        a_pct = getattr(alloc, "traffic_percentage", None)
        if a_ver is not None and a_pct is not None:
            allocs_out.append(
                {"appVersion": str(a_ver), "trafficPercentage": int(a_pct)}
            )
    if not allocs_out:
        return {}
    vr_dict: dict[str, Any] = {"trafficAllocations": allocs_out}
    state = _enum_to_str(getattr(vr, "state", None))
    if state:
        vr_dict["state"] = state
    return {"versionRelease": vr_dict}


def _deployment_to_raw_dict(deployment: Any) -> dict[str, Any]:
    """Convert a CES Deployment proto, mapping, or duck-typed object to dict."""
    if isinstance(deployment, Mapping):
        return dict(deployment)
    if hasattr(deployment, "_pb") and isinstance(deployment._pb, ProtoMessage):
        return MessageToDict(deployment._pb, preserving_proto_field_name=False)
    if isinstance(deployment, ProtoMessage):
        return MessageToDict(deployment, preserving_proto_field_name=False)

    out: dict[str, Any] = {}
    for attr, key in _STRING_FIELDS:
        val = getattr(deployment, attr, None)
        if isinstance(val, str) and val:
            out[key] = val
    cp = getattr(deployment, "channel_profile", None)
    if cp is not None:
        cp_dict = _channel_profile_to_dict(cp)
        if cp_dict:
            out["channelProfile"] = cp_dict
    exp = getattr(deployment, "experiment_config", None)
    if exp is not None:
        exp_dict = _experiment_config_to_dict(exp)
        if exp_dict:
            out["experimentConfig"] = exp_dict
    return out


def is_build_metadata_deployment(data: Mapping[str, Any]) -> bool:
    """Return True when ``data`` is a ``cxas build`` channel-metadata YAML."""
    return (
        ("profileId" in data or "brandId" in data)
        and "deploymentId" not in data
        and "appVersion" not in data
        and "experimentConfig" not in data
    )


def deployment_to_yaml_dict(deployment: Any) -> dict[str, Any]:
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
        _assert_safe_dir_entry(dep_dir, root, label="deployments directory")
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
        doc = deployment_to_yaml_dict(dep)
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
        _assert_safe_dir_entry(out_path, dep_dir, label="deployments directory")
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


def _resolve_enum_member_name(
    enum_cls: type[Enum],
    raw_value: Any,
    *,
    field_label: str,
    path: Path,
) -> str:
    """Resolve an enum string by member name OR wire value (e.g. proto enum)."""
    if not isinstance(raw_value, str) or not raw_value.strip():
        raise ValueError(f"{path}: {field_label} must be a non-empty string.")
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
    raise ValueError(
        f"{path}: invalid {field_label} {raw_value!r}; expected one of {valid}."
    )


def _normalize_app_version(app_version: str, app_name: str | None) -> str:
    """Expand a bare version ID when ``app_name`` is set."""
    if app_version and not app_version.startswith("projects/") and app_name:
        return f"{app_name}/versions/{app_version}"
    return app_version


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


def _parse_persona_property(pp: Any, path: Path) -> str:
    if isinstance(pp, dict):
        return _resolve_enum_member_name(
            Deployments.Persona,
            pp.get("persona"),
            field_label="channelProfile.personaProperty.persona",
            path=path,
        )
    if isinstance(pp, str) and pp.strip():
        return _resolve_enum_member_name(
            Deployments.Persona,
            pp,
            field_label="channelProfile.personaProperty",
            path=path,
        )
    raise ValueError(
        f"{path}: channelProfile.personaProperty must be a string "
        "or mapping with 'persona'."
    )


def _parse_noise_suppression_level(nsl: Any, path: Path) -> str:
    if not isinstance(nsl, str) or not nsl.strip():
        raise ValueError(
            f"{path}: channelProfile.noiseSuppressionLevel must be a "
            "non-empty string."
        )
    nsl_norm = nsl.strip().lower()
    if nsl_norm not in Deployments.VALID_NOISE_SUPPRESSION_LEVELS:
        raise ValueError(
            f"{path}: invalid channelProfile.noiseSuppressionLevel "
            f"{nsl!r}; expected one of "
            f"{list(Deployments.VALID_NOISE_SUPPRESSION_LEVELS)}."
        )
    return nsl_norm


def _parse_web_widget_config(wwc: Any, path: Path) -> dict[str, Any]:
    if not isinstance(wwc, dict):
        raise ValueError(
            f"{path}: channelProfile.webWidgetConfig must be a mapping."
        )
    fields: dict[str, Any] = {}
    for key, _ in _WEB_WIDGET_ENUM_FIELDS:
        if wwc.get(key) is not None:
            enum_cls = (
                Deployments.Modality if key == "modality" else Deployments.Theme
            )
            fields[key] = _resolve_enum_member_name(
                enum_cls,
                wwc[key],
                field_label=f"webWidgetConfig.{key}",
                path=path,
            )
    if wwc.get("webWidgetTitle") is not None:
        if not isinstance(wwc["webWidgetTitle"], str):
            raise ValueError(
                f"{path}: webWidgetConfig.webWidgetTitle must be a string."
            )
        fields["web_widget_title"] = wwc["webWidgetTitle"]
    return fields


def _parse_channel_profile(cp: Any, path: Path) -> dict[str, Any]:
    if not isinstance(cp, dict):
        raise ValueError(f"{path}: channelProfile must be a mapping.")
    fields: dict[str, Any] = {}
    if cp.get("channelType") is not None:
        fields["channel_type"] = _resolve_enum_member_name(
            Deployments.ChannelType,
            cp["channelType"],
            field_label="channelProfile.channelType",
            path=path,
        )
    for key, attr in (
        ("disableDtmf", "disable_dtmf"),
        ("disableBargeInControl", "disable_barge_in_control"),
    ):
        if cp.get(key) is not None:
            if not isinstance(cp[key], bool):
                raise ValueError(
                    f"{path}: channelProfile.{key} must be a boolean."
                )
            fields[attr] = cp[key]
    if cp.get("noiseSuppressionLevel") is not None:
        fields["noise_suppression_level"] = _parse_noise_suppression_level(
            cp["noiseSuppressionLevel"], path
        )
    if cp.get("personaProperty") is not None:
        fields["persona_property"] = _parse_persona_property(
            cp["personaProperty"], path
        )
    if cp.get("webWidgetConfig") is not None:
        fields.update(_parse_web_widget_config(cp["webWidgetConfig"], path))
    return fields


def _parse_traffic_allocation(
    item: Any, path: Path, app_name: str | None
) -> tuple[str, int]:
    if not isinstance(item, dict):
        raise ValueError(f"{path}: each trafficAllocation must be a mapping.")
    a_ver = item.get("appVersion")
    a_pct = item.get("trafficPercentage")
    if not isinstance(a_ver, str) or not a_ver.strip():
        raise ValueError(
            f"{path}: trafficAllocation.appVersion must be a non-empty string."
        )
    if (
        isinstance(a_pct, bool)
        or not isinstance(a_pct, int)
        or not (0 <= a_pct <= 100)
    ):
        raise ValueError(
            f"{path}: trafficAllocation.trafficPercentage must "
            "be an integer in [0, 100]."
        )
    return _normalize_app_version(a_ver, app_name), a_pct


def _parse_experiment_config(
    exp: Any, path: Path, app_name: str | None
) -> dict[str, int] | None:
    """Return the ``traffic_split`` mapping, or None when not configured."""
    if not isinstance(exp, dict):
        raise ValueError(f"{path}: experimentConfig must be a mapping.")
    vr = exp.get("versionRelease")
    if vr is not None and not isinstance(vr, dict):
        raise ValueError(
            f"{path}: experimentConfig.versionRelease must be a mapping."
        )
    allocs = vr.get("trafficAllocations") if vr is not None else None
    if allocs is None:
        return None
    if not isinstance(allocs, list):
        raise ValueError(f"{path}: trafficAllocations must be a list.")
    traffic_split: dict[str, int] = {}
    for item in allocs:
        norm_ver, a_pct = _parse_traffic_allocation(item, path, app_name)
        if norm_ver in traffic_split:
            raise ValueError(
                f"{path}: duplicate appVersion {norm_ver!r} in "
                "trafficAllocations."
            )
        traffic_split[norm_ver] = a_pct
    if not traffic_split:
        return None
    if len(traffic_split) < 2:
        raise ValueError(
            f"{path}: trafficAllocations requires at least two "
            "distinct app versions."
        )
    if sum(traffic_split.values()) != 100:
        raise ValueError(
            f"{path}: trafficAllocations percentages must sum "
            f"to 100 (got {sum(traffic_split.values())})."
        )
    return traffic_split


def _parse_deployment_yaml_file(
    path: Path, app_name: str | None
) -> tuple[str, dict[str, Any]] | None:
    """Parse one deployment YAML file; returns None for build-metadata YAMLs."""
    data = _load_deployment_yaml(path)
    if is_build_metadata_deployment(data):
        return None

    dep_id = _validate_deployment_id(
        data.get("deploymentId", path.stem), context=str(path)
    )
    fields: dict[str, Any] = {}

    dn = data.get("displayName")
    if dn is not None:
        if not isinstance(dn, str) or not dn.strip():
            raise ValueError(f"{path}: displayName must be a non-empty string.")
        fields["display_name"] = dn

    av = data.get("appVersion")
    if av is not None:
        if not isinstance(av, str):
            raise ValueError(f"{path}: appVersion must be a string.")
        fields["app_version"] = _normalize_app_version(av, app_name)

    cp = data.get("channelProfile")
    if cp is not None:
        fields.update(_parse_channel_profile(cp, path))

    exp = data.get("experimentConfig")
    if exp is not None:
        traffic_split = _parse_experiment_config(exp, path, app_name)
        if traffic_split is not None:
            fields["traffic_split"] = traffic_split

    return dep_id, fields


def _collect_deployment_specs(
    dep_dir: Path, app_name: str | None
) -> tuple[list[tuple[str, dict[str, Any], Path]], list[str]]:
    """Parse every YAML in ``dep_dir`` into ``(specs, skipped_filenames)``."""
    skipped: list[str] = []
    specs: list[tuple[str, dict[str, Any], Path]] = []
    seen_ids: set[str] = set()
    for entry in _iter_deployment_entries(dep_dir):
        if not entry.is_file() or entry.suffix.lower() not in _YAML_EXTS:
            continue
        _assert_safe_dir_entry(entry, dep_dir, label="deployments directory")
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
        deployment_to_yaml_dict(dep)["deploymentId"]
        for dep in deployments_client.list_deployments()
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
    "deployment_to_yaml_dict",
    "export_deployments_to_dir",
    "is_build_metadata_deployment",
    "sync_deployments_from_dir",
]
