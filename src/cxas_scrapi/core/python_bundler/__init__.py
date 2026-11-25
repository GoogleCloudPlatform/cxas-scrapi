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

"""Shared Python bundling, ``pythonEnvFiles.yaml`` synthesis, and C025."""

from cxas_scrapi.core.python_bundler._codec import (
    SharedBundleInspection,
    bundle_shared_python,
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
)
from cxas_scrapi.core.python_bundler._verify import verify_shared_python

__all__ = [
    "BUNDLE_SENTINEL_NAME",
    "MAX_BUNDLE_BYTES_PER_FILE",
    "BundleDigestMismatchError",
    "BundleSizeError",
    "PythonBundlerError",
    "SharedBundleInspection",
    "SharedPythonIssue",
    "bundle_shared_python",
    "inspect_shared_bundle",
    "prepare_shared_python",
    "synthesize_python_env_files",
    "verify_shared_python",
]
