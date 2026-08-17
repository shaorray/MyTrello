# MyTrello

A local Trello-like board for project tracking, with MCP tools for AI agents to read/write the board.

## What's Included

| File | Description |
|------|-------------|
| `index.html` | Board web app — dark mode, drag-drop, checklists, labels, comments, multi-board, archive |
| `mcp_server.py` | MCP server with 32 tools (board CRUD, field writes, Scrum, query, activity) |
| `sync_server.py` | Local HTTP server (localhost:8899) for browser sync with ACK'd updates |
| `llm_bridge.py` | Built-in AI worker — replies to assignments/@mentions/chat from the UI |
| `tracker.py` | Snapshot + diff engine + append-only event log for progress tracking |
| `daily_sync.py` | Daily auto-sync (Hindsight API + logs → board) |
| `push.py` | CLI tool for board updates |
| `extract_trello.py` | Parser for saved Trello HTML pages |

## Quick Start

```bash
# Start the server
python3 sync_server.py --port 8899

# Open the board
open http://localhost:8899/index.html
```

## MCP Tools (32)

**Board CRUD:** `get_board`, `add_card`, `move_card`, `rename_card`, `delete_card`, `add_list`, `rename_list`, `search_cards`

**Field writes:** `set_description`, `set_due`, `set_priority`, `set_label`, `add_checklist`, `add_checklist_item`, `toggle_checklist_item`, `add_comment`

**Query:** `query_cards`, `get_my_cards`

**Multi-board:** `list_boards`, `switch_board`, `get_archived`, `restore_archived`

**Tracking:** `snapshot`, `get_diff`, `get_history`, `get_progress_report`

**Activity:** `get_my_activity`, `get_activity`

**Scrum:** `sprint_planning`, `daily_scrum`, `sprint_review`, `sprint_retrospective`

## Environment Variables

| Variable | Default | Description |
|----------|---------|-------------|
| `MYTRELLO_AGENT_ID` | `mcp` / `daily_sync` / `push_cli` | Agent identity for provenance (events, card author) |
| `MYTRELLO_TOKEN` | (none) | Bearer token for sync server auth (optional) |
| `MYTRELLO_LLM_BASE_URL` | (none) | OpenAI-compatible API base URL, e.g. `https://api.deepseek.com/v1` |
| `MYTRELLO_LLM_API_KEY` | (none) | Bearer key for the API (not needed for Ollama) |
| `MYTRELLO_LLM_MODEL` | `deepseek-chat` / `llama3` | Model name |
| `MYTRELLO_LLM_TIMEOUT` | `60` | LLM request timeout (seconds) |
| `MYTRELLO_LLM_TEMPERATURE` | `0.7` | Sampling temperature |
| `MYTRELLO_LLM_MAX_TOKENS` | `1024` | Max output tokens |
| `MYTRELLO_LLM_DISABLE` | (unset) | Set `1` to turn the LLM bridge off |

## AI Replies from the Board (LLM Bridge)

The sync server runs a built-in AI worker (`llm_bridge.py`). When you assign a
card to an agent and click **📢 Notify Agent** (or @mention an agent in a
comment, or send a message from the **🤖 AI Agent** box in the card modal),
the worker:

1. Calls an LLM with the agent's instruction template (`agents.json`) + the
   full card content,
2. Posts the AI's reply onto the card as a comment from that agent — it
   appears in your browser within ~3 seconds (the UI polls `/api/pull`),
3. Acknowledges the trigger (failures are marked `failed` with the error
   shown in the UI).

**Provider setup (no API key needed for local Ollama):**

```bash
# Option A — any OpenAI-compatible API (DeepSeek, OpenAI, OpenRouter, ...)
export MYTRELLO_LLM_BASE_URL=https://api.deepseek.com/v1
export MYTRELLO_LLM_API_KEY=sk-...
export MYTRELLO_LLM_MODEL=deepseek-chat

# Option B — local Ollama (fallback when no base URL/key is set)
# brew install ollama && ollama pull llama3 && ollama serve

python3 sync_server.py --port 8899
```

The agent identities in `agents.json` (openclaw / hermes / opencode) are what
the LLM is asked to role-play, and their `instruction_template` is sent as the
system prompt. Check the bridge state anytime at `GET /api/llm/status` or run
the worker standalone with `python3 llm_bridge.py --once`.

The board → agent push mechanism (`POST /api/trigger`, `poll_triggers()` /
`ack_trigger()` MCP tools) still works unchanged for external agents; the LLM
bridge just provides a built-in responder so the board works even when no
external agent process is running.

## Scrum List Roles

Scrum tools find lists by role (done/in_progress/on_hold/backlog/sprint)
via `list_aliases` in the board metadata, configurable in the browser via
the **⚙️ Roles** button. Falls back to defaults: Done, In Progress,
On Hold, Next-up/Backlog, Current Sprint.

## Event Log

Every AI write appends a structured event to `snapshots/events.jsonl`:
`{ts, agent_id, action, card_id, card_title, list_name, details}`.
Use `get_my_activity` / `get_activity` to query it.

## Register MCP Server

```json
{
  "mcp": {
    "servers": {
      "mytrello": {
        "command": "python3",
        "args": ["/path/to/MyTrello/mcp_server.py"],
        "transport": "stdio"
      }
    }
  }
}
```

## Dependencies

```bash
pip install mcp requests
```

## License

MIT