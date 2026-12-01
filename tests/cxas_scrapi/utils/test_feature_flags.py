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

"""Unit tests for experimental feature flags."""

import pytest

from cxas_scrapi.utils.feature_flags import (
    ENV_EXPERIMENTAL_PROFILES,
    is_profiles_enabled,
)


@pytest.mark.parametrize("value", ["1", "true", "YES", " true "])
def test_is_profiles_enabled_truthy(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv(ENV_EXPERIMENTAL_PROFILES, value)
    assert is_profiles_enabled() is True


@pytest.mark.parametrize("value", ["", "0", "no", "false"])
def test_is_profiles_enabled_falsy(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv(ENV_EXPERIMENTAL_PROFILES, value)
    assert is_profiles_enabled() is False


def test_is_profiles_enabled_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(ENV_EXPERIMENTAL_PROFILES, raising=False)
    assert is_profiles_enabled() is False
