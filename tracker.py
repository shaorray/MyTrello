#!/usr/bin/env python3
"""
Trello Progress Tracker
- Parse saved Trello HTML → clean JSON snapshot
- Compare snapshots → diff report (moved, added, completed, removed)
- Store snapshots in <repo>/MyTrello/snapshots/
- Generate progress summary for LLM consumption

Usage:
  python3 tracker.py snapshot <saved.html>          # Save a new snapshot
  python3 tracker.py diff [--last N]                 # Diff last N snapshots
  python3 tracker.py status                          # Current board status
  python3 tracker.py history                         # List all snapshots
  python3 tracker.py report                          # Full progress report
"""
import re, json, sys, os, argparse, fcntl
from html import unescape
from datetime import datetime

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
SNAPSHOT_DIR = os.path.join(SCRIPT_DIR, 'snapshots')
os.makedirs(SNAPSHOT_DIR, exist_ok=True)

EVENTS_PATH = os.path.join(SNAPSHOT_DIR, 'events.jsonl')
_EVENTS_LOCK = os.path.join(SNAPSHOT_DIR, '.events.lock')
_BOARD_LOCK = os.path.join(SNAPSHOT_DIR, '.board.lock')


class BoardLockedError(Exception):
    """Raised when the board write lock cannot be acquired."""
    pass


def _acquire_board_lock(blocking=False, retries=10, retry_delay=0.05):
    """Acquire an exclusive board write lock. Returns the lock fd (to be
    released with _release_board_lock). If blocking=False, tries up to
    `retries` times with `retry_delay` seconds between attempts; raises
    BoardLockedError if it can't get the lock.
    """
    import time as _time
    lock_fd = os.open(_BOARD_LOCK, os.O_CREAT | os.O_RDWR, 0o644)
    if blocking:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        return lock_fd
    for _ in range(retries):
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return lock_fd
        except (BlockingIOError, OSError):
            _time.sleep(retry_delay)
    os.close(lock_fd)
    raise BoardLockedError("Could not acquire board write lock (another writer is active)")

# ===== Parser =====
def extract_board(html_content):
    name_m = re.search(r'data-testid="board-name-input"[^>]*value="([^"]+)"', html_content)
    board_name = unescape(name_m.group(1)) if name_m else 'Unknown Board'
    
    bg_m = re.search(r'--dynamic-background:\s*([^;]+);', html_content)
    bg_color = bg_m.group(1).strip() if bg_m else None
    
    list_blocks = re.split(r'data-testid="list-wrapper"', html_content)[1:]
    
    lists = []
    for block in list_blocks:
        name_m = re.search(r'data-testid="list-name"[^>]*>.*?<span[^>]*>([^<]+)</span>', block, re.DOTALL)
        list_name = unescape(name_m.group(1).strip()) if name_m else '???'
        
        card_splits = re.split(r'data-testid="trello-card"', block)[1:]
        cards = []
        for cs in card_splits:
            name_m = re.search(r'data-testid="card-name"[^>]*>([^<]+)</a>', cs)
            if not name_m:
                continue
            card_name = unescape(name_m.group(1).strip())
            
            id_m = re.search(r'data-card-id="([^"]+)"', cs)
            card_id = id_m.group(1) if id_m else None
            
            labels = []
            for label_m in re.finditer(
                r'data-testid="compact-card-label"[^>]*aria-label="Color:\s*([^,]+),\s*title:\s*"([^"]*)"[^>]*>([^<]*)</button>',
                cs[:3000]
            ):
                color = label_m.group(1).strip()
                title = unescape(label_m.group(2).strip())
                text_content = unescape(label_m.group(3).strip())
                labels.append({'color': color, 'title': title or text_content or color})
            
            attach_m = re.search(r'data-testid="card-attachments-count".*?>(\d+)</span>', cs, re.DOTALL)
            attachments = int(attach_m.group(1)) if attach_m else 0
            
            cover_m = re.search(r'data-testid="card-front-cover".*?background-image:\s*url\("([^"]+)"\)', cs)
            cover_url = cover_m.group(1) if cover_m else None
            
            url_m = re.search(r'href="(https://trello.com/c/[^"]+)"[^>]*data-testid="card-name"', cs)
            card_url = url_m.group(1) if url_m else None
            
            cards.append({
                'id': card_id,
                'title': card_name,
                'labels': labels,
                'attachments': attachments,
                'cover_url': cover_url,
                'url': card_url
            })
        
        lists.append({
            'name': list_name,
            'cards': cards
        })
    
    return {
        'board_name': board_name,
        'background': bg_color,
        'total_lists': len(lists),
        'total_cards': sum(len(l['cards']) for l in lists),
        'lists': lists
    }

# ===== Snapshot Management =====
def _atomic_write(path, data_str):
    """Write data to path atomically: temp file + os.replace."""
    tmp_path = path + '.tmp'
    with open(tmp_path, 'w', encoding='utf-8') as f:
        f.write(data_str)
    os.replace(tmp_path, path)

def save_snapshot(board, source_file=None, author=None):
    """Save a board state as a timestamped snapshot. Thread/process-safe
    via a file lock (only one writer at a time).

    Args:
        board: board dict.
        source_file: identifier of the producer (e.g. 'browser_sync', 'mcp_write').
        author: optional agent_id of whoever triggered this snapshot.
    """
    lock_fd = _acquire_board_lock()
    try:
        ts = datetime.now().strftime('%Y-%m-%d_%H%M%S')
        
        snapshot = {
            'timestamp': ts,
            'datetime': datetime.now().isoformat(),
            'source_file': source_file,
            'author': author,
            'board': normalize_board(board) or board
        }
        
        # Avoid same-second filename collisions by appending a zero-padded
        # counter suffix if needed (zero-padded so lexicographic sort matches
        # chronological order).
        filepath = os.path.join(SNAPSHOT_DIR, f'snapshot_{ts}.json')
        if os.path.exists(filepath):
            i = 1
            while os.path.exists(os.path.join(SNAPSHOT_DIR, f'snapshot_{ts}_{i:03d}.json')):
                i += 1
            filepath = os.path.join(SNAPSHOT_DIR, f'snapshot_{ts}_{i:03d}.json')
        
        _atomic_write(filepath, json.dumps(snapshot, indent=2, ensure_ascii=False))
        
        # Also update the "latest" pointer (atomic)
        latest_path = os.path.join(SNAPSHOT_DIR, 'latest.json')
        _atomic_write(latest_path, json.dumps(snapshot, indent=2, ensure_ascii=False))
        
        return filepath, snapshot
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)

def load_snapshots():
    """Load all snapshots sorted by timestamp. Skips corrupt files."""
    files = sorted([
        f for f in os.listdir(SNAPSHOT_DIR)
        if f.startswith('snapshot_') and f.endswith('.json')
    ])
    snapshots = []
    for f in files:
        try:
            with open(os.path.join(SNAPSHOT_DIR, f), 'r', encoding='utf-8') as fh:
                snapshots.append(json.load(fh))
        except (json.JSONDecodeError, OSError) as e:
            print(f"   ⚠️  Skipping corrupt snapshot {f}: {e}", file=sys.stderr)
    return snapshots

def get_latest_snapshot():
    """Get the most recent snapshot."""
    snaps = load_snapshots()
    return snaps[-1] if snaps else None

# ===== Append-only Event Log =====
# Every AI/agent write appends one JSON object per line to events.jsonl.
# Snapshots remain for full-board state diffs; events capture the granular
# history of who did what, when — including intermediate writes between
# snapshots. Each event: {ts, agent_id, action, card_id, card_title,
# list_name, details}.

def append_event(agent_id, action, card_id=None, card_title=None,
                  list_name=None, details=None):
    """Append a single event to the append-only event log (events.jsonl).

    Args:
        agent_id: who performed the action (e.g. 'mcp', 'daily_sync', 'push_cli').
        action: one of 'add_card','move_card','rename_card','delete_card',
                'add_list','rename_list','set_due','set_priority',
                'set_description','add_checklist','add_checklist_item',
                'toggle_checklist_item','add_comment','set_label'.
        card_id: id of the card affected (if any).
        card_title: title of the card (for human-readable history).
        list_name: list the card is in (or was moved to).
        details: dict of extra fields (e.g. {'from':'Backlog','to':'Done'}).
    """
    event = {
        'ts': datetime.now().isoformat(),
        'agent_id': agent_id or 'unknown',
        'action': action,
        'card_id': card_id,
        'card_title': card_title,
        'list_name': list_name,
        'details': details or {},
    }
    line = json.dumps(event, ensure_ascii=False)
    # Append under a file lock to avoid interleaved lines from concurrent writers.
    os.makedirs(os.path.dirname(EVENTS_PATH), exist_ok=True)
    lock_fd = os.open(_EVENTS_LOCK, os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        with open(EVENTS_PATH, 'a', encoding='utf-8') as f:
            f.write(line + '\n')
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)
    return event

def load_events(since_ts=None, agent_id=None, action=None, limit=None):
    """Read the event log, optionally filtered. Robust to partial/corrupt lines.

    Args:
        since_ts: ISO timestamp string; only events with ts >= this are returned.
        agent_id: only events from this agent.
        action: only events with this action.
        limit: cap number of returned events (most recent first when set).
    """
    if not os.path.exists(EVENTS_PATH):
        return []
    events = []
    try:
        with open(EVENTS_PATH, 'r', encoding='utf-8') as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue  # skip corrupt/partial line
                if since_ts and ev.get('ts', '') < since_ts:
                    continue
                if agent_id and ev.get('agent_id') != agent_id:
                    continue
                if action and ev.get('action') != action:
                    continue
                events.append(ev)
    except OSError:
        return []
    if limit and len(events) > limit:
        events = events[-limit:]
    return events

def events_to_text(events):
    """Render a list of events as compact, human-readable text."""
    if not events:
        return "(no events)"
    lines = []
    for ev in events:
        ts = ev.get('ts', '?')
        if len(ts) >= 16:
            ts = ts[5:16]  # MM-DD HH:MM
        agent = ev.get('agent_id', '?')
        action = ev.get('action', '?')
        title = ev.get('card_title') or ev.get('card_id') or ''
        lst = ev.get('list_name') or ''
        details = ev.get('details', {})
        parts = [ts, f"[{agent}]", action]
        if title:
            parts.append(f'"{title}"')
        if lst:
            parts.append(f'({lst})')
        if details:
            d = ' '.join(f'{k}={v}' for k, v in details.items())
            parts.append(d)
        lines.append(' '.join(parts))
    return '\n'.join(lines)

# ===== Schema Normalization =====
# Producers (browser, extract_trello, mcp, push, daily_sync) emit slightly
# different board shapes. normalize_board backfills defaults so every
# consumer can rely on card fields existing — no more defensive .get().

_CARD_DEFAULTS = {
    'id': None,
    'title': '',
    'desc': '',
    'labels': [],
    'due': '',
    'priority': '',
    'checklists': [],
    'comments': [],
    'attachments': 0,
    'cover_url': None,
    'url': None,
    'author': '',
    'assignee': '',
    'instruction': '',
    'notified': False,
}


def normalize_card(raw):
    """Return a card dict with all expected fields, backfilling defaults.
    Preserves unknown fields (forward-compat) but coerces known ones.
    """
    if not isinstance(raw, dict):
        return dict(_CARD_DEFAULTS)
    c = dict(_CARD_DEFAULTS)
    for k, default in _CARD_DEFAULTS.items():
        if k in raw:
            v = raw[k]
            if k in ('labels', 'checklists', 'comments') and v is None:
                v = []
            c[k] = v if v is not None else default
    # Keep any extra keys the producer emitted (forward-compat).
    for k, v in raw.items():
        if k not in c:
            c[k] = v
    return c


def normalize_list(raw):
    """Return a list dict with name + normalized cards."""
    if not isinstance(raw, dict):
        return {'name': '???', 'cards': []}
    name = raw.get('name', raw.get('title', '???'))
    cards = [normalize_card(c) for c in (raw.get('cards') or [])]
    out = {'name': name, 'cards': cards}
    # Preserve extras (e.g. color, card_count, id).
    for k, v in raw.items():
        if k not in out and k != 'cards':
            out[k] = v
    return out


def normalize_board(raw):
    """Return a board dict with the canonical shape.

    Guarantees: top-level board_name, total_lists, total_cards, lists[] where
    each list has name + cards[]; each card has id, title, desc, labels, due,
    priority, checklists, comments, attachments, cover_url, url, author.
    Unknown top-level keys are preserved (forward-compat).
    Returns None if `raw` is not a dict or has no 'lists'.
    """
    if not isinstance(raw, dict):
        return None
    raw_lists = raw.get('lists')
    if not isinstance(raw_lists, list):
        return None
    lists = [normalize_list(l) for l in raw_lists]
    out = dict(raw)  # preserve unknown top-level keys
    out['board_name'] = raw.get('board_name', 'Unknown Board')
    out['total_lists'] = len(lists)
    out['total_cards'] = sum(len(l['cards']) for l in lists)
    out['lists'] = lists
    return out


# Default role→list-name aliases. Boards can override via
# board['list_aliases'] = {'done': ['Done','✅ Done','Completed'], ...}
# Roles: done, in_progress, on_hold, backlog, sprint
_DEFAULT_ALIASES = {
    'done': ['Done', 'Completed', '✅ Done', 'Finished'],
    'in_progress': ['In Progress', 'Doing', 'WIP', 'Active'],
    'on_hold': ['On Hold', 'Blocked', 'Paused', 'Waiting'],
    'backlog': ['Next-up', 'Backlog', 'To Do', 'Todo', 'Up Next', 'Next Up'],
    'sprint': ['Current Sprint', 'Sprint', 'This Sprint'],
}


def find_list_by_role(board, role):
    """Find a list by Scrum role (done/in_progress/on_hold/backlog/sprint).

    Checks board['list_aliases'][role] first (exact match, case-insensitive),
    then falls back to _DEFAULT_ALIASES[role], then to a fuzzy substring
    match on the role name itself. Returns the list dict or None.
    """
    aliases = []
    if isinstance(board, dict):
        custom = board.get('list_aliases')
        if isinstance(custom, dict) and role in custom:
            aliases = custom[role]
    aliases = aliases or _DEFAULT_ALIASES.get(role, [role])
    # Normalize
    aliases_lower = [str(a).lower() for a in aliases]
    lists = board.get('lists', []) if isinstance(board, dict) else []
    # First pass: exact match against any alias
    for lst in lists:
        if lst.get('name', '').lower() in aliases_lower:
            return lst
    # Second pass: substring match against aliases
    for lst in lists:
        n = lst.get('name', '').lower()
        for a in aliases_lower:
            if a in n or n in a:
                return lst
    return None


# ===== Diff Engine =====
def diff_snapshots(old, new):
    """Compare two snapshots and return changes."""
    old_board = old['board'] if 'board' in old else old
    new_board = new['board'] if 'board' in new else new
    
    old_list_names = [l['name'] for l in old_board['lists']]
    new_list_names = [l['name'] for l in new_board['lists']]
    
    # Build card → list mapping for old and new
    old_card_map = {}  # card_id → (list_name, card)
    new_card_map = {}
    
    for lst in old_board['lists']:
        for card in lst['cards']:
            old_card_map[card['id'] or card['title']] = (lst['name'], card)
    
    for lst in new_board['lists']:
        for card in lst['cards']:
            new_card_map[card['id'] or card['title']] = (lst['name'], card)
    
    old_ids = set(old_card_map.keys())
    new_ids = set(new_card_map.keys())
    
    # Added cards
    added = []
    for cid in new_ids - old_ids:
        lst_name, card = new_card_map[cid]
        added.append({'title': card['title'], 'list': lst_name, 'labels': card['labels']})
    
    # Removed cards
    removed = []
    for cid in old_ids - new_ids:
        lst_name, card = old_card_map[cid]
        removed.append({'title': card['title'], 'list': lst_name})
    
    # Moved cards (list changed)
    moved = []
    for cid in old_ids & new_ids:
        old_list, old_card = old_card_map[cid]
        new_list, new_card = new_card_map[cid]
        if old_list != new_list:
            moved.append({
                'title': new_card['title'],
                'from': old_list,
                'to': new_list,
                'labels': new_card['labels']
            })
    
    # Label changes (same card, different labels)
    label_changed = []
    for cid in old_ids & new_ids:
        old_list, old_card = old_card_map[cid]
        new_list, new_card = new_card_map[cid]
        old_labels = set(
            (f"{l['color']}:{l['title']}" if isinstance(l, dict) else str(l))
            for l in (old_card.get('labels') or [])
        )
        new_labels = set(
            (f"{l['color']}:{l['title']}" if isinstance(l, dict) else str(l))
            for l in (new_card.get('labels') or [])
        )
        if old_labels != new_labels:
            added_labels = new_labels - old_labels
            removed_labels = old_labels - new_labels
            label_changed.append({
                'title': new_card['title'],
                'added_labels': list(added_labels),
                'removed_labels': list(removed_labels)
            })
    
    # List structure changes
    lists_added = [n for n in new_list_names if n not in old_list_names]
    lists_removed = [n for n in old_list_names if n not in new_list_names]
    
    # Per-list card count changes
    list_counts = []
    for lst_name in new_list_names:
        new_count = len(new_board['lists'][new_list_names.index(lst_name)]['cards'])
        if lst_name in old_list_names:
            old_count = len(old_board['lists'][old_list_names.index(lst_name)]['cards'])
            if old_count != new_count:
                list_counts.append({
                    'list': lst_name,
                    'old_count': old_count,
                    'new_count': new_count,
                    'delta': new_count - old_count
                })
    
    return {
        'old_timestamp': old.get('timestamp', old.get('datetime', 'unknown')),
        'new_timestamp': new.get('timestamp', new.get('datetime', 'unknown')),
        'summary': {
            'cards_added': len(added),
            'cards_removed': len(removed),
            'cards_moved': len(moved),
            'label_changes': len(label_changed),
            'lists_added': len(lists_added),
            'lists_removed': len(lists_removed),
        },
        'added': added,
        'removed': removed,
        'moved': moved,
        'label_changed': label_changed,
        'lists_added': lists_added,
        'lists_removed': lists_removed,
        'list_count_changes': list_counts,
    }

# ===== Report Formatters =====
def board_to_text(board):
    """Compact text summary of a board."""
    lines = []
    lines.append(f"📋 {board['board_name']}")
    lines.append(f"   {board['total_lists']} lists | {board['total_cards']} cards")
    lines.append("")
    
    for lst in board['lists']:
        cards = lst['cards']
        icon = _list_icon(lst['name'])
        lines.append(f"{icon} {lst['name']} ({len(cards)})")
        for card in cards:
            label_str = ''
            if card['labels']:
                label_str = ' [' + ', '.join(l['title'] for l in card['labels']) + ']'
            attach_str = f" 📎{card['attachments']}" if card['attachments'] else ''
            lines.append(f"   • {card['title']}{label_str}{attach_str}")
        if not cards:
            lines.append("   • (empty)")
        lines.append("")
    
    return '\n'.join(lines)

def diff_to_text(diff):
    """Human-readable diff report."""
    s = diff['summary']
    lines = []
    lines.append(f"📊 Progress: {diff['old_timestamp']} → {diff['new_timestamp']}")
    lines.append(f"   +{s['cards_added']} added | -{s['cards_removed']} removed | ↔{s['cards_moved']} moved | 🏷{s['label_changes']} label changes")
    lines.append("")
    
    if diff['moved']:
        lines.append("↔ Cards moved:")
        for m in diff['moved']:
            labels = f" [{', '.join(l['title'] for l in m['labels'])}]" if m['labels'] else ''
            lines.append(f"   {m['from']} → {m['to']}: {m['title']}{labels}")
        lines.append("")
    
    if diff['added']:
        lines.append("➕ New cards:")
        for a in diff['added']:
            labels = f" [{', '.join(l['title'] for l in a['labels'])}]" if a['labels'] else ''
            lines.append(f"   {a['list']}: {a['title']}{labels}")
        lines.append("")
    
    if diff['removed']:
        lines.append("➖ Removed cards:")
        for r in diff['removed']:
            lines.append(f"   {r['list']}: {r['title']}")
        lines.append("")
    
    if diff['label_changed']:
        lines.append("🏷 Label changes:")
        for lc in diff['label_changed']:
            parts = []
            if lc['added_labels']:
                parts.append(f"+[{', '.join(lc['added_labels'])}]")
            if lc['removed_labels']:
                parts.append(f"-[{', '.join(lc['removed_labels'])}]")
            lines.append(f"   {lc['title']}: {' '.join(parts)}")
        lines.append("")
    
    if diff['lists_added']:
        lines.append(f"📋 New lists: {', '.join(diff['lists_added'])}")
    if diff['lists_removed']:
        lines.append(f"🗑 Removed lists: {', '.join(diff['lists_removed'])}")
    
    if diff['list_count_changes']:
        lines.append("📊 List count changes:")
        for lc in diff['list_count_changes']:
            sign = '+' if lc['delta'] > 0 else ''
            lines.append(f"   {lc['list']}: {lc['old_count']} → {lc['new_count']} ({sign}{lc['delta']})")
        lines.append("")
    
    if not any([diff['moved'], diff['added'], diff['removed'], diff['label_changed'],
                diff['lists_added'], diff['lists_removed'], diff['list_count_changes']]):
        lines.append("✅ No changes detected.")
    
    return '\n'.join(lines)

def progress_report(snapshots):
    """Full progress report across all snapshots."""
    if len(snapshots) < 2:
        if len(snapshots) == 1:
            return board_to_text(snapshots[0]['board'])
        return "No snapshots available."
    
    lines = []
    lines.append("=" * 60)
    lines.append(f"📈 PROGRESS REPORT: {snapshots[0]['board']['board_name']}")
    lines.append(f"   Snapshots: {len(snapshots)}")
    lines.append(f"   Period: {snapshots[0]['timestamp']} → {snapshots[-1]['timestamp']}")
    lines.append("=" * 60)
    lines.append("")
    
    # Current state
    lines.append("--- CURRENT STATE ---")
    lines.append(board_to_text(snapshots[-1]['board']))
    
    # Diffs between consecutive snapshots
    lines.append("--- CHANGES OVER TIME ---")
    for i in range(1, len(snapshots)):
        diff = diff_snapshots(snapshots[i-1], snapshots[i])
        lines.append(diff_to_text(diff))
    
    # Overall summary
    if len(snapshots) >= 2:
        total_diff = diff_snapshots(snapshots[0], snapshots[-1])
        lines.append("--- OVERALL SUMMARY ---")
        lines.append(diff_to_text(total_diff))
    
    return '\n'.join(lines)

def _list_icon(name):
    """Pick an emoji icon based on list name."""
    name_lower = name.lower()
    if 'done' in name_lower or 'complete' in name_lower or 'finish' in name_lower:
        return '✅'
    elif 'progress' in name_lower or 'doing' in name_lower or 'current' in name_lower or 'sprint' in name_lower:
        return '🔥'
    elif 'hold' in name_lower or 'block' in name_lower or 'wait' in name_lower:
        return '⛔'
    elif 'backlog' in name_lower or 'next' in name_lower or 'todo' in name_lower or 'to do' in name_lower or 'to-do' in name_lower:
        return '📋'
    elif 'question' in name_lower:
        return '❓'
    elif 'idea' in name_lower or 'icebox' in name_lower:
        return '💡'
    elif 'junk' in name_lower or 'drawer' in name_lower:
        return '🗑'
    elif 'improve' in name_lower:
        return '📈'
    elif 'awesome' in name_lower or 'win' in name_lower:
        return '🎉'
    elif 'manifest' in name_lower or 'love' in name_lower or 'wish' in name_lower:
        return '🌟'
    elif 'resource' in name_lower:
        return '📚'
    elif 'content' in name_lower:
        return '📝'
    return '📋'

# ===== CLI =====
def cmd_snapshot(args):
    """Parse HTML and save snapshot."""
    with open(args.html_file, 'r', encoding='utf-8') as f:
        html_content = f.read()
    board = extract_board(html_content)
    filepath, snapshot = save_snapshot(board, source_file=args.html_file)
    print(f"✅ Snapshot saved: {filepath}")
    print(f"   Board: {board['board_name']}")
    print(f"   {board['total_lists']} lists | {board['total_cards']} cards")
    if args.text:
        print()
        print(board_to_text(board))

def cmd_diff(args):
    """Diff last N snapshots."""
    snapshots = load_snapshots()
    if len(snapshots) < 2:
        print("Need at least 2 snapshots to diff.")
        return
    
    if args.last and args.last < len(snapshots):
        # Diff last N against the one before them
        old = snapshots[-(args.last + 1)]
        new = snapshots[-1]
    else:
        old = snapshots[-2]
        new = snapshots[-1]
    
    diff = diff_snapshots(old, new)
    print(diff_to_text(diff))

def cmd_status(args):
    """Show current board status."""
    snap = get_latest_snapshot()
    if not snap:
        print("No snapshots available. Run: python3 tracker.py snapshot <saved.html>")
        return
    print(board_to_text(snap['board']))
    print(f"   📸 Last snapshot: {snap['timestamp']}")

def cmd_history(args):
    """List all snapshots."""
    snapshots = load_snapshots()
    if not snapshots:
        print("No snapshots yet.")
        return
    print(f"📸 {len(snapshots)} snapshots:")
    for s in snapshots:
        board = s['board']
        print(f"  {s['timestamp']} — {board['board_name']} ({board['total_lists']} lists, {board['total_cards']} cards)")

def cmd_report(args):
    """Full progress report."""
    snapshots = load_snapshots()
    print(progress_report(snapshots))

if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='Trello Progress Tracker')
    sub = parser.add_subparsers(dest='command')
    
    p_snap = sub.add_parser('snapshot', help='Parse HTML and save snapshot')
    p_snap.add_argument('html_file', help='Saved Trello HTML file')
    p_snap.add_argument('--text', action='store_true', help='Also print board text')
    
    p_diff = sub.add_parser('diff', help='Diff last snapshots')
    p_diff.add_argument('--last', type=int, help='Diff last Nth snapshot against latest')
    
    sub.add_parser('status', help='Show current board status')
    sub.add_parser('history', help='List all snapshots')
    sub.add_parser('report', help='Full progress report')
    
    args = parser.parse_args()
    
    if args.command == 'snapshot':
        cmd_snapshot(args)
    elif args.command == 'diff':
        cmd_diff(args)
    elif args.command == 'status':
        cmd_status(args)
    elif args.command == 'history':
        cmd_history(args)
    elif args.command == 'report':
        cmd_report(args)
    else:
        parser.print_help()