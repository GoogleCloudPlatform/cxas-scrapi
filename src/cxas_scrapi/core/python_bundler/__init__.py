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

"""Shared ``python_lib/`` bundling, ``pythonEnvFiles.yaml`` synthesis, and C025.

Public entry point: :func:`bundle_python_lib` (or :func:`python_lib_hook`
to obtain a :class:`~cxas_scrapi.core.hooks.PackageHook`).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from cxas_scrapi.core.python_bundler._codec import (
    EntrypointBundleInspection,
    SharedBundleInspection,
    bundle_shared_python,
    inspect_entrypoint_bundle,
    inspect_shared_bundle,
    prepare_shared_python,
)
from cxas_scrapi.core.python_bundler._env_files import (
    synthesize_python_env_files,
)
from cxas_scrapi.core.python_bundler._paths import (
    BUNDLE_SENTINEL_NAME,
    MAX_BUNDLE_BYTES_PER_FILE,
    BundleDigestMismatchError,
    BundleSizeError,
    PythonBundlerError,
    SharedPythonIssue,
    locate_python_lib,
)
from cxas_scrapi.core.python_bundler._verify import verify_shared_python

if TYPE_CHECKING:
    from cxas_scrapi.core.hooks import PackageHook


@dataclass(frozen=True)
class PythonBundleReport:
    """Outcome of :func:`bundle_python_lib` for one staged app directory."""

    python_lib_present: bool
    native_python_env: bool
    bundled_bytes: dict[str, int] = field(default_factory=dict)

    @property
    def entrypoints(self) -> tuple[str, ...]:
        return tuple(sorted(self.bundled_bytes))

    def to_dict(self) -> dict[str, Any]:
        """JSON-serializable payload for ``BuildManifest.python_lib``."""
        return {
            "present": self.python_lib_present,
            "native_python_env": self.native_python_env,
            "entrypoints": {k: self.bundled_bytes[k] for k in self.entrypoints},
        }


def bundle_python_lib(
    app_dir: Path,
    *,
    native_python_env: bool = False,
    max_bundle_bytes: int = MAX_BUNDLE_BYTES_PER_FILE,
) -> PythonBundleReport:
    """Bundle ``python_lib/`` into every Python entrypoint under ``app_dir``.

    No-op (empty report) when ``app_dir`` has no ``python_lib/``. Raises
    :class:`PythonBundlerError` (a ``PackageHookError``) on failure.
    """
    present = locate_python_lib(app_dir) is not None
    bundled = (
        prepare_shared_python(
            app_dir,
            native_python_env=native_python_env,
            max_bundle_bytes=max_bundle_bytes,
        )
        if present
        else {}
    )
    return PythonBundleReport(
        python_lib_present=present,
        native_python_env=native_python_env,
        bundled_bytes={
            Path(k).relative_to(app_dir).as_posix()
            if Path(k).is_absolute()
            else k: v
            for k, v in bundled.items()
        },
    )


def python_lib_hook(*, native_python_env: bool = False) -> PackageHook:
    """Return a :class:`PackageHook` that runs :func:`bundle_python_lib`."""

    def _hook(staging_dir: Path, /) -> dict[str, Any]:
        return bundle_python_lib(
            staging_dir, native_python_env=native_python_env
        ).to_dict()

    return _hook


__all__ = [
    "BUNDLE_SENTINEL_NAME",
    "MAX_BUNDLE_BYTES_PER_FILE",
    "BundleDigestMismatchError",
    "BundleSizeError",
    "EntrypointBundleInspection",
    "PythonBundleReport",
    "PythonBundlerError",
    "SharedBundleInspection",
    "SharedPythonIssue",
    "bundle_python_lib",
    "bundle_shared_python",
    "inspect_entrypoint_bundle",
    "inspect_shared_bundle",
    "prepare_shared_python",
    "python_lib_hook",
    "synthesize_python_env_files",
    "verify_shared_python",
]
