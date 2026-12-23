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

import typing
from unittest.mock import MagicMock, patch

import pytest
from google.cloud.ces_v1beta import types

from cxas_scrapi.core.conversation_history import ConversationHistory


@patch("cxas_scrapi.core.conversation_history.AgentServiceClient")
def test_conversation_list(mock_client_cls: typing.Any) -> None:
    """Test ConversationHistory.list_conversations."""
    mock_client = mock_client_cls.return_value
    mock_conv = MagicMock()
    mock_conv.name = "projects/p/locations/l/apps/a/conversations/c1"

    mock_response = [mock_conv]
    mock_client.list_conversations.return_value = mock_response

    conv_client = ConversationHistory(app_name="projects/p/locations/l/apps/a")
    res = conv_client.list_conversations()

    assert len(res) == 1
    assert res[0].name == "projects/p/locations/l/apps/a/conversations/c1"
    mock_client.list_conversations.assert_called_once()


@patch("cxas_scrapi.core.conversation_history.AgentServiceClient")
def test_list_conversations_extra_filter_and_sources(
    mock_client_cls: typing.Any,
) -> None:
    """extra_filter is ANDed with the time filter; sources map to enums."""
    mock_client = mock_client_cls.return_value
    mock_client.list_conversations.return_value = []

    conv_client = ConversationHistory(app_name="projects/p/locations/l/apps/a")
    conv_client.list_conversations(
        time_filter="7d",
        extra_filter='ces_transcript.search("hi")',
        sources=["LIVE", "SIMULATOR"],
        page_size=15,
    )

    request = mock_client.list_conversations.call_args.kwargs["request"]
    assert request.filter.startswith('start_time > "')
    assert request.filter.endswith('AND ces_transcript.search("hi")')
    assert request.page_size == 15
    assert list(request.sources) == [
        types.Conversation.Source.LIVE,
        types.Conversation.Source.SIMULATOR,
    ]


@patch("cxas_scrapi.core.conversation_history.AgentServiceClient")
def test_list_conversations_extra_filter_only(
    mock_client_cls: typing.Any,
) -> None:
    """extra_filter alone (no time filter) becomes the whole filter."""
    mock_client = mock_client_cls.return_value
    mock_client.list_conversations.return_value = []

    conv_client = ConversationHistory(app_name="projects/p/locations/l/apps/a")
    conv_client.list_conversations(extra_filter='ces_transcript.search("hi")')

    request = mock_client.list_conversations.call_args.kwargs["request"]
    assert request.filter == 'ces_transcript.search("hi")'


@patch("cxas_scrapi.core.conversation_history.AgentServiceClient")
def test_conversation_get(mock_client_cls: typing.Any) -> None:
    """Test ConversationHistory.get_conversation."""
    mock_client = mock_client_cls.return_value
    mock_conv = MagicMock()
    mock_conv.name = "projects/p/locations/l/apps/a/conversations/c1"
    mock_client.get_conversation.return_value = mock_conv

    conv_client = ConversationHistory(app_name="projects/p/locations/l/apps/a")
    res = conv_client.get_conversation("c1")

    assert res.name == "projects/p/locations/l/apps/a/conversations/c1"
    # Should prefix with app_name if not present
    mock_client.get_conversation.assert_called_once()


@patch("cxas_scrapi.core.conversation_history.AgentServiceClient")
def test_conversation_get_forwards_timeout(mock_client_cls: typing.Any) -> None:
    """Explicit timeout is forwarded to the underlying GAPIC RPC."""
    mock_client = mock_client_cls.return_value
    conv_client = ConversationHistory(app_name="projects/p/locations/l/apps/a")

    conv_client.get_conversation("c1", timeout=20.0)

    assert mock_client.get_conversation.call_args.kwargs["timeout"] == 20.0


def test_conversation_dict_to_yaml() -> None:
    """Test static method conversation_dict_to_yaml."""
    conv_dict = {
        "turns": [
            {"messages": [{"role": "user", "chunks": [{"text": "hi"}]}]},
            {
                "messages": [
                    {"role": r"root_agent", "chunks": [{"text": "hello"}]}
                ]
            },
            {
                "messages": [
                    {
                        "role": "root_agent",
                        "chunks": [
                            {
                                "tool_call": {
                                    "display_name": "my_tool",
                                    "args": {"param1": "val1"},
                                }
                            }
                        ],
                    }
                ]
            },
            {
                "messages": [
                    {
                        "role": "user",
                        "chunks": [
                            {
                                "tool_response": {
                                    "display_name": "my_tool",
                                    "response": {"result": "success"},
                                }
                            }
                        ],
                    }
                ]
            },
        ]
    }

    res = ConversationHistory.conversation_dict_to_yaml(conv_dict)
    assert res["name"] == "Converted_Conversation"
    assert len(res["turns"]) == 3
    assert res["turns"][0] == {"user": "hi"}
    assert res["turns"][1] == {"root_agent": "hello"}
    assert res["turns"][2] == {
        "tool_call": {"tool": "my_tool", "args": {"param1": "val1"}}
    }
    assert len(res["mocks"]) == 1
    assert res["mocks"][0] == {
        "tool_response": {"tool": "my_tool", "response": {"result": "success"}}
    }


@patch(
    "cxas_scrapi.core.conversation_history.ConversationHistory.get_conversation"
)
def test_export_conversation_to_yaml(mock_get_conv: typing.Any) -> None:
    """Test ConversationHistory.export_conversation_to_yaml."""

    # Mock the to_dict method
    with patch("cxas_scrapi.core.conversation_history.type") as mock_type:
        mock_to_dict = MagicMock(return_value={"turns": []})
        mock_type.return_value.to_dict = mock_to_dict

        with patch("cxas_scrapi.core.conversation_history.AgentServiceClient"):
            conv_client = ConversationHistory(
                app_name="projects/p/locations/l/apps/a"
            )
            yaml_str = conv_client.export_conversation_to_yaml("c1")
            assert "name: Converted_Conversation" in yaml_str


@patch("cxas_scrapi.core.conversation_history.types.DeleteConversationRequest")
@patch("cxas_scrapi.core.conversation_history.AgentServiceClient")
def test_delete_conversation(
    mock_client_cls: typing.Any, mock_req_cls: typing.Any
) -> None:
    def side_effect(**kwargs: typing.Any) -> typing.Any:
        m = MagicMock()
        for k, v in kwargs.items():
            setattr(m, k, v)
        return m

    mock_req_cls.side_effect = side_effect
    """Test delete_conversation."""
    mock_client = mock_client_cls.return_value

    conv_client = ConversationHistory(app_name="projects/p/locations/l/apps/a")
    conv_client.delete_conversation("c1")

    mock_client.delete_conversation.assert_called_once()

    # Verify the requested name
    called_request = mock_client.delete_conversation.call_args[1]["request"]
    assert (
        called_request.name == "projects/p/locations/l/apps/a/conversations/c1"
    )


@patch("cxas_scrapi.core.conversation_history.AgentServiceClient")
@patch("cxas_scrapi.utils.latency_parser.LatencyParser.extract_trace_metrics")
@patch(
    "cxas_scrapi.utils.latency_parser.LatencyParser.fetch_conversation_traces"
)
def test_get_latency_metrics_dfs_limit(
    mock_fetch: typing.Any,
    mock_extract: typing.Any,
    mock_client_cls: typing.Any,
) -> None:
    """Test get_latency_metrics_dfs with integer and string limits."""
    conv_client = ConversationHistory(app_name="projects/p/locations/l/apps/a")

    # Create 5 mock conversations
    mock_convs = []
    for i in range(5):
        m = MagicMock()
        m.name = f"projects/p/locations/l/apps/a/conversations/c{i}"
        mock_convs.append(m)

    with patch.object(
        conv_client, "list_conversations", return_value=mock_convs
    ):
        # Test with limit as int 2
        conv_client.get_latency_metrics_dfs(limit=2)
        mock_fetch.assert_called_with(
            ["c0", "c1"], conv_client.get_conversation
        )

        # Test with limit as string "3"
        conv_client.get_latency_metrics_dfs(limit="3")
        mock_fetch.assert_called_with(
            ["c0", "c1", "c2"], conv_client.get_conversation
        )


@patch("cxas_scrapi.core.conversation_history.AgentServiceClient")
def test_iter_and_list_conversations_lazy_early_stop(
    mock_client_cls: typing.Any,
) -> None:
    """iter_conversations and list_conversations stop before fetching page 2."""
    mock_client = mock_client_cls.return_value

    def lazy_pager() -> typing.Iterator[MagicMock]:
        for idx in range(2):
            m = MagicMock()
            m.name = f"projects/p/locations/l/apps/a/conversations/c{idx}"
            yield m
        raise AssertionError("Page 2 should not be consumed when max_items=2")

    mock_client.list_conversations.side_effect = [lazy_pager(), lazy_pager()]

    conv_client = ConversationHistory(app_name="projects/p/locations/l/apps/a/")
    iter_items = list(conv_client.iter_conversations(max_items=2))
    list_items = conv_client.list_conversations(page_size=25, max_items=2)

    expected = [
        "projects/p/locations/l/apps/a/conversations/c0",
        "projects/p/locations/l/apps/a/conversations/c1",
    ]
    assert [item.name for item in iter_items] == expected
    assert [item.name for item in list_items] == expected

    first_req = mock_client.list_conversations.call_args_list[0].kwargs[
        "request"
    ]
    second_req = mock_client.list_conversations.call_args_list[1].kwargs[
        "request"
    ]
    assert first_req.parent == "projects/p/locations/l/apps/a"
    assert first_req.page_size == 0
    assert second_req.page_size == 25


@patch("cxas_scrapi.core.conversation_history.AgentServiceClient")
def test_iter_conversations_max_items_zero_and_invalid(
    mock_client_cls: typing.Any,
) -> None:
    """max_items=0 skips the RPC; invalid values raise before any RPC."""
    mock_client = mock_client_cls.return_value
    conv_client = ConversationHistory(app_name="projects/p/locations/l/apps/a")

    assert list(conv_client.iter_conversations(max_items=0)) == []
    assert conv_client.list_conversations(max_items=0) == []

    for bad_max_items in (-1, True, False, 1.5, "3"):
        with pytest.raises(ValueError, match="non-negative integer"):
            conv_client.iter_conversations(max_items=bad_max_items)

    mock_client.list_conversations.assert_not_called()


@pytest.mark.parametrize("valid_filter", ["7d", "24H", " 30m ", ""])
@patch("cxas_scrapi.core.conversation_history.AgentServiceClient")
def test_iter_conversations_valid_time_filter(
    mock_client_cls: typing.Any, valid_filter: str
) -> None:
    """Valid relative time_filter strings (case-insensitive) build a filter."""
    mock_client = mock_client_cls.return_value
    mock_client.list_conversations.return_value = []
    conv_client = ConversationHistory(app_name="projects/p/locations/l/apps/a")

    list(conv_client.iter_conversations(time_filter=valid_filter))
    request = mock_client.list_conversations.call_args.kwargs["request"]
    if valid_filter:
        assert request.filter.startswith('start_time > "')
    else:
        assert request.filter == ""


@pytest.mark.parametrize(
    "bad_filter",
    ["1w", "7 days", "0d", "-1d", "ad", "   ", "999999999999d", 7],
)
@patch("cxas_scrapi.core.conversation_history.AgentServiceClient")
def test_iter_conversations_invalid_time_filter_raises(
    mock_client_cls: typing.Any, bad_filter: typing.Any
) -> None:
    """Invalid or out-of-range time_filter raises ValueError before RPC."""
    mock_client = mock_client_cls.return_value
    conv_client = ConversationHistory(app_name="projects/p/locations/l/apps/a")

    with pytest.raises(ValueError, match="Invalid time_filter"):
        conv_client.iter_conversations(time_filter=bad_filter)

    mock_client.list_conversations.assert_not_called()


@patch("cxas_scrapi.core.conversation_history.AgentServiceClient")
def test_iter_conversations_source_validation_and_enums(
    mock_client_cls: typing.Any,
) -> None:
    """Sources accept enums/strings (incl. AGENT_TOOL) and reject bad values."""
    mock_client = mock_client_cls.return_value
    mock_client.list_conversations.return_value = []
    conv_client = ConversationHistory(app_name="projects/p/locations/l/apps/a")

    list(
        conv_client.iter_conversations(
            sources=[types.Conversation.Source.AGENT_TOOL, " live "]
        )
    )
    req = mock_client.list_conversations.call_args.kwargs["request"]
    assert list(req.sources) == [
        types.Conversation.Source.AGENT_TOOL,
        types.Conversation.Source.LIVE,
    ]

    list(
        conv_client.iter_conversations(
            sources=[], source_filter=types.Conversation.Source.EVAL
        )
    )
    req_single = mock_client.list_conversations.call_args.kwargs["request"]
    assert req_single.source == types.Conversation.Source.EVAL

    for bad_sources in ("EVAL", {"EVAL": True}):
        with pytest.raises(TypeError, match="sources must be an iterable"):
            conv_client.iter_conversations(sources=bad_sources)

    for bad_source in (
        "SIMULATR",
        "SOURCE_UNSPECIFIED",
        types.Conversation.Source.SOURCE_UNSPECIFIED,
        True,
    ):
        with pytest.raises(ValueError, match="LIVE, SIMULATOR, EVAL"):
            conv_client.iter_conversations(source_filter=bad_source)

    with pytest.raises(ValueError, match="LIVE, SIMULATOR, EVAL"):
        conv_client.iter_conversations(sources=["LIVE"], source_filter="TYPO")


@patch("cxas_scrapi.core.conversation_history.AgentServiceClient")
@patch("cxas_scrapi.utils.latency_parser.LatencyParser.extract_trace_metrics")
@patch(
    "cxas_scrapi.utils.latency_parser.LatencyParser.fetch_conversation_traces"
)
def test_get_latency_metrics_dfs_passes_max_items(
    mock_fetch: typing.Any,
    mock_extract: typing.Any,
    mock_client_cls: typing.Any,
) -> None:
    """get_latency_metrics_dfs forwards max(limit, 0) as max_items."""
    conv_client = ConversationHistory(app_name="projects/p/locations/l/apps/a")
    mock_conv = MagicMock()
    mock_conv.name = "projects/p/locations/l/apps/a/conversations/c0"

    with patch.object(
        conv_client, "list_conversations", return_value=[mock_conv]
    ) as mock_list:
        conv_client.get_latency_metrics_dfs(
            time_filter="24h", source_filter="LIVE", limit="3"
        )
        mock_list.assert_called_once_with(
            time_filter="24h", source_filter="LIVE", max_items=3
        )

    with patch.object(
        conv_client, "list_conversations", return_value=[]
    ) as mock_list_zero:
        res = conv_client.get_latency_metrics_dfs(limit=-5)
        mock_list_zero.assert_called_once_with(
            time_filter="7d", source_filter=None, max_items=0
        )
        assert res["tool_summary"].empty


@pytest.mark.parametrize(
    ("source_input", "expected_enum"),
    [
        (types.Conversation.Source.LIVE, types.Conversation.Source.LIVE),
        ("eval", types.Conversation.Source.EVAL),
        ("  Simulator  ", types.Conversation.Source.SIMULATOR),
        ("AGENT_TOOL", types.Conversation.Source.AGENT_TOOL),
    ],
)
@patch("cxas_scrapi.core.conversation_history.AgentServiceClient")
def test_get_and_delete_conversation_source_and_normalization(
    mock_client_cls: typing.Any,
    source_input: typing.Any,
    expected_enum: types.Conversation.Source,
) -> None:
    """get_conversation and delete_conversation normalize names and source."""
    mock_client = mock_client_cls.return_value
    conv_client = ConversationHistory(app_name="projects/p/locations/l/apps/a/")
    full_name = "projects/p/locations/l/apps/a/conversations/c1"

    conv_client.get_conversation(" c1 ", source=source_input, timeout=15.0)
    get_req = mock_client.get_conversation.call_args.kwargs["request"]
    assert get_req.name == full_name
    assert get_req.source == expected_enum
    assert mock_client.get_conversation.call_args.kwargs["timeout"] == 15.0

    conv_client.delete_conversation(
        f"{full_name}/", source=source_input, timeout=12.0
    )
    del_req = mock_client.delete_conversation.call_args.kwargs["request"]
    assert del_req.name == full_name
    assert del_req.source == expected_enum
    assert mock_client.delete_conversation.call_args.kwargs["timeout"] == 12.0


@patch("cxas_scrapi.core.conversation_history.AgentServiceClient")
def test_get_and_delete_validation_errors(
    mock_client_cls: typing.Any,
) -> None:
    """Validation rejects missing app_name, malformed names, and bad sources."""
    mock_client = mock_client_cls.return_value
    conv_client = ConversationHistory(app_name="projects/p/locations/l/apps/a")

    with pytest.raises(TypeError, match="must be a string"):
        conv_client.get_conversation(123)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="must not be empty"):
        conv_client.delete_conversation("   ")
    for bad_resource in (
        "projects/p/locations/l/apps/a/conversations/",
        "projects/foo",
        "projects/p/locations/l/apps/a",
        "projects/",
        "projects/p/locations/l/apps/a/conversations/c1/extra",
    ):
        with pytest.raises(ValueError, match="Malformed conversation"):
            conv_client.delete_conversation(bad_resource)
    for bad_bare_id in ("/c1", "c1/", "a/b"):
        with pytest.raises(ValueError, match="must not contain '/'"):
            conv_client.delete_conversation(bad_bare_id)
    with pytest.raises(ValueError, match="LIVE, SIMULATOR, EVAL"):
        conv_client.delete_conversation("c1", source="NOPE")

    no_app = ConversationHistory(app_name=None)
    with pytest.raises(ValueError, match="app_name must be configured"):
        no_app.delete_conversation("c1")
    with pytest.raises(ValueError, match="app_name must be configured"):
        no_app.iter_conversations(max_items=0)

    mock_client.get_conversation.assert_not_called()
    mock_client.delete_conversation.assert_not_called()

    # Full resource names still work when app_name is None.
    full_name = "projects/p/locations/l/apps/a/conversations/c1"
    no_app.get_conversation(full_name)
    assert (
        mock_client.get_conversation.call_args.kwargs["request"].name
        == full_name
    )
