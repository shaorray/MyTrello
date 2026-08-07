"""End-to-end test: browser notifies → trigger queued → agent polls → acknowledges."""
import json, os, sys, time, shutil, tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import triggers as _t
import tempfile, shutil

_INTEGRATION_DIR = tempfile.mkdtemp()
_t.TRIGGER_PATH = os.path.join(_INTEGRATION_DIR, 'triggers_integration.json')

def teardown_module():
    shutil.rmtree(_INTEGRATION_DIR, ignore_errors=True)

def _clear():
    _t._save_triggers([])

def test_full_flow():
    """Simulate: human notifies → agent polls → agent acks."""
    _clear()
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
    _clear()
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
    _clear()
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