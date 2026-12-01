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
from pydantic import ValidationError

from cxas_scrapi.build.manifests import (
    CHANNEL_PROFILE_TYPES,
    FORBIDDEN_APP_KEYS,
    ContentBlockCatalog,
    EnvManifest,
    ManifestError,
    ModelPins,
    load_manifests,
)
from tests.cxas_scrapi.build_fixtures import (
    write_minimal_profile as _write_minimal_profile,
)

if TYPE_CHECKING:
    from pathlib import Path


def test_load_manifests_happy_path_and_template_shorthand(
    tmp_path: Path,
) -> None:
    _write_minimal_profile(tmp_path)
    envs_dir = tmp_path / "envs"
    envs_dir.mkdir()
    (envs_dir / "prod.yaml").write_text(
        "environment: prod\n"
        "templates:\n"
        "  gcp_project: example-prod\n"
        "gcp_project_template: example-prod-from-root\n"
        "overrides:\n"
        "  region: us-central1\n",
        encoding="utf-8",
    )
    locales_dir = tmp_path / "locales"
    locales_dir.mkdir()
    (locales_dir / "content_blocks.yaml").write_text(
        "blocks:\n  profile_1:\n    US:\n      en:\n        greeting: Hello\n",
        encoding="utf-8",
    )

    manifests = load_manifests(tmp_path)
    profile = manifests.profile("profile_1")
    assert profile.display_name == "Profile One"
    assert profile.languages == ["en", "fr"]
    assert (
        manifests.env("prod").templates["gcp_project"]
        == "example-prod-from-root"
    )
    assert manifests.content_blocks is not None
    assert manifests.content_blocks.blocks_for("profile_1", "US", "en") == {
        "greeting": "Hello"
    }
    assert manifests.content_blocks.missing_tuples(
        "profile_1", ["US", "CA"], ["en", "fr"]
    ) == [
        ("profile_1", "US", "fr"),
        ("profile_1", "CA", "en"),
        ("profile_1", "CA", "fr"),
    ]


def test_channel_profile_types_match_supported_ces_channels() -> None:
    assert set(CHANNEL_PROFILE_TYPES) == {
        "VOICE_TELEPHONY",
        "CONTACT_CENTER",
        "DIGITAL_APP",
        "WEB",
        "API",
    }


@pytest.mark.parametrize(
    ("setup_kind", "rel_path", "content", "expected_match"),
    [
        ("missing_root", None, None, "not a directory"),
        ("empty_root", None, None, "Missing"),
        (
            "raw_profile",
            "profiles/profile_1/identity.yaml",
            "profile_id: profile_2\ndisplay_name: Profile Two\n",
            "does not match directory name",
        ),
        (
            "minimal",
            "profiles/profile_1/channel_policy.yaml",
            "profile_id: profile_1\nchannels:\n  PIGEON: {}\n",
            "unknown channel",
        ),
        (
            "minimal",
            "profiles/profile_1/channel_policy.yaml",
            "profile_id: profile_1\nsupported_countries: ['USA']\n"
            "channels:\n  WEB: {}\n",
            "ISO-3166 alpha-2",
        ),
        (
            "minimal",
            "profiles/profile_1/channel_policy.yaml",
            "profile_id: profile_1\nchannels:\n  WEB:\n"
            "    supported_modalities: []\n",
            "supported_modalities must not be empty",
        ),
        (
            "minimal",
            "profiles/profile_1/identity.yaml",
            "profile_id: profile_1\ndisplay_name: Profile One\n"
            "extra_field: nope\n",
            "Extra inputs are not permitted",
        ),
        (
            "minimal",
            "envs/prod.yaml",
            "environment: staging\n",
            "does not match file name",
        ),
        (
            "minimal",
            "profiles/profile_1/identity.yaml",
            ":\n  - [unclosed",
            "invalid YAML",
        ),
        (
            "minimal",
            "envs/prod.yaml",
            "environment: prod\ntemplates: 123\n",
            r"prod\.yaml",
        ),
    ],
)
def test_load_manifests_validation_errors(
    tmp_path: Path,
    setup_kind: str,
    rel_path: str | None,
    content: str | None,
    expected_match: str,
) -> None:
    root = tmp_path / "manifests"
    if setup_kind == "missing_root":
        with pytest.raises(ManifestError, match=expected_match):
            load_manifests(root)
        return
    root.mkdir()
    if setup_kind == "minimal":
        _write_minimal_profile(root)
    if rel_path is not None and content is not None:
        target = root / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    with pytest.raises(ManifestError, match=expected_match):
        load_manifests(root)


def test_manifests_lookup_errors(tmp_path: Path) -> None:
    _write_minimal_profile(tmp_path)
    manifests = load_manifests(tmp_path)
    with pytest.raises(ManifestError, match="Unknown profile"):
        manifests.profile("missing_profile")
    with pytest.raises(ManifestError, match="Unknown environment"):
        manifests.env("prod")

    catalog = ContentBlockCatalog()
    assert catalog.blocks_for("profile_1", "US", "en") is None


def test_yaml12_preserves_unquoted_country_no_and_booleans(
    tmp_path: Path,
) -> None:
    profile_dir = tmp_path / "profiles" / "nordic_profile"
    profile_dir.mkdir(parents=True)
    (profile_dir / "identity.yaml").write_text(
        "profile_id: nordic_profile\n"
        "display_name: Nordic Profile\n"
        "languages: [en, no]\n",
        encoding="utf-8",
    )
    (profile_dir / "channel_policy.yaml").write_text(
        "profile_id: nordic_profile\n"
        "supported_countries: [NO, US]\n"
        "channels:\n"
        "  WEB:\n"
        "    deeplink_widgets: true\n"
        "  API:\n"
        "    deeplink_widgets: false\n",
        encoding="utf-8",
    )
    envs_dir = tmp_path / "envs"
    envs_dir.mkdir()
    (envs_dir / "prod.yaml").write_text(
        "environment: prod\n"
        "overrides:\n"
        "  enabled: true\n"
        "  disabled: false\n"
        "  country_code: NO\n",
        encoding="utf-8",
    )

    manifests = load_manifests(tmp_path)
    profile = manifests.profile("nordic_profile")
    assert profile.languages == ["en", "no"]
    assert profile.tts_voices == {}

    policy = manifests.policy("nordic_profile")
    assert policy.supported_countries == ["NO", "US"]
    assert policy.channels["WEB"].deeplink_widgets is True
    assert policy.channels["API"].deeplink_widgets is False

    env = manifests.env("prod")
    assert env.overrides == {
        "enabled": True,
        "disabled": False,
        "country_code": "NO",
    }
    assert env.app is None


def test_env_manifest_app_block_and_yaml_anchor_merge(tmp_path: Path) -> None:
    _write_minimal_profile(tmp_path)
    envs_dir = tmp_path / "envs"
    envs_dir.mkdir()
    (envs_dir / "prod.yaml").write_text(
        "environment: prod\n"
        "app:\n"
        "  timeZoneSettings: &tz\n"
        "    timeZone: Europe/Oslo\n"
        "  guardrails:\n"
        "    - safety_guardrail\n"
        "  description: null\n"
        "  audioProcessingConfig:\n"
        "    inactivityTimeout: 300s\n"
        "  variableDeclarations:\n"
        "    - name: country\n"
        "      schema:\n"
        "        type: STRING\n"
        "        default: NO\n"
        "overrides:\n"
        "  tz_copy:\n"
        "    <<: *tz\n"
        "    timeZone: America/New_York\n",
        encoding="utf-8",
    )

    manifests = load_manifests(tmp_path)
    env = manifests.env("prod")
    assert env.app == {
        "timeZoneSettings": {"timeZone": "Europe/Oslo"},
        "guardrails": ["safety_guardrail"],
        "description": None,
        "audioProcessingConfig": {"inactivityTimeout": "300s"},
        "variableDeclarations": [
            {
                "name": "country",
                "schema": {"type": "STRING", "default": "NO"},
            }
        ],
    }
    assert env.overrides == {"tz_copy": {"timeZone": "America/New_York"}}


@pytest.mark.parametrize("forbidden_key", sorted(FORBIDDEN_APP_KEYS))
def test_env_manifest_app_rejects_forbidden_keys(
    tmp_path: Path, forbidden_key: str
) -> None:
    _write_minimal_profile(tmp_path)
    envs_dir = tmp_path / "envs"
    envs_dir.mkdir()
    (envs_dir / "prod.yaml").write_text(
        f"environment: prod\napp:\n  {forbidden_key}: value\n",
        encoding="utf-8",
    )

    with pytest.raises(
        ManifestError,
        match=rf"(?s)prod\.yaml:.*Forbidden key 'app\.{forbidden_key}'",
    ):
        load_manifests(tmp_path)


@pytest.mark.parametrize(
    ("yaml_snippet", "expected_match"),
    [
        ("app:\n  200: bad\n", r"(?s)prod\.yaml:.*Non-string key 'app\.200'"),
        ("app:\n  true: bad\n", r"(?s)prod\.yaml:.*Non-string key 'app\.True'"),
        (
            "app:\n  audioProcessingConfig:\n    123: bad\n",
            r"(?s)prod\.yaml:.*Non-string key 'app\.audioProcessingConfig\.123'",
        ),
        (
            "app:\n  variableDeclarations:\n    - 123: bad\n",
            r"(?s)prod\.yaml:.*Non-string key 'app\.variableDeclarations\[0\]\.123'",
        ),
        ("app:\n  - not_a_dict\n", r"(?s)prod\.yaml:.*'app' must be a mapping"),
    ],
)
def test_env_manifest_app_rejects_non_string_keys_and_non_mapping(
    tmp_path: Path, yaml_snippet: str, expected_match: str
) -> None:
    _write_minimal_profile(tmp_path)
    envs_dir = tmp_path / "envs"
    envs_dir.mkdir()
    (envs_dir / "prod.yaml").write_text(
        f"environment: prod\n{yaml_snippet}", encoding="utf-8"
    )

    with pytest.raises(ManifestError, match=expected_match):
        load_manifests(tmp_path)


def test_env_manifest_rejects_duplicate_yaml_keys(tmp_path: Path) -> None:
    _write_minimal_profile(tmp_path)
    envs_dir = tmp_path / "envs"
    envs_dir.mkdir()
    (envs_dir / "prod.yaml").write_text(
        "environment: prod\n"
        "app:\n"
        "  description: first\n"
        "  description: second\n",
        encoding="utf-8",
    )

    with pytest.raises(
        ManifestError, match=r"prod\.yaml:.*Duplicate mapping key 'description'"
    ):
        load_manifests(tmp_path)


@pytest.mark.parametrize("section", ["app", "overrides"])
@pytest.mark.parametrize(
    ("entry_yaml", "expected_match"),
    [
        ("release_date: 2026-01-15\n", r"non-JSON type date"),
        ("threshold: .nan\n", r"Non-finite number"),
        ("limit: .inf\n", r"Non-finite number"),
        ("nested:\n    200: bad\n", r"Non-string key '.*\.nested\.200'"),
    ],
)
def test_env_manifest_rejects_non_json_values_and_nested_non_string_keys(
    tmp_path: Path, section: str, entry_yaml: str, expected_match: str
) -> None:
    _write_minimal_profile(tmp_path)
    envs_dir = tmp_path / "envs"
    envs_dir.mkdir()
    (envs_dir / "prod.yaml").write_text(
        f"environment: prod\n{section}:\n  {entry_yaml}",
        encoding="utf-8",
    )

    with pytest.raises(
        ManifestError, match=rf"(?s)prod\.yaml:.*{expected_match}"
    ):
        load_manifests(tmp_path)


def test_env_manifest_directory_and_bare_template_key_raise_manifest_error(
    tmp_path: Path,
) -> None:
    _write_minimal_profile(tmp_path)
    envs_dir = tmp_path / "envs"
    envs_dir.mkdir()
    (envs_dir / "broken.yaml").mkdir()

    with pytest.raises(
        ManifestError, match=r"broken\.yaml: cannot read manifest"
    ):
        load_manifests(tmp_path)

    (envs_dir / "broken.yaml").rmdir()
    (envs_dir / "prod.yaml").write_text(
        "environment: prod\n_template: https://api.example.com\n",
        encoding="utf-8",
    )

    with pytest.raises(
        ManifestError, match=r"(?s)prod\.yaml:.*Invalid key '_template'"
    ):
        load_manifests(tmp_path)


def test_model_pins_validation_and_whitespace_stripping() -> None:
    pins = ModelPins.model_validate(
        {
            "agent": "  gemini-3.5-flash  ",
            "guardrail": "\tgemini-3.5-flash-lite\n",
            "data_store": " gemini-3.5-flash-lite ",
        }
    )
    assert pins.agent == "gemini-3.5-flash"
    assert pins.guardrail == "gemini-3.5-flash-lite"
    assert pins.data_store == "gemini-3.5-flash-lite"

    for bad in (
        {"agent": ""},
        {"guardrail": "   "},
        {"data_store": "\t\n"},
        {"agent": 123},
        {"agent": True},
        {"unknown_slot": "gemini-3.5-flash"},
    ):
        with pytest.raises(ValidationError):
            ModelPins.model_validate(bad)


@pytest.mark.parametrize("locked_val", ["true", "false", "null"])
def test_env_manifest_app_rejects_locked_values(
    tmp_path: Path, locked_val: str
) -> None:
    _write_minimal_profile(tmp_path)
    envs_dir = tmp_path / "envs"
    envs_dir.mkdir()
    (envs_dir / "prod.yaml").write_text(
        f"environment: prod\napp:\n  locked: {locked_val}\n",
        encoding="utf-8",
    )

    with pytest.raises(
        ManifestError, match=r"(?s)prod\.yaml:.*Forbidden key 'app\.locked'"
    ):
        load_manifests(tmp_path)


@pytest.mark.parametrize(
    "app_yaml",
    [
        "  modelSettings:\n    model: gemini-3.5-pro\n",
        "  model_settings:\n    model: gemini-3.5-pro\n",
        "  modelSettings: null\n",
        "  model_settings: null\n",
        "  modelSettings:\n    model: null\n",
        "  model_settings:\n    model: null\n",
    ],
)
def test_env_manifest_rejects_app_model_conflict_when_agent_pin_set(
    tmp_path: Path, app_yaml: str
) -> None:
    _write_minimal_profile(tmp_path)
    envs_dir = tmp_path / "envs"
    envs_dir.mkdir()
    (envs_dir / "prod.yaml").write_text(
        "environment: prod\n"
        "models:\n"
        "  agent: gemini-3.5-flash\n"
        f"app:\n{app_yaml}",
        encoding="utf-8",
    )

    with pytest.raises(
        ManifestError,
        match=r"(?s)prod\.yaml:.*Conflicting key 'app\.model.*models\.agent",
    ):
        load_manifests(tmp_path)


def test_env_manifest_allows_non_model_settings_and_unpinned_agent_model() -> (
    None
):
    with_temp = EnvManifest.model_validate(
        {
            "environment": "prod",
            "models": {"agent": "gemini-3.5-flash"},
            "app": {"modelSettings": {"temperature": 0.2}},
        }
    )
    assert with_temp.app == {"modelSettings": {"temperature": 0.2}}
    assert with_temp.models is not None
    assert with_temp.models.agent == "gemini-3.5-flash"

    guardrail_only = EnvManifest.model_validate(
        {
            "environment": "prod",
            "models": {"guardrail": "gemini-3.5-flash-lite"},
            "app": {"modelSettings": {"model": "gemini-3.5-flash"}},
        }
    )
    assert guardrail_only.app == {
        "modelSettings": {"model": "gemini-3.5-flash"}
    }


@pytest.mark.parametrize(
    "app_yaml",
    [
        '  modelSettings: "garbage"\n',
        "  modelSettings: [1, 2]\n",
        "  modelSettings: 42\n",
        "  modelSettings: true\n",
        '  model_settings: "garbage"\n',
    ],
)
def test_env_manifest_rejects_non_mapping_model_settings_when_agent_pin_set(
    tmp_path: Path, app_yaml: str
) -> None:
    _write_minimal_profile(tmp_path)
    envs_dir = tmp_path / "envs"
    envs_dir.mkdir()
    (envs_dir / "prod.yaml").write_text(
        "environment: prod\n"
        "models:\n"
        "  agent: gemini-3.5-flash\n"
        f"app:\n{app_yaml}",
        encoding="utf-8",
    )

    with pytest.raises(ManifestError, match=r"(?s)prod\.yaml:.*model"):
        load_manifests(tmp_path)


@pytest.mark.parametrize(
    "raw_locked",
    ["yes", "no", '"true"', '"false"', "1", "0"],
)
def test_env_manifest_locked_rejects_non_boolean_yaml_values(
    tmp_path: Path, raw_locked: str
) -> None:
    _write_minimal_profile(tmp_path)
    envs_dir = tmp_path / "envs"
    envs_dir.mkdir()
    (envs_dir / "prod.yaml").write_text(
        f"environment: prod\nlocked: {raw_locked}\n",
        encoding="utf-8",
    )

    with pytest.raises(ManifestError, match=r"(?s)prod\.yaml:.*locked"):
        load_manifests(tmp_path)
