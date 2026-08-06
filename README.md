# MyTrello

A local Trello-like board for project tracking, with MCP tools for AI agents to read/write the board.

## What's Included

| File | Description |
|------|-------------|
| `index.html` | Board web app — dark mode, drag-drop, checklists, labels |
| `mcp_server.py` | MCP server with 16 tools (board CRUD + Scrum events) |
| `sync_server.py` | Local HTTP server (localhost:8899) for browser sync |
| `tracker.py` | Snapshot + diff engine for progress tracking |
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

## MCP Tools

**Board:** `get_board`, `add_card`, `move_card`, `rename_card`, `delete_card`, `add_list`, `rename_list`, `search_cards`

**Tracking:** `snapshot`, `get_diff`, `get_history`, `get_progress_report`

**Scrum:** `sprint_planning`, `daily_scrum`, `sprint_review`, `sprint_retrospective`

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

## Auto-start (systemd)

```bash
cp mytrello.service ~/.config/systemd/user/
systemctl --user enable mytrello
```

## License

MIT