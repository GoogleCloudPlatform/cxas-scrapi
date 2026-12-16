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

"""Stateless, read-only ($0, zero-LLM) diff engine for CX Agent Studio apps.

Compares a local CXAS app directory against a live remote app, a version
snapshot, or an offline exported directory, with semantic normalization and
deterministic Python AST / JSON / YAML symbol extraction.
"""

from __future__ import annotations

import ast
import copy
import difflib
import fnmatch
import io
import json
import logging
import os
import re
import shutil
import stat
import subprocess
import tempfile
import zipfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml

from cxas_scrapi.utils.env_vars import (
    ENV_VAR_PLACEHOLDER,
    resolve_app_env_variables_in_dir,
    resolve_tool_and_toolset_env_vars_in_dir,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from google.protobuf.descriptor import Descriptor

    from cxas_scrapi.core.apps import Apps

logger = logging.getLogger(__name__)

CES_APP_ROOT_FILES: frozenset[str] = frozenset(
    {
        "app.yaml",
        "app.json",
        "global_instruction.txt",
        "environment.json",
    }
)

CES_APP_ROOT_DIRS: frozenset[str] = frozenset(
    {
        "agents",
        "tools",
        "examples",
        "guardrails",
        "toolsets",
        "evaluations",
        "evaluationDatasets",
        "evaluationExpectations",
        "pythonEnvFiles",
    }
)

EVAL_TOP_DIRS: frozenset[str] = frozenset(
    {
        "evaluations",
        "evaluationExpectations",
        "evaluationDatasets",
    }
)

SKIP_DISCOVERY_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".github",
        ".gitlab",
        ".venv",
        "venv",
        "__pycache__",
        "deploy",
        "docs",
        "eval",
        "node_modules",
        "tests",
    }
)

UUID_RE: re.Pattern[str] = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)

CES_UUID_RESOURCE_RE: re.Pattern[str] = re.compile(
    r"^projects/[^/]+/locations/[^/]+/apps/"
    r"(?:[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}|"
    r"[^/]+/[^/]+/[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12})$"
)

_IGNORED_DIR_NAMES: frozenset[str] = frozenset({"__pycache__", ".git"})
_IGNORED_FILE_NAMES: frozenset[str] = frozenset({".DS_Store"})
_APP_MANIFEST_NAMES: frozenset[str] = frozenset(
    {"app.json", "app.yaml", "app.yml"}
)
_OPENAPI_SCHEMA_NAMES: frozenset[str] = frozenset(
    {"open_api_schema.yaml", "open_api_schema.yml"}
)
_VAR_DECL_KEYS: tuple[str, ...] = (
    "variableDeclarations",
    "variable_declarations",
)
_DRIVE_PREFIX_RE: re.Pattern[str] = re.compile(r"^[A-Za-z]:")
_OPENAPI_ENV_VAR_URL_RE: re.Pattern[str] = re.compile(
    r"(servers:\s*\n\s*-\s*url:\s*)(['\"]?\$env_var['\"]?)"
)
_COPY_IGNORE = shutil.ignore_patterns(
    "__pycache__", "*.pyc", ".DS_Store", ".git"
)


class DiffError(RuntimeError):
    """Raised on configuration, staging, Git, export, or resolution errors."""


@dataclass
class SymbolDiff:
    """Delta for a single Python AST or JSON/YAML symbol within a file."""

    name: str
    kind: str  # func|method|class|const|module|key|variable
    status: str  # "added" | "removed" | "modified"
    lines_added: int = 0
    lines_removed: int = 0
    chars_added: int = 0
    chars_removed: int = 0

    def to_dict(self) -> dict[str, Any]:
        """Serialize this symbol diff to a JSON-compatible dict."""
        return asdict(self)


@dataclass
class FileDiff:
    """Delta for a single file in a CXAS app diff."""

    path: str
    status: str  # "modified" | "only_in_local" | "only_in_remote"
    lines_added: int = 0
    lines_removed: int = 0
    chars_added: int = 0
    chars_removed: int = 0
    symbols: list[SymbolDiff] = field(default_factory=list)
    diff_lines: list[str] = field(default_factory=list)
    binary: bool = False

    def to_dict(self, *, verbose: bool = False) -> dict[str, Any]:
        """Serialize this file diff to a JSON-compatible dict."""
        item: dict[str, Any] = {
            "path": self.path,
            "status": self.status,
            "lines_added": self.lines_added,
            "lines_removed": self.lines_removed,
            "chars_added": self.chars_added,
            "chars_removed": self.chars_removed,
            "binary": self.binary,
        }
        if self.symbols:
            item["symbols"] = [s.to_dict() for s in self.symbols]
        if verbose and self.diff_lines:
            item["diff"] = "\n".join(self.diff_lines)
        return item


@dataclass
class DriftReport:
    """Complete result of comparing a local CXAS app to a remote target."""

    local_source: str
    app_manifest_rel: str
    remote_app: str | None
    remote_display_name: str | None
    remote_version: str | None
    export_format: str  # "JSON" | "YAML"
    env_file_applied: bool = False
    only_in_local: list[FileDiff] = field(default_factory=list)
    only_in_remote: list[FileDiff] = field(default_factory=list)
    modified: list[FileDiff] = field(default_factory=list)
    skipped_eval_files: list[str] = field(default_factory=list)

    @property
    def has_drift(self) -> bool:
        """Return True if any files were added, removed, or modified."""
        return bool(self.only_in_local or self.only_in_remote or self.modified)

    def to_dict(self, verbose: bool = False) -> dict[str, Any]:
        """Serialize this drift report to a JSON-compatible dict."""
        return {
            "has_drift": self.has_drift,
            "local_source": self.local_source,
            "app_manifest_rel": self.app_manifest_rel,
            "remote_app": self.remote_app,
            "remote_display_name": self.remote_display_name,
            "remote_version": self.remote_version,
            "export_format": self.export_format,
            "env_file_applied": self.env_file_applied,
            "summary": {
                "modified": len(self.modified),
                "only_in_local": len(self.only_in_local),
                "only_in_remote": len(self.only_in_remote),
                "skipped_eval_files": len(self.skipped_eval_files),
            },
            "only_in_local": [
                f.to_dict(verbose=verbose) for f in self.only_in_local
            ],
            "only_in_remote": [
                f.to_dict(verbose=verbose) for f in self.only_in_remote
            ],
            "modified": [f.to_dict(verbose=verbose) for f in self.modified],
            "skipped_eval_files": list(self.skipped_eval_files),
        }


def detect_app_manifest(app_dir: Path) -> tuple[Path, str]:
    """Locate ``app.json`` or ``app.yaml`` under ``app_dir``.

    Checks ``app_dir`` directly (preferring ``app.json`` over ``app.yaml``),
    then scans sorted immediate child directories excluding dot-directories
    and ``SKIP_DISCOVERY_DIRS``.

    Returns:
        ``(relative_manifest_path, export_format)`` where ``export_format``
        is ``"JSON"`` or ``"YAML"``.

    Raises:
        DiffError: If ``app_dir`` does not exist, is not a directory, contains
            no manifest, or contains multiple candidate app directories.
    """
    if not app_dir.exists() or not app_dir.is_dir():
        raise DiffError(f"App directory does not exist: {app_dir}")

    root = app_dir.resolve()
    if (root / "app.json").is_file():
        return Path("app.json"), "JSON"
    if (root / "app.yaml").is_file():
        return Path("app.yaml"), "YAML"

    matches: list[tuple[Path, str]] = []
    for child in sorted(root.iterdir()):
        if (
            not child.is_dir()
            or child.name.startswith(".")
            or child.name in SKIP_DISCOVERY_DIRS
        ):
            continue
        if (child / "app.json").is_file():
            matches.append((Path(child.name) / "app.json", "JSON"))
        elif (child / "app.yaml").is_file():
            matches.append((Path(child.name) / "app.yaml", "YAML"))

    if not matches:
        raise DiffError(
            f"No app.json or app.yaml found under {root}. "
            "Pass the path to a CXAS app directory."
        )
    if len(matches) > 1:
        dirs = ", ".join(m[0].parent.name for m in matches)
        raise DiffError(
            f"Multiple CXAS app directories found under {root}: {dirs}. "
            "Pass the specific app directory path to disambiguate."
        )
    return matches[0]


def describe_local_source(source_path: Path) -> str:
    """Return a concise human-readable label for the local source directory."""
    branch_res = subprocess.run(
        ["git", "-C", str(source_path), "rev-parse", "--abbrev-ref", "HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    sha_res = subprocess.run(
        ["git", "-C", str(source_path), "rev-parse", "--short", "HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    if branch_res.returncode == 0 and sha_res.returncode == 0:
        porcelain = subprocess.run(
            ["git", "-C", str(source_path), "status", "--porcelain"],
            capture_output=True,
            text=True,
            check=False,
        )
        dirty = " [dirty]" if porcelain.stdout.strip() else ""
        branch = branch_res.stdout.strip()
        sha = sha_res.stdout.strip()
        return f"working tree ({branch} @ {sha}{dirty})"

    return f"local directory ({source_path.resolve()})"


def _validate_archive_entry_path(raw_name: str, dest_resolved: Path) -> Path:
    """Validate an archive entry path against traversal and return target."""
    if not raw_name:
        raise DiffError("Unsafe archive member: empty entry name")

    normalized = raw_name.replace("\\", "/")
    if (
        normalized.startswith("/")
        or os.path.isabs(raw_name)
        or _DRIVE_PREFIX_RE.match(normalized)
    ):
        raise DiffError(f"Path traversal detected in archive entry: {raw_name}")

    parts = [p for p in normalized.split("/") if p not in ("", ".")]
    if any(p == ".." for p in parts):
        raise DiffError(f"Path traversal detected in archive entry: {raw_name}")

    dest_abs = str(dest_resolved)
    target = dest_resolved.joinpath(*parts) if parts else dest_resolved
    target_resolved = target.resolve()
    try:
        common = os.path.commonpath([dest_abs, str(target_resolved)])
    except ValueError as exc:
        raise DiffError(
            f"Path traversal detected in archive entry: {raw_name}"
        ) from exc
    if common != dest_abs:
        raise DiffError(f"Path traversal detected in archive entry: {raw_name}")
    return target_resolved


def _safe_extract_zip(zf: zipfile.ZipFile, dest: Path) -> None:
    """Safely extract a zip archive into ``dest`` (Python 3.10+ compatible)."""
    dest.mkdir(parents=True, exist_ok=True)
    dest_resolved = dest.resolve()

    for info in zf.infolist():
        mode = (info.external_attr >> 16) & 0o170000
        if mode == stat.S_IFLNK:
            raise DiffError(
                f"Path traversal detected in archive entry: {info.filename}"
            )

        target = _validate_archive_entry_path(info.filename, dest_resolved)
        if info.is_dir() or info.filename.endswith("/"):
            target.mkdir(parents=True, exist_ok=True)
            continue
        if target == dest_resolved:
            raise DiffError(f"Unsafe archive member: {info.filename}")

        target.parent.mkdir(parents=True, exist_ok=True)
        with zf.open(info, "r") as src_fh, target.open("wb") as out_fh:
            shutil.copyfileobj(src_fh, out_fh)


def _compute_manifest_rel(source_path: Path, src_manifest: Path) -> Path:
    """Return manifest path relative to git toplevel (or ``source_path``)."""
    manifest_resolved = src_manifest.resolve()
    proc = subprocess.run(
        ["git", "-C", str(source_path), "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode == 0 and proc.stdout.strip():
        toplevel = Path(proc.stdout.strip()).resolve()
        try:
            return manifest_resolved.relative_to(toplevel)
        except ValueError:
            pass
    return manifest_resolved.relative_to(source_path.resolve())


def _apply_openapi_url_to_schemas(resource_dir: Path, url: str) -> None:
    """Substitute ``$env_var`` in OpenAPI schemas inside ``resource_dir``."""
    stripped = url.strip()
    for schema_name in _OPENAPI_SCHEMA_NAMES:
        schema_path = resource_dir / schema_name
        if not schema_path.is_file():
            continue
        try:
            raw = schema_path.read_text(encoding="utf-8")
        except OSError:
            continue
        if ENV_VAR_PLACEHOLDER not in raw:
            continue
        updated = _OPENAPI_ENV_VAR_URL_RE.sub(rf"\g<1>{stripped}", raw, count=1)
        if updated != raw:
            schema_path.write_text(updated, encoding="utf-8")


def _fallback_resolve_category_urls(
    cat_dir: Path, cat_env: dict[str, Any], container_key: str
) -> None:
    """Apply environment.json OpenAPI URLs across one resource category dir."""
    for child in sorted(cat_dir.iterdir()):
        if not child.is_dir():
            continue
        block = cat_env.get(child.name)
        oa = block.get(container_key) if isinstance(block, dict) else None
        url = oa.get("url") if isinstance(oa, dict) else None
        if isinstance(url, str) and url.strip():
            _apply_openapi_url_to_schemas(child, url)


def _fallback_resolve_openapi_env_urls(app_dir: Path) -> None:
    """Best-effort OpenAPI ``$env_var`` URL substitution for remote exports."""
    env_path = app_dir / "environment.json"
    if not env_path.is_file():
        return
    try:
        env_data = json.loads(env_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return
    if not isinstance(env_data, dict):
        return

    for category, container_key in (
        ("toolsets", "openApiToolset"),
        ("tools", "openApiTool"),
    ):
        cat_env = env_data.get(category)
        cat_dir = app_dir / category
        if isinstance(cat_env, dict) and cat_dir.is_dir():
            _fallback_resolve_category_urls(cat_dir, cat_env, container_key)


def _resolve_env_vars_in_dir(app_dir: Path, *, strict: bool) -> None:
    """Run the 3-step ``$env_var`` & boolean resolution pipeline on a dir."""
    from cxas_scrapi.utils.tracing.app_config import (  # noqa: PLC0415
        resolve_env_booleans_in_dir,
    )

    if strict:
        try:
            resolve_app_env_variables_in_dir(app_dir)
            resolve_env_booleans_in_dir(str(app_dir))
            resolve_tool_and_toolset_env_vars_in_dir(app_dir)
        except (ValueError, FileNotFoundError, OSError) as exc:
            raise DiffError(
                f"Failed to resolve $env_var placeholders: {exc}"
            ) from exc
        return

    try:
        resolve_app_env_variables_in_dir(app_dir)
    except ValueError as exc:
        logger.warning(
            "Skipping non-standard app $env_var in remote export: %s", exc
        )
    resolve_env_booleans_in_dir(str(app_dir))
    try:
        resolve_tool_and_toolset_env_vars_in_dir(app_dir)
    except ValueError as exc:
        logger.warning(
            "Remote export $env_var resolution warning (falling back): %s", exc
        )
        _fallback_resolve_openapi_env_urls(app_dir)


def stage_local_app(
    source_path: Path,
    stage_root: Path,
    *,
    env_file: Path | None = None,
) -> tuple[Path, Path, str, bool]:
    """Stage a local CXAS app into ``stage_root`` without mutating source.

    Returns:
        ``(staged_app_dir, app_manifest_rel, export_format, env_file_applied)``.
    """
    if not source_path.exists() or not source_path.is_dir():
        raise DiffError(f"Source directory does not exist: {source_path}")

    resolved_env_file: Path | None = None
    if env_file is not None:
        resolved_env_file = env_file.expanduser().resolve()
        if not resolved_env_file.is_file():
            raise DiffError(f"Environment file not found: {env_file}")

    stage_root.mkdir(parents=True, exist_ok=True)
    rel_manifest, export_format = detect_app_manifest(source_path)
    src_manifest = (source_path.resolve() / rel_manifest).resolve()
    app_manifest_rel = _compute_manifest_rel(source_path, src_manifest)
    staged_app_dir = stage_root / src_manifest.parent.name
    shutil.copytree(src_manifest.parent, staged_app_dir, ignore=_COPY_IGNORE)

    env_file_applied = resolved_env_file is not None
    if resolved_env_file is not None:
        shutil.copy2(resolved_env_file, staged_app_dir / "environment.json")

    _resolve_env_vars_in_dir(staged_app_dir, strict=True)
    return staged_app_dir, app_manifest_rel, export_format, env_file_applied


def export_remote_app(
    apps_client: Apps,
    app_name: str,
    dest_root: Path,
    *,
    export_format: str = "JSON",
    app_version: str | None = None,
) -> Path:
    """Export a remote CXAS app (or version) into ``dest_root`` safely."""
    op = apps_client.export_app(
        app_name=app_name,
        export_format=export_format,
        app_version=app_version,
    )
    response = op.result() if hasattr(op, "result") else op
    zip_bytes = getattr(response, "app_content", None)
    if not zip_bytes:
        raise DiffError(
            f"Export returned empty app_content for remote app '{app_name}'."
        )

    try:
        with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
            _safe_extract_zip(zf, dest_root)
    except zipfile.BadZipFile as exc:
        raise DiffError(
            f"Remote export for '{app_name}' returned an invalid ZIP archive: "
            f"{exc}"
        ) from exc

    rel_manifest, _ = detect_app_manifest(dest_root)
    remote_app_dir = (dest_root / rel_manifest).parent
    _resolve_env_vars_in_dir(remote_app_dir, strict=False)
    return remote_app_dir


def _normalize_text_newlines(text: str) -> str:
    """Normalize line endings to LF and ensure trailing newline if non-empty."""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    if normalized and not normalized.endswith("\n"):
        normalized += "\n"
    return normalized


def _strip_null_schema_defaults(decls: Any) -> None:
    """Strip explicit ``default: null`` entries from variable declarations."""
    if not isinstance(decls, list):
        return
    for decl in decls:
        schema = decl.get("schema") if isinstance(decl, dict) else None
        if isinstance(schema, dict) and schema.get("default") is None:
            schema.pop("default", None)


def _normalize_resource_dict(
    rel_path: str, data: dict[str, Any]
) -> dict[str, Any]:
    """Strip per-environment UUID ``name`` and null schema defaults."""
    out = copy.deepcopy(data)

    top_name = out.get("name")
    if isinstance(top_name, str) and (
        UUID_RE.match(top_name) or CES_UUID_RESOURCE_RE.match(top_name)
    ):
        out.pop("name", None)

    if rel_path in _APP_MANIFEST_NAMES:
        for key in _VAR_DECL_KEYS:
            _strip_null_schema_defaults(out.get(key))

    return out


def _strip_proto_bool_leaves(
    node: dict[str, Any],
    desc: Descriptor,
    path: tuple[str, ...] = (),
    skip_keys: frozenset[str] = frozenset(),
) -> tuple[dict[str, Any], bool]:
    """Remove boolean leaf entries resolving to proto ``bool`` fields."""
    from cxas_scrapi.utils.tracing.app_config import (  # noqa: PLC0415
        _coerce_bool,
        _is_proto_bool_path,
    )

    cleaned: dict[str, Any] = {}
    removed_any = False

    for key, val in node.items():
        if not path and key in skip_keys:
            cleaned[key] = val
            continue
        cur_path = (*path, key)
        if isinstance(val, dict):
            sub_cleaned, sub_removed = _strip_proto_bool_leaves(
                val, desc, cur_path
            )
            removed_any = removed_any or sub_removed
            if sub_cleaned or not sub_removed:
                cleaned[key] = sub_cleaned
            continue
        is_bool_leaf = (
            isinstance(val, bool) or _coerce_bool(val) is not None
        ) and _is_proto_bool_path(desc, cur_path)
        if is_bool_leaf:
            removed_any = True
        else:
            cleaned[key] = val

    return cleaned, removed_any


def _clean_app_env_section(
    env: dict[str, Any], app_desc: Descriptor, var_decl_keys: frozenset[str]
) -> None:
    """Strip client-side-only entries from ``env["app"]`` in place."""
    app_section = env.get("app")
    if not isinstance(app_section, dict):
        return
    app_removed = any(
        app_section.pop(k, None) is not None
        for k in list(var_decl_keys)
        if k in app_section
    )
    cleaned_app, bool_removed = _strip_proto_bool_leaves(
        app_section, app_desc, skip_keys=var_decl_keys
    )
    if (app_removed or bool_removed) and not cleaned_app:
        env.pop("app", None)
    else:
        env["app"] = cleaned_app


def _clean_component_env_section(
    env: dict[str, Any], category: str, cat_desc: Descriptor
) -> None:
    """Strip protobuf bool overrides from ``env[category]`` in place."""
    cat_env = env.get(category)
    if not isinstance(cat_env, dict):
        return
    cat_removed = False
    new_cat: dict[str, Any] = {}
    for res_name, res_block in cat_env.items():
        if not isinstance(res_block, dict):
            new_cat[res_name] = res_block
            continue
        cleaned_block, block_removed = _strip_proto_bool_leaves(
            res_block, cat_desc
        )
        cat_removed = cat_removed or block_removed
        if cleaned_block or not block_removed:
            new_cat[res_name] = cleaned_block
    if cat_removed and not new_cat:
        env.pop(category, None)
    else:
        env[category] = new_cat


def _normalize_environment_dict(data: dict[str, Any]) -> dict[str, Any]:
    """Strip client-side-only entries from ``environment.json``.

    Removes ``app.variableDeclarations`` (already resolved into app manifest)
    and boolean leaf overrides that map to protobuf ``bool`` fields across
    app-level and component-level sections, pruning empty parent dicts left
    behind. Preserves all native CES ``$env_var`` entries.
    """
    from cxas_scrapi.utils.tracing.app_config import (  # noqa: PLC0415
        _APP_VAR_DECL_KEYS,
        _COMPONENT_CATEGORIES,
        _ENV_CATEGORY_KEYS,
        _RESOURCE_DESCRIPTORS,
    )

    env = copy.deepcopy(data)
    app_desc = _RESOURCE_DESCRIPTORS["app"]
    _clean_app_env_section(env, app_desc, _APP_VAR_DECL_KEYS)
    env, _ = _strip_proto_bool_leaves(
        env, app_desc, skip_keys=_ENV_CATEGORY_KEYS | _APP_VAR_DECL_KEYS
    )
    for category in _COMPONENT_CATEGORIES:
        _clean_component_env_section(
            env, category, _RESOURCE_DESCRIPTORS[category]
        )
    return env


def _is_openapi_schema_path(rel_path: str) -> bool:
    """Return True if ``rel_path`` is an OpenAPI schema YAML file."""
    return Path(rel_path).name in _OPENAPI_SCHEMA_NAMES


def _normalize_json_text(rel_path: str, text: str) -> str:
    """Canonicalize JSON content and strip per-env export noise."""
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return _normalize_text_newlines(text)
    if isinstance(data, dict):
        data = (
            _normalize_environment_dict(data)
            if rel_path == "environment.json"
            else _normalize_resource_dict(rel_path, data)
        )
    return json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def _normalize_yaml_text(rel_path: str, text: str) -> str:
    """Canonicalize resource YAML while keeping OpenAPI schemas readable."""
    if _is_openapi_schema_path(rel_path):
        return _normalize_text_newlines(text)
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError:
        return _normalize_text_newlines(text)
    if data is None:
        return _normalize_text_newlines(text)
    if isinstance(data, dict):
        data = _normalize_resource_dict(rel_path, data)
    return yaml.safe_dump(
        _sort_mapping_keys(data),
        sort_keys=False,
        allow_unicode=True,
        width=4096,
    )


def _read_comparable(base_dir: Path, rel_path: str) -> tuple[bool, str | bytes]:
    """Read a file as normalized comparable text or raw bytes."""
    raw_bytes = (base_dir / rel_path).read_bytes()
    if b"\x00" in raw_bytes:
        return True, raw_bytes
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return True, raw_bytes

    if rel_path.endswith(".json"):
        return False, _normalize_json_text(rel_path, text)
    if rel_path.endswith((".yaml", ".yml")):
        return False, _normalize_yaml_text(rel_path, text)
    return False, _normalize_text_newlines(text)


def _is_normalized_env_empty(app_dir: Path) -> bool:
    """Return True if ``environment.json`` normalizes to an empty object."""
    env_path = app_dir / "environment.json"
    if not env_path.is_file():
        return False
    try:
        raw_bytes = env_path.read_bytes()
        if b"\x00" in raw_bytes:
            return False
        data = json.loads(raw_bytes.decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return False
    if not isinstance(data, dict):
        return False
    return _normalize_environment_dict(data) == {}


def _collect_files(root: Path) -> set[str]:
    """Collect relative POSIX file paths under ``root``, ignoring cache dirs."""
    files: set[str] = set()
    root_resolved = root.resolve()
    for dirpath, dirnames, filenames in os.walk(root_resolved):
        dirnames[:] = [d for d in dirnames if d not in _IGNORED_DIR_NAMES]
        cur_dir = Path(dirpath)
        for fname in filenames:
            if fname in _IGNORED_FILE_NAMES or fname.endswith(".pyc"):
                continue
            rel = (cur_dir / fname).relative_to(root_resolved).as_posix()
            files.add(rel)
    return files


def _collect_scoped_files(
    local_app_dir: Path,
    remote_app_dir: Path,
) -> tuple[set[str], set[str]]:
    """Collect CES-scoped file sets for local and remote app directories."""
    remote_files = _collect_files(remote_app_dir)
    remote_top_entries = {p.split("/", 1)[0] for p in remote_files}
    allowed_top = CES_APP_ROOT_FILES | CES_APP_ROOT_DIRS | remote_top_entries

    all_local = _collect_files(local_app_dir)
    local_files = {
        p
        for p in all_local
        if (
            p in allowed_top
            if "/" not in p
            else p.split("/", 1)[0] in allowed_top
        )
    }

    for app_dir, fset in (
        (local_app_dir, local_files),
        (remote_app_dir, remote_files),
    ):
        if "environment.json" in fset and _is_normalized_env_empty(app_dir):
            fset.discard("environment.json")

    return local_files, remote_files


def _matches_exclude(rel_path: str, patterns: Sequence[str]) -> bool:
    """Return True if ``rel_path`` matches any ``--exclude`` glob pattern."""
    basename = Path(rel_path).name
    for pat in patterns:
        trimmed = pat.rstrip("/")
        if (
            fnmatch.fnmatch(rel_path, pat)
            or ("/" not in pat and fnmatch.fnmatch(basename, pat))
            or (trimmed and rel_path.startswith(f"{trimmed}/"))
        ):
            return True
    return False


def compute_line_char_diff(
    remote_text: str,
    local_text: str,
    *,
    fromfile: str = "remote",
    tofile: str = "local",
    context_lines: int = 3,
) -> tuple[list[str], int, int, int, int]:
    """Compute unified diff lines and exact added/removed line/char counts."""
    diff_lines = list(
        difflib.unified_diff(
            remote_text.splitlines(),
            local_text.splitlines(),
            fromfile=fromfile,
            tofile=tofile,
            n=context_lines,
            lineterm="",
        )
    )
    la = lr = ca = cr = 0
    for line in diff_lines:
        if line.startswith("+") and not line.startswith("+++"):
            la += 1
            ca += len(line) - 1
        elif line.startswith("-") and not line.startswith("---"):
            lr += 1
            cr += len(line) - 1
    return diff_lines, la, lr, ca, cr


def _node_line_span(node: ast.AST) -> tuple[int, int]:
    """Return 1-indexed ``(start, end)`` lines including decorators."""
    start: int = getattr(node, "lineno", 1)
    for dec in getattr(node, "decorator_list", []):
        dec_line: int = getattr(dec, "lineno", start)
        start = min(start, dec_line)
    end: int = getattr(node, "end_lineno", start) or start
    return start, end


def _single_assign_target_name(node: ast.AST) -> str | None:
    """Return identifier name if ``node`` is a simple top-level assignment."""
    if (
        isinstance(node, ast.Assign)
        and len(node.targets) == 1
        and isinstance(node.targets[0], ast.Name)
    ):
        return node.targets[0].id
    if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
        return node.target.id
    return None


def _extract_class_symbols(
    node: ast.ClassDef,
    lines: list[str],
    add_fn: Callable[[str, str, str], None],
) -> set[int]:
    """Extract method and non-method body slices for a Python ``ClassDef``."""
    c_start, c_end = _node_line_span(node)
    method_lines: set[int] = set()
    for child in node.body:
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
            m_start, m_end = _node_line_span(child)
            method_lines.update(range(m_start, m_end + 1))
            add_fn(
                f"{node.name}.{child.name}()",
                "method",
                "\n".join(lines[m_start - 1 : m_end]),
            )
    non_method = [
        lines[i - 1] for i in range(c_start, c_end + 1) if i not in method_lines
    ]
    if any(line.strip() for line in non_method):
        add_fn(f"class {node.name}", "class", "\n".join(non_method))
    return set(range(c_start, c_end + 1))


def _extract_python_symbols(text: str) -> dict[str, tuple[str, str]] | None:
    """Map Python symbol name to ``(kind, source_text)`` via stdlib ``ast``."""
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return None

    lines = text.splitlines()
    symbols: dict[str, tuple[str, str]] = {}
    covered: set[int] = set()

    def _add(name: str, kind: str, slice_text: str) -> None:
        if name in symbols:
            prev_kind, prev_text = symbols[name]
            symbols[name] = (prev_kind, prev_text + "\n" + slice_text)
        else:
            symbols[name] = (kind, slice_text)

    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            start, end = _node_line_span(node)
            covered.update(range(start, end + 1))
            _add(f"{node.name}()", "func", "\n".join(lines[start - 1 : end]))
        elif isinstance(node, ast.ClassDef):
            covered.update(_extract_class_symbols(node, lines, _add))
        else:
            assign_name = _single_assign_target_name(node)
            if assign_name is not None:
                start, end = _node_line_span(node)
                covered.update(range(start, end + 1))
                _add(assign_name, "const", "\n".join(lines[start - 1 : end]))

    leftover = [
        lines[i - 1]
        for i in range(1, len(lines) + 1)
        if i not in covered and lines[i - 1].strip()
    ]
    if leftover:
        symbols["<module>"] = ("module", "\n".join(leftover))

    return symbols


def _make_symbol_diff(
    name: str,
    kind: str,
    remote_text: str | None,
    local_text: str | None,
) -> SymbolDiff | None:
    """Create a ``SymbolDiff`` from remote (baseline) to local (candidate)."""
    if remote_text == local_text:
        return None
    if remote_text is None and local_text is not None:
        lines = local_text.splitlines()
        return SymbolDiff(
            name=name,
            kind=kind,
            status="added",
            lines_added=len(lines),
            chars_added=sum(len(line) for line in lines),
        )
    if local_text is None and remote_text is not None:
        lines = remote_text.splitlines()
        return SymbolDiff(
            name=name,
            kind=kind,
            status="removed",
            lines_removed=len(lines),
            chars_removed=sum(len(line) for line in lines),
        )
    assert remote_text is not None
    assert local_text is not None
    _, la, lr, ca, cr = compute_line_char_diff(
        remote_text, local_text, context_lines=0
    )
    return SymbolDiff(
        name=name,
        kind=kind,
        status="modified",
        lines_added=la,
        lines_removed=lr,
        chars_added=ca,
        chars_removed=cr,
    )


def diff_python_symbols(remote_text: str, local_text: str) -> list[SymbolDiff]:
    """Identify added, removed, or modified Python AST symbols."""
    remote_syms = _extract_python_symbols(remote_text)
    local_syms = _extract_python_symbols(local_text)
    if remote_syms is None or local_syms is None:
        return []

    results: list[SymbolDiff] = []
    for name in dict.fromkeys([*local_syms, *remote_syms]):
        in_remote, in_local = remote_syms.get(name), local_syms.get(name)
        ref_entry = in_local if in_local is not None else in_remote
        assert ref_entry is not None
        sd = _make_symbol_diff(
            name,
            ref_entry[0],
            in_remote[1] if in_remote is not None else None,
            in_local[1] if in_local is not None else None,
        )
        if sd is not None:
            results.append(sd)
    return results


def _sort_key_safe(key: Any) -> tuple[str, str]:
    """Return a type-safe deterministic sort key for mixed YAML dict keys."""
    return (type(key).__name__, str(key))


def _sort_mapping_keys(value: Any, *, stringify: bool = False) -> Any:
    """Recursively sort dict keys deterministically across mixed key types."""
    if isinstance(value, dict):
        return {
            (str(k) if stringify else k): _sort_mapping_keys(
                v, stringify=stringify
            )
            for k, v in sorted(
                value.items(), key=lambda kv: _sort_key_safe(kv[0])
            )
        }
    if isinstance(value, list):
        return [_sort_mapping_keys(item, stringify=stringify) for item in value]
    return value


def _strict_equal(a: Any, b: Any) -> bool:
    """Recursively compare parsed JSON/YAML values, distinguishing bool/int."""
    if type(a) is not type(b):
        return False
    if isinstance(a, dict):
        if len(a) != len(b):
            return False
        b_typed = {(type(k), k): v for k, v in b.items()}
        return len(b_typed) == len(a) and all(
            (type(k), k) in b_typed and _strict_equal(v, b_typed[(type(k), k)])
            for k, v in a.items()
        )
    if isinstance(a, list):
        return len(a) == len(b) and all(
            _strict_equal(x, y) for x, y in zip(a, b, strict=True)
        )
    return bool(a == b)


def _json_dump_canon(value: Any) -> str:
    """Serialize any JSON/YAML value deterministically for symbol deltas."""
    return json.dumps(
        _sort_mapping_keys(value, stringify=True),
        indent=2,
        sort_keys=True,
        ensure_ascii=False,
        default=str,
    )


def _diff_variable_declarations(va: Any, vb: Any) -> list[SymbolDiff]:
    """Diff ``variableDeclarations`` lists by each variable's ``name``."""
    map_a = {
        str(d.get("name", f"#{i}")): d
        for i, d in enumerate(va if isinstance(va, list) else [])
        if isinstance(d, dict)
    }
    map_b = {
        str(d.get("name", f"#{i}")): d
        for i, d in enumerate(vb if isinstance(vb, list) else [])
        if isinstance(d, dict)
    }
    return [
        sd
        for vname in sorted(set(map_a) | set(map_b))
        if (
            sd := _make_symbol_diff(
                f"variable:{vname}",
                "variable",
                _json_dump_canon(map_a[vname]) if vname in map_a else None,
                _json_dump_canon(map_b[vname]) if vname in map_b else None,
            )
        )
        is not None
    ]


def _diff_nested_dict_keys(
    key: Any, va: dict[Any, Any], vb: dict[Any, Any]
) -> list[SymbolDiff]:
    """Diff immediate children of a nested dict under ``key.<subkey>``."""
    diffs: list[SymbolDiff] = []
    for sk in sorted(set(va) | set(vb), key=_sort_key_safe):
        if sk in va and sk in vb and _strict_equal(va[sk], vb[sk]):
            continue
        sd = _make_symbol_diff(
            f"{key}.{sk}",
            "key",
            _json_dump_canon(va[sk]) if sk in va else None,
            _json_dump_canon(vb[sk]) if sk in vb else None,
        )
        if sd is not None:
            diffs.append(sd)
    return diffs


def _is_var_decl_list_pair(rel_path: str, key: Any, va: Any, vb: Any) -> bool:
    return (
        rel_path in _APP_MANIFEST_NAMES
        and isinstance(key, str)
        and key in _VAR_DECL_KEYS
        and (isinstance(va, list) or isinstance(vb, list))
        and (va is None or isinstance(va, list))
        and (vb is None or isinstance(vb, list))
    )


def _diff_mapping_symbols(
    rel_path: str,
    remote_obj: dict[str, Any],
    local_obj: dict[str, Any],
) -> list[SymbolDiff]:
    """Diff two parsed JSON or YAML dicts into deterministic ``SymbolDiff``s."""
    results: list[SymbolDiff] = []
    for key in sorted(set(remote_obj) | set(local_obj), key=_sort_key_safe):
        in_remote, in_local = key in remote_obj, key in local_obj
        va, vb = remote_obj.get(key), local_obj.get(key)
        if in_remote and in_local and _strict_equal(va, vb):
            continue
        if _is_var_decl_list_pair(rel_path, key, va, vb):
            results.extend(_diff_variable_declarations(va, vb))
            continue
        if isinstance(va, dict) and isinstance(vb, dict):
            results.extend(_diff_nested_dict_keys(key, va, vb))
            continue
        sd = _make_symbol_diff(
            str(key),
            "key",
            _json_dump_canon(va) if in_remote else None,
            _json_dump_canon(vb) if in_local else None,
        )
        if sd is not None:
            results.append(sd)
    return results


def _diff_structured_symbols(
    rel_path: str, remote_text: str, local_text: str, *, is_yaml: bool
) -> list[SymbolDiff]:
    """Parse JSON or YAML strings and diff mapping keys/app variables."""
    loader = yaml.safe_load if is_yaml else json.loads
    try:
        remote_obj, local_obj = loader(remote_text), loader(local_text)
    except (json.JSONDecodeError, yaml.YAMLError):
        return []
    if not isinstance(remote_obj, dict) or not isinstance(local_obj, dict):
        return []
    return _diff_mapping_symbols(rel_path, remote_obj, local_obj)


def diff_file_symbols(
    rel_path: str, remote_text: str, local_text: str
) -> list[SymbolDiff]:
    """Dispatch symbol extraction based on file extension."""
    if rel_path.endswith(".py"):
        return diff_python_symbols(remote_text, local_text)
    if rel_path.endswith(".json"):
        return _diff_structured_symbols(
            rel_path, remote_text, local_text, is_yaml=False
        )
    if rel_path.endswith((".yaml", ".yml")):
        return _diff_structured_symbols(
            rel_path, remote_text, local_text, is_yaml=True
        )
    return []


def _read_app_display_name(app_dir: Path) -> str | None:
    """Read ``displayName`` or ``display_name`` from the app manifest."""
    for fname, is_yaml in (("app.json", False), ("app.yaml", True)):
        fpath = app_dir / fname
        if not fpath.is_file():
            continue
        try:
            text = fpath.read_text(encoding="utf-8")
            data = yaml.safe_load(text) if is_yaml else json.loads(text)
        except (OSError, json.JSONDecodeError, yaml.YAMLError):
            continue
        if not isinstance(data, dict):
            continue
        app_sub = data.get("app") if isinstance(data.get("app"), dict) else {}
        disp = (
            data.get("displayName")
            or data.get("display_name")
            or app_sub.get("displayName")
            or app_sub.get("display_name")
        )
        if isinstance(disp, str) and disp.strip():
            return disp.strip()
    return None


def _validate_evals_mode(evals_mode: str) -> None:
    if evals_mode not in ("auto", "include", "ignore"):
        raise DiffError(
            f"Invalid evals mode '{evals_mode}'. "
            "Must be one of: auto, include, ignore."
        )


def _filter_diff_file_sets(
    local_files: set[str],
    remote_files: set[str],
    evals_mode: str,
    exclude_patterns: Sequence[str],
) -> tuple[set[str], set[str], list[str]]:
    """Apply ``--evals`` and ``--exclude`` filtering to both file sets."""
    is_eval = lambda p: p.split("/", 1)[0] in EVAL_TOP_DIRS  # noqa: E731
    skip_evals = evals_mode == "ignore" or (
        evals_mode == "auto" and not any(is_eval(p) for p in local_files)
    )
    skipped_eval_files: list[str] = []
    if skip_evals:
        skipped_eval_files = sorted(
            p for p in (local_files | remote_files) if is_eval(p)
        )
        local_files = {p for p in local_files if not is_eval(p)}
        remote_files = {p for p in remote_files if not is_eval(p)}

    if exclude_patterns:
        local_files = {
            p for p in local_files if not _matches_exclude(p, exclude_patterns)
        }
        remote_files = {
            p for p in remote_files if not _matches_exclude(p, exclude_patterns)
        }
    return local_files, remote_files, skipped_eval_files


def _build_one_sided_diff(
    app_dir: Path,
    rel: str,
    status: str,
) -> FileDiff:
    """Build a ``FileDiff`` for a file present only on one side."""
    is_bin, content = _read_comparable(app_dir, rel)
    if is_bin:
        return FileDiff(path=rel, status=status, binary=True)
    assert isinstance(content, str)
    lines = content.splitlines()
    char_count = sum(len(line) for line in lines)
    is_local = status == "only_in_local"
    return FileDiff(
        path=rel,
        status=status,
        lines_added=len(lines) if is_local else 0,
        lines_removed=0 if is_local else len(lines),
        chars_added=char_count if is_local else 0,
        chars_removed=0 if is_local else char_count,
    )


def _openapi_yaml_semantically_equal(remote_val: str, local_val: str) -> bool:
    """Return True if two OpenAPI YAML strings parse to strictly equal data."""
    try:
        remote_parsed = yaml.safe_load(remote_val)
        local_parsed = yaml.safe_load(local_val)
    except yaml.YAMLError:
        return False
    return _strict_equal(remote_parsed, local_parsed)


def _build_binary_modified_diff(
    rel: str, remote_val: str | bytes, local_val: str | bytes
) -> FileDiff | None:
    """Return a binary ``FileDiff`` if the two byte payloads differ."""
    remote_bytes = (
        remote_val
        if isinstance(remote_val, bytes)
        else remote_val.encode("utf-8")
    )
    local_bytes = (
        local_val if isinstance(local_val, bytes) else local_val.encode("utf-8")
    )
    if remote_bytes == local_bytes:
        return None
    return FileDiff(
        path=rel,
        status="modified",
        binary=True,
        diff_lines=[f"Binary files remote/{rel} and local/{rel} differ"],
    )


def _build_modified_diff(
    remote_app_dir: Path,
    local_app_dir: Path,
    rel: str,
) -> FileDiff | None:
    """Compare a shared file across both dirs, returning ``None`` if equal."""
    remote_bin, remote_val = _read_comparable(remote_app_dir, rel)
    local_bin, local_val = _read_comparable(local_app_dir, rel)
    if remote_bin or local_bin:
        return _build_binary_modified_diff(rel, remote_val, local_val)

    assert isinstance(remote_val, str)
    assert isinstance(local_val, str)
    if remote_val == local_val:
        return None
    if _is_openapi_schema_path(rel) and _openapi_yaml_semantically_equal(
        remote_val, local_val
    ):
        return None

    diff_lines, la, lr, ca, cr = compute_line_char_diff(
        remote_val,
        local_val,
        fromfile=f"remote/{rel}",
        tofile=f"local/{rel}",
    )
    if not diff_lines:
        return None

    return FileDiff(
        path=rel,
        status="modified",
        lines_added=la,
        lines_removed=lr,
        chars_added=ca,
        chars_removed=cr,
        symbols=diff_file_symbols(rel, remote_val, local_val),
        diff_lines=diff_lines,
    )


def diff_directories(
    local_app_dir: Path,
    remote_app_dir: Path,
    *,
    local_source: str | None = None,
    app_manifest_rel: str | None = None,
    remote_app: str | None = None,
    remote_display_name: str | None = None,
    remote_version: str | None = None,
    export_format: str | None = None,
    env_file_applied: bool = False,
    evals_mode: str = "auto",
    exclude_patterns: Sequence[str] = (),
) -> DriftReport:
    """Compare two staged/exported CXAS app directories without GCP calls."""
    if not local_app_dir.is_dir():
        raise DiffError(f"Local app directory does not exist: {local_app_dir}")
    if not remote_app_dir.is_dir():
        raise DiffError(
            f"Remote app directory does not exist: {remote_app_dir}"
        )
    _validate_evals_mode(evals_mode)

    inferred_manifest, inferred_fmt = next(
        (
            (fname, fmt)
            for d in (local_app_dir, remote_app_dir)
            for fname, fmt in (("app.json", "JSON"), ("app.yaml", "YAML"))
            if (d / fname).is_file()
        ),
        ("app.json", "JSON"),
    )
    raw_local, raw_remote = _collect_scoped_files(local_app_dir, remote_app_dir)
    local_files, remote_files, skipped_eval_files = _filter_diff_file_sets(
        raw_local, raw_remote, evals_mode, exclude_patterns
    )

    return DriftReport(
        local_source=local_source
        or f"local directory ({local_app_dir.resolve()})",
        app_manifest_rel=app_manifest_rel or inferred_manifest,
        remote_app=remote_app,
        remote_display_name=(
            remote_display_name
            if remote_display_name is not None
            else _read_app_display_name(remote_app_dir)
        ),
        remote_version=remote_version,
        export_format=export_format or inferred_fmt,
        env_file_applied=env_file_applied,
        only_in_local=[
            _build_one_sided_diff(local_app_dir, rel, "only_in_local")
            for rel in sorted(local_files - remote_files)
        ],
        only_in_remote=[
            _build_one_sided_diff(remote_app_dir, rel, "only_in_remote")
            for rel in sorted(remote_files - local_files)
        ],
        modified=[
            fd
            for rel in sorted(local_files & remote_files)
            if (fd := _build_modified_diff(remote_app_dir, local_app_dir, rel))
            is not None
        ],
        skipped_eval_files=skipped_eval_files,
    )


def _validate_diff_app_args(
    *,
    remote_dir: Path | None,
    apps_client: Apps | None,
    app_name: str | None,
    version_id: str | None,
) -> None:
    """Validate mutually exclusive target options for ``AppDiffer.diff_app``."""
    if remote_dir is None:
        if apps_client is None or not app_name:
            raise DiffError(
                "Either remote_dir or both apps_client and app_name must be "
                "provided."
            )
        return
    if app_name is not None or apps_client is not None:
        raise DiffError(
            "--remote-dir cannot be combined with a live remote "
            "target (--to / app_name)."
        )
    if version_id is not None:
        raise DiffError("--remote-dir cannot be combined with --version-id.")
    if not remote_dir.exists() or not remote_dir.is_dir():
        raise DiffError(f"Remote directory not found: {remote_dir}")


def _resolve_remote_version(
    app_name: str, version_id: str | None, creds: Any
) -> str | None:
    """Resolve an optional ``--version-id`` into a full CES version name."""
    if version_id is None:
        return None
    from cxas_scrapi.core.versions import Versions  # noqa: PLC0415

    try:
        return Versions(app_name=app_name, creds=creds).resolve_version_name(
            version_id
        )
    except Exception as exc:
        raise DiffError(
            f"Failed to resolve version '{version_id}': {exc}"
        ) from exc


class AppDiffer:
    """High-level SDK facade for comparing local CXAS apps to remote apps."""

    def __init__(
        self,
        *,
        evals_mode: str = "auto",
        exclude_patterns: Sequence[str] = (),
    ) -> None:
        _validate_evals_mode(evals_mode)
        self.evals_mode = evals_mode
        self.exclude_patterns = tuple(exclude_patterns)

    def diff_directories(
        self, local_app_dir: Path, remote_app_dir: Path, **kwargs: Any
    ) -> DriftReport:
        """Compare two app directories using this differ's configuration."""
        return diff_directories(
            local_app_dir,
            remote_app_dir,
            **{
                "evals_mode": self.evals_mode,
                "exclude_patterns": self.exclude_patterns,
                **kwargs,
            },
        )

    def _prepare_offline_remote(
        self,
        remote_dir: Path,
        remote_stage_root: Path,
        remote_display_name: str | None,
    ) -> tuple[Path, str, str | None]:
        """Stage an offline ``--remote-dir`` baseline without mutating it."""
        remote_manifest_rel, _ = detect_app_manifest(remote_dir)
        resolved_remote_src = (
            remote_dir.resolve() / remote_manifest_rel
        ).parent
        staged_remote_dir = remote_stage_root / resolved_remote_src.name
        shutil.copytree(
            resolved_remote_src, staged_remote_dir, ignore=_COPY_IGNORE
        )
        _resolve_env_vars_in_dir(staged_remote_dir, strict=False)
        effective_display = remote_display_name or _read_app_display_name(
            staged_remote_dir
        )
        return staged_remote_dir, str(resolved_remote_src), effective_display

    def _prepare_live_remote(
        self,
        apps_client: Apps,
        app_name: str,
        remote_stage_root: Path,
        *,
        export_format: str,
        version_id: str | None,
        remote_display_name: str | None,
    ) -> tuple[Path, str, str | None, str | None]:
        """Export a live CES app (or version) into ``remote_stage_root``."""
        creds = getattr(apps_client, "creds", None)
        resolved_version = _resolve_remote_version(app_name, version_id, creds)
        try:
            staged_remote_dir = export_remote_app(
                apps_client,
                app_name,
                remote_stage_root,
                export_format=export_format,
                app_version=resolved_version,
            )
        except DiffError:
            raise
        except Exception as exc:
            raise DiffError(
                f"Failed to export remote app '{app_name}': {exc}"
            ) from exc

        effective_display = remote_display_name or _read_app_display_name(
            staged_remote_dir
        )
        return staged_remote_dir, app_name, effective_display, resolved_version

    def diff_app(
        self,
        source_path: Path,
        *,
        apps_client: Apps | None = None,
        app_name: str | None = None,
        remote_display_name: str | None = None,
        remote_dir: Path | None = None,
        version_id: str | None = None,
        env_file: Path | None = None,
    ) -> DriftReport:
        """Stage a local app, obtain the remote baseline, and diff them."""
        _validate_diff_app_args(
            remote_dir=remote_dir,
            apps_client=apps_client,
            app_name=app_name,
            version_id=version_id,
        )

        with tempfile.TemporaryDirectory(prefix="cxas_diff_") as tmp_dir:
            work_root = Path(tmp_dir)
            local_source = describe_local_source(source_path)
            (
                staged_local_dir,
                app_manifest_rel,
                export_format,
                env_file_applied,
            ) = stage_local_app(
                source_path,
                work_root / "local",
                env_file=env_file,
            )

            resolved_version: str | None = None
            if remote_dir is not None:
                (
                    staged_remote_dir,
                    effective_remote_app,
                    effective_display_name,
                ) = self._prepare_offline_remote(
                    remote_dir, work_root / "remote", remote_display_name
                )
            else:
                assert apps_client is not None
                assert app_name is not None
                (
                    staged_remote_dir,
                    effective_remote_app,
                    effective_display_name,
                    resolved_version,
                ) = self._prepare_live_remote(
                    apps_client,
                    app_name,
                    work_root / "remote",
                    export_format=export_format,
                    version_id=version_id,
                    remote_display_name=remote_display_name,
                )

            return self.diff_directories(
                staged_local_dir,
                staged_remote_dir,
                local_source=local_source,
                app_manifest_rel=app_manifest_rel.as_posix(),
                remote_app=effective_remote_app,
                remote_display_name=effective_display_name,
                remote_version=resolved_version,
                export_format=export_format,
                env_file_applied=env_file_applied,
            )
