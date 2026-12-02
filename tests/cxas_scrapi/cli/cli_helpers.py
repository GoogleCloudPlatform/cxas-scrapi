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

"""Shared non-fixture helpers and isolated subprocess harnesses for CLI tests."""

from __future__ import annotations

import argparse
import base64
import contextlib
import copy
import importlib
import io
import json
import sys
import zipfile
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar, NamedTuple, TypedDict

if TYPE_CHECKING:
    from collections.abc import Callable
    from types import ModuleType

    import pytest

BASE_COMMIT = "5278cea80181b3cff0c190f94f097e221b2e01fc"
REPO_ROOT = Path(__file__).resolve().parents[3]
CLI_HELPERS_PATH = Path(__file__).resolve()
BUILD_PACKAGE_NAME = "cxas_scrapi.build"
BUILD_PACKAGE_PREFIX = f"{BUILD_PACKAGE_NAME}."

CallRecord = tuple[str, dict[str, str | None]]
_PUSH_RUNTIME_ERRORS = (OSError, ValueError, RuntimeError, TypeError, KeyError)


class LintResult(TypedDict):
    """Captured stdout/stderr/returncode of a single ``cxas lint --json`` run."""

    returncode: int
    stdout: str
    stderr: str


@dataclass(frozen=True)
class ZipEntry:
    """Normalized file entry extracted from an uploaded ZIP archive."""

    name: str
    data: bytes
    mode: int


def extract_zip_entries(zip_bytes: bytes) -> dict[str, ZipEntry]:
    """Extract file entries (name, bytes, POSIX mode bits) from ZIP bytes."""
    with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
        return {
            info.filename: ZipEntry(
                name=info.filename,
                data=zf.read(info.filename),
                mode=(info.external_attr >> 16) & 0o777,
            )
            for info in zf.infolist()
            if not info.is_dir()
        }


def loaded_build_modules() -> list[str]:
    """Return sorted names of currently imported ``cxas_scrapi.build`` modules."""
    names = sorted(sys.modules)
    return [
        name
        for name in names
        if name == BUILD_PACKAGE_NAME or name.startswith(BUILD_PACKAGE_PREFIX)
    ]


def clear_build_modules(monkeypatch: pytest.MonkeyPatch) -> None:
    """Remove ``cxas_scrapi.build`` modules from ``sys.modules`` for a test."""
    for mod_name in loaded_build_modules():
        monkeypatch.delitem(sys.modules, mod_name, raising=False)


class _FakeResponse:
    def __init__(self, name: str, warnings: list[str] | None = None) -> None:
        self.name = name
        self.warnings = warnings or []


class _FakeOperation:
    def __init__(self, response: _FakeResponse) -> None:
        self._response = response
        self.result_calls = 0

    def result(self) -> _FakeResponse:
        self.result_calls += 1
        return self._response


class _FakeVersion(NamedTuple):
    name: str


@dataclass(kw_only=True)
class RecordingVersions:
    """Stand-in ``Versions`` client bound to a ``RecordingAppsClient``."""

    app_name: str
    creds: Any = None
    recorder: ClassVar[RecordingAppsClient]

    def create_version(
        self,
        *,
        display_name: str | None = None,
        description: str | None = None,
    ) -> _FakeVersion:
        payload: dict[str, str | None] = {
            "app_name": self.app_name,
            "display_name": display_name,
            "description": description,
        }
        self.recorder.calls.append(("create_version", payload))
        return _FakeVersion(name=f"{self.app_name}/versions/v1")


class RecordingAppsClient:
    """Mock ``Apps`` client recording ordered API calls and uploaded ZIPs."""

    def __init__(
        self,
        *,
        imported_app_name: str = "projects/p/locations/us/apps/app-1",
        warnings: list[str] | None = None,
        import_error: Exception | None = None,
    ) -> None:
        self.creds = object()
        self.imported_app_name = imported_app_name
        self.warnings = list(warnings or [])
        self.import_error = import_error
        self.calls: list[CallRecord] = []
        self.uploaded_zips: list[bytes] = []

    def import_app(
        self,
        *,
        app_name: str,
        app_content: bytes,
        conflict_strategy: str | None = None,
    ) -> _FakeOperation:
        self.uploaded_zips.append(app_content)
        payload: dict[str, str | None] = {
            "app_name": app_name,
            "conflict_strategy": conflict_strategy,
        }
        self.calls.append(("import_app", payload))
        if self.import_error is not None:
            raise self.import_error
        return _FakeOperation(
            _FakeResponse(name=app_name, warnings=self.warnings)
        )

    def import_as_new_app(
        self, *, display_name: str | None, app_content: bytes
    ) -> _FakeOperation:
        self.uploaded_zips.append(app_content)
        payload: dict[str, str | None] = {"display_name": display_name}
        self.calls.append(("import_as_new_app", payload))
        if self.import_error is not None:
            raise self.import_error
        return _FakeOperation(
            _FakeResponse(name=self.imported_app_name, warnings=self.warnings)
        )

    def make_versions_cls(self) -> type[RecordingVersions]:
        """Return a ``Versions`` stand-in recording calls on this client."""

        class _BoundRecordingVersions(RecordingVersions):
            pass

        _BoundRecordingVersions.recorder = self
        return _BoundRecordingVersions


@dataclass(frozen=True)
class PushInvocation:
    """Parameters passed to both baseline and live ``_app_push``."""

    target_app_name: str | None = None
    identifier: str | None = None
    display_name: str | None = "Parity App"
    env_file: str | None = None
    overwrite: bool = False
    create_version: bool = False
    version_name: str | None = None
    version_description: str | None = None


@dataclass(frozen=True)
class PushOutcome:
    """Normalized outcome of a single ``_app_push`` call."""

    returned: str | None
    exc_type: str | None
    exit_code: int | str | None


@dataclass(frozen=True)
class PushRun:
    """JSON-portable record of one ``_app_push`` run (baseline or live)."""

    outcome: PushOutcome
    calls: list[CallRecord]
    uploaded_zips: list[bytes]
    created_version_name: str | None

    def to_json(self) -> str:
        payload = {
            "outcome": asdict(self.outcome),
            "calls": self.calls,
            "uploaded_zips": [
                base64.b64encode(z).decode("ascii") for z in self.uploaded_zips
            ],
            "created_version_name": self.created_version_name,
        }
        return json.dumps(payload)

    @classmethod
    def from_json(cls, text: str) -> PushRun:
        data = json.loads(text)
        calls: list[CallRecord] = [
            (str(method), dict(kwargs)) for method, kwargs in data["calls"]
        ]
        return cls(
            outcome=PushOutcome(**data["outcome"]),
            calls=calls,
            uploaded_zips=[base64.b64decode(z) for z in data["uploaded_zips"]],
            created_version_name=data["created_version_name"],
        )


def _invoke_push(
    push_fn: Callable[..., str | None],
    app_dir: Path,
    client: RecordingAppsClient,
    spec: PushInvocation,
    ns: argparse.Namespace,
) -> PushOutcome:
    try:
        returned = push_fn(
            app_dir=str(app_dir),
            apps_client=client,
            target_app_name=spec.target_app_name,
            identifier=spec.identifier,
            display_name=spec.display_name,
            env_file=spec.env_file,
            args=ns,
        )
        return PushOutcome(returned=returned, exc_type=None, exit_code=None)
    except SystemExit as exc:
        return PushOutcome(
            returned=None, exc_type="SystemExit", exit_code=exc.code
        )
    except _PUSH_RUNTIME_ERRORS as exc:
        return PushOutcome(
            returned=None, exc_type=type(exc).__name__, exit_code=None
        )


def run_push_in_process(
    app_mod: ModuleType, app_dir: Path, spec: PushInvocation
) -> PushRun:
    """Run ``app_mod._app_push`` with a recording ``Apps``/``Versions`` pair."""
    client = RecordingAppsClient()
    ns = argparse.Namespace(
        overwrite=spec.overwrite,
        create_version=spec.create_version,
        version_name=spec.version_name,
        version_description=spec.version_description,
    )
    try:
        versions_mod: Any = importlib.import_module(
            "cxas_scrapi.cli.archive_push"
        )
    except ModuleNotFoundError:
        versions_mod = app_mod
    original_versions = versions_mod.Versions
    versions_mod.Versions = client.make_versions_cls()
    try:
        outcome = _invoke_push(app_mod._app_push, app_dir, client, spec, ns)
    finally:
        versions_mod.Versions = original_versions
    return PushRun(
        outcome=outcome,
        calls=copy.deepcopy(client.calls),
        uploaded_zips=list(client.uploaded_zips),
        created_version_name=getattr(ns, "created_version_name", None),
    )


class _FakeExportResponse(NamedTuple):
    app_content: bytes


class _FakeLro:
    def __init__(self, app_content: bytes) -> None:
        self._content = app_content
        self.completed = False

    def result(self) -> _FakeExportResponse:
        self.completed = True
        return _FakeExportResponse(self._content)


def _install_stub_apps(zip_bytes: bytes) -> None:
    app_mod = importlib.import_module("cxas_scrapi.cli.app")

    class _StubApps:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            self.creds = None
            self.exported: list[tuple[str, str | None]] = []

        def export_app(
            self,
            *,
            app_name: str,
            app_version: str | None = None,
        ) -> _FakeLro:
            self.exported.append((app_name, app_version))
            return _FakeLro(zip_bytes)

    app_mod.Apps = _StubApps


def _invoke_main_once(main_mod: ModuleType, cli_args: list[str]) -> int:
    sys.argv = ["cxas", *cli_args]
    try:
        main_mod.main()
    except SystemExit as exc:
        code = exc.code
        return code if isinstance(code, int) else (1 if code else 0)
    return 0


def _run_batch_lint(main_mod: ModuleType, app_dirs: list[str]) -> int:
    results: dict[str, LintResult] = {}
    for app_dir in app_dirs:
        out_buf, err_buf = io.StringIO(), io.StringIO()
        with (
            contextlib.redirect_stdout(out_buf),
            contextlib.redirect_stderr(err_buf),
        ):
            rc = _invoke_main_once(main_mod, ["lint", "--json", app_dir])
        results[app_dir] = {
            "returncode": rc,
            "stdout": out_buf.getvalue(),
            "stderr": err_buf.getvalue(),
        }
    sys.stdout.write(json.dumps(results))
    return 0


def _run_cli_harness(argv: list[str]) -> int:
    sep = argv.index("--")
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--expect-src", required=True)
    parser.add_argument("--pull-zip")
    parser.add_argument("--batch-lint", action="store_true")
    ns = parser.parse_args(argv[:sep])
    expect_src = Path(ns.expect_src).resolve()
    pull_zip = Path(ns.pull_zip).resolve() if ns.pull_zip else None
    cli_args = argv[sep + 1 :]

    main_mod = importlib.import_module("cxas_scrapi.cli.main")
    assert main_mod.__file__ is not None
    loaded_from = Path(main_mod.__file__).resolve()
    if not loaded_from.is_relative_to(expect_src):
        sys.stderr.write(
            f"Harness loaded {loaded_from} instead of {expect_src}\n"
        )
        return 98

    if pull_zip is not None:
        _install_stub_apps(pull_zip.read_bytes())

    exit_code = (
        _run_batch_lint(main_mod, cli_args)
        if ns.batch_lint
        else _invoke_main_once(main_mod, cli_args)
    )

    if loaded_build_modules():
        sys.stderr.write("ERROR: cxas_scrapi.build was imported!\n")
        return 99
    return exit_code


def _run_push_harness(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--expect-src", required=True)
    parser.add_argument("--app-dir", required=True)
    parser.add_argument("--spec-json", required=True)
    parser.add_argument("--out", required=True)
    ns = parser.parse_args(argv)

    app_mod = importlib.import_module("cxas_scrapi.cli.app")
    assert app_mod.__file__ is not None
    loaded_from = Path(app_mod.__file__).resolve()
    expected = Path(ns.expect_src).resolve()
    if not loaded_from.is_relative_to(expected):
        print(
            f"baseline resolved cxas_scrapi from {loaded_from}, "
            f"expected a path under {expected}",
            file=sys.stderr,
        )
        return 2
    spec = PushInvocation(**json.loads(ns.spec_json))
    run = run_push_in_process(app_mod, Path(ns.app_dir), spec)
    Path(ns.out).write_text(run.to_json(), encoding="utf-8")
    return 0


def _harness_main(argv: list[str]) -> int:
    mode, rest = argv[0], argv[1:]
    handlers = {"cli": _run_cli_harness, "push": _run_push_harness}
    if mode not in handlers:
        sys.stderr.write(f"Unknown harness mode: {mode}\n")
        return 2
    return handlers[mode](rest)


if __name__ == "__main__":
    raise SystemExit(_harness_main(sys.argv[1:]))
