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


"""Tests for the App Lifecycle CLI Commands."""

import argparse
import io
import json
import os
import sys
import time
import typing
import zipfile
from pathlib import Path
from unittest import mock

import pytest

from cxas_scrapi.cli import app as cli_app
from cxas_scrapi.core.contracts import BUILD_MARKER_FILE
from cxas_scrapi.utils.feature_flags import ENV_EXPERIMENTAL_PROFILES
from tests.cxas_scrapi.cli.cli_helpers import (
    make_raw_core_dir,
    write_dist_env,
)


@pytest.fixture
def mock_apps_client() -> typing.Any:
    with mock.patch(
        "cxas_scrapi.cli.app.Apps", autospec=True
    ) as mock_apps_class:
        mock_instance = mock_apps_class.return_value
        yield mock_instance


@pytest.fixture
def mock_common_get_project_id() -> typing.Any:
    with mock.patch(
        "cxas_scrapi.cli.app.Common._get_project_id",
        autospec=True,
        return_value="dummy-project",
    ) as m:
        yield m


@pytest.fixture
def mock_common_get_location() -> typing.Any:
    with mock.patch(
        "cxas_scrapi.cli.app.Common._get_location",
        autospec=True,
        return_value="dummy-location",
    ) as m:
        yield m


def test_app_create(
    mock_apps_client: typing.Any,
    mock_common_get_project_id: typing.Any,
    mock_common_get_location: typing.Any,
) -> None:
    args = argparse.Namespace(
        name="Test App",
        description="A test app",
        app_id=None,
        project_id="test-project",
        location="us",
    )

    mock_app_response = mock.MagicMock()
    mock_app_response.name = "projects/test-project/locations/us/apps/123"
    mock_apps_client.create_app.return_value = mock_app_response

    cli_app.app_create(args)

    mock_apps_client.create_app.assert_called_once_with(
        app_id=None, display_name="Test App", description="A test app"
    )


def test_app_create_with_app_id(
    mock_apps_client: typing.Any,
    mock_common_get_project_id: typing.Any,
    mock_common_get_location: typing.Any,
) -> None:
    args = argparse.Namespace(
        name="Test App",
        description="A test app",
        app_id="my-custom-id",
        project_id="test-project",
        location="us",
    )

    mock_app_response = mock.MagicMock()
    mock_app_response.name = (
        "projects/test-project/locations/us/apps/my-custom-id"
    )
    mock_apps_client.create_app.return_value = mock_app_response

    cli_app.app_create(args)

    mock_apps_client.create_app.assert_called_once_with(
        app_id="my-custom-id", display_name="Test App", description="A test app"
    )


def test_apps_list(mock_apps_client: typing.Any, capsys: typing.Any) -> None:
    args = argparse.Namespace(project_id="test-project", location="us")

    app1 = mock.MagicMock()
    app1.name = "projects/test-project/locations/us/apps/1"
    app1.display_name = "App 1"
    app2 = mock.MagicMock()
    app2.name = "projects/test-project/locations/us/apps/2"
    app2.display_name = "App 2"

    mock_apps_client.list_apps.return_value = [app1, app2]

    # We mock pandas import failure to test the fallback printing.
    # It's cleaner to just let it run.
    cli_app.apps_list(args)

    mock_apps_client.list_apps.assert_called_once()

    captured = capsys.readouterr()
    assert "App 1" in captured.out
    assert "App 2" in captured.out


def test_apps_get(
    mock_apps_client: typing.Any,
    mock_common_get_project_id: typing.Any,
    mock_common_get_location: typing.Any,
    capsys: typing.Any,
) -> None:
    args = argparse.Namespace(
        app="projects/test-project/locations/us/apps/123",
        project_id="test-project",
        location="us",
    )

    mock_app = mock.MagicMock()
    mock_app.name = "projects/test-project/locations/us/apps/123"
    mock_app.display_name = "My App"
    mock_app.description = "Test Desc"

    mock_apps_client.get_app.return_value = mock_app

    cli_app.apps_get(args)

    mock_apps_client.get_app.assert_called_once_with(
        app_name="projects/test-project/locations/us/apps/123"
    )
    captured = capsys.readouterr()
    assert "My App" in captured.out
    assert "Test Desc" in captured.out


def test_app_pull(
    mock_apps_client: typing.Any,
    mock_common_get_project_id: typing.Any,
    mock_common_get_location: typing.Any,
    tmp_path: typing.Any,
) -> None:
    args = argparse.Namespace(
        app="Test App",
        target_dir=str(tmp_path / "pulled_app"),
        project_id="test-project",
        location="us",
    )

    # Mock resolving display name to resource name
    mock_app = mock.MagicMock()
    mock_app.name = "projects/test-project/locations/us/apps/123"
    mock_apps_client.get_app_by_display_name.return_value = mock_app

    # Create a dummy zip file in memory representing the LRO response
    dummy_zip_io = io.BytesIO()
    with zipfile.ZipFile(dummy_zip_io, "w") as zf:
        zf.writestr("app.yaml", "name: Test App")
    dummy_zip_bytes = dummy_zip_io.getvalue()

    mock_lro = mock.MagicMock()
    mock_response = mock.MagicMock()
    mock_response.app_content = dummy_zip_bytes
    mock_lro.result.return_value = mock_response
    mock_apps_client.export_app.return_value = mock_lro

    cli_app.app_pull(args)

    mock_apps_client.export_app.assert_called_once_with(
        app_name="projects/test-project/locations/us/apps/123",
        app_version=None,
    )
    assert os.path.exists(os.path.join(args.target_dir, "app.yaml"))


@mock.patch("cxas_scrapi.cli.app.Versions")
def test_app_pull_with_version_id(
    mock_versions_cls: typing.Any,
    mock_apps_client: typing.Any,
    mock_common_get_project_id: typing.Any,
    mock_common_get_location: typing.Any,
    tmp_path: typing.Any,
) -> None:
    args = argparse.Namespace(
        app="Test App",
        target_dir=str(tmp_path / "pulled_app"),
        project_id="test-project",
        location="us",
        version_id="0.0.3",
    )

    mock_app = mock.MagicMock()
    mock_app.name = "projects/test-project/locations/us/apps/123"
    mock_apps_client.get_app_by_display_name.return_value = mock_app

    mock_v_inst = mock_versions_cls.return_value
    mock_v_inst.resolve_version_name.return_value = (
        "projects/test-project/locations/us/apps/123/versions/0.0.3"
    )

    dummy_zip_io = io.BytesIO()
    with zipfile.ZipFile(dummy_zip_io, "w") as zf:
        zf.writestr("app.yaml", "name: Test App")
    dummy_zip_bytes = dummy_zip_io.getvalue()

    mock_lro = mock.MagicMock()
    mock_response = mock.MagicMock()
    mock_response.app_content = dummy_zip_bytes
    mock_lro.result.return_value = mock_response
    mock_apps_client.export_app.return_value = mock_lro

    cli_app.app_pull(args)

    mock_v_inst.resolve_version_name.assert_called_once_with("0.0.3")
    mock_apps_client.export_app.assert_called_once_with(
        app_name="projects/test-project/locations/us/apps/123",
        app_version="projects/test-project/locations/us/apps/123/versions/0.0.3",
    )
    assert os.path.exists(os.path.join(args.target_dir, "app.yaml"))


@mock.patch("cxas_scrapi.cli.app.Versions")
def test_app_pull_with_invalid_version_id_exits(
    mock_versions_cls: typing.Any,
    mock_apps_client: typing.Any,
    mock_common_get_project_id: typing.Any,
    mock_common_get_location: typing.Any,
    tmp_path: typing.Any,
) -> None:
    args = argparse.Namespace(
        app="Test App",
        target_dir=str(tmp_path / "pulled_app"),
        project_id="test-project",
        location="us",
        version_id="nonexistent",
    )

    mock_app = mock.MagicMock()
    mock_app.name = "projects/test-project/locations/us/apps/123"
    mock_apps_client.get_app_by_display_name.return_value = mock_app

    mock_v_inst = mock_versions_cls.return_value
    mock_v_inst.resolve_version_name.side_effect = ValueError(
        "Version not found"
    )

    with pytest.raises(SystemExit) as excinfo:
        cli_app.app_pull(args)
    assert excinfo.value.code == 1


def test_app_pull_with_app_dir_name(
    mock_apps_client: typing.Any,
    mock_common_get_project_id: typing.Any,
    mock_common_get_location: typing.Any,
    tmp_path: typing.Any,
) -> None:
    args = argparse.Namespace(
        app="Test App",
        target_dir=str(tmp_path / "cxas_app"),
        app_dir_name="my_custom_folder",
        project_id="test-project",
        location="us",
        overwrite=False,
    )

    mock_app = mock.MagicMock()
    mock_app.name = "projects/test-project/locations/us/apps/123"
    mock_apps_client.get_app_by_display_name.return_value = mock_app

    dummy_zip_io = io.BytesIO()
    with zipfile.ZipFile(dummy_zip_io, "w") as zf:
        zf.writestr("123/", "")
        zf.writestr("123/app.yaml", "name: Test App")
        zf.writestr("123/agents/agent1.json", "{}")
    dummy_zip_bytes = dummy_zip_io.getvalue()

    mock_lro = mock.MagicMock()
    mock_response = mock.MagicMock()
    mock_response.app_content = dummy_zip_bytes
    mock_lro.result.return_value = mock_response
    mock_apps_client.export_app.return_value = mock_lro

    cli_app.app_pull(args)

    mock_apps_client.export_app.assert_called_once_with(
        app_name="projects/test-project/locations/us/apps/123",
        app_version=None,
    )
    assert os.path.exists(
        os.path.join(args.target_dir, "my_custom_folder", "app.yaml")
    )
    assert os.path.exists(
        os.path.join(
            args.target_dir, "my_custom_folder", "agents", "agent1.json"
        )
    )
    assert not os.path.exists(os.path.join(args.target_dir, "123"))


def test_app_pull_multiple_apps_into_same_custom_dir_overwrite(
    mock_apps_client: typing.Any,
    mock_common_get_project_id: typing.Any,
    mock_common_get_location: typing.Any,
    tmp_path: typing.Any,
) -> None:
    target_dir = str(tmp_path / "cxas_app")

    def _make_zip(prefix: str, agent_files: list[str]) -> bytes:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr(f"{prefix}/app.json", '{"displayName": "Shared"}')
            for agent_file in agent_files:
                zf.writestr(f"{prefix}/agents/{agent_file}", "{}")
        return buf.getvalue()

    # Pull dev-1 into cxas_app/shared_agent
    mock_app_1 = mock.MagicMock()
    mock_app_1.name = "projects/test-project/locations/us/apps/dev-1"
    mock_lro_1 = mock.MagicMock()
    mock_lro_1.result.return_value = mock.MagicMock(
        app_content=_make_zip("dev-1", ["agent1.json", "stale_agent.json"])
    )

    mock_apps_client.get_app_by_display_name.return_value = mock_app_1
    mock_apps_client.export_app.return_value = mock_lro_1

    cli_app.app_pull(
        argparse.Namespace(
            app="dev-1",
            target_dir=target_dir,
            app_dir_name="shared_agent",
            project_id="test-project",
            location="us",
            overwrite=True,
        )
    )

    # Pull dev-2 into the same cxas_app/shared_agent with overwrite=True
    mock_app_2 = mock.MagicMock()
    mock_app_2.name = "projects/test-project/locations/us/apps/dev-2"
    mock_lro_2 = mock.MagicMock()
    mock_lro_2.result.return_value = mock.MagicMock(
        app_content=_make_zip("dev-2", ["agent1.json", "agent2.json"])
    )

    mock_apps_client.get_app_by_display_name.return_value = mock_app_2
    mock_apps_client.export_app.return_value = mock_lro_2

    cli_app.app_pull(
        argparse.Namespace(
            app="dev-2",
            target_dir=target_dir,
            app_dir_name="shared_agent",
            project_id="test-project",
            location="us",
            overwrite=True,
        )
    )

    shared_dir = os.path.join(target_dir, "shared_agent")
    assert os.path.exists(os.path.join(shared_dir, "app.json"))
    assert os.path.exists(os.path.join(shared_dir, "agents", "agent1.json"))
    assert os.path.exists(os.path.join(shared_dir, "agents", "agent2.json"))
    assert not os.path.exists(
        os.path.join(shared_dir, "agents", "stale_agent.json")
    )
    assert not os.path.exists(os.path.join(target_dir, "dev-1"))
    assert not os.path.exists(os.path.join(target_dir, "dev-2"))


def test_app_pull_with_nested_app_dir_name(
    mock_apps_client: typing.Any,
    mock_common_get_project_id: typing.Any,
    mock_common_get_location: typing.Any,
    tmp_path: typing.Any,
) -> None:
    args = argparse.Namespace(
        app="Test App",
        target_dir=str(tmp_path),
        app_dir_name="cxas_app/shared_agent",
        project_id="test-project",
        location="us",
        overwrite=True,
    )

    mock_app = mock.MagicMock()
    mock_app.name = "projects/test-project/locations/us/apps/123"
    mock_apps_client.get_app_by_display_name.return_value = mock_app

    dummy_zip_io = io.BytesIO()
    with zipfile.ZipFile(dummy_zip_io, "w") as zf:
        zf.writestr("123/app.yaml", "name: Test App")
    mock_lro = mock.MagicMock()
    mock_lro.result.return_value = mock.MagicMock(
        app_content=dummy_zip_io.getvalue()
    )
    mock_apps_client.export_app.return_value = mock_lro

    cli_app.app_pull(args)

    assert os.path.exists(
        os.path.join(str(tmp_path), "cxas_app", "shared_agent", "app.yaml")
    )
    assert not os.path.exists(os.path.join(str(tmp_path), "123"))


@pytest.mark.parametrize("bad_name", ["../outside", "/abs/path", "   "])
def test_app_pull_with_invalid_app_dir_name_exits(
    bad_name: str,
    mock_apps_client: typing.Any,
    mock_common_get_project_id: typing.Any,
    mock_common_get_location: typing.Any,
    tmp_path: typing.Any,
) -> None:
    args = argparse.Namespace(
        app="Test App",
        target_dir=str(tmp_path / "pulled_app"),
        app_dir_name=bad_name,
        project_id="test-project",
        location="us",
    )

    mock_app = mock.MagicMock()
    mock_app.name = "projects/test-project/locations/us/apps/123"
    mock_apps_client.get_app_by_display_name.return_value = mock_app

    with pytest.raises(SystemExit) as excinfo:
        cli_app.app_pull(args)
    assert excinfo.value.code == 1
    mock_apps_client.export_app.assert_not_called()


def test_app_pull_overwrite_removes_deleted_last_toolset_and_stale_root_files(
    mock_apps_client: typing.Any,
    mock_common_get_project_id: typing.Any,
    mock_common_get_location: typing.Any,
    tmp_path: typing.Any,
) -> None:
    """Deleting the last toolset/tool or a root file removes it locally."""
    target_dir = str(tmp_path / "my-agent")

    mock_app = mock.MagicMock()
    mock_app.name = "projects/test-project/locations/eu/apps/123"
    mock_apps_client.get_app_by_display_name.return_value = mock_app

    # Initial export contains weather_api toolset, helper tool, guardrail,
    # evaluation, environment.json, and global_instruction.txt.
    buf1 = io.BytesIO()
    with zipfile.ZipFile(buf1, "w") as zf:
        zf.writestr("Scrapi_Test/app.json", '{"displayName": "Scrapi Test"}')
        zf.writestr("Scrapi_Test/global_instruction.txt", "Be helpful.")
        zf.writestr(
            "Scrapi_Test/environment.json",
            '{"toolsets": {"weather_api": {"openApiToolset": {"url": "https://example.com"}}}}',
        )
        zf.writestr(
            "Scrapi_Test/agents/Root_agent/Root_agent.json",
            '{"toolsets": [{"toolset": "weather_api"}]}',
        )
        zf.writestr(
            "Scrapi_Test/toolsets/weather_api/weather_api.json",
            '{"displayName": "weather_api"}',
        )
        zf.writestr(
            "Scrapi_Test/toolsets/weather_api/open_api_toolset/open_api_schema.yaml",
            "openapi: 3.0.0\n",
        )
        zf.writestr(
            "Scrapi_Test/tools/helper/helper.json",
            '{"displayName": "helper"}',
        )
        zf.writestr(
            "Scrapi_Test/guardrails/blocklist/blocklist.json",
            '{"displayName": "blocklist"}',
        )
        zf.writestr(
            "Scrapi_Test/evaluations/smoke_eval/smoke_eval.json",
            '{"displayName": "smoke_eval"}',
        )

    lro1 = mock.MagicMock()
    lro1.result.return_value = mock.MagicMock(app_content=buf1.getvalue())
    mock_apps_client.export_app.return_value = lro1

    cli_app.app_pull(
        argparse.Namespace(
            app="Scrapi Test",
            target_dir=target_dir,
            project_id="test-project",
            location="eu",
            overwrite=False,
        )
    )

    app_dir = tmp_path / "my-agent" / "Scrapi_Test"
    # Place non-CES user files inside app_dir to ensure --overwrite preserves them
    (app_dir / "README.md").write_text("# Local notes")
    (app_dir / "environment.prod.json").write_text("{}")
    (app_dir / "evals" / "goldens").mkdir(parents=True)
    (app_dir / "evals" / "goldens" / "smoke.yaml").write_text("tests: []")
    (app_dir / ".github" / "workflows").mkdir(parents=True)
    (app_dir / ".github" / "workflows" / "ci.yml").write_text("name: CI")

    # Second export after removing weather_api, helper, blocklist, smoke_eval,
    # environment.json, and global_instruction.txt in Cloud (omitted completely
    # from archive).
    buf2 = io.BytesIO()
    with zipfile.ZipFile(buf2, "w") as zf:
        zf.writestr("Scrapi_Test/app.json", '{"displayName": "Scrapi Test"}')
        zf.writestr(
            "Scrapi_Test/agents/Root_agent/Root_agent.json",
            '{"tools": ["end_session"]}',
        )

    lro2 = mock.MagicMock()
    lro2.result.return_value = mock.MagicMock(app_content=buf2.getvalue())
    mock_apps_client.export_app.return_value = lro2

    cli_app.app_pull(
        argparse.Namespace(
            app="Scrapi Test",
            target_dir=target_dir,
            project_id="test-project",
            location="eu",
            overwrite=True,
        )
    )

    assert (app_dir / "app.json").exists()
    assert (app_dir / "agents" / "Root_agent" / "Root_agent.json").exists()
    assert not (app_dir / "toolsets").exists()
    assert not (app_dir / "tools").exists()
    assert not (app_dir / "guardrails").exists()
    assert not (app_dir / "evaluations").exists()
    assert not (app_dir / "environment.json").exists()
    assert not (app_dir / "global_instruction.txt").exists()

    # User-owned files and directories remain untouched
    assert (app_dir / "README.md").exists()
    assert (app_dir / "environment.prod.json").exists()
    assert (app_dir / "evals" / "goldens" / "smoke.yaml").exists()
    assert (app_dir / ".github" / "workflows" / "ci.yml").exists()


def test_app_pull_overwrite_rebuilds_clean_env_json_when_toolset_deleted(
    mock_apps_client: typing.Any,
    mock_common_get_project_id: typing.Any,
    mock_common_get_location: typing.Any,
    tmp_path: typing.Any,
) -> None:
    import json  # noqa: PLC0415

    app_dir = tmp_path / "My_App"
    (app_dir / "toolsets" / "weather_api").mkdir(parents=True)
    (app_dir / "toolsets" / "weather_api" / "weather_api.json").write_text("{}")
    (app_dir / "app.json").write_text(
        json.dumps(
            {
                "displayName": "My App",
                "variableDeclarations": [
                    {
                        "name": "enable_auth",
                        "schema": {"type": "BOOLEAN", "default": "$env_var"},
                    }
                ],
            }
        )
    )
    (app_dir / "environment.json").write_text(
        json.dumps(
            {
                "app": {
                    "variableDeclarations": [
                        {
                            "name": "enable_auth",
                            "schema": {"type": "BOOLEAN", "default": True},
                        }
                    ]
                },
                "toolsets": {
                    "weather_api": {"openApiToolset": {"url": "https://old"}}
                },
            }
        )
    )

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "My_App/app.json",
            json.dumps(
                {
                    "displayName": "My App",
                    "variableDeclarations": [
                        {
                            "name": "enable_auth",
                            "schema": {"type": "BOOLEAN", "default": False},
                        }
                    ],
                }
            ),
        )

    mock_app = mock.MagicMock()
    mock_app.name = "projects/test-project/locations/us/apps/123"
    mock_apps_client.get_app_by_display_name.return_value = mock_app
    lro = mock.MagicMock()
    lro.result.return_value = mock.MagicMock(app_content=buf.getvalue())
    mock_apps_client.export_app.return_value = lro

    cli_app.app_pull(
        argparse.Namespace(
            app="My App",
            target_dir=str(tmp_path),
            project_id="test-project",
            location="us",
            overwrite=True,
        )
    )

    assert not (app_dir / "toolsets").exists()
    pulled_env = json.loads((app_dir / "environment.json").read_text())
    assert "toolsets" not in pulled_env
    assert pulled_env["app"]["variableDeclarations"] == [
        {"name": "enable_auth", "schema": {"type": "BOOLEAN", "default": False}}
    ]


def test_app_pull_overwrite_handles_windows_backslash_relpaths(
    mock_apps_client: typing.Any,
    mock_common_get_project_id: typing.Any,
    mock_common_get_location: typing.Any,
    tmp_path: typing.Any,
) -> None:
    app_dir = tmp_path / "Win_App"
    (app_dir / "tools" / "keep_tool").mkdir(parents=True)
    (app_dir / "tools" / "keep_tool" / "keep_tool.json").write_text("{}")
    (app_dir / "tools" / "stale_tool").mkdir(parents=True)
    (app_dir / "tools" / "stale_tool" / "stale_tool.json").write_text("{}")

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("Win_App/app.json", '{"displayName": "Win App"}')
        zf.writestr("Win_App/tools/keep_tool/keep_tool.json", "{}")

    mock_app = mock.MagicMock()
    mock_app.name = "projects/test-project/locations/us/apps/123"
    mock_apps_client.get_app_by_display_name.return_value = mock_app
    lro = mock.MagicMock()
    lro.result.return_value = mock.MagicMock(app_content=buf.getvalue())
    mock_apps_client.export_app.return_value = lro

    real_relpath = os.path.relpath

    def _win_relpath(path: str, start: str = os.curdir) -> str:
        return real_relpath(path, start).replace("/", "\\")

    with mock.patch(
        "cxas_scrapi.cli.app.os.path.relpath", side_effect=_win_relpath
    ):
        cli_app.app_pull(
            argparse.Namespace(
                app="Win App",
                target_dir=str(tmp_path),
                project_id="test-project",
                location="us",
                overwrite=True,
            )
        )

    assert (app_dir / "tools" / "keep_tool" / "keep_tool.json").exists()
    assert not (app_dir / "tools" / "stale_tool").exists()


def test_app_pull_overwrite_flat_archive_does_not_prune_target_dir(
    mock_apps_client: typing.Any,
    mock_common_get_project_id: typing.Any,
    mock_common_get_location: typing.Any,
    tmp_path: typing.Any,
) -> None:
    target_dir = tmp_path / "flat_app"
    (target_dir / "toolsets" / "old_ts").mkdir(parents=True)
    (target_dir / "toolsets" / "old_ts" / "old_ts.json").write_text("{}")
    (target_dir / "app.json").write_text("{}")

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("app.yaml", "displayName: Flat App\n")
        zf.writestr("agents/root/root.json", "{}")

    mock_app = mock.MagicMock()
    mock_app.name = "projects/test-project/locations/us/apps/123"
    mock_apps_client.get_app_by_display_name.return_value = mock_app
    lro = mock.MagicMock()
    lro.result.return_value = mock.MagicMock(app_content=buf.getvalue())
    mock_apps_client.export_app.return_value = lro

    cli_app.app_pull(
        argparse.Namespace(
            app="Flat App",
            target_dir=str(target_dir),
            project_id="test-project",
            location="us",
            overwrite=True,
        )
    )

    assert (target_dir / "app.yaml").exists()
    assert (target_dir / "agents" / "root" / "root.json").exists()
    # Flat archives extract directly into --target-dir (which may be "."),
    # so --overwrite must not prune pre-existing content there.
    assert (target_dir / "app.json").exists()
    assert (target_dir / "toolsets" / "old_ts" / "old_ts.json").exists()


def test_app_push(mock_apps_client: typing.Any, tmp_path: typing.Any) -> None:
    args = argparse.Namespace(
        app_dir=str(tmp_path),
        to=None,
        display_name="New App Name",
        project_id="test-project",
        location="us",
    )

    # Create some dummy agent files
    with open(os.path.join(tmp_path, "app.yaml"), "w") as f:
        f.write("name: test")

    mock_result = mock.MagicMock()
    mock_lro = mock.MagicMock()
    mock_imported_app = mock.MagicMock()
    mock_imported_app.name = "projects/test-project/locations/us/apps/new-id"
    mock_lro.result.return_value = mock_imported_app
    mock_result = mock_lro  # import_app returns LRO or App directly.

    mock_apps_client.import_as_new_app.return_value = mock_result

    cli_app.app_push(args)

    mock_apps_client.import_as_new_app.assert_called_once()
    call_args = mock_apps_client.import_as_new_app.call_args[1]
    assert call_args["display_name"] == "New App Name"
    assert "app_content" in call_args


def _mock_import_lro(name: str, warnings: list[str]) -> typing.Any:
    """Builds a mock import LRO mirroring an ImportAppResponse.

    The real response carries exactly two fields, ``name`` and ``warnings``.
    Both are set explicitly so the mock cannot accidentally satisfy an
    assertion via MagicMock's auto-attribute behaviour.
    """
    mock_response = mock.MagicMock()
    mock_response.name = name
    mock_response.warnings = warnings
    mock_lro = mock.MagicMock()
    mock_lro.result.return_value = mock_response
    return mock_lro


def test_app_push_surfaces_server_import_warnings(
    mock_apps_client: typing.Any,
    tmp_path: typing.Any,
    capsys: typing.Any,
) -> None:
    """Resources dropped by the server must be reported to the user.

    When a resource fails validation the CES ImportApp RPC excludes it from the
    imported app and records the reason in ``ImportAppResponse.warnings``. That
    is the only signal the developer gets that part of their push did not land,
    so it must not be discarded.
    """
    args = argparse.Namespace(
        app_dir=str(tmp_path),
        to=None,
        display_name="New App Name",
        project_id="test-project",
        location="us",
    )

    with open(os.path.join(tmp_path, "app.yaml"), "w") as f:
        f.write("name: test")

    mock_apps_client.import_as_new_app.return_value = _mock_import_lro(
        "projects/test-project/locations/us/apps/new-id",
        [
            "Warning: Tool 'broken_tool' was removed due to import error: "
            "Failed to parse python function: Syntax error",
            "Warning: Tool 'other_tool' was removed due to import error: "
            "Failed to parse python function: Function not found in code",
        ],
    )

    with pytest.raises(SystemExit) as excinfo:
        cli_app.app_push(args)

    assert excinfo.value.code == 1

    captured = capsys.readouterr()
    assert "broken_tool" in captured.err
    assert "other_tool" in captured.err


def test_app_push_clean_import_reports_no_warnings(
    mock_apps_client: typing.Any,
    tmp_path: typing.Any,
    capsys: typing.Any,
) -> None:
    """A push with no dropped resources stays quiet and succeeds."""
    args = argparse.Namespace(
        app_dir=str(tmp_path),
        to=None,
        display_name="New App Name",
        project_id="test-project",
        location="us",
    )

    with open(os.path.join(tmp_path, "app.yaml"), "w") as f:
        f.write("name: test")

    mock_apps_client.import_as_new_app.return_value = _mock_import_lro(
        "projects/test-project/locations/us/apps/new-id", []
    )

    with mock.patch("cxas_scrapi.cli.app.record_last_push"):
        app_name = cli_app.app_push(args)

    assert app_name == "projects/test-project/locations/us/apps/new-id"

    captured = capsys.readouterr()
    assert "Successfully pushed" in captured.out
    assert captured.err == ""


def test_app_branch(
    mock_apps_client: typing.Any,
    mock_common_get_project_id: typing.Any,
    mock_common_get_location: typing.Any,
) -> None:
    args = argparse.Namespace(
        source="projects/test-project/locations/us/apps/source-id",
        new_name="Branched App",
        project_id="test-project",
        location="us",
    )

    # Create a dummy zip file in memory representing the LRO response
    dummy_zip_io = io.BytesIO()
    with zipfile.ZipFile(dummy_zip_io, "w") as zf:
        zf.writestr("app.yaml", "name: Branched App")
    dummy_zip_bytes = dummy_zip_io.getvalue()

    mock_export_lro = mock.MagicMock()
    mock_export_response = mock.MagicMock()
    mock_export_response.app_content = dummy_zip_bytes
    mock_export_lro.result.return_value = mock_export_response
    mock_apps_client.export_app.return_value = mock_export_lro

    # Mock import
    mock_import_lro = mock.MagicMock()
    mock_imported_app = mock.MagicMock()
    mock_imported_app.name = "projects/test-project/locations/us/apps/branch-id"
    mock_import_lro.result.return_value = mock_imported_app
    mock_apps_client.import_as_new_app.return_value = mock_import_lro

    cli_app.app_branch(args)

    mock_apps_client.export_app.assert_called_once_with(
        app_name="projects/test-project/locations/us/apps/source-id",
        app_version=None,
    )
    mock_apps_client.import_as_new_app.assert_called_once()
    call_args = mock_apps_client.import_as_new_app.call_args[1]
    assert call_args["display_name"] == "Branched App"
    assert "app_content" in call_args


def test_app_delete_by_app_id(
    mock_apps_client: typing.Any,
    mock_common_get_project_id: typing.Any,
    mock_common_get_location: typing.Any,
) -> None:
    args = argparse.Namespace(
        app_name="projects/test-project/locations/us/apps/123",
        display_name=None,
        project_id=None,
        location=None,
        force=True,
    )

    cli_app.app_delete(args)

    mock_apps_client.delete_app.assert_called_once_with(
        app_name="projects/test-project/locations/us/apps/123", force=True
    )


def test_app_delete_by_display_name(mock_apps_client: typing.Any) -> None:
    args = argparse.Namespace(
        app_id=None,
        display_name="My App",
        project_id="test-project",
        location="us",
        force=False,
    )

    mock_app = mock.MagicMock()
    mock_app.name = "projects/test-project/locations/us/apps/123"
    mock_apps_client.get_app_by_display_name.return_value = mock_app

    cli_app.app_delete(args)

    mock_apps_client.get_app_by_display_name.assert_called_once_with("My App")
    mock_apps_client.delete_app.assert_called_once_with(
        app_name="projects/test-project/locations/us/apps/123", force=False
    )


def test_app_delete_missing_args(
    mock_apps_client: typing.Any, capsys: typing.Any
) -> None:
    args = argparse.Namespace(
        app_id=None,
        display_name=None,
        project_id="test-project",
        location="us",
        force=False,
    )

    with pytest.raises(SystemExit) as excinfo:
        cli_app.app_delete(args)

    assert excinfo.value.code == 1
    captured = capsys.readouterr()
    assert "Error: Must provide either --app_name OR" in captured.out


_LINT_RESOURCE_DEFAULTS = dict(
    agent=None,
    tool=None,
    toolset=None,
    guardrail=None,
    evaluation=None,
    evaluation_expectations=None,
    evaluation_datasets=None,
)


def _lint_args(
    tmp_path: typing.Any = None, **overrides: typing.Any
) -> typing.Any:
    """Build an argparse.Namespace with all lint flags defaulted."""
    defaults = dict(
        app_dir=str(tmp_path) if tmp_path else ".",
        env_file=None,
        list_rules=False,
        json_output=False,
        validate_only=False,
        only=None,
        rule=None,
        fix=False,
        model=None,
        model_only=False,
        **_LINT_RESOURCE_DEFAULTS,
    )
    defaults.update(overrides)
    return argparse.Namespace(**defaults)


def _make_lint_app(tmp_path: typing.Any, agents: typing.Any = None) -> None:
    """Helper to create a minimal app for lint testing."""
    (tmp_path / "app.json").write_text(
        '{"name": "test-app",'
        ' "displayName": "Test App",'
        ' "rootAgent": "root_agent"}'
    )
    (tmp_path / "agents").mkdir()
    for name in agents or ["root_agent"]:
        agent_dir = tmp_path / "agents" / name
        agent_dir.mkdir()
        (agent_dir / "instruction.txt").write_text(
            "<role>test</role>"
            "<persona>test</persona>"
            "<taskflow><subtask name='main'>"
            "<step>do it</step>"
            "</subtask></taskflow>"
        )
        (agent_dir / f"{name}.json").write_text(
            f'{{"displayName": "{name}", "tools": ["end_session"]}}'
        )


def test_app_lint_list_rules(capsys: typing.Any) -> None:
    args = _lint_args(list_rules=True)

    with pytest.raises(SystemExit) as excinfo:
        cli_app.app_lint(args)

    assert excinfo.value.code == 0
    captured = capsys.readouterr()
    assert "I008" in captured.out
    assert "V001" in captured.out
    assert "Available Rules" in captured.out


def test_app_lint_no_app_found(
    capsys: typing.Any, tmp_path: typing.Any
) -> None:
    args = _lint_args(tmp_path)

    with pytest.raises(SystemExit) as excinfo:
        cli_app.app_lint(args)

    assert excinfo.value.code == 1
    captured = capsys.readouterr()
    assert "ERROR: No app directory found" in captured.out


def test_app_lint_clean_app(capsys: typing.Any, tmp_path: typing.Any) -> None:
    _make_lint_app(tmp_path)
    args = _lint_args(tmp_path)

    with (
        mock.patch("cxas_scrapi.utils.lint_rules.schema.json_format.ParseDict"),
        pytest.raises(SystemExit) as excinfo,
    ):
        cli_app.app_lint(args)

    assert excinfo.value.code == 0
    captured = capsys.readouterr()
    assert "Lint PASSED" in captured.out


def test_app_lint_with_errors(capsys: typing.Any, tmp_path: typing.Any) -> None:
    (tmp_path / "app.json").write_text(
        '{"name": "test", "displayName": "Test", "rootAgent": "root_agent"}'
    )
    (tmp_path / "agents").mkdir()
    agent_dir = tmp_path / "agents" / "root_agent"
    agent_dir.mkdir()
    (agent_dir / "instruction.txt").write_text(
        "Transfer to {@AGENT: nonexistent}."
    )
    (agent_dir / "root_agent.json").write_text(
        '{"displayName": "root_agent", "tools": ["end_session"]}'
    )

    args = _lint_args(tmp_path)

    with (
        mock.patch("cxas_scrapi.utils.lint_rules.schema.json_format.ParseDict"),
        pytest.raises(SystemExit) as excinfo,
    ):
        cli_app.app_lint(args)

    assert excinfo.value.code == 1
    captured = capsys.readouterr()
    assert "Lint FAILED" in captured.out


def test_app_lint_json_output(capsys: typing.Any, tmp_path: typing.Any) -> None:
    _make_lint_app(tmp_path)
    args = _lint_args(tmp_path, json_output=True)

    with (
        mock.patch("cxas_scrapi.utils.lint_rules.schema.json_format.ParseDict"),
        pytest.raises(SystemExit) as excinfo,
    ):
        cli_app.app_lint(args)

    assert excinfo.value.code == 0
    captured = capsys.readouterr()
    import json  # noqa: PLC0415

    parsed = json.loads(captured.out)
    assert isinstance(parsed, list)


def test_app_lint_validate_only(
    capsys: typing.Any, tmp_path: typing.Any
) -> None:
    _make_lint_app(tmp_path)
    args = _lint_args(tmp_path, json_output=True, validate_only=True)

    with (
        mock.patch("cxas_scrapi.utils.lint_rules.schema.json_format.ParseDict"),
        pytest.raises(SystemExit) as excinfo,
    ):
        cli_app.app_lint(args)

    assert excinfo.value.code == 0
    captured = capsys.readouterr()
    import json  # noqa: PLC0415

    results = json.loads(captured.out)
    valid_prefixes = ("A", "S", "V")
    for r in results:
        assert any(r["rule_id"].startswith(p) for p in valid_prefixes), (
            f"Expected config/structure/schema rule, got {r['rule_id']}"
        )


def test_app_lint_only_filter(capsys: typing.Any, tmp_path: typing.Any) -> None:
    _make_lint_app(tmp_path)
    args = _lint_args(tmp_path, json_output=True, only="config")

    with (
        mock.patch("cxas_scrapi.utils.lint_rules.schema.json_format.ParseDict"),
        pytest.raises(SystemExit) as excinfo,
    ):
        cli_app.app_lint(args)

    assert excinfo.value.code == 0
    captured = capsys.readouterr()
    import json  # noqa: PLC0415

    results = json.loads(captured.out)
    for r in results:
        assert r["rule_id"].startswith("A"), (
            f"Expected only A-rules with --only config, got {r['rule_id']}"
        )


def test_app_lint_rule_filter(capsys: typing.Any, tmp_path: typing.Any) -> None:
    _make_lint_app(tmp_path)
    args = _lint_args(tmp_path, json_output=True, rule="I008")

    with (
        mock.patch("cxas_scrapi.utils.lint_rules.schema.json_format.ParseDict"),
        pytest.raises(SystemExit) as excinfo,
    ):
        cli_app.app_lint(args)

    assert excinfo.value.code == 0
    captured = capsys.readouterr()
    import json  # noqa: PLC0415

    results = json.loads(captured.out)
    for r in results:
        assert r["rule_id"] == "I008", (
            f"Expected only I008 with --rule I008, got {r['rule_id']}"
        )


def test_app_lint_list_rules_with_model(capsys: typing.Any) -> None:
    args = _lint_args(
        list_rules=True, model="gemini-composite-v1", model_only=True
    )

    with pytest.raises(SystemExit) as excinfo:
        cli_app.app_lint(args)

    assert excinfo.value.code == 0
    captured = capsys.readouterr()
    assert "A007" in captured.out
    assert "Available Rules" in captured.out
    # Agnostic rules should not be listed when model_only=True
    assert "I008" not in captured.out


def test_app_lint_model_only(capsys: typing.Any, tmp_path: typing.Any) -> None:
    _make_lint_app(tmp_path)
    args = _lint_args(
        tmp_path,
        json_output=True,
        model="gemini-composite-v1",
        model_only=True,
    )

    with (
        mock.patch("cxas_scrapi.utils.lint_rules.schema.json_format.ParseDict"),
        pytest.raises(SystemExit) as excinfo,
    ):
        cli_app.app_lint(args)

    assert excinfo.value.code == 1
    captured = capsys.readouterr()
    import json  # noqa: PLC0415

    results = json.loads(captured.out)
    rule_ids = {r["rule_id"] for r in results}
    assert "A007" in rule_ids
    # Model-agnostic rules should be excluded
    assert "I008" not in rule_ids
    assert "A001" not in rule_ids


def test_app_lint_single_evaluation_datasets_flag(
    capsys: typing.Any, tmp_path: typing.Any
) -> None:
    ds_dir = tmp_path / "evaluationDatasets" / "Core_Dataset"
    ds_dir.mkdir(parents=True)
    (ds_dir / "Core_Dataset.json").write_text(
        '{"displayName": "Core Dataset", "evaluations": ["Eval_One"]}',
        encoding="utf-8",
    )

    args = _lint_args(evaluation_datasets=str(ds_dir))
    with pytest.raises(SystemExit) as excinfo:
        cli_app.app_lint(args)
    assert excinfo.value.code == 0
    assert "Lint PASSED" in capsys.readouterr().out

    (ds_dir / "Core_Dataset.json").write_text(
        '{"evaluations": ["Eval_One"]}',
        encoding="utf-8",
    )
    with pytest.raises(SystemExit) as excinfo_bad:
        cli_app.app_lint(args)
    assert excinfo_bad.value.code == 1
    assert "V008" in capsys.readouterr().out


def test_app_lint_single_agent_flag_runs_a019(
    capsys: typing.Any, tmp_path: typing.Any
) -> None:
    agent_dir = tmp_path / "agents" / "voice_sub"
    agent_dir.mkdir(parents=True)
    cfg_file = agent_dir / "voice_sub.yaml"
    cfg_file.write_text(
        "displayName: voice_sub\n"
        "modelSettings:\n"
        "  model: gemini-composite-v2\n",
        encoding="utf-8",
    )

    # Directory path reports app-relative path and triggers A019
    args = _lint_args(agent=str(agent_dir), json_output=True)
    with pytest.raises(SystemExit) as excinfo:
        cli_app.app_lint(args)
    assert excinfo.value.code == 1
    results = json.loads(capsys.readouterr().out)
    a019_hits = [r for r in results if r["rule_id"] == "A019"]
    assert len(a019_hits) == 1
    assert a019_hits[0]["file"] == "agents/voice_sub/voice_sub.yaml"

    # Direct config file path and cxaslint.yaml severity overrides also work
    (tmp_path / "cxaslint.yaml").write_text(
        "rules:\n  A019: warning\n",
        encoding="utf-8",
    )
    file_args = _lint_args(agent=str(cfg_file), json_output=True)
    with pytest.raises(SystemExit) as excinfo_file:
        cli_app.app_lint(file_args)
    assert excinfo_file.value.code == 0
    file_results = json.loads(capsys.readouterr().out)
    assert any(
        r["rule_id"] == "A019" and r["severity"] == "warning"
        for r in file_results
    )


def test_app_push_zip_timestamp_touch(
    mock_apps_client: typing.Any, tmp_path: typing.Any
) -> None:
    # Create a valid root file and set its modification time
    # to an old epoch time (e.g., year 1975)
    old_file = os.path.join(tmp_path, "app.yaml")
    with open(old_file, "w") as f:
        f.write("name: test")

    # Set modification time to 1975 (before 1980)
    time_1975 = 5 * 365 * 24 * 3600  # Approx 1975
    os.utime(old_file, (time_1975, time_1975))
    limit = time.mktime((1980, 1, 1, 0, 0, 0, 0, 0, 0))
    assert os.path.getmtime(old_file) < limit

    args = argparse.Namespace(
        app_dir=str(tmp_path),
        to=None,
        display_name="New App Name",
        project_id="test-project",
        location="us",
    )

    mock_lro = mock.MagicMock()
    mock_imported_app = mock.MagicMock()
    mock_imported_app.name = "projects/test-project/locations/us/apps/new-id"
    mock_lro.result.return_value = mock_imported_app
    mock_apps_client.import_as_new_app.return_value = mock_lro

    # Run the push - this should execute the touch logic
    # for real on disk in temp_dir
    cli_app.app_push(args)

    # Retrieve the zip bytes passed to import_as_new_app
    mock_apps_client.import_as_new_app.assert_called_once()
    call_kwargs = mock_apps_client.import_as_new_app.call_args[1]
    zip_bytes = call_kwargs["app_content"]

    # Parse the zip in memory and verify that all member
    # file timestamps are >= 1980
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        for info in zf.infolist():
            # info.date_time is a tuple:
            # (year, month, day, hour, minute, second)
            err_msg = (
                f"File {info.filename} has pre-1980 timestamp: {info.date_time}"
            )
            assert info.date_time[0] >= 1980, err_msg


@mock.patch("cxas_scrapi.cli.app.Versions", autospec=True)
def test_app_push_create_version(
    mock_versions_cls: typing.Any,
    mock_apps_client: typing.Any,
    tmp_path: typing.Any,
) -> None:
    mock_apps_client.creds = mock.MagicMock()

    args = argparse.Namespace(
        app_dir=str(tmp_path),
        to=None,
        display_name="New App Name",
        project_id="test-project",
        location="us",
        create_version=True,
        version_name="v1.2.0",
        version_description="Release version 1.0",
    )

    # Create minimal app files
    with open(os.path.join(tmp_path, "app.yaml"), "w") as f:
        f.write("name: test")

    mock_lro = mock.MagicMock()
    mock_imported_app = mock.MagicMock()
    mock_imported_app.name = "projects/test-project/locations/us/apps/new-id"
    mock_lro.result.return_value = mock_imported_app
    mock_apps_client.import_as_new_app.return_value = mock_lro

    mock_versions_inst = mock_versions_cls.return_value
    mock_version = mock.MagicMock()
    mock_version.name = (
        "projects/test-project/locations/us/apps/new-id/versions/v1"
    )
    mock_versions_inst.create_version.return_value = mock_version

    cli_app.app_push(args)

    mock_versions_cls.assert_called_once_with(
        app_name="projects/test-project/locations/us/apps/new-id",
        creds=mock_apps_client.creds,
    )
    mock_versions_inst.create_version.assert_called_once_with(
        display_name="v1.2.0",
        description="Release version 1.0",
    )
    expected = "projects/test-project/locations/us/apps/new-id/versions/v1"
    assert args.created_version_name == expected


@mock.patch("cxas_scrapi.cli.app.Versions", autospec=True)
def test_app_push_create_version_default_name(
    mock_versions_cls: typing.Any,
    mock_apps_client: typing.Any,
    tmp_path: typing.Any,
) -> None:
    mock_apps_client.creds = mock.MagicMock()

    args = argparse.Namespace(
        app_dir=str(tmp_path),
        to=None,
        display_name="New App Name",
        project_id="test-project",
        location="us",
        create_version=True,
        version_description="Release version 1.0",
    )

    with open(os.path.join(tmp_path, "app.yaml"), "w") as f:
        f.write("name: test")

    mock_lro = mock.MagicMock()
    mock_imported_app = mock.MagicMock()
    mock_imported_app.name = "projects/test-project/locations/us/apps/new-id"
    mock_lro.result.return_value = mock_imported_app
    mock_apps_client.import_as_new_app.return_value = mock_lro

    mock_versions_inst = mock_versions_cls.return_value
    mock_version = mock.MagicMock()
    mock_version.name = (
        "projects/test-project/locations/us/apps/new-id/versions/v1"
    )
    mock_versions_inst.create_version.return_value = mock_version

    cli_app.app_push(args)

    call_kwargs = mock_versions_inst.create_version.call_args[1]
    assert call_kwargs["display_name"].startswith("import-")
    assert call_kwargs["description"] == "Release version 1.0"


def test_app_init_headless_failure(
    monkeypatch: typing.Any, capsys: typing.Any, tmp_path: typing.Any
) -> None:
    # Mock isatty to return False (headless environment)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)

    # Mock sys.prefix to point to a temporary directory with a dummy skill
    fake_prefix = tmp_path / "prefix"
    skills_root = fake_prefix / "share" / "cxas-scrapi" / "skills"
    skills_root.mkdir(parents=True)
    (skills_root / "existing_file.txt").touch()
    monkeypatch.setattr(sys, "prefix", str(fake_prefix))

    # Create the target directory and file so it triggers the overwrite prompt
    target_dir = tmp_path / "target"
    target_dir.mkdir()
    (target_dir / "existing_file.txt").touch()

    args = argparse.Namespace(
        target_dir=str(target_dir), force=False, no_input=False
    )

    with pytest.raises(SystemExit) as excinfo:
        cli_app.app_init(args)

    assert excinfo.value.code == 1
    captured = capsys.readouterr()
    expected_msg = (
        "ERROR: 'existing_file.txt' already exists. "
        "Non-interactive environment detected or --no-input specified."
    )
    assert expected_msg in captured.err
    assert "Use --force to overwrite." in captured.err


def test_app_push_resolves_boolean_env_vars_in_staged_archive(
    mock_apps_client: typing.Any, tmp_path: typing.Any
) -> None:
    import json  # noqa: PLC0415

    app_json_path = tmp_path / "app.json"
    app_json_path.write_text(
        json.dumps(
            {
                "displayName": "Bool Env App",
                "loggingSettings": {
                    "bigqueryExportSettings": {
                        "project": "$env_var",
                        "dataset": "$env_var",
                        "enabled": "$env_var",
                    },
                    "cloudLoggingSettings": {
                        "enableCloudLogging": True,
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    env_dev_path = tmp_path / "environment.dev.json"
    env_dev_path.write_text(
        json.dumps(
            {
                "app": {
                    "loggingSettings": {
                        "bigqueryExportSettings": {
                            "project": "dev-proj",
                            "dataset": "dev-ds",
                            "enabled": False,
                        },
                        "cloudLoggingSettings": {
                            "enableCloudLogging": "false",
                        },
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    mock_apps_client.import_as_new_app.return_value = _mock_import_lro(
        "projects/test-project/locations/us/apps/new-id", []
    )

    args = argparse.Namespace(
        app_dir=str(tmp_path),
        to=None,
        display_name="Bool Env App",
        project_id="test-project",
        location="us",
        env_file=str(env_dev_path),
    )

    cli_app.app_push(args)

    mock_apps_client.import_as_new_app.assert_called_once()
    zip_bytes = mock_apps_client.import_as_new_app.call_args[1]["app_content"]

    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        app_members = [n for n in zf.namelist() if n.endswith("app.json")]
        assert len(app_members) == 1
        staged_app = json.loads(zf.read(app_members[0]).decode("utf-8"))

    bq = staged_app["loggingSettings"]["bigqueryExportSettings"]
    assert bq["enabled"] is False
    assert bq["project"] == "$env_var"
    assert (
        staged_app["loggingSettings"]["cloudLoggingSettings"][
            "enableCloudLogging"
        ]
        is False
    )

    # Verify the working tree app.json on disk was NOT mutated
    disk_app = json.loads(app_json_path.read_text(encoding="utf-8"))
    assert (
        disk_app["loggingSettings"]["bigqueryExportSettings"]["enabled"]
        == "$env_var"
    )
    assert (
        disk_app["loggingSettings"]["cloudLoggingSettings"][
            "enableCloudLogging"
        ]
        is True
    )


def test_app_push_resolves_env_var_declarations_without_mutating_source(
    mock_apps_client: typing.Any,
    tmp_path: typing.Any,
    capsys: typing.Any,
) -> None:
    import json  # noqa: PLC0415

    app_dir = tmp_path / "agent_src"
    app_dir.mkdir()
    source_app_json = app_dir / "app.json"
    source_app_json.write_text(
        json.dumps(
            {
                "name": "test-app",
                "displayName": "Support Agent",
                "variableDeclarations": [
                    {
                        "name": "enable_authentication",
                        "schema": {"type": "BOOLEAN", "default": "$env_var"},
                    },
                    {
                        "name": "max_retries",
                        "schema": {"type": "INTEGER", "default": "$env_var"},
                    },
                    {
                        "name": "static_greeting",
                        "schema": {"type": "STRING", "default": "welcome"},
                    },
                ],
            }
        )
    )
    (app_dir / "environment.json").write_text(
        json.dumps(
            {
                "app": {
                    "variableDeclarations": [
                        {
                            "name": "enable_authentication",
                            "schema": {"default": False},
                        },
                        {"name": "max_retries", "schema": {"default": 1}},
                    ]
                }
            }
        )
    )

    uat_env_file = tmp_path / "env.uat.json"
    uat_env_file.write_text(
        json.dumps(
            {
                "app": {
                    "variableDeclarations": [
                        {
                            "name": "enable_authentication",
                            "schema": {"default": True},
                        },
                        {"name": "max_retries", "schema": {"default": 4}},
                    ]
                }
            }
        )
    )

    mock_apps_client.import_as_new_app.return_value = _mock_import_lro(
        "projects/test-project/locations/us/apps/uat-id", []
    )

    args = argparse.Namespace(
        app_dir=str(app_dir),
        to=None,
        env_file=str(uat_env_file),
        display_name="Support Agent UAT",
        project_id="test-project",
        location="us",
    )
    cli_app.app_push(args)

    zip_bytes = mock_apps_client.import_as_new_app.call_args[1]["app_content"]
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        pushed_app = json.loads(zf.read("agent/app.json").decode("utf-8"))

    pushed_defaults = {
        d["name"]: d["schema"]["default"]
        for d in pushed_app["variableDeclarations"]
    }
    assert pushed_defaults == {
        "enable_authentication": True,
        "max_retries": 4,
        "static_greeting": "welcome",
    }

    local_after = json.loads(source_app_json.read_text())
    assert (
        local_after["variableDeclarations"][0]["schema"]["default"]
        == "$env_var"
    )
    assert (
        local_after["variableDeclarations"][1]["schema"]["default"]
        == "$env_var"
    )
    captured = capsys.readouterr()
    assert "Resolved 2 '$env_var' variable default(s)" in captured.out


def test_app_push_fails_when_explicit_env_file_missing_for_env_var(
    mock_apps_client: typing.Any,
    tmp_path: typing.Any,
    capsys: typing.Any,
) -> None:
    import json  # noqa: PLC0415

    (tmp_path / "app.json").write_text(
        json.dumps(
            {
                "displayName": "Support Agent",
                "variableDeclarations": [
                    {
                        "name": "enable_authentication",
                        "schema": {"type": "BOOLEAN", "default": "$env_var"},
                    }
                ],
            }
        )
    )
    (tmp_path / "environment.json").write_text(
        json.dumps(
            {
                "app": {
                    "variableDeclarations": [
                        {
                            "name": "enable_authentication",
                            "schema": {"default": False},
                        }
                    ]
                }
            }
        )
    )

    args = argparse.Namespace(
        app_dir=str(tmp_path),
        to=None,
        env_file=str(tmp_path / "missing_prod_env.json"),
        display_name="Support Agent Prod",
        project_id="test-project",
        location="us",
    )

    with pytest.raises(SystemExit) as excinfo:
        cli_app.app_push(args)
    assert excinfo.value.code == 1
    mock_apps_client.import_as_new_app.assert_not_called()
    captured = capsys.readouterr()
    assert "Failed to push app:" in captured.out
    assert "missing_prod_env.json" in captured.out


def test_app_pull_preserves_env_var_placeholders_and_syncs_env_json(
    mock_apps_client: typing.Any,
    mock_common_get_project_id: typing.Any,
    mock_common_get_location: typing.Any,
    tmp_path: typing.Any,
) -> None:
    import json  # noqa: PLC0415

    local_app_dir = tmp_path / "My_App"
    local_app_dir.mkdir(parents=True)
    (local_app_dir / "app.json").write_text(
        json.dumps(
            {
                "displayName": "My App",
                "variableDeclarations": [
                    {
                        "name": "enable_authentication",
                        "schema": {"type": "BOOLEAN", "default": "$env_var"},
                    },
                    {
                        "name": "static_mode",
                        "schema": {"type": "STRING", "default": "standard"},
                    },
                ],
            }
        )
    )

    export_buf = io.BytesIO()
    with zipfile.ZipFile(export_buf, "w") as zf:
        zf.writestr(
            "My_App/app.json",
            json.dumps(
                {
                    "displayName": "My App",
                    "variableDeclarations": [
                        {
                            "name": "enable_authentication",
                            "schema": {"type": "BOOLEAN", "default": True},
                        },
                        {
                            "name": "static_mode",
                            "schema": {
                                "type": "STRING",
                                "default": "updated_static",
                            },
                        },
                    ],
                }
            ),
        )
        zf.writestr(
            "My_App/environment.json",
            json.dumps(
                {"tools": {"crm_api": {"url": "https://uat.example.com"}}}
            ),
        )

    mock_app = mock.MagicMock()
    mock_app.name = "projects/test-project/locations/us/apps/123"
    mock_apps_client.get_app_by_display_name.return_value = mock_app
    mock_lro = mock.MagicMock()
    mock_lro.result.return_value = mock.MagicMock(
        app_content=export_buf.getvalue()
    )
    mock_apps_client.export_app.return_value = mock_lro

    args = argparse.Namespace(
        app="My App",
        target_dir=str(tmp_path),
        project_id="test-project",
        location="us",
        overwrite=True,
    )
    cli_app.app_pull(args)

    pulled_app = json.loads((local_app_dir / "app.json").read_text())
    decls = {
        d["name"]: d["schema"]["default"]
        for d in pulled_app["variableDeclarations"]
    }
    assert decls == {
        "enable_authentication": "$env_var",
        "static_mode": "updated_static",
    }

    pulled_env = json.loads((local_app_dir / "environment.json").read_text())
    assert pulled_env["tools"]["crm_api"]["url"] == "https://uat.example.com"
    assert pulled_env["app"]["variableDeclarations"] == [
        {
            "name": "enable_authentication",
            "schema": {"type": "BOOLEAN", "default": True},
        }
    ]


def test_app_lint_with_env_file_flag(
    capsys: typing.Any, tmp_path: typing.Any
) -> None:
    import json  # noqa: PLC0415

    _make_lint_app(tmp_path)
    (tmp_path / "app.json").write_text(
        json.dumps(
            {
                "name": "test-app",
                "displayName": "Test App",
                "rootAgent": "root_agent",
                "variableDeclarations": [
                    {
                        "name": "enable_authentication",
                        "schema": {"type": "BOOLEAN", "default": "$env_var"},
                    }
                ],
            }
        )
    )
    bad_env = tmp_path / "bad_env.json"
    bad_env.write_text(
        json.dumps(
            {
                "app": {
                    "variableDeclarations": [
                        {
                            "name": "enable_authentication",
                            "schema": {"default": "not-a-bool"},
                        }
                    ]
                }
            }
        )
    )

    args = _lint_args(
        tmp_path, env_file=str(bad_env), json_output=True, only="config"
    )
    with pytest.raises(SystemExit) as excinfo:
        cli_app.app_lint(args)

    assert excinfo.value.code == 1
    results = json.loads(capsys.readouterr().out)
    assert any(r["rule_id"] == "A017" for r in results)


def test_app_push_lint_aborts_on_errors_before_uploading(
    mock_apps_client: typing.Any,
    tmp_path: typing.Any,
    capsys: typing.Any,
) -> None:
    _make_lint_app(tmp_path)
    (tmp_path / "agents" / "root_agent" / "instruction.txt").write_text(
        "Transfer to {@AGENT: nonexistent}.",
        encoding="utf-8",
    )
    args = argparse.Namespace(
        app_dir=str(tmp_path),
        to=None,
        env_file=None,
        display_name="Broken App",
        project_id="test-project",
        location="us",
        lint=True,
    )

    with (
        mock.patch("cxas_scrapi.utils.lint_rules.schema.json_format.ParseDict"),
        pytest.raises(SystemExit) as excinfo,
    ):
        cli_app.app_push(args)

    assert excinfo.value.code == 1
    mock_apps_client.import_as_new_app.assert_not_called()
    assert "Lint FAILED" in capsys.readouterr().out


def _make_nested_lint_workspace(
    tmp_path: typing.Any,
    *,
    cxaslint_body: str | None = None,
) -> typing.Any:
    """Create nested app workspace with optional root `cxaslint.yaml`."""
    nested_app = tmp_path / "cxas_app" / "CymbalSupport"
    nested_app.mkdir(parents=True)
    _make_lint_app(nested_app)
    if cxaslint_body is not None:
        (tmp_path / "cxaslint.yaml").write_text(cxaslint_body, encoding="utf-8")
    return nested_app


def test_app_push_lint_rejects_workspace_root_without_app_manifest(
    mock_apps_client: typing.Any,
    tmp_path: typing.Any,
    capsys: typing.Any,
) -> None:
    _make_nested_lint_workspace(tmp_path)
    (tmp_path / "gecx-config.json").write_text(
        json.dumps({"app_dir": "cxas_app/CymbalSupport"}),
        encoding="utf-8",
    )

    args = argparse.Namespace(
        app_dir=str(tmp_path),
        to=None,
        env_file=None,
        display_name="Workspace Root",
        project_id="test-project",
        location="us",
        lint=True,
    )

    with pytest.raises(SystemExit) as excinfo:
        cli_app.app_push(args)

    assert excinfo.value.code == 1
    mock_apps_client.import_as_new_app.assert_not_called()
    assert "No app.json or app.yaml found" in capsys.readouterr().out


def test_app_push_lint_inherits_parent_cxaslint_and_proceeds_on_warnings(
    mock_apps_client: typing.Any,
    tmp_path: typing.Any,
    capsys: typing.Any,
) -> None:
    nested_app = _make_nested_lint_workspace(
        tmp_path,
        cxaslint_body=(
            "app_dir: cxas_app/CymbalSupport\n"
            "rules:\n"
            "  A001: warning\n"
            "  V002: off\n"
        ),
    )
    (nested_app / "agents" / "root_agent" / "root_agent.json").write_text(
        "{bad json", encoding="utf-8"
    )

    mock_apps_client.import_as_new_app.return_value = _mock_import_lro(
        "projects/test-project/locations/us/apps/new-id", []
    )
    args = argparse.Namespace(
        app_dir=str(nested_app),
        to=None,
        env_file=None,
        display_name="Cymbal Support",
        project_id="test-project",
        location="us",
        lint=True,
    )

    with mock.patch(
        "cxas_scrapi.utils.lint_rules.schema.json_format.ParseDict"
    ):
        cli_app.app_push(args)

    mock_apps_client.import_as_new_app.assert_called_once()
    out = capsys.readouterr().out
    assert "Lint PASSED (no errors)." in out


def test_app_lint_nested_app_dir_inherits_parent_cxaslint_and_discovers_nested_evals(
    tmp_path: typing.Any,
    capsys: typing.Any,
) -> None:
    nested_app = _make_nested_lint_workspace(
        tmp_path,
        cxaslint_body=(
            "app_dir: cxas_app/CymbalSupport\n"
            "rules:\n"
            "  A001: warning\n"
            "  V002: off\n"
        ),
    )
    (nested_app / "agents" / "root_agent" / "root_agent.json").write_text(
        "{bad json", encoding="utf-8"
    )
    nested_evals = nested_app / "evals"
    nested_evals.mkdir()
    (nested_evals / "suite.yaml").write_text(
        "test_cases:\n"
        "  - name: happy_path\n"
        "    user_goal: Ask for support\n"
        "    expectations:\n"
        "      tool_calls:\n"
        "        - end_session\n",
        encoding="utf-8",
    )

    args = argparse.Namespace(app_dir=str(nested_app))
    with (
        mock.patch("cxas_scrapi.utils.lint_rules.schema.json_format.ParseDict"),
        pytest.raises(SystemExit) as excinfo,
    ):
        cli_app.app_lint(args)

    assert excinfo.value.code == 0
    out = capsys.readouterr().out
    assert "Evals:     1" in out
    assert "Lint PASSED (no errors)." in out


def test_app_lint_nested_app_dir_supports_symlinked_root_evals_and_single_registry(
    tmp_path: typing.Any,
    tmp_path_factory: typing.Any,
    capsys: typing.Any,
) -> None:
    from cxas_scrapi.utils import linter  # noqa: PLC0415

    nested_app = _make_nested_lint_workspace(
        tmp_path,
        cxaslint_body="app_dir: cxas_app/CymbalSupport\n",
    )
    external_evals = tmp_path_factory.mktemp("shared_evals")
    (external_evals / "suite.yaml").write_text(
        "test_cases:\n"
        "  - name: happy_path\n"
        "    user_goal: Ask for support\n"
        "    expectations:\n"
        "      tool_calls:\n"
        "        - end_session\n",
        encoding="utf-8",
    )
    (tmp_path / "evals").symlink_to(external_evals)

    args = argparse.Namespace(app_dir=str(nested_app))
    with (
        mock.patch("cxas_scrapi.utils.lint_rules.schema.json_format.ParseDict"),
        mock.patch(
            "cxas_scrapi.utils.linter.build_registry",
            wraps=linter.build_registry,
        ) as mock_build_registry,
        pytest.raises(SystemExit) as excinfo,
    ):
        cli_app.app_lint(args)

    assert excinfo.value.code == 0
    assert mock_build_registry.call_count == 1
    out = capsys.readouterr().out
    assert "Evals:     1" in out
    assert "Lint PASSED (no errors)." in out


def test_app_push_lint_forwards_env_file_flag(
    mock_apps_client: typing.Any,
    tmp_path: typing.Any,
    capsys: typing.Any,
) -> None:
    _make_lint_app(tmp_path)
    (tmp_path / "app.json").write_text(
        json.dumps(
            {
                "name": "test-app",
                "displayName": "Test App",
                "rootAgent": "root_agent",
                "variableDeclarations": [
                    {
                        "name": "enable_authentication",
                        "schema": {"type": "BOOLEAN", "default": "$env_var"},
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    bad_env = tmp_path / "bad_env.json"
    bad_env.write_text(
        json.dumps(
            {
                "app": {
                    "variableDeclarations": [
                        {
                            "name": "enable_authentication",
                            "schema": {"default": "not-a-bool"},
                        }
                    ]
                }
            }
        ),
        encoding="utf-8",
    )

    bad_args = argparse.Namespace(
        app_dir=str(tmp_path),
        to=None,
        env_file=str(bad_env),
        display_name="Env App",
        project_id="test-project",
        location="us",
        lint=True,
    )
    with (
        mock.patch("cxas_scrapi.utils.lint_rules.schema.json_format.ParseDict"),
        pytest.raises(SystemExit) as excinfo,
    ):
        cli_app.app_push(bad_args)

    assert excinfo.value.code == 1
    mock_apps_client.import_as_new_app.assert_not_called()
    assert "A017" in capsys.readouterr().out

    good_env = tmp_path / "good_env.json"
    good_env.write_text(
        json.dumps(
            {
                "app": {
                    "variableDeclarations": [
                        {
                            "name": "enable_authentication",
                            "schema": {"default": True},
                        }
                    ]
                }
            }
        ),
        encoding="utf-8",
    )
    mock_apps_client.import_as_new_app.return_value = _mock_import_lro(
        "projects/test-project/locations/us/apps/new-id", []
    )
    good_args = argparse.Namespace(
        app_dir=str(tmp_path),
        to=None,
        env_file=str(good_env),
        display_name="Env App",
        project_id="test-project",
        location="us",
        lint=True,
    )
    with mock.patch(
        "cxas_scrapi.utils.lint_rules.schema.json_format.ParseDict"
    ):
        cli_app.app_push(good_args)

    mock_apps_client.import_as_new_app.assert_called_once()
    assert "Lint PASSED (no errors)." in capsys.readouterr().out


def test_lint_app_dir_resolves_relative_target_dir(
    tmp_path: typing.Any,
    monkeypatch: typing.Any,
) -> None:
    nested_app = _make_nested_lint_workspace(
        tmp_path,
        cxaslint_body="app_dir: cxas_app/CymbalSupport\n",
    )
    monkeypatch.chdir(nested_app)

    with mock.patch(
        "cxas_scrapi.utils.lint_rules.schema.json_format.ParseDict"
    ):
        report = cli_app._lint_app_dir(Path("."))

    assert not report.errors


def test_app_lint_recognizes_app_yml_manifest_and_ancestor_cxaslint(
    tmp_path: Path,
    capsys: typing.Any,
) -> None:
    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    assert not cli_app._has_app_manifest(empty_dir)

    (tmp_path / "cxaslint.yaml").write_text(
        "app_dir: cxas_app/YamlApp\nrules:\n  A001: warning\n  V002: off\n",
        encoding="utf-8",
    )
    nested_app = tmp_path / "cxas_app" / "YamlApp"
    agent_dir = nested_app / "agents" / "root_agent"
    agent_dir.mkdir(parents=True)
    (nested_app / "app.yml").write_text(
        "displayName: Yaml App\nrootAgent: root_agent\n",
        encoding="utf-8",
    )
    (agent_dir / "root_agent.json").write_text("{bad json", encoding="utf-8")
    (agent_dir / "instruction.txt").write_text(
        "<role>Assistant</role>\n", encoding="utf-8"
    )
    assert cli_app._has_app_manifest(nested_app)

    args = argparse.Namespace(app_dir=str(nested_app))
    with (
        mock.patch("cxas_scrapi.utils.lint_rules.schema.json_format.ParseDict"),
        pytest.raises(SystemExit) as excinfo,
    ):
        cli_app.app_lint(args)

    assert excinfo.value.code == 0
    out = capsys.readouterr().out
    assert "Lint PASSED (no errors)." in out


def test_app_push_lint_discovers_gecx_config_root_evals(
    mock_apps_client: typing.Any,
    tmp_path: typing.Any,
    capsys: typing.Any,
) -> None:
    nested_app = _make_nested_lint_workspace(tmp_path)
    (tmp_path / "gecx-config.json").write_text(
        json.dumps({"app_dir": "cxas_app/CymbalSupport"}),
        encoding="utf-8",
    )
    root_evals = tmp_path / "evals"
    root_evals.mkdir()
    (root_evals / "suite.yaml").write_text(
        "test_cases:\n"
        "  - name: happy_path\n"
        "    user_goal: Ask for support\n"
        "    expectations:\n"
        "      tool_calls:\n"
        "        - end_session\n",
        encoding="utf-8",
    )
    mock_apps_client.import_as_new_app.return_value = _mock_import_lro(
        "projects/test-project/locations/us/apps/new-id", []
    )
    args = argparse.Namespace(
        app_dir=str(nested_app),
        to=None,
        env_file=None,
        display_name="Cymbal Support",
        project_id="test-project",
        location="us",
        lint=True,
    )

    with mock.patch(
        "cxas_scrapi.utils.lint_rules.schema.json_format.ParseDict"
    ):
        cli_app.app_push(args)

    mock_apps_client.import_as_new_app.assert_called_once()
    out = capsys.readouterr().out
    assert "Evals:     1" in out
    assert "Lint PASSED (no errors)." in out


def test_app_push_lint_ignores_ancestor_config_targeting_other_app(
    mock_apps_client: typing.Any,
    tmp_path: typing.Any,
    capsys: typing.Any,
) -> None:
    app_a = tmp_path / "cxas_app" / "AppA"
    app_b = tmp_path / "cxas_app" / "AppB"
    app_a.mkdir(parents=True)
    app_b.mkdir(parents=True)
    _make_lint_app(app_a)
    _make_lint_app(app_b)

    (tmp_path / "cxaslint.yaml").write_text(
        "app_dir: cxas_app/AppA\nrules:\n  I008: warning\n",
        encoding="utf-8",
    )
    root_evals = tmp_path / "evals"
    root_evals.mkdir()
    (root_evals / "a_suite.yaml").write_text(
        "test_cases:\n  - name: a_only\n    user_goal: Test A\n",
        encoding="utf-8",
    )
    app_b_evals = app_b / "evals"
    app_b_evals.mkdir()
    for name in ("b1", "b2"):
        (app_b_evals / f"{name}.yaml").write_text(
            f"test_cases:\n  - name: {name}\n    user_goal: Test B\n",
            encoding="utf-8",
        )

    mock_apps_client.import_as_new_app.return_value = _mock_import_lro(
        "projects/test-project/locations/us/apps/new-id", []
    )
    args = argparse.Namespace(
        app_dir=str(app_b),
        to=None,
        env_file=None,
        display_name="App B",
        project_id="test-project",
        location="us",
        lint=True,
    )
    with mock.patch(
        "cxas_scrapi.utils.lint_rules.schema.json_format.ParseDict"
    ):
        cli_app.app_push(args)

    out = capsys.readouterr().out
    assert "Evals:     2" in out
    assert "Lint PASSED (no errors)." in out

    # Ancestor rule downgrades targeting AppA must not suppress errors in AppB.
    (app_b / "agents" / "root_agent" / "instruction.txt").write_text(
        "Transfer to {@AGENT: nonexistent}.", encoding="utf-8"
    )
    mock_apps_client.import_as_new_app.reset_mock()
    with (
        mock.patch("cxas_scrapi.utils.lint_rules.schema.json_format.ParseDict"),
        pytest.raises(SystemExit) as excinfo,
    ):
        cli_app.app_push(args)

    assert excinfo.value.code == 1
    mock_apps_client.import_as_new_app.assert_not_called()
    out = capsys.readouterr().out
    assert "I008" in out
    assert "Lint FAILED" in out


def test_app_push_lint_ignores_root_app_and_multi_app_container_configs(
    mock_apps_client: typing.Any,
    tmp_path: typing.Any,
    capsys: typing.Any,
) -> None:
    # 1. Root app with app_dir: . must not apply to a child app directory.
    root_ws = tmp_path / "root_app_ws"
    root_ws.mkdir()
    _make_lint_app(root_ws)
    (root_ws / "cxaslint.yaml").write_text(
        "rules:\n  I008: warning\n",
        encoding="utf-8",
    )
    child_app = root_ws / "AppB"
    child_app.mkdir()
    _make_lint_app(child_app)
    (child_app / "agents" / "root_agent" / "instruction.txt").write_text(
        "Transfer to {@AGENT: nonexistent}.", encoding="utf-8"
    )
    child_args = argparse.Namespace(
        app_dir=str(child_app),
        to=None,
        env_file=None,
        display_name="Child App",
        project_id="test-project",
        location="us",
        lint=True,
    )
    with (
        mock.patch("cxas_scrapi.utils.lint_rules.schema.json_format.ParseDict"),
        pytest.raises(SystemExit) as excinfo,
    ):
        cli_app.app_push(child_args)

    assert excinfo.value.code == 1
    mock_apps_client.import_as_new_app.assert_not_called()
    out = capsys.readouterr().out
    assert "I008" in out
    assert "Lint FAILED" in out

    # 2. Container app_dir (cxas_app) applies only when it holds a sole app.
    container_ws = tmp_path / "container_ws"
    app_a = container_ws / "cxas_app" / "AppA"
    app_a.mkdir(parents=True)
    _make_lint_app(app_a)
    (container_ws / "cxaslint.yaml").write_text(
        "app_dir: cxas_app\nrules:\n  I008: warning\n",
        encoding="utf-8",
    )
    (app_a / "agents" / "root_agent" / "instruction.txt").write_text(
        "Transfer to {@AGENT: nonexistent}.", encoding="utf-8"
    )
    mock_apps_client.import_as_new_app.return_value = _mock_import_lro(
        "projects/test-project/locations/us/apps/new-id", []
    )
    app_a_args = argparse.Namespace(
        app_dir=str(app_a),
        to=None,
        env_file=None,
        display_name="App A",
        project_id="test-project",
        location="us",
        lint=True,
    )
    with mock.patch(
        "cxas_scrapi.utils.lint_rules.schema.json_format.ParseDict"
    ):
        cli_app.app_push(app_a_args)

    mock_apps_client.import_as_new_app.assert_called_once()
    assert "Lint PASSED (no errors)." in capsys.readouterr().out

    # Adding a sibling app turns cxas_app into a multi-app folder.
    app_b = container_ws / "cxas_app" / "AppB"
    app_b.mkdir(parents=True)
    _make_lint_app(app_b)
    mock_apps_client.import_as_new_app.reset_mock()
    with (
        mock.patch("cxas_scrapi.utils.lint_rules.schema.json_format.ParseDict"),
        pytest.raises(SystemExit) as excinfo,
    ):
        cli_app.app_push(app_a_args)

    assert excinfo.value.code == 1
    mock_apps_client.import_as_new_app.assert_not_called()
    out = capsys.readouterr().out
    assert "I008" in out
    assert "Lint FAILED" in out


def test_app_push_resolves_tool_and_toolset_env_vars_without_mutating_source(
    mock_apps_client: typing.Any,
    tmp_path: typing.Any,
    capsys: typing.Any,
) -> None:
    import json  # noqa: PLC0415

    app_dir = tmp_path / "agent_src"
    ts_dir = app_dir / "toolsets" / "find_customer"
    ts_dir.mkdir(parents=True)
    mcp_dir = app_dir / "toolsets" / "orders_mcp"
    mcp_dir.mkdir(parents=True)
    oa_dir = app_dir / "tools" / "orders_api"
    (oa_dir / "open_api_tool").mkdir(parents=True)
    (app_dir / "app.json").write_text(
        json.dumps({"name": "test-app", "displayName": "Support Agent"})
    )
    source_ts_json = ts_dir / "find_customer.json"
    source_ts_json.write_text(
        json.dumps(
            {
                "displayName": "Find Customer",
                "connectorToolset": {
                    "connection": "$env_var",
                    "connectorActions": [{"connectionActionId": "GetAccount"}],
                },
            }
        )
    )
    source_mcp_json = mcp_dir / "orders_mcp.json"
    source_mcp_json.write_text(
        json.dumps(
            {
                "displayName": "Orders MCP",
                "mcpToolset": {
                    "serverAddress": "$env_var",
                    "apiAuthentication": {
                        "oauthConfig": {"clientId": "$env_var"}
                    },
                },
            }
        )
    )
    source_oa_schema = oa_dir / "open_api_tool" / "open_api_schema.yaml"
    source_oa_schema.write_text(
        "openapi: 3.0.0\nservers:\n  - url: $env_var\npaths: {}\n"
    )
    (oa_dir / "orders_api.json").write_text(
        json.dumps(
            {
                "displayName": "Orders API",
                "openApiTool": {
                    "openApiSchema": (
                        "tools/orders_api/open_api_tool/open_api_schema.yaml"
                    ),
                },
            }
        )
    )

    prod_conn = (
        "projects/prod-proj/locations/us-central1/connections/cymbal-prod"
    )
    prod_mcp = "https://mcp-prod.example.com/mcp/"
    prod_oa = "https://api-prod.example.com"
    prod_env_file = tmp_path / "env.prod.json"
    prod_env_file.write_text(
        json.dumps(
            {
                "toolsets": {
                    "find_customer": {
                        "connectorToolset": {"connection": prod_conn}
                    },
                    "Orders MCP": {
                        "mcpToolset": {
                            "serverAddress": prod_mcp,
                            "apiAuthentication": {
                                "oauthConfig": {"clientId": "prod-client-id"}
                            },
                        }
                    },
                },
                "tools": {
                    "orders_api": {"openApiTool": {"url": prod_oa}},
                },
            }
        )
    )

    mock_apps_client.import_as_new_app.return_value = _mock_import_lro(
        "projects/test-project/locations/us/apps/prod-id", []
    )

    args = argparse.Namespace(
        app_dir=str(app_dir),
        to=None,
        env_file=str(prod_env_file),
        display_name="Support Agent Prod",
        project_id="test-project",
        location="us",
    )
    cli_app.app_push(args)

    zip_bytes = mock_apps_client.import_as_new_app.call_args[1]["app_content"]
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        pushed_ts = json.loads(
            zf.read("agent/toolsets/find_customer/find_customer.json").decode(
                "utf-8"
            )
        )
        pushed_mcp = json.loads(
            zf.read("agent/toolsets/orders_mcp/orders_mcp.json").decode("utf-8")
        )
        pushed_oa_schema = zf.read(
            "agent/tools/orders_api/open_api_tool/open_api_schema.yaml"
        ).decode("utf-8")

    assert pushed_ts["connectorToolset"]["connection"] == prod_conn
    assert pushed_mcp["mcpToolset"]["serverAddress"] == prod_mcp
    assert (
        pushed_mcp["mcpToolset"]["apiAuthentication"]["oauthConfig"]["clientId"]
        == "prod-client-id"
    )
    assert prod_oa in pushed_oa_schema

    # Local source files remain untouched
    assert (
        json.loads(source_ts_json.read_text())["connectorToolset"]["connection"]
        == "$env_var"
    )
    assert (
        json.loads(source_mcp_json.read_text())["mcpToolset"]["serverAddress"]
        == "$env_var"
    )
    assert "$env_var" in source_oa_schema.read_text()

    captured = capsys.readouterr()
    assert "Resolved 4 '$env_var' tool/toolset field(s)" in captured.out


def test_app_pull_preserves_tool_and_toolset_env_vars_and_syncs_env_json(
    mock_apps_client: typing.Any,
    mock_common_get_project_id: typing.Any,
    mock_common_get_location: typing.Any,
    tmp_path: typing.Any,
) -> None:
    import json  # noqa: PLC0415

    local_app_dir = tmp_path / "My_App"
    local_ts_dir = local_app_dir / "toolsets" / "find_customer"
    local_ts_dir.mkdir(parents=True)
    local_mcp_dir = local_app_dir / "toolsets" / "orders_mcp"
    local_mcp_dir.mkdir(parents=True)
    (local_app_dir / "app.json").write_text(
        json.dumps({"displayName": "My App"})
    )
    (local_ts_dir / "find_customer.json").write_text(
        json.dumps(
            {
                "displayName": "Find Customer",
                "connectorToolset": {
                    "connection": "$env_var",
                    "connectorActions": [{"connectionActionId": "GetAccount"}],
                },
            }
        )
    )
    (local_mcp_dir / "orders_mcp.json").write_text(
        json.dumps(
            {
                "displayName": "Orders MCP",
                "mcpToolset": {"serverAddress": "$env_var"},
            }
        )
    )

    exported_conn = (
        "projects/uat-project/locations/us-central1/connections/cymbal-uat"
    )
    exported_mcp = "https://mcp-uat.example.com/mcp/"
    export_buf = io.BytesIO()
    with zipfile.ZipFile(export_buf, "w") as zf:
        zf.writestr(
            "My_App/app.json",
            json.dumps({"displayName": "My App"}),
        )
        zf.writestr(
            "My_App/toolsets/find_customer/find_customer.json",
            json.dumps(
                {
                    "displayName": "Find Customer",
                    "connectorToolset": {
                        "connection": exported_conn,
                        "connectorActions": [
                            {"connectionActionId": "GetAccount"}
                        ],
                    },
                }
            ),
        )
        zf.writestr(
            "My_App/toolsets/orders_mcp/orders_mcp.json",
            json.dumps(
                {
                    "displayName": "Orders MCP",
                    "mcpToolset": {"serverAddress": exported_mcp},
                }
            ),
        )
        zf.writestr("My_App/environment.json", json.dumps({}))

    mock_app = mock.MagicMock()
    mock_app.name = "projects/test-project/locations/us/apps/123"
    mock_apps_client.get_app_by_display_name.return_value = mock_app
    mock_lro = mock.MagicMock()
    mock_lro.result.return_value = mock.MagicMock(
        app_content=export_buf.getvalue()
    )
    mock_apps_client.export_app.return_value = mock_lro

    args = argparse.Namespace(
        app="My App",
        target_dir=str(tmp_path),
        project_id="test-project",
        location="us",
        overwrite=True,
    )
    cli_app.app_pull(args)

    pulled_ts = json.loads((local_ts_dir / "find_customer.json").read_text())
    assert pulled_ts["connectorToolset"]["connection"] == "$env_var"
    pulled_mcp = json.loads((local_mcp_dir / "orders_mcp.json").read_text())
    assert pulled_mcp["mcpToolset"]["serverAddress"] == "$env_var"

    pulled_env = json.loads((local_app_dir / "environment.json").read_text())
    assert (
        pulled_env["toolsets"]["Find Customer"]["connectorToolset"][
            "connection"
        ]
        == exported_conn
    )
    assert (
        pulled_env["toolsets"]["Orders MCP"]["mcpToolset"]["serverAddress"]
        == exported_mcp
    )


def test_app_push_with_env_overlays_before_env_var_resolution(
    mock_apps_client: typing.Any,
    tmp_path: typing.Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: typing.Any,
) -> None:
    import json  # noqa: PLC0415

    import yaml  # noqa: PLC0415

    (tmp_path / ".git").mkdir()
    app_dir = tmp_path / "src" / "agent"
    app_dir.mkdir(parents=True)
    source_app_json = app_dir / "app.json"
    source_app_json.write_text(
        json.dumps(
            {
                "displayName": "Base Agent",
                "rootAgent": "root",
                "modelSettings": {"model": "gemini-2.5-flash"},
                "variableDeclarations": [
                    {
                        "name": "enable_auth",
                        "schema": {"type": "BOOLEAN", "default": "$env_var"},
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    dev_dir = tmp_path / "envs" / "dev"
    dev_dir.mkdir(parents=True)
    # Sibling envs/dev/environment.json is auto-discovered when env_file is omitted.
    (dev_dir / "environment.json").write_text(
        json.dumps(
            {
                "app": {
                    "variableDeclarations": [
                        {"name": "enable_auth", "schema": {"default": True}}
                    ]
                }
            }
        ),
        encoding="utf-8",
    )
    (dev_dir / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "gcp": {
                    "project_id": "dev-proj",
                    "location": "europe-west2",
                },
                "app_id": "dev-app-1",
                "app_dir": "src/agent",
                "overrides": {
                    "app.json": {
                        "displayName": "Dev Sandbox",
                        "modelSettings": {"model": "gemini-2.5-pro"},
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("CXAS_ENV", raising=False)

    mock_apps_client.import_app.return_value = _mock_import_lro(
        "projects/dev-proj/locations/europe-west2/apps/dev-app-1", []
    )

    args = argparse.Namespace(
        app_dir=None,
        to=None,
        app_name=None,
        display_name=None,
        env_file=None,
        project_id=None,
        location=None,
        env="dev",
        allow_protected=False,
        dry_run=False,
    )
    cli_app.app_push(args)

    out = capsys.readouterr().out
    assert "Env: dev -> dev-proj/europe-west2/dev-app-1" in out

    zip_bytes = mock_apps_client.import_app.call_args[1]["app_content"]
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        pushed_app = json.loads(zf.read("agent/app.json").decode("utf-8"))

    assert pushed_app["displayName"] == "Dev Sandbox"
    assert pushed_app["modelSettings"]["model"] == "gemini-2.5-pro"
    assert pushed_app["variableDeclarations"][0]["schema"]["default"] is True

    # Tracked working tree remains untouched
    tracked = json.loads(source_app_json.read_text(encoding="utf-8"))
    assert tracked["displayName"] == "Base Agent"
    assert tracked["variableDeclarations"][0]["schema"]["default"] == "$env_var"


def test_app_push_protected_env_blocked_locally_and_dry_run_allowed(
    mock_apps_client: typing.Any,
    tmp_path: typing.Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: typing.Any,
) -> None:
    import json  # noqa: PLC0415

    import yaml  # noqa: PLC0415

    (tmp_path / ".git").mkdir()
    (tmp_path / "app.json").write_text(
        json.dumps({"displayName": "Base", "rootAgent": "root"}),
        encoding="utf-8",
    )
    prod_dir = tmp_path / "envs" / "prod"
    prod_dir.mkdir(parents=True)
    (prod_dir / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "protected": True,
                "locked": True,
                "gcp": {
                    "project_id": "prod-proj",
                    "location": "us",
                },
                "app_id": "prod-app",
                "overrides": {"app.json": {"displayName": "Prod Agent"}},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("CXAS_ENV", raising=False)

    # Dry-run succeeds even on protected env without calling CES
    dry_args = argparse.Namespace(
        app_dir=None,
        to=None,
        app_name=None,
        display_name=None,
        env_file=None,
        project_id=None,
        location=None,
        env="prod",
        allow_protected=False,
        dry_run=True,
    )
    assert cli_app.app_push(dry_args) is None
    dry_out = capsys.readouterr().out
    assert "[DRY RUN]" in dry_out
    assert "Locked    : true" in dry_out
    assert "Prod Agent" in dry_out
    mock_apps_client.import_app.assert_not_called()

    # Mutating push without --allow-protected fails fast
    push_args = argparse.Namespace(
        app_dir=None,
        to=None,
        app_name=None,
        display_name=None,
        env_file=None,
        project_id=None,
        location=None,
        env="prod",
        allow_protected=False,
        dry_run=False,
    )
    with pytest.raises(SystemExit) as excinfo:
        cli_app.app_push(push_args)
    assert excinfo.value.code == 1
    assert "protected env" in capsys.readouterr().err
    mock_apps_client.import_app.assert_not_called()


def test_app_push_fails_on_explicit_to_with_cxas_env(
    mock_apps_client: typing.Any,
    tmp_path: typing.Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: typing.Any,
) -> None:
    import yaml  # noqa: PLC0415

    (tmp_path / ".git").mkdir()
    dev_dir = tmp_path / "envs" / "dev"
    dev_dir.mkdir(parents=True)
    (dev_dir / "config.yaml").write_text(
        yaml.safe_dump(
            {"gcp": {"project_id": "p", "location": "us"}, "app_id": "a"}
        ),
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CXAS_ENV", "dev")

    args = argparse.Namespace(
        app_dir=None,
        to="projects/other/locations/us/apps/other-app",
        app_name=None,
        display_name=None,
        env_file=None,
        project_id=None,
        location=None,
        env=None,
        allow_protected=False,
        dry_run=False,
    )
    with pytest.raises(SystemExit) as excinfo:
        cli_app.app_push(args)
    assert excinfo.value.code == 1
    assert "CXAS_ENV" in capsys.readouterr().err
    mock_apps_client.import_app.assert_not_called()


def test_app_pull_with_env_preserves_overridden_keys(
    mock_apps_client: typing.Any,
    tmp_path: typing.Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: typing.Any,
) -> None:
    import json  # noqa: PLC0415

    import yaml  # noqa: PLC0415

    (tmp_path / ".git").mkdir()
    app_dir = tmp_path / "my_app"
    app_dir.mkdir()
    (app_dir / "app.json").write_text(
        json.dumps(
            {
                "displayName": "Tracked Base",
                "modelSettings": {
                    "model": "gemini-2.5-flash",
                    "temperature": 0.2,
                },
            }
        ),
        encoding="utf-8",
    )
    dev_dir = tmp_path / "envs" / "dev"
    dev_dir.mkdir(parents=True)
    (dev_dir / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "gcp": {
                    "project_id": "dev-proj",
                    "location": "us",
                },
                "app_id": "dev-app",
                "overrides": {
                    "app.json": {
                        "displayName": "Sandbox Name",
                        "modelSettings": {"model": "gemini-2.5-pro"},
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("CXAS_ENV", raising=False)

    # Create zip archive mimicking CES export with sandbox values + temperature edit
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "my_app/app.json",
            json.dumps(
                {
                    "displayName": "Sandbox Name",
                    "modelSettings": {
                        "model": "gemini-2.5-pro",
                        "temperature": 0.7,
                    },
                }
            ),
        )
    export_resp = mock.MagicMock()
    export_resp.app_content = buf.getvalue()
    mock_apps_client.export_app.return_value.result.return_value = export_resp

    args = argparse.Namespace(
        app=None,
        target_dir=str(tmp_path),
        overwrite=False,
        version_id=None,
        app_dir_name=None,
        project_id=None,
        location=None,
        env="dev",
        accept_env_overrides=False,
    )
    cli_app.app_pull(args)

    pulled = json.loads((app_dir / "app.json").read_text(encoding="utf-8"))
    assert pulled["displayName"] == "Tracked Base"
    assert pulled["modelSettings"]["model"] == "gemini-2.5-flash"
    assert pulled["modelSettings"]["temperature"] == 0.7
    assert "Preserved tracked base value(s)" in capsys.readouterr().err

    # With --accept-env-overrides, remote values overwrite local base
    args.accept_env_overrides = True
    cli_app.app_pull(args)
    pulled_accepted = json.loads(
        (app_dir / "app.json").read_text(encoding="utf-8")
    )
    assert pulled_accepted["displayName"] == "Sandbox Name"
    assert pulled_accepted["modelSettings"]["model"] == "gemini-2.5-pro"


def test_app_pull_with_env_defaults_to_env_app_dir(
    mock_apps_client: typing.Any,
    tmp_path: typing.Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: typing.Any,
) -> None:
    """`cxas pull --env dev` (no extract dir flag) lands in the env app_dir.

    Regression: pull defaulted to ``.`` and extracted the export into
    ``./<remote display name>/`` so the tracked app_dir was never seen and
    overridden base values were not preserved.
    """
    import json  # noqa: PLC0415

    import yaml  # noqa: PLC0415

    (tmp_path / ".git").mkdir()
    app_dir = tmp_path / "src" / "agent"
    app_dir.mkdir(parents=True)
    (app_dir / "app.json").write_text(
        json.dumps({"displayName": "Tracked Base", "description": "base"}),
        encoding="utf-8",
    )
    dev_dir = tmp_path / "envs" / "dev"
    dev_dir.mkdir(parents=True)
    (dev_dir / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "gcp": {
                    "project_id": "dev-proj",
                    "location": "us",
                },
                "app_id": "dev-app",
                "app_dir": "src/agent",
                "overrides": {"app.json": {"displayName": "Dev Name"}},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("CXAS_ENV", raising=False)

    # The CES export's top-level folder is the remote display name, which
    # differs from the local app_dir name.
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "Dev Name/app.json",
            json.dumps({"displayName": "Dev Name", "description": "console"}),
        )
    export_resp = mock.MagicMock()
    export_resp.app_content = buf.getvalue()
    mock_apps_client.export_app.return_value.result.return_value = export_resp

    args = main_cli_parser().parse_args(["pull", "--env", "dev"])
    cli_app.app_pull(args)

    pulled = json.loads((app_dir / "app.json").read_text(encoding="utf-8"))
    assert pulled["displayName"] == "Tracked Base"
    assert pulled["description"] == "console"
    assert not (tmp_path / "Dev Name").exists()
    assert "Preserved tracked base value(s)" in capsys.readouterr().err


def test_app_pull_without_env_defaults_to_cwd(
    mock_apps_client: typing.Any,
    tmp_path: typing.Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without an env, pull still extracts into the current directory."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("CXAS_ENV", raising=False)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("My App/app.json", "{}")
    export_resp = mock.MagicMock()
    export_resp.app_content = buf.getvalue()
    mock_apps_client.export_app.return_value.result.return_value = export_resp

    args = main_cli_parser().parse_args(
        ["pull", "projects/p/locations/us/apps/a"]
    )
    cli_app.app_pull(args)

    assert (tmp_path / "My App" / "app.json").is_file()


def main_cli_parser() -> typing.Any:
    from cxas_scrapi.cli.main import get_parser  # noqa: PLC0415

    return get_parser()


def test_cxas_env_conflict_blocks_push_pull_delete_explicit_selectors(
    mock_apps_client: typing.Any,
    tmp_path: typing.Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: typing.Any,
) -> None:
    """CXAS_ENV conflicts with explicit app selectors on push/pull/delete."""
    import yaml  # noqa: PLC0415

    (tmp_path / ".git").mkdir()
    dev_dir = tmp_path / "envs" / "dev"
    dev_dir.mkdir(parents=True)
    (dev_dir / "config.yaml").write_text(
        yaml.safe_dump(
            {"gcp": {"project_id": "p", "location": "us"}, "app_id": "a"}
        ),
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CXAS_ENV", "dev")

    # 1. push with --app-name
    push_app_name_args = main_cli_parser().parse_args(
        ["push", "--app-name", "projects/other/locations/us/apps/other"]
    )
    with pytest.raises(SystemExit) as excinfo:
        cli_app.app_push(push_app_name_args)
    assert excinfo.value.code == 1
    assert "--app-name" in capsys.readouterr().err

    # 2. push with --display-name
    push_display_args = main_cli_parser().parse_args(
        ["push", "--display-name", "Other Display"]
    )
    with pytest.raises(SystemExit) as excinfo:
        cli_app.app_push(push_display_args)
    assert excinfo.value.code == 1
    assert "--display-name" in capsys.readouterr().err

    # 2b. push with --project-id and --location
    push_proj_args = main_cli_parser().parse_args(
        ["push", "--project-id", "prod-proj"]
    )
    with pytest.raises(SystemExit) as excinfo:
        cli_app.app_push(push_proj_args)
    assert excinfo.value.code == 1
    assert "--project-id" in capsys.readouterr().err

    push_loc_args = main_cli_parser().parse_args(
        ["push", "--location", "europe-west2"]
    )
    with pytest.raises(SystemExit) as excinfo:
        cli_app.app_push(push_loc_args)
    assert excinfo.value.code == 1
    assert "--location" in capsys.readouterr().err

    # 2c. push with --to only mentions --to once
    push_to_args = main_cli_parser().parse_args(
        ["push", "--to", "some-other-app"]
    )
    with pytest.raises(SystemExit) as excinfo:
        cli_app.app_push(push_to_args)
    assert excinfo.value.code == 1
    push_to_err = capsys.readouterr().err
    assert push_to_err.count("--to 'some-other-app'") == 1

    # 3. pull with positional app or --project-id
    pull_args = main_cli_parser().parse_args(
        ["pull", "projects/other/locations/us/apps/other"]
    )
    with pytest.raises(SystemExit) as excinfo:
        cli_app.app_pull(pull_args)
    assert excinfo.value.code == 1
    assert "CXAS_ENV" in capsys.readouterr().err

    pull_proj_args = main_cli_parser().parse_args(
        ["pull", "--project-id", "prod-proj"]
    )
    with pytest.raises(SystemExit) as excinfo:
        cli_app.app_pull(pull_proj_args)
    assert excinfo.value.code == 1
    assert "--project-id" in capsys.readouterr().err

    # 4. delete with --app-name, --display-name, and --project-id
    delete_app_args = main_cli_parser().parse_args(
        ["delete", "--app-name", "projects/other/locations/us/apps/other"]
    )
    with pytest.raises(SystemExit) as excinfo:
        cli_app.app_delete(delete_app_args)
    assert excinfo.value.code == 1
    assert "--app-name" in capsys.readouterr().err

    delete_display_args = main_cli_parser().parse_args(
        ["delete", "--display-name", "Other App"]
    )
    with pytest.raises(SystemExit) as excinfo:
        cli_app.app_delete(delete_display_args)
    assert excinfo.value.code == 1
    assert "--display-name" in capsys.readouterr().err

    delete_proj_args = main_cli_parser().parse_args(
        ["delete", "--project-id", "prod-proj"]
    )
    with pytest.raises(SystemExit) as excinfo:
        cli_app.app_delete(delete_proj_args)
    assert excinfo.value.code == 1
    assert "--project-id" in capsys.readouterr().err

    mock_apps_client.import_app.assert_not_called()
    mock_apps_client.export_app.assert_not_called()
    mock_apps_client.delete_app.assert_not_called()


def test_partial_env_inherits_gecx_config_for_push_pull_delete(
    mock_apps_client: typing.Any,
    tmp_path: typing.Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Partial env (app_id only) inherits project_id/location from gecx-config.json."""
    import json  # noqa: PLC0415

    import yaml  # noqa: PLC0415

    (tmp_path / ".git").mkdir()
    app_dir = tmp_path / "agent"
    app_dir.mkdir()
    (app_dir / "app.json").write_text(
        json.dumps({"displayName": "Base", "rootAgent": "root"}),
        encoding="utf-8",
    )
    (tmp_path / "gecx-config.json").write_text(
        json.dumps(
            {
                "gcp_project_id": "cfg-proj",
                "location": "europe-west2",
                "app_dir": "agent",
            }
        ),
        encoding="utf-8",
    )
    partial_dir = tmp_path / "envs" / "partial"
    partial_dir.mkdir(parents=True)
    # Only app_id is declared in the env; project_id/location/app_dir come
    # from gecx-config.json.
    (partial_dir / "config.yaml").write_text(
        yaml.safe_dump({"app_id": "partial-app"}),
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("CXAS_ENV", raising=False)

    expected_app = "projects/cfg-proj/locations/europe-west2/apps/partial-app"

    # Push updates existing app (does NOT call import_as_new_app)
    mock_apps_client.import_app.return_value = _mock_import_lro(
        expected_app, []
    )
    push_args = main_cli_parser().parse_args(["push", "--env", "partial"])
    cli_app.app_push(push_args)
    mock_apps_client.import_app.assert_called_once()
    assert mock_apps_client.import_app.call_args[1]["app_name"] == expected_app
    mock_apps_client.import_as_new_app.assert_not_called()

    # Pull resolves expected_app and extracts into gecx-config app_dir
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("Remote/app.json", json.dumps({"displayName": "Remote"}))
    export_resp = mock.MagicMock()
    export_resp.app_content = buf.getvalue()
    mock_apps_client.export_app.return_value.result.return_value = export_resp
    pull_args = main_cli_parser().parse_args(["pull", "--env", "partial"])
    cli_app.app_pull(pull_args)
    mock_apps_client.export_app.assert_called_once_with(
        app_name=expected_app, app_version=None
    )

    # Delete resolves expected_app
    delete_args = main_cli_parser().parse_args(["delete", "--env", "partial"])
    cli_app.app_delete(delete_args)
    mock_apps_client.delete_app.assert_called_once_with(
        app_name=expected_app, force=False
    )


@pytest.mark.parametrize(
    "base_deployed_app_id",
    [
        "prod-app-123",
        "projects/prod-proj/locations/us/apps/prod-app-123",
    ],
)
def test_display_name_only_env_never_mutates_gecx_config_app(
    base_deployed_app_id: str,
    mock_apps_client: typing.Any,
    tmp_path: typing.Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """display_name-only env ignores gecx-config deployed_app_id on push/pull/delete."""
    import json  # noqa: PLC0415

    import yaml  # noqa: PLC0415

    (tmp_path / ".git").mkdir()
    app_dir = tmp_path / "agent"
    app_dir.mkdir()
    (app_dir / "app.json").write_text(
        json.dumps({"displayName": "Base", "rootAgent": "root"}),
        encoding="utf-8",
    )
    (tmp_path / "gecx-config.json").write_text(
        json.dumps(
            {
                "gcp_project_id": "prod-proj",
                "location": "us",
                "deployed_app_id": base_deployed_app_id,
                "app_dir": "agent",
            }
        ),
        encoding="utf-8",
    )
    local_dir = tmp_path / "envs" / ".local"
    local_dir.mkdir(parents=True)
    (local_dir / "alice.yaml").write_text(
        yaml.safe_dump(
            {
                "gcp": {"project_id": "dev-proj", "location": "us"},
                "display_name": "DA - Alice v2",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("CXAS_ENV", raising=False)

    alice_app = mock.MagicMock()
    alice_app.name = "projects/dev-proj/locations/us/apps/alice-resolved"
    alice_app.display_name = "DA - Alice v2"
    mock_apps_client.get_app_by_display_name.return_value = alice_app
    mock_apps_client.import_app.return_value = _mock_import_lro(
        alice_app.name, []
    )

    # 1. Push resolves "DA - Alice v2" by display name, never prod-app-123
    push_args = main_cli_parser().parse_args(["push", "--env", "alice"])
    cli_app.app_push(push_args)
    mock_apps_client.get_app_by_display_name.assert_called_with("DA - Alice v2")
    assert (
        mock_apps_client.import_app.call_args[1]["app_name"] == alice_app.name
    )

    # 2. Pull resolves "DA - Alice v2" by display name, never prod-app-123
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("Remote/app.json", json.dumps({"displayName": "Remote"}))
    export_resp = mock.MagicMock()
    export_resp.app_content = buf.getvalue()
    mock_apps_client.export_app.return_value.result.return_value = export_resp
    pull_args = main_cli_parser().parse_args(["pull", "--env", "alice"])
    cli_app.app_pull(pull_args)
    mock_apps_client.export_app.assert_called_once_with(
        app_name=alice_app.name, app_version=None
    )

    # 3. Delete resolves "DA - Alice v2" by display name, never prod-app-123
    delete_args = main_cli_parser().parse_args(["delete", "--env", "alice"])
    cli_app.app_delete(delete_args)
    mock_apps_client.delete_app.assert_called_once_with(
        app_name=alice_app.name, force=False
    )


def test_app_pull_overwrite_raw_core_guard_pre_and_post_export(
    mock_apps_client: typing.Any,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    core = make_raw_core_dir(tmp_path, with_token=True)
    app, p = "projects/p/locations/us/apps/a1", main_cli_parser()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("core/app.json", '{"displayName": "Exported Core"}')
    res = mock.MagicMock(app_content=buf.getvalue())
    mock_apps_client.export_app.return_value.result.return_value = res

    def _pull(*extra: str) -> None:
        cli_app.app_pull(
            p.parse_args(["pull", app, "--target-dir", str(tmp_path), *extra])
        )

    for extra in (("--app-dir-name", "core", "--overwrite"), ("--overwrite",)):
        with pytest.raises(SystemExit) as exc:
            _pull(*extra)
        err = capsys.readouterr().err
        assert (exc.value.code, "cxas pull --overwrite" in err) == (1, True)
    assert mock_apps_client.export_app.call_count == 1
    app_j = core / "app.json"
    assert json.loads(app_j.read_text()) == {"displayName": "Core App"}
    assert (core / "global_instruction.txt").is_file()
    _pull("--app-dir-name", "core")
    _pull("--overwrite", "--force")
    assert json.loads(app_j.read_text()) == {"displayName": "Exported Core"}
    (core / BUILD_MARKER_FILE).write_text("compiled\n", "utf-8")
    _pull("--app-dir-name", "core", "--overwrite")
    assert mock_apps_client.export_app.call_count == 4


def test_app_push_patch_raw_core_guard_and_distribution_dispatch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    core = make_raw_core_dir(tmp_path, with_token=True)
    monkeypatch.setenv(ENV_EXPERIMENTAL_PROFILES, "1")
    app, p = "projects/p/locations/us/apps/a1", main_cli_parser()

    def _forbid(*_a: typing.Any, **_kw: typing.Any) -> typing.Any:
        raise AssertionError("No API or lock calls before guard")

    for name in ("Apps", "fetch_existing_app_state", "atomic_push_lock"):
        monkeypatch.setattr(cli_app, name, _forbid)
    base = ["push", "--patch", "--app-dir", str(core), "--to", app]
    c2 = "--sync-deployments cannot be combined with --patch"
    for extra, exp in (([], "cxas push --patch"), (["--sync-deployments"], c2)):
        with pytest.raises(SystemExit) as exc:
            cli_app.app_push(p.parse_args([*base, *extra]))
        assert (exc.value.code, exp in capsys.readouterr().err) == (1, True)
    patch_fn = "cxas_scrapi.cli.hot_patch_cli.run_hot_patch_cli"
    with mock.patch(patch_fn, return_value=app) as m_run:
        argv = [*base, "--dry-run", "--force"]
        assert cli_app.app_push(p.parse_args(argv)) == app
    m_run.assert_called_once()
    dist = tmp_path / "dist"
    dist.mkdir()
    br = {"brand_alpha": ("dep-d", "dep-v")}
    write_dist_env(tmp_path, "dev", br, draft=None, proj="demo")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("CXAS_ENV", raising=False)
    seen: list[tuple[typing.Any, typing.Any, dict[str, typing.Any]]] = []
    target_attr = "_dispatch_distribution_sync_push"
    monkeypatch.setattr(
        cli_app, target_attr, lambda a, pe, **kw: seen.append((a, pe, kw))
    )
    argv = [
        "push",
        "--env",
        "dev",
        "--app-dir",
        str(dist),
        "--sync-deployments",
    ]
    assert cli_app.app_push(p.parse_args(argv)) is None
    assert len(seen) == 1
    assert seen[0][0].sync_deployments is True
    assert (seen[0][1].env.name, seen[0][1].app_dir) == ("dev", str(dist))
    assert seen[0][2] == {
        "explicit_project_id": None,
        "explicit_location": None,
    }


@pytest.mark.parametrize(
    "extra",
    [
        ["--to", "projects/demo/locations/us/apps/override"],
        ["--app-name", "projects/demo/locations/us/apps/override"],
        ["--display-name", "Override"],
        ["--lint"],
    ],
)
def test_app_push_distribution_sync_rejects_conflicting_flags(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    extra: list[str],
) -> None:
    dist = tmp_path / "dist"
    dist.mkdir()
    br = {"brand_alpha": ("dep-d", "dep-v")}
    write_dist_env(tmp_path, "dev", br, draft=None)
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("CXAS_ENV", raising=False)
    monkeypatch.setenv(ENV_EXPERIMENTAL_PROFILES, "1")
    seen: list[typing.Any] = []
    target_attr = "_dispatch_distribution_sync_push"
    monkeypatch.setattr(
        cli_app, target_attr, lambda a, _pe, **_kw: seen.append(a)
    )
    argv = ["push", "--env", "dev", "--app-dir", str(dist)]
    with pytest.raises(SystemExit) as exc:
        cli_app.app_push(
            main_cli_parser().parse_args([*argv, "--sync-deployments", *extra])
        )
    err = capsys.readouterr().err
    assert (exc.value.code, seen, "--sync-deployments" in err) == (1, [], True)


def test_app_pull_overwrite_target_dir_raw_core_and_branch_order(
    mock_apps_client: typing.Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    core = make_raw_core_dir(tmp_path, with_token=True)
    app, p = "projects/p/locations/us/apps/a1", main_cli_parser()

    def _zip(entry: str) -> bytes:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr(entry, '{"displayName": "Exported"}')
        return buf.getvalue()

    mock_apps_client.export_app.return_value.result.return_value = (
        mock.MagicMock(app_content=_zip("RemoteApp/app.json"))
    )
    with pytest.raises(SystemExit) as exc1:
        cli_app.app_pull(
            p.parse_args(
                ["pull", app, "--target-dir", str(core), "--overwrite"]
            )
        )
    assert exc1.value.code == 1
    assert "cxas pull --overwrite" in capsys.readouterr().err
    mock_apps_client.export_app.assert_not_called()
    assert not (core / "RemoteApp").exists()

    mock_apps_client.export_app.return_value.result.return_value = (
        mock.MagicMock(app_content=_zip("core/app.json"))
    )
    m_checkout = mock.MagicMock()
    monkeypatch.setattr(
        cli_app, "_validate_pull_branch", lambda *_a, **_kw: str(tmp_path)
    )
    monkeypatch.setattr(cli_app, "_checkout_pull_branch", m_checkout)
    with pytest.raises(SystemExit) as exc2:
        cli_app.app_pull(
            p.parse_args(
                [
                    "pull",
                    app,
                    "--target-dir",
                    str(tmp_path),
                    "--overwrite",
                    "--branch",
                    "pull-br",
                ]
            )
        )
    assert exc2.value.code == 1
    m_checkout.assert_not_called()
