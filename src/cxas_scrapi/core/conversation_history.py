"""ConversationHistory class for CXAS Scrapi."""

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

from __future__ import annotations

import datetime
import itertools
import logging
import re
import typing
from collections.abc import Iterable, Iterator, Mapping
from typing import Any

import pandas as pd
import yaml
from google.cloud.ces_v1beta import AgentServiceClient, types

from cxas_scrapi.core.common import Common
from cxas_scrapi.utils.latency_parser import LatencyParser

logger = logging.getLogger(__name__)

_TIME_FILTER_UNITS: dict[str, str] = {
    "d": "days",
    "h": "hours",
    "m": "minutes",
}
_CONVERSATION_RESOURCE_RE = re.compile(
    r"^projects/[^/]+/locations/[^/]+/apps/[^/]+/conversations/[^/]+$"
)


def _valid_source_names() -> tuple[str, ...]:
    """Returns valid ``Conversation.Source`` names (excluding unspecified)."""
    return tuple(
        name
        for name in types.Conversation.Source.__members__
        if name != "SOURCE_UNSPECIFIED"
    )


class ConversationHistory(Common):
    """Core Class for managing Conversation History."""

    def __init__(
        self,
        app_name: str | None = None,
        creds_path: str | None = None,
        creds_dict: dict[str, str] | None = None,
        creds: Any = None,
        scope: list[str] | None = None,
        transport: str | None = None,
        **kwargs: typing.Any,
    ) -> None:
        """Initializes the client.

        Args:
            transport: `"grpc"` or `"rest"`, defaulting to the
                `CES_TRANSPORT` environment variable. Conversations that
                include audio routinely exceed gRPC's 4 MB response limit,
                so use `"rest"` when fetching whole conversations.
        """
        super().__init__(
            creds_path=creds_path,
            creds_dict=creds_dict,
            creds=creds,
            scope=scope,
            **kwargs,
        )

        self.app_name = app_name
        self.client_options = self._get_client_options(self.app_name)
        self.client = AgentServiceClient(
            transport=self.get_grpc_transport(
                AgentServiceClient, transport_type=transport
            ),
            client_info=self.client_info,
        )

    @staticmethod
    def parse_conversation_to_yaml(filepath: typing.Any) -> typing.Any:
        """Parses a direct CXAS Conversation History textproto into the
        target FDE YAML format."""
        with open(filepath) as f:
            text = f.read()

        parsed = Common.parse_textproto(text)
        return ConversationHistory.conversation_dict_to_yaml(parsed)

    @staticmethod
    def conversation_dict_to_yaml(conv_dict: typing.Any) -> typing.Any:
        """Parses a direct CXAS Conversation History dictionary into the
        target FDE YAML format."""

        turns = conv_dict.get("turns", [])
        if not isinstance(turns, list):
            turns = [turns]

        out_yaml = {
            "name": "Converted_Conversation",
            "turns": [],
            "expectations": [],
            "mocks": [],
        }

        for turn in turns:
            messages = turn.get("messages", [])
            for message in messages:
                role = message.get("role", "")
                chunks = message.get("chunks", [])
                text = " ".join(
                    [c.get("text", "") for c in chunks if "text" in c]
                )
                if text:
                    # role = "agent name" for agent responses and tool calls
                    out_yaml["turns"].append({role: text})

                for chunk in chunks:
                    if "tool_call" in chunk:
                        tool_call = chunk["tool_call"]
                        tool_name = tool_call.get(
                            "display_name",
                            tool_call.get("name", tool_call.get("tool", "")),
                        )
                        tool_args = Common.unwrap_struct(
                            tool_call.get("args", {})
                        )
                        out_yaml["turns"].append(
                            {
                                "tool_call": {
                                    "tool": tool_name,
                                    "args": tool_args,
                                }
                            }
                        )
                    elif "tool_response" in chunk:
                        tool_response = chunk["tool_response"]
                        tool_name = tool_response.get(
                            "display_name",
                            tool_response.get(
                                "name", tool_response.get("tool", "")
                            ),
                        )
                        tool_response = Common.unwrap_struct(
                            tool_response.get("response", {})
                        )
                        out_yaml["mocks"].append(
                            {
                                "tool_response": {
                                    "tool": tool_name,
                                    "response": tool_response,
                                }
                            }
                        )

        return out_yaml

    def _require_app_name(self, action: str) -> str:
        """Validates and normalizes ``self.app_name`` for an app-scoped RPC."""
        if not isinstance(self.app_name, str):
            raise ValueError(f"app_name must be configured to {action}.")
        parent = self.app_name.strip().rstrip("/")
        if not parent:
            raise ValueError(f"app_name must be configured to {action}.")
        return parent

    def _normalize_conversation_name(self, conversation_id: str) -> str:
        """Normalizes a conversation ID or full resource name."""
        if not isinstance(conversation_id, str):
            raise TypeError("conversation_id must be a string")
        stripped = conversation_id.strip()
        if not stripped:
            raise ValueError("conversation_id must not be empty")
        if stripped.startswith("projects/"):
            cid = stripped.rstrip("/")
            if not _CONVERSATION_RESOURCE_RE.match(cid):
                raise ValueError(
                    "Malformed conversation resource name: "
                    f"{conversation_id!r}."
                )
            return cid
        if "/" in stripped:
            raise ValueError(
                f"Invalid conversation_id {conversation_id!r}: bare "
                "conversation IDs must not contain '/'."
            )
        parent = self._require_app_name("resolve bare conversation IDs")
        return f"{parent}/conversations/{stripped}"

    @staticmethod
    def _resolve_source(
        source: str | types.Conversation.Source,
    ) -> types.Conversation.Source:
        """Resolves and validates a conversation source enum or string."""
        valid_choices = ", ".join(_valid_source_names())
        if isinstance(source, types.Conversation.Source):
            if source == types.Conversation.Source.SOURCE_UNSPECIFIED:
                raise ValueError(
                    "Invalid conversation source 'SOURCE_UNSPECIFIED'. "
                    f"Expected one of: {valid_choices}."
                )
            return source
        if isinstance(source, str):
            member = types.Conversation.Source.__members__.get(
                source.strip().upper()
            )
            if (
                member is None
                or member == types.Conversation.Source.SOURCE_UNSPECIFIED
            ):
                raise ValueError(
                    f"Invalid conversation source {source!r}. "
                    f"Expected one of: {valid_choices}."
                )
            return member
        raise ValueError(
            f"Invalid conversation source {source!r}. "
            f"Expected one of: {valid_choices}."
        )

    @staticmethod
    def _parse_time_filter(time_filter: str) -> datetime.timedelta:
        """Parses and validates a relative ``time_filter`` like ``'7d'``."""
        if not isinstance(time_filter, str):
            raise ValueError(
                f"Invalid time_filter {time_filter!r}. "
                "Expected a positive integer followed by 'd', 'h', or 'm' "
                "(e.g. '7d', '24h', '30m')."
            )
        raw = time_filter.strip().lower()
        unit = raw[-1:] if raw else ""
        amount_str = raw[:-1]
        if (
            unit not in _TIME_FILTER_UNITS
            or not amount_str
            or not amount_str.isascii()
            or not amount_str.isdigit()
        ):
            raise ValueError(
                f"Invalid time_filter {time_filter!r}. "
                "Expected a positive integer followed by 'd', 'h', or 'm' "
                "(e.g. '7d', '24h', '30m')."
            )
        amount = int(amount_str)
        if amount <= 0:
            raise ValueError(
                f"Invalid time_filter {time_filter!r}. "
                "Duration must be greater than zero."
            )
        try:
            return datetime.timedelta(**{_TIME_FILTER_UNITS[unit]: amount})
        except OverflowError as err:
            raise ValueError(
                f"Invalid time_filter {time_filter!r}: duration out of range."
            ) from err

    @staticmethod
    def _validate_max_items(max_items: int | None) -> int | None:
        """Validates an optional non-negative integer item cap."""
        if max_items is None:
            return None
        if (
            isinstance(max_items, bool)
            or not isinstance(max_items, int)
            or max_items < 0
        ):
            raise ValueError("max_items must be a non-negative integer")
        return max_items

    def _build_list_conversations_request(
        self,
        parent: str,
        time_filter: str | None = None,
        source_filter: str | types.Conversation.Source | None = None,
        extra_filter: str | None = None,
        sources: Iterable[str | types.Conversation.Source] | None = None,
        page_size: int | None = None,
    ) -> types.ListConversationsRequest:
        """Builds a ``ListConversationsRequest`` from filter parameters."""
        filter_str = None
        if time_filter is not None and time_filter != "":
            delta = self._parse_time_filter(time_filter)
            now = datetime.datetime.now(datetime.timezone.utc)
            try:
                past = now - delta
            except OverflowError as err:
                raise ValueError(
                    f"Invalid time_filter {time_filter!r}: "
                    "duration out of range."
                ) from err
            formatted_time = past.strftime("%Y-%m-%dT%H:%M:%SZ")
            filter_str = f'start_time > "{formatted_time}"'

        if extra_filter:
            filter_str = (
                f"{filter_str} AND {extra_filter}"
                if filter_str
                else extra_filter
            )

        request_kwargs: dict[str, Any] = {
            "parent": parent,
            "filter": filter_str,
        }

        if page_size is not None:
            request_kwargs["page_size"] = page_size

        resolved_source = (
            self._resolve_source(source_filter)
            if source_filter is not None and source_filter != ""
            else None
        )

        source_enums: list[types.Conversation.Source] = []
        if sources is not None:
            if isinstance(sources, (str, bytes, bytearray, Mapping)):
                raise TypeError(
                    "sources must be an iterable of conversation sources, "
                    "not a single str, bytes, or mapping; use source_filter "
                    "for a single source."
                )
            source_enums = [self._resolve_source(s) for s in sources]

        if source_enums:
            request_kwargs["sources"] = source_enums
        elif resolved_source is not None:
            request_kwargs["source"] = resolved_source

        return types.ListConversationsRequest(**request_kwargs)

    def iter_conversations(
        self,
        time_filter: str | None = None,
        source_filter: str | types.Conversation.Source | None = None,
        extra_filter: str | None = None,
        sources: Iterable[str | types.Conversation.Source] | None = None,
        page_size: int | None = None,
        max_items: int | None = None,
    ) -> Iterator[types.Conversation]:
        """Lazily iterates conversations in the configured app.

        Args:
            time_filter: An optional relative time filter (e.g. '7d',
                '24h', '30m'). Raises ``ValueError`` on unrecognized formats.
            source_filter: An optional ``types.Conversation.Source`` enum or
                string filter (``LIVE``, ``SIMULATOR``, ``EVAL``,
                ``AGENT_TOOL``). Maps to the singular ``source`` field.
            extra_filter: An optional raw AIP-160 filter expression that is
                ANDed with the computed time filter (e.g. a
                ``ces_transcript.search("...")`` clause for content search).
            sources: An optional iterable of ``types.Conversation.Source``
                enums or strings mapped to the repeated ``sources`` field
                (e.g. ``["LIVE", "SIMULATOR"]``). If non-empty, takes
                precedence over ``source_filter``.
            page_size: An optional server-side page size hint.
            max_items: Optional non-negative cap on total conversations
                yielded. Stops consuming the pager once reached without
                fetching subsequent pages. When ``0``, returns an empty
                iterator without issuing an RPC.

        Returns:
            A lazy iterator of ``types.Conversation`` objects.

        Raises:
            ValueError: If ``app_name`` is not configured, ``max_items`` is
                negative or not an integer, ``time_filter`` is unrecognized or
                out of range, or ``source_filter`` / any entry in ``sources``
                is invalid.
            TypeError: If ``sources`` is a ``str``, ``bytes``, ``bytearray``,
                or ``Mapping`` instead of an iterable of conversation sources.
        """
        parent = self._require_app_name("list conversations")
        validated_max = self._validate_max_items(max_items)
        request = self._build_list_conversations_request(
            parent=parent,
            time_filter=time_filter,
            source_filter=source_filter,
            extra_filter=extra_filter,
            sources=sources,
            page_size=page_size,
        )
        if validated_max == 0:
            return iter(())

        pager = self.client.list_conversations(request=request)
        if validated_max is not None:
            return itertools.islice(iter(pager), validated_max)
        return iter(pager)

    def list_conversations(
        self,
        time_filter: str | None = None,
        source_filter: str | types.Conversation.Source | None = None,
        extra_filter: str | None = None,
        sources: Iterable[str | types.Conversation.Source] | None = None,
        page_size: int | None = None,
        max_items: int | None = None,
    ) -> list[types.Conversation]:
        """Lists conversations in the configured app.

        Args:
            time_filter: An optional relative time filter (e.g. '7d',
                '24h', '30m'). Raises ``ValueError`` on unrecognized formats.
            source_filter: An optional ``types.Conversation.Source`` enum or
                string filter (``LIVE``, ``SIMULATOR``, ``EVAL``,
                ``AGENT_TOOL``). Maps to the singular ``source`` field.
            extra_filter: An optional raw AIP-160 filter expression that is
                ANDed with the computed time filter (e.g. a
                ``ces_transcript.search("...")`` clause for content search).
            sources: An optional iterable of ``types.Conversation.Source``
                enums or strings mapped to the repeated ``sources`` field
                (e.g. ``["LIVE", "SIMULATOR"]``). If non-empty, takes
                precedence over ``source_filter``.
            page_size: An optional server-side page size hint.
            max_items: Optional non-negative cap on total conversations
                returned. Stops consuming the pager once reached without
                fetching subsequent pages.

        Returns:
            List of ``types.Conversation`` objects.

        Raises:
            ValueError: If ``app_name`` is not configured, ``max_items`` is
                negative or not an integer, ``time_filter`` is unrecognized or
                out of range, or ``source_filter`` / any entry in ``sources``
                is invalid.
            TypeError: If ``sources`` is a ``str``, ``bytes``, ``bytearray``,
                or ``Mapping`` instead of an iterable of conversation sources.
        """
        return list(
            self.iter_conversations(
                time_filter=time_filter,
                source_filter=source_filter,
                extra_filter=extra_filter,
                sources=sources,
                page_size=page_size,
                max_items=max_items,
            )
        )

    def get_latency_metrics_dfs(
        self,
        time_filter: str = "7d",
        source_filter: str | None = None,
        limit: int = 50,
    ) -> dict[str, pd.DataFrame]:
        """Generates latency metrics DataFrames from recent conversation traces.

        Args:
            time_filter: Relative timeframe to fetch (e.g. '7d', '24h').
            source_filter: Optional source environment to filter by (e.g.
                'LIVE', 'SIMULATOR').
            limit: Maximum number of conversations to retrieve and parse.

        Returns:
            Dictionary containing DataFrames: tool_summary, tool_details,
            callback_summary, callback_details, guardrail_summary,
            guardrail_details
        """
        limit = int(limit) if limit is not None else 50

        convs = self.list_conversations(
            time_filter=time_filter,
            source_filter=source_filter,
            max_items=max(limit, 0),
        )
        if not convs:
            logger.warning(
                f"No conversations found for time_filter: {time_filter} "
                f"and source_filter: {source_filter}"
            )
            return {
                "tool_summary": pd.DataFrame(),
                "tool_details": pd.DataFrame(),
                "callback_summary": pd.DataFrame(),
                "callback_details": pd.DataFrame(),
                "guardrail_summary": pd.DataFrame(),
                "guardrail_details": pd.DataFrame(),
                "llm_summary": pd.DataFrame(),
                "llm_details": pd.DataFrame(),
            }

        # Extract the string IDs, limiting to the requested amount
        conv_ids = [c.name.split("/")[-1] for c in convs[:limit]]

        traces = LatencyParser.fetch_conversation_traces(
            conv_ids, self.get_conversation
        )
        return LatencyParser.extract_trace_metrics(
            traces, context_type="conversation"
        )

    def get_conversation(
        self,
        conversation_id: str,
        *,
        source: str | types.Conversation.Source | None = None,
        timeout: float | None = None,
    ) -> types.Conversation:
        """Gets a specific conversation by its ID or full resource name.

        Args:
            conversation_id: Conversation ID or full resource name.
            source: Optional conversation source enum or string (``LIVE``,
                ``SIMULATOR``, ``EVAL``, ``AGENT_TOOL``). When omitted, CES
                searches across all sources.
            timeout: Optional RPC timeout in seconds.

        Returns:
            The matching ``types.Conversation`` message.

        Raises:
            ValueError: If ``conversation_id`` is empty or malformed,
                ``app_name`` is not configured when resolving a bare ID, or
                ``source`` is invalid.
            TypeError: If ``conversation_id`` is not a string.
        """
        name = self._normalize_conversation_name(conversation_id)
        request_kwargs: dict[str, Any] = {"name": name}
        if source is not None:
            request_kwargs["source"] = self._resolve_source(source)

        request = types.GetConversationRequest(**request_kwargs)
        if timeout is not None:
            return self.client.get_conversation(
                request=request, timeout=timeout
            )
        return self.client.get_conversation(request=request)

    def delete_conversation(
        self,
        conversation_id: str,
        *,
        source: str | types.Conversation.Source | None = None,
        timeout: float | None = None,
    ) -> None:
        """Deletes a specific conversation by its ID or full resource name.

        Args:
            conversation_id: Conversation ID or full resource name.
            source: Optional conversation source enum or string (``LIVE``,
                ``SIMULATOR``, ``EVAL``, ``AGENT_TOOL``). When omitted, CES
                defaults to ``LIVE``; pass ``source`` explicitly to delete
                ``SIMULATOR``, ``EVAL``, or ``AGENT_TOOL`` conversations.
            timeout: Optional RPC timeout in seconds.

        Raises:
            ValueError: If ``conversation_id`` is empty or malformed,
                ``app_name`` is not configured when resolving a bare ID, or
                ``source`` is invalid.
            TypeError: If ``conversation_id`` is not a string.
        """
        name = self._normalize_conversation_name(conversation_id)
        request_kwargs: dict[str, Any] = {"name": name}
        if source is not None:
            request_kwargs["source"] = self._resolve_source(source)

        request = types.DeleteConversationRequest(**request_kwargs)
        if timeout is not None:
            self.client.delete_conversation(request=request, timeout=timeout)
        else:
            self.client.delete_conversation(request=request)

    def export_conversation_to_yaml(self, conversation_id: str) -> str:
        """
        Fetches a specific conversation and exports it to the FDE YAML format.

        Args:
            conversation_id: Full resource name or ID of the conversation.

        Returns:
            A string containing the formatted YAML.
        """
        conv_obj = self.get_conversation(conversation_id=conversation_id)
        # Convert to dictionary
        conv_dict = type(conv_obj).to_dict(conv_obj)
        out_yaml_dict = ConversationHistory.conversation_dict_to_yaml(conv_dict)
        return yaml.dump(out_yaml_dict, sort_keys=False, allow_unicode=True)
