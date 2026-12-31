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

"""CLI init dispatch and scaffolding for ``cxas init``."""

from __future__ import annotations

import importlib.resources as importlib_resources
import shutil
import sys
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

from cxas_scrapi.utils.yaml_utils import assert_no_symlink_in_path

if TYPE_CHECKING:
    import argparse
    from collections.abc import Callable

__all__ = ["dispatch_app_init", "init_multibrand_template"]

_TEMPLATE_PKG = "cxas_scrapi.templates"
_TEMPLATE_NAME = "multibrand"
_IGNORED = frozenset({"__pycache__", ".DS_Store"})
_SYMLINK_LABEL = "init target directory"
_CHOICES = {
    "o": "yes",
    "overwrite": "yes",
    "a": "all",
    "all": "all",
    "s": "skip",
    "skip": "skip",
    "q": "abort",
    "quit": "abort",
}


def _children(node: Any) -> list[Any]:
    return [
        c
        for c in sorted(node.iterdir(), key=lambda x: x.name)
        if c.name not in _IGNORED and not c.name.endswith(".pyc")
    ]


def _copy_traversable(src: Any, dest: Path, root: Path) -> None:
    assert_no_symlink_in_path(dest, root, label=_SYMLINK_LABEL)
    if src.is_dir():
        dest.mkdir(parents=True, exist_ok=True)
        for child in _children(src):
            _copy_traversable(child, dest / child.name, root)
    else:
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(src.read_bytes())


def _prompt_overwrite(name: str, no_input: bool) -> str:
    if not sys.stdin.isatty() or no_input:
        msg = (
            f"ERROR: '{name}' already exists. "
            "Non-interactive environment detected or --no-input specified.\n"
            "Use --force to overwrite."
        )
        print(msg, file=sys.stderr)
        return "error"
    p = f"  '{name}' already exists. [o]verwrite / [a]ll / [s]kip / [q]uit? "
    while True:
        choice = input(p).strip().lower()
        if choice in _CHOICES:
            return _CHOICES[choice]


def _plan_writes(
    entries: list[Any], target_dir: Path, *, force: bool, no_input: bool
) -> tuple[list[tuple[Any, Path, bool]] | None, int]:
    overwrite_all = force
    plan: list[tuple[Any, Path, bool]] = []
    for item in entries:
        dest = target_dir / item.name
        if overwrite_all or not dest.exists():
            plan.append((item, dest, True))
            continue
        choice = _prompt_overwrite(item.name, no_input)
        if choice == "error":
            return None, 1
        if choice == "abort":
            print("Aborted.")
            return None, 0
        overwrite_all = overwrite_all or choice == "all"
        plan.append((item, dest, choice != "skip"))
    return plan, 0


def _write_template_entry(item: Any, dest: Path, root: Path) -> None:
    assert_no_symlink_in_path(dest, root, label=_SYMLINK_LABEL)
    if dest.is_dir():
        shutil.rmtree(dest)
    elif dest.exists():
        dest.unlink()
    _copy_traversable(item, dest, root)


def _copy_skill_entry(item: Path, dest: Path) -> None:
    if item.is_dir():
        if dest.exists():
            shutil.rmtree(dest)
        shutil.copytree(item, dest)
    else:
        shutil.copy2(item, dest)


def _run_write_flow(
    entries: list[Any],
    target_dir: Path,
    writer: Callable[[Any, Path], None],
    *,
    force: bool,
    no_input: bool,
    verb: str,
    create_target: bool = False,
) -> tuple[int, tuple[int, int] | None]:
    plan, rc = _plan_writes(entries, target_dir, force=force, no_input=no_input)
    if plan is None:
        return rc, None
    if create_target:
        target_dir.mkdir(parents=True, exist_ok=True)
    copied, skipped = 0, 0
    for item, dest, should_write in plan:
        if not should_write:
            skipped += 1
            print(f"  Skipped: {item.name}")
            continue
        try:
            writer(item, dest)
        except ValueError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1, None
        copied += 1
        print(f"  {verb}: {item.name}")
    return 0, (copied, skipped)


def init_multibrand_template(
    target_dir: Path, *, force: bool, no_input: bool
) -> int:
    """Scaffold the bundled multi-brand starter (core/, envs/, manifests/)."""
    if target_dir.is_symlink():
        err = (
            f"ERROR: Symlinks are not permitted for --target-dir: {target_dir}"
        )
        print(err, file=sys.stderr)
        return 1
    if target_dir.exists() and not target_dir.is_dir():
        print(
            f"ERROR: --target-dir is not a directory: {target_dir}",
            file=sys.stderr,
        )
        return 1
    resolved = target_dir.resolve()
    root = importlib_resources.files(_TEMPLATE_PKG) / _TEMPLATE_NAME
    if not root.is_dir():
        err = f"ERROR: Bundled '{_TEMPLATE_NAME}' template not found in {_TEMPLATE_PKG}."
        print(err, file=sys.stderr)
        return 1
    entries = _children(root)
    try:
        for item in entries:
            dest = resolved / item.name
            assert_no_symlink_in_path(dest, resolved, label=_SYMLINK_LABEL)
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    writer = partial(_write_template_entry, root=resolved)
    rc, counts = _run_write_flow(
        entries,
        resolved,
        writer,
        force=force,
        no_input=no_input,
        verb="Created",
        create_target=True,
    )
    if counts is None:
        return rc
    msg = f"\nDone. {counts[0]} scaffolded, {counts[1]} skipped (template={_TEMPLATE_NAME} in {resolved})."
    print(msg)
    return 0


def _install_bundled_skills(
    target: Path, *, force: bool, no_input: bool
) -> int:
    skills_root = Path(sys.prefix) / "share" / "cxas-scrapi" / "skills"
    if not skills_root.exists():
        print(f"ERROR: Bundled skills not found at {skills_root}")
        print(
            "This may happen if cxas-scrapi was installed without skill data."
        )
        return 1
    rc, counts = _run_write_flow(
        sorted(skills_root.iterdir()),
        target,
        _copy_skill_entry,
        force=force,
        no_input=no_input,
        verb="Installed",
    )
    if counts is None:
        return rc
    print(f"\nDone. {counts[0]} installed, {counts[1]} skipped.")
    return 0


def dispatch_app_init(args: argparse.Namespace) -> None:
    """Dispatch ``cxas init`` to bundled skills or multibrand template."""
    raw = Path(getattr(args, "target_dir", "."))
    kw = {
        "force": bool(getattr(args, "force", False)),
        "no_input": bool(getattr(args, "no_input", False)),
    }
    tpl = getattr(args, "template", None) or "default"
    rc = (
        init_multibrand_template(raw, **kw)
        if tpl == _TEMPLATE_NAME
        else _install_bundled_skills(raw.resolve(), **kw)
    )
    if rc:
        sys.exit(rc)
