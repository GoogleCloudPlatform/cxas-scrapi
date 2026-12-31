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

"""Tests for ``--governed-lock`` archive push and ``app_lock`` CAS lifecycle."""

from __future__ import annotations

import argparse
import datetime
import hashlib
import io
import json
import zipfile
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from google.api_core import exceptions as gexc
from google.auth.exceptions import RefreshError
from google.cloud.ces_v1beta import types as ces_types

from cxas_scrapi.cli import app as cli_app
from cxas_scrapi.cli import app_lock, archive_push
from cxas_scrapi.cli.main import get_parser
from cxas_scrapi.collab import metadata as md
from cxas_scrapi.collab.drift import DriftEntry, DriftReport
from cxas_scrapi.core import contracts as ct
from cxas_scrapi.utils.envs import ENV_NAME_VAR, ResolvedEnv

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

_FLAG = "CXAS_EXPERIMENTAL_PROFILES"
_APP = "projects/test-proj/locations/us/apps/app-123"
_VER, _CALLER = f"{_APP}/versions/v-1", "alice@example.com"
_PKEY, _MANAGED = (
    f"{md.METADATA_PREFIX}{md.LOCK_POLICY_KEY}",
    md.LOCK_POLICY_MANAGED,
)
_NONE_A = ("archive", "app_dir", "app_name", "display_name")
_NONE_B = ("deployment", "app_version", "env")
_BOOL_A = ("patch", "overwrite", "create_version", "with_lock")
_BOOL_B = ("governed_lock", "allow_protected", "_ci_test_ephemeral")


def _future_iso() -> str:
    dt = datetime.datetime.now(datetime.timezone.utc)
    return (dt + datetime.timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _forbid(*_a: Any, **_kw: Any) -> Any:
    raise AssertionError("No API call expected")


def _zip_bytes(files: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, body in files.items():
            zf.writestr(name, body)
    return buf.getvalue()


class _LockClient:
    """Fake ``Apps`` client with CAS etags, locks, and metadata wipe."""

    def __init__(
        self,
        *,
        locked: bool = False,
        meta: dict[str, str] | None = None,
        exists: bool = True,
        err: Exception | None = None,
        warns: list[str] | None = None,
        on_import: Callable[[_LockClient], None] | None = None,
    ) -> None:
        self.creds, self.app_name, self.etag = object(), _APP, "e1"
        self.locked, self.exists, self.metadata = (
            locked,
            exists,
            dict(meta or {}),
        )
        self.err, self.warns, self.on_import = err, list(warns or []), on_import
        self.events, self.uploaded, self.snaps = [], [], []
        self.client = SimpleNamespace(update_app=self._update_app)

    def get_app(self, app_name: str) -> ces_types.App:
        if not self.exists:
            raise gexc.NotFound(app_name)
        m, lk, et = dict(self.metadata), self.locked, self.etag
        return ces_types.App(
            name=app_name, display_name="App", metadata=m, locked=lk, etag=et
        )

    def _update_app(self, *, request: ces_types.UpdateAppRequest) -> Any:
        if not self.exists:
            raise gexc.NotFound(request.app.name)
        paths = request.update_mask.paths
        if "metadata" in paths:
            self.metadata = dict(request.app.metadata)
        if "locked" in paths:
            self.locked = bool(request.app.locked)
        self.etag += "x"
        self.events.append(f"update_app(locked={self.locked})")
        return self.get_app(request.app.name)

    def _do_import(
        self, name: str, data: bytes, ev: str, *, ignore_lock: bool = True
    ) -> Any:
        self.uploaded.append(data)
        self.events.append(ev)
        if self.on_import:
            self.on_import(self)
        if self.err:
            raise self.err
        if self.locked and not ignore_lock:
            raise gexc.FailedPrecondition("App is locked")
        self.metadata, self.exists, self.etag = {}, True, self.etag + "i"
        res = SimpleNamespace(name=name, warnings=list(self.warns))
        return SimpleNamespace(result=lambda: res)

    def import_app(self, **kw: Any) -> Any:
        ig = kw.get("ignore_app_lock", False)
        return self._do_import(
            kw["app_name"], kw["app_content"], "import_app", ignore_lock=ig
        )

    def import_as_new_app(self, **kw: Any) -> Any:
        return self._do_import(
            self.app_name, kw.get("app_content", b""), "import_as_new_app"
        )


@pytest.fixture(autouse=True)
def _isolate_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CXAS_USER", _CALLER)
    monkeypatch.delenv(ENV_NAME_VAR, raising=False)
    monkeypatch.setattr(archive_push, "record_last_push", lambda *_a, **_kw: {})


def _archive(tmp_path: Path, locked: bool | None) -> Path:
    m = ct.MemberSpec(profile_id="brand_a", channel="WEB", environment="prod")
    bm = ct.BuildManifest(member=m, lock_policy=locked).to_json()
    mf = f"agent/{ct.BUILD_MANIFEST_FILENAME}"
    raw = _zip_bytes({"agent/app.yaml": "displayName: App\n", mf: bm})
    zp = tmp_path / "brand_web_prod.zip"
    zp.write_bytes(raw)
    sha = hashlib.sha256(raw).hexdigest()
    desc_p = zp.with_suffix(ct.ARTIFACT_DESCRIPTOR_SUFFIX)
    ct.ArtifactDescriptor(member=m, zip_sha256=sha).save_json(desc_p)
    return zp


def _ns(**kw: Any) -> argparse.Namespace:
    d: dict[str, Any] = dict.fromkeys(_NONE_A + _NONE_B)
    d.update(dict.fromkeys(_BOOL_A + _BOOL_B, False))
    d.update(to=_APP, project_id="p", location="us", on_console_diff="warn")
    return argparse.Namespace(**(d | kw))


def _push(
    zp: Path,
    cli: _LockClient,
    target: str | None = _APP,
    env: Any = None,
    **kw: Any,
) -> str | None:
    gov = kw.pop("governed", True)
    args = _ns(archive=str(zp), governed_lock=gov, **kw)
    prep = archive_push.prepare_archive_push(str(zp), args)
    eph = bool(args._ci_test_ephemeral)
    pol = None
    if gov:
        pol = app_lock.resolve_governed_lock_policy(
            prep.verified.app_content, env=env, is_ephemeral=eph
        )
    dn = None if target else "New Governed App"
    return archive_push.push_archive(
        prep,
        cli,
        target_app_name=target,
        identifier=target,
        display_name=dn,
        args=args,
        env=env,
        governed_desired_lock=pol,
    )


def _managed(**extra: str) -> dict[str, str]:
    return {_PKEY: json.dumps(_MANAGED), **extra}


def _assert_locked(cli: _LockClient, expected: bool) -> None:
    assert (cli.locked, "cxas.lock" in cli.metadata) == (expected, False)
    if expected:
        assert json.loads(cli.metadata[_PKEY]) == _MANAGED
    else:
        assert _PKEY not in cli.metadata


def _exit(code: int, fn: Callable[[], Any]) -> None:
    with pytest.raises(SystemExit) as exc:
        fn()
    assert exc.value.code == code


def _push_fails(
    zp: Path, cli: _LockClient, cap: Any, msg: str, **kw: Any
) -> None:
    _exit(1, lambda: _push(zp, cli, **kw))
    assert msg in cap.readouterr().err


def test_cli_flags_feature_gate_and_invalid_combos_before_api(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    argv = ["push", "--archive", "x.zip", "--governed-lock"]
    monkeypatch.delenv(_FLAG, raising=False)
    _exit(2, lambda: get_parser().parse_args(argv))

    monkeypatch.setenv(_FLAG, "1")
    parser = get_parser()
    assert parser.parse_args(argv).governed_lock is True
    _exit(0, lambda: parser.parse_args(["apps", "--help"]))
    out = capsys.readouterr().out
    assert ("lock" in out, "unlock" in out) == (False, False)
    for sub in ("lock", "unlock"):
        _exit(2, lambda s=sub: parser.parse_args(["apps", s, _APP]))

    monkeypatch.setattr(cli_app, "Apps", _forbid)
    monkeypatch.setattr(cli_app, "_resolve_app_args", _forbid)
    combos = (
        ({"governed_lock": True}, "--governed-lock requires --archive"),
        ({"patch": True, "governed_lock": True}, "--patch cannot be combined"),
        ({"archive": "a.zip", "patch": True, "governed_lock": True}, "--patch"),
        (
            {"archive": "a.zip", "governed_lock": True, "with_lock": True},
            "--governed-lock cannot be combined with --with-lock",
        ),
    )
    for ov, msg in combos:
        _exit(1, lambda o=ov: cli_app.app_push(_ns(app_dir=str(tmp_path), **o)))
        assert msg in capsys.readouterr().err
    monkeypatch.setattr(archive_push, "resolve_push_target", _forbid)
    args = _ns(archive=str(_archive(tmp_path, None)), governed_lock=True)
    _exit(1, lambda: archive_push.dispatch_archive_push(args))
    assert "requires the archive build manifest" in capsys.readouterr().err


def test_governed_lock_lifecycle_and_new_app(tmp_path: Path) -> None:
    cases = (
        (True, _managed(), True, True),
        (True, _managed(**{"cxas.workspace": "true"}), False, False),
        (False, {}, True, True),
        (False, _managed(), False, False),
    )
    for init_lock, init_meta, policy, want in cases:
        zp = _archive(tmp_path, policy)
        cli = _LockClient(locked=init_lock, meta=init_meta)
        assert (_push(zp, cli), cli.uploaded) == (_APP, [zp.read_bytes()])
        _assert_locked(cli, want)
        if "cxas.workspace" in init_meta:
            assert cli.metadata["cxas.workspace"] == "true"
    for target in (_APP, None):
        for policy in (True, False):
            cli = _LockClient(exists=False, locked=False)
            assert _push(_archive(tmp_path, policy), cli, target=target) == _APP
            _assert_locked(cli, policy)
    cli = _LockClient(locked=False)
    assert _push(_archive(tmp_path, True), cli, governed=False) == _APP
    assert (cli.locked, cli.events) == (False, ["import_app"])


def test_governed_lock_with_version_and_deployment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ns, mp = SimpleNamespace, monkeypatch
    kw = {"create_version": True, "deployment": "prod-web"}
    cases = (
        (True, False, True),
        (False, False, False),
        (True, True, True),
        (False, True, True),
    )
    for policy, fail_dep, want in cases:
        cli = _LockClient(locked=True, meta=_managed())

        def _ver(c: _LockClient = cli, **_kw: Any) -> Any:
            c.snaps.append(dict(c.metadata))
            return ns(name=_VER)

        def _dep(*, deployment_id: str, f: bool = fail_dep, **_kw: Any) -> Any:
            if f:
                raise gexc.FailedPrecondition("deployment failed")
            return ns(name=f"{_APP}/deployments/{deployment_id}")

        v_obj, d_obj = ns(create_version=_ver), ns(update_deployment=_dep)
        mp.setattr(archive_push, "Versions", lambda v=v_obj, **_kw: v)
        mp.setattr(archive_push, "Deployments", lambda d=d_obj, **_kw: d)
        zp = _archive(tmp_path, policy)
        if fail_dep:
            with pytest.raises(ValueError, match="deployment failed"):
                _push(zp, cli, **kw)
        else:
            assert _push(zp, cli, **kw) == _APP
        bad = {"cxas.lock", _PKEY} & cli.snaps[0].keys()
        assert (len(cli.snaps), bool(bad)) == (1, False)
        _assert_locked(cli, want)


def test_governed_lock_restores_managed_lock_and_respects_forced_steal(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    failures: tuple[tuple[Exception | None, list[str], str], ...] = (
        (RuntimeError("import exploded"), [], "import exploded"),
        (gexc.FailedPrecondition("locked remotely"), [], "locked remotely"),
        (None, ["tool/bad rejected"], "rejected by the server"),
    )
    for policy in (True, False):
        zp = _archive(tmp_path, policy)
        for err, warns, match in failures:
            meta = _managed(**{"cxas.workspace": "true"})
            cli = _LockClient(locked=True, meta=meta, err=err, warns=warns)
            if err is not None:
                with pytest.raises(type(err), match=match):
                    _push(zp, cli)
            else:
                _push_fails(zp, cli, capsys, match)
                assert cli.metadata["cxas.workspace"] == "true"
            _assert_locked(cli, True)
    bob = {"by": "bob@example.com", "until": _future_iso(), "reason": "op"}

    def _steal(c: _LockClient) -> None:
        c.metadata["cxas.lock"], c.locked = json.dumps(bob), True

    cli = _LockClient(
        locked=True, meta=_managed(), err=RuntimeError("boom"), on_import=_steal
    )
    with pytest.raises(RuntimeError, match="boom"):
        _push(_archive(tmp_path, False), cli)
    assert (cli.locked, _PKEY in cli.metadata) == (True, False)
    assert json.loads(cli.metadata["cxas.lock"]) == bob


def test_governed_lock_blocks_foreign_untracked_console_drift_and_cas_races(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    bob = json.dumps({"by": "bob@example.com", "until": _future_iso()})
    bob_meta = {"cxas.lock": bob}
    for policy in (True, False):
        zp = _archive(tmp_path, policy)
        for meta, err in (
            (bob_meta, "bob@example.com"),
            ({}, "natively locked outside cxas"),
        ):
            cli = _LockClient(locked=True, meta=meta)
            _push_fails(zp, cli, capsys, err)
            assert (cli.uploaded, cli.locked) == ([], True)
    for meta in (bob_meta, {}):
        st = md.AppMetadataStore(
            _APP, apps=_LockClient(locked=True, meta=meta), user=_CALLER
        )
        ctx = cli_app.atomic_push_lock(
            meta_store=st,
            with_lock=True,
            was_natively_locked=True,
            active_lock=None,
            caller=_CALLER,
            unlock_on_success=True,
        )
        with pytest.raises(md.LockHeldError), ctx:
            pass
    ent = DriftEntry(2, "c@x", "UPDATE", "AGENT", f"{_APP}/agents/r", "r")
    dr = DriftReport(_APP, has_baseline=True, baseline_seq=1, entries=[ent])
    monkeypatch.setattr(cli_app, "check_drift", lambda *_a, **_kw: dr)
    last = {"cxas.last_push": json.dumps({"seq": 1, "by": _CALLER})}
    cli = _LockClient(locked=True, meta=_managed(**last))
    zp = _archive(tmp_path, False)
    _push_fails(zp, cli, capsys, "Drift detected", on_console_diff="fail")
    assert (cli.uploaded, cli.locked) == ([], True)


def test_governed_lock_env_policy_parity_and_ephemeral(tmp_path: Path) -> None:
    cfg_p = tmp_path / "envs/prod/config.yaml"
    cases = (
        (0, 0, 1, 0, 0),
        (1, 1, 1, 0, 0),
        (0, 1, 0, 0, 0),
        (1, 1, 0, 0, 1),
        (0, 1, 1, 0, 1),
        (1, 1, 0, 1, 0),
    )
    for el, cfg, pol, eph, fail in cases:
        env = ResolvedEnv(
            "prod",
            cfg_p,
            tmp_path,
            locked=bool(el),
            locked_configured=bool(cfg),
        )
        zp, cli = _archive(tmp_path, bool(pol)), _LockClient(locked=False)
        if fail:
            with pytest.raises(ValueError, match="Lock policy mismatch"):
                _push(zp, cli, env=env, _ci_test_ephemeral=bool(eph))
            assert cli.events == []
        else:
            got = _push(zp, cli, env=env, _ci_test_ephemeral=bool(eph))
            assert (got, cli.locked) == (_APP, bool(pol))


def test_archive_lock_policy_and_managed_lock_helpers() -> None:
    mf, yml = ct.BUILD_MANIFEST_FILENAME, "displayName: App\n"
    t_pol = '{"lock_policy":{"locked":true}}'
    f_pol = '{"lock_policy":{"locked":false}}'
    good = {
        "agent/app.yaml": yml,
        f"agent/{mf}/": "",
        f"agent/agents/nested/{mf}": f_pol,
        f"agent/{mf}": t_pol,
    }
    assert app_lock.require_archive_lock_policy(_zip_bytes(good)) is True
    raw = bytearray(
        _zip_bytes({"agent/app.yaml": yml, f"agent/{mf}": t_pol * 50})
    )
    for i in range(70, min(90, len(raw))):
        raw[i] ^= 0xFF
    with pytest.raises(ValueError, match="Invalid archive ZIP"):
        app_lock.require_archive_lock_policy(bytes(raw))
    mj, chk = json.dumps("managed"), app_lock.is_managed_policy_lock
    for meta, nat, act, want in (
        ({_PKEY: mj}, True, None, True),
        ({_PKEY: "managed"}, True, None, True),
        ({_PKEY: json.dumps("custom")}, True, None, False),
        ({_PKEY: mj}, False, None, False),
        ({_PKEY: mj}, True, {md.LOCK_KEY: "h", "by": _CALLER}, False),
    ):
        assert chk(meta, native_locked=nat, active_lock=act) is want
    with pytest.raises(ValueError, match="governed_desired_lock"):
        app_lock.resolve_archive_lock_intent(_ns(governed_lock=True), None)


def test_governed_unlock_restore_retry_caller_lock_and_single_parse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    cli = _LockClient(locked=True, meta=_managed(), err=RuntimeError("boom"))
    injected = False

    def _flaky(*, request: ces_types.UpdateAppRequest) -> Any:
        nonlocal injected
        hit = "locked" in request.update_mask.paths and request.app.locked
        if not injected and hit:
            injected = True
            raise gexc.ServiceUnavailable("transient 503")
        return cli._update_app(request=request)

    cli.client = SimpleNamespace(update_app=_flaky)
    with pytest.raises(RuntimeError, match="boom"):
        _push(_archive(tmp_path, False), cli)
    exp = ["update_app(locked=False)", "import_app", "update_app(locked=True)"]
    assert (injected, cli.locked, cli.events) == (True, True, exp)

    lock = {"by": _CALLER, "until": _future_iso(), "reason": "manual edit"}
    c2 = _LockClient(locked=True, meta={"cxas.lock": json.dumps(lock)})
    assert _push(_archive(tmp_path, False), c2) == _APP
    note = f"Keeping caller's active cxas app-lock lease on {_APP}."
    assert note in capsys.readouterr().out
    assert (c2.locked, _PKEY in c2.metadata) == (True, False)
    assert json.loads(c2.metadata["cxas.lock"]) == lock

    zp, c3 = _archive(tmp_path, True), _LockClient(locked=False)
    calls, orig = 0, app_lock.require_archive_lock_policy

    def _spy(content: bytes) -> bool:
        nonlocal calls
        calls += 1
        return orig(content)

    monkeypatch.setattr(app_lock, "require_archive_lock_policy", _spy)
    monkeypatch.setattr(
        archive_push, "resolve_push_target", lambda *_a, **_k: (c3, _APP, "G")
    )
    args = _ns(archive=str(zp), governed_lock=True)
    assert (archive_push.dispatch_archive_push(args), calls) == (_APP, 1)
    _assert_locked(c3, True)

    sleeps: list[float] = []
    monkeypatch.setattr(cli_app.time, "sleep", sleeps.append)
    zp_u = _archive(tmp_path, False)
    c4, clear_calls = _LockClient(locked=True, meta=_managed()), 0

    def _flaky_clear(*, request: Any) -> Any:
        nonlocal clear_calls
        paths, meta = request.update_mask.paths, request.app.metadata
        if "metadata" in paths and "cxas.lock" not in meta:
            clear_calls += 1
            if clear_calls == 1:
                raise gexc.ServiceUnavailable("transient 503")
        return c4._update_app(request=request)

    c4.client = SimpleNamespace(update_app=_flaky_clear)
    assert _push(zp_u, c4) == _APP
    assert (clear_calls, sleeps) == (2, [0.25])
    assert "cxas app-unlock" not in capsys.readouterr().err
    assert "update_app(locked=True)" not in c4.events
    _assert_locked(c4, False)


@pytest.mark.parametrize(
    ("exc", "expected_calls"),
    [
        (gexc.ServiceUnavailable("transient 503"), 3),
        (gexc.Aborted("etag conflict"), 15),
        (RefreshError("token expired"), 3),
    ],
)
def test_governed_unlock_clear_exhausted_warns_without_relock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: Any,
    exc: Exception,
    expected_calls: int,
) -> None:
    sleeps: list[float] = []
    monkeypatch.setattr(cli_app.time, "sleep", sleeps.append)
    cli, clear_calls = _LockClient(locked=True, meta=_managed()), 0

    def _fail_clear(*, request: Any) -> Any:
        nonlocal clear_calls
        paths, meta = request.update_mask.paths, request.app.metadata
        if "metadata" in paths and "cxas.lock" not in meta:
            clear_calls += 1
            raise exc
        return cli._update_app(request=request)

    cli.client = SimpleNamespace(update_app=_fail_clear)
    assert _push(_archive(tmp_path, False), cli) == _APP
    assert not cli.locked
    assert "update_app(locked=True)" not in cli.events
    assert (clear_calls, "cxas.lock" in cli.metadata) == (expected_calls, True)
    assert sleeps.index(0.25) < sleeps.index(0.5)
    assert "cxas app-unlock" in capsys.readouterr().err


def test_require_archive_lock_policy_rejects_nested_manifest_when_app_at_root() -> (
    None
):
    raw = _zip_bytes(
        {
            "app.json": '{"displayName":"Plain"}',
            f"agents/{ct.BUILD_MANIFEST_FILENAME}": '{"lock_policy":{"locked":false}}',
        }
    )
    with pytest.raises(ValueError, match="requires the archive build manifest"):
        app_lock.require_archive_lock_policy(raw)
