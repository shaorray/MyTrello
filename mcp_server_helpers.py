"""Shared helpers used by reconcile.py to avoid circular imports with mcp_server."""
import os, sys, json

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SCRIPT_DIR)

from tracker import get_latest_snapshot, normalize_board


def _load_board_raw():
    """Load board without MCP dependency (for reconcile loop)."""
    snap = get_latest_snapshot()
    if snap:
        return normalize_board(snap['board'])
    latest_path = os.path.join(SCRIPT_DIR, 'snapshots', 'latest.json')
    if os.path.exists(latest_path):
        try:
            with open(latest_path, 'r', encoding='utf-8') as f:
                return normalize_board(json.load(f)['board'])
        except (json.JSONDecodeError, KeyError):
            return None
    return None