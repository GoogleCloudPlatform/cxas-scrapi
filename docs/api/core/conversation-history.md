---
title: ConversationHistory
---

# ConversationHistory

`ConversationHistory` gives you access to the recorded conversation logs stored in CX Agent Studio. Each conversation captures the full turn-by-turn exchange — user utterances, agent responses, tool calls, tool results, agent transfers, and timing data.

You'll use this class when you want to mine real conversation data for testing (for example, generating realistic tool test inputs), review what happened in a specific session, or pull past conversation IDs to replay as historical context in new sessions.

## Quick Example

```python
from cxas_scrapi import ConversationHistory

app_name = "projects/my-project/locations/us/apps/my-app-id"
history = ConversationHistory(app_name=app_name)

# List recent conversations
conversations = history.list_conversations()
for conv in conversations:
    print(conv.name, conv.start_time)

# Get the full payload for one conversation
full_conv = history.get_conversation(conversations[0].name)
print(full_conv)

# Replay a past conversation as historical context in a new session
from cxas_scrapi import Sessions

sessions = Sessions(app_name=app_name)
session_id = sessions.create_session_id()

response = sessions.run(
    session_id=session_id,
    text="Continue from where we left off",
    historical_contexts=conversations[0].name,  # Pass the conversation ID
)
```

## Filtered and Bounded Listing

Use `iter_conversations` or `max_items` to bound results without fetching extra
pages from the API:

```python
# Stream up to 25 recent LIVE or SIMULATOR conversations lazily
for conv in history.iter_conversations(
    time_filter="7d",
    sources=["LIVE", "SIMULATOR"],
    page_size=25,
    max_items=25,
):
    print(conv.name, conv.start_time)

# Or materialize a bounded list directly
recent_evals = history.list_conversations(
    time_filter="24h",
    source_filter="EVAL",
    max_items=10,
)
```

## Source-Aware Get and Delete

Both `get_conversation` and `delete_conversation` accept either a bare
conversation ID or a full resource name, plus an optional `source` (`"LIVE"`,
`"SIMULATOR"`, `"EVAL"`, `"AGENT_TOOL"`, or `types.Conversation.Source`).
When `source` is omitted, `get_conversation` searches across all sources, while
`delete_conversation` defaults to `LIVE` server-side; pass `source` explicitly
when deleting `SIMULATOR`, `EVAL`, or `AGENT_TOOL` conversations:

```python
from google.cloud.ces_v1beta import types

conv = history.get_conversation("conv-123", source=types.Conversation.Source.EVAL)

history.delete_conversation(
    f"{app_name}/conversations/conv-123",
    source="EVAL",
)
```

## Batch Delete Conversations

Delete multiple conversations in a single long-running operation with
`batch_delete_conversations`:

```python
# Wait for completion and inspect per-conversation results
result = history.batch_delete_conversations(
    [
        "conv-123",
        f"{app_name}/conversations/conv-456",
    ],
    wait=True,
    timeout=60.0,
)
print("Deleted:", list(result.deleted_conversations))
print("Failed:", list(result.failed_conversations))

# Or return the long-running operation immediately without blocking
operation = history.batch_delete_conversations(
    ["conv-789"],
    wait=False,
)
```

## Reference

::: cxas_scrapi.core.conversation_history.ConversationHistory
