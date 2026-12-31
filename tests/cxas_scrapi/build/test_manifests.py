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

import json
from typing import TYPE_CHECKING, Any

import pytest

from cxas_scrapi.build.builder import build_all, build_app
from cxas_scrapi.build.manifests import (
    CHANNEL_PROFILE_TYPES,
    FORBIDDEN_APP_KEYS,
    BuildChannel,
    ChannelCapabilities,
    ContentBlockCatalog,
    ManifestError,
    ProfileIdentity,
    ProfileLintConfig,
    load_manifests,
    load_manifests_for_env,
    validate_app_overlay_mapping,
)
from cxas_scrapi.build.tokens import BuildError
from cxas_scrapi.core.contracts import (
    BUILD_MANIFEST_FILENAME,
    ArtifactDescriptor,
    BuildManifest,
    artifact_descriptor_path,
)
from cxas_scrapi.core.deployments import Deployments
from cxas_scrapi.utils.envs import load_env
from cxas_scrapi.utils.linter import LintContext, build_registry
from tests.cxas_scrapi import build_fixtures as _bf
from tests.cxas_scrapi.cli.cli_helpers import two_channel_deployments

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


@pytest.mark.parametrize("kind", ["relative_traversal", "absolute_path"])
def test_distribution_deployment_key_rejects_path_traversal(
    tmp_path: Path, kind: str
) -> None:
    ws = _bf.make_build_workspace(tmp_path)
    out_root = tmp_path / "dist" / "prod"
    escaped = tmp_path / "dist" / "escaped_dir"
    bad_dep_key = (
        "../../escaped_dir" if kind == "relative_traversal" else str(escaped)
    )
    _write(
        tmp_path / "envs/prod/config.yaml",
        {
            "namespace": "ns",
            "env_vars": {"api": _bf.API_TEMPLATE},
            "distributions": {
                "profile_1": {
                    "app_id": "${namespace}-p1",
                    "manifests": [
                        "manifests/profiles/profile_1/identity.yaml",
                        "manifests/profiles/profile_1/channel_policy.yaml",
                    ],
                    "deployments": {
                        bad_dep_key: {
                            "deployment_id": "dep-1",
                            "channel": "DIGITAL_APP",
                            "modality": "TEXT",
                        }
                    },
                }
            },
        },
    )
    with pytest.raises(BuildError, match="must start with a letter or digit"):
        build_all(
            ws.core,
            ws.manifests,
            out_root,
            "prod",
            package_zip=True,
            project_root=tmp_path,
        )
    assert not escaped.exists()


@pytest.mark.parametrize(
    ("first_key", "second_key"),
    [("web_us", "web-us"), ("digital_app", "digital-app"), ("Web", "web")],
)
def test_distribution_deployment_keys_reject_slug_collision(
    tmp_path: Path, first_key: str, second_key: str
) -> None:
    ws = _bf.make_build_workspace(tmp_path)
    _write(
        tmp_path / "envs/prod/config.yaml",
        {
            "namespace": "ns",
            "env_vars": {"api": _bf.API_TEMPLATE},
            "distributions": {
                "profile_1": {
                    "app_id": "${namespace}-p1",
                    "manifests": [
                        "manifests/profiles/profile_1/identity.yaml",
                        "manifests/profiles/profile_1/channel_policy.yaml",
                    ],
                    "deployments": {
                        first_key: {
                            "deployment_id": "dep-us-1",
                            "channel": "DIGITAL_APP",
                            "modality": "TEXT",
                        },
                        second_key: {
                            "deployment_id": "dep-us-2",
                            "channel": "DIGITAL_APP",
                            "modality": "TEXT",
                        },
                    },
                }
            },
        },
    )
    out_root = tmp_path / "dist" / "prod"
    with pytest.raises(BuildError, match="map to the same output slug"):
        build_all(
            ws.core,
            ws.manifests,
            out_root,
            "prod",
            package_zip=True,
            project_root=tmp_path,
        )


def test_models_default_guardrail_and_data_store_empty_and_non_llm_policies(
    tmp_path: Path,
) -> None:
    ws = _bf.make_build_workspace(tmp_path)
    ws.w(
        "guardrails/content_filter_gr/content_filter_gr.json",
        {
            "displayName": "content_filter_gr",
            "enabled": True,
            "contentFilter": {
                "bannedContents": ["forbidden"],
                "matchType": "SIMPLE_STRING_MATCH",
            },
        },
    )
    ws.w(
        "guardrails/empty_llm_gr/empty_llm_gr.json",
        {"displayName": "empty_llm_gr", "enabled": True, "llmPolicy": {}},
    )
    ws.w(
        "tools/empty_ds/empty_ds.json",
        {"displayName": "empty_ds", "dataStoreTool": {"name": "empty_ds"}},
    )
    ws.w(
        "tools/mod_ds/mod_ds.json",
        {
            "displayName": "mod_ds",
            "dataStoreTool": {
                "name": "mod_ds",
                "modalityConfigs": [
                    {
                        "modalityType": "TEXT",
                        "rewriterConfig": {},
                        "summarizationConfig": {
                            "modelSettings": {"temperature": 0.1}
                        },
                    },
                    {
                        "modalityType": "AUDIO",
                        "rewriterConfig": {
                            "disabled": True,
                            "modelSettings": {},
                        },
                        "summarizationConfig": {"disabled": True},
                    },
                ],
            },
        },
    )
    ws.w(
        "tools/mod_ds_yaml/mod_ds_yaml.yaml",
        "displayName: mod_ds_yaml\n"
        "data_store_tool:\n"
        "  name: mod_ds_yaml\n"
        "  modality_configs:\n"
        "    - modality_type: TEXT\n"
        "      rewriter_config:\n"
        "        prompt: Custom rewrite\n"
        "      summarization_config:\n"
        "        model_settings:\n"
        "          model: gemini-2.5-pro\n",
    )
    _write(
        tmp_path / "envs/prod/config.yaml",
        {
            "env_vars": {"api": _bf.API_TEMPLATE},
            "models": {
                "default": {
                    "guardrail": {"model": "gemini-2.5-flash-lite"},
                    "data_store": {
                        "model": "gemini-2.5-flash",
                        "temperature": 0.3,
                    },
                }
            },
        },
    )
    out = ws.build(tmp_path / "out_models", ch="DIGITAL_APP").out_dir
    cf_gr = json.loads(
        (out / "guardrails/content_filter_gr/content_filter_gr.json").read_text(
            "utf-8"
        )
    )
    assert "modelSettings" not in cf_gr
    empty_llm = json.loads(
        (out / "guardrails/empty_llm_gr/empty_llm_gr.json").read_text("utf-8")
    )
    assert "modelSettings" not in empty_llm
    assert empty_llm["llmPolicy"]["modelSettings"] == {
        "model": "gemini-2.5-flash-lite"
    }
    empty_ds = json.loads(
        (out / "tools/empty_ds/empty_ds.json").read_text("utf-8")
    )
    assert "modelSettings" not in empty_ds["dataStoreTool"]
    assert "modalityConfigs" not in empty_ds["dataStoreTool"]

    mod_ds = json.loads((out / "tools/mod_ds/mod_ds.json").read_text("utf-8"))
    ds_tool = mod_ds["dataStoreTool"]
    assert "modelSettings" not in ds_tool
    text_cfg, audio_cfg = ds_tool["modalityConfigs"]
    assert text_cfg["rewriterConfig"]["modelSettings"] == {
        "model": "gemini-2.5-flash",
        "temperature": 0.3,
    }
    assert text_cfg["summarizationConfig"]["modelSettings"] == {
        "model": "gemini-2.5-flash",
        "temperature": 0.1,
    }
    assert audio_cfg["rewriterConfig"]["modelSettings"] == {}
    assert "modelSettings" not in audio_cfg["summarizationConfig"]

    yaml_ds = _bf.read_yaml(out / "tools/mod_ds_yaml/mod_ds_yaml.yaml")[
        "data_store_tool"
    ]
    assert "modelSettings" not in yaml_ds
    assert "model_settings" not in yaml_ds
    yaml_mc = yaml_ds["modality_configs"][0]
    assert yaml_mc["rewriter_config"]["modelSettings"] == {
        "model": "gemini-2.5-flash",
        "temperature": 0.3,
    }
    assert yaml_mc["summarization_config"]["model_settings"] == {
        "model": "gemini-2.5-pro",
        "temperature": 0.3,
    }

    v003 = build_registry().get("V003")
    assert v003 is not None
    lint_ctx = LintContext(
        project_root=out,
        app_dir=out,
        evals_dir=out / "evaluations",
        app_root=out,
    )
    assert v003.check(out / "tools/empty_ds", "", lint_ctx) == []
    assert v003.check(out / "tools/mod_ds", "", lint_ctx) == []
    assert v003.check(out / "tools/mod_ds_yaml", "", lint_ctx) == []


def test_model_settings_render_tokens(tmp_path: Path) -> None:
    ws = _bf.make_build_workspace(tmp_path)
    _write(
        tmp_path / "envs/prod/config.yaml",
        {
            "namespace": "ns",
            "env_vars": {
                "api": _bf.API_TEMPLATE,
                "default_model": "gemini-2.5-flash",
            },
            "models": {
                "default": {
                    "agent": {"model": "@@env.default_model@@"},
                }
            },
            "distributions": {
                "profile_1": {
                    "app_id": "${namespace}-p1",
                    "manifests": [
                        "manifests/profiles/profile_1/identity.yaml",
                        "manifests/profiles/profile_1/channel_policy.yaml",
                    ],
                    "deployments": {
                        "web": {
                            "deployment_id": "dep-1",
                            "channel": "DIGITAL_APP",
                            "modality": "TEXT",
                            "model_settings": {
                                "model": "@@env.default_model@@"
                            },
                        }
                    },
                }
            },
        },
    )
    out = ws.build(tmp_path / "out_tok", ch="DIGITAL_APP").out_dir
    ag = json.loads(
        (out / "agents/default_agent/default_agent.json").read_text("utf-8")
    )
    ap = json.loads((out / "app.json").read_text("utf-8"))
    assert ag["modelSettings"]["model"] == "gemini-2.5-flash"
    assert ap["modelSettings"]["model"] == "gemini-2.5-flash"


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


def test_channel_capabilities_deployment_id_and_precedence(
    tmp_path: Path,
) -> None:
    assert ChannelCapabilities().deployment_id is None
    assert ChannelCapabilities(deployment_id="dep-v").deployment_id == "dep-v"
    for bad in ("", "   "):
        with pytest.raises(ValueError, match="must not be blank"):
            ChannelCapabilities(deployment_id=bad)
    m = tmp_path / "m"
    _write_min(m)
    _write(m / _POL1, f"{_P1}channels:\n  WEB:\n    deployment_id: dep-web\n")
    pol = load_manifests(m).policy("profile_1")
    assert pol.channels["WEB"].deployment_id == "dep-web"
    _write(m / _POL1, f'{_P1}channels:\n  WEB:\n    deployment_id: "   "\n')
    _raises_manifest(m, "must not be blank")

    def _ids(res: Any) -> tuple[str | None, str | None]:
        assert res.zip_path is not None
        d = ArtifactDescriptor.load_json(artifact_descriptor_path(res.zip_path))
        bm = BuildManifest.load_json(res.out_dir / BUILD_MANIFEST_FILENAME)
        assert d.member is not None
        return bm.member.deployment_id, d.member.deployment_id

    ws = _bf.make_build_workspace(tmp_path)
    pol_rel = "profiles/profile_1/channel_policy.yaml"
    upd = {"deployment_id": "dep-pol"}
    ws.edit_m(pol_rel, lambda d: d["channels"]["VOICE_TELEPHONY"].update(upd))
    r_v = ws.build(tmp_path / "ov", ch="VOICE_TELEPHONY", zip_=True)
    r_d = ws.build(tmp_path / "od", ch="DIGITAL_APP", zip_=True)
    assert (_ids(r_v), _ids(r_d)) == (("dep-pol", "dep-pol"), (None, None))
    mans = [
        "manifests/profiles/profile_1/identity.yaml",
        f"manifests/{pol_rel}",
    ]
    p1 = {
        "app_id": "${namespace}-p1",
        "manifests": mans,
        "deployments": two_channel_deployments("dep-dig", "dep-dist"),
    }
    ws.env_prod(namespace="ns", distributions={"profile_1": p1})
    args = (ws.core, ws.manifests, "profile_1", "VOICE_TELEPHONY", "prod")
    pr = build_app(
        *args, tmp_path / "op", package_zip=True, project_root=tmp_path
    )
    assert _ids(pr) == ("dep-dist", "dep-dist")
