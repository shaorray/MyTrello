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
  chat             — human sent a direct message to an agent from the card modal
  automation       — external automation pushed a trigger via API

Trigger statuses:
  pending         — waiting for an agent to pick it up
  acknowledged    — agent picked it up (or the LLM bridge replied)
  failed          — the LLM bridge attempted it but the LLM call failed
                    (error message stored in the 'error' field)
"""

import json, os, uuid, fcntl
from datetime import datetime, timedelta

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
TRIGGER_DIR = os.path.join(SCRIPT_DIR, 'snapshots')
TRIGGER_PATH = os.path.join(TRIGGER_DIR, 'triggers.json')
TRIGGER_LOCK = os.path.join(TRIGGER_DIR, '.triggers.lock')

# Triggers older than this are filtered from poll results (not deleted,
# just not shown — human can still see them in the file).
TRIGGER_EXPIRY_HOURS = 72

# Max triggers to keep in the file (old acknowledged ones get pruned).
MAX_TRIGGERS = 200

os.makedirs(TRIGGER_DIR, exist_ok=True)


def _with_lock(fn):
    """Decorator: run fn under an exclusive file lock so concurrent
    add_trigger/ack_trigger calls can't TOCTOU each other."""
    import functools
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        lock_fd = os.open(TRIGGER_LOCK, os.O_CREAT | os.O_RDWR, 0o644)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            return fn(*args, **kwargs)
        finally:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
            os.close(lock_fd)
    return wrapper


def _save_triggers(triggers):
    """Atomically write triggers to disk. Caller must hold TRIGGER_LOCK."""
    tmp = TRIGGER_PATH + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(triggers, f, indent=2, ensure_ascii=False)
    os.replace(tmp, TRIGGER_PATH)


def load_triggers():
    """Load all triggers from disk. Returns a list of trigger dicts."""
    try:
        with open(TRIGGER_PATH, 'r', encoding='utf-8') as f:
            result = json.load(f)
        if not isinstance(result, list):
            return []
        return result
    except (FileNotFoundError, json.JSONDecodeError):
        return []


@_with_lock
def add_trigger(agent_id, trigger_type, card_id='', card_title='',
                list_name='', message='', actor='human'):
    """Add a new trigger to the queue. Returns the trigger id."""
    if not agent_id:
        raise ValueError("agent_id is required")
    # Validate trigger_type against known set
    valid_types = {'task_assigned', 'comment_mention', 'chat', 'automation'}
    if trigger_type not in valid_types:
        trigger_type = 'automation'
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
    triggers = _prune(triggers)
    _save_triggers(triggers)
    return tid


def poll_triggers(agent_id):
    """Return pending triggers for this agent, not expired.
    Returns shallow copies so callers can't mutate the stored dicts."""
    triggers = load_triggers()
    cutoff = (datetime.now() - timedelta(hours=TRIGGER_EXPIRY_HOURS)).isoformat()
    return [
        dict(t) for t in triggers
        if t.get('agent_id') == agent_id
        and t.get('status') == 'pending'
        and t.get('created_at', '') >= cutoff
    ]


@_with_lock
def ack_trigger(trigger_id):
    """Mark a trigger as acknowledged. Returns True if found and was pending."""
    triggers = load_triggers()
    for t in triggers:
        if t.get('id') == trigger_id:
            if t.get('status') != 'pending':
                return False  # already acknowledged or failed — no-op
            t['status'] = 'acknowledged'
            t['acknowledged_at'] = datetime.now().isoformat()
            _save_triggers(triggers)
            return True
    return False


@_with_lock
def mark_failed(trigger_id, error):
    """Mark a trigger as failed (e.g. the LLM bridge could not reach an LLM).
    Stores the error message so the UI can show why. Returns True if found
    and was still pending."""
    triggers = load_triggers()
    for t in triggers:
        if t.get('id') == trigger_id:
            if t.get('status') != 'pending':
                return False  # already acked/failed — no-op
            t['status'] = 'failed'
            t['error'] = str(error)[:500]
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
    # Sort: pending first (they survive), then by created_at newest first
    triggers.sort(key=lambda t: (
        1 if t.get('status') == 'pending' else 0,  # pending = 1 sorts higher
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
                'chat': '✉️',
                'automation': '🤖'}.get(t.get('trigger_type'), '❓')
        lines.append(f"  {icon} [{t['id']}] {t.get('trigger_type', '?')}")
        lines.append(f"    Card: {t.get('card_title', '?')} (in {t.get('list_name', '?')})")
        if t.get('message'):
            msg = t['message']
            if len(msg) > 200:
                msg = msg[:200] + '...'
            lines.append(f"    Message: {msg}")
        lines.append(f"    Created: {t.get('created_at', '?')[:19]}")
    return '\n'.join(lines)