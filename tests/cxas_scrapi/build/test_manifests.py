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

"""Unit tests for Profile-Based Build manifest models and loader."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from cxas_scrapi.build.manifests import (
    CHANNEL_PROFILE_TYPES,
    FORBIDDEN_APP_KEYS,
    BuildChannel,
    ContentBlockCatalog,
    ManifestError,
    ProfileIdentity,
    ProfileLintConfig,
    load_manifests,
)
from cxas_scrapi.build.tokens import BuildError
from cxas_scrapi.core.deployments import Deployments
from tests.cxas_scrapi import build_fixtures as _bf

if TYPE_CHECKING:
    from pathlib import Path

_write, _write_min = _bf.write_file, _bf.write_minimal_profile
_ID1 = "profiles/profile_1/identity.yaml"
_POL1 = "profiles/profile_1/channel_policy.yaml"
_PROD = "envs/prod.yaml"
_P1 = "profile_id: profile_1\n"


def _raises_manifest(root: Path, match: str) -> None:
    with pytest.raises(ManifestError, match=match):
        load_manifests(root)


def _write_env(root: Path, body: str, name: str = "prod") -> Path:
    _write_min(root)
    return _write(root / f"envs/{name}.yaml", f"environment: {name}\n{body}")


def test_load_manifests_happy_path_and_template_shorthand(
    tmp_path: Path,
) -> None:
    body = "templates:\n  gcp_project: example-prod\ngcp_project_template: example-prod-from-root\noverrides:\n  region: us-central1\n"
    _write_env(tmp_path, body)
    blk = "blocks:\n  profile_1:\n    US:\n      en:\n        greeting: Hello\n"
    _write(tmp_path / "locales/content_blocks.yaml", blk)
    m = load_manifests(tmp_path)
    p = m.profile("profile_1")
    assert (p.display_name, p.settings.languages) == (
        "Profile One",
        ["en", "fr"],
    )
    assert m.env("prod").templates["gcp_project"] == "example-prod-from-root"
    assert m.content_blocks is not None
    assert m.content_blocks.blocks_for("profile_1", "US", "en") == {
        "greeting": "Hello"
    }


def test_channel_profile_types_match_supported_ces_channels() -> None:
    exp = {"VOICE_TELEPHONY", "CONTACT_CENTER", "DIGITAL_APP", "WEB", "API"}
    assert set(CHANNEL_PROFILE_TYPES) == {c.value for c in BuildChannel} == exp
    ces = {ct.value for ct in Deployments.ChannelType}
    assert set(CHANNEL_PROFILE_TYPES.values()) <= ces


_D1 = f"{_P1}display_name: One\n"
_W = f"{_P1}channels:\n  WEB:"
_B, _D = "must not be blank", "duplicate"
_VAL_ERRS = [
    ("missing_root", None, None, "not a directory"),
    ("empty_root", None, None, "Missing"),
    ("raw", _ID1, "profile_id: profile_2\ndisplay_name: Two\n", "directory"),
    ("min", _POL1, f"{_P1}channels:\n  PIGEON: {{}}\n", "unknown channel"),
    (
        "min",
        _POL1,
        f"{_P1}supported_countries: ['USA']\nchannels:\n  WEB: {{}}\n",
        "ISO-3166",
    ),
    ("min", _POL1, f"{_W}\n    supported_modalities: []\n", "not be empty"),
    ("min", _ID1, f"{_D1}extra_field: nope\n", "Extra inputs"),
    ("min", _PROD, "environment: staging\n", "does not match file name"),
    ("min", _ID1, ":\n  - [unclosed", "invalid YAML"),
    ("min", _PROD, "environment: prod\ntemplates: 123\n", r"prod\.yaml"),
    ("min", _ID1, f'{_P1}display_name: "   "\n', _B),
    (
        "min",
        _ID1,
        f'{_D1}settings:\n  tts_voices:\n    en: {{voice: "   "}}\n',
        _B,
    ),
    ("min", _ID1, f"{_D1}settings:\n  languages: [en, en]\n", _D),
    (
        "min",
        _ID1,
        f"{_D1}profile_variables:\n  lexicon:\n    bad-key: Val\n",
        r"lexicon key 'bad-key'",
    ),
    (
        "min",
        _ID1,
        f"{_D1}profile_variables:\n  urls:\n    bad.key: https://example.com\n",
        r"urls key 'bad\.key'",
    ),
    (
        "min",
        _ID1,
        f'{_D1}profile_variables:\n  lexicon:\n    "": Val\n',
        r"lexicon key ''",
    ),
    (
        "min",
        _POL1,
        f"{_P1}supported_countries: [US, US]\nchannels:\n  WEB: {{}}\n",
        _D,
    ),
    ("min", _POL1, f'{_W}\n    supported_modalities: ["", "TEXT"]\n', _B),
    ("min", _POL1, f"{_W}\n    supported_modalities: [TEXT, TEXT]\n", _D),
]


@pytest.mark.parametrize(("kind", "rel", "content", "match"), _VAL_ERRS)
def test_load_manifests_validation_errors(
    tmp_path: Path, kind: str, rel: str | None, content: str | None, match: str
) -> None:
    root = tmp_path / "manifests"
    if kind != "missing_root":
        root.mkdir()
    if kind == "min":
        _write_min(root)
    if rel is not None and content is not None:
        _write(root / rel, content)
    _raises_manifest(root, match)


def test_manifests_lookup_errors(tmp_path: Path) -> None:
    _write_min(tmp_path)
    manifests = load_manifests(tmp_path)
    with pytest.raises(ManifestError, match="Unknown profile"):
        manifests.profile("missing_profile")
    with pytest.raises(ManifestError, match="Unknown environment"):
        manifests.env("prod")
    assert ContentBlockCatalog().blocks_for("profile_1", "US", "en") is None


def test_yaml12_preserves_unquoted_country_no_and_booleans(
    tmp_path: Path,
) -> None:
    id_y = "profile_id: nordic_profile\ndisplay_name: Nordic\nsettings:\n  languages: [en, no]\n"
    pol_y = "profile_id: nordic_profile\nsupported_countries: [NO, US]\nchannels:\n  WEB:\n    deeplink_widgets: true\n  API:\n    deeplink_widgets: false\n"
    env_y = "environment: prod\noverrides:\n  enabled: true\n  disabled: false\n  country_code: NO\n"
    _write(tmp_path / "profiles/nordic_profile/identity.yaml", id_y)
    _write(tmp_path / "profiles/nordic_profile/channel_policy.yaml", pol_y)
    _write(tmp_path / "envs/prod.yaml", env_y)
    m = load_manifests(tmp_path)
    p, pol, env = (
        m.profile("nordic_profile"),
        m.policy("nordic_profile"),
        m.env("prod"),
    )
    assert (p.settings.languages, p.settings.tts_voices) == (["en", "no"], {})
    assert pol.supported_countries == ["NO", "US"]
    assert pol.channels["WEB"].deeplink_widgets is True
    assert pol.channels["API"].deeplink_widgets is False
    exp_o = {"enabled": True, "disabled": False, "country_code": "NO"}
    assert env.overrides == exp_o
    assert env.app is None


def test_env_manifest_app_block_and_yaml_anchor_merge(tmp_path: Path) -> None:
    body = "app:\n  timeZoneSettings: &tz\n    timeZone: Europe/Oslo\n  guardrails: [safety_guardrail]\n  description: null\n  audioProcessingConfig:\n    inactivityTimeout: 300s\n  variableDeclarations:\n    - name: country\n      schema:\n        type: STRING\n        default: NO\noverrides:\n  tz_copy:\n    <<: *tz\n    timeZone: America/New_York\n"
    _write_env(tmp_path, body)
    env = load_manifests(tmp_path).env("prod")
    assert env.app == {
        "timeZoneSettings": {"timeZone": "Europe/Oslo"},
        "guardrails": ["safety_guardrail"],
        "description": None,
        "audioProcessingConfig": {"inactivityTimeout": "300s"},
        "variableDeclarations": [
            {"name": "country", "schema": {"type": "STRING", "default": "NO"}}
        ],
    }
    assert env.overrides == {"tz_copy": {"timeZone": "America/New_York"}}


@pytest.mark.parametrize("forbidden_key", sorted(FORBIDDEN_APP_KEYS))
def test_env_manifest_app_rejects_forbidden_keys(
    tmp_path: Path, forbidden_key: str
) -> None:
    _write_env(tmp_path, f"app:\n  {forbidden_key}: value\n")
    _raises_manifest(
        tmp_path, rf"(?s)prod\.yaml:.*Forbidden key 'app\.{forbidden_key}'"
    )


_ENV_ERRS = [
    ("app:\n  200: bad\n", r"Non-string key 'app\.200'"),
    ("app:\n  true: bad\n", r"Non-string key 'app\.True'"),
    (
        "app:\n  audioProcessingConfig:\n    123: bad\n",
        r"app\.audioProcessingConfig\.123",
    ),
    (
        "app:\n  variableDeclarations:\n    - 123: bad\n",
        r"app\.variableDeclarations\[0\]\.123",
    ),
    ("app:\n  - not_a_dict\n", r"'app' must be a mapping"),
    (
        "app:\n  description: first\n  description: second\n",
        r"Duplicate mapping key 'description'",
    ),
    ("_template: https://api.example.com\n", r"Invalid key '_template'"),
]


@pytest.mark.parametrize(("yaml_snippet", "expected_match"), _ENV_ERRS)
def test_env_manifest_validation_errors(
    tmp_path: Path, yaml_snippet: str, expected_match: str
) -> None:
    _write_env(tmp_path, yaml_snippet)
    _raises_manifest(tmp_path, rf"(?s)prod\.yaml:.*{expected_match}")


_NON_JSON_CASES = [
    ("release_date: 2026-01-15\n", r"non-JSON type date"),
    ("threshold: .nan\n", r"Non-finite number"),
    ("limit: .inf\n", r"Non-finite number"),
    ("nested:\n    200: bad\n", r"Non-string key '.*\.nested\.200'"),
]


@pytest.mark.parametrize("section", ["app", "overrides"])
@pytest.mark.parametrize(("entry_yaml", "expected_match"), _NON_JSON_CASES)
def test_env_manifest_rejects_non_json_values_and_nested_non_string_keys(
    tmp_path: Path, section: str, entry_yaml: str, expected_match: str
) -> None:
    _write_env(tmp_path, f"{section}:\n  {entry_yaml}")
    _raises_manifest(tmp_path, rf"(?s)prod\.yaml:.*{expected_match}")


def test_env_manifest_directory_raises_manifest_error(tmp_path: Path) -> None:
    assert issubclass(ManifestError, BuildError)
    assert issubclass(ManifestError, ValueError)
    _write_min(tmp_path)
    (tmp_path / "envs/broken.yaml").mkdir(parents=True)
    _raises_manifest(tmp_path, r"broken\.yaml: cannot read manifest")


def test_profile_identity_accepts_forbidden_tokens_for_p001() -> None:
    identity = ProfileIdentity(
        profile_id="brand_1",
        display_name="Brand One",
        lint=ProfileLintConfig(
            forbidden_tokens=["LegacyBrand", "SisterSecret"]
        ),
    )
    assert identity.lint.forbidden_tokens == ["LegacyBrand", "SisterSecret"]
    assert (
        ProfileIdentity(profile_id="b2", display_name="B").lint.forbidden_tokens
        == []
    )
