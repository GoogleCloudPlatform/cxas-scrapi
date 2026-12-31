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

"""Pydantic v2 models and loaders for ``cxas build`` manifests.

Layout under ``<manifests_root>/``::

    profiles/<profile_id>/identity.yaml        -> ProfileIdentity
    profiles/<profile_id>/channel_policy.yaml  -> ChannelPolicy
    locales/content_blocks.yaml                -> ContentBlockCatalog (optional)

Environment configuration, overrides, models, and ``distributions:`` live in
``envs/<name>/config.yaml`` (loaded via ``cxas_scrapi.utils.envs.load_env``).

Profile *identity* (who the profile represents — e.g. a brand, subsidiary,
region, or business unit) and channel *policy* (what a given profile/channel
may do) are deliberately separate files so that business owners edit the former
and platform owners the latter.
"""

from __future__ import annotations

import enum
import math
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, TypeVar

import yaml
from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    ValidationInfo,
    field_validator,
    model_validator,
)

from cxas_scrapi.build.tokens import BuildError
from cxas_scrapi.core.deployments import Deployments
from cxas_scrapi.utils.yaml_utils import load_yaml_12

if TYPE_CHECKING:
    from cxas_scrapi.utils.env_distributions import DistributionConfig
    from cxas_scrapi.utils.envs import ResolvedEnv

_SLUG_CHARS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789_-")
_VAR_KEY_CHARS = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_"
)
_JSON_SCALAR_TYPES = (str, bool, int, float, type(None))
_T = TypeVar("_T")
_ModelT = TypeVar("_ModelT", bound=BaseModel)


def _validate_slug(value: str, min_len: int, max_len: int, label: str) -> str:
    if not (min_len <= len(value) <= max_len) or any(
        ch not in _SLUG_CHARS for ch in value
    ):
        raise ValueError(
            f"{label} '{value}' must be {min_len}..{max_len} lowercase "
            "alphanumeric characters, '-' or '_'."
        )
    return value


def _require_non_blank(value: str) -> str:
    if not value.strip():
        raise ValueError("value must not be blank")
    return value


def _validate_unique_non_blank_list(
    values: list[str], label: str, *, allow_empty: bool = True
) -> list[str]:
    if not allow_empty and not values:
        raise ValueError(f"{label} must not be empty")
    seen: set[str] = set()
    for item in values:
        if not item.strip():
            raise ValueError(f"{label} entries must not be blank")
        if item in seen:
            raise ValueError(f"{label} contains duplicate entry '{item}'")
        seen.add(item)
    return values


_NonBlankStr = Annotated[str, AfterValidator(_require_non_blank)]
_ProfileId = Annotated[
    str, AfterValidator(lambda v: _validate_slug(v, 2, 64, "profile_id"))
]

PROFILES_DIR_NAME: str = "profiles"
LOCALES_DIR_NAME: str = "locales"
IDENTITY_FILENAME: str = "identity.yaml"
CHANNEL_POLICY_FILENAME: str = "channel_policy.yaml"
CONTENT_BLOCKS_FILENAME: str = "content_blocks.yaml"

FIELD_ENV_APP: str = "app"
FORBIDDEN_APP_KEYS: frozenset[str] = frozenset(
    {
        "name",
        "locked",
        "etag",
        "scmSettings",
        "scm_settings",
        "createTime",
        "create_time",
        "updateTime",
        "update_time",
        "deploymentCount",
        "deployment_count",
        "predefinedVariableDeclarations",
        "predefined_variable_declarations",
        "validationErrors",
        "validation_errors",
    }
)


class BuildChannel(str, enum.Enum):
    """Canonical manifest channel names supported by ``cxas build``."""

    VOICE_TELEPHONY = "VOICE_TELEPHONY"
    CONTACT_CENTER = "CONTACT_CENTER"
    DIGITAL_APP = "DIGITAL_APP"
    WEB = "WEB"
    API = "API"


# Channel name (manifest key) -> CES deployment ChannelProfile type.
CHANNEL_PROFILE_TYPES: dict[str, str] = {
    BuildChannel.VOICE_TELEPHONY.value: (
        Deployments.ChannelType.GOOGLE_TELEPHONY_PLATFORM.value
    ),
    BuildChannel.CONTACT_CENTER.value: (
        Deployments.ChannelType.CONTACT_CENTER_AS_A_SERVICE.value
    ),
    BuildChannel.DIGITAL_APP.value: Deployments.ChannelType.WEB_UI.value,
    BuildChannel.WEB.value: Deployments.ChannelType.WEB_UI.value,
    BuildChannel.API.value: Deployments.ChannelType.API.value,
}


class ManifestError(BuildError):
    """Raised when a manifest file is missing or fails validation."""


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class TtsVoice(_StrictModel):
    """One TTS voice binding for a language."""

    voice: _NonBlankStr
    speaking_rate: float = Field(default=1.0, gt=0.0, le=4.0)


class ProfileVariables(_StrictModel):
    """Profile-scoped persona, lexicon, and URL variables."""

    assistant_title: str | None = None
    legal_entity: str | None = None
    tone_guidelines: str | None = None
    lexicon: dict[str, str] = Field(default_factory=dict)
    urls: dict[str, str] = Field(default_factory=dict)

    @field_validator("lexicon", "urls")
    @classmethod
    def _valid_identifier_keys(
        cls, value: dict[str, str], info: ValidationInfo
    ) -> dict[str, str]:
        for key in value:
            if not key or any(ch not in _VAR_KEY_CHARS for ch in key):
                raise ValueError(
                    f"{info.field_name} key '{key}' must match "
                    "^[A-Za-z0-9_]+$ so generated CES variable names are valid."
                )
        return value


class ProfileSettings(_StrictModel):
    """App-level language and TTS voice settings for a build profile."""

    languages: list[str] = Field(default_factory=list)
    tts_voices: dict[str, TtsVoice] = Field(default_factory=dict)

    @field_validator("languages")
    @classmethod
    def _valid_languages(cls, value: list[str]) -> list[str]:
        return _validate_unique_non_blank_list(value, "languages")

    @model_validator(mode="after")
    def _default_languages_from_tts(self) -> ProfileSettings:
        if not self.languages and self.tts_voices:
            langs = _validate_unique_non_blank_list(
                list(self.tts_voices), "languages"
            )
            object.__setattr__(self, "languages", langs)
        return self


class ProfileLintConfig(_StrictModel):
    """Profile-scoped lint rules (e.g. forbidden cross-brand tokens)."""

    # Brand tokens that must never leak into this profile's built bundle
    # (consumed by lint rule P001 ``brand-token-leak``).
    forbidden_tokens: list[str] = Field(default_factory=list)
    enforce_runtime_guardrail: StrictBool = False


class ProfileIdentity(_StrictModel):
    """Business-owned description of a build profile.

    A profile can represent a brand, subsidiary, region, business unit, or
    specialized persona. Rendered by ``cxas build`` into the persona/lexicon
    block of ``global_instruction.txt``, into ``app.json`` / ``app.yaml`` /
    ``app.yml`` ``synthesizeSpeechConfigs`` and ``languageSettings``, and into
    ``@@profile.*@@`` placeholders across app files.
    """

    profile_id: _ProfileId
    display_name: _NonBlankStr
    profile_variables: ProfileVariables = Field(
        default_factory=ProfileVariables
    )
    settings: ProfileSettings = Field(default_factory=ProfileSettings)
    lint: ProfileLintConfig = Field(default_factory=ProfileLintConfig)


class ChannelCapabilities(_StrictModel):
    """What a single channel of a profile may do."""

    entry_agent: _NonBlankStr | None = None
    disabled_agents: list[str] = Field(default_factory=list)
    disabled_tools: list[str] = Field(default_factory=list)
    supported_modalities: list[str] = Field(default_factory=lambda: ["TEXT"])
    deeplink_widgets: bool = False

    @field_validator("supported_modalities")
    @classmethod
    def _non_empty_modalities(cls, value: list[str]) -> list[str]:
        return _validate_unique_non_blank_list(
            value, "supported_modalities", allow_empty=False
        )


class ChannelPolicy(_StrictModel):
    """Platform-owned policy: channels, routing and countries for a profile."""

    profile_id: _ProfileId
    channels: dict[str, ChannelCapabilities]
    api_routing: dict[str, str] = Field(default_factory=dict)
    supported_countries: list[str] = Field(default_factory=list)

    @field_validator("channels")
    @classmethod
    def _known_channels(
        cls, value: dict[str, ChannelCapabilities]
    ) -> dict[str, ChannelCapabilities]:
        if not value:
            raise ValueError("channels must declare at least one channel")
        unknown = sorted(set(value) - set(CHANNEL_PROFILE_TYPES))
        if unknown:
            valid = sorted(CHANNEL_PROFILE_TYPES)
            raise ValueError(
                f"unknown channel(s) {unknown}; expected one of {valid}"
            )
        return value

    @field_validator("supported_countries")
    @classmethod
    def _iso_countries(cls, value: list[str]) -> list[str]:
        _validate_unique_non_blank_list(value, "supported_countries")
        bad = [
            c
            for c in value
            if not (len(c) == 2 and c.isascii() and c.isalpha() and c.isupper())
        ]
        if bad:
            msg = (
                f"supported_countries must be ISO-3166 alpha-2 codes, got {bad}"
            )
            raise ValueError(msg)
        return value


def _validate_json_compatible(value: Any, path: str, section: str) -> None:
    """Reject values that cannot round-trip through strict RFC 8259 JSON."""
    if isinstance(value, list):
        for idx, item in enumerate(value):
            _validate_json_compatible(item, f"{path}[{idx}]", section)
        return
    if isinstance(value, Mapping):
        for key, nested in value.items():
            if not isinstance(key, str):
                raise ValueError(
                    f"Non-string key '{path}.{key}' ({type(key).__name__}) "
                    f"is not permitted in '{section}:' overrides; "
                    "all keys must be strings."
                )
            _validate_json_compatible(nested, f"{path}.{key}", section)
        return
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError(
            f"Non-finite number {value!r} at '{path}' is not permitted in "
            f"'{section}:' overrides; JSON does not support NaN/Infinity."
        )
    if not isinstance(value, _JSON_SCALAR_TYPES):
        raise ValueError(
            f"Value at '{path}' has non-JSON type {type(value).__name__} "
            f"in '{section}:' overrides; quote it as a string."
        )


def validate_app_overlay_mapping(mapping: Any) -> None:
    """Validate ``app:`` overlay key types and reject forbidden App fields."""
    if not isinstance(mapping, Mapping):
        raise ValueError(
            f"'{FIELD_ENV_APP}' must be a mapping, got {type(mapping).__name__}"
        )
    _validate_json_compatible(mapping, FIELD_ENV_APP, FIELD_ENV_APP)
    for key in mapping:
        if key in FORBIDDEN_APP_KEYS:
            raise ValueError(
                f"Forbidden key '{FIELD_ENV_APP}.{key}' in '{FIELD_ENV_APP}:' "
                "overrides: server-managed, read-only, or lock-controlled "
                "CES App fields cannot be set via env manifests."
            )


class ContentBlockCatalog(_StrictModel):
    """Verbatim regulated copy keyed ``profile -> country -> lang -> key``."""

    blocks: dict[str, dict[str, dict[str, dict[str, str]]]] = Field(
        default_factory=dict
    )

    def blocks_for(
        self, profile_id: str, country: str, lang: str
    ) -> dict[str, str] | None:
        """Return the block map for one tuple, or ``None`` if undeclared."""
        try:
            return self.blocks[profile_id][country][lang]
        except KeyError:
            return None


def _lookup_known(
    mapping: Mapping[str, _T], key: str, kind: str, known_label: str
) -> _T:
    try:
        return mapping[key]
    except KeyError as exc:
        known = sorted(mapping)
        raise ManifestError(
            f"Unknown {kind} '{key}'. {known_label}: {known}"
        ) from exc


class Manifests(BaseModel):
    """All manifests loaded from one ``manifests/`` root or env."""

    model_config = ConfigDict(frozen=True)

    root: Path
    profiles: dict[str, ProfileIdentity]
    policies: dict[str, ChannelPolicy]
    content_blocks: ContentBlockCatalog | None = None

    def profile(self, profile_id: str) -> ProfileIdentity:
        return _lookup_known(
            self.profiles, profile_id, "profile", "Known profiles"
        )

    def policy(self, profile_id: str) -> ChannelPolicy:
        if profile_id not in self.policies:
            raise ManifestError(
                f"Profile '{profile_id}' has no {CHANNEL_POLICY_FILENAME}."
            )
        return self.policies[profile_id]


def _read_yaml(path: Path) -> dict[str, Any]:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ManifestError(f"{path}: cannot read manifest: {exc}") from exc
    try:
        data = load_yaml_12(text, unique_keys=True)
    except yaml.YAMLError as exc:
        raise ManifestError(f"{path}: invalid YAML: {exc}") from exc
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ManifestError(f"{path}: expected a mapping at the top level")
    return data


def _load_model(model: type[_ModelT], path: Path) -> _ModelT:
    try:
        return model.model_validate(_read_yaml(path))
    except (ValueError, TypeError) as exc:
        raise ManifestError(f"{path}: {exc}") from exc


def _assert_matching_id(
    path: Path, field_name: str, actual: str, expected: str, source_kind: str
) -> None:
    if actual != expected:
        raise ManifestError(
            f"{path}: {field_name} '{actual}' does not match "
            f"{source_kind} '{expected}'"
        )


def _load_profile_dir(
    profile_dir: Path,
) -> tuple[ProfileIdentity, ChannelPolicy | None]:
    try:
        _validate_slug(profile_dir.name, 2, 64, "Profile directory")
    except ValueError as exc:
        raise ManifestError(str(exc)) from exc
    id_path = profile_dir / IDENTITY_FILENAME
    if not id_path.is_file():
        raise ManifestError(f"Missing '{id_path}'")
    identity = _load_model(ProfileIdentity, id_path)
    _assert_matching_id(
        id_path,
        "profile_id",
        identity.profile_id,
        profile_dir.name,
        "directory name",
    )
    pol_path = profile_dir / CHANNEL_POLICY_FILENAME
    if not pol_path.is_file():
        return identity, None
    policy = _load_model(ChannelPolicy, pol_path)
    _assert_matching_id(
        pol_path,
        "profile_id",
        policy.profile_id,
        profile_dir.name,
        "directory name",
    )
    return identity, policy


def _resolve_manifest_path(project_root: Path, rel_path: str) -> Path:
    """Resolve one explicit relative manifest path inside ``project_root``."""
    raw = Path(rel_path)
    if raw.is_absolute() or rel_path.startswith("~"):
        raise ManifestError(
            f"Manifest path '{rel_path}' must be relative to '{project_root}'."
        )
    root_res = project_root.resolve()
    resolved = (root_res / raw).resolve()
    if not resolved.is_relative_to(root_res):
        raise ManifestError(
            f"Manifest path '{rel_path}' escapes project root '{root_res}'."
        )
    if not resolved.is_file():
        raise ManifestError(f"Missing manifest file '{resolved}'.")
    return resolved


def _check_unique_dist_field(existing: Any, brand: str, filename: str) -> None:
    if existing is not None:
        raise ManifestError(
            f"Distribution '{brand}' declares duplicate '{filename}'."
        )


def _validate_dist_deployments(
    brand: str, dist: DistributionConfig, policy: ChannelPolicy
) -> None:
    for dep_key, dep in dist.deployments.items():
        if dep.channel not in policy.channels:
            raise ManifestError(
                f"Distribution '{brand}' deployment '{dep_key}' references "
                f"channel '{dep.channel}' which is not permitted in "
                f"{CHANNEL_POLICY_FILENAME} (allowed: "
                f"{sorted(policy.channels)})."
            )
        caps = policy.channels[dep.channel]
        if dep.modality not in caps.supported_modalities:
            raise ManifestError(
                f"Distribution '{brand}' deployment '{dep_key}' declares "
                f"modality '{dep.modality}' which is not permitted for channel "
                f"'{dep.channel}' (allowed: {caps.supported_modalities})."
            )


def _load_one_distribution(
    project_root: Path,
    brand: str,
    dist: DistributionConfig,
    seen_blocks: dict[Path, ContentBlockCatalog],
) -> tuple[ProfileIdentity, ChannelPolicy]:
    """Load and validate ``identity.yaml``, ``channel_policy.yaml``, and
    optional ``content_blocks.yaml`` for one ``distributions.<brand>``."""
    identity: ProfileIdentity | None = None
    policy: ChannelPolicy | None = None
    for rel_str in dist.manifests:
        mpath = _resolve_manifest_path(project_root, rel_str)
        name = mpath.name
        if name == CONTENT_BLOCKS_FILENAME:
            if mpath not in seen_blocks:
                seen_blocks[mpath] = _load_model(ContentBlockCatalog, mpath)
            continue
        if name == IDENTITY_FILENAME:
            _check_unique_dist_field(identity, brand, IDENTITY_FILENAME)
            identity = _load_model(ProfileIdentity, mpath)
            _assert_matching_id(
                mpath,
                "profile_id",
                identity.profile_id,
                brand,
                "distribution name",
            )
            continue
        if name == CHANNEL_POLICY_FILENAME:
            _check_unique_dist_field(policy, brand, CHANNEL_POLICY_FILENAME)
            policy = _load_model(ChannelPolicy, mpath)
            _assert_matching_id(
                mpath,
                "profile_id",
                policy.profile_id,
                brand,
                "distribution name",
            )
            continue
        raise ManifestError(
            f"Distribution '{brand}' references unsupported manifest "
            f"'{rel_str}' (expected {IDENTITY_FILENAME}, "
            f"{CHANNEL_POLICY_FILENAME}, or {CONTENT_BLOCKS_FILENAME})."
        )
    if identity is None or policy is None:
        missing = (
            IDENTITY_FILENAME if identity is None else CHANNEL_POLICY_FILENAME
        )
        raise ManifestError(
            f"Distribution '{brand}' must include '{missing}' in manifests."
        )
    _validate_dist_deployments(brand, dist, policy)
    return identity, policy


def _merge_content_blocks(
    catalogs: list[ContentBlockCatalog],
) -> ContentBlockCatalog | None:
    if not catalogs:
        return None
    if len(catalogs) == 1:
        return catalogs[0]
    merged: dict[str, dict[str, dict[str, dict[str, str]]]] = {}
    for cat in catalogs:
        for pid, countries in cat.blocks.items():
            p_map = merged.setdefault(pid, {})
            for country, langs in countries.items():
                c_map = p_map.setdefault(country, {})
                for lang, entries in langs.items():
                    c_map.setdefault(lang, {}).update(entries)
    return ContentBlockCatalog(blocks=merged)


def load_manifests_for_env(
    project_root: str | Path,
    resolved_env: ResolvedEnv,
    *,
    manifests_root: Path | None = None,
) -> Manifests:
    """Load and validate manifests for ``resolved_env.distributions``."""
    proj = Path(project_root)
    profiles: dict[str, ProfileIdentity] = {}
    policies: dict[str, ChannelPolicy] = {}
    seen_blocks: dict[Path, ContentBlockCatalog] = {}
    for brand, dist in sorted(resolved_env.distributions.items()):
        identity, policy = _load_one_distribution(
            proj, brand, dist, seen_blocks
        )
        profiles[identity.profile_id] = identity
        policies[policy.profile_id] = policy

    root = (
        manifests_root
        if manifests_root is not None
        else (proj / "manifests" if (proj / "manifests").is_dir() else proj)
    )
    return Manifests(
        root=root,
        profiles=profiles,
        policies=policies,
        content_blocks=_merge_content_blocks(list(seen_blocks.values())),
    )


def load_manifests(root: str | Path) -> Manifests:
    """Load and validate every manifest under ``root``."""
    root_path = Path(root)
    if not root_path.is_dir():
        raise ManifestError(f"Manifests root '{root_path}' is not a directory")
    profiles_dir = root_path / PROFILES_DIR_NAME
    if not profiles_dir.is_dir():
        raise ManifestError(f"Missing '{profiles_dir}' directory")

    profiles: dict[str, ProfileIdentity] = {}
    policies: dict[str, ChannelPolicy] = {}
    for profile_dir in sorted(p for p in profiles_dir.iterdir() if p.is_dir()):
        identity, policy = _load_profile_dir(profile_dir)
        profiles[identity.profile_id] = identity
        if policy is not None:
            policies[policy.profile_id] = policy

    blocks_path = root_path / LOCALES_DIR_NAME / CONTENT_BLOCKS_FILENAME
    content_blocks = (
        _load_model(ContentBlockCatalog, blocks_path)
        if blocks_path.is_file()
        else None
    )
    return Manifests(
        root=root_path,
        profiles=profiles,
        policies=policies,
        content_blocks=content_blocks,
    )
