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

"""Tests for 3-slot model pins and manifest lock policy validation."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import pytest
import yaml
from pydantic import ValidationError

from cxas_scrapi.build.builder import BuildError
from cxas_scrapi.build.manifests import (
    EnvManifest,
    ManifestError,
    ModelPins,
    load_manifests,
)
from cxas_scrapi.build.model_pins import apply_model_pins
from cxas_scrapi.core.contracts import (
    BUILD_MANIFEST_FILENAME,
    BuildManifest,
)
from cxas_scrapi.utils.lint_rules.polymorphic import PinnedGaModels
from cxas_scrapi.utils.linter import LintContext
from tests.cxas_scrapi.build_fixtures import (
    API_TEMPLATE,
    make_build_workspace,
    read_json,
    write_minimal_profile,
)

if TYPE_CHECKING:
    from pathlib import Path

_AGENT_MODEL = "gemini-3.5-flash"
_GUARDRAIL_MODEL = "gemini-3.5-flash-lite"
_DATA_STORE_MODEL = "gemini-3.5-pro"


def test_model_pins_strip_whitespace_and_reject_bad_values() -> None:
    pins = ModelPins.model_validate(
        {
            "agent": f"  {_AGENT_MODEL}  ",
            "guardrail": f"\t{_GUARDRAIL_MODEL}\n",
            "data_store": f" {_DATA_STORE_MODEL} ",
        }
    )
    assert (pins.agent, pins.guardrail, pins.data_store) == (
        _AGENT_MODEL,
        _GUARDRAIL_MODEL,
        _DATA_STORE_MODEL,
    )
    for bad in (
        {"agent": ""},
        {"guardrail": "   "},
        {"data_store": "\t\n"},
        {"agent": 123},
        {"agent": True},
        {"unknown_slot": _AGENT_MODEL},
    ):
        with pytest.raises(ValidationError):
            ModelPins.model_validate(bad)


def _assert_invalid_prod_env(
    tmp_path: Path, body: str, error_pattern: str
) -> None:
    write_minimal_profile(tmp_path)
    (tmp_path / "envs").mkdir()
    (tmp_path / "envs" / "prod.yaml").write_text(
        f"environment: prod\n{body}", encoding="utf-8"
    )
    with pytest.raises(ManifestError, match=error_pattern):
        load_manifests(tmp_path)


@pytest.mark.parametrize(
    "app_yaml",
    [
        "  modelSettings:\n    model: gemini-3.5-pro\n",
        "  model_settings:\n    model: gemini-3.5-pro\n",
        "  modelSettings: null\n",
        "  model_settings: null\n",
        '  modelSettings: "garbage"\n',
        "  modelSettings: [1, 2]\n",
    ],
)
def test_env_manifest_rejects_app_model_conflict_when_agent_pin_set(
    tmp_path: Path, app_yaml: str
) -> None:
    _assert_invalid_prod_env(
        tmp_path,
        f"models:\n  agent: {_AGENT_MODEL}\napp:\n{app_yaml}",
        r"(?s)prod\.yaml:.*model",
    )


def test_env_manifest_allows_non_model_settings_and_unpinned_agent_model() -> (
    None
):
    with_temp = EnvManifest.model_validate(
        {
            "environment": "prod",
            "models": {"agent": _AGENT_MODEL},
            "app": {"modelSettings": {"temperature": 0.2}},
        }
    )
    assert with_temp.app == {"modelSettings": {"temperature": 0.2}}
    assert with_temp.models is not None
    assert with_temp.models.agent == _AGENT_MODEL

    guardrail_only = EnvManifest.model_validate(
        {
            "environment": "prod",
            "models": {"guardrail": _GUARDRAIL_MODEL},
            "app": {"modelSettings": {"model": _AGENT_MODEL}},
        }
    )
    assert guardrail_only.app == {"modelSettings": {"model": _AGENT_MODEL}}


@pytest.mark.parametrize(
    ("body", "pattern"),
    [
        ("locked: yes\n", r"(?s)prod\.yaml:.*locked"),
        ("locked: no\n", r"(?s)prod\.yaml:.*locked"),
        ('locked: "true"\n', r"(?s)prod\.yaml:.*locked"),
        ('locked: "false"\n', r"(?s)prod\.yaml:.*locked"),
        ("locked: 1\n", r"(?s)prod\.yaml:.*locked"),
        ("locked: 0\n", r"(?s)prod\.yaml:.*locked"),
        (
            "app:\n  locked: true\n",
            r"(?s)prod\.yaml:.*Forbidden key 'app\.locked'",
        ),
        (
            "app:\n  locked: false\n",
            r"(?s)prod\.yaml:.*Forbidden key 'app\.locked'",
        ),
        (
            "app:\n  locked: null\n",
            r"(?s)prod\.yaml:.*Forbidden key 'app\.locked'",
        ),
    ],
)
def test_env_manifest_rejects_invalid_or_app_locked_values(
    tmp_path: Path, body: str, pattern: str
) -> None:
    _assert_invalid_prod_env(tmp_path, body, pattern)


def _write_pinned_env(ws: Any, *, locked: bool | None = True) -> None:
    data: dict[str, Any] = {
        "environment": "prod",
        "templates": {"api": API_TEMPLATE},
        "models": {
            "agent": _AGENT_MODEL,
            "guardrail": _GUARDRAIL_MODEL,
            "data_store": _DATA_STORE_MODEL,
        },
        "app": {"modelSettings": {"temperature": 0.3}},
    }
    if locked is not None:
        data["locked"] = locked
    ws.m("envs/prod.yaml", data)


def test_build_applies_agent_and_guardrail_model_pins(
    tmp_path: Path,
) -> None:
    ws = make_build_workspace(tmp_path)
    ws.w(
        "guardrails/custom_security.yaml",
        (
            "llm_prompt_security:\n"
            "  custom_policy:\n"
            "    prompt: Block prompt injection.\n"
            "    model_settings:\n"
            "      temperature: 0.1\n"
        ),
    )
    ws.w(
        "guardrails/default_security/default_security.json",
        {
            "displayName": "default_security",
            "llmPromptSecurity": {"defaultSettings": {}},
        },
    )
    _write_pinned_env(ws, locked=True)

    out = tmp_path / "out"
    ws.build(out)

    app_cfg = read_json(out / "app.json")
    assert app_cfg["modelSettings"] == {
        "temperature": 0.3,
        "model": _AGENT_MODEL,
    }
    assert "locked" not in app_cfg
    assert (
        read_json(out / "agents/default_agent/default_agent.json")[
            "modelSettings"
        ]["model"]
        == _AGENT_MODEL
    )

    policy_gr = read_json(
        out / "guardrails/profile_guardrail/profile_guardrail.json"
    )
    assert policy_gr["llmPolicy"]["modelSettings"]["model"] == _GUARDRAIL_MODEL

    custom_sec = yaml.safe_load(
        (out / "guardrails/custom_security.yaml").read_text("utf-8")
    )
    assert custom_sec["llm_prompt_security"]["custom_policy"][
        "model_settings"
    ] == {
        "temperature": 0.1,
        "model": _GUARDRAIL_MODEL,
    }
    assert "modelSettings" not in custom_sec["llm_prompt_security"]
    assert "model_settings" not in custom_sec["llm_prompt_security"]

    default_sec = read_json(
        out / "guardrails/default_security/default_security.json"
    )
    assert default_sec["llmPromptSecurity"] == {"defaultSettings": {}}


def test_build_applies_data_store_pins_records_manifest_and_passes_p005(
    tmp_path: Path,
) -> None:
    ws = make_build_workspace(tmp_path)
    ws.w(
        "tools/kb_tool/kb_tool.json",
        {
            "displayName": "kb_tool",
            "dataStoreTool": {
                "modalityConfigs": [
                    {
                        "modalityType": "TEXT",
                        "rewriterConfig": {"modelSettings": {"model": "old"}},
                        "summarizationConfig": {},
                    },
                    {
                        "modalityType": "AUDIO",
                        "rewriterConfig": {},
                        "summarizationConfig": {
                            "modelSettings": {"model": "old"}
                        },
                    },
                ]
            },
        },
    )
    _write_pinned_env(ws, locked=True)

    out = tmp_path / "out"
    ws.build(out)

    modalities = read_json(out / "tools/kb_tool/kb_tool.json")["dataStoreTool"][
        "modalityConfigs"
    ]
    for modality in modalities:
        assert (
            modality["rewriterConfig"]["modelSettings"]["model"]
            == _DATA_STORE_MODEL
        )
        assert (
            modality["summarizationConfig"]["modelSettings"]["model"]
            == _DATA_STORE_MODEL
        )
    assert "modelSettings" not in read_json(
        out / "tools/active_tool/active_tool.json"
    )

    manifest = BuildManifest.load_json(out / BUILD_MANIFEST_FILENAME)
    assert manifest.model_pins == {
        "agent": _AGENT_MODEL,
        "guardrail": _GUARDRAIL_MODEL,
        "data_store": _DATA_STORE_MODEL,
    }
    assert manifest.lock_policy == {"locked": True}

    lint_ctx = LintContext(
        project_root=out, app_dir=out, evals_dir=out, app_root=out
    )
    assert PinnedGaModels().check(out / "app.json", "", lint_ctx) == []


def test_build_skips_disabled_data_store_rewriter_and_summarizer(
    tmp_path: Path,
) -> None:
    ws = make_build_workspace(tmp_path)
    ws.w(
        "tools/kb_tool/kb_tool.json",
        {
            "displayName": "kb_tool",
            "dataStoreTool": {
                "modalityConfigs": [
                    {
                        "modalityType": "TEXT",
                        "rewriterConfig": {
                            "disabled": True,
                            "modelSettings": {"model": "gemini-2.0-flash"},
                        },
                        "summarizationConfig": {
                            "disabled": True,
                        },
                    },
                    {
                        "modalityType": "AUDIO",
                        "rewriterConfig": {"disabled": False},
                        "summarizationConfig": {},
                    },
                ]
            },
        },
    )
    _write_pinned_env(ws, locked=None)

    out = tmp_path / "out"
    ws.build(out)

    text_mod, audio_mod = read_json(out / "tools/kb_tool/kb_tool.json")[
        "dataStoreTool"
    ]["modalityConfigs"]
    assert text_mod["rewriterConfig"] == {
        "disabled": True,
        "modelSettings": {"model": "gemini-2.0-flash"},
    }
    assert text_mod["summarizationConfig"] == {"disabled": True}
    assert (
        audio_mod["rewriterConfig"]["modelSettings"]["model"]
        == _DATA_STORE_MODEL
    )
    assert (
        audio_mod["summarizationConfig"]["modelSettings"]["model"]
        == _DATA_STORE_MODEL
    )

    lint_ctx = LintContext(
        project_root=out, app_dir=out, evals_dir=out, app_root=out
    )
    assert PinnedGaModels().check(out / "app.json", "", lint_ctx) == []


def test_model_pins_preserve_utf8_json_verbatim(tmp_path: Path) -> None:
    ws = make_build_workspace(tmp_path)
    greeting = "Grüezi — café 日本語"
    ws.w(
        "agents/default_agent/default_agent.json",
        {"displayName": "default_agent", "description": greeting},
    )
    _write_pinned_env(ws, locked=None)

    out = tmp_path / "out"
    ws.build(out)

    raw_text = (out / "agents/default_agent/default_agent.json").read_text(
        "utf-8"
    )
    assert greeting in raw_text
    assert "\\u" not in raw_text


def test_apply_model_pins_rejects_duplicate_json_keys(tmp_path: Path) -> None:
    app_json = tmp_path / "app.json"
    app_json.write_text(
        '{"displayName": "a", "displayName": "b"}\n', encoding="utf-8"
    )
    with pytest.raises(BuildError, match="Duplicate JSON key"):
        apply_model_pins(tmp_path, ModelPins(agent=_AGENT_MODEL))


def test_build_without_pins_or_lock_omits_manifest_fields(
    tmp_path: Path,
) -> None:
    ws = make_build_workspace(tmp_path)
    out = tmp_path / "out"
    ws.build(out)
    raw = json.loads((out / BUILD_MANIFEST_FILENAME).read_text("utf-8"))
    assert "model_pins" not in raw
    assert "lock_policy" not in raw
    assert "modelSettings" not in read_json(out / "app.json")


def test_build_rejects_non_mapping_model_settings_in_core(
    tmp_path: Path,
) -> None:
    ws = make_build_workspace(tmp_path)
    ws.w(
        "agents/default_agent/default_agent.json",
        {"displayName": "default_agent", "modelSettings": "garbage"},
    )
    _write_pinned_env(ws, locked=None)
    with pytest.raises(BuildError, match=r"default_agent\.json.*modelSettings"):
        ws.build(tmp_path / "out")


def test_build_does_not_leave_stale_snake_case_model_with_camel_overlay(
    tmp_path: Path,
) -> None:
    ws = make_build_workspace(tmp_path)
    ws.w(
        "app.json",
        {
            "displayName": "DualCase",
            "rootAgent": "default_agent",
            "model_settings": {"model": "gemini-2.0-flash", "temperature": 0.9},
        },
    )
    ws.m(
        "envs/prod.yaml",
        {
            "environment": "prod",
            "templates": {"api": API_TEMPLATE},
            "models": {"agent": _AGENT_MODEL},
            "app": {"modelSettings": {"temperature": 0.2}},
        },
    )
    out = tmp_path / "out"
    ws.build(out)
    app_cfg = read_json(out / "app.json")
    assert app_cfg["model_settings"] == {
        "model": _AGENT_MODEL,
        "temperature": 0.9,
    }
    assert app_cfg["modelSettings"] == {
        "temperature": 0.2,
        "model": _AGENT_MODEL,
    }
