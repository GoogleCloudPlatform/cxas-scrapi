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

"""Tests for `deployments/*.yaml` pull/push sync and distribution sync."""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import json
import zipfile
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, patch

import pytest
import yaml
from google.cloud.ces_v1beta import types
from google.protobuf import json_format

from cxas_scrapi.cli import app as cli_app
from cxas_scrapi.cli import archive_verify as av
from cxas_scrapi.cli import distribution_sync_cli as ds_cli
from cxas_scrapi.cli.main import get_parser
from cxas_scrapi.cli.push_common import PushEnvContext
from cxas_scrapi.collab.metadata import decode_cxas_keys
from cxas_scrapi.core import contracts as cc
from cxas_scrapi.core import deployment_sync as ds
from cxas_scrapi.core.deployments import Deployments
from cxas_scrapi.core.packaging import package_app_archive
from cxas_scrapi.utils.envs import load_env
from cxas_scrapi.utils.feature_flags import ENV_EXPERIMENTAL_PROFILES
from tests.cxas_scrapi.cli import cli_helpers as ch

if TYPE_CHECKING:
    from pathlib import Path

_APP = "projects/p/locations/us/apps/a1"
_CLI = "cxas_scrapi.cli.distribution_sync_cli"
_CORE = "cxas_scrapi.core.deployment_sync"
_SLUGS = ("digital-app", "voice-telephony")
_DRAFT_V = ("-", "versions/-", "/versions/-", f"{_APP}/versions/-")
_BAD_V = (*_DRAFT_V, "", "projects/o/locations/us/apps/x/versions/v1")


class _Deps:
    def __init__(self, app: str, init: list[Any] | None = None) -> None:
        self.app_name, self._d = app, list(init or [])
        self.created: list[dict[str, Any]] = []
        self.updated: list[tuple[str, dict[str, Any]]] = []

    def list_deployments(self) -> list[Any]:
        return list(self._d)

    def create_deployment(self, **kw: Any) -> types.Deployment:
        self.created.append(dict(kw))
        did = kw["deployment_id"]
        return types.Deployment(name=f"{self.app_name}/deployments/{did}")

    def update_deployment(self, did: str, **kw: Any) -> types.Deployment:
        self.updated.append((did, dict(kw)))
        return types.Deployment(name=f"{self.app_name}/deployments/{did}")


class _Vers:
    def __init__(self, app: str, ret: list[str] | None = None) -> None:
        self.app_name, self._ret, self.calls = app, ret, []

    def create_version(
        self, display_name: str = "", description: str = ""
    ) -> types.AppVersion:
        i = len(self.calls) + 1
        self.calls.append((display_name, description))
        n = self._ret[i - 1] if self._ret else f"{self.app_name}/versions/v{i}"
        return types.AppVersion(name=n, display_name=display_name)


def _exp(v1: str, p1: int, v2: str, p2: int) -> dict[str, Any]:
    ta = [
        {"appVersion": v1, "trafficPercentage": p1},
        {"appVersion": v2, "trafficPercentage": p2},
    ]
    return {"versionRelease": {"state": "RUNNING", "trafficAllocations": ta}}


def _dep(app: str = _APP, did: str = "web-prod") -> types.Deployment:
    v1, v2 = f"{app}/versions/v1", f"{app}/versions/v2"
    ww = {"modality": "CHAT_ONLY", "theme": "DARK", "webWidgetTitle": "Chat"}
    cp = {"channelType": "WEB_UI", "disableDtmf": True, "webWidgetConfig": ww}
    cp |= {
        "disableBargeInControl": False,
        "noiseSuppressionLevel": "high",
        "personaProperty": {"persona": "CONCISE"},
    }
    raw = {"name": f"{app}/deployments/{did}", "displayName": "Web Production"}
    raw |= {"appVersion": v1, "etag": 'W/"a"', "channelProfile": cp}
    ts = "2023-11-14T22:13:20Z"
    raw |= {"createTime": ts, "updateTime": ts}
    raw["experimentConfig"] = _exp(v1, 80, v2, 20)
    return types.Deployment(json_format.ParseDict(raw, types.Deployment()._pb))


def _real(app: str, init: list[types.Deployment]) -> Deployments:
    with patch.object(Deployments, "__init__", return_value=None):
        c = Deployments(app)
    c.app_name, c.creds, c.client = app, None, MagicMock()
    c.client.list_deployments.return_value = init
    return c


def _w(root: Path, name: str, doc: dict[str, Any] | str) -> Path:
    p = root / "deployments" / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(doc if isinstance(doc, str) else yaml.safe_dump(doc), "utf-8")
    return p


def _mem(
    p: Path, key: str, did: str, ch: str, mod: str, data: bytes | None = None
) -> ds.DistributionMemberArtifact:
    if data is not None:
        p.write_bytes(data)
    sha = hashlib.sha256(p.read_bytes()).hexdigest()
    return ds.DistributionMemberArtifact(key, did, ch, mod, p, sha)


def _art(
    out: Path,
    zn: str,
    prof: str,
    *,
    env: str = "dev",
    ch: str | None = None,
    did: str | None = None,
    deps: tuple[str, ...] = _SLUGS,
    mans: tuple[tuple[str, str, str], ...] = (),
) -> Path:
    zp, dedup = out / zn, len(deps) > 1
    zp.parent.mkdir(parents=True, exist_ok=True)
    m = cc.MemberSpec(
        profile_id=prof, environment=env, channel=ch, deployment_id=did
    )
    bm = cc.BuildManifest(m, deduped=dedup, artifact_path=zn, deployments=deps)
    with zipfile.ZipFile(zp, "w") as zf:
        zf.writestr("app.json", json.dumps({"displayName": prof}))
        zf.writestr(cc.BUILD_MANIFEST_FILENAME, bm.to_json())
    sha = hashlib.sha256(zp.read_bytes()).hexdigest()
    dp = cc.artifact_descriptor_path(zp)
    cc.ArtifactDescriptor(zip_sha256=sha, member=m).save_json(dp)
    bkw = {"deduped": dedup, "bundle_sha256": sha, "artifact_path": zn}
    for slug, mch, mdid in mans:
        mp = out / prof / slug / cc.BUILD_MANIFEST_FILENAME
        mk = {"profile_id": prof, "environment": env, "channel": mch}
        mm = cc.MemberSpec(**mk, deployment_id=mdid)
        cc.BuildManifest(mm, deployments=deps, **bkw).save_json(mp)
    return zp


def _split_zips(
    dist: Path,
    brand: str,
    specs: tuple[tuple[str, str, str], ...],
    env: str = "dev",
) -> dict[str, Path]:
    out = {}
    for s, c, d in specs:
        kw = {"env": env, "ch": c, "did": d, "deps": (s,), "mans": ((s, c, d),)}
        out[s] = _art(dist, f"{brand}-{s}.zip", brand, **kw)
    return out


def _env(
    tmp: Path,
    name: str,
    brands: dict[str, tuple[str, str]],
    draft: str | None = "digital_app",
    **extra: Any,
) -> Any:
    ch.write_dist_env(
        tmp / "proj", name, brands, draft=draft, extra=extra or None
    )
    env = load_env(name, project_root=tmp / "proj")
    assert env is not None
    return env


def _ns(**kw: Any) -> argparse.Namespace:
    d = {"allow_protected": False, "with_lock": False, "overwrite": True}
    return argparse.Namespace(**(d | {"on_console_diff": "overwrite"} | kw))


def _ctx(env: Any, dist: Path) -> PushEnvContext:
    return PushEnvContext(
        env, None, None, None, None, str(dist), None, False, False
    )


def _run(
    ms: list[ds.DistributionMemberArtifact],
    deps: _Deps | None = None,
    versions_client: _Vers | None = None,
    **k: Any,
) -> tuple[ds.BrandDeploymentSyncResult, Any, _Vers, _Deps]:
    a = ch.RecordingAppsClient(imported_app_name=_APP)
    v, d = versions_client or _Vers(_APP), deps or _Deps(_APP)
    by_sha = {m.zip_sha256: m.zip_path.read_bytes() for m in ms}

    def _up(data: bytes, ow: bool) -> str | None:
        st = "OVERWRITE" if ow else None
        op = a.import_app(app_name=_APP, app_content=data, conflict_strategy=st)
        return op.result().name

    kw = {"versions_client": v, "deployments_client": d, "upload_bytes_fn": _up}
    res = ds.sync_distribution_brand(
        "b", _APP, ms, content_by_sha=by_sha, **kw, **k
    )
    return res, a, v, d


class _StatefulApps:
    def __init__(
        self, name: str, meta: dict[str, str], locked: bool = True, **kw: Any
    ) -> None:
        self.creds, self.client, self._seq = object(), self, 0
        self.app = types.App(
            name=name, metadata=dict(meta), locked=locked, etag="e0"
        )
        self.warnings = list(kw.get("warnings") or [])
        self.uploaded_zips: list[bytes] = []
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.lock_events: list[bool] = []

    def get_app(self, app_name: str) -> types.App:
        a = self.app
        assert app_name == a.name
        return types.App(
            name=a.name, metadata=dict(a.metadata), locked=a.locked, etag=a.etag
        )

    def update_app(self, *, request: types.UpdateAppRequest) -> types.App:
        assert not request.app.etag or request.app.etag == self.app.etag
        paths = set(request.update_mask.paths)
        if "metadata" in paths:
            self.app.metadata = dict(request.app.metadata)
        if "locked" in paths:
            self.app.locked = bool(request.app.locked)
            self.lock_events.append(self.app.locked)
        self._seq += 1
        self.app.etag = f"e{self._seq}"
        return self.get_app(self.app.name)

    def import_app(
        self, *, app_name: str, app_content: bytes, **kw: Any
    ) -> Any:
        assert app_name == self.app.name
        assert kw.get("ignore_app_lock") or not self.app.locked
        self.uploaded_zips.append(app_content)
        self.calls.append(
            ("import_app", {"conflict_strategy": kw.get("conflict_strategy")})
        )
        self.app.metadata, self.app.locked = {}, False
        self._seq += 1
        self.app.etag = f"e{self._seq}"
        resp = MagicMock(warnings=list(self.warnings))
        resp.name = app_name
        return MagicMock(result=MagicMock(return_value=resp))


@contextlib.contextmanager
def _patch_real_dist(apps: Any, vers: Any, deps: Any, rec: Any = None) -> Any:
    with (
        patch(f"{_CLI}.Apps", return_value=apps) as m_apps,
        patch(f"{_CLI}.Versions", return_value=vers),
        patch(f"{_CLI}.Deployments", return_value=deps),
        patch(f"{_CLI}.current_user", return_value="ci-bot"),
        patch(f"{_CLI}.record_last_push", side_effect=rec) as m_rec,
    ):
        yield m_apps, m_rec


@contextlib.contextmanager
def _patch_dist_cli(apps: Any, vers: Any, deps: Any, st: Any) -> Any:
    store = MagicMock()

    def _upd(fn: Any, **_kw: Any) -> dict[str, Any]:
        cur: dict[str, Any] = {}
        res = fn(cur)
        assert res is None or isinstance(res, dict)
        return cur if res is None else res

    store.update.side_effect = _upd
    with (
        _patch_real_dist(apps, vers, deps) as (_, mr),
        patch(f"{_CLI}.fetch_existing_app_state", return_value=st),
        patch(f"{_CLI}.AppMetadataStore", return_value=store),
        patch(f"{_CLI}.enforce_push_gates") as mg,
        patch(f"{_CLI}.atomic_push_lock") as ml,
    ):
        yield mg, ml, mr, store


@pytest.mark.parametrize("existing", [True, False])
def test_sync_channel_profile_settings(tmp_path: Path, existing: bool) -> None:
    d = _dep()
    d.experiment_config = types.ExperimentConfig()
    d.channel_profile.profile_id = "helpdesk"
    sec = d.channel_profile.web_widget_config.security_settings
    sec.enable_origin_check = True
    sec.allowed_origins.append("https://support.example")
    ds.export_deployments_to_dir(_Deps(_APP, [d]), tmp_path)
    cli = _real(_APP, [d] if existing else [])
    ds.sync_deployments_from_dir(cli, tmp_path)
    c = cli.client
    req = (c.update_deployment if existing else c.create_deployment).call_args
    cp = req.kwargs["request"].deployment.channel_profile
    got = (cp.web_widget_config.security_settings, cp.profile_id)
    assert got == (sec, "helpdesk")
    if existing:
        paths = req.kwargs["request"].update_mask.paths
        assert "channel_profile.profile_id" in paths
        assert "channel_profile.web_widget_config.security_settings" in paths


def test_build_metadata_classification_and_unknown_keys(tmp_path: Path) -> None:
    meta = {"profileId": "b", "channel": "DIGITAL_APP"}
    meta["channelProfile"] = {"channelType": "WEB_UI"}
    d = {"deploymentId": "w", "displayName": "W"}
    wb = {**d, "appVersion": "v1"}
    _w(tmp_path / "m", "item.yaml", meta)
    res_m = ds.sync_deployments_from_dir(_Deps(_APP), tmp_path / "m")
    assert res_m == {"created": [], "updated": [], "skipped": ["item.yaml"]}
    _w(tmp_path / "ok", "item.yaml", wb)
    res_ok = ds.sync_deployments_from_dir(_Deps(_APP), tmp_path / "ok")
    assert res_ok == {"created": ["w"], "updated": [], "skipped": []}
    ec, pp = _exp("v1", 50, "v2", 50), {"persona": "CONCISE", "extra": 1}
    pb = {"profileId": "b", "displayName": "W"}
    bad = (
        ({**wb, "profileId": "b"}, "profileId"),
        ({**pb, "appVersion": "v1"}, "profileId"),
        ({**pb, "experimentConfig": ec}, "profileId"),
        ({**d, "appVersoin": "v1"}, "appVersoin"),
        ({**d, "app_version": "v1"}, "app_version"),
        ({**wb, "channelProfile": {"disableDTMF": True}}, "disableDTMF"),
        ({**wb, "channelProfile": {"personaProperty": pp}}, "extra"),
    )
    for i, (doc, match) in enumerate(bad):
        root, cli = tmp_path / f"bad_{i}", _Deps(_APP)
        _w(root, "item.yaml", doc)
        with pytest.raises(ValueError, match=match):
            ds.validate_deployments_dir(root)
        with pytest.raises(ValueError, match=match):
            ds.sync_deployments_from_dir(cli, root)
        assert (cli.created, cli.updated) == ([], [])


def test_export_strips_volatile_preserves_metadata_and_guards(
    tmp_path: Path,
) -> None:
    root = tmp_path / "app"
    meta = _w(root, "digital-app.yaml", "profileId: b\nchannel: DIGITAL_APP\n")
    v = types.Deployment(
        name=f"{_APP}/deployments/voice-prod",
        display_name="V",
        app_version=f"{_APP}/versions/v2",
    )
    cli = _Deps(_APP, [_dep(_APP, "web-prod"), v])
    names = [p.name for p in ds.export_deployments_to_dir(cli, root)]
    assert names == ["voice-prod.yaml", "web-prod.yaml"]
    assert meta.read_text("utf-8") == "profileId: b\nchannel: DIGITAL_APP\n"
    doc = yaml.safe_load((root / "deployments/web-prod.yaml").read_text())
    cp = doc["channelProfile"]
    got = (doc["deploymentId"], doc["displayName"], doc["appVersion"])
    assert got == ("web-prod", "Web Production", f"{_APP}/versions/v1")
    assert cp["webWidgetConfig"]["theme"] == "DARK"
    assert cp["personaProperty"] == {"persona": "CONCISE"}
    assert not ({"name", "createTime", "updateTime", "etag"} & doc.keys())
    bad_d = f"{_APP}/deployments/../../esc"
    with pytest.raises(ValueError, match="invalid deploymentId"):
        ds.export_deployments_to_dir(
            _Deps(_APP, [types.Deployment(name=bad_d)]), root
        )
    out = tmp_path / "outside.yaml"
    out.write_text("deploymentId: s\n", "utf-8")
    (root / "deployments/s.yaml").symlink_to(out)
    with pytest.raises(ValueError, match="Symlinks are not permitted"):
        ds.export_deployments_to_dir(cli, root)


def test_sync_create_update_skip_and_false_channel_roundtrip(
    tmp_path: Path,
) -> None:
    root = tmp_path / "app"
    _w(root, "digital-app.yaml", "profileId: b\nchannel: DIGITAL_APP\n")
    web_y = (
        "deploymentId: web-prod\ndisplayName: Web v2\nappVersion: v2\n"
        "channelProfile:\n  channelType: WEB_UI\n  disableDtmf: true\n"
        "  disableBargeInControl: true\n  noiseSuppressionLevel: moderate\n"
        "  personaProperty: {persona: CHATTY}\n"
        "  webWidgetConfig: {modality: CHAT_AND_VOICE, theme: LIGHT, webWidgetTitle: Help}\n"
    )
    _w(root, "web-prod.yaml", web_y)
    v_cp = {"channelType": "GOOGLE_TELEPHONY_PLATFORM", "disableDtmf": False}
    v_doc = {
        "deploymentId": "voice-canary",
        "displayName": "V",
        "appVersion": "v1",
        "channelProfile": v_cp,
        "experimentConfig": _exp("v1", 90, "v2", 10),
    }
    _w(root, "voice-canary.yml", v_doc)
    cli = _Deps(_APP, [_dep(_APP, "web-prod")])
    assert ds.sync_deployments_from_dir(cli, root) == {
        "created": ["voice-canary"],
        "updated": ["web-prod"],
        "skipped": ["digital-app.yaml"],
    }
    exp_u = {
        "display_name": "Web v2",
        "app_version": f"{_APP}/versions/v2",
        "channel_type": "WEB_UI",
        "modality": "CHAT_AND_VOICE",
        "theme": "LIGHT",
        "web_widget_title": "Help",
        "disable_dtmf": True,
        "disable_barge_in_control": True,
        "persona_property": "CHATTY",
        "noise_suppression_level": "moderate",
    }
    assert cli.updated == [("web-prod", exp_u)]
    c0, v1, v2 = cli.created[0], f"{_APP}/versions/v1", f"{_APP}/versions/v2"
    assert c0["channel_type"] == "GOOGLE_TELEPHONY_PLATFORM"
    assert c0["traffic_split"] == {v1: 90, v2: 10}
    df = _dep()
    df.channel_profile.disable_dtmf = False
    df.channel_profile.disable_barge_in_control = False
    c2, rt = _Deps(_APP, [df]), tmp_path / "rt"
    rt.mkdir()
    ds.export_deployments_to_dir(c2, rt)
    df.channel_profile.disable_dtmf = True
    df.channel_profile.disable_barge_in_control = True
    ds.sync_deployments_from_dir(c2, rt)
    u = c2.updated[0][1]
    assert (u["disable_dtmf"], u["disable_barge_in_control"]) == (False, False)


@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize("pct", [0, 20])
def test_sync_preserves_experiment_release(
    tmp_path: Path, existing: bool, pct: int
) -> None:
    d = _dep()
    rel = d.experiment_config.version_release
    rel.state = types.ExperimentConfig.State.PENDING
    for a, sh in zip(rel.traffic_allocations, [pct, 100 - pct], strict=True):
        a.id, a.traffic_percentage = a.app_version.split("/")[-1], sh
    ds.export_deployments_to_dir(_Deps(_APP, [d]), tmp_path)
    cli = _real(_APP, [d] if existing else [])
    vl = [types.AppVersion(name=a.app_version) for a in rel.traffic_allocations]
    with patch("cxas_scrapi.core.deployments.Versions") as vers:
        vers.return_value.list_versions.return_value = vl
        ds.sync_deployments_from_dir(cli, tmp_path)
    c = cli.client
    req = (c.update_deployment if existing else c.create_deployment).call_args
    got = req.kwargs["request"].deployment.experiment_config.version_release
    assert got == rel


def test_sync_excludes_from_zip_and_rejects_traversal_and_symlinks(
    tmp_path: Path,
) -> None:
    root = tmp_path / "app"
    _w(root, "web.yaml", "deploymentId: web\ndisplayName: W\nappVersion: v1\n")
    (root / "app.json").write_text('{"displayName": "A"}\n', "utf-8")
    zout = tmp_path / "app.zip"
    package_app_archive(root, zout)
    with zipfile.ZipFile(zout) as zf:
        assert not any("deployments/" in n for n in zf.namelist())
    ey = "deploymentId: ../x\ndisplayName: E\nappVersion: v1\n"
    evil, cli = _w(root, "evil.yaml", ey), _Deps(_APP)
    with pytest.raises(ValueError, match="invalid deploymentId"):
        ds.sync_deployments_from_dir(cli, root)
    assert (cli.created, cli.updated) == ([], [])
    evil.unlink()
    ext = tmp_path / "ext.yaml"
    ext.write_text("deploymentId: ext\n", "utf-8")
    (root / "deployments/link.yaml").symlink_to(ext)
    with pytest.raises(ValueError, match="Symlinks are not permitted"):
        ds.sync_deployments_from_dir(cli, root)


def test_cli_pull_push_sync_wiring_and_preflight_validation(
    tmp_path: Path,
) -> None:
    fdeps, buf = _Deps(_APP, [_dep(_APP, "web-prod")]), io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("my_app/app.json", '{"displayName": "My App"}\n')
    apps = MagicMock(creds="fake-creds")
    exp_r = MagicMock(app_content=buf.getvalue())
    apps.export_app.return_value.result.return_value = exp_r
    imp = MagicMock(warnings=[])
    imp.name = _APP
    apps.import_app.return_value.result.return_value = imp
    pulled = tmp_path / "pulled"
    with patch(f"{_CORE}.Deployments", return_value=fdeps) as md:
        pa0 = argparse.Namespace(force=False, sync_deployments=True)
        cli_app._app_pull(apps, _APP, str(pulled), overwrite=False, args=pa0)
        md.assert_called_once_with(app_name=_APP, creds="fake-creds")
    assert (pulled / "my_app/deployments/web-prod.yaml").is_file()
    pkw = {"overwrite": True, "native_python_env": False}
    pa = argparse.Namespace(**pkw, create_version=False, sync_deployments=True)
    with (
        patch(f"{_CORE}.Deployments", return_value=fdeps) as md,
        patch("cxas_scrapi.cli.app.current_user", return_value="u"),
        patch("cxas_scrapi.cli.app.record_last_push"),
    ):
        cli_app._app_push(str(pulled / "my_app"), apps, _APP, _APP, args=pa)
        md.assert_called_once_with(app_name=_APP, creds="fake-creds")
    assert fdeps.updated[0][0] == "web-prod"
    bad = tmp_path / "bad"
    by = "deploymentId: w\ndisplayName: W\nchannelProfile: {channelType: BAD}\n"
    _w(bad, "w.yaml", by)
    (bad / "app.json").write_text('{"displayName": "A"}\n', "utf-8")
    with (
        patch("cxas_scrapi.cli.app.upload_app_bytes") as m_up,
        patch("cxas_scrapi.cli.app.current_user", return_value="u"),
        patch(f"{_CORE}.Deployments") as md,
        pytest.raises(SystemExit),
    ):
        cli_app._app_push(str(bad), MagicMock(), _APP, _APP, args=pa)
    m_up.assert_not_called()
    md.assert_not_called()


def test_sync_rejects_draft_and_invalid_versions(tmp_path: Path) -> None:
    cli, base = _Deps(_APP), {"deploymentId": "w", "displayName": "W"}
    for draft in _DRAFT_V:
        _w(tmp_path, "w.yaml", {**base, "appVersion": draft})
        with pytest.raises(ValueError, match="versions/-"):
            ds.validate_deployments_dir(tmp_path)
        with pytest.raises(ValueError, match="versions/-"):
            ds.sync_deployments_from_dir(cli, tmp_path)
        ec = _exp("v1", 50, draft, 50)
        _w(tmp_path, "w.yaml", {**base, "experimentConfig": ec})
        with pytest.raises(ValueError, match="versions/-"):
            ds.sync_deployments_from_dir(cli, tmp_path)
    assert (cli.created, cli.updated) == ([], [])
    az = tmp_path / "a.zip"
    ms = [_mem(az, "digital_app", "dep-d", "DIGITAL_APP", "TEXT", b"z")]
    for bad_v in _BAD_V:
        with pytest.raises(ValueError, match=r"version|AppVersion"):
            _run(ms, cli, versions_client=_Vers(_APP, [bad_v]))
        with pytest.raises(ValueError, match=r"version|AppVersion"):
            ds.pin_distribution_deployments(
                "b", _APP, ms, bad_v, deployments_client=cli
            )
    assert (cli.created, cli.updated) == ([], [])


def test_sync_distribution_brand_deduped_divergent_and_partial(
    tmp_path: Path,
) -> None:
    sh = tmp_path / "s.zip"
    m1 = _mem(sh, "digital_app", "dep-d", "DIGITAL_APP", "TEXT", b"shared")
    m2 = _mem(sh, "voice_telephony", "dep-v", "VOICE_TELEPHONY", "AUDIO")
    grps = ds.plan_brand_upload_groups([m1, m2], draft_member="digital_app")
    assert len(grps) == 1
    r, a, v, d = _run(
        [m1, m2], draft_member="digital_app", version_display_prefix="rel-1"
    )
    assert (len(a.uploaded_zips), v.calls[0][0]) == (1, "rel-1")
    assert (r.created, r.updated) == (["dep-d", "dep-v"], [])
    c0, c1 = d.created
    assert (c0["channel_type"], c0["modality"]) == ("WEB_UI", "CHAT_ONLY")
    assert c1["channel_type"] == "GOOGLE_TELEPHONY_PLATFORM"
    assert "modality" not in c1
    dz, vz = tmp_path / "d.zip", tmp_path / "v.zip"
    d1 = _mem(dz, "digital_app", "dep-d", "DIGITAL_APP", "TEXT", b"dig")
    d2 = _mem(
        vz, "voice_telephony", "dep-v", "VOICE_TELEPHONY", "AUDIO", b"voi"
    )
    dg = ds.plan_brand_upload_groups([d1, d2], draft_member="digital_app")
    assert [g.zip_sha256 for g in dg] == [d2.zip_sha256, d1.zip_sha256]
    r2, a2, _, d2c = _run([d1, d2], draft_member="digital_app", overwrite=False)
    strats = [c[1]["conflict_strategy"] for c in a2.calls]
    assert (a2.uploaded_zips, strats) == ([b"voi", b"dig"], ["OVERWRITE"] * 2)
    pins = {c["deployment_id"]: c["app_version"] for c in d2c.created}
    v1, v2 = f"{_APP}/versions/v1", f"{_APP}/versions/v2"
    assert pins == {"dep-v": v1, "dep-d": v2}
    assert r2.upload_order == (d2.zip_sha256, d1.zip_sha256)
    ps, pv = tmp_path / "ps.zip", tmp_path / "pv.zip"
    ma = _mem(ps, "api", "dep-api", "API", "TEXT", b"da")
    mc = _mem(pv, "contact_center", "dep-cc", "CONTACT_CENTER", "AUDIO", b"cc")
    mw = _mem(ps, "web_multi", "dep-web", "WEB", "MULTIMODAL")
    ex = _Deps(_APP, [_dep(_APP, "dep-api")])
    r3, _, _, d3 = _run([ma, mc, mw], ex, draft_member="web_multi")
    assert r3.upload_order == (mc.zip_sha256, ma.zip_sha256)
    assert (r3.updated, r3.created) == (["dep-api"], ["dep-cc", "dep-web"])
    assert d3.updated == [("dep-api", {"app_version": v2})]
    by3 = {c["deployment_id"]: c for c in d3.created}
    assert by3["dep-cc"]["channel_type"] == "CONTACT_CENTER_AS_A_SERVICE"
    assert by3["dep-web"]["modality"] == "CHAT_AND_VOICE"


def test_plan_brand_upload_groups_validation_errors(tmp_path: Path) -> None:
    z, cls = tmp_path / "a.zip", ds.DistributionMemberArtifact
    z.write_bytes(b"x")
    cases = (
        ([], None, "At least one"),
        ([("a", "d1")], "x", "draft_member"),
        ([("a", "d1"), ("b", "d1")], None, "Duplicate deployment_id"),
        ([("a", "../b")], None, "invalid deploymentId"),
    )
    for spec, draft, match in cases:
        ms = [cls(k, d, "API", "TEXT", z, "sha1") for k, d in spec]
        with pytest.raises(ValueError, match=match):
            ds.plan_brand_upload_groups(ms, draft_member=draft)


def test_distribution_cli_discovery_and_fail_closed(tmp_path: Path) -> None:
    br = {
        "brand_dedup": ("dep-dd", "dep-dv"),
        "brand_split": ("dep-sd", "dep-sv"),
    }
    env, dist = _env(tmp_path, "dev", br), tmp_path / "dist"
    md = ("digital-app", "DIGITAL_APP", "dep-dd")
    mv = ("voice-telephony", "VOICE_TELEPHONY", "dep-dv")
    _art(dist, "brand_dedup.zip", "brand_dedup", mans=(md, mv))
    sd = ("digital-app", "DIGITAL_APP", "dep-sd")
    sv = ("voice-telephony", "VOICE_TELEPHONY", "dep-sv")
    vz = _split_zips(dist, "brand_split", (sd, sv))["voice-telephony"]
    ps = ds_cli.discover_distribution_brand_artifacts(env, dist)
    assert [p.brand for p in ps] == ["brand_dedup", "brand_split"]
    assert [len(p.content_by_sha) for p in ps] == [1, 2]
    vz.write_bytes(b"tampered")
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        ds_cli.discover_distribution_brand_artifacts(env, dist)
    with patch(f"{_CLI}.Apps") as ma, pytest.raises(SystemExit) as exc:
        ds_cli.dispatch_distribution_sync_push(_ns(), _ctx(env, dist))
    assert exc.value.code == 1
    ma.assert_not_called()
    vz.unlink()
    with pytest.raises(FileNotFoundError, match="Archive file not found"):
        ds_cli.discover_distribution_brand_artifacts(env, dist)


def test_distribution_cli_locked_sync_per_group_and_warnings(
    tmp_path: Path,
) -> None:
    br = {"brand_a": ("dep-ad", "dep-av")}
    env = _env(tmp_path / "s", "prod", br, protected=True, locked=True)
    dist = tmp_path / "s/dist"
    _art(dist, "brand_a.zip", "brand_a", env="prod")
    pe = _ctx(env, dist)
    with patch(f"{_CLI}.Apps") as ma, pytest.raises(SystemExit) as exc:
        ds_cli.dispatch_distribution_sync_push(_ns(), pe)
    assert exc.value.code == 1
    ma.assert_not_called()

    app, clr = "projects/p/locations/us/apps/acme-prod-brand-a", MagicMock()
    st = cli_app.ExistingAppState({"cxas.custom": '"keep"'}, False, None, True)
    a1 = ch.RecordingAppsClient(imported_app_name=app)
    with _patch_dist_cli(a1, _Vers(app), _Deps(app), st) as p1:
        mg, ml, mr, store = p1
        ml.return_value.__enter__.return_value = (False, None, clr)
        ns = _ns(
            allow_protected=True, version_name="v2026", version_description="p"
        )
        res = ds_cli.dispatch_distribution_sync_push(ns, pe)
    assert (len(res), res[0].created) == (1, ["dep-ad", "dep-av"])
    assert mg.call_args.kwargs["with_lock"] is True
    assert ml.call_args.kwargs["with_lock"] is True
    clr.assert_called_once()
    store.update.assert_called_once()
    mr.assert_called_once_with(app, store=store, user="ci-bot")

    # Real AppMetadataStore + atomic_push_lock: divergent locked sync & warnings.
    d_br = {"brand_div": ("dep-dd", "dep-dv")}
    env2 = _env(tmp_path / "d", "prod", d_br, protected=True, locked=True)
    sp2 = (
        ("digital-app", "DIGITAL_APP", "dep-dd"),
        ("voice-telephony", "VOICE_TELEPHONY", "dep-dv"),
    )
    zips = _split_zips(tmp_path / "d/dist", "brand_div", sp2, env="prod")
    app2 = "projects/p/locations/us/apps/acme-prod-brand-div"
    pe2 = _ctx(env2, tmp_path / "d/dist")
    meta = {"cxas.custom": '"keep"', "cxas.last_push": '{"seq":7}'}
    meta["cxas.lock_policy"] = '"managed"'
    a2, d2 = _StatefulApps(app2, meta), _Deps(app2)

    def _rec(_a: str, *, store: Any, user: str) -> None:
        store.set_last_push(seq=9, by=user)

    with _patch_real_dist(a2, _Vers(app2), d2, _rec):
        ns2 = _ns(allow_protected=True, overwrite=False)
        res2 = ds_cli.dispatch_distribution_sync_push(ns2, pe2)
    wz = [
        zips["voice-telephony"].read_bytes(),
        zips["digital-app"].read_bytes(),
    ]
    assert (a2.uploaded_zips, res2[0].draft_member) == (wz, "digital_app")
    assert [c[1]["conflict_strategy"] for c in a2.calls] == ["OVERWRITE"] * 2
    assert a2.app.locked is True
    assert a2.lock_events == [False, True, False, True, True]
    dec2 = decode_cxas_keys(a2.app.metadata)
    got_m = (dec2["custom"], dec2["lock_policy"], "lock" in dec2)
    assert (got_m, dec2["last_push"]["seq"]) == (("keep", "managed", False), 9)
    pins = {c["deployment_id"]: c["app_version"] for c in d2.created}
    v1, v2 = f"{app2}/versions/v1", f"{app2}/versions/v2"
    assert pins == {"dep-dv": v1, "dep-dd": v2}

    aw = _StatefulApps(app2, meta, warnings=["bad"])
    vw, dw = _Vers(app2), _Deps(app2)
    with (
        _patch_real_dist(aw, vw, dw) as (_, mrw),
        pytest.raises(SystemExit) as exc2,
    ):
        ds_cli.dispatch_distribution_sync_push(_ns(allow_protected=True), pe2)
    assert (exc2.value.code, vw.calls, dw.created) == (1, [], [])
    mrw.assert_not_called()
    assert (aw.app.locked, aw.lock_events) == (True, [False, True])
    exp_m = {"custom": "keep", "last_push": {"seq": 7}}
    exp_m["lock_policy"] = "managed"
    assert decode_cxas_keys(aw.app.metadata) == exp_m


def test_app_push_distribution_sync_brand_gcp_precedence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    br = {"brand_eu": ("dep-d", "dep-v")}
    cfg_p = ch.write_dist_env(tmp_path, "dev", br, proj="env-proj")
    cfg = yaml.safe_load(cfg_p.read_text("utf-8"))
    gcp = {"project_id": "brand-proj", "location": "eu"}
    cfg["distributions"]["brand_eu"]["gcp"] = gcp
    cfg_p.write_text(yaml.safe_dump(cfg, sort_keys=False), "utf-8")
    dist = tmp_path / "dist"
    _art(dist, "brand_eu.zip", "brand_eu", env="dev")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("CXAS_ENV", raising=False)
    monkeypatch.setenv(ENV_EXPERIMENTAL_PROFILES, "1")
    base = ["push", "--env", "dev", "--app-dir", str(dist)]
    base += ["--sync-deployments", "--on-console-diff", "overwrite"]
    ov = ["--project-id", "cli-proj", "--location", "asia"]
    for flags, proj, loc in (
        ([], "brand-proj", "eu"),
        (ov, "cli-proj", "asia"),
    ):
        exp = f"projects/{proj}/locations/{loc}/apps/acme-dev-brand-eu"
        apps, deps = _StatefulApps(exp, {}, False), _Deps(exp)
        with _patch_real_dist(apps, _Vers(exp), deps) as (m_apps, _):
            parsed = get_parser().parse_args([*base, *flags])
            assert cli_app.app_push(parsed) is None
        m_apps.assert_called_once_with(project_id=proj, location=loc)
        assert len(apps.uploaded_zips) == 1
        assert [c["deployment_id"] for c in deps.created] == ["dep-d", "dep-v"]


def test_sync_archive_brand_deployments_fanout_and_guards(
    tmp_path: Path,
) -> None:
    br = {"brand_alpha": ("dep-dig", "dep-voice")}
    env = _env(tmp_path, "dev", br, draft=None)
    app = "projects/p/locations/us/apps/acme-dev-brand-alpha"
    v1, fn = f"{app}/versions/v1", ds_cli.sync_archive_brand_deployments
    dz = _art(tmp_path / "dist", "brand_alpha.zip", "brand_alpha")
    prep = av.PreparedArchivePush(av.load_verified_archive(str(dz)), None, True)
    fa = ch.RecordingAppsClient(imported_app_name=app)
    fd = _Deps(app, [_dep(app, "dep-dig")])
    with patch(f"{_CLI}.Deployments", return_value=fd):
        assert fn(prep, env, fa, app, v1) == (["dep-voice"], ["dep-dig"])
        with pytest.raises(ValueError, match="versions/-"):
            fn(prep, env, fa, app, f"{app}/versions/-")
    kw = {"ch": "DIGITAL_APP", "did": "dep-dig", "deps": ("digital-app",)}
    sz = _art(tmp_path / "dist", "s.zip", "brand_alpha", **kw)
    vs = av.load_verified_archive(str(sz))
    with pytest.raises(ValueError, match="does not cover all deployments"):
        fn(av.PreparedArchivePush(vs, None, True), env, fa, app, v1)


@pytest.mark.parametrize("blank_ver", ["", "   "])
def test_sync_rejects_blank_app_version_in_yaml(
    tmp_path: Path, blank_ver: str
) -> None:
    cli = _Deps(_APP)
    _w(
        tmp_path,
        "w.yaml",
        {"deploymentId": "w", "displayName": "W", "appVersion": blank_ver},
    )
    with pytest.raises(ValueError, match="appVersion"):
        ds.validate_deployments_dir(tmp_path)
    with pytest.raises(ValueError, match="appVersion"):
        ds.sync_deployments_from_dir(cli, tmp_path)
    assert (cli.created, cli.updated) == ([], [])
