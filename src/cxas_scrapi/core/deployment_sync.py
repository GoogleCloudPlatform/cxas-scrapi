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

"""Directory YAML and SHA-deduped distribution sync for CES Deployments."""

from __future__ import annotations

import contextlib
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

import yaml
from pydantic import ValidationError

from cxas_scrapi.core import deployment_sync_specs as specs_mod
from cxas_scrapi.core.contracts import validate_pinnable_app_version
from cxas_scrapi.core.deployment_sync_specs import (
    BrandDeploymentSyncResult,
    BrandUploadGroup,
    DistributionMemberArtifact,
)
from cxas_scrapi.core.deployments import Deployments
from cxas_scrapi.utils.yaml_utils import (
    YAML_EXTENSIONS,
    Yaml12SafeLoader,
    assert_no_symlink_in_path,
)

__all__ = [
    "BrandDeploymentSyncResult",
    "BrandUploadGroup",
    "DistributionMemberArtifact",
    "export_deployments_to_dir",
    "pin_distribution_deployments",
    "plan_brand_upload_groups",
    "sync_deployments_from_dir",
    "sync_distribution_brand",
    "sync_pulled_deployments",
    "sync_pushed_deployments",
    "validate_deployments_dir",
]

_CES_KEYS = ("deploymentId", "appVersion", "experimentConfig")
_DEP_DIR = "deployments directory"


def _resolve_dep_dir(app_root: Path | str) -> Path:
    raw = Path(app_root)
    if raw.is_symlink():
        raise ValueError(f"Symlinks are not permitted as app_root: {raw}")
    root = raw.resolve()
    if not root.is_dir():
        raise ValueError(f"App root directory does not exist: {root}")
    dep_dir = root / "deployments"
    assert_no_symlink_in_path(dep_dir, root, label=_DEP_DIR)
    if dep_dir.exists() and not dep_dir.is_dir():
        raise ValueError(f"Expected deployments dir, found file: {dep_dir}")
    return dep_dir


def _iter_dep_entries(dep_dir: Path) -> list[Path]:
    entries = sorted(dep_dir.iterdir())
    for entry in entries:
        if entry.is_symlink():
            err = f"Symlinks are not permitted in {_DEP_DIR}: {entry}"
            raise ValueError(err)
    return entries


def export_deployments_to_dir(client: Any, app_root: Path | str) -> list[Path]:
    """Export live CES Deployments to ``<app_root>/deployments/<id>.yaml``."""
    dep_dir = _resolve_dep_dir(app_root)
    if dep_dir.exists():
        _iter_dep_entries(dep_dir)
    payloads: dict[str, dict[str, Any]] = {}
    for dep in client.list_deployments():
        doc = specs_mod.deployment_to_yaml_dict(dep)
        if (did := doc["deploymentId"]) in payloads:
            raise ValueError(f"Duplicate deploymentId from CES API: {did!r}")
        payloads[did] = doc
    if not payloads:
        return []
    dep_dir.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    dump_kw = {"sort_keys": True, "allow_unicode": True}
    for did in sorted(payloads):
        out = dep_dir / f"{did}.yaml"
        assert_no_symlink_in_path(out, dep_dir, label=_DEP_DIR)
        txt = yaml.safe_dump(payloads[did], default_flow_style=False, **dump_kw)
        out.write_text(txt, "utf-8")
        written.append(out)
    return written


def _parse_dep_yaml(
    path: Path, app_name: str | None
) -> tuple[str, dict[str, Any]] | None:
    try:
        data = yaml.load(path.read_text("utf-8"), Loader=Yaml12SafeLoader)
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        raise ValueError(f"Failed to load {path}: {exc}") from exc
    if data is None:
        raise ValueError(f"Empty deployment YAML file: {path}")
    if not isinstance(data, dict):
        raise ValueError(f"Expected YAML mapping in {path}")
    is_meta = "profileId" in data or "brandId" in data
    if is_meta and not any(k in data for k in _CES_KEYS):
        return None
    raw_id = data.get("deploymentId", path.stem)
    did = specs_mod.validate_deployment_id(raw_id, context=str(path))
    try:
        spec = specs_mod.DeploymentYamlSpec.model_validate(data)
        return did, spec.to_sync_fields(app_name)
    except (ValidationError, ValueError) as exc:
        raise ValueError(f"{path}: {exc}") from exc


def _collect_specs(
    dep_dir: Path, app_name: str | None
) -> tuple[dict[str, tuple[dict[str, Any], Path]], list[str]]:
    skipped: list[str] = []
    specs: dict[str, tuple[dict[str, Any], Path]] = {}
    for entry in _iter_dep_entries(dep_dir):
        if not entry.is_file() or entry.suffix.lower() not in YAML_EXTENSIONS:
            continue
        assert_no_symlink_in_path(entry, dep_dir, label=_DEP_DIR)
        if (parsed := _parse_dep_yaml(entry, app_name)) is None:
            skipped.append(entry.name)
            continue
        did, fields = parsed
        if did in specs:
            raise ValueError(f"Duplicate deploymentId {did!r} in {dep_dir}.")
        specs[did] = (fields, entry)
    return specs, skipped


def validate_deployments_dir(app_root: Path | str) -> None:
    """Parse and validate ``<app_root>/deployments`` without API calls."""
    if (dep_dir := _resolve_dep_dir(app_root)).exists():
        _collect_specs(dep_dir, None)


def _list_existing_ids(client: Any) -> set[str]:
    return {
        did
        for dep in client.list_deployments()
        if (did := specs_mod.extract_deployment_id(getattr(dep, "name", "")))
    }


def _apply_dir_specs(
    client: Any,
    specs: Mapping[str, tuple[dict[str, Any], Path]],
    existing: set[str],
) -> tuple[list[str], list[str]]:
    created, updated = [], []
    opt_keys = specs_mod.OPTIONAL_CREATE_KWARGS
    for did, (fields, _) in specs.items():
        if did in existing:
            client.update_deployment(did, **fields)
            updated.append(did)
        else:
            client.create_deployment(
                deployment_id=did,
                display_name=fields["display_name"],
                app_version=fields.get("app_version") or "",
                **{k: fields[k] for k in opt_keys if k in fields},
            )
            created.append(did)
    return created, updated


def _require_create_fields(
    did: str, fields: Mapping[str, Any], src: Path
) -> None:
    if not fields.get("display_name"):
        raise ValueError(f"{src}: displayName required for {did!r}.")
    if not fields.get("app_version") and "traffic_split" not in fields:
        err = f"{src}: appVersion or trafficAllocations required for {did!r}."
        raise ValueError(err)


def sync_deployments_from_dir(
    client: Any, app_root: Path | str
) -> dict[str, list[str]]:
    """Sync ``<app_root>/deployments/*.{yaml,yml}`` via Deployments API."""
    dep_dir = _resolve_dep_dir(app_root)
    if not dep_dir.exists():
        return {"created": [], "updated": [], "skipped": []}
    specs, skipped = _collect_specs(dep_dir, getattr(client, "app_name", None))
    if not specs:
        return {"created": [], "updated": [], "skipped": skipped}
    existing = _list_existing_ids(client)
    for did, (fields, src) in specs.items():
        if did not in existing:
            _require_create_fields(did, fields, src)
    created, updated = _apply_dir_specs(client, specs, existing)
    return {"created": created, "updated": updated, "skipped": skipped}


def sync_pulled_deployments(
    apps_client: Any, app_name: str, pulled_app_root: Path | str
) -> list[Path]:
    """Export live CES Deployments to ``<pulled_app_root>/deployments``."""
    dep_client = Deployments(app_name=app_name, creds=apps_client.creds)
    out = Path(pulled_app_root)
    exported = export_deployments_to_dir(dep_client, out)
    print(f"Synced {len(exported)} deployment(s) to {out / 'deployments'}.")
    return exported


def sync_pushed_deployments(
    apps_client: Any,
    app_name: str,
    app_dir: Path | str,
    *,
    on_error: Callable[[], None] | None = None,
) -> dict[str, list[str]]:
    """Sync ``<app_dir>/deployments/*.yaml`` after push and print summary."""
    try:
        dep_client = Deployments(app_name=app_name, creds=apps_client.creds)
        s = sync_deployments_from_dir(dep_client, Path(app_dir))
    except BaseException:
        if on_error is not None:
            on_error()
        raise
    nc, nu, ns = len(s["created"]), len(s["updated"]), len(s["skipped"])
    print(f"Synced deployments: {nc} created, {nu} updated, {ns} skipped.")
    return s


def _validate_members(
    members: Sequence[DistributionMemberArtifact],
) -> set[str]:
    if not members:
        raise ValueError("At least one distribution member is required.")
    seen_keys: set[str] = set()
    seen_ids: set[str] = set()
    for m in members:
        if not m.dep_key.strip() or m.dep_key in seen_keys:
            raise ValueError(f"Invalid or duplicate member key {m.dep_key!r}.")
        seen_keys.add(m.dep_key)
        did = specs_mod.validate_deployment_id(
            m.deployment_id, context=f"member '{m.dep_key}'"
        )
        if did in seen_ids:
            raise ValueError(f"Duplicate deployment_id {did!r}.")
        seen_ids.add(did)
        if not m.zip_sha256.strip():
            raise ValueError(f"Member '{m.dep_key}' requires zip_sha256.")
    return seen_keys


def plan_brand_upload_groups(
    members: Sequence[DistributionMemberArtifact],
    *,
    draft_member: str | None = None,
) -> list[BrandUploadGroup]:
    """Group members by ``zip_sha256``, ordering ``draft_member`` last."""
    known = _validate_members(members)
    if draft_member is not None and draft_member not in known:
        err = f"draft_member {draft_member!r} not in {sorted(known)}."
        raise ValueError(err)
    by_sha: dict[str, list[DistributionMemberArtifact]] = {}
    draft_sha: str | None = None
    for m in sorted(members, key=lambda x: x.dep_key):
        by_sha.setdefault(m.zip_sha256, []).append(m)
        if m.dep_key == draft_member:
            draft_sha = m.zip_sha256
    ordered = sorted(
        by_sha.items(),
        key=lambda kv: (kv[0] == draft_sha, kv[1][0].dep_key, kv[0]),
    )
    return [BrandUploadGroup(s, g[0].zip_path, tuple(g)) for s, g in ordered]


def _sync_members(
    brand: str,
    members: Sequence[DistributionMemberArtifact],
    versions_by_sha: Mapping[str, str],
    ch_kw: Mapping[str, dict[str, str]],
    client: Any,
) -> tuple[list[str], list[str]]:
    existing, created, updated = _list_existing_ids(client), [], []
    for m in sorted(members, key=lambda x: x.dep_key):
        ver = versions_by_sha[m.zip_sha256]
        if m.deployment_id in existing:
            client.update_deployment(m.deployment_id, app_version=ver)
            updated.append(m.deployment_id)
        else:
            client.create_deployment(
                deployment_id=m.deployment_id,
                display_name=m.display_name or f"{brand} {m.dep_key}",
                app_version=ver,
                **ch_kw[m.dep_key],
            )
            created.append(m.deployment_id)
    return created, updated


def pin_distribution_deployments(
    brand: str,
    app_name: str,
    members: Sequence[DistributionMemberArtifact],
    concrete_version: str,
    *,
    deployments_client: Any,
) -> tuple[list[str], list[str]]:
    """Pin all declared deployments for ``brand`` to one concrete version."""
    ver = validate_pinnable_app_version(concrete_version, app_name=app_name)
    _validate_members(members)
    res_ch = specs_mod.resolve_channel_create_kwargs
    ch_kw = {m.dep_key: res_ch(m.channel, m.modality) for m in members}
    by_sha = {m.zip_sha256: ver for m in members}
    return _sync_members(brand, members, by_sha, ch_kw, deployments_client)


def _version_display_name(
    brand: str, grp: BrandUploadGroup, *, total: int, prefix: str | None
) -> str:
    sfx = "" if total == 1 else f"-{'+'.join(m.dep_key for m in grp.members)}"
    return f"{prefix}{sfx}" if prefix else f"{brand}{sfx}-{grp.zip_sha256[:8]}"


def sync_distribution_brand(
    brand: str,
    app_name: str,
    members: Sequence[DistributionMemberArtifact],
    *,
    versions_client: Any,
    deployments_client: Any,
    upload_bytes_fn: Callable[[bytes, bool], str | None],
    content_by_sha: Mapping[str, bytes],
    draft_member: str | None = None,
    version_display_prefix: str | None = None,
    version_description: str | None = None,
    overwrite: bool = True,
    group_context: Callable[[], contextlib.AbstractContextManager[Any]]
    | None = None,
) -> BrandDeploymentSyncResult:
    """Upload unique brand archives serially, snapshot versions, and sync."""
    groups = plan_brand_upload_groups(members, draft_member=draft_member)
    res_ch = specs_mod.resolve_channel_create_kwargs
    ch_kw = {m.dep_key: res_ch(m.channel, m.modality) for m in members}
    if missing := [
        g.zip_sha256 for g in groups if g.zip_sha256 not in content_by_sha
    ]:
        raise ValueError(
            f"Missing archive bytes for brand '{brand}' SHA-256(s): {missing}."
        )
    eff_ow = len(groups) > 1 or overwrite
    eff_app, order, vers, desc = app_name, [], {}, version_description or ""
    for g in groups:
        vname = _version_display_name(
            brand, g, total=len(groups), prefix=version_display_prefix
        )
        with group_context() if group_context else contextlib.nullcontext():
            got = upload_bytes_fn(content_by_sha[g.zip_sha256], eff_ow)
            eff_app = got or eff_app
            ver = versions_client.create_version(
                display_name=vname, description=desc
            )
        vers[g.zip_sha256] = validate_pinnable_app_version(
            getattr(ver, "name", None), app_name=eff_app
        )
        order.append(g.zip_sha256)
    created, updated = _sync_members(
        brand, members, vers, ch_kw, deployments_client
    )
    return BrandDeploymentSyncResult(
        brand, eff_app, tuple(order), vers, created, updated, draft_member
    )
