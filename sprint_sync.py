#!/usr/bin/env python3
"""Sprint layer for MyTrello: weekly sprint plans (markdown files) synced
into the kanban board as proposed cards.

Sprint metadata lives in sprints/<week>.json:
    week, range, title, goal, tier, tier_label, status, source, tasks[]
Each task: id, title, pts, lane, owner, deps, desc, card_id

Card fields added on the board (normalize_board passes unknown fields through):
    sprint      : week key, e.g. "2026-W49"
    status      : "proposed" | "approved"
    points      : number or None
    sprint_tier : 1 (Tier-1 sprint) | 2 (other sprint)
    owner     : "user" | "assistant"   (who does the task)
    goal      : what "done" looks like (one paragraph)
    method    : how to do it (one paragraph)

Workflow:
    push   <sprint.md>   parse the plan, create proposed cards in "Proposed"
    adopt  <week>        user approved: cards move to "Tier 1 Sprint" / "Other Sprint"
    list / show / close

CLI:
    python3 sprint_sync.py push  <sprint.md> [--week 2026-W49] [--tier 1]
    python3 sprint_sync.py list
    python3 sprint_sync.py show  2026-W49
    python3 sprint_sync.py adopt 2026-W49
    python3 sprint_sync.py close 2026-W49
"""
import argparse
import json
import os
import re
import sys
from datetime import date, datetime, timedelta

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SCRIPT_DIR)

SPRINTS_DIR = os.path.join(SCRIPT_DIR, 'sprints')
# Where weekly plan markdown files live. Not hardcoded: set MYTRELLO_SPRINTS_DIR
# in the environment, or put a path in the (git-ignored) config/sprints_dir.txt.
_PLAN_DIRS = [
    os.environ.get('MYTRELLO_SPRINTS_DIR', ''),
    os.path.join(SCRIPT_DIR, 'config', 'sprints_dir.txt'),
]
PROPOSED_LIST = 'Proposed'
LANE_KEYWORDS = ('承诺', '技术债', '顺延')

# Task ownership. Rule (user-approved 2026-12-03): tool maintenance and tech debt
# go to the assistant, everything else to the user, unless the plan says otherwise.
# ASSISTANT_TASK_IDS lists explicit per-week exceptions: tasks done by the
# assistant although their lane is not tech debt.
ASSISTANT_TASK_IDS = {
    '2026-W49': ('S9', 'S11'),   # proofreading / writing with an owner-review step
}
# Needs the human present (credentials, secrets): always the user's task.
USER_OWNED_KEYWORDS = ('凭据', '密钥', '轮换', '在场')


def default_owner(task: dict, week: str) -> str:
    """Decide who does a task: 'assistant' or 'user'."""
    text = f"{task.get('title', '')} {task.get('owner', '')} {task.get('desc', '')}"
    if any(k in text for k in USER_OWNED_KEYWORDS):
        return 'user'
    if task.get('id') in ASSISTANT_TASK_IDS.get(week, ()):
        return 'assistant'
    if '技术债' in (task.get('lane') or ''):
        return 'assistant'
    return 'user'



# ---------- ISO week helpers ----------
def week_key(d: date) -> str:
    iy, iw, _ = d.isocalendar()
    return f'{iy}-W{iw:02d}'


def week_range(key: str):
    m = re.fullmatch(r'(\d{4})-W(\d{2})', key)
    if not m:
        raise ValueError(f'bad week key {key!r}')
    mon = date.fromisocalendar(int(m.group(1)), int(m.group(2)), 1)
    return mon.isoformat(), (mon + timedelta(days=6)).isoformat()


# ---------- persistence ----------
def load_sprints() -> dict:
    out = {}
    if os.path.isdir(SPRINTS_DIR):
        for fn in sorted(os.listdir(SPRINTS_DIR)):
            if fn.endswith('.json'):
                try:
                    with open(os.path.join(SPRINTS_DIR, fn), encoding='utf-8') as f:
                        s = json.load(f)
                    out[s['week']] = s
                except (json.JSONDecodeError, KeyError):
                    pass
    return out


def save_sprint(sprint: dict):
    os.makedirs(SPRINTS_DIR, exist_ok=True)
    path = os.path.join(SPRINTS_DIR, sprint['week'] + '.json')
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(sprint, f, indent=2, ensure_ascii=False)
    os.replace(tmp, path)


def load_sprint(week: str):
    return load_sprints().get(week)


# ---------- markdown parser ----------
_CELL = re.compile(r'\|([^|]*)')
_TASK_ID = re.compile(r'^(S\d+|T\d+|S-\d+)')


def _cells(line: str):
    return [c.strip() for c in _CELL.findall(line)]


def _clean(s: str) -> str:
    s = re.sub(r'\*\*(.+?)\*\*', r'\1', s)
    s = re.sub(r'`([^`]*)`', r'\1', s)
    s = re.sub(r'\[([^\]]*)\]\([^)]*\)', r'\1', s)
    return s.strip()


def plans_dir() -> str:
    """Return the configured weekly-plan directory, or '' if none is configured.

    Resolution order: $MYTRELLO_SPRINTS_DIR, then the first line of
    config/sprints_dir.txt (one path, created by the user, never committed).
    """
    for cand in _PLAN_DIRS:
        if os.path.isdir(cand):
            return cand
        if cand and os.path.isfile(cand):
            with open(cand, encoding='utf-8') as f:
                lines = [ln.strip() for ln in f.read().splitlines() if ln.strip()]
            if lines and os.path.isdir(lines[0]):
                return lines[0]
    return ''


def _task_details(lines, task_id):
    """Find "Goal:" / "Method:" lines that follow a backlog row.

    Weekly plans may attach details to a task as lines like
        - S9 Goal: ... / - S9 Method: ...
    or as "**S9 — Goal**: ..." / "**S9 — Method**: ...". Returns (goal, method).
    Both are '' when the plan does not provide them.
    """
    goal = method = ''
    pat = re.compile(r'^\s*(?:[-*]\s*)?(?:\*\*)?' + re.escape(task_id)
                     + r'(?:\s*[—\-–:]\s*|\s+)(Goal|Method|目标|做法)\**\s*[:：]\s*(.+)$', re.I)
    for ln in lines:
        m = pat.match(ln)
        if not m:
            continue
        kind, text = m.group(1).lower(), m.group(2).strip()
        if kind in ('goal', '目标'):
            goal = goal or text
        elif kind in ('method', '做法'):
            method = method or text
    return goal, method


def parse_sprint_md(path: str) -> dict:
    """Parse a Sprint 2 style markdown.

    Backlog table shape: | Lane | Story | 原始估 | 分档后 | Owner | Deps |
    """
    with open(path, encoding='utf-8') as f:
        lines = f.read().splitlines()
    out = {'title': '', 'goal': '', 'tasks': []}

    for ln in lines:
        if ln.startswith('# ') and not out['title']:
            out['title'] = _clean(ln[2:])

    goal_lines, grab = [], False
    for ln in lines:
        if ln.startswith('## Sprint Goal'):
            grab = True
            continue
        elif grab and ln.startswith('#'):
            break
        if grab and ln.strip():
            goal_lines.append(_clean(ln))
    out['goal'] = ' '.join(goal_lines)

    for ln in lines:
        if not ln.startswith('|'):
            continue
        cells = _cells(ln)
        if len(cells) < 4:
            continue
        # Only real backlog rows: the Lane column names a lane. Other tables
        # (week schedule, retrospective) also start cells with S-ids.
        if not any(k in _clean(cells[0]) for k in LANE_KEYWORDS):
            continue
        m = _TASK_ID.match(_clean(cells[1]))
        if not m:
            continue
        task_id = m.group(1)
        title = _clean(cells[1])
        lane = _clean(cells[0])
        pts = None
        pm = re.search(r'(\d+(?:\.\d+)?)', cells[3])
        if pm:
            pts = float(pm.group(1)) if '.' in pm.group(1) else int(pm.group(1))
        owner = _clean(cells[4]) if len(cells) > 4 else ''
        deps = _clean(cells[5]) if len(cells) > 5 else ''
        goal, method = _task_details(lines, task_id)
        out['tasks'].append({
            'id': task_id, 'title': title or task_id, 'pts': pts, 'lane': lane,
            'owner': owner, 'deps': deps, 'desc': '', 'card_id': None,
            'goal': goal, 'method': method,
        })
    return out


# ---------- board access (reuses the MCP server's locked save) ----------
def _board():
    import mcp_server as M
    return M._load_board()


def _find_list(board, name):
    for l in board['lists']:
        if l['name'].strip().lower() == name.strip().lower():
            return l
    return None


def _ensure_list(board, name):
    lst = _find_list(board, name)
    if not lst:
        board['lists'].append({'name': name, 'cards': []})
        lst = board['lists'][-1]
    return lst


def _load_details(week):
    """Per-task goal/method overrides for one sprint week ({} if none)."""
    path = os.path.join(SPRINTS_DIR, week + '.details.json')
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, encoding='utf-8') as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError):
        return {}


def _find_task_card(board, week, task_id):
    """Find the card of one sprint task. Matches on the stored task id first,
    then falls back to a title that starts with the id ("S9 ..."), so cards
    created before the task_id field existed are still recognised."""
    for _, c in _all_cards(board):
        if c.get('sprint') == week and c.get('task_id') == task_id:
            return c
    for _, c in _all_cards(board):
        if c.get('sprint') == week and c['title'].strip().upper().startswith(task_id.upper() + ' '):
            return c
    return None


def _refresh_existing(card, week, detail, owner):
    """Fill task id / goal / method / owner on an existing card. Never
    overwrites text that is already there, so UI edits are kept."""
    changed = False
    for k, v in (('task_id', detail.get('id')), ('goal', detail.get('goal')),
                 ('method', detail.get('method')), ('task_owner', owner)):
        if v and not card.get(k):
            card[k] = v
            changed = True
    if card.get('sprint') != week:
        card['sprint'] = week
        changed = True
    if not card.get('status'):
        card['status'] = 'proposed'
        changed = True
    return changed


def _save(board, message):
    import mcp_server as M
    M.recount(board)
    M.save_board(board)
    try:
        M.push_to_browser(board, message)
    except Exception:
        pass


def _all_cards(board):
    for l in board['lists']:
        for c in l['cards']:
            yield l, c


# ---------- commands ----------
def cmd_push(path, week=None, tier=1):
    if not os.path.isfile(path):
        print(f'❌ not found: {path}')
        return 1
    parsed = parse_sprint_md(path)
    week = week or week_key(date.today())
    rng = week_range(week)
    existing = load_sprint(week) or {}
    sprint = {
        'week': week,
        'range': list(rng),
        'title': parsed['title'] or os.path.basename(path),
        'goal': parsed['goal'],
        'tier': tier,
        'tier_label': (re.match(r'Sprint\s*\d+', parsed['title']) or re.match(r'.*', parsed['title'])).group(0),
        'status': existing.get('status', 'draft'),
        'source': path,
        'tasks': parsed['tasks'],
    }
    board = _board()
    if not board:
        print('❌ no board data')
        return 1
    proposed = _ensure_list(board, PROPOSED_LIST)
    # Goal / method: sprints/<week>.details.json holds {"S9": {"goal": .., "method": ..}}
    # for tasks whose plan row carries no details. Local file, never committed.
    details = _load_details(week)

    created, skipped = [], []
    for t in parsed['tasks']:
        full = t['title'].strip()  # title already starts with its id (e.g. "S9 ...")
        existing_card = _find_task_card(board, week, t['id'])
        if existing_card:
            skipped.append(full)
            _refresh_existing(existing_card, week, {'id': t['id'], **details.get(t['id'], {})},
                          default_owner(t, week))
            t['card_id'] = existing_card['id']
            continue
        card = {
            'id': 'card_sp_' + datetime.now().strftime('%H%M%S') + '_' + t['id'].lower(),
            'task_id': t['id'],
            'title': full,
            'desc': '\n'.join(p for p in (
                f"lane: {t['lane']}" if t['lane'] else '',
                f"owner: {t['owner']}" if t['owner'] else '',
                f"deps: {t['deps']}" if t['deps'] else '',
            ) if p),
            'labels': [], 'due': '', 'priority': '', 'checklists': [], 'comments': [],
            'attachments': 0, 'cover_url': None, 'url': None, 'author': 'weekly-plan',
            'sprint': week, 'status': 'proposed', 'points': t['pts'],
            'sprint_tier': 1 if tier == 1 else 2,
            'task_owner': default_owner(t, week),
            'goal': t.get('goal') or details.get(t['id'], {}).get('goal', ''),
            'method': t.get('method') or details.get(t['id'], {}).get('method', ''),
        }
        proposed['cards'].append(card)
        t['card_id'] = card['id']
        created.append(full)
    if not created and existing:
        sprint['tasks'] = existing.get('tasks', sprint['tasks'])
    save_sprint(sprint)
    _save(board, f'Weekly plan {week} pushed: {len(created)} proposed cards')
    print(f"✅ {week}: {len(created)} proposed cards in '{PROPOSED_LIST}'"
          + (f" ({len(skipped)} already existed)" if skipped else ''))
    return 0


def cmd_list():
    sprints = load_sprints()
    if not sprints:
        print('(no sprints)')
    for w, s in sorted(sprints.items()):
        print(f"{w}  tier{s.get('tier', 1)}  {s.get('status', '?'):8s}  "
              f"{len(s.get('tasks', []))} tasks  {s.get('title', '')}")
    return 0


def cmd_show(week):
    s = load_sprint(week)
    if not s:
        print(f'❌ no sprint {week}')
        return 1
    print(json.dumps(s, indent=2, ensure_ascii=False))
    return 0


def cmd_adopt(week, tier=None):
    s = load_sprint(week)
    if not s:
        print(f'❌ no sprint {week}')
        return 1
    board = _board()
    if not board:
        print('❌ no board data')
        return 1
    proposed = _find_list(board, PROPOSED_LIST)
    moved = 0
    if proposed:
        for c in list(proposed['cards']):
            if c.get('sprint') != week:
                continue
            dest = _ensure_list(board, 'Tier 1 Sprint' if c.get('sprint_tier', 1) == 1 else 'Other Sprint')
            proposed['cards'].remove(c)
            dest['cards'].append(c)
            c['status'] = 'approved'
            moved += 1
    if tier is not None:
        s['tier'] = tier
    s['status'] = 'active'
    save_sprint(s)
    _save(board, f'Sprint {week} approved: {moved} cards moved to sprint columns')
    print(f'✅ {week} active, {moved} cards moved')
    return 0


def cmd_close(week):
    s = load_sprint(week)
    if not s:
        print(f'❌ no sprint {week}')
        return 1
    s['status'] = 'closed'
    save_sprint(s)
    print(f'✅ {week} closed')
    return 0


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest='cmd', required=True)
    p = sub.add_parser('push')
    p.add_argument('path')
    p.add_argument('--week')
    p.add_argument('--tier', type=int, default=1)
    sub.add_parser('list')
    p = sub.add_parser('show')
    p.add_argument('week')
    p = sub.add_parser('adopt')
    p.add_argument('week')
    p.add_argument('--tier', type=int)
    p = sub.add_parser('close')
    p.add_argument('week')
    a = ap.parse_args()
    if a.cmd == 'push':
        return cmd_push(a.path, a.week, a.tier)
    if a.cmd == 'list':
        return cmd_list()
    if a.cmd == 'show':
        return cmd_show(a.week)
    if a.cmd == 'adopt':
        return cmd_adopt(a.week, a.tier)
    return cmd_close(a.week)


if __name__ == '__main__':
    sys.exit(main())
