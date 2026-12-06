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

"""Shared ``python_lib/`` bundling and ``pythonEnvFiles.yaml`` synthesis.

Public entry point: :func:`bundle_python_lib`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, TypedDict

from cxas_scrapi.core.python_bundler._bundler import bundle_shared_python
from cxas_scrapi.core.python_bundler._codec import (
    SharedBundleInspection,
    inspect_shared_bundle,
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
    locate_python_lib,
)

if TYPE_CHECKING:
    from pathlib import Path


class PythonBundlePayload(TypedDict):
    """JSON-serializable payload for ``BuildManifest.python_lib``."""

    present: bool
    native_python_env: bool
    entrypoints: dict[str, int]


@dataclass(frozen=True)
class PythonBundleReport:
    """Outcome of :func:`bundle_python_lib` for one staged app directory."""

    python_lib_present: bool
    native_python_env: bool
    bundled_bytes: dict[str, int] = field(default_factory=dict)

    @property
    def entrypoints(self) -> tuple[str, ...]:
        return tuple(sorted(self.bundled_bytes))

    def to_dict(self) -> PythonBundlePayload:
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
) -> PythonBundleReport:
    """Bundle ``python_lib/`` into every Python entrypoint under ``app_dir``.

    No-op (empty report) when ``app_dir`` has no ``python_lib/``. Raises
    :class:`PythonBundlerError` on failure.
    """
    python_lib = locate_python_lib(app_dir)
    if python_lib is None:
        return PythonBundleReport(
            python_lib_present=False,
            native_python_env=native_python_env,
        )
    synthesize_python_env_files(app_dir, python_lib)
    return PythonBundleReport(
        python_lib_present=True,
        native_python_env=native_python_env,
        bundled_bytes=bundle_shared_python(
            app_dir, python_lib, native_python_env=native_python_env
        ),
    )


__all__ = [
    "BUNDLE_SENTINEL_NAME",
    "MAX_BUNDLE_BYTES_PER_FILE",
    "BundleDigestMismatchError",
    "BundleSizeError",
    "PythonBundleReport",
    "PythonBundlerError",
    "SharedBundleInspection",
    "bundle_python_lib",
    "inspect_shared_bundle",
]
