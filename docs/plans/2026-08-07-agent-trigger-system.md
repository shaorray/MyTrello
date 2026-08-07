# Agent Trigger System — Board → Agent Push Notification

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Let the MyTrello board push notifications to AI agents when a human assigns a card or @mentions an agent in a comment — so agents get triggered automatically instead of needing to poll `get_assignment()`.

**Architecture:** A lightweight trigger queue stored as a JSON file (`triggers.json`) alongside the existing `latest.json` board state. The browser writes triggers when a human clicks "Notify Agent" or @mentions an agent in a comment. A new MCP tool `poll_triggers()` lets agents check for pending work. An optional webhook endpoint on the sync server allows external automation to push triggers too. No external dependencies (no Valkey, no Docker) — stays true to MyTrello's local-first, file-based design.

**Tech Stack:** Python (stdlib http.server, json), vanilla JavaScript (browser), MCP (FastMCP)

---

## File Structure

- **Create:** `triggers.py` — trigger queue read/write/ack logic (standalone module, imported by mcp_server and sync_server)
- **Modify:** `sync_server.py` — add `POST /api/trigger` endpoint and `GET /api/triggers` endpoint
- **Modify:** `mcp_server.py` — add `poll_triggers()` and `ack_trigger()` MCP tools
- **Modify:** `index.html` — update `notifyAgent()` to write a trigger; add @mention detection in comments
- **Modify:** `tracker.py` — add `notified` field to card schema (already exists, ensure consistency)
- **Test:** `tests/test_triggers.py` — unit tests for trigger queue

---

## Background: Current Flow (Polling)

```
Human: assigns card → clicks "📢 Notify Agent" → card.notified = true
Agent: calls get_assignment() → finds card with assignee=me, notified=true → returns card content → clears notified flag
```

**Problem:** Agent must poll. No push. Human has no way to know if the agent picked it up.

## New Flow (Push + Polling)

```
Human: assigns card → clicks "📢 Notify Agent"
  → card.notified = true (existing)
  → trigger written to triggers.json (NEW)

Agent (Hermes cron or manual): calls poll_triggers()
  → reads triggers.json, returns pending trigger for this agent
  → agent works the card
  → agent calls ack_trigger(trigger_id) when done

Optional: external automation → POST /api/trigger → triggers.json
```

---

## Task 1: Trigger Queue Module (`triggers.py`)

**Files:**
- Create: `triggers.py`
- Test: `tests/test_triggers.py`

- [ ] **Step 1: Write the failing test**

```python
# tests/test_triggers.py
import json, os, sys, tempfile, shutil

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

# Point TRIGGER_DIR at a temp dir before importing
import triggers as _t
_t.TRIGGER_DIR = tempfile.mkdtemp()
_t.TRIGGER_PATH = os.path.join(_t.TRIGGER_DIR, 'triggers.json')

def teardown_module():
    shutil.rmtree(_t.TRIGGER_DIR)

def test_add_trigger():
    tid = _t.add_trigger(
        agent_id='hermes',
        trigger_type='task_assigned',
        card_id='card_123',
        card_title='Fix bug',
        list_name='In Progress',
        message='Please work on this card.',
    )
    assert tid is not None
    triggers = _t.load_triggers()
    assert len(triggers) == 1
    assert triggers[0]['id'] == tid
    assert triggers[0]['agent_id'] == 'hermes'
    assert triggers[0]['trigger_type'] == 'task_assigned'
    assert triggers[0]['status'] == 'pending'

def test_poll_triggers():
    _t.add_trigger(agent_id='hermes', trigger_type='task_assigned',
                   card_id='c1', card_title='Task 1', list_name='Sprint')
    _t.add_trigger(agent_id='codex', trigger_type='task_assigned',
                   card_id='c2', card_title='Task 2', list_name='Sprint')
    # hermes should only see its own
    hers = _t.poll_triggers('hermes')
    assert len(hers) == 1
    assert hers[0]['card_title'] == 'Task 1'

def test_ack_trigger():
    tid = _t.add_trigger(agent_id='hermes', trigger_type='task_assigned',
                         card_id='c1', card_title='Task 1', list_name='Sprint')
    _t.ack_trigger(tid)
    triggers = _t.load_triggers()
    assert triggers[0]['status'] == 'acknowledged'
    # Poll should not return acknowledged triggers
    hers = _t.poll_triggers('hermes')
    assert len(hers) == 0

def test_expired_trigger():
    import time
    tid = _t.add_trigger(agent_id='hermes', trigger_type='task_assigned',
                         card_id='c1', card_title='Old task', list_name='Sprint')
    # Manually age the trigger past expiry
    triggers = _t.load_triggers()
    triggers[0]['created_at'] = '2020-01-01T00:00:00'  # ancient
    _t._save_triggers(triggers)
    hers = _t.poll_triggers('hermes')
    assert len(hers) == 0  # expired, filtered out

def test_comment_mention_trigger():
    tid = _t.add_trigger(
        agent_id='hermes',
        trigger_type='comment_mention',
        card_id='card_456',
        card_title='Design review',
        list_name='Done',
        message='@hermes can you review this?',
    )
    triggers = _t.load_triggers()
    assert triggers[0]['trigger_type'] == 'comment_mention'
    assert triggers[0]['message'] == '@hermes can you review this?'
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd <repo>/MyTrello && python3 -m pytest tests/test_triggers.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'triggers'`

- [ ] **Step 3: Write minimal implementation**

```python
# triggers.py
"""
MyTrello Trigger Queue — file-based trigger system for pushing
notifications to AI agents.

Triggers are stored in triggers.json alongside the board state.
Each trigger has:
  id, agent_id, trigger_type, card_id, card_title, list_name,
  message, created_at, status (pending|acknowledged), acknowledged_at

Trigger types:
  task_assigned    — human assigned a card and clicked "Notify Agent"
  comment_mention  — human @mentioned an agent in a comment
  automation       — external automation pushed a trigger via API
"""

import json, os, uuid
from datetime import datetime, timedelta

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
TRIGGER_DIR = os.path.join(SCRIPT_DIR, 'snapshots')
TRIGGER_PATH = os.path.join(TRIGGER_DIR, 'triggers.json')

# Triggers older than this are filtered from poll results (not deleted,
# just not shown — human can still see them in the file).
TRIGGER_EXPIRY_HOURS = 72

# Max triggers to keep in the file (old acknowledged ones get pruned).
MAX_TRIGGERS = 200

os.makedirs(TRIGGER_DIR, exist_ok=True)


def _save_triggers(triggers):
    """Atomically write triggers to disk."""
    tmp = TRIGGER_PATH + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(triggers, f, indent=2, ensure_ascii=False)
    os.replace(tmp, TRIGGER_PATH)


def load_triggers():
    """Load all triggers from disk. Returns a list of trigger dicts."""
    try:
        with open(TRIGGER_PATH, 'r', encoding='utf-8') as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return []


def add_trigger(agent_id, trigger_type, card_id='', card_title='',
                list_name='', message='', actor='human'):
    """Add a new trigger to the queue. Returns the trigger id."""
    triggers = load_triggers()
    tid = f"trigger_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
    trigger = {
        'id': tid,
        'agent_id': agent_id,
        'trigger_type': trigger_type,
        'card_id': card_id,
        'card_title': card_title,
        'list_name': list_name,
        'message': message,
        'actor': actor,
        'created_at': datetime.now().isoformat(),
        'status': 'pending',
        'acknowledged_at': None,
    }
    triggers.append(trigger)
    # Prune: keep only last MAX_TRIGGERS, and drop old acknowledged ones
    triggers = _prune(triggers)
    _save_triggers(triggers)
    return tid


def poll_triggers(agent_id):
    """Return pending triggers for this agent, not expired."""
    triggers = load_triggers()
    cutoff = (datetime.now() - timedelta(hours=TRIGGER_EXPIRY_HOURS)).isoformat()
    return [
        t for t in triggers
        if t.get('agent_id') == agent_id
        and t.get('status') == 'pending'
        and t.get('created_at', '') >= cutoff
    ]


def ack_trigger(trigger_id):
    """Mark a trigger as acknowledged. Returns True if found."""
    triggers = load_triggers()
    for t in triggers:
        if t['id'] == trigger_id:
            t['status'] = 'acknowledged'
            t['acknowledged_at'] = datetime.now().isoformat()
            _save_triggers(triggers)
            return True
    return False


def get_pending_count(agent_id=None):
    """Count pending triggers, optionally filtered by agent."""
    triggers = load_triggers()
    pending = [t for t in triggers if t.get('status') == 'pending']
    if agent_id:
        pending = [t for t in pending if t.get('agent_id') == agent_id]
    return len(pending)


def _prune(triggers):
    """Keep at most MAX_TRIGGERS, preferring pending over acknowledged."""
    if len(triggers) <= MAX_TRIGGERS:
        return triggers
    # Sort: pending first, then by created_at descending
    triggers.sort(key=lambda t: (
        0 if t.get('status') == 'pending' else 1,
        t.get('created_at', ''),
    ), reverse=True)
    return triggers[:MAX_TRIGGERS]


def triggers_to_text(triggers):
    """Format a list of triggers as readable text for MCP tool output."""
    if not triggers:
        return "No pending triggers."
    lines = [f"📋 {len(triggers)} pending trigger(s):"]
    for t in triggers:
        icon = {'task_assigned': '📌', 'comment_mention': '💬',
                'automation': '🤖'}.get(t.get('trigger_type'), '❓')
        lines.append(f"  {icon} [{t['id']}] {t.get('trigger_type', '?')}")
        lines.append(f"    Card: {t.get('card_title', '?')} (in {t.get('list_name', '?')})")
        if t.get('message'):
            lines.append(f"    Message: {t['message'][:200]}")
        lines.append(f"    Created: {t.get('created_at', '?')[:19]}")
    return '\n'.join(lines)
```

- [ ] **Step 4: Run test to verify it passes**

Run: `cd <repo>/MyTrello && python3 -m pytest tests/test_triggers.py -v`
Expected: PASS (all 5 tests)

- [ ] **Step 5: Commit**

```bash
cd <repo>/MyTrello
git add triggers.py tests/test_triggers.py
git commit -m "feat: add trigger queue module for board→agent push notifications"
```

---

## Task 2: Sync Server Endpoints (`sync_server.py`)

**Files:**
- Modify: `sync_server.py` — add `POST /api/trigger` and `GET /api/triggers`

- [ ] **Step 1: Add the trigger endpoints to sync_server.py**

Add these imports at the top of `sync_server.py` (after the existing `from tracker import ...` line):

```python
from triggers import add_trigger as _add_trigger, poll_triggers as _poll_triggers, load_triggers as _load_triggers, get_pending_count as _get_pending_count
```

In `do_POST` method, add a new handler after the existing `/api/agents/save` handler (around line 270):

```python
        elif parsed.path == '/api/trigger':
            # External trigger: let automation or browser push a trigger
            # to an agent. Body: {agent_id, trigger_type, card_id?, card_title?,
            #                       list_name?, message?}
            body = self._read_json_body()
            if body is None:
                self._send_json(400, {'error': 'invalid JSON'})
                return
            agent_id = body.get('agent_id', '')
            if not agent_id:
                self._send_json(400, {'error': 'agent_id is required'})
                return
            tid = _add_trigger(
                agent_id=agent_id,
                trigger_type=body.get('trigger_type', 'automation'),
                card_id=body.get('card_id', ''),
                card_title=body.get('card_title', ''),
                list_name=body.get('list_name', ''),
                message=body.get('message', ''),
                actor=body.get('actor', 'api'),
            )
            self._send_json(200, {'status': 'ok', 'trigger_id': tid})
```

In `do_GET` method, add after the existing `/api/agents` handler (around line 360):

```python
        elif parsed.path.startswith('/api/triggers'):
            # Return triggers, optionally filtered by agent_id query param
            from urllib.parse import parse_qs
            qs = parse_qs(parsed.query)
            agent_id = qs.get('agent_id', [None])[0]
            if agent_id:
                triggers = _poll_triggers(agent_id)
            else:
                triggers = _load_triggers()
            self._send_json(200, {
                'triggers': triggers,
                'pending_count': _get_pending_count(agent_id),
            })
```

- [ ] **Step 2: Verify the server still starts**

Run: `cd <repo>/MyTrello && timeout 3 python3 sync_server.py --port 8898 2>&1 || true`
Expected: Server starts without import errors, shows startup banner.

- [ ] **Step 3: Test the trigger endpoint manually**

Run:
```bash
cd <repo>/MyTrello
# Start server in background
python3 sync_server.py --port 8898 &
SERVER_PID=$!
sleep 1
# Push a trigger
curl -s -X POST http://localhost:8898/api/trigger \
  -H 'Content-Type: application/json' \
  -d '{"agent_id":"hermes","trigger_type":"automation","message":"Run tests"}'
echo ""
# Read it back
curl -s http://localhost:8898/api/triggers?agent_id=hermes
echo ""
kill $SERVER_PID 2>/dev/null
```
Expected: Trigger POST returns `{"status":"ok","trigger_id":"trigger_..."}`. GET returns the trigger in the list.

- [ ] **Step 4: Commit**

```bash
cd <repo>/MyTrello
git add sync_server.py
git commit -m "feat: add POST /api/trigger and GET /api/triggers endpoints"
```

---

## Task 3: MCP Tools (`mcp_server.py`)

**Files:**
- Modify: `mcp_server.py` — add `poll_triggers()` and `ack_trigger()` MCP tools

- [ ] **Step 1: Add the import at the top of mcp_server.py**

After the existing `from tracker import ...` block (around line 31), add:

```python
from triggers import (
    add_trigger, poll_triggers as _poll_triggers, ack_trigger as _ack_trigger,
    get_pending_count as _get_pending_count, triggers_to_text,
)
```

- [ ] **Step 2: Add `poll_triggers` MCP tool**

Add after the `get_assignment()` tool (around line 802, after the `push_card_update` call):

```python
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
    count = _get_pending_count(AGENT_ID)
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
            lines.append(f"   Message: {t['message'][:200]}")
        lines.append(f"   Created: {t.get('created_at', '?')[:19]}")
        lines.append("")
    lines.append("Use ack_trigger(trigger_id) to acknowledge a trigger.")
    lines.append("Then use get_board() or get_assignment() to work the card.")
    return '\n'.join(lines)
```

- [ ] **Step 3: Add `ack_trigger` MCP tool**

Add right after `poll_triggers`:

```python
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
```

- [ ] **Step 4: Verify the MCP server still loads**

Run: `cd <repo>/MyTrello && timeout 3 python3 -c "import mcp_server; print('OK')" 2>&1`
Expected: Prints `OK` (no import errors).

- [ ] **Step 5: Commit**

```bash
cd <repo>/MyTrello
git add mcp_server.py
git commit -m "feat: add poll_triggers and ack_trigger MCP tools"
```

---

## Task 4: Browser — Notify Agent Writes Trigger (`index.html`)

**Files:**
- Modify: `index.html` — update `notifyAgent()` function to POST a trigger

- [ ] **Step 1: Update notifyAgent() to write a trigger**

Find the `notifyAgent()` function (around line 2049). Replace its body with:

```javascript
function notifyAgent() {
  if (!currentCardId || !currentListId) return;
  const board = getCurrentBoard();
  const list = board.lists.find(l => l.id === currentListId);
  const card = list.cards.find(c => c.id === currentCardId);
  if (!card || !card.assignee) return;
  card.notified = true;
  save();
  // Update button state
  const btn = document.getElementById('notifyAgentBtn');
  btn.textContent = '✅ Agent Notified';
  btn.disabled = true;
  btn.style.opacity = '0.6';
  // Show a brief toast
  const agentInfo = _agents.find(a => a.id === card.assignee);
  const agentName = agentInfo ? agentInfo.name : card.assignee;
  showSyncResult('📢 Agent "' + agentName + '" notified.\nIt will pick up this card on its next poll_triggers() call.');
  // Push trigger to sync server
  fetch('/api/trigger', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({
      agent_id: card.assignee,
      trigger_type: 'task_assigned',
      card_id: card.id || '',
      card_title: card.title || '',
      list_name: list.name || '',
      message: card.instruction || '',
      actor: 'human'
    })
  }).then(r => r.json()).then(data => {
    if (data.status === 'ok') {
      console.log('Trigger pushed:', data.trigger_id);
    } else {
      console.error('Trigger push failed:', data);
    }
  }).catch(err => {
    console.error('Trigger push error:', err);
  });
}
```

- [ ] **Step 2: Add @mention detection in comments**

Find the `addComment` or comment submission function in index.html. After a comment is saved, scan for `@<agent_id>` patterns and create a trigger. Add this helper function:

```javascript
function _checkCommentMentions(card, list, commentText) {
  // Scan comment text for @agent_id patterns
  _agents.forEach(agent => {
    const mention = '@' + agent.id;
    if (commentText.toLowerCase().includes(mention.toLowerCase())) {
      // Push a comment_mention trigger
      fetch('/api/trigger', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({
          agent_id: agent.id,
          trigger_type: 'comment_mention',
          card_id: card.id || '',
          card_title: card.title || '',
          list_name: list.name || '',
          message: commentText,
          actor: 'human'
        })
      }).then(r => r.json()).then(data => {
        console.log('Mention trigger pushed for', agent.id, ':', data.trigger_id);
      }).catch(err => console.error('Mention trigger error:', err));
    }
  });
}
```

Then call `_checkCommentMentions(card, list, commentText)` inside the comment-save handler, right after the comment is appended to the card's comments array.

- [ ] **Step 3: Add a trigger indicator badge on the board**

In the card rendering function (where assignee badge is shown, around line 1620), add a small bell icon when there are pending triggers for that agent. This is optional polish — the core functionality works without it.

- [ ] **Step 4: Verify the browser still loads**

Run: `cd <repo>/MyTrello && python3 sync_server.py --port 8899 &`
Open browser to `http://localhost:8899`, verify page loads without JS errors.
Kill the server after checking.

- [ ] **Step 5: Commit**

```bash
cd <repo>/MyTrello
git add index.html
git commit -m "feat: notifyAgent writes trigger, add @mention trigger on comments"
```

---

## Task 5: Integration Test — End-to-End Flow

**Files:**
- Test: `tests/test_integration.py`

- [ ] **Step 1: Write the integration test**

```python
# tests/test_integration.py
"""End-to-end test: browser notifies → trigger queued → agent polls → acknowledges."""
import json, os, sys, time, shutil, tempfile, subprocess, signal

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import triggers as _t
_t.TRIGGER_DIR = tempfile.mkdtemp()
_t.TRIGGER_PATH = os.path.join(_t.TRIGGER_DIR, 'triggers.json')

def teardown_module():
    shutil.rmtree(_t.TRIGGER_DIR)

def test_full_flow():
    """Simulate: human notifies → agent polls → agent acks."""
    # 1. Human assigns and notifies
    tid = _t.add_trigger(
        agent_id='hermes',
        trigger_type='task_assigned',
        card_id='card_001',
        card_title='Fix the LDA bug',
        list_name='Current Sprint',
        message='Please fix the convergence issue in the LDA module.',
    )
    assert tid is not None

    # 2. Agent polls
    pending = _t.poll_triggers('hermes')
    assert len(pending) == 1
    assert pending[0]['card_title'] == 'Fix the LDA bug'
    assert pending[0]['trigger_type'] == 'task_assigned'

    # 3. Agent acknowledges
    ok = _t.ack_trigger(tid)
    assert ok is True

    # 4. Agent polls again — should be empty
    pending = _t.poll_triggers('hermes')
    assert len(pending) == 0

def test_multi_agent_isolation():
    """Triggers for one agent don't leak to another."""
    _t.add_trigger(agent_id='hermes', trigger_type='task_assigned',
                   card_id='c1', card_title='Task H', list_name='Sprint')
    _t.add_trigger(agent_id='codex', trigger_type='task_assigned',
                   card_id='c2', card_title='Task C', list_name='Sprint')

    hers = _t.poll_triggers('hermes')
    codex = _t.poll_triggers('codex')
    assert len(hers) == 1
    assert len(codex) == 1
    assert hers[0]['card_title'] == 'Task H'
    assert codex[0]['card_title'] == 'Task C'

def test_comment_mention_flow():
    """Comment @mention creates a trigger with the comment text."""
    _t.add_trigger(
        agent_id='hermes',
        trigger_type='comment_mention',
        card_id='card_002',
        card_title='Design doc',
        list_name='Done',
        message='@hermes can you review section 3?',
    )
    pending = _t.poll_triggers('hermes')
    assert len(pending) == 1
    assert pending[0]['trigger_type'] == 'comment_mention'
    assert '@hermes' in pending[0]['message']
```

- [ ] **Step 2: Run integration tests**

Run: `cd <repo>/MyTrello && python3 -m pytest tests/test_integration.py -v`
Expected: PASS (all 3 tests)

- [ ] **Step 3: Commit**

```bash
cd <repo>/MyTrello
git add tests/test_integration.py
git commit -m "test: add end-to-end integration tests for trigger system"
```

---

## Task 6: Hermes Cron Integration (Optional)

This task adds a cron job that polls MyTrello triggers and delivers them to the user's chat.

**Files:**
- No file changes — this is a Hermes cron job configuration

- [ ] **Step 1: Create the cron job**

The cron job prompt should be:
```
Check my MyTrello board for pending triggers. Run poll_triggers() via the MyTrello MCP server. If there are pending triggers, report each one to me: the trigger type, card title, and message. Do NOT acknowledge them — I'll decide which ones to act on. If there are no pending triggers, say nothing.
```

Schedule: every 30 minutes (or whatever the user prefers).

- [ ] **Step 2: Verify the cron job fires correctly**

Wait for the next cron tick, or manually run the cron job and check the output.

---

## Summary

### What this adds to MyTrello

| Before | After |
|--------|-------|
| Agent must poll `get_assignment()` | Agent gets `poll_triggers()` — see all pending work |
| No @mention support | `@hermes` in comments auto-creates a trigger |
| No external automation | `POST /api/trigger` lets any system push work |
| Human doesn't know if agent saw the card | `ack_trigger()` marks it as picked up |

### Architecture comparison with Paca

| Aspect | Paca | MyTrello (this plan) |
|--------|------|---------------------|
| Message queue | Valkey Stream (Redis) | JSON file (`triggers.json`) |
| Trigger types | 5 types (task/comment/chat/desc/automation) | 3 types (task_assigned/comment_mention/automation) |
| Agent execution | Docker container or ACP bridge | Agent polls via MCP (existing pattern) |
| Real-time push | Socket.IO + Pub/Sub | Browser fetch + MCP polling |
| Dependencies | Valkey, Docker, OpenHands SDK, FastAPI | None (stdlib only) |
| Scale | Multi-replica, hundreds of agents | Single user, 1-3 agents |

The design deliberately stays simple — MyTrello is a local-first tool for one user and a few agents, not a platform. The JSON file queue is atomic-written (temp file + os.replace) and can survive restarts. If scale ever matters, the `triggers.py` module can be swapped for SQLite without changing any callers.