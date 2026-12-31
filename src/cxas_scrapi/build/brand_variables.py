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


"""Deterministic ``profile_*`` app variables and the two profile safety checks
(undeclared Python references, cross-profile identity leaks)."""

from __future__ import annotations

import ast
import contextlib
from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING, Any

from cxas_scrapi.build.config_io import read_config_data
from cxas_scrapi.build.output_fs import BUILD_MARKER_FILE, is_in_archive_roots
from cxas_scrapi.build.tokens import BuildError
from cxas_scrapi.core.contracts import BUILD_MANIFEST_FILENAME
from cxas_scrapi.utils.yaml_utils import CONFIG_EXTENSIONS

if TYPE_CHECKING:
    from pathlib import Path

    from cxas_scrapi.build.manifests import ProfileIdentity

__all__ = [
    "KEY_VAR_DECLS_CAMEL",
    "KEY_VAR_DECLS_SNAKE",
    "PROFILE_VAR_PREFIX",
    "check_cross_profile_identity_leaks",
    "check_python_brand_var_refs",
    "collect_declared_variable_names",
    "collect_foreign_identity_tokens",
    "compute_brand_variables",
    "extract_file_strings",
    "merge_brand_variable_declarations",
]

KEY_VAR_DECLS_CAMEL = "variableDeclarations"
KEY_VAR_DECLS_SNAKE = "variable_declarations"
PROFILE_VAR_PREFIX = "profile_"
_GET_VARIABLE_KWARGS: frozenset[str] = frozenset(
    {"key", "name", "variable_name"}
)
_MIN_LEAK_TOKEN_LEN = 4
_SKIP_LEAK_SCAN_FILES = frozenset({BUILD_MANIFEST_FILENAME, BUILD_MARKER_FILE})


def compute_brand_variables(
    profile: ProfileIdentity,
    channel: str,
    environment: str,
    *,
    include_channel: bool = True,
) -> dict[str, Any]:
    """Return deterministic ``profile_*`` app variable defaults for a member."""
    pv = profile.profile_variables
    raw: dict[str, Any] = {
        "profile_id": profile.profile_id,
        "profile_display_name": profile.display_name,
        "profile_environment": environment,
    }
    if include_channel:
        raw["profile_channel"] = channel
    for attr in ("assistant_title", "legal_entity", "tone_guidelines"):
        val = getattr(pv, attr, None)
        if val:
            raw[f"profile_{attr}"] = val
    for k, v in sorted(pv.lexicon.items()):
        raw[f"profile_lexicon_{k}"] = v
    for k, v in sorted(pv.urls.items()):
        raw[f"profile_urls_{k}"] = v
    return dict(sorted(raw.items()))


def _infer_ces_schema_type(value: Any) -> str:
    if isinstance(value, bool):
        return "BOOLEAN"
    if isinstance(value, int):
        return "INTEGER"
    if isinstance(value, float):
        return "NUMBER"
    if isinstance(value, list):
        return "ARRAY"
    if isinstance(value, dict):
        return "OBJECT"
    return "STRING"


def merge_brand_variable_declarations(
    data: dict[str, Any], brand_vars: Mapping[str, Any]
) -> bool:
    if not brand_vars:
        return False
    decl_key = (
        KEY_VAR_DECLS_SNAKE
        if KEY_VAR_DECLS_SNAKE in data and KEY_VAR_DECLS_CAMEL not in data
        else KEY_VAR_DECLS_CAMEL
    )
    raw_decls = data.get(decl_key)
    if raw_decls is not None and not isinstance(raw_decls, list):
        raise BuildError(
            f"Expected '{decl_key}' to be a list, got "
            f"{type(raw_decls).__name__}."
        )
    existing = [
        d
        for d in (raw_decls or ())
        if not (
            isinstance(d, Mapping)
            and isinstance(d.get("name"), str)
            and d["name"] in brand_vars
        )
    ]
    injected = [
        {
            "name": key,
            "description": f"Build-injected profile variable '{key}'.",
            "schema": {
                "type": _infer_ces_schema_type(val),
                "default": val,
            },
        }
        for key, val in sorted(brand_vars.items())
    ]
    data[decl_key] = existing + injected
    return True


def collect_declared_variable_names(app_paths: list[Path]) -> set[str]:
    declared: set[str] = set()
    for p in app_paths:
        data = read_config_data(p)
        if not isinstance(data, Mapping):
            continue
        for key in (KEY_VAR_DECLS_CAMEL, KEY_VAR_DECLS_SNAKE):
            raw = data.get(key)
            if not isinstance(raw, list):
                continue
            declared.update(
                decl["name"]
                for decl in raw
                if isinstance(decl, Mapping)
                and isinstance(decl.get("name"), str)
            )
    return declared


def _is_variables_target(node: ast.AST) -> bool:
    return (isinstance(node, ast.Name) and node.id == "variables") or (
        isinstance(node, ast.Attribute) and node.attr == "variables"
    )


def _extract_brand_ref_from_node(node: ast.AST) -> str | None:
    arg: ast.AST | None = None
    if isinstance(node, ast.Subscript) and _is_variables_target(node.value):
        arg = node.slice
    elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        attr = node.func.attr
        if attr == "get" and _is_variables_target(node.func.value):
            arg = node.args[0] if node.args else None
        elif attr == "get_variable":
            arg = (
                node.args[0]
                if node.args
                else next(
                    (
                        kw.value
                        for kw in node.keywords
                        if kw.arg in _GET_VARIABLE_KWARGS
                    ),
                    None,
                )
            )
    if (
        isinstance(arg, ast.Constant)
        and isinstance(arg.value, str)
        and arg.value.startswith(PROFILE_VAR_PREFIX)
    ):
        return arg.value
    return None


def _check_source_brand_var_refs(
    source: str, rel: str, declared_vars: set[str]
) -> None:
    try:
        tree = ast.parse(source.removeprefix("\ufeff"), filename=rel)
    except (SyntaxError, ValueError):
        return
    for node in ast.walk(tree):
        ref = _extract_brand_ref_from_node(node)
        if ref is not None and ref not in declared_vars:
            raise BuildError(
                f"{rel}: references undeclared profile variable '{ref}'."
            )


def check_python_brand_var_refs(
    staging_dir: Path,
    declared_vars: set[str],
    *,
    extra_files: Iterable[Path] = (),
    extra_sources: Iterable[tuple[str, str]] = (),
) -> None:
    for py_path, rel in _iter_shipped_files(staging_dir, extra_files):
        if py_path.suffix.lower() != ".py":
            continue
        try:
            source = py_path.read_text("utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        _check_source_brand_var_refs(source, rel, declared_vars)
    for rel, source in extra_sources:
        _check_source_brand_var_refs(source, rel, declared_vars)


def _profile_identity_values(profile: ProfileIdentity) -> set[str]:
    pv = profile.profile_variables
    vals: set[str] = set()
    if profile.display_name.strip():
        vals.add(profile.display_name)
    for attr in ("legal_entity", "assistant_title"):
        val = getattr(pv, attr, None)
        if isinstance(val, str) and val.strip():
            vals.add(val)
    for url in pv.urls.values():
        if isinstance(url, str) and url.strip():
            vals.add(url)
    return vals


def _collect_config_strings(node: Any, out: list[str]) -> None:
    if isinstance(node, str):
        out.append(node)
        return
    if isinstance(node, list):
        for item in node:
            _collect_config_strings(item, out)
        return
    if not isinstance(node, Mapping):
        return
    for k, v in node.items():
        if isinstance(k, str):
            out.append(k)
        _collect_config_strings(v, out)


def collect_foreign_identity_tokens(
    profile: ProfileIdentity,
    profiles: Mapping[str, ProfileIdentity],
    *,
    case_insensitive_exempt: bool = False,
) -> list[tuple[str, str]]:
    """Return ``(other_id, token)`` leak candidates from sister profiles.

    Exempts tokens shorter than ``_MIN_LEAK_TOKEN_LEN`` or contained in any of
    ``profile``'s own injected identity values (``display_name``,
    ``legal_entity``, ``assistant_title``, ``urls``).
    """
    fold = str.casefold if case_insensitive_exempt else str
    own = {fold(v) for v in _profile_identity_values(profile)}
    return [
        (other_id, val)
        for other_id, other in sorted(profiles.items())
        if other_id != profile.profile_id
        for val in sorted(_profile_identity_values(other))
        if len(val) >= _MIN_LEAK_TOKEN_LEN
        and not any(fold(val) in o for o in own)
    ]


def extract_file_strings(path: Path) -> list[str]:
    """Return the raw text of ``path``, then any parsed config strings.

    Parsed keys and values expose text hidden by JSON/YAML escapes. Returns an
    empty list when the file is unreadable.
    """
    try:
        raw_text = path.read_text("utf-8")
    except (OSError, UnicodeDecodeError):
        return []
    strings: list[str] = [raw_text]
    if path.suffix.lower() in CONFIG_EXTENSIONS:
        with contextlib.suppress(BuildError):
            _collect_config_strings(read_config_data(path), strings)
    return strings


def _check_strings_for_leaks(
    strings: Iterable[str],
    rel: str,
    foreign_tokens: list[tuple[str, str]],
) -> None:
    materialized = list(strings)
    for other_id, val in foreign_tokens:
        if any(val in s for s in materialized):
            raise BuildError(
                f"{rel}: leaked identity value {val!r} "
                f"from profile {other_id!r}."
            )


def _check_file_for_leaks(
    fpath: Path, rel: str, foreign_tokens: list[tuple[str, str]]
) -> None:
    if rel in _SKIP_LEAK_SCAN_FILES:
        return
    _check_strings_for_leaks(extract_file_strings(fpath), rel, foreign_tokens)


def _iter_shipped_files(
    output_root: Path, extra_files: Iterable[Path]
) -> list[tuple[Path, str]]:
    output_root_res = output_root.resolve()
    shipped: dict[str, Path] = {}
    for fpath in sorted(output_root_res.rglob("*")):
        if not fpath.is_file():
            continue
        rel = fpath.relative_to(output_root_res)
        if is_in_archive_roots(rel):
            shipped[rel.as_posix()] = fpath
    for fpath in extra_files:
        if fpath.is_file():
            rel_posix = fpath.resolve().relative_to(output_root_res).as_posix()
            shipped[rel_posix] = fpath
    return [(shipped[rel], rel) for rel in sorted(shipped)]


def check_cross_profile_identity_leaks(
    output_root: Path,
    profile: ProfileIdentity,
    profiles: Mapping[str, ProfileIdentity],
    *,
    extra_files: Iterable[Path] = (),
    extra_sources: Iterable[tuple[str, str]] = (),
) -> None:
    foreign_tokens = collect_foreign_identity_tokens(profile, profiles)
    if not foreign_tokens:
        return
    for fpath, rel in _iter_shipped_files(output_root, extra_files):
        _check_file_for_leaks(fpath, rel, foreign_tokens)
    for rel, source in extra_sources:
        _check_strings_for_leaks((source,), rel, foreign_tokens)
