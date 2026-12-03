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

"""Shared pytest fixtures for cxas_scrapi unit tests."""

from __future__ import annotations

import tempfile
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from collections.abc import Iterator


@pytest.fixture(autouse=True)
def _isolate_lock_tmp(
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[None]:
    lock_tmp = tmp_path_factory.mktemp("artifact_locks")
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("TMPDIR", str(lock_tmp))
        mp.setattr(tempfile, "tempdir", str(lock_tmp))
        yield
