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

"""Shared fixture helpers for build, manifest, CLI, and packaging tests."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import yaml

from cxas_scrapi.build.builder import BuildReport, build_app

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

API_TEMPLATE = "https://api.example.com/{profile_slug}/{env}/{service}"


def write_file(path: Path, body: str | bytes | dict[str, Any]) -> Path:
    """Write text, bytes, JSON, or YAML to ``path``, creating parents."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(body, bytes):
        path.write_bytes(body)
        return path
    if isinstance(body, dict):
        text = (
            json.dumps(body)
            if path.suffix == ".json"
            else yaml.safe_dump(body, sort_keys=False, allow_unicode=True)
        )
    else:
        text = body
    path.write_text(text, encoding="utf-8")
    return path


def read_json(path: Path) -> Any:
    """Parse a UTF-8 JSON file."""
    return json.loads(path.read_text("utf-8"))


def read_yaml(path: Path) -> Any:
    """Parse a UTF-8 YAML file with ``yaml.safe_load``."""
    return yaml.safe_load(path.read_text("utf-8"))


@dataclass
class BuildWorkspace:
    """Isolated ``core/`` + ``manifests/`` workspace for build tests."""

    tmp: Path
    core: Path
    manifests: Path

    def w(self, rel: str, body: str | bytes | dict[str, Any]) -> Path:
        return write_file(self.core / rel, body)

    def m(self, rel: str, body: str | bytes | dict[str, Any]) -> Path:
        return write_file(self.manifests / rel, body)

    def edit_m(self, rel: str, fn: Callable[[dict[str, Any]], Any]) -> None:
        p = self.manifests / rel
        data = read_yaml(p)
        fn(data)
        write_file(p, data)

    def env_prod(
        self,
        *,
        app: dict[str, Any] | str | None = None,
        overrides: dict[str, Any] | None = None,
        templates: dict[str, str] | None = None,
        raw: str | None = None,
    ) -> Path:
        if raw is not None:
            return self.m("envs/prod.yaml", raw)
        if isinstance(app, str):
            return self.m(
                "envs/prod.yaml",
                f"environment: prod\ntemplates:\n  api: {API_TEMPLATE}\napp:\n{app}",
            )
        data: dict[str, Any] = {
            "environment": "prod",
            "templates": {"api": API_TEMPLATE}
            if templates is None
            else templates,
        }
        if overrides is not None:
            data["overrides"] = overrides
        if app is not None:
            data["app"] = app
        return self.m("envs/prod.yaml", data)

    def build(
        self,
        out: str | Path = "out",
        *,
        profile: str = "profile_1",
        ch: str = "DIGITAL_APP",
        env: str = "prod",
        zip_: bool = False,
        core: Path | None = None,
        manifests: Path | None = None,
    ) -> BuildReport:
        out_p = self.tmp / out if isinstance(out, str) else out
        return build_app(
            self.core if core is None else core,
            self.manifests if manifests is None else manifests,
            profile,
            ch,
            env,
            out_p,
            package_zip=zip_,
        )


def make_build_workspace(tmp_path: Path) -> BuildWorkspace:
    """Create a realistic two-profile ``core/`` + ``manifests/`` workspace."""
    ws = BuildWorkspace(tmp_path, tmp_path / "core", tmp_path / "manifests")
    core_files: dict[str, str | dict[str, Any]] = {
        "app.json": {
            "displayName": "Sample App",
            "rootAgent": "default_agent",
            "variableDeclarations": [
                {"name": "var1", "schema": {"type": "STRING"}}
            ],
        },
        "environment.json": {
            "some_key": "val1",
            "nested": {"keep": 1, "replace": 0},
        },
        "global_instruction.txt": (
            "Instruction for @@profile.display_name@@ (@@build.channel@@/"
            "@@build.environment@@). URL: @@env.api:auth@@ "
            "Support: @@profile.urls.support@@ Routing: @@routing.core_api@@\n"
        ),
        "agents/default_agent/instruction.txt": (
            "Call {@TOOL: secret_tool_disabled}.\n"
        ),
        "agents/default_agent/default_agent.json": {
            "displayName": "default_agent",
            "childAgents": [
                "pruned_agent_display",
                {"displayName": "pruned_agent_display"},
            ],
            "tools": ["secret_tool_disabled", "active_tool"],
        },
        "agents/pruned_agent_dir/pruned_agent_dir.json": {
            "displayName": "pruned_agent_display"
        },
        "agents/custom_entry/custom_entry.json": {
            "displayName": "custom_entry"
        },
        "tools/secret_tool_dir/secret_tool_dir.json": {
            "displayName": "secret_tool_disabled"
        },
        "tools/active_tool/active_tool.json": {"displayName": "active_tool"},
        "tools/active_tool/python_function/python_code.py": (
            'def active_tool() -> str:\n    return "Welcome to @@profile.display_name@@"\n'
        ),
        "guardrails/profile_guardrail/profile_guardrail.json": {
            "llmPolicy": {
                "prompt": (
                    "Guardrail for @@profile.display_name@@ "
                    "(@@profile.lexicon.account@@)."
                )
            }
        },
    }
    for rel, body in core_files.items():
        ws.w(rel, body)
    manifest_files = {
        "profiles/profile_1/identity.yaml": (
            "profile_id: profile_1\ndisplay_name: Profile One\n"
            "assistant_title: Profile One Assistant\nlegal_entity: Profile One Corp\n"
            "tone_guidelines: Helpful and concise.\nlexicon:\n  account: Checking Account\n"
            "urls:\n  support: https://support.profile1.example.com\ntts_voices:\n"
            "  en:\n    voice: en-US-Standard-A\n    speaking_rate: 1.0\n"
            "  es:\n    voice: es-ES-Standard-A\n    speaking_rate: 1.1\n"
        ),
        "profiles/profile_1/channel_policy.yaml": (
            "profile_id: profile_1\nsupported_countries: ['US']\n"
            "api_routing:\n  core_api: https://core.profile1.example.com\nchannels:\n"
            "  VOICE_TELEPHONY:\n    entry_agent: custom_entry\n"
            "    disabled_agents: [pruned_agent_display]\n"
            "    disabled_tools: [secret_tool_disabled]\n    supported_modalities: ['AUDIO']\n"
            "  DIGITAL_APP:\n    supported_modalities: ['TEXT']\n    deeplink_widgets: true\n"
        ),
        "profiles/profile_2/identity.yaml": (
            "profile_id: profile_2\ndisplay_name: Profile Two\n"
            "lexicon:\n  account: Savings Account\nurls:\n  support: https://support.profile2.example.com\n"
        ),
        "profiles/profile_2/channel_policy.yaml": (
            "profile_id: profile_2\napi_routing:\n  core_api: https://core.profile2.example.com\n"
            "channels:\n  DIGITAL_APP:\n    supported_modalities: ['TEXT']\n"
        ),
        "locales/content_blocks.yaml": (
            "blocks:\n  profile_1:\n    US:\n      en:\n        disclosure: Regulated disclosure.\n"
        ),
    }
    for rel, body in manifest_files.items():
        ws.m(rel, body)
    ws.env_prod(
        overrides={"overridden_key": "prod_val", "nested": {"replace": 2}}
    )
    return ws


def write_minimal_profile(root: Path, profile_id: str = "profile_1") -> Path:
    """Write minimal ``identity.yaml`` and ``channel_policy.yaml`` for a profile."""
    profile_dir = root / "profiles" / profile_id
    write_file(
        profile_dir / "identity.yaml",
        f"profile_id: {profile_id}\n"
        "display_name: Profile One\n"
        "tts_voices:\n"
        "  en:\n"
        "    voice: en-US-Standard-A\n"
        "    speaking_rate: 1.0\n"
        "  fr:\n"
        "    voice: fr-FR-Standard-A\n",
    )
    write_file(
        profile_dir / "channel_policy.yaml",
        f"profile_id: {profile_id}\n"
        "supported_countries: ['US', 'CA']\n"
        "channels:\n"
        "  WEB:\n"
        "    supported_modalities: ['TEXT']\n"
        "  API:\n"
        "    supported_modalities: ['TEXT']\n",
    )
    return profile_dir


def make_app_dir(
    tmp_path: Path,
    name: str = "app",
    *,
    app_cfg: dict[str, Any] | str = "{}",
    cfg_name: str = "app.json",
    files: dict[str, str | bytes] | None = None,
    env: dict[str, Any] | None = None,
) -> tuple[Path, Path | None]:
    """Create a standalone CES app directory and optional ``env`` JSON file."""
    app_dir = tmp_path / name
    write_file(app_dir / cfg_name, app_cfg)
    for rel, content in (files or {}).items():
        write_file(app_dir / rel, content)
    env_file = (
        write_file(tmp_path / f"{name}_env.json", env)
        if env is not None
        else None
    )
    return app_dir, env_file
