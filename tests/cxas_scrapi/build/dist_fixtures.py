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

"""Shared distribution-workspace fixture helper for build and push tests."""

from __future__ import annotations

from typing import TYPE_CHECKING

from tests.cxas_scrapi.build_fixtures import (
    BuildWorkspace,
    make_build_workspace,
)

if TYPE_CHECKING:
    from pathlib import Path

__all__ = ["make_distribution_workspace"]


def make_distribution_workspace(tmp_path: Path) -> BuildWorkspace:
    """Create a build workspace with a two-deployment ``profile_1`` distribution."""
    ws = make_build_workspace(tmp_path)
    ws.w("global_instruction.txt", "Release 1 for @@profile.display_name@@\n")
    ws.m(
        "profiles/profile_1/channel_policy.yaml",
        "profile_id: profile_1\n"
        "supported_countries: ['US']\n"
        "api_routing:\n  core_api: https://core.profile1.example.com\n"
        "channels:\n"
        "  WEB:\n    supported_modalities: ['TEXT']\n"
        "  API:\n    supported_modalities: ['TEXT']\n",
    )
    ws.env_prod(
        namespace="acme-prod",
        distributions={
            "profile_1": {
                "app_id": "${namespace}-profile-1",
                "manifests": [
                    "manifests/profiles/profile_1/identity.yaml",
                    "manifests/profiles/profile_1/channel_policy.yaml",
                ],
                "deployments": {
                    "web": {
                        "deployment_id": "dep-web",
                        "channel": "WEB",
                        "modality": "TEXT",
                    },
                    "api": {
                        "deployment_id": "dep-api",
                        "channel": "API",
                        "modality": "TEXT",
                    },
                },
            }
        },
    )
    return ws
