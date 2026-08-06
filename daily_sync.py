#!/usr/bin/env python3
"""
MyTrello Daily Progress Sync
- Reads Hindsight memories (localhost:9077) for today's facts
- Reads OpenClaw daily memory logs as fallback
- Reads current board state
- Matches completed tasks → moves cards to "Done"
- Matches new tasks → adds cards to "Next-up"
- Saves snapshot + generates progress report
"""
import json, os, sys, re, urllib.request, random, string
from datetime import datetime, timedelta

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SCRIPT_DIR)
from tracker import (save_snapshot, load_snapshots, diff_snapshots, diff_to_text,
                     board_to_text, get_latest_snapshot, append_event, normalize_board,
                     find_list_by_role)
from tracker import _acquire_board_lock, BoardLockedError
import fcntl as _fcntl

MEMORY_DIR = os.path.expanduser("~/.openclaw/workspace/memory")
SNAPSHOT_DIR = os.path.join(SCRIPT_DIR, 'snapshots')
HINDSIGHT_URL = 'http://localhost:9077'
HINDSIGHT_BANK = 'hermes-sr'
AGENT_ID = os.environ.get('MYTRELLO_AGENT_ID', 'daily_sync')

# ===== Hindsight API =====
def hindsight_recall(query, limit=20):
    """Recall memories from Hindsight API."""
    payload = json.dumps({'query': query, 'limit': limit}).encode()
    try:
        req = urllib.request.Request(
            f'{HINDSIGHT_URL}/v1/default/banks/{HINDSIGHT_BANK}/memories/recall',
            data=payload,
            headers={'Content-Type': 'application/json'},
            method='POST'
        )
        with urllib.request.urlopen(req, timeout=5) as r:
            data = json.loads(r.read().decode())
            return data.get('results', [])
    except Exception as e:
        print(f"   ⚠️  Hindsight API error: {e}")
        return []

def hindsight_recent_today():
    """Recall memories mentioned today."""
    today = datetime.now().strftime('%Y-%m-%d')
    # Use a broad query to get recent memories
    results = hindsight_recall("tasks completed done today progress", limit=30)
    # Filter to today's mentioned_at
    today_results = []
    for r in results:
        mentioned = r.get('mentioned_at', '')
        if mentioned.startswith(today):
            today_results.append(r)
    
    # If nothing today, get the most recent ones anyway
    if not today_results and results:
        today_results = results[:5]
    
    return today_results

# ===== OpenClaw Memory Logs =====
def get_today_log():
    today = datetime.now().strftime('%Y-%m-%d')
    log_path = os.path.join(MEMORY_DIR, f"{today}.md")
    if os.path.exists(log_path):
        with open(log_path, 'r', encoding='utf-8') as f:
            return f.read()
    return ""

def get_recent_logs(days=1):
    """Read memory logs for the last `days` days (today, yesterday, ...)."""
    logs = []
    today = datetime.now()
    for i in range(days):
        d = (today - timedelta(days=i)).strftime('%Y-%m-%d')
        log_path = os.path.join(MEMORY_DIR, f"{d}.md")
        if os.path.exists(log_path):
            with open(log_path, 'r', encoding='utf-8') as f:
                logs.append(f"--- {d} ---\n" + f.read())
    return '\n'.join(logs)

# ===== Board Access (reuse tracker for single source of truth) =====
def get_board():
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

def _atomic_write(path, data_str):
    tmp_path = path + '.tmp'
    with open(tmp_path, 'w', encoding='utf-8') as f:
        f.write(data_str)
    os.replace(tmp_path, path)

def save_board(board):
    latest_path = os.path.join(SNAPSHOT_DIR, 'latest.json')
    snapshot = {
        'timestamp': datetime.now().strftime('%Y-%m-%d_%H%M%S'),
        'datetime': datetime.now().isoformat(),
        'source_file': 'daily_cron',
        'board': board
    }
    for attempt in range(2):
        try:
            lock_fd = _acquire_board_lock()
            break
        except BoardLockedError:
            if attempt == 1: return
            import time as _t; _t.sleep(0.1)
    try:
        _atomic_write(latest_path, json.dumps(snapshot, indent=2, ensure_ascii=False))
    finally:
        _fcntl.flock(lock_fd, _fcntl.LOCK_UN)
        os.close(lock_fd)

def _new_id(prefix):
    """Generate a unique card id with timestamp + random suffix."""
    suffix = ''.join(random.choices(string.ascii_lowercase + string.digits, k=6))
    return f'{prefix}_{int(datetime.now().timestamp())}_{suffix}'

def _sanitize_for_html(s):
    if not s:
        return ''
    return (str(s).replace('&', '&amp;').replace('<', '&lt;')
            .replace('>', '&gt;').replace('"', '&quot;').replace("'", '&#39;'))

def push_to_browser(board, message=''):
    payload = json.dumps({'type': 'full_board', 'board': board, 'message': _sanitize_for_html(message)}).encode()
    try:
        req = urllib.request.Request(
            'http://localhost:8899/api/push', data=payload,
            headers={'Content-Type': 'application/json'}, method='POST'
        )
        with urllib.request.urlopen(req, timeout=3) as r:
            return json.loads(r.read().decode())
    except Exception as e:
        return {'status': 'error', 'message': str(e)}

def find_card_by_keyword(board, keyword):
    kw = keyword.lower()
    for lst in board['lists']:
        for card in lst['cards']:
            if kw in card['title'].lower():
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

# ===== Task Extraction =====
def extract_from_hindsight(memories):
    """Extract completed and new tasks from Hindsight memory results."""
    completed = []
    new_tasks = []
    
    # Generic words to exclude as task subjects
    exclude = {'user', 'the user', 'this', 'that', 'it', 'the script', 'hermes agent',
               'hermes', 'background process', 'session', 'the task', 'user476585',
               'normalization', 'gene', 'results', 'analysis'}
    
    for mem in memories:
        text = mem.get('text', '')
        mem_type = mem.get('type', '')
        
        if mem_type in ('observation', 'experience'):
            # Pattern 1: "<Capitalized noun phrase> completed/finished/done/verified/fixed"
            # Require: starts with capital, 4-60 chars, no semicolons/commas
            for m in re.finditer(
                r'([A-Z][A-Za-z0-9_\- ]{3,60}?)\s+(?:completed|finished|done|verified|fixed|resolved)\b',
                text
            ):
                subject = m.group(1).strip().rstrip('.,;:')
                # Clean: no fragments, no clauses
                if ';' in subject or ',' in subject:
                    continue
                if subject.lower().strip() in exclude:
                    continue
                # Must look like a task name (not a sentence fragment)
                if len(subject.split()) <= 8 and len(subject) >= 4:
                    completed.append(subject)
            
            # Pattern 2: "<Noun> was/were <completed/applied/fixed>"
            for m in re.finditer(
                r'([A-Z][A-Za-z0-9_\- ]{3,60}?)\s+(?:was|were)\s+(?:completed|applied|fixed|generated|saved|renamed|restarted|verified)\b',
                text
            ):
                subject = m.group(1).strip().rstrip('.,;:')
                if ';' in subject or ',' in subject:
                    continue
                if subject.lower().strip() in exclude:
                    continue
                if len(subject.split()) <= 8 and len(subject) >= 4:
                    completed.append(subject)
        
        # New tasks: only very explicit patterns
        for m in re.finditer(
            r'(?:pending task:|TODO:|next task:|need to:)\s*([A-Z][^;.,]{3,80})',
            text
        ):
            task = m.group(1).strip()
            new_tasks.append(task)
    
    return list(set(completed)), list(set(new_tasks))

def extract_from_logs(log_text):
    """Extract completed and new tasks from OpenClaw memory logs."""
    completed = []
    new_tasks = []
    
    # ✅ or ✓ markers
    for m in re.finditer(r'[✅✓]\s*(.+?)(?:\n|$)', log_text):
        completed.append(m.group(1).strip().rstrip('-'))
    
    # [x] checkboxes
    for m in re.finditer(r'-\s*\[x\]\s*(.+?)(?:\n|$)', log_text, re.IGNORECASE):
        completed.append(m.group(1).strip())
    
    # "X completed/done/passed/finished"
    for m in re.finditer(r'(.+?)\s+(?:completed|done|passed|finished|succeeded)\b', log_text, re.IGNORECASE):
        task = m.group(1).strip().rstrip('.,;:')
        if len(task) > 3 and not task.lower().startswith(('the ', 'a ', 'an ', 'this ', 'that ')):
            completed.append(task)
    
    # "Completed: X" or "Done: X"
    for m in re.finditer(r'(?:completed|done|finished):\s*(.+?)(?:\n|$)', log_text, re.IGNORECASE):
        completed.append(m.group(1).strip())
    
    # New tasks
    for m in re.finditer(r'(?:add(?:ed)?\s+(?:a\s+)?(?:task|todo|card)(?:\s+(?:to|for))?:|new\s+task:|TODO:|need\s+to)\s*(.+?)(?:\n|$)', log_text, re.IGNORECASE):
        new_tasks.append(m.group(1).strip())
    
    return list(set(completed)), list(set(new_tasks))

# ===== Report =====
def generate_daily_report(board, moved_cards, added_cards, hindsight_count, log_found):
    lines = []
    lines.append(f"📊 Daily Progress Report — {datetime.now().strftime('%Y-%m-%d %H:%M')}")
    lines.append("=" * 50)
    lines.append(f"   Sources: Hindsight ({hindsight_count} memories) | Daily log ({'found' if log_found else 'not found'})")
    
    if moved_cards:
        lines.append("\n✅ Cards moved to Done:")
        for item in moved_cards:
            lines.append(f"   {item['from']} → Done: {item['title']}")
    
    if added_cards:
        lines.append("\n➕ New cards added:")
        for item in added_cards:
            lines.append(f"   {item['list']}: {item['title']}")
    
    if not moved_cards and not added_cards:
        lines.append("\nℹ️  No automatic board changes detected.")
    
    lines.append("\n📋 Current Board Summary:")
    lines.append(f"   {board['total_lists']} lists | {board['total_cards']} cards")
    for lst in board['lists']:
        count = len(lst['cards'])
        if count > 0:
            lines.append(f"   {lst['name']}: {count}")
    
    return '\n'.join(lines)

# ===== Main =====
def main():
    print(f"🔄 MyTrello Daily Sync — {datetime.now().strftime('%Y-%m-%d %H:%M')}")
    
    # 1. Get board
    board = get_board()
    if not board:
        print("❌ No board data available. Skipping.")
        return
    
    print(f"   Board: {board['board_name']} ({board['total_lists']} lists, {board['total_cards']} cards)")
    
    # 2. Read from Hindsight API
    print("   Querying Hindsight API...")
    memories = hindsight_recent_today()
    print(f"   Hindsight: {len(memories)} memory entries retrieved")
    
    hindsight_completed, hindsight_new = extract_from_hindsight(memories)
    print(f"   Hindsight: {len(hindsight_completed)} completed, {len(hindsight_new)} new task(s)")
    
    # 3. Read from OpenClaw daily logs (fallback/supplement)
    log_text = get_recent_logs(1)
    log_found = bool(log_text)
    if log_found:
        log_completed, log_new = extract_from_logs(log_text)
        print(f"   Daily log: {len(log_completed)} completed, {len(log_new)} new task(s)")
    else:
        log_completed, log_new = [], []
        print("   Daily log: not found for today")
    
    # 4. Merge sources
    all_completed = list(set(hindsight_completed + log_completed))
    all_new = list(set(hindsight_new + log_new))
    
    print(f"   Combined: {len(all_completed)} completed, {len(all_new)} new task(s)")
    
    # 5. Match completed tasks → move to Done
    moved_cards = []
    done_list = find_list_by_role(board, "done") or find_list(board, "Done")
    if not done_list:
        print("   ⚠️  No 'Done' list found on board.")
    else:
        done_name = done_list['name']
        for keyword in all_completed:
            found = find_card_by_keyword(board, keyword)
            if found:
                lst, card = found
                if lst['name'] != done_name:
                    cid = card.get('id')
                    ctitle = card['title']
                    lst['cards'] = [c for c in lst['cards']
                                    if not (c.get('id') == cid or (cid is None and c['title'] == ctitle))]
                    done_list['cards'].append(card)
                    moved_cards.append({'title': card['title'], 'from': lst['name']})
                    append_event(AGENT_ID, 'move_card', card_id=cid, card_title=card['title'],
                                 list_name=done_name,
                                 details={'from': lst['name'], 'to': done_name})
                    print(f"   ✅ Moved: {card['title']} ({lst['name']} → Done)")
    
    # 6. Add new tasks → Next-up
    added_cards = []
    nextup_list = find_list(board, "Next-up")
    if nextup_list:
        for keyword in all_new:
            if not find_card_by_keyword(board, keyword):
                card = {
                    'id': _new_id('card_daily'),
                    'title': keyword[:100],
                    'labels': [],
                    'attachments': 0, 'cover_url': None, 'url': None,
                    'author': AGENT_ID
                }
                nextup_list['cards'].append(card)
                added_cards.append({'title': card['title'], 'list': 'Next-up'})
                append_event(AGENT_ID, 'add_card', card_id=card['id'], card_title=card['title'],
                             list_name='Next-up')
                print(f"   ➕ Added: {card['title']} (→ Next-up)")
    
    # 7. Save and push if changes
    if moved_cards or added_cards:
        board['total_cards'] = sum(len(l['cards']) for l in board['lists'])
        save_board(board)
        msg = f"Daily sync: {len(moved_cards)} moved to Done, {len(added_cards)} added to Next-up"
        result = push_to_browser(board, msg)
        print(f"   📡 Pushed to browser: {result.get('status', 'unknown')}")
    
    # 8. Save snapshot
    filepath, snap = save_snapshot(board, source_file='daily_cron')
    print(f"   📸 Snapshot saved: {snap['timestamp']}")
    
    # 9. Generate report
    report = generate_daily_report(board, moved_cards, added_cards, len(memories), log_found)
    print()
    print(report)
    
    # Save report
    report_path = os.path.join(SNAPSHOT_DIR, f"daily_{datetime.now().strftime('%Y-%m-%d')}.txt")
    with open(report_path, 'w', encoding='utf-8') as f:
        f.write(report)
    
    return report

if __name__ == "__main__":
    main()