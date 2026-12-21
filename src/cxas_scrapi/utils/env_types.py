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

"""Leaf types, exceptions, and shared validators for CXAS env configs."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from pathlib import Path

logger = logging.getLogger(__name__)

ALLOWED_GCP_KEYS = frozenset(
    {
        "project_id",
        "location",
    }
)
SECRET_KEY_SUBSTRINGS = (
    "api_key",
    "api-key",
    "apikey",
    "token",
    "secret",
    "password",
    "passwd",
    "private_key",
    "privatekey",
    "credential",
    "authorization",
)
# Keys that are safe despite containing a secret-like substring.
_SAFE_KEY_ALLOWLIST = frozenset(
    {
        "max_tokens",
        "max_output_tokens",
        "maxOutputTokens",
        "token_limit",
        "tokenLimit",
    }
)
_SAFE_KEY_SUFFIXES = (
    "secretversion",
    "secret_version",
    "secret-version",
)
_ENV_PLACEHOLDER_RE = re.compile(
    r"^\$(?:[A-Za-z_][A-Za-z0-9_]*|\{[A-Za-z_][A-Za-z0-9_]*\})$"
)


class EnvError(ValueError):
    """Base error raised when loading or validating a CXAS env."""


class EnvNotFoundError(EnvError):
    """Raised when a requested env name or file cannot be located."""


class EnvCycleError(EnvError):
    """Raised when env ``extends`` inheritance contains a cycle."""


class ProtectedEnvError(EnvError):
    """Raised when a local mutation runs against a ``protected: true`` env."""


@dataclass
class GcpConfig:
    """Canonical GCP project and location fields declared in an env."""

    project_id: str | None = None
    location: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize non-None GCP fields to a plain dict."""
        data: dict[str, Any] = {}
        if self.project_id is not None:
            data["project_id"] = self.project_id
        if self.location is not None:
            data["location"] = self.location
        return data


def _is_env_placeholder(value: Any) -> bool:
    """Return True if ``value`` is a ``$VAR`` / ``${VAR}`` placeholder."""
    return isinstance(value, str) and bool(
        _ENV_PLACEHOLDER_RE.match(value.strip())
    )


def scan_secret_like_keys(
    data: Any,
    *,
    prefix: str,
    warnings_out: list[str],
) -> None:
    """Recursively warn on secret-like keys inside env overrides."""
    if isinstance(data, dict):
        for key, value in data.items():
            key_str = str(key)
            key_path = f"{prefix}.{key_str}" if prefix else key_str
            lower = key_str.lower()
            is_safe_key = (
                key_str in _SAFE_KEY_ALLOWLIST
                or lower in _SAFE_KEY_ALLOWLIST
                or lower.endswith(_SAFE_KEY_SUFFIXES)
            )
            if (
                not is_safe_key
                and any(tok in lower for tok in SECRET_KEY_SUBSTRINGS)
                and value is not None
                and not isinstance(value, (dict, list))
                and not _is_env_placeholder(value)
            ):
                msg = (
                    f"Potential secret key '{key_path}' found in env "
                    "overrides. Prefer 'env_file' or Secret Manager instead "
                    "of committing secrets to env files."
                )
                warnings_out.append(msg)
                logger.warning(msg)
            scan_secret_like_keys(
                value, prefix=key_path, warnings_out=warnings_out
            )
    elif isinstance(data, list):
        for idx, item in enumerate(data):
            scan_secret_like_keys(
                item, prefix=f"{prefix}[{idx}]", warnings_out=warnings_out
            )


def validate_gcp_mapping(
    gcp_raw: Any, path: Path, *, prefix: str = "gcp"
) -> None:
    """Validate a ``gcp:`` mapping against ``ALLOWED_GCP_KEYS``."""
    if not isinstance(gcp_raw, dict):
        raise EnvError(f"Env '{path}': '{prefix}' must be a mapping.")
    unknown_gcp = sorted(set(gcp_raw.keys()) - ALLOWED_GCP_KEYS)
    if unknown_gcp:
        raise EnvError(
            f"Env '{path}': unsupported key(s) in '{prefix}': "
            f"{', '.join(unknown_gcp)}. Allowed: "
            f"{', '.join(sorted(ALLOWED_GCP_KEYS))}."
        )
    for gk, gv in gcp_raw.items():
        if gv is not None and not isinstance(gv, str):
            raise EnvError(
                f"Env '{path}': '{prefix}.{gk}' must be a string or null."
            )
