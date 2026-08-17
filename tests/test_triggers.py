"""Unit tests for the trigger queue module."""
import json, os, sys, tempfile, shutil

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

# Point TRIGGER_DIR at a temp dir before importing
import triggers as _t
import tempfile as _tempfile

_UNIT_DIR = _tempfile.mkdtemp()
_t.TRIGGER_PATH = os.path.join(_UNIT_DIR, 'triggers_unit.json')

def teardown_module():
    shutil.rmtree(_UNIT_DIR, ignore_errors=True)

def _clear():
    """Clear all triggers between tests."""
    _t.TRIGGER_PATH = os.path.join(_UNIT_DIR, 'triggers_unit.json')
    _t._save_triggers([])

def test_add_trigger():
    _clear()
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
    _clear()
    _t.add_trigger(agent_id='hermes', trigger_type='task_assigned',
                   card_id='c1', card_title='Task 1', list_name='Sprint')
    _t.add_trigger(agent_id='codex', trigger_type='task_assigned',
                   card_id='c2', card_title='Task 2', list_name='Sprint')
    # hermes should only see its own
    hers = _t.poll_triggers('hermes')
    assert len(hers) == 1
    assert hers[0]['card_title'] == 'Task 1'

def test_ack_trigger():
    _clear()
    tid = _t.add_trigger(agent_id='hermes', trigger_type='task_assigned',
                         card_id='c1', card_title='Task 1', list_name='Sprint')
    _t.ack_trigger(tid)
    triggers = _t.load_triggers()
    assert triggers[0]['status'] == 'acknowledged'
    # Poll should not return acknowledged triggers
    hers = _t.poll_triggers('hermes')
    assert len(hers) == 0

def test_expired_trigger():
    _clear()
    tid = _t.add_trigger(agent_id='hermes', trigger_type='task_assigned',
                         card_id='c1', card_title='Old task', list_name='Sprint')
    # Manually age the trigger past expiry
    triggers = _t.load_triggers()
    triggers[0]['created_at'] = '2020-01-01T00:00:00'  # ancient
    _t._save_triggers(triggers)
    hers = _t.poll_triggers('hermes')
    assert len(hers) == 0  # expired, filtered out

def test_comment_mention_trigger():
    _clear()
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

def test_multi_agent_isolation():
    _clear()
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

def test_get_pending_count():
    _clear()
    _t.add_trigger(agent_id='hermes', trigger_type='task_assigned',
                   card_id='c1', card_title='Count me', list_name='Sprint')
    _t.add_trigger(agent_id='codex', trigger_type='task_assigned',
                   card_id='c2', card_title='Not me', list_name='Sprint')
    assert _t.get_pending_count('hermes') == 1
    assert _t.get_pending_count('codex') == 1
    assert _t.get_pending_count() == 2  # all agents

def test_prune_keeps_pending():
    """Prune must keep pending triggers over acknowledged ones."""
    _clear()
    # Add MAX_TRIGGERS acknowledged triggers + a few pending
    import triggers as _tmod
    orig_max = _tmod.MAX_TRIGGERS
    _tmod.MAX_TRIGGERS = 10  # lower for test speed
    try:
        for i in range(_tmod.MAX_TRIGGERS):
            tid = _t.add_trigger(agent_id='hermes', trigger_type='task_assigned',
                                  card_id=f'ack_{i}', card_title=f'Ack {i}', list_name='Sprint')
            _t.ack_trigger(tid)
        # Now add pending triggers that should survive prune
        _t.add_trigger(agent_id='hermes', trigger_type='task_assigned',
                        card_id='pend_1', card_title='Pending 1', list_name='Sprint')
        _t.add_trigger(agent_id='hermes', trigger_type='task_assigned',
                        card_id='pend_2', card_title='Pending 2', list_name='Sprint')
        triggers = _t.load_triggers()
        pending = [t for t in triggers if t.get('status') == 'pending']
        assert len(pending) == 2, f"Expected 2 pending, got {len(pending)}"
    finally:
        _tmod.MAX_TRIGGERS = orig_max

def test_double_ack_returns_false():
    """Acknowledging an already-acknowledged trigger returns False."""
    _clear()
    tid = _t.add_trigger(agent_id='hermes', trigger_type='task_assigned',
                         card_id='c1', card_title='Task', list_name='Sprint')
    assert _t.ack_trigger(tid) is True
    assert _t.ack_trigger(tid) is False  # second ack

def test_corrupt_json_non_list():
    """load_triggers handles non-list JSON gracefully."""
    _clear()
    # Write a dict instead of a list
    _t._save_triggers({'not': 'a list'})
    # load_triggers should return []
    result = _t.load_triggers()
    assert result == []
    # add_trigger should still work
    tid = _t.add_trigger(agent_id='hermes', trigger_type='task_assigned',
                         card_id='c1', card_title='After corrupt', list_name='Sprint')
    assert tid is not None

def test_empty_agent_id_raises():
    """add_trigger raises ValueError for empty agent_id."""
    _clear()
    try:
        _t.add_trigger(agent_id='', trigger_type='task_assigned')
        assert False, "Should have raised ValueError"
    except ValueError:
        pass

def test_invalid_trigger_type_normalized():
    """Unknown trigger_type is normalized to 'automation'."""
    _clear()
    tid = _t.add_trigger(agent_id='hermes', trigger_type='../../etc/passwd',
                         card_id='c1', card_title='Test', list_name='Sprint')
    triggers = _t.load_triggers()
    assert triggers[0]['trigger_type'] == 'automation'

def test_chat_trigger_type_accepted():
    """'chat' (UI → agent direct message) is a valid trigger type."""
    _clear()
    tid = _t.add_trigger(agent_id='hermes', trigger_type='chat',
                         card_id='c1', card_title='Test', list_name='Sprint',
                         message='Are you there?')
    triggers = _t.load_triggers()
    assert triggers[0]['trigger_type'] == 'chat'
    assert triggers[0]['message'] == 'Are you there?'

def test_mark_failed():
    """mark_failed stores an error and only works on pending triggers."""
    _clear()
    tid = _t.add_trigger(agent_id='hermes', trigger_type='task_assigned',
                         card_id='c1', card_title='Test', list_name='Sprint')
    assert _t.mark_failed(tid, 'LLM unreachable') is True
    stored = _t.load_triggers()[0]
    assert stored['status'] == 'failed'
    assert stored['error'] == 'LLM unreachable'
    # Marking an already-failed trigger is a no-op
    assert _t.mark_failed(tid, 'again') is False
    # Acking a failed trigger is a no-op too
    assert _t.ack_trigger(tid) is False
    assert _t.load_triggers()[0]['status'] == 'failed'