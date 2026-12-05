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

"""Shared fixtures for standalone CES app directories (no build engine)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import yaml


def write_file(path: Path, body: str | bytes | dict[str, Any]) -> Path:
    """Write text, bytes, JSON, or YAML to ``path``, creating parents."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(body, bytes):
        path.write_bytes(body)
        return path
    if isinstance(body, dict):
        text = (
            json.dumps(body)
            if path.suffix == ".json"
            else yaml.safe_dump(body, sort_keys=False, allow_unicode=True)
        )
    else:
        text = body
    path.write_text(text, encoding="utf-8")
    return path


def read_json(path: Path) -> Any:
    """Parse a UTF-8 JSON file."""
    return json.loads(path.read_text("utf-8"))


def read_yaml(path: Path) -> Any:
    """Parse a UTF-8 YAML file with ``yaml.safe_load``."""
    return yaml.safe_load(path.read_text("utf-8"))


def make_app_dir(
    tmp_path: Path,
    name: str = "app",
    *,
    app_cfg: dict[str, Any] | str = "{}",
    cfg_name: str = "app.json",
    files: dict[str, str | bytes] | None = None,
    env: dict[str, Any] | None = None,
) -> tuple[Path, Path | None]:
    """Create a standalone CES app directory and optional ``env`` JSON file."""
    app_dir = tmp_path / name
    write_file(app_dir / cfg_name, app_cfg)
    for rel, content in (files or {}).items():
        write_file(app_dir / rel, content)
    env_file = (
        write_file(tmp_path / f"{name}_env.json", env)
        if env is not None
        else None
    )
    return app_dir, env_file


def write_tree(
    root: Path, files: dict[str, str | bytes | dict[str, Any]]
) -> Path:
    """Write a mapping of relative paths under ``root`` via ``write_file``."""
    root.mkdir(parents=True, exist_ok=True)
    for rel, body in files.items():
        write_file(root / rel, body)
    return root


def exec_isolated(target: str | Path, expr: str) -> str:
    """Run Python source (or file) in ``python -I`` and eval ``expr``."""
    src = (
        target.read_text(encoding="utf-8")
        if isinstance(target, Path)
        else target
    ).removeprefix("\ufeff")
    code = (
        "import sys; ns = {}; "
        "exec(compile(sys.stdin.read(), '<bundled>', 'exec'), ns); "
        f"print(eval({expr!r}, ns))"
    )
    proc = subprocess.run(
        [sys.executable, "-I", "-c", code],
        input=src,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    return proc.stdout.strip()
