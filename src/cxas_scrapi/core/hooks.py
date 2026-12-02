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

"""Leaf-safe extension points for ``cxas build`` / ``cxas package``.

This module imports nothing from ``cxas_scrapi`` so that any layer
(build, packaging, bundlers) can depend on it without creating cycles.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path


class PackageHookError(Exception):
    """Raised by a :class:`PackageHook` when it cannot complete its work."""


@runtime_checkable
class PackageHook(Protocol):
    """Post-stage step run on a fully staged app directory.

    Hooks run after rendering and before the build manifest and ZIP are
    written. A hook may mutate ``staging_dir`` in place and returns an
    optional JSON-serializable mapping that the caller records under
    ``BuildManifest.python_lib`` (or ignores).
    """

    def __call__(self, staging_dir: Path, /) -> Mapping[str, Any] | None: ...


__all__ = ["PackageHook", "PackageHookError"]
