#!/usr/bin/env python3
"""
MyTrello MCP Server (FastMCP)
Exposes the local Trello board as MCP tools for any LLM to read/write/track.

Tools:
  get_board           — Read full board state
  add_card            — Add card to a list
  move_card           — Move card between lists
  rename_card         — Rename a card
  delete_card         — Delete a card
  add_list            — Add a new list
  rename_list         — Rename a list
  search_cards        — Search cards by keyword
  snapshot            — Save timestamped snapshot
  get_diff            — Diff latest two snapshots
  get_history         — List all snapshots
  get_progress_report — Full progress report
"""
import json, os, sys, urllib.request, random, string
from datetime import datetime

from mcp.server.fastmcp import FastMCP

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SCRIPT_DIR)
from tracker import (
    save_snapshot, load_snapshots, diff_snapshots,
    diff_to_text, board_to_text, get_latest_snapshot, progress_report,
    append_event, load_events, events_to_text, normalize_board, find_list_by_role
)
from tracker import _DEFAULT_ALIASES
from tracker import _acquire_board_lock, BoardLockedError
from triggers import (
    add_trigger, poll_triggers as _poll_triggers,
    ack_trigger as _ack_trigger,
    get_pending_count as _get_pending_count, triggers_to_text,
)
import fcntl as _fcntl

SNAPSHOT_DIR = os.path.join(SCRIPT_DIR, 'snapshots')
SERVER_URL = 'http://localhost:8899'
AGENT_ID = os.environ.get('MYTRELLO_AGENT_ID', 'mcp')

mcp = FastMCP("mytrello")

# Default instruction template for agents without one in agents.json
_DEFAULT_INSTRUCTION = ("Work on this card. Report progress via add_comment. "
                        "Move to Done when complete.")

def _load_agent_templates():
    """Read agents.json and return {agent_id: instruction_template}."""
    path = os.path.join(SCRIPT_DIR, 'agents.json')
    try:
        with open(path, 'r', encoding='utf-8') as f:
            agents = json.load(f)
        return {a['id']: a.get('instruction_template', '') for a in agents}
    except (FileNotFoundError, json.JSONDecodeError):
        return {}

# ===== Helpers =====
def _load_board():
    """Read the latest board state from disk (latest.json or latest snapshot), normalized."""
    snap = get_latest_snapshot()
    if snap:
        return normalize_board(snap['board'])
    latest_path = os.path.join(SNAPSHOT_DIR, 'latest.json')
    if os.path.exists(latest_path):
        try:
            with open(latest_path, 'r', encoding='utf-8') as f:
                return normalize_board(json.load(f)['board'])
        except (json.JSONDecodeError, KeyError):
            return None
    return None

def save_board(board):
    """Save the board to latest.json + a timestamped snapshot, under a
    file lock so concurrent writers (MCP, daily_sync, browser) can't
    clobber each other's writes. Retries once on lock contention."""
    latest_path = os.path.join(SNAPSHOT_DIR, 'latest.json')
    snapshot = {
        'timestamp': datetime.now().strftime('%Y-%m-%d_%H%M%S'),
        'datetime': datetime.now().isoformat(),
        'source_file': 'mcp_write',
        'board': board
    }
    for attempt in range(2):
        try:
            lock_fd = _acquire_board_lock()
            break
        except BoardLockedError:
            if attempt == 1:
                return  # silently give up; the next tool call will retry
            import time as _t; _t.sleep(0.1)
    try:
        # Atomic write: temp file + os.replace
        tmp_path = latest_path + '.tmp'
        with open(tmp_path, 'w', encoding='utf-8') as f:
            json.dump(snapshot, f, indent=2, ensure_ascii=False)
        os.replace(tmp_path, latest_path)
    finally:
        _fcntl.flock(lock_fd, _fcntl.LOCK_UN)
        os.close(lock_fd)
    # Also persist a timestamped snapshot so MCP writes appear in history/diffs.
    try:
        save_snapshot(board, source_file='mcp_write', author=AGENT_ID)
    except (BoardLockedError, Exception):
        pass  # snapshot is best-effort; latest.json is the primary store
    # Render task files for file-based agents (no MCP needed)
    try:
        from reconcile import render_all_tasks
        render_all_tasks(board)
    except Exception:
        pass  # task file rendering is best-effort

def _new_id(prefix):
    """Generate a unique card id with timestamp + random suffix."""
    suffix = ''.join(random.choices(string.ascii_lowercase + string.digits, k=6))
    return f'{prefix}_{int(datetime.now().timestamp())}_{suffix}'

def _sanitize_for_html(s):
    """Escape a string so it's safe to interpolate into browser innerHTML."""
    if not s:
        return ''
    return (str(s).replace('&', '&amp;').replace('<', '&lt;')
            .replace('>', '&gt;').replace('"', '&quot;').replace("'", '&#39;'))

def push_to_browser(board, message=''):
    payload = json.dumps({'type': 'full_board', 'board': board, 'message': _sanitize_for_html(message)}).encode()
    try:
        req = urllib.request.Request(
            f'{SERVER_URL}/api/push', data=payload,
            headers={'Content-Type': 'application/json'}, method='POST'
        )
        with urllib.request.urlopen(req, timeout=3) as r:
            return json.loads(r.read().decode())
    except Exception as e:
        return {'status': 'error', 'message': str(e)}

def push_card_update(list_name, card_title, fields, message=''):
    """Push a targeted card update — only modifies specified fields, preserves everything else."""
    payload = json.dumps({
        'type': 'card_update',
        'message': _sanitize_for_html(message),
        'board': {
            'lists': [{
                'name': list_name,
                'cards': [{
                    'title': card_title,
                    **fields
                }]
            }]
        }
    }).encode()
    try:
        req = urllib.request.Request(
            f'{SERVER_URL}/api/push', data=payload,
            headers={'Content-Type': 'application/json'}, method='POST'
        )
        with urllib.request.urlopen(req, timeout=3) as r:
            return json.loads(r.read().decode())
    except Exception as e:
        return {'status': 'error', 'message': str(e)}

def find_card(board, title):
    """Find a card by title. Exact (case-insensitive) match preferred; falls back to substring."""
    t = title.lower()
    # First pass: exact match
    for lst in board['lists']:
        for card in lst['cards']:
            if card['title'].lower() == t:
                return lst, card
    # Second pass: substring match (fuzzy)
    for lst in board['lists']:
        for card in lst['cards']:
            if t in card['title'].lower():
                return lst, card
    return None

def find_list(board, name):
    """Find a list by name. Exact (case-insensitive) match preferred; falls back to substring."""
    n = name.lower()
    for lst in board['lists']:
        if lst['name'].lower() == n:
            return lst
    for lst in board['lists']:
        if n in lst['name'].lower():
            return lst
    return None

def recount(board):
    board['total_cards'] = sum(len(l['cards']) for l in board['lists'])
    board['total_lists'] = len(board['lists'])

# ===== Tools =====
@mcp.tool()
def get_board() -> str:
    """Get the current Trello board state — all lists, cards, labels. Use to understand project progress."""
    board = _load_board()
    if not board:
        return "No board data available. Ask the user to open MyTrello and click 📸 Snapshot."
    return board_to_text(board)

@mcp.tool()
def add_card(list: str, title: str, label: str = "") -> str:
    """Add a new card to a list. Update appears in user's browser within 3 seconds.
    
    Args:
        list: List name (fuzzy match, e.g. 'Next-up', 'Done', 'Current Sprint')
        title: Card title
        label: Optional label color: red, orange, yellow, green, blue, purple, pink, sky, black
    """
    board = _load_board()
    if not board:
        return "❌ No board data. Ask user to snapshot first."
    lst = find_list(board, list)
    if not lst:
        return f"❌ List '{list}' not found. Available: {[l['name'] for l in board['lists']]}"
    card = {
        'id': _new_id('card_mcp'),
        'title': title,
        'labels': [{'color': label, 'title': label}] if label else [],
        'attachments': 0, 'cover_url': None, 'url': None,
        'author': AGENT_ID
    }
    lst['cards'].append(card)
    recount(board)
    save_board(board)
    append_event(AGENT_ID, 'add_card', card_id=card['id'], card_title=title,
                 list_name=lst['name'])
    push_to_browser(board, f'AI added card "{title}" to {lst["name"]}')
    return f"✅ Added '{title}' to '{lst['name']}'."

@mcp.tool()
def move_card(title: str, to: str) -> str:
    """Move an existing card to a different list.
    
    Args:
        title: Card title to find (fuzzy match)
        to: Target list name (fuzzy match)
    """
    board = _load_board()
    if not board:
        return "❌ No board data."
    found = find_card(board, title)
    if not found:
        return f"❌ Card '{title}' not found."
    old_list, card = found
    target = find_list(board, to)
    if not target:
        return f"❌ List '{to}' not found."
    cid = card.get('id')
    ctitle = card['title']
    old_list['cards'] = [c for c in old_list['cards']
                         if not (c.get('id') == cid or (cid is None and c['title'] == ctitle))]
    target['cards'].append(card)
    save_board(board)
    append_event(AGENT_ID, 'move_card', card_id=cid, card_title=card['title'],
                 list_name=target['name'],
                 details={'from': old_list['name'], 'to': target['name']})
    push_to_browser(board, f'AI moved "{card["title"]}" from {old_list["name"]} to {target["name"]}')
    return f"✅ Moved '{card['title']}' from '{old_list['name']}' → '{target['name']}'."

@mcp.tool()
def rename_card(old_title: str, new_title: str) -> str:
    """Rename an existing card.
    
    Args:
        old_title: Current title (fuzzy match)
        new_title: New title
    """
    board = _load_board()
    if not board:
        return "❌ No board data."
    found = find_card(board, old_title)
    if not found:
        return f"❌ Card '{old_title}' not found."
    _, card = found
    cid = card.get('id')
    card['title'] = new_title
    save_board(board)
    append_event(AGENT_ID, 'rename_card', card_id=cid, card_title=new_title,
                 details={'old_title': old_title, 'new_title': new_title})
    push_to_browser(board, f'AI renamed "{old_title}" → "{new_title}"')
    return f"✅ Renamed '{old_title}' → '{new_title}'."

@mcp.tool()
def delete_card(title: str) -> str:
    """Delete a card from the board.
    
    Args:
        title: Card title to delete (fuzzy match)
    """
    board = _load_board()
    if not board:
        return "❌ No board data."
    found = find_card(board, title)
    if not found:
        return f"❌ Card '{title}' not found."
    lst, card = found
    cid = card.get('id')
    ctitle = card['title']
    lst['cards'] = [c for c in lst['cards']
                   if not (c.get('id') == cid or (cid is None and c['title'] == ctitle))]
    recount(board)
    save_board(board)
    append_event(AGENT_ID, 'delete_card', card_id=cid, card_title=card['title'],
                 list_name=lst['name'])
    push_to_browser(board, f'AI deleted card "{card["title"]}"')
    return f"✅ Deleted '{card['title']}' from '{lst['name']}'."

@mcp.tool()
def add_list(name: str) -> str:
    """Add a new list/column to the board.
    
    Args:
        name: List name
    """
    board = _load_board()
    if not board:
        return "❌ No board data."
    if find_list(board, name):
        return f"❌ List '{name}' already exists."
    board['lists'].append({'name': name, 'cards': []})
    recount(board)
    save_board(board)
    append_event(AGENT_ID, 'add_list', list_name=name)
    push_to_browser(board, f'AI added list "{name}"')
    return f"✅ Added list '{name}'."

@mcp.tool()
def rename_list(old_name: str, new_name: str) -> str:
    """Rename an existing list.
    
    Args:
        old_name: Current name (fuzzy match)
        new_name: New name
    """
    board = _load_board()
    if not board:
        return "❌ No board data."
    lst = find_list(board, old_name)
    if not lst:
        return f"❌ List '{old_name}' not found."
    lst['name'] = new_name
    save_board(board)
    append_event(AGENT_ID, 'rename_list', list_name=new_name,
                 details={'old_name': old_name, 'new_name': new_name})
    push_to_browser(board, f'AI renamed list "{old_name}" → "{new_name}"')
    return f"✅ Renamed list '{old_name}' → '{new_name}'."

# ===== Field-level write tools (desc/due/priority/checklist/label/comment) =====
# These modify a single field on a card, save, emit an event, and push a
# targeted card_update so the browser only re-renders that field.

@mcp.tool()
def set_description(card: str, description: str) -> str:
    """Set the description (notes) on a card.

    Args:
        card: Card title to find (exact match preferred, then fuzzy)
        description: New description text (pass empty string to clear)
    """
    board = _load_board()
    if not board:
        return "❌ No board data."
    found = find_card(board, card)
    if not found:
        return f"❌ Card '{card}' not found."
    lst, c = found
    c['desc'] = description
    save_board(board)
    append_event(AGENT_ID, 'set_description', card_id=c.get('id'), card_title=c['title'],
                 list_name=lst['name'])
    push_card_update(lst['name'], c['title'], {'desc': description},
                     f'AI set description on "{c["title"]}"')
    return f"✅ Set description on '{c['title']}'."

@mcp.tool()
def set_due(card: str, due_date: str = "") -> str:
    """Set or clear the due date on a card.

    Args:
        card: Card title to find (exact match preferred, then fuzzy)
        due_date: Due date in YYYY-MM-DD format, or empty string to clear
    """
    board = _load_board()
    if not board:
        return "❌ No board data."
    found = find_card(board, card)
    if not found:
        return f"❌ Card '{card}' not found."
    lst, c = found
    c['due'] = due_date
    save_board(board)
    append_event(AGENT_ID, 'set_due', card_id=c.get('id'), card_title=c['title'],
                 list_name=lst['name'], details={'due': due_date})
    push_card_update(lst['name'], c['title'], {'due': due_date},
                     f'AI set due "{due_date}" on "{c["title"]}"')
    return f"✅ Set due={due_date or '(cleared)'} on '{c['title']}'."

@mcp.tool()
def set_priority(card: str, priority: str = "") -> str:
    """Set or clear the priority on a card.

    Args:
        card: Card title to find (exact match preferred, then fuzzy)
        priority: One of 'low','medium','high','critical', or empty string to clear
    """
    board = _load_board()
    if not board:
        return "❌ No board data."
    found = find_card(board, card)
    if not found:
        return f"❌ Card '{card}' not found."
    valid = {'', 'low', 'medium', 'high', 'critical'}
    p = priority.lower().strip()
    if p not in valid:
        return f"❌ Invalid priority '{priority}'. Use one of: low, medium, high, critical (or empty to clear)."
    lst, c = found
    c['priority'] = p
    save_board(board)
    append_event(AGENT_ID, 'set_priority', card_id=c.get('id'), card_title=c['title'],
                 list_name=lst['name'], details={'priority': p})
    push_card_update(lst['name'], c['title'], {'priority': p},
                     f'AI set priority "{p}" on "{c["title"]}"')
    return f"✅ Set priority={p or '(cleared)'} on '{c['title']}'."

@mcp.tool()
def set_label(card: str, label_color: str) -> str:
    """Set a label on a card (replaces existing labels).

    Args:
        card: Card title to find (exact match preferred, then fuzzy)
        label_color: Label color: red, orange, yellow, green, blue, purple, pink, sky, black
    """
    valid_colors = {'red','orange','yellow','green','blue','purple','pink','sky','black'}
    lc = label_color.lower().strip()
    if lc not in valid_colors:
        return f"❌ Invalid label color '{label_color}'. Use one of: {sorted(valid_colors)}"
    board = _load_board()
    if not board:
        return "❌ No board data."
    found = find_card(board, card)
    if not found:
        return f"❌ Card '{card}' not found."
    lst, c = found
    c['labels'] = [{'color': lc, 'title': lc}]
    save_board(board)
    append_event(AGENT_ID, 'set_label', card_id=c.get('id'), card_title=c['title'],
                 list_name=lst['name'], details={'label': lc})
    push_card_update(lst['name'], c['title'],
                     {'labels': [{'color': lc, 'title': lc}]},
                     f'AI set label "{lc}" on "{c["title"]}"')
    return f"✅ Set label={lc} on '{c['title']}'."

@mcp.tool()
def add_checklist(card: str, checklist_title: str) -> str:
    """Add a checklist to a card.

    Args:
        card: Card title to find (exact match preferred, then fuzzy)
        checklist_title: Title for the new checklist (e.g. 'Steps','Acceptance criteria')
    """
    board = _load_board()
    if not board:
        return "❌ No board data."
    found = find_card(board, card)
    if not found:
        return f"❌ Card '{card}' not found."
    lst, c = found
    checklists = c.get('checklists') or []
    for cl in checklists:
        if cl.get('title') == checklist_title:
            return f"❌ Checklist '{checklist_title}' already exists on '{c['title']}'."
    new_cl = {'title': checklist_title, 'items': []}
    checklists.append(new_cl)
    c['checklists'] = checklists
    save_board(board)
    append_event(AGENT_ID, 'add_checklist', card_id=c.get('id'), card_title=c['title'],
                 list_name=lst['name'], details={'checklist': checklist_title})
    push_card_update(lst['name'], c['title'], {'checklists': checklists},
                     f'AI added checklist "{checklist_title}" to "{c["title"]}"')
    return f"✅ Added checklist '{checklist_title}' to '{c['title']}'."

@mcp.tool()
def add_checklist_item(card: str, checklist_title: str, item_text: str) -> str:
    """Add an item to an existing checklist on a card.

    Args:
        card: Card title to find (exact match preferred, then fuzzy)
        checklist_title: Title of the checklist to add to
        item_text: Text of the checklist item
    """
    board = _load_board()
    if not board:
        return "❌ No board data."
    found = find_card(board, card)
    if not found:
        return f"❌ Card '{card}' not found."
    lst, c = found
    checklists = c.get('checklists') or []
    cl = next((x for x in checklists if x.get('title') == checklist_title), None)
    if not cl:
        titles = [x.get('title') for x in checklists]
        return f"❌ Checklist '{checklist_title}' not found on '{c['title']}'. Checklists: {titles}"
    cl['items'].append({'text': item_text, 'done': False})
    c['checklists'] = checklists
    save_board(board)
    append_event(AGENT_ID, 'add_checklist_item', card_id=c.get('id'), card_title=c['title'],
                 list_name=lst['name'],
                 details={'checklist': checklist_title, 'item': item_text})
    push_card_update(lst['name'], c['title'], {'checklists': checklists},
                     f'AI added checklist item to "{c["title"]}"')
    return f"✅ Added item '{item_text}' to checklist '{checklist_title}' on '{c['title']}'."

@mcp.tool()
def toggle_checklist_item(card: str, checklist_title: str, item_text: str) -> str:
    """Toggle the done state of a checklist item.

    Args:
        card: Card title to find (exact match preferred, then fuzzy)
        checklist_title: Title of the checklist
        item_text: Text of the item to toggle
    """
    board = _load_board()
    if not board:
        return "❌ No board data."
    found = find_card(board, card)
    if not found:
        return f"❌ Card '{card}' not found."
    lst, c = found
    checklists = c.get('checklists') or []
    cl = next((x for x in checklists if x.get('title') == checklist_title), None)
    if not cl:
        return f"❌ Checklist '{checklist_title}' not found on '{c['title']}'."
    item = next((x for x in cl['items'] if x.get('text') == item_text), None)
    if not item:
        return f"❌ Item '{item_text}' not found in checklist '{checklist_title}'."
    item['done'] = not item.get('done', False)
    c['checklists'] = checklists
    save_board(board)
    append_event(AGENT_ID, 'toggle_checklist_item', card_id=c.get('id'), card_title=c['title'],
                 list_name=lst['name'],
                 details={'checklist': checklist_title, 'item': item_text, 'done': item['done']})
    push_card_update(lst['name'], c['title'], {'checklists': checklists},
                     f'AI toggled checklist item on "{c["title"]}"')
    return f"✅ Toggled '{item_text}' → {'done' if item['done'] else 'pending'} on '{c['title']}'."

@mcp.tool()
def add_comment(card: str, text: str) -> str:
    """Add a comment to a card. The comment is attributed to this AI agent.

    Args:
        card: Card title to find (exact match preferred, then fuzzy)
        text: Comment text
    """
    board = _load_board()
    if not board:
        return "❌ No board data."
    found = find_card(board, card)
    if not found:
        return f"❌ Card '{card}' not found."
    lst, c = found
    comments = c.get('comments') or []
    comments.append({'ts': datetime.now().isoformat(), 'agent_id': AGENT_ID, 'text': text})
    c['comments'] = comments
    save_board(board)
    append_event(AGENT_ID, 'add_comment', card_id=c.get('id'), card_title=c['title'],
                 list_name=lst['name'], details={'comment': text[:80]})
    push_card_update(lst['name'], c['title'], {'comments': comments},
                     f'AI commented on "{c["title"]}"')
    return f"✅ Added comment to '{c['title']}'."

@mcp.tool()
def search_cards(query: str) -> str:
    """Search for cards by keyword across all lists.
    
    Args:
        query: Search query (matches card titles, case-insensitive)
    """
    board = _load_board()
    if not board:
        return "❌ No board data."
    q = query.lower()
    results = []
    for lst in board['lists']:
        for card in lst['cards']:
            if q in card['title'].lower():
                labels = ', '.join(l['title'] for l in card.get('labels', [])) if card.get('labels') else '-'
                results.append(f"  [{lst['name']}] {card['title']} (labels: {labels})")
    if not results:
        return f"No cards found matching '{query}'."
    return f"Found {len(results)} card(s) matching '{query}':\n" + '\n'.join(results)

@mcp.tool()
def query_cards(list: str = "", label: str = "", due_before: str = "",
                due_after: str = "", priority: str = "", author: str = "",
                assignee: str = "", overdue: bool = False) -> str:
    """Query cards with filters. Returns a compact, scoped view instead of the full board.

    All filters are optional — combine any subset. Examples:
    - query_cards(overdue=True)  — all overdue cards
    - query_cards(list="Done", author="mcp")  — cards I added to Done
    - query_cards(priority="high", due_before="2026-12-31")  — high-priority due soon
    - query_cards(assignee="claude-code")  — cards assigned to claude-code

    Args:
        list: Only cards in this list (exact or fuzzy match)
        label: Only cards with this label color (red/orange/yellow/green/blue/purple/pink/sky/black)
        due_before: Only cards due on or before this date (YYYY-MM-DD)
        due_after: Only cards due on or after this date (YYYY-MM-DD)
        priority: Only cards with this priority (low/medium/high/critical)
        author: Only cards authored by this agent (e.g. 'mcp', 'daily_sync', 'human')
        assignee: Only cards assigned to this agent (e.g. 'claude-code')
        overdue: If True, only cards past their due date
    """
    board = _load_board()
    if not board:
        return "❌ No board data."
    from datetime import datetime as _dt
    results = []
    # Scope to one list if requested
    target_lists = board['lists']
    if list:
        lst = find_list(board, list)
        if not lst:
            return f"❌ List '{list}' not found. Available: {[l['name'] for l in board['lists']]}"
        target_lists = [lst]
    now_date = _dt.now().date()
    for lst in target_lists:
        for card in lst['cards']:
            # Label filter
            if label:
                card_labels = [l.get('color', '') for l in (card.get('labels') or [])]
                if label.lower() not in [c.lower() for c in card_labels]:
                    continue
            # Priority filter
            if priority and (card.get('priority') or '').lower() != priority.lower():
                continue
            # Author filter
            if author and (card.get('author') or '') != author:
                continue
            if assignee and (card.get('assignee') or '') != assignee:
                continue
            # Due date filters
            due = card.get('due') or ''
            if due_before and due and due > due_before:
                continue
            if due_after and due and due < due_after:
                continue
            if overdue:
                if not due:
                    continue
                try:
                    d = _dt.strptime(due[:10], '%Y-%m-%d').date()
                    if d >= now_date:
                        continue
                except ValueError:
                    continue
            # Build compact line
            parts = [f"[{lst['name']}]", card['title']]
            extras = []
            if card.get('labels'):
                extras.append('labels=' + ','.join(l.get('title', l.get('color', '')) for l in card['labels']))
            if due:
                extras.append(f'due={due}')
            if card.get('priority'):
                extras.append(f'priority={card["priority"]}')
            if card.get('author'):
                extras.append(f'by={card["author"]}')
            if card.get('assignee'):
                extras.append(f'assignee={card["assignee"]}')
            done = sum(1 for cl in (card.get('checklists') or []) for i in (cl.get('items') or []) if i.get('done'))
            total = sum(1 for cl in (card.get('checklists') or []) for _ in (cl.get('items') or []))
            if total:
                extras.append(f'checklist={done}/{total}')
            if extras:
                parts.append('(' + ', '.join(extras) + ')')
            results.append('  ' + ' '.join(parts))
    if not results:
        return "No cards match the given filters."
    header = f"📋 {len(results)} card(s) match:"
    return header + '\n' + '\n'.join(results)

@mcp.tool()
def get_my_cards() -> str:
    """Show all cards I (this AI agent) created or own. Shortcut for query_cards(author=current_agent)."""
    board = _load_board()
    if not board:
        return "❌ No board data."
    return query_cards(author=AGENT_ID)

@mcp.tool()
def get_my_assignments() -> str:
    """Show all cards assigned to me (this AI agent). The user assigns cards
    via the Assignee dropdown in the card modal; this tool lets you find
    your assigned work. Shortcut for query_cards(assignee=current_agent)."""
    board = _load_board()
    if not board:
        return "❌ No board data."
    return query_cards(assignee=AGENT_ID)

@mcp.tool()
def set_assignee(card: str, assignee: str = "") -> str:
    """Assign a card to an agent, or clear the assignment.

    Args:
        card: Card title to find (exact match preferred, then fuzzy)
        assignee: Agent ID to assign (e.g. 'claude-code', 'codex'), or empty string to unassign
    """
    board = _load_board()
    if not board:
        return "❌ No board data."
    found = find_card(board, card)
    if not found:
        return f"❌ Card '{card}' not found."
    lst, c = found
    c['assignee'] = assignee
    save_board(board)
    append_event(AGENT_ID, 'set_assignee', card_id=c.get('id'), card_title=c['title'],
                 list_name=lst['name'], details={'assignee': assignee})
    push_card_update(lst['name'], c['title'], {'assignee': assignee},
                     f'AI assigned "{c["title"]}" to {assignee or "(unassigned)"}')
    return f"✅ Assigned '{c['title']}' to '{assignee or '(unassigned)'}'."

@mcp.tool()
def get_assignment() -> str:
    """Pick up my next assignment. Returns the oldest card assigned to me
    that has been notified (notified=True). Clears the notified flag so
    subsequent calls return the next one.

    The returned text includes the card content (title, description,
    due date, priority, labels, checklists) plus the instruction prompt
    (from the agent's instruction_template in agents.json, then the
    per-card instruction if set).

    After picking up an assignment:
    - Use add_comment to report progress or ask questions
    - Use move_card when done
    - Use set_due / set_priority / add_checklist_item to update the card
    """
    board = _load_board()
    if not board:
        return "❌ No board data."
    # Find the oldest notified card assigned to this agent
    found = None
    for lst in board['lists']:
        for card in lst['cards']:
            if card.get('assignee') == AGENT_ID and card.get('notified'):
                found = (lst, card)
                break
        if found:
            break
    if not found:
        return "No assignments waiting for you."
    lst, c = found
    # Build the assignment prompt
    lines = [f"📋 ASSIGNMENT: {c['title']}"]
    lines.append("")
    lines.append(f"List: {lst['name']}")
    if c.get('priority'):
        lines.append(f"Priority: {c['priority']}")
    if c.get('due'):
        lines.append(f"Due: {c['due']}")
    labels = c.get('labels') or []
    if labels:
        label_names = ', '.join(l.get('title', l.get('color', '')) for l in labels)
        lines.append(f"Labels: {label_names}")
    if c.get('desc'):
        lines.append(f"Description: {c['desc']}")
    checklists = c.get('checklists') or []
    if checklists:
        lines.append("")
        lines.append("Checklists:")
        for cl in checklists:
            title = cl.get('title', 'Checklist')
            items = cl.get('items') or []
            lines.append(f"  {title}:")
            for item in items:
                check = '[x]' if item.get('done') else '[ ]'
                lines.append(f"    {check} {item.get('text', '')}")
    # Comments (for context / conversation history)
    comments = c.get('comments') or []
    if comments:
        lines.append("")
        lines.append("Comments:")
        for cm in comments:
            who = cm.get('agent_id', 'user')
            lines.append(f"  [{who}] {cm.get('text', '')}")
    # Instruction: per-agent template + per-card override
    lines.append("")
    lines.append("--- INSTRUCTION ---")
    templates = _load_agent_templates()
    template = templates.get(AGENT_ID) or _DEFAULT_INSTRUCTION
    if template:
        lines.append(template)
    card_instruction = c.get('instruction') or ''
    if card_instruction:
        lines.append("")
        lines.append(f"Card-specific instruction: {card_instruction}")
    lines.append("---")
    lines.append("")
    lines.append("Use add_comment to report progress or ask questions.")
    lines.append("Use move_card to move this card when done.")
    # Clear the notified flag and save
    c['notified'] = False
    save_board(board)
    append_event(AGENT_ID, 'get_assignment', card_id=c.get('id'), card_title=c['title'],
                 list_name=lst['name'])
    push_card_update(lst['name'], c['title'], {'notified': False},
                     f'Agent "{AGENT_ID}" picked up assignment: {c["title"]}')
    return '\n'.join(lines)

@mcp.tool()
def poll_triggers() -> str:
    """Check for pending triggers assigned to me (this AI agent).

    Triggers are created when a human:
    - Assigns a card to me and clicks "Notify Agent" in the browser
    - @mentions me in a comment
    - An automation pushes a task via the API

    Each trigger contains: trigger_type (task_assigned/comment_mention/automation),
    card_title, list_name, message, and trigger id.

    After picking up a trigger, use ack_trigger(trigger_id) to mark it as
    acknowledged. Then use get_board() / add_comment() / move_card() to work
    the card.
    """
    triggers = _poll_triggers(AGENT_ID)
    if not triggers:
        return f"No pending triggers for agent '{AGENT_ID}'."
    lines = [f"🔔 {len(triggers)} pending trigger(s) for agent '{AGENT_ID}':"]
    lines.append("")
    for t in triggers:
        icon = {'task_assigned': '📌', 'comment_mention': '💬',
                'automation': '🤖'}.get(t.get('trigger_type'), '❓')
        lines.append(f"{icon} [{t['id']}] {t.get('trigger_type', '?')}")
        lines.append(f"   Card: {t.get('card_title', '?')} (in {t.get('list_name', '?')})")
        if t.get('message'):
            msg = t['message']
            if len(msg) > 200:
                msg = msg[:200] + '...'
            lines.append(f"   Message: {msg}")
        lines.append(f"   Created: {t.get('created_at', '?')[:19]}")
        lines.append("")
    lines.append("Use ack_trigger(trigger_id) to acknowledge a trigger.")
    lines.append("Then use get_board() or get_assignment() to work the card.")
    return '\n'.join(lines)

@mcp.tool()
def ack_trigger(trigger_id: str) -> str:
    """Acknowledge a trigger by its id. Marks it as picked up so it
    won't show in future poll_triggers() calls.

    Args:
        trigger_id: The trigger id returned by poll_triggers()
    """
    ok = _ack_trigger(trigger_id)
    if ok:
        return f"✅ Trigger '{trigger_id}' acknowledged."
    return f"❌ Trigger '{trigger_id}' not found or already acknowledged."

@mcp.tool()
def list_boards() -> str:
    """List all boards the user has, with card counts. The AI normally
    operates on the 'current' board; use switch_board to change which one.
    """
    board = _load_board()
    if not board:
        return "❌ No board data."
    all_boards = board.get('all_boards') or []
    if not all_boards:
        return f"Only one board visible: {board.get('board_name', '?')} ({board.get('total_lists', 0)} lists, {board.get('total_cards', 0)} cards)."
    lines = [f"📋 {len(all_boards)} board(s):"]
    current_id = board.get('current_board_id')
    for b in all_boards:
        total = sum(len(l.get('cards', [])) for l in b.get('lists', []))
        marker = ' ← current' if b.get('id') == current_id else ''
        lines.append(f"  {b.get('name', '?')} ({total} cards){marker}")
    return '\n'.join(lines)

@mcp.tool()
def switch_board(board_name: str) -> str:
    """Switch the AI's active board by name (exact or fuzzy match).

    Args:
        board_name: Name of the board to switch to
    """
    board = _load_board()
    if not board:
        return "❌ No board data."
    all_boards = board.get('all_boards') or []
    if not all_boards:
        return f"Only one board ({board.get('board_name', '?')}) is available."
    target = None
    n = board_name.lower()
    for b in all_boards:
        if b.get('name', '').lower() == n:
            target = b; break
    if not target:
        for b in all_boards:
            if n in b.get('name', '').lower():
                target = b; break
    if not target:
        return f"❌ Board '{board_name}' not found. Available: {[b.get('name') for b in all_boards]}"
    # Replace the top-level board fields with the target board's data
    target_lists = target.get('lists', [])
    board['board_name'] = target.get('name', board_name)
    board['current_board_id'] = target.get('id')
    board['lists'] = target_lists
    board['list_aliases'] = target.get('list_aliases', {})
    board['total_lists'] = len(target_lists)
    board['total_cards'] = sum(len(l.get('cards', [])) for l in target_lists)
    save_board(board)
    return f"✅ Switched to board '{board['board_name']}' ({board['total_lists']} lists, {board['total_cards']} cards)."

@mcp.tool()
def get_archived() -> str:
    """List all archived cards (across all boards). Use to recall completed
    work that's no longer on the active board."""
    board = _load_board()
    if not board:
        return "❌ No board data."
    archived = board.get('archived') or []
    if not archived:
        return "No archived cards."
    lines = [f"📦 {len(archived)} archived card(s):"]
    for a in archived:
        card = a.get('card', {})
        title = card.get('title', '?')
        who = card.get('author', 'human')
        lines.append(f"  • {title} (by {who})")
    return '\n'.join(lines)

@mcp.tool()
def restore_archived(card_title: str) -> str:
    """Restore an archived card back to the board. The card returns to its
    original list (or the first list if the original was deleted).

    Args:
        card_title: Title of the archived card (exact or fuzzy match)
    """
    board = _load_board()
    if not board:
        return "❌ No board data."
    archived = board.get('archived') or []
    if not archived:
        return "No archived cards to restore."
    target = None
    t = card_title.lower()
    for a in archived:
        if a.get('card', {}).get('title', '').lower() == t:
            target = a; break
    if not target:
        for a in archived:
            if t in a.get('card', {}).get('title', '').lower():
                target = a; break
    if not target:
        return f"❌ Archived card '{card_title}' not found."
    # Remove from archive
    archived.remove(target)
    board['archived'] = archived
    # Add to the original list (or first list)
    list_name = None
    for lst in board['lists']:
        if lst.get('name') == target.get('listId') or lst.get('id') == target.get('listId'):
            list_name = lst['name']
            lst['cards'].append(target['card'])
            break
    if not list_name and board['lists']:
        board['lists'][0]['cards'].append(target['card'])
        list_name = board['lists'][0]['name']
    recount(board)
    save_board(board)
    append_event(AGENT_ID, 'restore_archived', card_id=target['card'].get('id'),
                 card_title=target['card'].get('title'), list_name=list_name)
    push_to_browser(board, f'AI restored "{target["card"].get("title")}" from archive')
    return f"✅ Restored '{target['card'].get('title')}' to '{list_name}'."

@mcp.tool()
def snapshot() -> str:
    """Save a snapshot of the current board state for progress tracking."""
    board = _load_board()
    if not board:
        return "❌ No board data."
    filepath, snap = save_snapshot(board, source_file='mcp_tool')
    return f"✅ Snapshot saved: {snap['timestamp']}\nBoard: {board['board_name']} ({board['total_lists']} lists, {board['total_cards']} cards)"

@mcp.tool()
def get_diff() -> str:
    """Get the diff between the two most recent snapshots. Shows what moved, was added, or removed."""
    snapshots = load_snapshots()
    if len(snapshots) < 2:
        return f"Need at least 2 snapshots to diff. Currently have {len(snapshots)}."
    diff = diff_snapshots(snapshots[-2], snapshots[-1])
    return diff_to_text(diff)

@mcp.tool()
def get_history() -> str:
    """List all saved snapshots with timestamps and card counts."""
    snapshots = load_snapshots()
    if not snapshots:
        return "No snapshots yet."
    lines = [f"📸 {len(snapshots)} snapshots:"]
    for s in snapshots:
        b = s['board']
        lines.append(f"  {s['timestamp']} — {b['board_name']} ({b['total_lists']} lists, {b['total_cards']} cards)")
    return '\n'.join(lines)

@mcp.tool()
def get_progress_report() -> str:
    """Generate a full progress report across all snapshots — current state plus all changes over time."""
    snapshots = load_snapshots()
    return progress_report(snapshots)

@mcp.tool()
def get_my_activity(days: int = 7) -> str:
    """Show what I (this AI agent) did recently — events I authored in the last N days.

    Use to review your own contributions: cards added, moved, renamed, deleted.
    Args:
        days: Look back this many days (default 7).
    """
    from datetime import datetime as _dt, timedelta as _td
    since = (_dt.now() - _td(days=days)).isoformat()
    events = load_events(since_ts=since, agent_id=AGENT_ID)
    if not events:
        return f"No activity by agent '{AGENT_ID}' in the last {days} day(s)."
    header = f"📋 My activity (agent='{AGENT_ID}', last {days} day(s), {len(events)} event(s)):"
    return header + '\n' + events_to_text(events)

@mcp.tool()
def get_activity(days: int = 1, agent_id: str = "") -> str:
    """Show recent activity across all agents (or filter to one).

    Args:
        days: Look back this many days (default 1).
        agent_id: Optional filter — only events from this agent (e.g. 'mcp', 'daily_sync', 'push_cli').
    """
    from datetime import datetime as _dt, timedelta as _td
    since = (_dt.now() - _td(days=days)).isoformat()
    events = load_events(since_ts=since, agent_id=(agent_id or None))
    if not events:
        who = f"agent '{agent_id}'" if agent_id else 'any agent'
        return f"No activity by {who} in the last {days} day(s)."
    header = f"📋 Activity ({len(events)} event(s), last {days} day(s)"
    if agent_id:
        header += f", agent='{agent_id}'"
    header += '):'
    return header + '\n' + events_to_text(events)

# ===== Scrum Events =====

@mcp.tool()
def sprint_planning(goal: str = "", sprint_name: str = "Current Sprint") -> str:
    """Run Sprint Planning — review backlog, define sprint goal, move cards into the sprint.
    
    Reads the board, identifies candidates from Next-up/Backlog, and helps plan the sprint.
    Moves selected cards to the sprint list and saves a snapshot as the sprint baseline.
    
    Args:
        goal: Sprint goal (one sentence describing what to achieve this sprint)
        sprint_name: Sprint list name (default: 'Current Sprint')
    """
    board = _load_board()
    if not board:
        return "❌ No board data."
    
    # Find the sprint list: use explicit name if given, else role lookup.
    sprint_list = find_list(board, sprint_name) or find_list_by_role(board, 'sprint')
    if not sprint_list:
        return f"❌ Sprint list '{sprint_name}' not found. Available: {[l['name'] for l in board['lists']]}"
    
    # Gather candidates from backlog-role lists
    backlog_list = find_list_by_role(board, 'backlog')
    candidate_lists = []
    if backlog_list and backlog_list['cards']:
        candidate_lists.append(backlog_list)
    # Also include any other backlog-ish lists not already counted
    for lst in board['lists']:
        if lst is sprint_list or lst in candidate_lists:
            continue
        name_lower = lst['name'].lower()
        if any(kw in name_lower for kw in ['next', 'backlog', 'todo', 'to-do', 'to do']):
            if lst['cards']:
                candidate_lists.append(lst)
    
    # Already in sprint
    in_sprint = sprint_list['cards']
    
    # Build planning report
    lines = []
    lines.append(f"🏁 SPRINT PLANNING — {datetime.now().strftime('%Y-%m-%d')}")
    if goal:
        lines.append(f"   Goal: {goal}")
    lines.append("")
    
    lines.append(f"📋 Already in {sprint_list['name']} ({len(in_sprint)} cards):")
    for card in in_sprint:
        labels = ', '.join(l['title'] for l in card.get('labels', [])) if card.get('labels') else '-'
        desc = f" → {card['desc']}" if card.get('desc') else ''
        lines.append(f"   • {card['title']} [{labels}]{desc}")
    lines.append("")
    
    if candidate_lists:
        lines.append("📥 Candidates from backlog:")
        for lst in candidate_lists:
            lines.append(f"   {lst['name']} ({len(lst['cards'])} cards):")
            for card in lst['cards']:
                labels = ', '.join(l['title'] for l in card.get('labels', [])) if card.get('labels') else '-'
                lines.append(f"     • {card['title']} [{labels}]")
        lines.append("")
        lines.append("To move a card into the sprint, use: move_card(title, 'Current Sprint')")
    else:
        lines.append("No candidate cards in Next-up/Backlog.")
    
    # Save sprint baseline snapshot
    filepath, snap = save_snapshot(board, source_file='sprint_planning')
    lines.append(f"")
    lines.append(f"📸 Sprint baseline snapshot saved: {snap['timestamp']}")
    lines.append(f"   Total: {board['total_lists']} lists, {board['total_cards']} cards")
    
    return '\n'.join(lines)


@mcp.tool()
def daily_scrum() -> str:
    """Run Daily Scrum — check progress, identify blockers, plan today's work.
    
    Reviews what's In Progress and in Current Sprint, identifies blocked cards (On Hold),
    and suggests what to focus on today.
    """
    board = _load_board()
    if not board:
        return "❌ No board data."
    
    lines = []
    lines.append(f"☀️ DAILY SCRUM — {datetime.now().strftime('%Y-%m-%d %H:%M')}")
    lines.append("")
    
    # What's in progress
    in_progress = find_list_by_role(board, 'in_progress')
    current_sprint = find_list_by_role(board, 'sprint')
    on_hold = find_list_by_role(board, 'on_hold')
    done = find_list_by_role(board, 'done')
    
    lines.append("🔥 In Progress:")
    if in_progress and in_progress['cards']:
        for card in in_progress['cards']:
            desc = f" → {card['desc']}" if card.get('desc') else ''
            lines.append(f"   • {card['title']}{desc}")
    else:
        lines.append("   (nothing in progress)")
    lines.append("")
    
    lines.append("📋 Current Sprint:")
    if current_sprint and current_sprint['cards']:
        for card in current_sprint['cards']:
            desc = f" → {card['desc']}" if card.get('desc') else ''
            lines.append(f"   • {card['title']}{desc}")
    else:
        lines.append("   (sprint empty)")
    lines.append("")
    
    # Blockers
    lines.append("⛔ Blockers / On Hold:")
    if on_hold and on_hold['cards']:
        for card in on_hold['cards']:
            lines.append(f"   • {card['title']}")
    else:
        lines.append("   (no blockers)")
    lines.append("")
    
    # Done since last snapshot
    snapshots = load_snapshots()
    if len(snapshots) >= 2:
        diff = diff_snapshots(snapshots[-2], snapshots[-1])
        if diff.get('moved'):
            # Match against the done-role aliases for flexible list naming.
            done_names = set()
            if done:
                done_names.add(done['name'].lower())
            for a in _DEFAULT_ALIASES.get('done', []):
                done_names.add(a.lower())
            lines.append("✅ Completed since last check:")
            for m in diff['moved']:
                if m.get('to', '').lower() in done_names:
                    lines.append(f"   • {m['title']} ({m['from']} → {m['to']})")
            lines.append("")
    
    # Summary
    done_count = len(done['cards']) if done else 0
    ip_count = len(in_progress['cards']) if in_progress else 0
    sprint_count = len(current_sprint['cards']) if current_sprint else 0
    hold_count = len(on_hold['cards']) if on_hold else 0
    lines.append(f"📊 Summary: {sprint_count} in sprint | {ip_count} in progress | {hold_count} blocked | {done_count} done")
    lines.append("")
    lines.append("💡 Suggested focus: pick from In Progress or Current Sprint. Clear blockers first.")
    
    return '\n'.join(lines)


@mcp.tool()
def sprint_review() -> str:
    """Run Sprint Review — demonstrate completed work, gather feedback.
    
    Reviews what was completed this sprint (cards in Done), compares against sprint baseline,
    and shows what didn't get done. Uses snapshots to measure sprint progress.
    """
    board = _load_board()
    if not board:
        return "❌ No board data."
    
    snapshots = load_snapshots()
    done = find_list_by_role(board, 'done')
    current_sprint = find_list_by_role(board, 'sprint')
    in_progress = find_list_by_role(board, 'in_progress')
    on_hold = find_list_by_role(board, 'on_hold')
    
    lines = []
    lines.append(f"🎯 SPRINT REVIEW — {datetime.now().strftime('%Y-%m-%d')}")
    lines.append("")
    
    # Completed work
    lines.append(f"✅ Completed this sprint ({len(done['cards']) if done else 0} cards):")
    if done and done['cards']:
        for card in done['cards']:
            labels = ', '.join(l['title'] for l in card.get('labels', [])) if card.get('labels') else '-'
            lines.append(f"   • {card['title']} [{labels}]")
    else:
        lines.append("   (nothing completed)")
    lines.append("")
    
    # What's still in progress
    lines.append("🔥 Still in progress:")
    if in_progress and in_progress['cards']:
        for card in in_progress['cards']:
            lines.append(f"   • {card['title']}")
    else:
        lines.append("   (nothing in progress)")
    lines.append("")
    
    # What's still in sprint
    lines.append("📋 Remaining in sprint:")
    if current_sprint and current_sprint['cards']:
        for card in current_sprint['cards']:
            lines.append(f"   • {card['title']}")
    else:
        lines.append("   (sprint empty — all done!)")
    lines.append("")
    
    # What's blocked
    lines.append("⛔ Blocked / carried over:")
    if on_hold and on_hold['cards']:
        for card in on_hold['cards']:
            lines.append(f"   • {card['title']}")
    else:
        lines.append("   (no blockers)")
    lines.append("")
    
    # Overall progress from snapshots
    if len(snapshots) >= 2:
        lines.append("📈 Progress since sprint start:")
        diff = diff_snapshots(snapshots[0], snapshots[-1])
        s = diff.get('summary', {})
        lines.append(f"   +{s.get('cards_added',0)} added | -{s.get('cards_removed',0)} removed | ↔{s.get('cards_moved',0)} moved")
        if diff.get('moved'):
            for m in diff['moved']:
                lines.append(f"   {m['from']} → {m['to']}: {m['title']}")
    lines.append("")
    
    done_count = len(done['cards']) if done else 0
    total = board['total_cards']
    lines.append(f"📊 Sprint result: {done_count} done out of {total} total cards")
    
    return '\n'.join(lines)


@mcp.tool()
def sprint_retrospective() -> str:
    """Run Sprint Retrospective — reflect on process, identify improvements.
    
    Reviews what went well, what didn't, and what to improve next sprint.
    Uses board history and diffs to identify patterns. Writes action items to 'Room for Improvement'.
    """
    board = _load_board()
    if not board:
        return "❌ No board data."
    
    snapshots = load_snapshots()
    done = find_list_by_role(board, 'done')
    on_hold = find_list_by_role(board, 'on_hold')
    in_progress = find_list_by_role(board, 'in_progress')
    improvements = find_list(board, 'Room for Improvement')
    
    lines = []
    lines.append(f"🪞 SPRINT RETROSPECTIVE — {datetime.now().strftime('%Y-%m-%d')}")
    lines.append("")
    
    # What went well
    lines.append("✅ What went well:")
    if done and done['cards']:
        for card in done['cards']:
            lines.append(f"   • {card['title']}")
    else:
        lines.append("   (nothing completed — consider smaller tasks next sprint)")
    lines.append("")
    
    # What didn't go well
    lines.append("❌ What didn't go well:")
    issues = []
    if on_hold and on_hold['cards']:
        for card in on_hold['cards']:
            lines.append(f"   • Blocked: {card['title']}")
            issues.append(card['title'])
    if in_progress and in_progress['cards']:
        for card in in_progress['cards']:
            lines.append(f"   • Stuck in progress: {card['title']}")
            issues.append(card['title'])
    if not issues:
        lines.append("   (no issues identified)")
    lines.append("")
    
    # Patterns from snapshots
    if len(snapshots) >= 2:
        lines.append("📈 Patterns from board history:")
        for i in range(1, min(len(snapshots), 5)):
            diff = diff_snapshots(snapshots[i-1], snapshots[i])
            s = diff.get('summary', {})
            ts = snapshots[i].get('timestamp', '?')
            if s.get('cards_moved', 0) > 0 or s.get('cards_added', 0) > 0:
                lines.append(f"   {ts}: +{s.get('cards_added',0)} added, ↔{s.get('cards_moved',0)} moved, -{s.get('cards_removed',0)} removed")
        lines.append("")
    
    # Action items
    lines.append("🎯 Action items for next sprint:")
    action_items = []
    if issues:
        action_items.append(f"Unblock: {', '.join(issues[:3])}")
    if not done or len(done['cards']) == 0:
        action_items.append("Break work into smaller cards")
    if len(snapshots) < 2:
        action_items.append("Take snapshots more frequently for better tracking")
    
    for item in action_items:
        lines.append(f"   • {item}")
        # Add to Room for Improvement list
        if improvements:
            improvements['cards'].append({
                'id': _new_id('card_retro'),
                'title': item,
                'labels': [],
                'attachments': 0, 'cover_url': None, 'url': None
            })
    
    if action_items:
        save_board(board)
        push_to_browser(board, f'Sprint retrospective: added {len(action_items)} improvement item(s)')
        lines.append("")
        lines.append(f"📝 {len(action_items)} action item(s) added to 'Room for Improvement'")
    
    # Save retrospective snapshot
    filepath, snap = save_snapshot(board, source_file='sprint_retro')
    lines.append(f"📸 Retrospective snapshot saved: {snap['timestamp']}")
    
    return '\n'.join(lines)


if __name__ == "__main__":
    mcp.run(transport='stdio')