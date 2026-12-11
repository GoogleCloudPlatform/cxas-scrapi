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

"""Unit tests for cxas_scrapi.collab.snapshot_testing."""

from __future__ import annotations

import datetime
from types import SimpleNamespace
from unittest import mock

import pytest

from cxas_scrapi.collab import snapshot_testing as st

APP_NAME = "projects/p/locations/us/apps/a"


def test_freeze_snapshot_creates_version_and_updates_deployment() -> None:
    expected_dep = st.snapshot_deployment_id("alice@example.com", run_id="")
    expected_slug = st._slug("alice@example.com")
    versions = mock.MagicMock()
    versions.create_version.return_value = SimpleNamespace(
        name=f"{APP_NAME}/versions/v-123",
        display_name=f"test-snapshot-20261124-120000-{expected_slug}",
    )
    versions.list_versions.return_value = []
    deployments = mock.MagicMock()
    deployments.get_deployment.return_value = SimpleNamespace(
        name=f"{APP_NAME}/deployments/{expected_dep}"
    )
    deployments.update_deployment.return_value = SimpleNamespace(
        name=f"{APP_NAME}/deployments/{expected_dep}"
    )

    info = st.freeze_snapshot_info(
        APP_NAME,
        label="pr-42",
        user="alice@example.com",
        versions=versions,
        deployments=deployments,
        keep=None,
        run_id="",
    )
    assert info.version_id == "v-123"
    assert info.deployment_id == expected_dep
    assert info.created_deployment is False
    deployments.update_deployment.assert_called_once()


def test_begin_run_rejects_label_without_snapshot() -> None:
    with pytest.raises(
        ValueError, match="--snapshot-label requires --snapshot"
    ):
        st.begin_run(APP_NAME, snapshot=False, label="bad")


def test_run_context_warns_on_mixed_versions_for_live_draft() -> None:
    now = datetime.datetime.now(datetime.timezone.utc)
    changelogs = mock.MagicMock()
    changelogs.list_changelogs.return_value = [
        SimpleNamespace(
            sequence_number=5,
            resource=f"{APP_NAME}/agents/root",
            resource_type="AGENT",
            action="UPDATE",
            description="Edited prompt",
            create_time=now,
        )
    ]

    ctx = st.RunContext(
        app_name=APP_NAME,
        started_at=(now - datetime.timedelta(seconds=10)).isoformat(),
        changelog_seq_start=4,
        _changelogs=changelogs,
    )
    ctx.mark_ran("simulation")
    stamp = ctx.finish()
    assert stamp["possible_mixed_versions"] is True
    assert "may mix versions" in (stamp["warning"] or "")


def test_run_context_goldens_only_gets_pinned_info_not_warning() -> None:
    now = datetime.datetime.now(datetime.timezone.utc)
    changelogs = mock.MagicMock()
    changelogs.list_changelogs.return_value = [
        SimpleNamespace(
            sequence_number=5,
            resource=f"{APP_NAME}/agents/root",
            resource_type="AGENT",
            action="UPDATE",
            description="Edited prompt",
            create_time=now,
        )
    ]
    ctx = st.RunContext(
        app_name=APP_NAME,
        started_at=(now - datetime.timedelta(seconds=10)).isoformat(),
        changelog_seq_start=4,
        _changelogs=changelogs,
    )
    ctx.mark_ran("golden")
    stamp = ctx.finish()
    assert stamp["possible_mixed_versions"] is False
    assert stamp["warning"] is None
    assert "pinned by the platform" in (stamp["info"] or "")


def test_freeze_snapshot_prunes_before_create_version_at_cap() -> None:
    """Pruning runs BEFORE create_version so apps at CES's 200-version cap succeed."""
    cap = 3
    slug = st._slug("alice@example.com")
    dep_id = st.snapshot_deployment_id("alice@example.com", run_id="")
    existing_versions = [
        SimpleNamespace(
            name=f"{APP_NAME}/versions/v1",
            display_name=f"test-snapshot-20261124-100000-{slug}",
            create_time=datetime.datetime(
                2026, 11, 24, 10, 0, 0, tzinfo=datetime.timezone.utc
            ),
        ),
        SimpleNamespace(
            name=f"{APP_NAME}/versions/v2",
            display_name=f"test-snapshot-20261124-110000-{slug}",
            create_time=datetime.datetime(
                2026, 11, 24, 11, 0, 0, tzinfo=datetime.timezone.utc
            ),
        ),
        SimpleNamespace(
            name=f"{APP_NAME}/versions/v3",
            display_name=f"test-snapshot-20261124-120000-{slug}",
            create_time=datetime.datetime(
                2026, 11, 24, 12, 0, 0, tzinfo=datetime.timezone.utc
            ),
        ),
    ]
    call_order: list[str] = []

    versions = mock.MagicMock()
    versions.list_versions.side_effect = lambda: list(existing_versions)

    def _delete_version(version_id: str) -> None:
        call_order.append(f"delete:{version_id}")
        existing_versions[:] = [
            v
            for v in existing_versions
            if v.name != version_id and not v.name.endswith(f"/{version_id}")
        ]

    def _create_version(display_name: str, description: str) -> SimpleNamespace:
        call_order.append("create")
        if len(existing_versions) >= cap:
            raise RuntimeError("200-version cap exceeded")
        new_ver = SimpleNamespace(
            name=f"{APP_NAME}/versions/v4",
            display_name=display_name,
            description=description,
            create_time=datetime.datetime(
                2026, 11, 24, 13, 0, 0, tzinfo=datetime.timezone.utc
            ),
        )
        existing_versions.append(new_ver)
        return new_ver

    versions.delete_version.side_effect = _delete_version
    versions.create_version.side_effect = _create_version

    deployments = mock.MagicMock()
    deployments.get_deployment.return_value = SimpleNamespace(
        name=f"{APP_NAME}/deployments/{dep_id}",
        app_version=f"{APP_NAME}/versions/v3",
    )
    deployments.update_deployment.return_value = SimpleNamespace(
        name=f"{APP_NAME}/deployments/{dep_id}",
        app_version=f"{APP_NAME}/versions/v4",
    )

    info = st.freeze_snapshot_info(
        APP_NAME,
        user="alice@example.com",
        versions=versions,
        deployments=deployments,
        keep=3,
        run_id="",
    )
    assert info.version_id == "v4"
    assert call_order[0].startswith("delete:")
    assert "create" in call_order
    assert call_order.index("create") > 0
    assert f"{APP_NAME}/versions/v1" in info.pruned_versions


def test_freeze_snapshot_locked_app_raises_actionable_error() -> None:
    """CreateAppVersion failure on locked app surfaces an actionable RuntimeError."""
    from google.api_core import exceptions as gexc  # noqa: PLC0415

    versions = mock.MagicMock()
    versions.list_versions.return_value = []
    versions.create_version.side_effect = gexc.FailedPrecondition(
        "App is locked and cannot create version"
    )
    deployments = mock.MagicMock()
    deployments.get_deployment.side_effect = gexc.NotFound("not found")

    with pytest.raises(RuntimeError, match="CreateAppVersion"):
        st.freeze_snapshot_info(
            APP_NAME,
            user="alice@example.com",
            versions=versions,
            deployments=deployments,
            keep=5,
        )


def test_slug_disambiguates_same_local_part_across_domains() -> None:
    dep_a = st.snapshot_deployment_id("alice@alpha.com", run_id="")
    dep_b = st.snapshot_deployment_id("alice@beta.com", run_id="")
    assert dep_a != dep_b
    ver_a = st.snapshot_version_display_name(
        "alice@alpha.com",
        now=datetime.datetime(
            2026, 1, 1, 0, 0, 0, tzinfo=datetime.timezone.utc
        ),
    )
    ver_b = st.snapshot_version_display_name(
        "alice@beta.com",
        now=datetime.datetime(
            2026, 1, 1, 0, 0, 0, tzinfo=datetime.timezone.utc
        ),
    )
    assert ver_a != ver_b


def test_ci_env_isolates_snapshot_deployment_per_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GITHUB_RUN_ID", "1001")
    dep_1 = st.snapshot_deployment_id("ci@example.com")
    monkeypatch.setenv("GITHUB_RUN_ID", "1002")
    dep_2 = st.snapshot_deployment_id("ci@example.com")
    assert dep_1 != dep_2
    assert len(dep_1) <= 63
    assert len(dep_2) <= 63


def test_prune_snapshot_versions_rejects_negative_keep() -> None:
    versions = mock.MagicMock()
    with pytest.raises(ValueError, match="non-negative"):
        st.prune_snapshot_versions(versions, user="alice@example.com", keep=-1)


def test_run_context_pinned_version_set_for_non_snapshot_deployment() -> None:
    ctx = st.RunContext(
        app_name=APP_NAME,
        frozen=False,
        app_version=f"{APP_NAME}/versions/v7",
        deployment_id="staging",
    )
    assert ctx.pinned_version == f"{APP_NAME}/versions/v7"


def test_pinned_app_version_sets_contextvar_for_grpc_and_rest() -> None:
    from cxas_scrapi.core.evaluations import (  # noqa: PLC0415
        _PINNED_APP_VERSION,
        Evaluations,
    )

    assert _PINNED_APP_VERSION.get() is None
    with st.pinned_app_version(f"{APP_NAME}/versions/v9"):
        assert _PINNED_APP_VERSION.get() == f"{APP_NAME}/versions/v9"
        # Verify REST path picks up the pinned version too.
        evals = Evaluations.__new__(Evaluations)
        evals.app_name = APP_NAME
        fake_session = mock.MagicMock()
        fake_session.post.return_value.json.return_value = {"name": "op/1"}
        evals._get_rest_session = lambda: fake_session  # type: ignore[method-assign]
        evals._get_rest_base_url = lambda: "https://ces.googleapis.com"  # type: ignore[method-assign]
        evals._get_rest_headers = lambda: {}  # type: ignore[method-assign]
        evals.run_evaluation_rest(evaluations=[f"{APP_NAME}/evaluations/e1"])
        posted = fake_session.post.call_args.kwargs["json"]
        assert posted["appVersion"] == f"{APP_NAME}/versions/v9"
    assert _PINNED_APP_VERSION.get() is None


def test_parse_iso_handles_z_and_naive_timestamps() -> None:
    dt_z = st._parse_iso("2026-11-24T12:00:00Z")
    dt_naive = st._parse_iso("2026-11-24T12:00:00")
    assert dt_z is not None
    assert dt_z.tzinfo == datetime.timezone.utc
    assert dt_naive is not None
    assert dt_naive.tzinfo == datetime.timezone.utc
    assert dt_z == dt_naive
