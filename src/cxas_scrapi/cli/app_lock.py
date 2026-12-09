"""Governed CES ``App.locked`` lifecycle helpers for CLI push and lock ops."""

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

from __future__ import annotations

import io
import json
import sys
import zipfile
import zlib
from pathlib import PurePosixPath
from typing import TYPE_CHECKING

from google.api_core import exceptions as google_exceptions
from google.auth import exceptions as google_auth_exceptions

from cxas_scrapi.core.contracts import (
    BUILD_MANIFEST_FILENAME,
    MANIFEST_LOCK_POLICY_KEY,
    MANIFEST_LOCKED_KEY,
)

if TYPE_CHECKING:
    from cxas_scrapi.core.apps import Apps

CES_CALL_ERRORS: tuple[type[BaseException], ...] = (
    google_exceptions.GoogleAPIError,
    google_auth_exceptions.GoogleAuthError,
    OSError,
    ValueError,
    RuntimeError,
    TypeError,
    KeyError,
)

_ZIP_READ_ERRORS: tuple[type[BaseException], ...] = (
    zipfile.BadZipFile,
    zipfile.LargeZipFile,
    zlib.error,
    EOFError,
    UnicodeDecodeError,
    json.JSONDecodeError,
)


def _select_build_manifest_entry(zf: zipfile.ZipFile) -> zipfile.ZipInfo | None:
    """Return root or single-wrapper ``.cxas-build-manifest.json`` entry."""
    candidates: list[tuple[int, zipfile.ZipInfo]] = []
    for info in zf.infolist():
        if info.is_dir():
            continue
        parts = PurePosixPath(info.filename).parts
        if len(parts) in (1, 2) and parts[-1] == BUILD_MANIFEST_FILENAME:
            candidates.append((len(parts), info))
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1].filename))
    return candidates[0][1]


def require_archive_lock_policy(app_content: bytes) -> bool:
    """Return ``lock_policy.locked`` from the archive build manifest.

    Reads ``.cxas-build-manifest.json`` inside the ZIP with stdlib ``zipfile``
    + ``json`` only; archive bytes are never re-packaged. Raises ``ValueError``
    if the archive is not a valid ZIP or declares no boolean ``lock_policy``.
    """
    try:
        with zipfile.ZipFile(io.BytesIO(app_content)) as zf:
            entry = _select_build_manifest_entry(zf)
            manifest = (
                json.loads(zf.read(entry).decode("utf-8"))
                if entry is not None
                else None
            )
    except _ZIP_READ_ERRORS as exc:
        raise ValueError(f"Invalid archive ZIP: {exc}") from exc

    policy = (
        manifest.get(MANIFEST_LOCK_POLICY_KEY)
        if isinstance(manifest, dict)
        else None
    )
    locked = (
        policy.get(MANIFEST_LOCKED_KEY) if isinstance(policy, dict) else None
    )
    if not isinstance(locked, bool):
        raise ValueError(
            "--governed-lock requires the archive build manifest "
            f"({BUILD_MANIFEST_FILENAME}) to declare "
            f"'{MANIFEST_LOCK_POLICY_KEY}' (set '{MANIFEST_LOCKED_KEY}: "
            "true|false' in the env manifest)."
        )
    return locked


def unlock_live_app_for_import(
    apps_client: Apps, target_app_name: str | None, desired_lock: bool
) -> str | None:
    """Clear a live governed lock so import can proceed; return relock target."""
    if not target_app_name:
        return None
    try:
        target = apps_client.get_app(target_app_name)
    except google_exceptions.NotFound:
        # ImportApp creates the requested app ID on the first deployment.
        return None
    if not target.locked:
        return None
    reason = (
        "unlocking it for import (it will be re-locked afterwards)..."
        if desired_lock
        else "unlocking it (archive declares locked=false)..."
    )
    print(f"Target app {target_app_name} is locked; {reason}")
    apps_client.update_app(target_app_name, locked=False)
    return target_app_name


def restore_push_lock(apps_client: Apps, relock_target: str | None) -> None:
    """Best-effort lock application after a failed governed push."""
    if not relock_target:
        return
    print(f"Push did not complete; applying lock on {relock_target}...")
    try:
        apps_client.update_app(relock_target, locked=True)
    except CES_CALL_ERRORS as relock_err:
        print(
            f"ERROR: failed to apply lock on {relock_target}: {relock_err}",
            file=sys.stderr,
        )
