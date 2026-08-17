"""Tests for the LLM bridge: config resolution, wire format, and the
trigger → LLM reply → comment → ack worker path.

All tests are offline: the LLM is a tiny local HTTP server that speaks the
OpenAI chat/completions wire format, and triggers/board live in temp dirs.
"""
import json
import os
import sys
import tempfile
import threading
import shutil
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import llm_bridge
import tracker
import triggers


class _MockLLMHandler(BaseHTTPRequestHandler):
    """Serves canned chat/completions responses; records the last request."""
    reply_text = 'mock reply'
    status_code = 200
    last_body = None
    last_headers = None
    error_detail = ''

    def do_POST(self):
        length = int(self.headers.get('Content-Length', 0))
        _MockLLMHandler.last_body = json.loads(self.rfile.read(length))
        _MockLLMHandler.last_headers = dict(self.headers)
        if self.status_code != 200:
            body = json.dumps({'error': {'message': self.error_detail}}).encode()
            self.send_response(self.status_code)
            self.send_header('Content-Type', 'application/json')
            self.end_headers()
            self.wfile.write(body)
            return
        body = json.dumps({
            'choices': [{'message': {'role': 'assistant', 'content': self.reply_text}}]
        }).encode()
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def _start_mock_llm(reply='mock reply', status_code=200, error_detail='boom'):
    _MockLLMHandler.reply_text = reply
    _MockLLMHandler.status_code = status_code
    _MockLLMHandler.error_detail = error_detail
    _MockLLMHandler.last_body = None
    _MockLLMHandler.last_headers = None
    server = ThreadingHTTPServer(('127.0.0.1', 0), _MockLLMHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


def _tmp_sandbox():
    """Point tracker+triggers at temp dirs; returns cleanup fn."""
    snap_dir = tempfile.mkdtemp(prefix='mytrello_snap_')
    trig_dir = tempfile.mkdtemp(prefix='mytrello_trig_')
    old_snap = tracker.SNAPSHOT_DIR
    old_trig_dir = triggers.TRIGGER_DIR
    old_trig_path = triggers.TRIGGER_PATH
    tracker.SNAPSHOT_DIR = snap_dir
    triggers.TRIGGER_DIR = trig_dir
    triggers.TRIGGER_PATH = os.path.join(trig_dir, 'triggers.json')
    triggers._save_triggers([])
    return lambda: (shutil.rmtree(snap_dir, ignore_errors=True),
                    shutil.rmtree(trig_dir, ignore_errors=True),
                    setattr(tracker, 'SNAPSHOT_DIR', old_snap),
                    setattr(triggers, 'TRIGGER_DIR', old_trig_dir),
                    setattr(triggers, 'TRIGGER_PATH', old_trig_path))


def _seed_board():
    board = {
        'board_name': 'Test',
        'lists': [{
            'id': 'l1', 'name': 'To Do',
            'cards': [{
                'id': 'c1', 'title': 'Fix the LDA bug',
                'desc': 'Convergence issue in the LDA module.',
                'comments': [],
                'checklists': [], 'labels': [], 'priority': 'high',
            }]
        }],
        'total_cards': 1, 'total_lists': 1,
    }
    tracker.save_snapshot(board, source_file='test')
    return board


def _add_trigger(**kw):
    defaults = dict(agent_id='hermes', trigger_type='task_assigned',
                    card_id='c1', card_title='Fix the LDA bug',
                    list_name='To Do', message='Please work on this.',
                    actor='human')
    defaults.update(kw)
    return triggers.add_trigger(**defaults)


def _env(vals):
    """Temporarily set env vars for the duration of a test."""
    old = {k: os.environ.get(k) for k in vals}
    for k, v in vals.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v
    return old


def _restore_env(old):
    for k, v in old.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v


# ===== Config resolution =====

def test_config_remote_base_url():
    old = _env({'MYTRELLO_LLM_BASE_URL': 'https://api.deepseek.com/v1',
                'MYTRELLO_LLM_API_KEY': 'sk-test', 'MYTRELLO_LLM_MODEL': 'deepseek-chat'})
    try:
        cfg = llm_bridge.llm_config()
        assert cfg['provider'] == 'openai-compatible'
        assert cfg['base_url'] == 'https://api.deepseek.com/v1'
        assert cfg['model'] == 'deepseek-chat'
        assert cfg['enabled'] is True
    finally:
        _restore_env(old)


def test_config_ollama_fallback():
    old = _env({'MYTRELLO_LLM_BASE_URL': None, 'MYTRELLO_LLM_API_KEY': None,
                'MYTRELLO_LLM_MODEL': None})
    try:
        cfg = llm_bridge.llm_config()
        assert cfg['provider'] == 'ollama'
        assert cfg['base_url'] == 'http://localhost:11434/v1'
        assert cfg['model'] == 'llama3'
    finally:
        _restore_env(old)


def test_config_disabled():
    old = _env({'MYTRELLO_LLM_DISABLE': '1'})
    try:
        assert llm_bridge.llm_config()['enabled'] is False
        assert llm_bridge.llm_config_summary()['provider'] == 'disabled'
    finally:
        _restore_env(old)


# ===== Prompt building =====

def test_build_assignment_prompt_includes_card():
    card = {'title': 'Fix the LDA bug', 'desc': 'Convergence issue.',
            'priority': 'high', 'labels': ['bug'], 'comments': [],
            'checklists': [{'title': 'Steps', 'items': [{'text': 'Reproduce', 'done': False}]}]}
    trigger = {'agent_id': 'hermes', 'trigger_type': 'task_assigned',
               'message': 'Please work on this.', 'card_title': 'Fix the LDA bug'}
    system, user = llm_bridge.build_assignment_prompt(trigger, card, 'To Do')
    assert 'Fix the LDA bug' in user
    assert 'Convergence issue' in user
    assert 'Please work on this' in user
    assert 'Reproduce' in user
    assert 'To Do' in user
    # System prompt carries the agent persona
    assert 'hermes' in system or 'Hermes' in system


# ===== Wire format =====

def test_call_llm_wire_format_and_auth():
    server = _start_mock_llm(reply='hello from the model')
    try:
        old = _env({'MYTRELLO_LLM_BASE_URL': f'http://127.0.0.1:{server.server_port}/v1',
                    'MYTRELLO_LLM_API_KEY': 'sk-secret', 'MYTRELLO_LLM_MODEL': 'deepseek-chat'})
        try:
            reply = llm_bridge.call_llm('sys', 'user msg')
        finally:
            _restore_env(old)
        assert reply == 'hello from the model'
        body = _MockLLMHandler.last_body
        assert body['model'] == 'deepseek-chat'
        assert body['messages'][0] == {'role': 'system', 'content': 'sys'}
        assert body['messages'][1] == {'role': 'user', 'content': 'user msg'}
        assert _MockLLMHandler.last_headers.get('Authorization') == 'Bearer sk-secret'
    finally:
        server.shutdown()


def test_call_llm_http_error_raises():
    server = _start_mock_llm(status_code=500, error_detail='server exploded')
    try:
        old = _env({'MYTRELLO_LLM_BASE_URL': f'http://127.0.0.1:{server.server_port}/v1',
                    'MYTRELLO_LLM_API_KEY': 'k'})
        try:
            try:
                llm_bridge.call_llm('s', 'u')
                assert False, 'expected LLMBridgeError'
            except llm_bridge.LLMBridgeError as e:
                assert '500' in str(e)
        finally:
            _restore_env(old)
    finally:
        server.shutdown()


# ===== Worker path =====

def test_process_trigger_success_posts_comment_and_acks():
    cleanup = _tmp_sandbox()
    server = _start_mock_llm(reply='I will fix the convergence issue and report back.')
    pushes = []
    try:
        _seed_board()
        tid = _add_trigger()
        old = _env({'MYTRELLO_LLM_BASE_URL': f'http://127.0.0.1:{server.server_port}/v1',
                    'MYTRELLO_LLM_API_KEY': 'k', 'MYTRELLO_LLM_MODEL': 'deepseek-chat'})
        try:
            pending = triggers.load_triggers()
            result = llm_bridge.process_trigger(pending[0], push_callback=pushes.append)
        finally:
            _restore_env(old)

        assert result.startswith('ok')
        # Trigger is acknowledged
        assert triggers.load_triggers()[0]['status'] == 'acknowledged'
        # Comment landed on the card in the latest board
        snap = tracker.get_latest_snapshot()
        card = snap['board']['lists'][0]['cards'][0]
        assert card['comments'][0]['agent_id'] == 'hermes'
        assert card['comments'][0]['text'] == 'I will fix the convergence issue and report back.'
        # A card_update was pushed for the browser
        assert len(pushes) == 1
        assert pushes[0]['type'] == 'card_update'
        assert pushes[0]['board']['lists'][0]['cards'][0]['title'] == 'Fix the LDA bug'
    finally:
        cleanup()
        server.shutdown()


def test_process_trigger_failure_marks_failed():
    cleanup = _tmp_sandbox()
    # Reserve a port then close it so the connection is refused.
    probe = ThreadingHTTPServer(('127.0.0.1', 0), _MockLLMHandler)
    dead_port = probe.server_port
    probe.server_close()
    try:
        _seed_board()
        tid = _add_trigger()
        old = _env({'MYTRELLO_LLM_BASE_URL': f'http://127.0.0.1:{dead_port}/v1',
                    'MYTRELLO_LLM_API_KEY': 'k'})
        try:
            result = llm_bridge.process_trigger(triggers.load_triggers()[0])
        finally:
            _restore_env(old)
        assert result.startswith('failed')
        stored = triggers.load_triggers()[0]
        assert stored['status'] == 'failed'
        assert 'Could not reach LLM' in stored.get('error', '')
        # No comment was added
        snap = tracker.get_latest_snapshot()
        assert snap['board']['lists'][0]['cards'][0]['comments'] == []
    finally:
        cleanup()


def test_process_trigger_skips_when_card_missing():
    cleanup = _tmp_sandbox()
    try:
        _seed_board()
        tid = _add_trigger(card_id='zzz', card_title='No such card')
        result = llm_bridge.process_trigger(triggers.load_triggers()[0])
        assert result.startswith('skip')
        # Still pending — retried later, no LLM call burned
        assert triggers.load_triggers()[0]['status'] == 'pending'
    finally:
        cleanup()
