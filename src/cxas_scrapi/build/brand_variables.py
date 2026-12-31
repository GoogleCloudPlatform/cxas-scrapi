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


"""Deterministic packed ``profile`` app variable and profile safety checks
(undeclared Python references, nested key checks, cross-profile leaks)."""

from __future__ import annotations

import contextlib
from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING, Any

from cxas_scrapi.build import profile_refs
from cxas_scrapi.build.config_io import read_config_data
from cxas_scrapi.build.forbidden_tokens_guardrail import (
    FORBIDDEN_TOKENS_GUARDRAIL_REL,
    resolved_forbidden_tokens,
)
from cxas_scrapi.build.output_fs import BUILD_MARKER_FILE, is_in_archive_roots
from cxas_scrapi.build.profile_refs import (
    PROFILE_VAR_NAME,
    PROFILE_VAR_PREFIX,
)
from cxas_scrapi.build.tokens import BuildError
from cxas_scrapi.core.contracts import BUILD_MANIFEST_FILENAME
from cxas_scrapi.utils.yaml_utils import CONFIG_EXTENSIONS

if TYPE_CHECKING:
    from pathlib import Path
    from typing import TypeAlias

    from cxas_scrapi.build.context import ConfigMap
    from cxas_scrapi.build.manifests import ProfileIdentity

    _AnyList: TypeAlias = list[Any]
    _ConfigMapping: TypeAlias = Mapping[str, Any]

__all__ = [
    "KEY_VAR_DECLS_CAMEL",
    "KEY_VAR_DECLS_SNAKE",
    "PROFILE_VAR_NAME",
    "PROFILE_VAR_PREFIX",
    "check_cross_profile_identity_leaks",
    "check_python_brand_var_refs",
    "collect_declared_variable_defaults",
    "collect_foreign_identity_tokens",
    "collect_known_profile_nested_keys",
    "compute_brand_variables",
    "extract_file_strings",
    "merge_brand_variable_declarations",
]

KEY_VAR_DECLS_CAMEL = "variableDeclarations"
KEY_VAR_DECLS_SNAKE = "variable_declarations"
_PROFILE_VAR_DESC = "Build-injected profile runtime configuration."
_MIN_LEAK_TOKEN_LEN = 4
_SKIP_LEAK_SCAN_FILES = frozenset({BUILD_MANIFEST_FILENAME, BUILD_MARKER_FILE})


def compute_brand_variables(
    profile: ProfileIdentity,
    channel: str,
    environment: str,
    *,
    include_channel: bool = True,
) -> ConfigMap:
    """Return the packed ``profile`` OBJECT app variable default."""
    pv, pr = profile.profile_variables, profile_refs
    obj: ConfigMap = {
        pr.PROFILE_FIELD_ID: profile.profile_id,
        pr.PROFILE_FIELD_DISPLAY_NAME: profile.display_name,
        pr.PROFILE_FIELD_ENVIRONMENT: environment,
        pr.PROFILE_FIELD_LEXICON: dict(sorted(pv.lexicon.items())),
        pr.PROFILE_FIELD_URLS: dict(sorted(pv.urls.items())),
        **({pr.PROFILE_FIELD_CHANNEL: channel} if include_channel else {}),
        **{
            a: v
            for a in pr.KNOWN_PROFILE_OPTIONAL_KEYS
            if (v := getattr(pv, a, None))
        },
    }
    return {PROFILE_VAR_NAME: dict(sorted(obj.items()))}


def collect_known_profile_nested_keys(
    profiles: Mapping[str, ProfileIdentity],
) -> dict[str, frozenset[str]]:
    """Return the union of ``lexicon`` and ``urls`` keys across profiles."""
    pvs = [p.profile_variables for p in profiles.values()]
    return {
        profile_refs.PROFILE_FIELD_LEXICON: frozenset().union(
            *(pv.lexicon for pv in pvs)
        ),
        profile_refs.PROFILE_FIELD_URLS: frozenset().union(
            *(pv.urls for pv in pvs)
        ),
    }


def _drop_overwritten_decls(raw_decls: _AnyList) -> _AnyList:
    kept: _AnyList = []
    for decl in raw_decls:
        name = decl.get("name") if isinstance(decl, Mapping) else None
        if name != PROFILE_VAR_NAME:
            kept.append(decl)
            continue
        if decl.get("description") != _PROFILE_VAR_DESC:
            raise BuildError(
                f"App variable '{PROFILE_VAR_NAME}' is reserved for "
                "build-injected profile runtime variables; rename the user "
                "variable declaration."
            )
    return kept


def _clean_decl_list(data: ConfigMap, key: str) -> _AnyList:
    match data.get(key):
        case None:
            return []
        case list() as existing_decls:
            return _drop_overwritten_decls(existing_decls)
        case bad:
            raise BuildError(
                f"Expected '{key}' to be a list, got {type(bad).__name__}."
            )


def merge_brand_variable_declarations(
    data: ConfigMap, brand_vars: _ConfigMapping
) -> bool:
    if PROFILE_VAR_NAME not in brand_vars:
        return False
    decl_key = (
        KEY_VAR_DECLS_SNAKE
        if KEY_VAR_DECLS_SNAKE in data and KEY_VAR_DECLS_CAMEL not in data
        else KEY_VAR_DECLS_CAMEL
    )
    sibling_key = (
        KEY_VAR_DECLS_CAMEL
        if decl_key == KEY_VAR_DECLS_SNAKE
        else KEY_VAR_DECLS_SNAKE
    )
    if sibling_key in data and data[sibling_key] is not None:
        data[sibling_key] = _clean_decl_list(data, sibling_key)
    data[decl_key] = [
        *_clean_decl_list(data, decl_key),
        {
            "name": PROFILE_VAR_NAME,
            "description": _PROFILE_VAR_DESC,
            "schema": {
                "type": "OBJECT",
                "default": brand_vars[PROFILE_VAR_NAME],
            },
        },
    ]
    return True


def _app_decls(path: Path) -> list[tuple[str, _ConfigMapping]]:
    data = read_config_data(path)
    if not isinstance(data, Mapping):
        return []
    return [
        (name, d)
        for key in (KEY_VAR_DECLS_CAMEL, KEY_VAR_DECLS_SNAKE)
        if isinstance(raw := data.get(key), list)
        for d in raw
        if isinstance(d, Mapping) and isinstance(name := d.get("name"), str)
    ]


def collect_declared_variable_defaults(app_paths: list[Path]) -> ConfigMap:
    """Return ``{name: schema.get("default")}`` for declared app variables."""
    defaults: ConfigMap = {}
    for path in app_paths:
        for name, d in _app_decls(path):
            s = d.get("schema")
            defaults[name] = (
                s.get("default") if isinstance(s, Mapping) else None
            )
    return defaults


def check_python_brand_var_refs(
    staging_dir: Path,
    declared_defaults: _ConfigMapping,
    *,
    extra_files: Iterable[Path] = (),
    extra_sources: Iterable[tuple[str, str]] = (),
    known_nested_keys: Mapping[str, frozenset[str]] | None = None,
) -> None:
    """Validate Python ``profile`` and legacy ``profile_*`` variable refs."""
    for py_path, rel in _iter_shipped_files(staging_dir, extra_files):
        if py_path.suffix.lower() == ".py":
            with contextlib.suppress(OSError, UnicodeDecodeError):
                profile_refs.check_profile_source(
                    py_path.read_text("utf-8"),
                    rel,
                    declared_defaults,
                    known_nested_keys=known_nested_keys,
                )
    for rel, source in extra_sources:
        profile_refs.check_profile_source(
            source, rel, declared_defaults, known_nested_keys=known_nested_keys
        )


def _profile_identity_values(profile: ProfileIdentity) -> set[str]:
    pv = profile.profile_variables
    vals = (
        profile.display_name,
        pv.legal_entity,
        pv.assistant_title,
        *pv.urls.values(),
    )
    return {v for v in vals if isinstance(v, str) and v.strip()}


def _collect_config_strings(node: Any, out: list[str]) -> None:
    match node:
        case str():
            out.append(node)
        case list():
            for item in node:
                _collect_config_strings(item, out)
        case Mapping():
            out.extend(k for k in node if isinstance(k, str))
            for val in node.values():
                _collect_config_strings(val, out)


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
    skip_files = (
        _SKIP_LEAK_SCAN_FILES | {FORBIDDEN_TOKENS_GUARDRAIL_REL.as_posix()}
        if resolved_forbidden_tokens(profile)
        else _SKIP_LEAK_SCAN_FILES
    )
    for fpath, rel in _iter_shipped_files(output_root, extra_files):
        if rel not in skip_files:
            _check_strings_for_leaks(
                extract_file_strings(fpath), rel, foreign_tokens
            )
    for rel, source in extra_sources:
        _check_strings_for_leaks((source,), rel, foreign_tokens)
