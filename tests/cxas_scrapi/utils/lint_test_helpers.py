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

"""Shared fixture helpers for CXAS linter unit tests."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import yaml

from cxas_scrapi.utils.linter import LintContext

if TYPE_CHECKING:
    from pathlib import Path


def write_json(path: Path, data: dict[str, Any]) -> Path:
    """Write ``data`` as formatted JSON to ``path``, creating parent dirs."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return path


def write_yaml(path: Path, data: dict[str, Any]) -> Path:
    """Write ``data`` as YAML to ``path``, creating parent dirs."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return path


def make_lint_context(
    app_root: Path,
    *,
    project_root: Path | None = None,
    model: str | None = None,
    options: dict[str, Any] | None = None,
    env_file: Path | None = None,
) -> LintContext:
    """Build a ``LintContext`` anchored at ``app_root``."""
    proj = project_root or app_root
    return LintContext(
        project_root=proj,
        app_dir=app_root,
        evals_dir=proj / "evals",
        app_root=app_root,
        model=model,
        options=options or {},
        env_file=env_file,
    )
