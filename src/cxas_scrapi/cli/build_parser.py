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

"""Lightweight lazy parser registration for ``cxas build`` and ``cxas package``."""

from __future__ import annotations

from typing import TYPE_CHECKING

from cxas_scrapi.cli.utils import LazyCallable

if TYPE_CHECKING:
    import argparse

__all__ = ["app_build", "app_package", "register"]

app_build = LazyCallable("cxas_scrapi.cli.build_cli", "app_build")
app_package = LazyCallable("cxas_scrapi.cli.build_cli", "app_package")


def register(subparsers: argparse._SubParsersAction) -> None:
    """Register ``build`` and ``package`` subcommands on the root CLI parser."""
    parser_build = subparsers.add_parser(
        "build",
        help="Build profile/channel CES apps from a core app and manifests.",
    )
    parser_build.add_argument(
        "--core-dir", required=True, help="Core app directory."
    )
    parser_build.add_argument(
        "--manifests-dir", required=True, help="Manifests directory."
    )
    parser_build.add_argument("--profile", help="Build profile ID.")
    parser_build.add_argument("--channel", help="Channel name.")
    parser_build.add_argument(
        "--deployment",
        help=(
            "Deployment key within a distribution when multiple deployments "
            "share a channel."
        ),
    )
    parser_build.add_argument(
        "--project-root",
        help=(
            "Project root directory containing envs/ "
            "(defaults to parent of --manifests-dir)."
        ),
    )
    parser_build.add_argument(
        "--env",
        default=None,
        help=(
            "Environment name (envs/<name>/config.yaml or "
            "envs/.local/<name>.yaml). Falls back to CXAS_ENV env var."
        ),
    )
    parser_build.add_argument(
        "--out", required=True, help="Output directory or root."
    )
    parser_build.add_argument(
        "--all", action="store_true", help="Build all profile/channel pairs."
    )
    parser_build.add_argument(
        "--zip", action="store_true", help="Package each built app to a ZIP."
    )
    parser_build.add_argument(
        "--json", action="store_true", help="Emit JSON build report(s)."
    )
    parser_build.add_argument(
        "--native-python-env",
        action="store_true",
        help=(
            "Validate python_lib imports without embedding the inline bundle "
            "block (strips any existing block) for apps using native "
            "pythonEnvFiles/. Note: pythonEnvFiles/ is not included in --zip "
            "archives and must be uploaded separately."
        ),
    )
    parser_build.set_defaults(func=app_build)

    parser_package = subparsers.add_parser(
        "package", help="Package an app directory into a deterministic ZIP."
    )
    parser_package.add_argument(
        "--app-dir", required=True, help="App directory."
    )
    parser_package.add_argument("--zip", help="Output ZIP file path.")
    parser_package.add_argument(
        "--env-file", help="Custom environment.json file."
    )
    parser_package.set_defaults(func=app_package)
