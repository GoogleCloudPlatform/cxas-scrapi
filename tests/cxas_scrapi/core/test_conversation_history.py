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
def test_iter_conversations_lazy_early_stop(
    mock_client_cls: typing.Any,
) -> None:
    """iter_conversations with max_items stops before fetching page 2."""
    mock_client = mock_client_cls.return_value
    yielded: list[str] = []

    def lazy_pager() -> typing.Iterator[MagicMock]:
        for idx in range(2):
            m = MagicMock()
            m.name = f"projects/p/locations/l/apps/a/conversations/c{idx}"
            yielded.append(m.name)
            yield m
        raise AssertionError("Page 2 should not be consumed when max_items=2")

    mock_client.list_conversations.return_value = lazy_pager()

    conv_client = ConversationHistory(app_name="projects/p/locations/l/apps/a")
    items = list(conv_client.iter_conversations(max_items=2))

    assert [item.name for item in items] == [
        "projects/p/locations/l/apps/a/conversations/c0",
        "projects/p/locations/l/apps/a/conversations/c1",
    ]
    assert len(yielded) == 2
    request = mock_client.list_conversations.call_args.kwargs["request"]
    # page_size must NOT be auto-populated from max_items
    assert request.page_size == 0


@patch("cxas_scrapi.core.conversation_history.AgentServiceClient")
def test_iter_conversations_preserves_explicit_page_size(
    mock_client_cls: typing.Any,
) -> None:
    """Explicit page_size is preserved independently of max_items."""
    mock_client = mock_client_cls.return_value
    mock_client.list_conversations.return_value = iter([])

    conv_client = ConversationHistory(app_name="projects/p/locations/l/apps/a")
    assert list(conv_client.iter_conversations(page_size=25, max_items=5)) == []

    request = mock_client.list_conversations.call_args.kwargs["request"]
    assert request.page_size == 25


@patch("cxas_scrapi.core.conversation_history.AgentServiceClient")
def test_iter_conversations_max_items_zero_skips_rpc(
    mock_client_cls: typing.Any,
) -> None:
    """max_items=0 returns an empty iterator without issuing an RPC."""
    mock_client = mock_client_cls.return_value
    conv_client = ConversationHistory(app_name="projects/p/locations/l/apps/a")

    result = list(conv_client.iter_conversations(max_items=0))

    assert result == []
    mock_client.list_conversations.assert_not_called()


@pytest.mark.parametrize("bad_max_items", [-1, -100, True, False, 1.5, "3"])
@patch("cxas_scrapi.core.conversation_history.AgentServiceClient")
def test_iter_conversations_invalid_max_items(
    mock_client_cls: typing.Any, bad_max_items: typing.Any
) -> None:
    """Invalid max_items values raise ValueError before issuing any RPC."""
    mock_client = mock_client_cls.return_value
    conv_client = ConversationHistory(app_name="projects/p/locations/l/apps/a")

    with pytest.raises(ValueError, match="non-negative integer"):
        conv_client.iter_conversations(max_items=bad_max_items)

    mock_client.list_conversations.assert_not_called()


@patch("cxas_scrapi.core.conversation_history.AgentServiceClient")
def test_list_conversations_max_items_early_stop(
    mock_client_cls: typing.Any,
) -> None:
    """list_conversations forwards max_items and stops before page 2."""
    mock_client = mock_client_cls.return_value

    def lazy_pager() -> typing.Iterator[MagicMock]:
        for idx in range(2):
            m = MagicMock()
            m.name = f"projects/p/locations/l/apps/a/conversations/c{idx}"
            yield m
        raise AssertionError("Should not consume past max_items")

    mock_client.list_conversations.return_value = lazy_pager()
    conv_client = ConversationHistory(app_name="projects/p/locations/l/apps/a")

    result = conv_client.list_conversations(max_items=2)

    assert len(result) == 2
    assert conv_client.list_conversations(max_items=0) == []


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
        (
            types.Conversation.Source.AGENT_TOOL,
            types.Conversation.Source.AGENT_TOOL,
        ),
        ("eval", types.Conversation.Source.EVAL),
        ("  Simulator  ", types.Conversation.Source.SIMULATOR),
        ("AGENT_TOOL", types.Conversation.Source.AGENT_TOOL),
    ],
)
@patch("cxas_scrapi.core.conversation_history.AgentServiceClient")
def test_get_conversation_with_source(
    mock_client_cls: typing.Any,
    source_input: typing.Any,
    expected_enum: types.Conversation.Source,
) -> None:
    """get_conversation resolves enum and string sources cleanly."""
    mock_client = mock_client_cls.return_value
    conv_client = ConversationHistory(app_name="projects/p/locations/l/apps/a/")

    conv_client.get_conversation(" c1 ", source=source_input)

    request = mock_client.get_conversation.call_args.kwargs["request"]
    assert request.name == "projects/p/locations/l/apps/a/conversations/c1"
    assert request.source == expected_enum


@patch("cxas_scrapi.core.conversation_history.types.GetConversationRequest")
@patch("cxas_scrapi.core.conversation_history.AgentServiceClient")
def test_get_conversation_omits_source_when_none(
    mock_client_cls: typing.Any, mock_req_cls: typing.Any
) -> None:
    """When source is omitted, GetConversationRequest is called without it."""
    conv_client = ConversationHistory(app_name="projects/p/locations/l/apps/a")
    conv_client.get_conversation("c1")

    mock_req_cls.assert_called_once_with(
        name="projects/p/locations/l/apps/a/conversations/c1"
    )


@pytest.mark.parametrize(
    "bad_source",
    [
        "UNKNOWN",
        "SOURCE_UNSPECIFIED",
        "__class__",
        "",
        "   ",
        types.Conversation.Source.SOURCE_UNSPECIFIED,
        True,
        False,
        1,
    ],
)
@patch("cxas_scrapi.core.conversation_history.AgentServiceClient")
def test_get_conversation_invalid_source(
    mock_client_cls: typing.Any, bad_source: typing.Any
) -> None:
    """Invalid source values raise ValueError listing valid choices."""
    mock_client = mock_client_cls.return_value
    conv_client = ConversationHistory(app_name="projects/p/locations/l/apps/a")

    with pytest.raises(ValueError, match="LIVE, SIMULATOR, EVAL, AGENT_TOOL"):
        conv_client.get_conversation("c1", source=bad_source)

    mock_client.get_conversation.assert_not_called()


@patch("cxas_scrapi.core.conversation_history.AgentServiceClient")
def test_get_conversation_id_validation(mock_client_cls: typing.Any) -> None:
    """get_conversation validates conversation_id type, emptiness, app_name."""
    conv_client = ConversationHistory(app_name="projects/p/locations/l/apps/a")

    with pytest.raises(TypeError, match="must be a string"):
        conv_client.get_conversation(123)  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="must not be empty"):
        conv_client.get_conversation("   ")

    no_app_client = ConversationHistory(app_name=None)
    with pytest.raises(ValueError, match="app_name must be configured"):
        no_app_client.get_conversation("c1")

    # Full resource name works even when app_name is None
    full_name = "projects/p/locations/l/apps/a/conversations/c1"
    no_app_client.get_conversation(f"  {full_name}  ")
    request = mock_client_cls.return_value.get_conversation.call_args.kwargs[
        "request"
    ]
    assert request.name == full_name


@patch("cxas_scrapi.core.conversation_history.AgentServiceClient")
def test_delete_conversation_full_name_no_double_prefix(
    mock_client_cls: typing.Any,
) -> None:
    """delete_conversation accepts a full resource name without prefixing."""
    mock_client = mock_client_cls.return_value
    conv_client = ConversationHistory(app_name="projects/p/locations/l/apps/a/")
    full_name = "projects/p/locations/l/apps/a/conversations/c1"

    conv_client.delete_conversation(full_name)

    request = mock_client.delete_conversation.call_args.kwargs["request"]
    assert request.name == full_name
    assert request.source == types.Conversation.Source.SOURCE_UNSPECIFIED


@patch("cxas_scrapi.core.conversation_history.AgentServiceClient")
def test_delete_conversation_trailing_slash_and_source(
    mock_client_cls: typing.Any,
) -> None:
    """delete_conversation normalizes trailing slash and resolves source."""
    mock_client = mock_client_cls.return_value
    conv_client = ConversationHistory(app_name="projects/p/locations/l/apps/a/")

    conv_client.delete_conversation("c1", source="eval")
    req1 = mock_client.delete_conversation.call_args.kwargs["request"]
    assert req1.name == "projects/p/locations/l/apps/a/conversations/c1"
    assert req1.source == types.Conversation.Source.EVAL

    conv_client.delete_conversation(
        "c2", source=types.Conversation.Source.SIMULATOR
    )
    req2 = mock_client.delete_conversation.call_args.kwargs["request"]
    assert req2.name == "projects/p/locations/l/apps/a/conversations/c2"
    assert req2.source == types.Conversation.Source.SIMULATOR


@patch("cxas_scrapi.core.conversation_history.AgentServiceClient")
def test_delete_conversation_validation_errors(
    mock_client_cls: typing.Any,
) -> None:
    """delete_conversation rejects invalid source and missing app_name."""
    mock_client = mock_client_cls.return_value
    conv_client = ConversationHistory(app_name="projects/p/locations/l/apps/a")

    with pytest.raises(ValueError, match="LIVE, SIMULATOR, EVAL, AGENT_TOOL"):
        conv_client.delete_conversation("c1", source="NOPE")

    no_app_client = ConversationHistory(app_name=None)
    with pytest.raises(ValueError, match="app_name must be configured"):
        no_app_client.delete_conversation("c1")

    mock_client.delete_conversation.assert_not_called()


@patch("cxas_scrapi.core.conversation_history.AgentServiceClient")
def test_batch_delete_conversations_bare_full_mixed_dedup_wait(
    mock_client_cls: typing.Any,
) -> None:
    """batch_delete_conversations normalizes, deduplicates, and waits."""
    mock_client = mock_client_cls.return_value
    expected_response = types.BatchDeleteConversationsResponse(
        deleted_conversations=[
            "projects/p/locations/l/apps/a/conversations/c2",
            "projects/p/locations/l/apps/a/conversations/c1",
        ]
    )
    mock_op = MagicMock()
    mock_op.result.return_value = expected_response
    mock_client.batch_delete_conversations.return_value = mock_op

    conv_client = ConversationHistory(app_name="projects/p/locations/l/apps/a/")
    res = conv_client.batch_delete_conversations(
        [
            "c2",
            "projects/p/locations/l/apps/a/conversations/c1",
            "projects/p/locations/l/apps/a/conversations/c2",
            " c1 ",
        ]
    )

    assert res == expected_response
    request = mock_client.batch_delete_conversations.call_args.kwargs["request"]
    assert request.parent == "projects/p/locations/l/apps/a"
    assert list(request.conversations) == [
        "projects/p/locations/l/apps/a/conversations/c2",
        "projects/p/locations/l/apps/a/conversations/c1",
    ]
    mock_op.result.assert_called_once_with()


@patch("cxas_scrapi.core.conversation_history.AgentServiceClient")
def test_batch_delete_conversations_wait_timeout_and_partial_failures(
    mock_client_cls: typing.Any,
) -> None:
    """batch_delete_conversations forwards timeout and preserves failures."""
    mock_client = mock_client_cls.return_value
    partial_response = types.BatchDeleteConversationsResponse(
        deleted_conversations=[
            "projects/p/locations/l/apps/a/conversations/c1"
        ],
        failed_conversations=["projects/p/locations/l/apps/a/conversations/c2"],
        error_messages=["NOT_FOUND: c2"],
    )
    mock_op = MagicMock()
    mock_op.result.return_value = partial_response
    mock_client.batch_delete_conversations.return_value = mock_op

    conv_client = ConversationHistory(app_name="projects/p/locations/l/apps/a")
    res = conv_client.batch_delete_conversations(
        ["c1", "c2"], wait=True, timeout=30.0
    )

    mock_client.batch_delete_conversations.assert_called_once()
    assert (
        mock_client.batch_delete_conversations.call_args.kwargs["timeout"]
        == 30.0
    )
    mock_op.result.assert_called_once_with(timeout=30.0)
    assert list(res.deleted_conversations) == [
        "projects/p/locations/l/apps/a/conversations/c1"
    ]
    assert list(res.failed_conversations) == [
        "projects/p/locations/l/apps/a/conversations/c2"
    ]
    assert list(res.error_messages) == ["NOT_FOUND: c2"]


@patch("cxas_scrapi.core.conversation_history.AgentServiceClient")
def test_batch_delete_conversations_wait_false_returns_operation(
    mock_client_cls: typing.Any,
) -> None:
    """wait=False returns the raw LRO and forwards timeout to the RPC."""
    mock_client = mock_client_cls.return_value
    mock_op = MagicMock()
    mock_client.batch_delete_conversations.return_value = mock_op

    conv_client = ConversationHistory(app_name="projects/p/locations/l/apps/a")
    op = conv_client.batch_delete_conversations(
        ["c1"], wait=False, timeout=15.0
    )

    assert op is mock_op
    assert (
        mock_client.batch_delete_conversations.call_args.kwargs["timeout"]
        == 15.0
    )
    mock_op.result.assert_not_called()


@pytest.mark.parametrize("bad_input", ["c1", b"c1", {"c1": "v"}, ["c1", 123]])
@patch("cxas_scrapi.core.conversation_history.AgentServiceClient")
def test_batch_delete_conversations_type_errors(
    mock_client_cls: typing.Any, bad_input: typing.Any
) -> None:
    """str, bytes, mapping, and non-str items raise TypeError without RPC."""
    mock_client = mock_client_cls.return_value
    conv_client = ConversationHistory(app_name="projects/p/locations/l/apps/a")

    with pytest.raises(TypeError):
        conv_client.batch_delete_conversations(bad_input)

    mock_client.batch_delete_conversations.assert_not_called()


@pytest.mark.parametrize(
    ("app_name", "conversation_ids", "match"),
    [
        (None, ["c1"], "app_name must be configured"),
        ("   ", ["c1"], "app_name must be configured"),
        ("/", ["c1"], "app_name must be configured"),
        ("projects/p/locations/l/apps/a", [], "must not be empty"),
        ("projects/p/locations/l/apps/a", ["   "], "must not be empty"),
        (
            "projects/p/locations/l/apps/a",
            ["projects/other/locations/l/apps/a/conversations/c1"],
            "does not belong to app",
        ),
        (
            "projects/111111111111/locations/l/apps/a",
            ["projects/222222222222/locations/l/apps/a/conversations/c1"],
            "does not belong to app",
        ),
        (
            "projects/p/locations/l/apps/a",
            ["projects/p/locations/l/apps/other/conversations/c1"],
            "does not belong to app",
        ),
        (
            "projects/p/locations/l/apps/a",
            ["projects/p/locations/l/apps/a/agents/ag1"],
            "does not belong to app",
        ),
        (
            "projects/p/locations/l/apps/a",
            ["projects/p/locations/l/apps/a/conversations/"],
            "Malformed conversation resource name",
        ),
        (
            "projects/p/locations/l/apps/a",
            ["projects/p/locations/l/apps/a/conversations/c1/extra"],
            "Malformed conversation resource name",
        ),
    ],
)
@patch("cxas_scrapi.core.conversation_history.AgentServiceClient")
def test_batch_delete_conversations_value_errors(
    mock_client_cls: typing.Any,
    app_name: str | None,
    conversation_ids: list[str],
    match: str,
) -> None:
    """Missing app_name, empty list, cross-app, or malformed names fail fast."""
    mock_client = mock_client_cls.return_value
    conv_client = ConversationHistory(app_name=app_name)

    with pytest.raises(ValueError, match=match):
        conv_client.batch_delete_conversations(conversation_ids)

    mock_client.batch_delete_conversations.assert_not_called()


@patch("cxas_scrapi.core.conversation_history.AgentServiceClient")
def test_iter_conversations_normalizes_app_name_and_validates_missing(
    mock_client_cls: typing.Any,
) -> None:
    """iter_conversations strips trailing slashes and fails fast on missing app."""
    mock_client = mock_client_cls.return_value
    mock_client.list_conversations.return_value = []

    conv_client = ConversationHistory(
        app_name=" projects/p/locations/l/apps/a/ "
    )
    list(conv_client.iter_conversations(max_items=5))
    request = mock_client.list_conversations.call_args.kwargs["request"]
    assert request.parent == "projects/p/locations/l/apps/a"

    for bad_app in (None, "", "   ", "/"):
        bad_client = ConversationHistory(app_name=bad_app)
        with pytest.raises(ValueError, match="app_name must be configured"):
            bad_client.iter_conversations(max_items=0)


@patch("cxas_scrapi.core.conversation_history.AgentServiceClient")
def test_iter_conversations_accepts_source_enums_and_validates(
    mock_client_cls: typing.Any,
) -> None:
    """List/iter accept Source enums (incl. AGENT_TOOL) and reject bad inputs."""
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

    with pytest.raises(TypeError, match="sources must be an iterable"):
        conv_client.iter_conversations(sources="EVAL")

    with pytest.raises(TypeError, match="sources must be an iterable"):
        conv_client.iter_conversations(sources={"EVAL": True})

    with pytest.raises(ValueError, match="Invalid conversation source"):
        conv_client.iter_conversations(source_filter="SIMULATR")

    with pytest.raises(ValueError, match="Invalid conversation source"):
        conv_client.iter_conversations(sources=["LIVE", "SOURCE_UNSPECIFIED"])

    # Empty string source_filter stays unset (backward compatible), while
    # invalid filters still fail fast even when max_items=0.
    list(conv_client.iter_conversations(source_filter=""))
    req_empty = mock_client.list_conversations.call_args.kwargs["request"]
    assert req_empty.source == types.Conversation.Source.SOURCE_UNSPECIFIED

    with pytest.raises(TypeError, match="sources must be an iterable"):
        conv_client.iter_conversations(sources="EVAL", max_items=0)
    with pytest.raises(ValueError, match="Invalid conversation source"):
        conv_client.iter_conversations(source_filter="TYPO", max_items=0)


@patch("cxas_scrapi.core.conversation_history.AgentServiceClient")
def test_batch_delete_accepts_generators_trailing_slash_and_project_number(
    mock_client_cls: typing.Any,
) -> None:
    """batch_delete accepts generators, trailing slashes, and numeric project IDs."""
    mock_client = mock_client_cls.return_value
    mock_op = MagicMock()
    mock_op.result.return_value = types.BatchDeleteConversationsResponse()
    mock_client.batch_delete_conversations.return_value = mock_op

    conv_client = ConversationHistory(
        app_name="projects/my-proj/locations/us/apps/a"
    )
    gen = (
        cid
        for cid in [
            "projects/123456789012/locations/us/apps/a/conversations/c1/",
            "projects/my-proj/locations/us/apps/a/conversations/c1",
            "projects/my-proj/locations/us/apps/a/conversations/c2/",
        ]
    )
    conv_client.batch_delete_conversations(gen)

    req = mock_client.batch_delete_conversations.call_args.kwargs["request"]
    assert req.parent == "projects/my-proj/locations/us/apps/a"
    assert list(req.conversations) == [
        "projects/my-proj/locations/us/apps/a/conversations/c1",
        "projects/my-proj/locations/us/apps/a/conversations/c2",
    ]
    assert (
        "timeout" not in mock_client.batch_delete_conversations.call_args.kwargs
    )

    # Reverse direction: numeric app_name with string project ID conversation
    num_client = ConversationHistory(
        app_name="projects/123456789012/locations/us/apps/a"
    )
    num_client.batch_delete_conversations(
        {"projects/my-proj/locations/us/apps/a/conversations/c3"}
    )
    req_num = mock_client.batch_delete_conversations.call_args.kwargs["request"]
    assert list(req_num.conversations) == [
        "projects/123456789012/locations/us/apps/a/conversations/c3"
    ]


@patch("cxas_scrapi.core.conversation_history.AgentServiceClient")
def test_get_and_delete_strip_trailing_slash_on_full_resource_name(
    mock_client_cls: typing.Any,
) -> None:
    """Full resource names with trailing slashes are normalized cleanly."""
    mock_client = mock_client_cls.return_value
    conv_client = ConversationHistory(app_name="projects/p/locations/l/apps/a")

    conv_client.get_conversation(
        "projects/p/locations/l/apps/a/conversations/c1/"
    )
    assert (
        mock_client.get_conversation.call_args.kwargs["request"].name
        == "projects/p/locations/l/apps/a/conversations/c1"
    )

    conv_client.delete_conversation(
        "projects/p/locations/l/apps/a/conversations/c1/"
    )
    assert (
        mock_client.delete_conversation.call_args.kwargs["request"].name
        == "projects/p/locations/l/apps/a/conversations/c1"
    )
