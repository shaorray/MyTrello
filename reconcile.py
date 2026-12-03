#!/usr/bin/env python3
"""
MyTrello Reconcile Engine — file-based agent contract.

Scans the tasks/ directory for changes made by file-based AI agents
(Claude Code, Cursor, etc.) and syncs them back to the board (latest.json).

Key concepts adapted from ContextOps:
- Shadow state: SHA-256 hash of every software-written file, so we can
  distinguish our own writes from agent edits.
- Stability window: ingest a change only after 2 identical scans (prevents
  reading half-written files).
- Transition policy: validate column moves; auto-revert illegal ones.
- Task files: Markdown + YAML frontmatter, one per card.
"""
import os, sys, json, hashlib, re, time, threading, fcntl
from datetime import datetime
from pathlib import Path

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SCRIPT_DIR)

TASKS_DIR = os.path.join(SCRIPT_DIR, 'tasks')
SNAPSHOT_DIR_FOR_LATEST = os.path.join(SCRIPT_DIR, 'snapshots')
SHADOW_PATH = os.path.join(SNAPSHOT_DIR_FOR_LATEST, '.task_shadow.json')
RECONCILE_INTERVAL = float(os.environ.get('MYTRELLO_RECONCILE_INTERVAL', '1.0'))

from tracker import (_atomic_write, normalize_board, save_snapshot,
                      append_event, _acquire_board_lock, BoardLockedError, SNAPSHOT_DIR)
import yaml

try:
    from yaml import safe_load as _yaml_load
except ImportError:
    _yaml_load = None


# ===== Task file render/parse =====

def render_task_md(card, list_name):
    """Render a card dict as a Markdown task file with YAML frontmatter."""
    labels = card.get('labels') or []
    if labels and isinstance(labels[0], dict):
        label_strs = [f"{l.get('color','')}:{l.get('title','')}" for l in labels]
    else:
        label_strs = list(labels)
    checklists = card.get('checklists') or []
    cl_lines = []
    for cl in checklists:
        cl_lines.append(f"### {cl.get('title', 'Checklist')}")
        for item in (cl.get('items') or []):
            check = '[x]' if item.get('done') else '[ ]'
            cl_lines.append(f"- {check} {item.get('text', '')}")
        cl_lines.append("")
    comments = card.get('comments') or []
    comment_lines = []
    for cm in comments:
        who = cm.get('agent_id', 'user')
        ts = cm.get('ts', '')
        text = cm.get('text', '')
        comment_lines.append(f"[{who}] {ts} — {text}")
    fm = {
        'id': card.get('id', ''),
        'title': card.get('title', ''),
        'column': _list_to_column(list_name),
        'owner': 'agent' if _list_to_column(list_name) == 'AGENT_IN_PROGRESS' else 'human',
        'assignee': card.get('assignee', ''),
        'priority': card.get('priority', ''),
        'due': card.get('due', ''),
        'labels': label_strs,
        'author': card.get('author', ''),
        'notified': bool(card.get('notified', False)),
        'list': list_name,
        'updated_at': card.get('updated_at', '') or datetime.now().isoformat(),
    }
    # Sprint layer fields (forward-compat): only emitted when present so old
    # task files stay unchanged.
    for _k in ('sprint', 'status', 'points', 'sprint_tier',
               'task_id', 'task_owner', 'goal', 'method'):
        if card.get(_k) not in (None, ''):
            fm[_k] = card[_k]
    lines = ['---']
    for k, v in fm.items():
        if isinstance(v, list):
            if v:
                lines.append(f'{k}:')
                for item in v:
                    lines.append(f'  - {item}')
            else:
                lines.append(f'{k}: []')
        elif isinstance(v, bool):
            lines.append(f'{k}: {str(v).lower()}')
        elif isinstance(v, str) and (':' in v or '#' in v or v.startswith('-') or v.startswith('!') or v.startswith('&') or v.startswith('*') or v.startswith('?') or v.startswith('|') or v.startswith('>') or v.startswith('%') or v.startswith('@') or v.startswith('`')):
            # Quote strings that contain YAML-special characters
            escaped = v.replace("'", "''")
            lines.append(f"{k}: '{escaped}'")
        elif v:
            lines.append(f'{k}: {v}')
        else:
            lines.append(f'{k}: ""')
    lines.append('---')
    lines.append('')
    lines.append(f"## Description")
    lines.append(card.get('desc', '') or '')
    lines.append('')
    lines.append(f"## Instruction")
    lines.append(card.get('instruction', '') or '')
    lines.append('')
    lines.append(f"## Checklists")
    if cl_lines:
        lines.extend(cl_lines)
    else:
        lines.append('(none)')
    lines.append('')
    lines.append(f"## Comments")
    if comment_lines:
        lines.extend(comment_lines)
    else:
        lines.append('(none)')
    lines.append('')
    lines.append(f"## Output")
    lines.append('(agent fills this in)')
    return '\n'.join(lines) + '\n'


_TASK_ID_RE = re.compile(r'^TASK-\d{4}$')


def parse_task_md(content):
    """Parse a Markdown task file back into a card dict + list_name."""
    # Split frontmatter from body
    if not content.startswith('---'):
        raise ValueError("missing YAML frontmatter")
    parts = content.split('---', 2)
    if len(parts) < 3:
        raise ValueError("malformed frontmatter")
    fm_text = parts[1].strip()
    body = parts[2]
    fm = _yaml_load(fm_text) or {} if _yaml_load else {}
    
    # Parse body sections
    sections = {}
    current = None
    for line in body.split('\n'):
        if line.startswith('## '):
            current = line[3:].strip().lower()
            sections[current] = []
        elif current:
            sections[current].append(line)
    
    desc = '\n'.join(sections.get('description', [])).strip()
    instruction = '\n'.join(sections.get('instruction', [])).strip()
    output_lines = sections.get('output', [])
    output = '\n'.join(output_lines).strip()
    
    # Parse comments
    comments = []
    for line in sections.get('comments', []):
        line = line.strip()
        if not line or line == '(none)':
            continue
        m = re.match(r'^\[(\w+)\]\s*(.*?)\s+—\s*(.*)$', line)
        if m:
            comments.append({'agent_id': m.group(1), 'ts': m.group(2), 'text': m.group(3)})
        else:
            comments.append({'agent_id': 'unknown', 'ts': '', 'text': line})
    
    # Parse checklists
    checklists = []
    current_cl = None
    for line in sections.get('checklists', []):
        line = line.strip()
        if not line or line == '(none)':
            continue
        if line.startswith('### '):
            if current_cl:
                checklists.append(current_cl)
            current_cl = {'title': line[4:].strip(), 'items': []}
        elif line.startswith('- [x] ') and current_cl:
            current_cl['items'].append({'text': line[6:], 'done': True})
        elif line.startswith('- [ ] ') and current_cl:
            current_cl['items'].append({'text': line[6:], 'done': False})
    if current_cl:
        checklists.append(current_cl)
    
    # Build card dict
    labels_raw = fm.get('labels', [])
    labels = []
    if isinstance(labels_raw, list):
        for l in labels_raw:
            if ':' in str(l):
                color, title = str(l).split(':', 1)
                labels.append({'color': color, 'title': title})
            elif l:
                labels.append({'color': l, 'title': l})
    
    card = {
        'id': str(fm.get('id', '')),
        'title': str(fm.get('title', '')),
        'desc': desc,
        'instruction': instruction,
        'labels': labels,
        'due': str(fm.get('due', '')),
        'priority': str(fm.get('priority', '')),
        'checklists': checklists,
        'comments': comments,
        'assignee': str(fm.get('assignee', '')),
        'author': str(fm.get('author', '')),
        'notified': bool(fm.get('notified', False)),
        'updated_at': str(fm.get('updated_at', '')),
        # Sprint layer fields
        'sprint': str(fm['sprint']) if fm.get('sprint') else None,
        'status': str(fm['status']) if fm.get('status') else '',
        'points': fm.get('points'),
        'sprint_tier': fm.get('sprint_tier'),
        'task_id': str(fm['task_id']) if fm.get('task_id') else None,
        'task_owner': str(fm['task_owner']) if fm.get('task_owner') else '',
        'goal': str(fm['goal']) if fm.get('goal') else '',
        'method': str(fm['method']) if fm.get('method') else '',
        'attachments': 0,
        'cover_url': None,
        'url': None,
    }
    list_name = str(fm.get('list', ''))
    column = str(fm.get('column', ''))
    return card, list_name, column, output


# ===== Column mapping =====

# Map MyTrello list names to ContextOps-style columns and back.
# Uses list_aliases if available; falls back to fuzzy matching.
_DEFAULT_COLUMN_MAP = {
    'BACKLOG': ['Backlog', 'Next-up', 'Next Up', 'To Do', 'Todo'],
    'READY_FOR_AGENT': ['Ready for Agent', 'Ready', 'Queue', 'To Do Next'],
    'AGENT_IN_PROGRESS': ['In Progress', 'Doing', 'WIP', 'Active', 'Current Sprint'],
    'REVIEW_REQUIRED': ['Review', 'Review Required', 'In Review', 'Needs Review'],
    'HUMAN_IN_PROGRESS': ['Human In Progress', 'Human Work', 'Manual'],
    'BLOCKED': ['Blocked', 'On Hold', 'Stuck', 'Waiting'],
    'DONE': ['Done', 'Completed', 'Finished', 'Shipped'],
}


def _list_to_column(list_name, board=None):
    """Map a list name to a column key. Falls back to BACKLOG."""
    if not list_name:
        return 'BACKLOG'
    ln = list_name.lower()
    # Check board list_aliases first
    if board and isinstance(board.get('list_aliases'), dict):
        for col, names in board['list_aliases'].items():
            col_key = col.upper().replace('-', '_')
            for n in names:
                if n.lower() == ln:
                    return col_key
    # Check default map
    for col, names in _DEFAULT_COLUMN_MAP.items():
        if ln in [n.lower() for n in names]:
            return col
    # Fuzzy: if list name contains a known column keyword
    for col, names in _DEFAULT_COLUMN_MAP.items():
        for n in names:
            if n.lower() in ln or ln in n.lower():
                return col
    return 'BACKLOG'


def _column_to_list(column, board):
    """Map a column key back to a board list name."""
    # Check board list_aliases
    if isinstance(board.get('list_aliases'), dict):
        col_lower = column.lower().replace('_', '-')
        for col, names in board['list_aliases'].items():
            if col == col_lower and names:
                # Find the matching list in board
                for lst in board.get('lists', []):
                    if lst['name'] in names:
                        return lst['name']
    # Check default map
    names = _DEFAULT_COLUMN_MAP.get(column, [])
    for n in names:
        for lst in board.get('lists', []):
            if lst['name'].lower() == n.lower():
                return lst['name']
    # Fuzzy
    for n in names:
        for lst in board.get('lists', []):
            if n.lower() in lst['name'].lower() or lst['name'].lower() in n.lower():
                return lst['name']
    return None  # no matching list found


# ===== Transition policy =====

_AGENT_ALLOWED = {
    ('READY_FOR_AGENT', 'AGENT_IN_PROGRESS'),
    ('AGENT_IN_PROGRESS', 'REVIEW_REQUIRED'),
    ('AGENT_IN_PROGRESS', 'BLOCKED'),
    ('READY_FOR_AGENT', 'BLOCKED'),
    ('BLOCKED', 'AGENT_IN_PROGRESS'),
    ('BLOCKED', 'READY_FOR_AGENT'),
}
_HUMAN_FORBIDDEN = {'AGENT_IN_PROGRESS'}
_AGENT_FORBIDDEN = {'DONE', 'HUMAN_IN_PROGRESS'}


def validate_transition(origin, frm, to):
    """origin: 'human' | 'agent'. Returns (ok, reason)."""
    if to == frm:
        return True, ''
    if origin == 'human':
        if to in _HUMAN_FORBIDDEN:
            return False, f'humans never move cards into {to}'
        return True, ''
    # agent
    if to in _AGENT_FORBIDDEN:
        return False, f'agents may never set column {to}'
    if (frm, to) in _AGENT_ALLOWED:
        return True, ''
    return False, f'agent transition {frm} -> {to} is not allowed'


# ===== Shadow state =====

class TaskShadow:
    """In-memory shadow state: {relative_path: {hash, card_id, list_name}}.
    Persisted best-effort to snapshots/.task_shadow.json."""
    
    def __init__(self):
        self.entries = {}
        self._load()
    
    def _load(self):
        try:
            with open(SHADOW_PATH, 'r', encoding='utf-8') as f:
                self.entries = json.load(f)
        except (FileNotFoundError, json.JSONDecodeError):
            self.entries = {}
    
    def _persist(self):
        try:
            _atomic_write(SHADOW_PATH, json.dumps(self.entries, ensure_ascii=False))
        except Exception:
            pass
    
    def get(self, rel):
        return self.entries.get(rel)
    
    def put(self, rel, content_hash, card_id, list_name):
        self.entries[rel] = {'hash': content_hash, 'card_id': card_id, 'list': list_name}
        self._persist()
    
    def drop(self, rel):
        self.entries.pop(rel, None)
        self._persist()


def _sha256(content):
    return hashlib.sha256(content.encode('utf-8')).hexdigest()


# ===== Reconcile loop =====

class Reconciler:
    """Scans tasks/ for agent-made changes and syncs them to the board."""
    
    def __init__(self):
        self.shadow = TaskShadow()
        self.last_scan = {}  # rel -> hash awaiting stability
        self._stop = False
    
    def stop(self):
        self._stop = True
    
    def run_forever(self, interval=None):
        """Background loop. Call from a daemon thread."""
        interval = interval or RECONCILE_INTERVAL
        while not self._stop:
            try:
                self.run_once()
            except Exception as e:
                print(f"   ⚠️  Reconcile error: {e}", file=sys.stderr)
            time.sleep(interval)
    
    def run_once(self):
        """Scan tasks/ for changes, classify, and sync to board."""
        if not os.path.isdir(TASKS_DIR):
            return
        # Load current board
        from mcp_server_helpers import _load_board_raw
        board = _load_board_raw()
        if not board:
            return
        changed = False
        for fname in sorted(os.listdir(TASKS_DIR)):
            if not fname.endswith('.md') or fname == 'AGENTS.md':
                continue
            fpath = os.path.join(TASKS_DIR, fname)
            rel = fname
            try:
                with open(fpath, 'r', encoding='utf-8') as f:
                    content = f.read()
            except OSError:
                continue
            h = _sha256(content)
            sh = self.shadow.get(rel)
            if sh and sh['hash'] == h:
                self.last_scan.pop(rel, None)
                continue
            # Stability window: wait for 2 identical scans
            if self.last_scan.get(rel) != h:
                self.last_scan[rel] = h
                continue
            self.last_scan.pop(rel, None)
            # Ingest the change
            if self._ingest(rel, content, h, board):
                changed = True
        if changed:
            self.shadow._persist()
    
    def _ingest(self, rel, content, h, board):
        """Parse a changed task file and apply it to the board. Returns True if board changed."""
        try:
            card, list_name, column, output = parse_task_md(content)
        except Exception as e:
            print(f"   ⚠️  Parse error in {rel}: {e}", file=sys.stderr)
            return False
        
        sh = self.shadow.get(rel)
        is_new = sh is None
        
        # Find the card on the board by id (exact match)
        found = None
        found_list = None
        for lst in board.get('lists', []):
            for c in lst.get('cards', []):
                if c.get('id') == card['id']:
                    found = c
                    found_list = lst
                    break
            if found:
                break
        
        # If not found by ID, try by title (case-insensitive) to avoid duplicates
        if not found and card['title']:
            t = card['title'].lower()
            for lst in board.get('lists', []):
                for c in lst.get('cards', []):
                    if c.get('title', '').lower() == t:
                        found = c
                        found_list = lst
                        break
                if found:
                    break
        
        if not found:
            # Only adopt if the shadow has NO record of this file (i.e. it
            # was genuinely created by an agent, not orphaned by render_all_tasks
            # skipping a duplicate). If shadow knows about it, it was a
            # software-written file that got orphaned — just update the shadow.
            if sh is not None:
                # File was software-written but its card was removed (dedup).
                # Don't adopt as a new card. Update shadow to match current content.
                self.shadow.put(rel, h, card.get('id', ''), list_name)
                return False
            # Genuinely new task file created by an agent → adopt.
            # But first, check if a card with the same title already exists
            # anywhere on the board — if so, this is a stale duplicate file,
            # not a genuine new task. Delete it and update shadow.
            if card['title']:
                t = card['title'].lower()
                for lst in board.get('lists', []):
                    for c in lst.get('cards', []):
                        if c.get('title', '').lower() == t:
                            # Stale duplicate — card exists with different ID.
                            # Re-render the existing card's file and delete this one.
                            existing_fname = re.sub(r'[^A-Za-z0-9_\-]', '_', c.get('id', '')) + '.md'
                            if existing_fname != rel:
                                # Delete the stale file
                                try:
                                    os.remove(os.path.join(TASKS_DIR, rel))
                                except OSError:
                                    pass
                                self.shadow.drop(rel)
                                print(f"🗑️  Deleted stale duplicate: {rel} (card '{card['title']}' already exists as {c.get('id')})")
                                return False
            target_list = _column_to_list(column, board)
            if not target_list:
                target_list = board['lists'][0]['name'] if board['lists'] else 'Backlog'
            for lst in board['lists']:
                if lst['name'] == target_list:
                    lst['cards'].append(card)
                    found = card
                    found_list = lst
                    break
            append_event('reconcile', 'task_adopted', card_id=card['id'],
                        card_title=card['title'], list_name=target_list,
                        details={'source': rel})
            print(f"📥 Adopted new task file: {rel} → {target_list}")
        else:
            # Existing card → classify the change
            old_column = _list_to_column(found_list['name'], board)
            new_column = column
            
            if new_column != old_column:
                # Transition: validate
                ok, reason = validate_transition('agent', old_column, new_column)
                if not ok:
                    # Auto-revert: re-render the old state
                    print(f"🔄 Auto-revert: {rel} {old_column}→{new_column}: {reason}")
                    reverted = render_task_md(found, found_list['name'])
                    _atomic_write(os.path.join(TASKS_DIR, rel), reverted)
                    h = _sha256(reverted)
                    self.shadow.put(rel, h, found.get('id'), found_list['name'])
                    append_event('reconcile', 'transition_reverted', card_id=found.get('id'),
                                card_title=found.get('title'), list_name=found_list['name'],
                                details={'from': old_column, 'to': new_column, 'reason': reason})
                    return False
                # Legal transition: move card to the new list
                target_list_name = _column_to_list(new_column, board)
                if target_list_name and target_list_name != found_list['name']:
                    found_list['cards'] = [c for c in found_list['cards'] if c.get('id') != found.get('id')]
                    for lst in board['lists']:
                        if lst['name'] == target_list_name:
                            lst['cards'].append(found)
                            break
                    append_event('reconcile', 'task_moved', card_id=found.get('id'),
                                card_title=found.get('title'), list_name=target_list_name,
                                details={'from': found_list['name'], 'to': target_list_name})
                    print(f"📋 Moved: {found.get('title')} {found_list['name']}→{target_list_name}")
                    found_list = next((l for l in board['lists'] if l['name'] == target_list_name), found_list)
            
            # Update card fields from the file
            found['title'] = card['title']
            found['desc'] = card['desc']
            found['instruction'] = card.get('instruction', '')
            found['checklists'] = card['checklists']
            found['comments'] = card['comments']
            found['assignee'] = card.get('assignee', found.get('assignee', ''))
            found['notified'] = card.get('notified', found.get('notified', False))
            found['priority'] = card.get('priority', found.get('priority', ''))
            found['due'] = card.get('due', found.get('due', ''))
            # Preserve updated_at from the file to prevent re-render loops
            found['updated_at'] = card.get('updated_at', found.get('updated_at', ''))
        
        # Save board + re-render the task file in canonical form
        try:
            save_snapshot(board, source_file='reconcile', author='reconcile')
        except BoardLockedError:
            pass  # try next cycle
        except Exception:
            pass  # best-effort
        
        # Push to browser
        try:
            import urllib.request
            payload = json.dumps({
                'type': 'full_board', 'board': board,
                'message': f'Reconcile: agent edited {rel}'
            }).encode()
            req = urllib.request.Request(
                'http://localhost:8899/api/push', data=payload,
                headers={'Content-Type': 'application/json'}, method='POST'
            )
            urllib.request.urlopen(req, timeout=2)
        except Exception:
            pass  # browser push is best-effort
        
        # Update shadow + canonical re-render
        canonical = render_task_md(found, found_list['name'])
        ch = _sha256(canonical)
        if canonical != content:
            _atomic_write(os.path.join(TASKS_DIR, rel), canonical)
        self.shadow.put(rel, ch, found.get('id'), found_list['name'])
        return True


# ===== Render all task files from board =====

def render_all_tasks(board):
    """Write all cards as task files. Called after a board sync/snapshot.
    
    Uses the card's existing ID as the filename (sanitized). Does NOT
    rename card IDs — that was causing duplicates when the reconcile loop
    couldn't match the new ID back to the board card.
    
    Cards with duplicate IDs OR duplicate titles are skipped after the
    first occurrence to prevent the reconcile loop from adopting them as
    new cards. This is the root cause of card duplication: when two cards
    have the same title, the title-match fallback in _ingest() matches the
    wrong card, and the orphaned file gets adopted as a new card on the
    next cycle.
    """
    if not os.path.isdir(TASKS_DIR):
        os.makedirs(TASKS_DIR, exist_ok=True)
    shadow = TaskShadow()
    seen = set()
    rendered_ids = set()  # track which card IDs we've already rendered
    rendered_titles = set()  # track which titles we've already rendered
    for lst in board.get('lists', []):
        for card in lst.get('cards', []):
            cid = card.get('id', '')
            if not cid:
                continue  # skip cards without IDs
            if cid in rendered_ids:
                continue  # skip duplicate ID — already rendered another card with this ID
            title_key = card.get('title', '').lower().strip()
            if title_key and title_key in rendered_titles:
                # Skip duplicate title — would cause reconcile to match wrong card
                continue
            rendered_ids.add(cid)
            if title_key:
                rendered_titles.add(title_key)
            # Sanitize the ID for use as a filename
            safe_id = re.sub(r'[^A-Za-z0-9_\-]', '_', cid)
            fname = f'{safe_id}.md'
            fpath = os.path.join(TASKS_DIR, fname)
            content = render_task_md(card, lst['name'])
            _atomic_write(fpath, content)
            h = _sha256(content)
            shadow.put(fname, h, cid, lst['name'])
            seen.add(fname)
    # Remove stale task files not on the board
    for fname in list(shadow.entries.keys()):
        if fname not in seen and fname != 'AGENTS.md':
            fpath = os.path.join(TASKS_DIR, fname)
            if os.path.exists(fpath):
                os.remove(fpath)
            shadow.drop(fname)
    shadow._persist()


# ===== Start reconcile thread =====

_reconciler = None
_reconcile_thread = None

def start_reconciler():
    """Start the background reconcile thread. Idempotent."""
    global _reconciler, _reconcile_thread
    if _reconcile_thread and _reconcile_thread.is_alive():
        return
    _reconciler = Reconciler()
    _reconcile_thread = threading.Thread(target=_reconciler.run_forever, daemon=True)
    _reconcile_thread.start()
    print("🔄 Reconcile loop started (scanning tasks/ every 1s)")


def stop_reconciler():
    """Stop the reconcile thread."""
    global _reconciler
    if _reconciler:
        _reconciler.stop()