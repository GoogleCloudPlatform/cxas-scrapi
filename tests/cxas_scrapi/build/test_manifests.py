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

"""Unit tests for Profile-Based Build manifest models and loaders."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from cxas_scrapi.build.manifests import (
    CHANNEL_PROFILE_TYPES,
    FORBIDDEN_APP_KEYS,
    BuildChannel,
    ContentBlockCatalog,
    ManifestError,
    load_manifests,
    load_manifests_for_env,
    validate_app_overlay_mapping,
)
from cxas_scrapi.build.tokens import BuildError
from cxas_scrapi.core.deployments import Deployments
from cxas_scrapi.utils.envs import load_env
from tests.cxas_scrapi import build_fixtures as _bf

if TYPE_CHECKING:
    from pathlib import Path

_write, _write_min = _bf.write_file, _bf.write_minimal_profile
_ID1 = "profiles/profile_1/identity.yaml"
_POL1 = "profiles/profile_1/channel_policy.yaml"
_P1 = "profile_id: profile_1\n"


def _raises_manifest(root: Path, match: str) -> None:
    with pytest.raises(ManifestError, match=match):
        load_manifests(root)


def test_load_manifests_happy_path(tmp_path: Path) -> None:
    _write_min(tmp_path)
    blk = "blocks:\n  profile_1:\n    US:\n      en:\n        greeting: Hello\n"
    _write(tmp_path / "locales/content_blocks.yaml", blk)
    m = load_manifests(tmp_path)
    p = m.profile("profile_1")
    assert (p.display_name, p.settings.languages) == (
        "Profile One",
        ["en", "fr"],
    )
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
    ("min", _ID1, ":\n  - [unclosed", "invalid YAML"),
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
    assert ContentBlockCatalog().blocks_for("profile_1", "US", "en") is None


def test_yaml12_preserves_unquoted_country_no_and_booleans(
    tmp_path: Path,
) -> None:
    id_y = "profile_id: nordic_profile\ndisplay_name: Nordic\nsettings:\n  languages: [en, no]\n"
    pol_y = "profile_id: nordic_profile\nsupported_countries: [NO, US]\nchannels:\n  WEB:\n    deeplink_widgets: true\n  API:\n    deeplink_widgets: false\n"
    _write(tmp_path / "profiles/nordic_profile/identity.yaml", id_y)
    _write(tmp_path / "profiles/nordic_profile/channel_policy.yaml", pol_y)
    m = load_manifests(tmp_path)
    p, pol = m.profile("nordic_profile"), m.policy("nordic_profile")
    assert (p.settings.languages, p.settings.tts_voices) == (["en", "no"], {})
    assert pol.supported_countries == ["NO", "US"]
    assert pol.channels["WEB"].deeplink_widgets is True
    assert pol.channels["API"].deeplink_widgets is False


@pytest.mark.parametrize("forbidden_key", sorted(FORBIDDEN_APP_KEYS))
def test_validate_app_overlay_rejects_forbidden_keys(
    forbidden_key: str,
) -> None:
    with pytest.raises(
        ValueError, match=rf"Forbidden key 'app\.{forbidden_key}'"
    ):
        validate_app_overlay_mapping({forbidden_key: "value"})


def test_load_manifests_for_env_distributions_happy_and_errors(
    tmp_path: Path,
) -> None:
    assert issubclass(ManifestError, BuildError)
    assert issubclass(ManifestError, ValueError)
    (tmp_path / ".git").mkdir()
    _write_min(tmp_path / "manifests", "brand_a")
    _write(
        tmp_path / "manifests/locales/content_blocks.yaml",
        "blocks:\n  brand_a:\n    US:\n      en:\n        disclosure: Hello\n",
    )
    _write(
        tmp_path / "envs/prod/config.yaml",
        {
            "namespace": "acme",
            "distributions": {
                "brand_a": {
                    "app_id": "${namespace}-brand-a",
                    "manifests": [
                        "manifests/profiles/brand_a/identity.yaml",
                        "manifests/profiles/brand_a/channel_policy.yaml",
                        "manifests/locales/content_blocks.yaml",
                    ],
                    "deployments": {
                        "web": {
                            "deployment_id": "dep-web",
                            "channel": "WEB",
                            "modality": "TEXT",
                        }
                    },
                }
            },
        },
    )
    resolved = load_env("prod", start_dir=tmp_path)
    assert resolved is not None
    manifests = load_manifests_for_env(tmp_path, resolved)
    assert manifests.profile("brand_a").display_name == "Profile One"
    assert manifests.content_blocks is not None
    assert manifests.content_blocks.blocks_for("brand_a", "US", "en") == {
        "disclosure": "Hello"
    }

    # Unknown channel in deployment fails closed.
    _write(
        tmp_path / "envs/prod/config.yaml",
        {
            "distributions": {
                "brand_a": {
                    "app_id": "app-a",
                    "manifests": [
                        "manifests/profiles/brand_a/identity.yaml",
                        "manifests/profiles/brand_a/channel_policy.yaml",
                    ],
                    "deployments": {
                        "voice": {
                            "deployment_id": "dep-voice",
                            "channel": "VOICE_TELEPHONY",
                            "modality": "AUDIO",
                        }
                    },
                }
            }
        },
    )
    resolved_bad = load_env("prod", start_dir=tmp_path)
    assert resolved_bad is not None
    with pytest.raises(ManifestError, match=r"VOICE_TELEPHONY.*not permitted"):
        load_manifests_for_env(tmp_path, resolved_bad)

    # Escaping manifest path is rejected.
    _write(
        tmp_path / "envs/prod/config.yaml",
        {
            "distributions": {
                "brand_a": {
                    "app_id": "app-a",
                    "manifests": ["../outside.yaml"],
                    "deployments": {
                        "web": {
                            "deployment_id": "dep-web",
                            "channel": "WEB",
                            "modality": "TEXT",
                        }
                    },
                }
            }
        },
    )
    resolved_esc = load_env("prod", start_dir=tmp_path)
    assert resolved_esc is not None
    with pytest.raises(ManifestError, match="escapes project root"):
        load_manifests_for_env(tmp_path, resolved_esc)
