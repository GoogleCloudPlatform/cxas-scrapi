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

"""GitOps-native ephemeral CES workspaces.

A *workspace* is an ephemeral CES App spun up from a local Git feature branch
via ``cxas workspace up`` (or an automated ``[CI] PR-*`` app). Workspace
ownership and TTL live in ``App.metadata`` under ``cxas.*`` keys:

* ``cxas.workspace`` -- ``{"owner", "branch", "created"}``
* ``cxas.expiry``    -- ISO-8601 UTC timestamp after which ``cleanup`` deletes
* ``cxas.team``      -- optional team name for filtering
* ``cxas.parent``    -- optional parent app reference (legacy ``cxas branch``)

Any app without workspace metadata (and not matching ``[CI] PR-*``) is *not* a
workspace and is refused by ``delete_workspace`` / ``workspace down``.
"""

from __future__ import annotations

import copy
import dataclasses
import datetime
import hashlib
import json
import logging
import math
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml
from google.api_core import exceptions as gexc

from cxas_scrapi.collab.metadata import (
    EXPIRY_KEY,
    LOCK_KEY,
    LOCK_POLICY_KEY,
    METADATA_PREFIX,
    TEAM_KEY,
    WORKSPACE_KEY,
    AppMetadataStore,
    current_user,
)
from cxas_scrapi.utils.envs import (
    ENV_SIBLING_ENV_FILE,
    ENVS_REL_DIR,
    LOCAL_ENVS_SUBDIR,
    EnvNotFoundError,
    ResolvedEnv,
    guard_env_var_conflict,
    guard_protected_mutation,
    load_env,
    resolve_project_root,
)

if TYPE_CHECKING:
    from google.cloud.ces_v1beta import types

    from cxas_scrapi.core.apps import Apps

logger = logging.getLogger(__name__)

DEFAULT_TTL_DAYS = 14.0
DEFAULT_CI_TTL_HOURS = 24.0
CI_PR_PREFIX = "[CI] PR-"
CI_PR_APP_RE = re.compile(r"^\[CI\] PR-\d+(?:\s|$)|^\[CI\] PR Test\s+\S+")
WS_LOCAL_ENV_FILENAME = "ws.yaml"
WS_LOCAL_ENV_DIR = ENVS_REL_DIR / LOCAL_ENVS_SUBDIR
SHARED_BRANCHES = frozenset(
    {"main", "master", "dev", "qa", "uat", "prod", "production"}
)


class NotAWorkspaceError(ValueError):
    """Raised when attempting to delete an app that is not a workspace."""


class NotOwnerError(PermissionError):
    """Raised when deleting another user's workspace without ``force``."""


class SharedBranchError(ValueError):
    """Raised when ``workspace up`` runs on a shared branch without name."""


class WorkspaceNotExpiredError(ValueError):
    """Raised when ``require_expired=True`` sees a non-expired workspace."""


# ---------------------------------------------------------------------------
# Time helpers
# ---------------------------------------------------------------------------


def _validate_positive_finite(value: float, label: str) -> float:
    """Validate that ``value`` is a positive finite number."""
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value <= 0
    ):
        raise ValueError(
            f"{label} must be a positive finite number, got {value!r}."
        )
    return float(value)


def utc_now() -> datetime.datetime:
    """Return the current time as a timezone-aware UTC datetime."""
    return datetime.datetime.now(datetime.timezone.utc)


def to_iso(dt: datetime.datetime) -> str:
    """Format a datetime as ``YYYY-MM-DDTHH:MM:SSZ`` (UTC)."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return (
        dt.astimezone(datetime.timezone.utc)
        .replace(microsecond=0)
        .strftime("%Y-%m-%dT%H:%M:%SZ")
    )


def parse_iso(value: Any) -> datetime.datetime | None:
    """Parse an ISO-8601 timestamp (``Z`` suffix allowed); None on failure."""
    if not value or not isinstance(value, str):
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt


def expiry_from_ttl(
    ttl_days: float, now: datetime.datetime | None = None
) -> str:
    """Return the ISO expiry timestamp ``ttl_days`` from ``now``."""
    valid_days = _validate_positive_finite(ttl_days, "ttl_days")
    ref = now or utc_now()
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=datetime.timezone.utc)
    try:
        return to_iso(ref + datetime.timedelta(days=valid_days))
    except OverflowError as e:
        raise ValueError(f"ttl_days is too large: {ttl_days!r}.") from e


# ---------------------------------------------------------------------------
# Git & naming helpers
# ---------------------------------------------------------------------------


def current_git_branch(cwd: str | Path | None = None) -> str | None:
    """Return the current Git branch name, or None if detached / not a repo."""
    try:
        res = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=str(cwd) if cwd else None,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if res.returncode == 0:
            branch = res.stdout.strip()
            if branch and branch != "HEAD":
                return branch
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def _slug(value: str, max_len: int = 32) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    if not cleaned:
        return "default"
    if len(cleaned) <= max_len:
        return cleaned
    digest = hashlib.sha256(value.encode("utf-8")).hexdigest()[:6]
    prefix_len = max(1, max_len - len(digest) - 1)
    prefix = cleaned[:prefix_len].rstrip("-") or "ws"
    return f"{prefix}-{digest}"


def default_workspace_display_name(user: str, branch: str) -> str:
    """Build deterministic display name ``ws/<user>/<branch-slug>``."""
    local_user = (user or "user").split("@", 1)[0]
    user_slug = _slug(local_user, max_len=24)
    branch_slug = _slug(branch, max_len=40)
    return f"ws/{user_slug}/{branch_slug}"


def default_workspace_env_filename(branch_or_name: str | None) -> str:
    """Return ``ws-<slug>.yaml`` or ``ws.yaml``."""
    if branch_or_name and branch_or_name.strip():
        return f"ws-{_slug(branch_or_name.strip(), max_len=40)}.yaml"
    return WS_LOCAL_ENV_FILENAME


def is_ci_pr_app_name(display_name: str) -> bool:
    """Return True if ``display_name`` is a ``[CI] PR-*`` / ``PR Test`` app."""
    if not isinstance(display_name, str):
        return False
    return bool(CI_PR_APP_RE.match(display_name))


# ---------------------------------------------------------------------------
# Metadata decoding & WorkspaceInfo
# ---------------------------------------------------------------------------


def decode_cxas_metadata(app: Any) -> dict[str, Any]:
    """Return ``cxas.*`` keys of ``app.metadata`` (prefix stripped, decoded)."""
    raw = getattr(app, "metadata", None) or {}
    try:
        items = dict(raw).items()
    except (TypeError, ValueError):
        return {}
    result: dict[str, Any] = {}
    for key, value in items:
        if not isinstance(key, str) or not key.startswith(METADATA_PREFIX):
            continue
        short = key[len(METADATA_PREFIX) :]
        try:
            result[short] = json.loads(value)
        except (TypeError, ValueError):
            result[short] = value
    return result


def _timestamp_to_iso(value: Any) -> str:
    """Best-effort conversion of a proto timestamp / datetime to ISO text."""
    if not value:
        return ""
    if isinstance(value, datetime.datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=datetime.timezone.utc)
        return to_iso(value)
    if hasattr(value, "ToDatetime"):
        try:
            dt = value.ToDatetime()
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=datetime.timezone.utc)
            return to_iso(dt)
        except (ValueError, OverflowError):
            return ""
    return str(value)


def _as_nonempty_str(value: Any) -> str | None:
    """Return stripped string if ``value`` is a non-empty str, else None."""
    if isinstance(value, str):
        stripped = value.strip()
        return stripped or None
    return None


@dataclasses.dataclass
class WorkspaceInfo:
    """Collaboration & lifecycle view of one CES app."""

    name: str
    display_name: str
    parent_app: str | None = None
    parent_seq: int | None = None
    team: str | None = None
    owner: str | None = None
    branch: str | None = None
    source_env: str | None = None
    expiry: str | None = None
    last_change: str = ""
    create_time: str = ""
    is_ci: bool = False
    has_workspace_marker: bool = False

    @property
    def is_workspace(self) -> bool:
        """True if app has ``cxas.parent``, ``cxas.workspace``, or CI PR."""
        return bool(
            self.parent_app
            or self.owner
            or self.is_ci
            or self.has_workspace_marker
        )

    def is_expired(
        self,
        now: datetime.datetime | None = None,
        *,
        ci_ttl_hours: float = DEFAULT_CI_TTL_HOURS,
    ) -> bool:
        """True if workspace expiry (or CI PR age threshold) has passed."""
        ref = now or utc_now()
        if ref.tzinfo is None:
            ref = ref.replace(tzinfo=datetime.timezone.utc)
        expiry_dt = parse_iso(self.expiry)
        if expiry_dt is not None:
            return expiry_dt <= ref
        if self.is_ci:
            valid_hours = _validate_positive_finite(
                ci_ttl_hours, "ci_ttl_hours"
            )
            ts = parse_iso(self.last_change) or parse_iso(self.create_time)
            if ts is not None:
                try:
                    return (ref - ts) >= datetime.timedelta(hours=valid_hours)
                except OverflowError:
                    return False
        return False

    def to_dict(self) -> dict[str, Any]:
        """Serialize workspace view for ``--json`` output."""
        data = dataclasses.asdict(self)
        data.pop("has_workspace_marker", None)
        data["is_workspace"] = self.is_workspace
        data["expired"] = self.is_expired()
        return data


def workspace_info_from_app(app: Any) -> WorkspaceInfo:
    """Build a :class:`WorkspaceInfo` from an ``App`` proto."""
    meta = decode_cxas_metadata(app)
    parent = meta.get("parent") if isinstance(meta.get("parent"), dict) else {}
    raw_ws = meta.get(WORKSPACE_KEY)
    ws_dict = raw_ws if isinstance(raw_ws, dict) else {}
    has_marker = bool(
        raw_ws is True
        or (isinstance(raw_ws, str) and raw_ws.strip().lower() == "true")
        or (isinstance(raw_ws, dict) and bool(raw_ws))
    )
    seq = parent.get("changelog_seq")
    try:
        seq = (
            int(seq) if seq is not None and not isinstance(seq, bool) else None
        )
    except (TypeError, ValueError):
        seq = None
    display_name = getattr(app, "display_name", "")
    if not isinstance(display_name, str):
        display_name = ""
    app_name = getattr(app, "name", "")
    if not isinstance(app_name, str):
        app_name = ""
    return WorkspaceInfo(
        name=app_name,
        display_name=display_name,
        parent_app=_as_nonempty_str(parent.get("app_name")),
        parent_seq=seq,
        team=_as_nonempty_str(meta.get(TEAM_KEY)),
        owner=_as_nonempty_str(ws_dict.get("owner")),
        branch=_as_nonempty_str(ws_dict.get("branch")),
        source_env=_as_nonempty_str(ws_dict.get("source_env")),
        expiry=_as_nonempty_str(meta.get(EXPIRY_KEY)),
        last_change=_timestamp_to_iso(getattr(app, "update_time", None)),
        create_time=_timestamp_to_iso(getattr(app, "create_time", None)),
        is_ci=is_ci_pr_app_name(display_name),
        has_workspace_marker=has_marker,
    )


def _user_matches(owner: str | None, user: str | None) -> bool:
    if not owner or not user:
        return False
    owner_l, user_l = owner.strip().lower(), user.strip().lower()
    if not owner_l or not user_l:
        return False
    if "@" in owner_l and "@" in user_l:
        return owner_l == user_l
    return owner_l.split("@", 1)[0] == user_l.split("@", 1)[0]


def list_workspaces(
    apps: Apps,
    *,
    parent: str | None = None,
    team: str | None = None,
    owner: str | None = None,
    include_ci: bool = False,
    include_all: bool = False,
) -> list[WorkspaceInfo]:
    """Scan the project's apps and return workspace views."""
    all_apps = list(apps.list_apps())
    by_name = {getattr(a, "name", ""): a for a in all_apps}
    parent_names: set[str] | None = None
    if parent:
        parent_names = {
            name
            for name, a in by_name.items()
            if parent in (name, getattr(a, "display_name", None))
            or name.rsplit("/", 1)[-1] == parent
        } or {parent}

    result: list[WorkspaceInfo] = []
    for app in all_apps:
        info = workspace_info_from_app(app)
        if not include_all:
            if not info.is_workspace:
                continue
            if info.is_ci and not include_ci and not info.owner:
                continue
        if parent_names is not None and info.parent_app not in parent_names:
            continue
        if team and (info.team or "") != team:
            continue
        if owner and not _user_matches(info.owner, owner):
            continue
        result.append(info)
    result.sort(key=lambda i: (i.team or "", i.display_name))
    return result


def find_app(apps: Apps, identifier: str) -> Any:
    """Resolve an app by resource name, trailing id, or display name."""
    if identifier.startswith("projects/"):
        return apps.get_app(app_name=identifier)
    all_apps = list(apps.list_apps())
    exact = [
        a for a in all_apps if getattr(a, "display_name", "") == identifier
    ]
    if len(exact) == 1:
        return exact[0]
    if len(exact) > 1:
        names = ", ".join(getattr(a, "name", "") for a in exact)
        raise LookupError(
            f"Multiple apps match display name '{identifier}' ({names}). "
            "Pass the full app resource name instead."
        )
    for candidate in all_apps:
        if getattr(candidate, "name", "").rsplit("/", 1)[-1] == identifier:
            return candidate
    raise LookupError(f"App '{identifier}' not found.")


def find_ci_pr_apps(apps: Apps, pr_num: str | int) -> list[Any]:
    """Return all ``[CI] PR-<num>`` or ``[CI] PR-<num> <agent>`` apps."""
    pr_str = str(pr_num).strip()
    if not pr_str.isdigit():
        raise ValueError(
            f"Invalid PR number '{pr_num}'; expected a numeric PR id."
        )
    pattern = re.compile(rf"^\[CI\] PR-{re.escape(pr_str)}(?:\s|$)")
    return [
        a
        for a in apps.list_apps()
        if pattern.match(getattr(a, "display_name", "") or "")
    ]


def foreign_owner(info: WorkspaceInfo, user: str | None = None) -> str | None:
    """Return ``info.owner`` if another user owns the workspace, else None."""
    if not info.owner:
        return None
    caller = user or current_user()
    return None if _user_matches(info.owner, caller) else info.owner


def _assert_workspace_expired(
    info: WorkspaceInfo,
    now: datetime.datetime | None,
    ci_ttl_hours: float,
) -> None:
    if not info.is_expired(now, ci_ttl_hours=ci_ttl_hours):
        expiry_desc = info.expiry or info.last_change or "no expiry"
        raise WorkspaceNotExpiredError(
            f"Workspace '{info.display_name}' ({info.name}) is no longer "
            f"expired ({expiry_desc})."
        )


def _assert_deletable_workspace(
    info: WorkspaceInfo,
    *,
    user: str | None,
    force: bool,
) -> None:
    if not info.is_workspace:
        raise NotAWorkspaceError(
            f"'{info.display_name}' ({info.name}) is not a workspace "
            "(missing cxas.workspace / cxas.parent metadata). "
            "Use `cxas delete` for regular apps."
        )
    owner = foreign_owner(info, user=user)
    if owner and not force:
        raise NotOwnerError(
            f"Workspace '{info.display_name}' is owned by {owner}, not you. "
            "Pass --force to delete another user's workspace."
        )


def _delete_expired_app(
    apps: Apps,
    app_obj: types.App,
    now: datetime.datetime | None,
    ci_ttl_hours: float,
) -> None:
    etag = app_obj.etag
    if not etag:
        raise RuntimeError(
            f"Missing etag for {app_obj.name}; "
            "refusing expired-workspace deletion."
        )
    try:
        apps.delete_app(app_name=app_obj.name, force=True, etag=etag)
    except (gexc.Aborted, gexc.FailedPrecondition):
        latest = apps.get_app(app_name=app_obj.name)
        if latest.etag != etag:
            _assert_workspace_expired(
                workspace_info_from_app(latest), now, ci_ttl_hours
            )
        raise


def delete_workspace(
    apps: Apps,
    app: Any,
    *,
    user: str | None = None,
    force: bool = False,
    require_expired: bool = False,
    ci_ttl_hours: float = DEFAULT_CI_TTL_HOURS,
    now: datetime.datetime | None = None,
) -> WorkspaceInfo:
    """Delete a workspace app, refusing non-workspaces and foreign owners."""
    info = (
        app if isinstance(app, WorkspaceInfo) else workspace_info_from_app(app)
    )
    _assert_deletable_workspace(info, user=user, force=force)
    # CES ListApps omits App.locked (returning False) and may return stale
    # metadata; always fetch the authoritative GetApp view and propagate errors.
    app_obj = apps.get_app(app_name=info.name)
    auth_info = workspace_info_from_app(app_obj)
    _assert_deletable_workspace(auth_info, user=user, force=force)
    if require_expired:
        _assert_workspace_expired(auth_info, now, ci_ttl_hours)
    auth_meta = decode_cxas_metadata(app_obj)
    if (
        getattr(app_obj, "locked", False) is True
        or LOCK_KEY in auth_meta
        or LOCK_POLICY_KEY in auth_meta
    ):
        caller = user or current_user()
        store = AppMetadataStore(info.name, apps=apps, user=caller)

        def _validate(fresh_app: types.App) -> None:
            _assert_workspace_expired(
                workspace_info_from_app(fresh_app), now, ci_ttl_hours
            )

        store.release_lock(
            caller,
            force=force,
            validate_app=_validate if require_expired else None,
        )
        if require_expired:
            if store.last_app is None or not store.last_app.etag:
                raise RuntimeError(
                    f"Missing etag for {info.name} after lock release; "
                    "refusing expired-workspace deletion."
                )
            app_obj = store.last_app
    if require_expired:
        _delete_expired_app(apps, app_obj, now, ci_ttl_hours)
    else:
        apps.delete_app(app_name=info.name, force=True)
    return auth_info


def expired_workspaces(
    apps: Apps,
    *,
    team: str | None = None,
    owner: str | None = None,
    all_users: bool = False,
    include_ci: bool = True,
    ci_ttl_hours: float = DEFAULT_CI_TTL_HOURS,
    now: datetime.datetime | None = None,
) -> list[WorkspaceInfo]:
    """Return expired workspaces (and optionally expired ``[CI] PR-*`` apps)."""
    valid_ci_hours = _validate_positive_finite(ci_ttl_hours, "ci_ttl_hours")
    effective_owner = None if all_users else (owner or current_user())
    ref = now or utc_now()
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=datetime.timezone.utc)
    candidates = list_workspaces(
        apps,
        team=team,
        owner=None,
        include_ci=include_ci,
    )
    expired: list[WorkspaceInfo] = []
    for info in candidates:
        if info.is_ci and not info.owner:
            if not include_ci:
                continue
        elif effective_owner and not _user_matches(info.owner, effective_owner):
            continue
        if info.is_expired(ref, ci_ttl_hours=valid_ci_hours):
            expired.append(info)
    return expired


def count_by_owner(infos: list[WorkspaceInfo]) -> dict[str, int]:
    """Group workspace counts by owner (using ``[CI]`` for CI apps)."""
    counts: dict[str, int] = {}
    for info in infos:
        key = info.owner or ("[CI]" if info.is_ci else "(unowned)")
        counts[key] = counts.get(key, 0) + 1
    return dict(sorted(counts.items()))


# ---------------------------------------------------------------------------
# GitOps `workspace up`
# ---------------------------------------------------------------------------


@dataclasses.dataclass
class WorkspaceUpResult:
    """Outcome of ``workspace_up``."""

    app_name: str
    display_name: str
    created: bool
    owner: str
    branch: str | None
    team: str | None
    expiry: str
    env_path: Path | None = None


def _pin_app_dict_display_name(cfg: dict[str, Any], display_name: str) -> None:
    """Set ``displayName`` on a flat or ``{'app': {...}}`` app override dict."""
    if isinstance(cfg.get("app"), dict):
        cfg["app"]["displayName"] = display_name
    else:
        cfg["displayName"] = display_name


def _pin_display_name(overrides: dict[str, Any], display_name: str) -> None:
    """Pin ``displayName`` inside ``app.json`` / ``app.yaml`` overrides.

    Handles both flat ``{"displayName": ...}`` and wrapped
    ``{"app": {"displayName": ...}}`` schemas used by ``merge_app_config_data``.
    """
    updated_cfg = False
    for cfg_name in ("app.json", "app.yaml"):
        cfg = overrides.get(cfg_name)
        if isinstance(cfg, dict):
            _pin_app_dict_display_name(cfg, display_name)
            updated_cfg = True
    if not updated_cfg:
        overrides["app.json"] = {"displayName": display_name}


def _serialize_env_path(path: str | Path, project_root: Path) -> str:
    """Serialize ``path`` relative to ``project_root`` when inside it."""
    resolved = Path(path).expanduser().resolve()
    root = project_root.expanduser().resolve()
    try:
        rel = resolved.relative_to(root)
        return "." if str(rel) == "." else rel.as_posix()
    except ValueError:
        return str(resolved)


def _serialize_env_file_path(
    path: str | Path, project_root: Path, declaring_dir: Path
) -> str:
    """Serialize ``env_file`` relative to ``project_root``, avoiding collisions.

    ``load_env`` resolves an explicit ``env_file`` relative to the env file's
    directory first and then falls back to ``project_root``. If a
    ``project_root``-relative path happens to collide with a different file in
    ``declaring_dir`` (for example, ``environment.json`` when
    ``envs/.local/environment.json`` also exists), serialize relative to
    ``declaring_dir`` so reloading resolves to the exact same file.
    """
    resolved = Path(path).expanduser().resolve()
    rel_proj = _serialize_env_path(resolved, project_root)
    cand_decl = (declaring_dir / rel_proj).resolve()
    if cand_decl.is_file() and cand_decl != resolved:
        try:
            return Path(
                os.path.relpath(resolved, declaring_dir.expanduser().resolve())
            ).as_posix()
        except ValueError:
            return str(resolved)
    return rel_proj


def _warn_if_not_gitignored(env_path: Path, project_root: Path) -> None:
    """Warn on stderr if ``env_path`` is inside Git and not ignored."""
    try:
        res = subprocess.run(
            ["git", "check-ignore", "-q", str(env_path)],
            cwd=str(project_root),
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if res.returncode == 1:
            print(
                f"Warning: '{env_path}' is not ignored by Git. Add "
                "'envs/.local/' to .gitignore to avoid committing ephemeral "
                "workspace envs.",
                file=sys.stderr,
            )
    except (OSError, subprocess.SubprocessError):
        pass


def cleanup_local_env_files(
    *,
    app_name: str,
    display_name: str,
    project_root: Path | None = None,
    extra_path: Path | None = None,
) -> list[Path]:
    """Remove generated ``envs/.local/ws*.yaml`` files for a workspace."""
    root = project_root or resolve_project_root()[0]
    local_dir = root / WS_LOCAL_ENV_DIR
    candidates: list[Path] = []
    seen_resolved: set[Path] = set()
    resolved_local_dir: Path | None = None
    if local_dir.is_dir():
        resolved_local_dir = local_dir.resolve()
        for pattern in ("ws*.yaml", "ws*.yml"):
            for cand in sorted(local_dir.glob(pattern)):
                if cand.is_symlink() or not cand.is_file():
                    continue
                resolved_cand = cand.resolve()
                if (
                    resolved_cand.parent != resolved_local_dir
                    or resolved_cand in seen_resolved
                ):
                    continue
                seen_resolved.add(resolved_cand)
                candidates.append(cand)
    if (
        extra_path is not None
        and resolved_local_dir is not None
        and not extra_path.is_symlink()
        and extra_path.is_file()
        and extra_path.name != ENV_SIBLING_ENV_FILE
        and extra_path.suffix.lower() in (".yaml", ".yml")
    ):
        resolved_extra = extra_path.resolve()
        if (
            resolved_extra.parent == resolved_local_dir
            and resolved_extra not in seen_resolved
        ):
            seen_resolved.add(resolved_extra)
            candidates.append(extra_path)

    app_id = app_name.rsplit("/", 1)[-1] if app_name else ""
    app_project: str | None = None
    app_location: str | None = None
    if app_name.startswith("projects/"):
        parts = app_name.split("/")
        if (
            len(parts) >= 4
            and parts[0] == "projects"
            and parts[2] == "locations"
        ):
            app_project = parts[1]
            app_location = parts[3]

    removed: list[Path] = []
    for path in candidates:
        try:
            raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError):
            continue
        if not isinstance(raw, dict):
            continue
        gcp_cfg = raw.get("gcp")
        if not isinstance(gcp_cfg, dict):
            continue
        if (
            app_project
            and gcp_cfg.get("project_id")
            and gcp_cfg.get("project_id") != app_project
        ):
            continue
        if (
            app_location
            and gcp_cfg.get("location")
            and gcp_cfg.get("location") != app_location
        ):
            continue
        raw_app_id = raw.get("app_id")
        matches_app_id = bool(
            app_id
            and isinstance(raw_app_id, str)
            and (raw_app_id == app_id or (app_name and raw_app_id == app_name))
        )
        matches_display = bool(
            display_name and raw.get("display_name") == display_name
        )
        if matches_app_id or matches_display:
            try:
                path.unlink()
                removed.append(path)
            except OSError:
                pass
    return removed


def _find_existing_workspace_app(apps_client: Apps, display_name: str) -> Any:
    """Find an existing app by exact ``display_name``, failing on duplicates."""
    all_apps = list(apps_client.list_apps())
    exact = [
        a for a in all_apps if getattr(a, "display_name", "") == display_name
    ]
    if len(exact) > 1:
        names = ", ".join(getattr(a, "name", "") for a in exact)
        raise RuntimeError(
            f"Found {len(exact)} existing apps with display name "
            f"'{display_name}' ({names}). Remove duplicates before running "
            "`workspace up`."
        )
    if len(exact) == 1:
        return exact[0]
    case_variants = [
        a
        for a in all_apps
        if isinstance(getattr(a, "display_name", None), str)
        and a.display_name.lower() == display_name.lower()
    ]
    if case_variants:
        variants = ", ".join(
            f"'{a.display_name}' ({getattr(a, 'name', '')})"
            for a in case_variants
        )
        raise RuntimeError(
            f"Found case-variant app(s) matching '{display_name}': {variants}. "
            "Use the exact name or choose a distinct --name."
        )
    return None


def _write_ws_local_env(
    *,
    env_path: Path,
    project_id: str,
    location: str,
    app_id: str,
    display_name: str,
    app_dir: str | None,
    env_file: str | None,
    base_env: ResolvedEnv | None,
) -> Path:
    """Emit gitignored ``envs/.local/ws-<branch>.yaml`` for the workspace."""
    payload: dict[str, Any] = {
        "protected": False,
        "locked": False,
        "description": f"Ephemeral workspace '{display_name}' (auto-generated)",
        "gcp": {
            "project_id": project_id,
            "location": location,
        },
        "app_id": app_id,
        "display_name": display_name,
    }
    if app_dir:
        payload["app_dir"] = app_dir
    if env_file:
        payload["env_file"] = env_file
    inherited_overrides: dict[str, dict[str, Any]] = {}
    app_override = (
        copy.deepcopy(base_env.app_overrides)
        if base_env is not None and base_env.app_overrides
        else {}
    )
    # Always keep the workspace displayName so subsequent
    # `cxas push --env ws-<branch>` never renames the workspace back to
    # tracked app.json's displayName. Serialize the already-folded
    # app_overrides under "app.json" so parent app.yaml never overrides a
    # child's app.json across extends:.
    _pin_app_dict_display_name(app_override, display_name)
    inherited_overrides["app.json"] = app_override
    if base_env is not None and base_env.gecx_config_overrides:
        inherited_overrides["gecx-config.json"] = copy.deepcopy(
            base_env.gecx_config_overrides
        )
    payload["overrides"] = inherited_overrides

    env_path.parent.mkdir(parents=True, exist_ok=True)
    env_path.write_text(
        yaml.safe_dump(payload, sort_keys=False), encoding="utf-8"
    )
    return env_path


def workspace_up(
    app_dir: str | None = None,
    *,
    project_id: str | None = None,
    location: str | None = None,
    branch: str | None = None,
    name: str | None = None,
    env: str | None = None,
    team: str | None = None,
    ttl_days: float = DEFAULT_TTL_DAYS,
    env_file: str | None = None,
    use_base_env_file: bool = True,
    write_env: bool = True,
    write_env_path: str | Path | None = None,
    allow_protected: bool = False,
    apps: Apps | None = None,
    user: str | None = None,
) -> WorkspaceUpResult:
    """Idempotently create or update an ephemeral workspace from ``app_dir``."""
    from cxas_scrapi.cli.app import _app_push  # noqa: PLC0415
    from cxas_scrapi.core.apps import Apps as AppsClient  # noqa: PLC0415

    # Validate TTL up front before pushing any app to CES.
    expiry = expiry_from_ttl(ttl_days)

    clean_name: str | None = None
    if name is not None:
        clean_name = name.strip()
        if not clean_name:
            raise ValueError("Workspace --name cannot be blank.")

    clean_branch = branch.strip() if branch is not None else None

    try:
        resolved_env: ResolvedEnv | None = load_env(env, start_dir=app_dir)
    except EnvNotFoundError:
        if app_dir is None:
            raise
        resolved_env = load_env(env, start_dir=None)
    guard_env_var_conflict(
        resolved_env,
        explicit_selectors={
            "--project-id": project_id,
            "--location": location,
        },
    )
    guard_protected_mutation(
        resolved_env,
        command="workspace up",
        allow_protected=allow_protected,
        print_banner=False,
    )
    if resolved_env is not None:
        project_root = resolved_env.project_root
        workspace_root = (
            resolved_env.workspace_root or resolve_project_root(project_root)[1]
        )
    else:
        project_root, workspace_root = resolve_project_root(app_dir)
    resolved_workspace_root = workspace_root.expanduser().resolve()

    eff_project_id = project_id or (
        resolved_env.gcp.project_id if resolved_env else None
    )
    eff_location = location or (
        resolved_env.gcp.location if resolved_env else None
    )
    if not eff_project_id or not eff_location:
        raise ValueError(
            "project_id and location are required (pass --project-id / "
            "--location or --env)."
        )

    eff_app_dir_raw = (
        app_dir
        or (
            str(resolved_env.app_dir)
            if resolved_env and resolved_env.app_dir
            else None
        )
        or "."
    )
    eff_app_dir_path = Path(eff_app_dir_raw).expanduser().resolve()
    eff_app_dir = str(eff_app_dir_path)

    caller = user or current_user()
    eff_branch = (
        clean_branch
        or current_git_branch(cwd=eff_app_dir)
        or current_git_branch(cwd=project_root)
    )

    if not clean_name:
        if not eff_branch:
            raise SharedBranchError(
                "Could not detect a Git feature branch. Checkout a feature "
                "branch or pass --name explicitly."
            )
        if eff_branch.lower() in SHARED_BRANCHES:
            raise SharedBranchError(
                f"Refusing to derive workspace name from shared branch "
                f"'{eff_branch}'. Switch to a feature branch or pass --name "
                "explicitly."
            )
        display_name = default_workspace_display_name(caller, eff_branch)
    else:
        display_name = clean_name

    # Resolve env_file with shared-dev and multi-env isolation guard:
    # --env-file > --no-env-file > envs/.local/<env>/environment.json
    # > envs/.local/environment.json (warns when overriding a base env_file)
    # > base env env_file
    local_env_root = (project_root / WS_LOCAL_ENV_DIR).resolve()
    isolated_ws_env = project_root / WS_LOCAL_ENV_DIR / ENV_SIBLING_ENV_FILE
    per_env_local_env: Path | None = None
    if resolved_env is not None and resolved_env.name:
        candidate = (
            project_root
            / WS_LOCAL_ENV_DIR
            / resolved_env.name
            / ENV_SIBLING_ENV_FILE
        )
        if candidate.is_file() and candidate.resolve().is_relative_to(
            local_env_root
        ):
            per_env_local_env = candidate.resolve()

    if env_file:
        eff_env_file_path: Path | None = Path(env_file).expanduser().resolve()
    elif not use_base_env_file:
        eff_env_file_path = None
    elif per_env_local_env is not None:
        eff_env_file_path = per_env_local_env
    elif isolated_ws_env.is_file():
        eff_env_file_path = isolated_ws_env.resolve()
        if resolved_env is not None and resolved_env.env_file:
            print(
                f"Warning: Global '{WS_LOCAL_ENV_DIR}/{ENV_SIBLING_ENV_FILE}' "
                f"is overriding env '{resolved_env.name}' env_file "
                f"('{resolved_env.env_file}'). For per-env isolation, place "
                f"it at '{WS_LOCAL_ENV_DIR}/{resolved_env.name}/"
                f"{ENV_SIBLING_ENV_FILE}' or pass --env-file explicitly.",
                file=sys.stderr,
            )
    elif resolved_env and resolved_env.env_file:
        eff_env_file_path = Path(resolved_env.env_file).expanduser().resolve()
        print(
            f"Warning: Workspace '{display_name}' is inheriting shared "
            f"env_file '{eff_env_file_path}' from env "
            f"'{resolved_env.name}'. To avoid writing into shared dev "
            f"resources (e.g. BQ/GCS), create '{WS_LOCAL_ENV_DIR}/"
            f"{resolved_env.name}/{ENV_SIBLING_ENV_FILE}' (or "
            f"'{WS_LOCAL_ENV_DIR}/{ENV_SIBLING_ENV_FILE}'), pass "
            "--env-file <isolated.json>, or pass --no-env-file.",
            file=sys.stderr,
        )
    else:
        eff_env_file_path = None

    eff_env_file = str(eff_env_file_path) if eff_env_file_path else None

    apps_client = apps or AppsClient(
        project_id=eff_project_id, location=eff_location
    )
    existing = _find_existing_workspace_app(apps_client, display_name)
    created = existing is None
    if existing is not None:
        existing_info = workspace_info_from_app(existing)
        if not existing_info.is_workspace:
            raise NotAWorkspaceError(
                f"Refusing to overwrite non-workspace app '{display_name}' "
                f"({existing_info.name}). Use `cxas push` for permanent apps "
                "or choose a distinct --name."
            )
        existing_owner = foreign_owner(existing_info, user=caller)
        if existing_owner:
            raise NotOwnerError(
                f"Refusing to overwrite workspace '{display_name}' owned by "
                f"{existing_owner}."
            )
    existing_app_name = getattr(existing, "name", None) if existing else None

    env_filename = default_workspace_env_filename(clean_name or eff_branch)

    # Build a staging env so app_overrides apply AND displayName is always
    # pinned to the workspace display_name (preventing import_app from renaming
    # the workspace back to tracked app.json on idempotent updates).
    # Clear locked/protected so workspaces derived from locked or protected
    # envs (e.g. --env prod --allow-protected) are never auto-locked on push.
    if resolved_env is not None:
        staging_env = copy.deepcopy(resolved_env)
        staging_env.locked = False
        staging_env.protected = False
        _pin_display_name(staging_env.overrides, display_name)
        if isinstance(staging_env._app_overrides, dict):
            _pin_app_dict_display_name(staging_env._app_overrides, display_name)
    else:
        staging_env = ResolvedEnv(
            name=env_filename.removesuffix(".yaml"),
            source_path=project_root / WS_LOCAL_ENV_DIR / env_filename,
            project_root=project_root,
            is_local=True,
            protected=False,
            locked=False,
            overrides={"app.json": {"displayName": display_name}},
        )

    pushed_app_name = _app_push(
        app_dir=eff_app_dir,
        apps_client=apps_client,
        target_app_name=existing_app_name,
        identifier=existing_app_name,
        display_name=display_name,
        env_file=eff_env_file,
        args=None,
        env=staging_env,
    )
    if not pushed_app_name:
        raise RuntimeError(
            f"Failed to push workspace app '{display_name}' from {eff_app_dir}."
        )

    now_iso = to_iso(utc_now())

    store = AppMetadataStore(pushed_app_name, apps=apps_client, user=caller)

    def _stamp(d: dict[str, Any]) -> None:
        existing_ws = d.get(WORKSPACE_KEY)
        ws_payload: dict[str, Any] = (
            dict(existing_ws) if isinstance(existing_ws, dict) else {}
        )
        created_at = ws_payload.get("created") or now_iso
        ws_payload.update(
            {
                "owner": caller,
                "branch": eff_branch or "",
                "created": created_at,
            }
        )
        if resolved_env is not None:
            ws_payload["source_env"] = resolved_env.name
        d[WORKSPACE_KEY] = ws_payload
        d[EXPIRY_KEY] = expiry
        if team:
            d[TEAM_KEY] = team

    store.update(_stamp)

    written_env: Path | None = None
    if write_env:
        local_env_path = (
            Path(write_env_path)
            if write_env_path
            else project_root / WS_LOCAL_ENV_DIR / env_filename
        )
        containment_root = (
            resolve_project_root(local_env_path.parent)[1]
            .expanduser()
            .resolve()
            if write_env_path
            else resolved_workspace_root
        )
        app_id = pushed_app_name.rsplit("/", 1)[-1]
        serialized_app_dir: str | None
        if eff_app_dir_path.is_relative_to(containment_root):
            serialized_app_dir = _serialize_env_path(
                eff_app_dir_path, project_root
            )
        else:
            serialized_app_dir = None
            print(
                f"Warning: --app-dir '{eff_app_dir_path}' resolves outside "
                f"workspace root '{containment_root}' and was not saved into "
                f"'{local_env_path}' for workspace containment. Pass "
                f"--app-dir '{eff_app_dir_path}' explicitly on subsequent "
                "commands.",
                file=sys.stderr,
            )
        serialized_env_file: str | None
        if eff_env_file_path is None:
            serialized_env_file = None
        elif eff_env_file_path.is_relative_to(containment_root):
            serialized_env_file = _serialize_env_file_path(
                eff_env_file_path, project_root, local_env_path.parent
            )
        else:
            serialized_env_file = None
            print(
                f"Warning: --env-file '{eff_env_file_path}' resolves outside "
                f"workspace root '{containment_root}' and was not saved into "
                f"'{local_env_path}' for workspace containment. Pass "
                f"--env-file '{eff_env_file_path}' on subsequent pushes or "
                "copy it to 'envs/.local/environment.json'.",
                file=sys.stderr,
            )
        written_env = _write_ws_local_env(
            env_path=local_env_path,
            project_id=eff_project_id,
            location=eff_location,
            app_id=app_id,
            display_name=display_name,
            app_dir=serialized_app_dir,
            env_file=serialized_env_file,
            base_env=resolved_env,
        )
        _warn_if_not_gitignored(written_env, project_root)

    return WorkspaceUpResult(
        app_name=pushed_app_name,
        display_name=display_name,
        created=created,
        owner=caller,
        branch=eff_branch,
        team=team,
        expiry=expiry,
        env_path=written_env,
    )
