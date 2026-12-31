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

"""Governed ``--governed-lock`` archive policy extraction helpers."""

from __future__ import annotations

import io
import json
import stat
import zipfile
import zlib
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any

from cxas_scrapi.collab import metadata as md
from cxas_scrapi.core import contracts as ct

if TYPE_CHECKING:
    import argparse
    from collections.abc import Mapping

    from cxas_scrapi.utils.envs import ResolvedEnv

ZIP_READ_ERRORS: tuple[type[BaseException], ...] = (
    zipfile.BadZipFile,
    zipfile.LargeZipFile,
    zlib.error,
    EOFError,
    NotImplementedError,
    RuntimeError,
    UnicodeDecodeError,
    json.JSONDecodeError,
)

__all__ = [
    "ZIP_READ_ERRORS",
    "is_managed_policy_lock",
    "read_in_zip_build_manifest_json",
    "require_archive_lock_policy",
    "resolve_archive_lock_intent",
    "resolve_governed_lock_policy",
]


def _non_dir_member_parts(
    zf: zipfile.ZipFile,
) -> list[tuple[tuple[str, ...], zipfile.ZipInfo]]:
    members: list[tuple[tuple[str, ...], zipfile.ZipInfo]] = []
    for info in zf.infolist():
        norm = info.filename.replace("\\", "/")
        if norm.endswith("/") or stat.S_ISDIR(info.external_attr >> 16):
            continue
        path = PurePosixPath(norm)
        if path.parts and not path.is_absolute() and ".." not in path.parts:
            members.append((path.parts, info))
    return members


def _select_build_manifest_entry(zf: zipfile.ZipFile) -> zipfile.ZipInfo | None:
    members = _non_dir_member_parts(zf)
    if not members:
        return None
    if any(len(parts) == 1 for parts, _ in members):
        target: tuple[str, ...] = (ct.BUILD_MANIFEST_FILENAME,)
    elif len(tops := {parts[0] for parts, _ in members}) == 1:
        target = (next(iter(tops)), ct.BUILD_MANIFEST_FILENAME)
    else:
        return None
    found = [info for parts, info in members if parts == target]
    return min(found, key=lambda x: x.filename) if found else None


def read_in_zip_build_manifest_json(app_content: bytes) -> Any:
    """Read and JSON-decode the root build manifest from archive ZIP bytes."""
    try:
        with zipfile.ZipFile(io.BytesIO(app_content)) as zf:
            entry = _select_build_manifest_entry(zf)
            return (
                json.loads(zf.read(entry).decode("utf-8-sig"))
                if entry is not None
                else None
            )
    except ZIP_READ_ERRORS as exc:
        raise ValueError(f"Invalid archive ZIP: {exc}") from exc


def require_archive_lock_policy(app_content: bytes) -> bool:
    """Return ``lock_policy.locked`` from the archive build manifest."""
    manifest = read_in_zip_build_manifest_json(app_content)
    pol = (
        manifest.get(ct.MANIFEST_LOCK_POLICY_KEY)
        if isinstance(manifest, dict)
        else None
    )
    locked = pol.get(ct.MANIFEST_LOCKED_KEY) if isinstance(pol, dict) else None
    if not isinstance(locked, bool):
        raise ValueError(
            "--governed-lock requires the archive build manifest "
            f"({ct.BUILD_MANIFEST_FILENAME}) to declare "
            f"'{ct.MANIFEST_LOCK_POLICY_KEY}' (set '{ct.MANIFEST_LOCKED_KEY}: "
            "true|false' in the env config)."
        )
    return locked


def resolve_governed_lock_policy(
    app_content: bytes,
    *,
    env: ResolvedEnv | None = None,
    is_ephemeral: bool = False,
) -> bool:
    """Extract archive ``lock_policy.locked`` and verify ``--env`` parity."""
    desired_lock = require_archive_lock_policy(app_content)
    if (
        env is not None
        and getattr(env, "locked_configured", False)
        and not is_ephemeral
        and env.locked != desired_lock
    ):
        raise ValueError(
            f"Lock policy mismatch: --env '{env.name}' declares "
            f"locked={str(env.locked).lower()}, but archive build manifest "
            f"declares {ct.MANIFEST_LOCK_POLICY_KEY}.{ct.MANIFEST_LOCKED_KEY}="
            f"{str(desired_lock).lower()}."
        )
    return desired_lock


def resolve_archive_lock_intent(
    args: argparse.Namespace | None,
    env: ResolvedEnv | None,
    *,
    governed_desired_lock: bool | None = None,
) -> tuple[bool, bool | None]:
    """Return ``(want_locked, desired_governed_lock)`` before any API call."""
    if governed_desired_lock is not None:
        return governed_desired_lock, governed_desired_lock
    if getattr(args, "governed_lock", False):
        raise ValueError(
            "governed_desired_lock must be resolved via "
            "resolve_governed_lock_policy() before calling push_archive()."
        )
    is_ephemeral = bool(getattr(args, "_ci_test_ephemeral", False))
    env_locked = bool(getattr(env, "locked", False)) and not is_ephemeral
    return bool(getattr(args, "with_lock", False)) or env_locked, None


def is_managed_policy_lock(
    existing_meta: Mapping[str, str],
    *,
    native_locked: bool,
    active_lock: dict[str, Any] | None,
) -> bool:
    """Return True if app is locked solely under ``cxas.lock_policy=managed``."""
    if not native_locked or active_lock is not None:
        return False
    return (
        md.decode_cxas_keys(existing_meta).get(md.LOCK_POLICY_KEY)
        == md.LOCK_POLICY_MANAGED
    )
