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

"""Unit tests for cxas_scrapi.collab.metadata."""

from __future__ import annotations

import datetime
import json
from typing import Any
from unittest import mock

import pytest
from google.api_core import exceptions as gexc
from google.cloud.ces_v1beta import types

from cxas_scrapi.collab.metadata import (
    AppMetadataStore,
    ConcurrentModificationError,
    LockHeldError,
    current_user,
    preserve_cxas_keys,
)

APP_NAME = "projects/p/locations/us/apps/a"


class _FakeApps:
    """In-memory Apps fake supporting etag CAS and locked enforcement."""

    def __init__(
        self,
        metadata: dict[str, str] | None = None,
        locked: bool = False,
        reject_atomic_locked_write: bool = False,
        fail_first_n_aborts: int = 0,
    ) -> None:
        self.metadata: dict[str, str] = dict(metadata or {})
        self.locked = locked
        self.etag = "etag-1"
        self.version = 1
        self.reject_atomic_locked_write = reject_atomic_locked_write
        self.fail_first_n_aborts = fail_first_n_aborts
        self.writes: list[tuple[list[str], bool | None]] = []
        self.client = mock.MagicMock()
        self.client.update_app.side_effect = self._update_app

    def get_app(self, app_name: str) -> types.App:
        return types.App(
            name=app_name,
            metadata=dict(self.metadata),
            locked=self.locked,
            etag=self.etag,
        )

    def _update_app(self, request: types.UpdateAppRequest) -> types.App:
        if self.fail_first_n_aborts > 0:
            self.fail_first_n_aborts -= 1
            raise gexc.Aborted("etag mismatch")
        paths = list(request.update_mask.paths)
        if (
            self.reject_atomic_locked_write
            and self.locked
            and "metadata" in paths
            and "locked" in paths
        ):
            raise gexc.FailedPrecondition("App is locked")
        self.writes.append(
            (paths, request.app.locked if "locked" in paths else None)
        )
        if "metadata" in paths:
            self.metadata = dict(request.app.metadata)
        if "locked" in paths:
            self.locked = bool(request.app.locked)
        self.version += 1
        self.etag = f"etag-{self.version}"
        return self.get_app(request.app.name)


def test_preserve_cxas_keys_keeps_server_cxas_and_drops_local_cxas() -> None:
    old = {
        "cxas.lock": '{"by":"alice"}',
        "cxas.last_push": '{"seq":5}',
        "foo": "old",
    }
    new = {"cxas.lock": '{"by":"stale"}', "foo": "new", "bar": "added"}
    merged = preserve_cxas_keys(old, new)
    assert merged == {
        "foo": "new",
        "bar": "added",
        "cxas.lock": '{"by":"alice"}',
        "cxas.last_push": '{"seq":5}',
    }


def test_current_user_respects_env_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CXAS_USER", "ci-bot@example.com")
    assert current_user() == "ci-bot@example.com"


def test_cas_retry_succeeds_after_aborted() -> None:
    fake = _FakeApps(fail_first_n_aborts=2)
    store = AppMetadataStore(
        APP_NAME, apps=fake, max_retries=4, retry_backoff=0.0, user="alice"
    )
    store.set_last_push(seq=42, git_sha="abc1234", by="alice")
    lp = store.get_last_push()
    assert lp is not None
    assert lp["seq"] == 42
    assert lp["git_sha"] == "abc1234"


def test_cas_exhaustion_raises_concurrent_modification() -> None:
    fake = _FakeApps(fail_first_n_aborts=5)
    store = AppMetadataStore(
        APP_NAME, apps=fake, max_retries=2, retry_backoff=0.0, user="alice"
    )
    with pytest.raises(ConcurrentModificationError):
        store.set("team", "core")


def test_lock_acquire_status_foreign_refusal_and_release() -> None:
    fake = _FakeApps()
    alice = AppMetadataStore(
        APP_NAME, apps=fake, retry_backoff=0.0, user="alice"
    )
    bob = AppMetadataStore(APP_NAME, apps=fake, retry_backoff=0.0, user="bob")

    lock = alice.acquire_lock(user="alice", ttl_minutes=30, reason="release")
    assert lock["by"] == "alice"
    assert fake.locked is True

    state = alice.lock_state()
    assert state["native_locked"] is True
    assert state["stale"] is False
    assert state["lock"]["by"] == "alice"

    # Bob cannot steal or release without force
    with pytest.raises(LockHeldError):
        bob.acquire_lock(user="bob")
    with pytest.raises(LockHeldError):
        bob.release_lock(user="bob")

    # Alice releases cleanly
    assert alice.release_lock(user="alice") is True
    assert fake.locked is False
    assert alice.lock_state()["lock"] is None
    assert alice.release_lock(user="alice") is False


def test_stale_lock_detected_and_cleared() -> None:
    past = (
        datetime.datetime.now(datetime.timezone.utc)
        - datetime.timedelta(minutes=5)
    ).strftime("%Y-%m-%dT%H:%M:%SZ")
    fake = _FakeApps(
        metadata={"cxas.lock": json.dumps({"by": "alice", "until": past})},
        locked=True,
    )
    store = AppMetadataStore(APP_NAME, apps=fake, retry_backoff=0.0, user="bob")
    state = store.lock_state()
    assert state["lock"] is None
    assert state["native_locked"] is True
    assert state["stale"] is True

    assert store.clear_stale_lock() is True
    assert fake.locked is False


def test_fallback_unlock_write_relock_when_atomic_refused() -> None:
    future = (
        datetime.datetime.now(datetime.timezone.utc)
        + datetime.timedelta(minutes=30)
    ).strftime("%Y-%m-%dT%H:%M:%SZ")
    fake = _FakeApps(
        metadata={"cxas.lock": json.dumps({"by": "alice", "until": future})},
        locked=True,
        reject_atomic_locked_write=True,
    )
    store = AppMetadataStore(
        APP_NAME, apps=fake, retry_backoff=0.0, user="alice"
    )
    store.set_last_push(seq=10, git_sha="deadbee")
    assert fake.locked is True
    assert store.get_last_push()["seq"] == 10  # type: ignore[index]


def test_owners_and_history_removed_from_store() -> None:
    fake = _FakeApps()
    store: Any = AppMetadataStore(APP_NAME, apps=fake, user="alice")
    assert not hasattr(store, "get_owners")
    assert not hasattr(store, "set_owner")
    assert not hasattr(store, "record_history")


def test_update_enforces_foreign_lock_when_native_locked_is_false() -> None:
    """Blocking #4: check_lock must enforce foreign cxas.lock even if App.locked=False."""
    future = (
        datetime.datetime.now(datetime.timezone.utc)
        + datetime.timedelta(minutes=30)
    ).strftime("%Y-%m-%dT%H:%M:%SZ")
    fake = _FakeApps(
        metadata={"cxas.lock": json.dumps({"by": "alice", "until": future})},
        locked=False,
    )
    store = AppMetadataStore(APP_NAME, apps=fake, retry_backoff=0.0, user="bob")
    with pytest.raises(LockHeldError, match="alice"):
        store.set("team", "payments")


def test_clear_stale_lock_does_not_unlock_concurrent_fresh_lock() -> None:
    """clear_stale_lock checks staleness inside CAS update() without unlocking a fresh lock."""
    future = (
        datetime.datetime.now(datetime.timezone.utc)
        + datetime.timedelta(minutes=30)
    ).strftime("%Y-%m-%dT%H:%M:%SZ")
    fake = _FakeApps(
        metadata={"cxas.lock": json.dumps({"by": "carol", "until": future})},
        locked=True,
    )
    store = AppMetadataStore(APP_NAME, apps=fake, retry_backoff=0.0, user="bob")
    assert store.clear_stale_lock() is False
    assert fake.locked is True
    assert json.loads(fake.metadata["cxas.lock"])["by"] == "carol"


def test_acquire_and_release_refuse_console_only_native_lock_without_force() -> (
    None
):
    """Console-only native lock (App.locked=True, no cxas.lock) requires --force."""
    fake = _FakeApps(metadata={}, locked=True)
    store = AppMetadataStore(
        APP_NAME, apps=fake, retry_backoff=0.0, user="alice"
    )
    with pytest.raises(LockHeldError, match="natively locked outside cxas"):
        store.acquire_lock(user="alice")
    with pytest.raises(LockHeldError, match="natively locked outside cxas"):
        store.release_lock(user="alice")

    # With force=True both succeed.
    store.acquire_lock(user="alice", force=True)
    assert json.loads(fake.metadata["cxas.lock"])["by"] == "alice"
    assert store.release_lock(user="alice", force=True) is True
    assert fake.locked is False


def test_active_lock_ignores_non_string_until() -> None:
    assert (
        AppMetadataStore._active_lock({"by": "alice", "until": 12345}) is None
    )
    assert (
        AppMetadataStore._active_lock({"by": "alice", "until": ["2099"]})
        is None
    )


def test_update_does_not_retry_non_locked_failed_precondition() -> None:
    fake = _FakeApps()
    calls = 0

    def _fail(*_args: Any, **_kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        raise gexc.FailedPrecondition("unrelated precondition error")

    fake.client.update_app.side_effect = _fail
    store = AppMetadataStore(
        APP_NAME, apps=fake, max_retries=4, retry_backoff=0.0, user="alice"
    )
    with pytest.raises(gexc.FailedPrecondition, match="unrelated"):
        store.set("team", "core")
    assert calls == 1


def test_write_with_unlock_relocks_when_metadata_write_fails_with_desired_locked_false() -> (
    None
):
    """C6: 2-step unlock + metadata failure must relock even when desired_locked=False."""
    fake = _FakeApps(metadata={}, locked=True)
    orig_update = fake.client.update_app.side_effect
    calls: list[tuple[list[str], bool]] = []

    def _flaky_update(request: types.UpdateAppRequest) -> types.App:
        paths = sorted(request.update_mask.paths)
        calls.append((paths, bool(request.app.locked)))
        if paths == ["locked", "metadata"]:
            raise gexc.FailedPrecondition("App is locked")
        if paths == ["metadata"]:
            raise gexc.ServiceUnavailable("simulated 503 on metadata write")
        return orig_update(request)

    fake.client.update_app.side_effect = _flaky_update
    store = AppMetadataStore(
        APP_NAME, apps=fake, max_retries=1, retry_backoff=0.0, user="alice"
    )

    def _add_lock(d: dict[str, Any]) -> None:
        d["lock"] = {
            "by": "alice",
            "until": "2099-01-01T00:00:00Z",
            "reason": "push",
        }

    with pytest.raises(gexc.ServiceUnavailable, match="503"):
        store.update(_add_lock, native_lock=False, check_lock=False)

    # Atomic attempt -> unlock (False) -> metadata (503) -> best-effort relock (True)
    assert calls == [
        (["locked", "metadata"], False),
        (["locked"], False),
        (["metadata"], False),
        (["locked"], True),
    ]
    assert fake.locked is True


def test_policy_locked_distinguished_from_untracked_console_lock() -> None:
    """cxas.lock_policy allows lock/unlock without --force while Console locks still require it."""
    fake = _FakeApps(
        metadata={"cxas.lock_policy": json.dumps("managed")},
        locked=True,
    )
    store = AppMetadataStore(
        APP_NAME, apps=fake, retry_backoff=0.0, user="alice"
    )
    state = store.lock_state()
    assert state["native_locked"] is True
    assert state["lock"] is None
    assert state["stale"] is False
    assert state["policy_locked"] is True

    # Operator can unlock a policy-locked app WITHOUT --force; policy marker is cleared.
    assert store.release_lock(user="alice") is True
    assert fake.locked is False
    assert "cxas.lock_policy" not in fake.metadata

    # Re-locking outside cxas (Cloud Console) is once again untracked and requires --force.
    fake.locked = True
    assert store.lock_state()["policy_locked"] is False
    with pytest.raises(LockHeldError, match="natively locked outside cxas"):
        store.release_lock(user="alice")
    with pytest.raises(LockHeldError, match="natively locked outside cxas"):
        store.acquire_lock(user="alice")

    # Taking an explicit lock on a policy-locked app also works without --force and clears policy key.
    fake.metadata = {"cxas.lock_policy": json.dumps("managed")}
    store.acquire_lock(user="alice", reason="hotfix")
    assert "cxas.lock_policy" not in fake.metadata
    assert json.loads(fake.metadata["cxas.lock"])["by"] == "alice"
    assert store.lock_state()["policy_locked"] is False


@pytest.mark.parametrize(
    "lease",
    [
        {"by": "alice"},
        {"by": "alice", "until": None},
        {"by": "alice", "until": ""},
        {"by": "alice", "until": "2099-06-01T12:00:00"},
    ],
    ids=["missing-until", "null-until", "empty-until", "naive-future"],
)
def test_active_owner_can_renew_legacy_lease(lease: dict[str, Any]) -> None:
    fake = _FakeApps(metadata={"cxas.lock": json.dumps(lease)}, locked=True)
    store = AppMetadataStore(APP_NAME, apps=fake, user="alice")
    status = store.lock_state()
    assert status["lock"] == lease
    assert not status["stale"]
    with pytest.raises(LockHeldError, match="alice"):
        store.acquire_lock(user="bob")
    assert not fake.writes
    renewed = store.acquire_lock(user="alice")
    assert renewed["by"] == "alice"
    assert renewed["until"]
    assert store.get_lock() == renewed


@pytest.mark.parametrize(
    ("metadata", "stale", "managed"),
    [
        (
            {"cxas.lock": '{"by":"bob","until":"2000-01-01T00:00:00"}'},
            True,
            False,
        ),
        ({"cxas.lock_policy": json.dumps("managed")}, False, True),
    ],
    ids=["naive-past", "managed-policy"],
)
def test_acquire_replaces_expired_lease_or_managed_policy(
    metadata: dict[str, str], stale: bool, managed: bool
) -> None:
    fake = _FakeApps(metadata=metadata, locked=True)
    store = AppMetadataStore(APP_NAME, apps=fake, user="alice")
    status = store.lock_state()
    assert status["lock"] is None
    assert status["stale"] is stale
    assert status["policy_locked"] is managed
    acquired = store.acquire_lock(user="alice")
    assert store.get_lock() == acquired
    assert acquired["by"] == "alice"
    assert "cxas.lock_policy" not in fake.metadata


@pytest.mark.parametrize(
    "metadata",
    [
        {"cxas.lock_policy": json.dumps("unknown")},
        {"cxas.lock_policy": "true"},
        {"cxas.lock": '{"by":" ","until":"2099-01-01T00:00:00Z"}'},
        {"cxas.lock": '{"by":42}'},
        {"cxas.lock": '{"by":"bob","until":"bad"}'},
        {"cxas.lock": "null", "cxas.lock_policy": json.dumps("managed")},
        {"cxas.lock": "{}", "cxas.lock_policy": json.dumps("managed")},
    ],
    ids=[
        "unknown-policy",
        "boolean-policy",
        "blank-owner",
        "non-string-owner",
        "invalid-expiry",
        "null-lease-with-policy",
        "empty-lease-with-policy",
    ],
)
def test_invalid_native_lock_is_neither_stale_nor_acquirable(
    metadata: dict[str, str],
) -> None:
    fake = _FakeApps(metadata=metadata, locked=True)
    store = AppMetadataStore(APP_NAME, apps=fake, user="alice")
    status = store.lock_state()
    assert status["native_locked"]
    assert status["lock"] is None
    assert not status["stale"]
    assert not status["policy_locked"]
    with pytest.raises(LockHeldError, match="outside cxas"):
        store.acquire_lock(user="alice")
    assert not fake.writes
    assert fake.metadata == metadata


def test_release_lock_validate_app_aborts_before_mutation_and_records_last_app() -> (
    None
):
    future = (
        datetime.datetime.now(datetime.timezone.utc)
        + datetime.timedelta(minutes=30)
    ).strftime("%Y-%m-%dT%H:%M:%SZ")
    fake = _FakeApps(
        metadata={"cxas.lock": json.dumps({"by": "alice", "until": future})},
        locked=True,
    )
    store = AppMetadataStore(APP_NAME, apps=fake, retry_backoff=0.0, user="bob")

    def _reject(app: types.App) -> None:
        raise ValueError(f"still active ({app.etag})")

    with pytest.raises(ValueError, match="still active"):
        store.release_lock("bob", force=True, validate_app=_reject)

    assert not fake.writes
    assert fake.locked is True
    assert "cxas.lock" in fake.metadata

    # When validation passes, release_lock unlocks and records updated last_app
    seen_etags: list[str] = []
    assert (
        store.release_lock(
            "bob",
            force=True,
            validate_app=lambda app: seen_etags.append(app.etag),
        )
        is True
    )
    assert seen_etags == ["etag-1"]
    assert fake.locked is False
    assert store.last_app is not None
    assert store.last_app.etag == "etag-2"

    # Fallback (non-atomic) unlock path also records final updated last_app
    fake_legacy = _FakeApps(
        metadata={"cxas.lock": json.dumps({"by": "alice", "until": future})},
        locked=True,
        reject_atomic_locked_write=True,
    )
    legacy_store = AppMetadataStore(
        APP_NAME, apps=fake_legacy, retry_backoff=0.0, user="bob"
    )
    assert legacy_store.release_lock("bob", force=True) is True
    assert fake_legacy.locked is False
    assert legacy_store.last_app is not None
    assert legacy_store.last_app.etag == fake_legacy.etag
