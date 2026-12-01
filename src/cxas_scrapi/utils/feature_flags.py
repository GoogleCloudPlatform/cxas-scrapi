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

"""Experimental feature flags for CXAS SCRAPI."""

from __future__ import annotations

import os

ENV_EXPERIMENTAL_PROFILES = "CXAS_EXPERIMENTAL_PROFILES"
_TRUTHY_VALUES = frozenset({"1", "true", "yes"})


def is_profiles_enabled() -> bool:
    """Return True when experimental profile-based CLI commands are enabled."""
    return (
        os.environ.get(ENV_EXPERIMENTAL_PROFILES, "").strip().lower()
        in _TRUTHY_VALUES
    )
