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


"""Core Changelogs class for CXAS Scrapi."""

import itertools
import typing
from collections.abc import Iterator

from google.cloud.ces_v1beta import types

from cxas_scrapi.core.agents import Agents


class Changelogs(Agents):
    """Core Class for managing Changelog Resources."""

    def __init__(self, app_name: str, **kwargs: typing.Any) -> None:
        """Initializes the Changelogs client.

        Args:
            app_name: The full resource name of the parent App
                (projects/PROJECT_ID/locations/LOCATION/apps/APP_ID).
        """
        # We inherit from Agents because it holds the AgentServiceClient
        # which contains changelog methods
        super().__init__(app_name=app_name, **kwargs)
        self.app_name = app_name
        self.resource_type = "changelogs"

    def iter_changelogs(
        self,
        *,
        page_size: int = 200,
        filter_str: str | None = None,
    ) -> Iterator[types.Changelog]:
        """Lazily yields changelogs within the app (newest-first by default)."""
        request_kwargs: dict[str, typing.Any] = {
            "parent": self.app_name,
            "page_size": page_size,
        }
        if filter_str:
            request_kwargs["filter"] = filter_str
        request = types.ListChangelogsRequest(**request_kwargs)
        return iter(self.client.list_changelogs(request=request))

    def list_changelogs(
        self,
        *,
        page_size: int = 200,
        filter_str: str | None = None,
        max_items: int | None = None,
    ) -> list[types.Changelog]:
        """Lists changelogs within the app."""
        it = self.iter_changelogs(page_size=page_size, filter_str=filter_str)
        if max_items is not None:
            return list(itertools.islice(it, max_items))
        return list(it)

    def get_changelog(self, changelog_id: str) -> types.Changelog:
        """Gets a specific changelog."""
        request = types.GetChangelogRequest(
            name=f"{self.app_name}/changelogs/{changelog_id}"
        )
        return self.client.get_changelog(request=request)
