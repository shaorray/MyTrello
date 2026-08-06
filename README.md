# MyTrello

A local Trello-like board for project tracking, with MCP tools for AI agents to read/write the board.

## What's Included

| File | Description |
|------|-------------|
| `index.html` | Board web app — dark mode, drag-drop, checklists, labels, comments, multi-board, archive |
| `mcp_server.py` | MCP server with 32 tools (board CRUD, field writes, Scrum, query, activity) |
| `sync_server.py` | Local HTTP server (localhost:8899) for browser sync with ACK'd updates |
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