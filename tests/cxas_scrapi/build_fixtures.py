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

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from cxas_scrapi.build.builder import BuildReport, build_app
from tests.cxas_scrapi.app_fixtures import (
    make_app_dir,
    read_json,
    read_yaml,
    write_file,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

__all__ = [
    "API_TEMPLATE",
    "BuildWorkspace",
    "make_app_dir",
    "make_build_workspace",
    "read_json",
    "read_yaml",
    "write_file",
    "write_minimal_profile",
]

API_TEMPLATE = "https://api.example.com/{profile_slug}/{env}/{service}"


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
        env_vars: dict[str, Any] | None = None,
        templates: dict[str, str] | None = None,
        models: dict[str, Any] | None = None,
        namespace: str | None = None,
        distributions: dict[str, Any] | None = None,
        raw: str | None = None,
    ) -> Path:
        cfg_path = self.tmp / "envs" / "prod" / "config.yaml"
        if raw is not None:
            return write_file(cfg_path, raw)
        if isinstance(app, str):
            indented = "\n".join(
                f"  {line}" if line else "" for line in app.splitlines()
            )
            return write_file(
                cfg_path,
                f"env_vars:\n  api: {API_TEMPLATE}\n"
                f"overrides:\n  app.json:\n{indented}\n",
            )
        merged_env_vars: dict[str, Any] = dict(
            {"api": API_TEMPLATE} if templates is None else templates
        )
        if env_vars is not None:
            merged_env_vars.update(env_vars)
        data: dict[str, Any] = {}
        if namespace is not None:
            data["namespace"] = namespace
        if merged_env_vars:
            data["env_vars"] = merged_env_vars
        if models is not None:
            data["models"] = models
        if app is not None:
            data["overrides"] = {"app.json": app}
        if distributions is not None:
            data["distributions"] = distributions
        return write_file(cfg_path, data)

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
    (tmp_path / ".git").mkdir(exist_ok=True)
    ws = BuildWorkspace(tmp_path, tmp_path / "core", tmp_path / "manifests")
    for rel, body in {
        "app.json": '{"displayName":"Sample App","rootAgent":"default_agent","variableDeclarations":[{"name":"var1","schema":{"type":"STRING"}}]}',
        "environment.json": '{"some_key":"val1","nested":{"keep":1,"replace":0}}',
        "global_instruction.txt": "Instruction for @@profile.display_name@@ (@@build.channel@@/@@build.environment@@). URL: @@env.api:auth@@ Support: @@profile.urls.support@@ Routing: @@routing.core_api@@\n",
        "agents/default_agent/instruction.txt": "Call {@TOOL: secret_tool_disabled}.\n",
        "agents/default_agent/default_agent.json": '{"displayName":"default_agent","childAgents":["pruned_agent_display",{"displayName":"pruned_agent_display"}],"tools":["secret_tool_disabled","active_tool"]}',
        "agents/pruned_agent_dir/pruned_agent_dir.json": '{"displayName":"pruned_agent_display"}',
        "agents/custom_entry/custom_entry.json": '{"displayName":"custom_entry"}',
        "tools/secret_tool_dir/secret_tool_dir.json": '{"displayName":"secret_tool_disabled"}',
        "tools/active_tool/active_tool.json": '{"displayName":"active_tool"}',
        "tools/active_tool/python_function/python_code.py": 'def active_tool() -> str:\n    return "Welcome to @@profile.display_name@@"\n',
        "guardrails/profile_guardrail/profile_guardrail.json": '{"llmPolicy":{"prompt":"Guardrail for @@profile.display_name@@ (@@profile.lexicon.account@@)."}}',
    }.items():
        ws.w(rel, body)
    for rel, body in {
        "profiles/profile_1/identity.yaml": "profile_id: profile_1\ndisplay_name: Profile One\nprofile_variables:\n  assistant_title: Profile One Assistant\n  legal_entity: Profile One Corp\n  tone_guidelines: Helpful and concise.\n  lexicon:\n    account: Checking Account\n  urls:\n    support: https://support.profile1.example.com\nsettings:\n  tts_voices:\n    en:\n      voice: en-US-Standard-A\n      speaking_rate: 1.0\n    es:\n      voice: es-ES-Standard-A\n      speaking_rate: 1.1\n",
        "profiles/profile_1/channel_policy.yaml": "profile_id: profile_1\nsupported_countries: ['US']\napi_routing:\n  core_api: https://core.profile1.example.com\nchannels:\n  VOICE_TELEPHONY:\n    entry_agent: custom_entry\n    supported_modalities: ['AUDIO']\n  DIGITAL_APP:\n    supported_modalities: ['TEXT']\n    deeplink_widgets: true\n",
        "profiles/profile_2/identity.yaml": "profile_id: profile_2\ndisplay_name: Profile Two\nprofile_variables:\n  lexicon:\n    account: Savings Account\n  urls:\n    support: https://support.profile2.example.com\n",
        "profiles/profile_2/channel_policy.yaml": "profile_id: profile_2\napi_routing:\n  core_api: https://core.profile2.example.com\nchannels:\n  DIGITAL_APP:\n    supported_modalities: ['TEXT']\n",
        "locales/content_blocks.yaml": "blocks:\n  profile_1:\n    US:\n      en:\n        disclosure: Regulated disclosure.\n",
    }.items():
        ws.m(rel, body)
    ws.env_prod(
        env_vars={"overridden_key": "prod_val", "nested": {"replace": 2}}
    )
    return ws


def write_minimal_profile(root: Path, profile_id: str = "profile_1") -> Path:
    """Write minimal ``identity.yaml`` and ``channel_policy.yaml`` for a profile."""
    profile_dir = root / "profiles" / profile_id
    id_y = f"profile_id: {profile_id}\ndisplay_name: Profile One\nsettings:\n  tts_voices:\n    en:\n      voice: en-US-Standard-A\n      speaking_rate: 1.0\n    fr:\n      voice: fr-FR-Standard-A\n"
    pol_y = f"profile_id: {profile_id}\nsupported_countries: ['US', 'CA']\nchannels:\n  WEB:\n    supported_modalities: ['TEXT']\n  API:\n    supported_modalities: ['TEXT']\n"
    write_file(profile_dir / "identity.yaml", id_y)
    write_file(profile_dir / "channel_policy.yaml", pol_y)
    return profile_dir
