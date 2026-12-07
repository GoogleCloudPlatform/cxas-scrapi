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

"""Inline ``python_lib/`` bundling for CES Python entrypoints."""

from cxas_scrapi.core.python_bundler._bundler import (
    BUNDLE_END_MARKER,
    BUNDLE_START_MARKER,
    MAX_BUNDLE_BYTES_PER_FILE,
    PYTHON_LIB_DIR,
    PythonBundleReport,
    PythonBundlerError,
    SharedBundleInspection,
    bundle_python_lib,
    discover_entrypoints,
    inspect_shared_bundle,
    is_python_lib_module,
    load_python_lib_modules,
)

__all__ = [
    "BUNDLE_END_MARKER",
    "BUNDLE_START_MARKER",
    "MAX_BUNDLE_BYTES_PER_FILE",
    "PYTHON_LIB_DIR",
    "PythonBundleReport",
    "PythonBundlerError",
    "SharedBundleInspection",
    "bundle_python_lib",
    "discover_entrypoints",
    "inspect_shared_bundle",
    "is_python_lib_module",
    "load_python_lib_modules",
]
