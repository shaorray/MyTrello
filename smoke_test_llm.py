#!/usr/bin/env python3
"""End-to-end smoke test for the LLM bridge:
mock LLM server <- sync_server worker <- trigger API <- snapshot API.
"""
import json, os, subprocess, sys, time, threading, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

REPO = os.path.dirname(os.path.abspath(__file__))
PORT = 8899

class MockLLM(BaseHTTPRequestHandler):
    def do_POST(self):
        n = int(self.headers.get('Content-Length', 0))
        self.rfile.read(n)
        body = json.dumps({'choices': [{'message': {'role': 'assistant',
            'content': '🤖 Got the assignment! I will work on the LDA convergence issue and report back.'}}]}).encode()
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.end_headers()
        self.wfile.write(body)
    def log_message(self, *a): pass

def http_json(path, method='GET', body=None):
    req = urllib.request.Request(f'http://127.0.0.1:{PORT}{path}',
        data=json.dumps(body).encode() if body is not None else None,
        headers={'Content-Type': 'application/json'} if body is not None else {},
        method=method)
    with urllib.request.urlopen(req, timeout=5) as r:
        return json.loads(r.read().decode())

def wait_for(pred, timeout=15):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if pred():
            return True
        time.sleep(0.5)
    return False

mock = ThreadingHTTPServer(('127.0.0.1', 0), MockLLM)
threading.Thread(target=mock.serve_forever, daemon=True).start()
env = dict(os.environ, MYTRELLO_LLM_BASE_URL=f'http://127.0.0.1:{mock.server_port}/v1',
           MYTRELLO_LLM_API_KEY='sk-test', MYTRELLO_LLM_MODEL='deepseek-chat')
server = subprocess.Popen([sys.executable, 'sync_server.py', '--port', str(PORT)],
                          cwd=REPO, env=env,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)

try:
    # 0. wait for the server to come up
    def server_up():
        try:
            urllib.request.urlopen(f'http://127.0.0.1:{PORT}/api/llm/status', timeout=2)
            return True
        except Exception:
            return False
    assert wait_for(server_up), 'server did not start'
    # 1. bridge status
    status = http_json('/api/llm/status')
    print('LLM status:', status)
    assert status['enabled'] and status['provider'] == 'openai-compatible'

    # 2. seed a board snapshot (like the browser does on first save)
    board = {'board_name': 'Smoke', 'lists': [{'id': 'l1', 'name': 'To Do', 'cards': [
        {'id': 'c1', 'title': 'Fix the LDA bug', 'desc': 'Convergence issue', 'comments': [],
         'checklists': [], 'labels': [], 'priority': 'high', 'assignee': 'hermes'}]}],
        'total_cards': 1, 'total_lists': 1}
    snap = http_json('/snapshot', 'POST', board)
    print('Snapshot:', snap['status'])

    # 3. assign + notify (what the UI does)
    trig = http_json('/api/trigger', 'POST', {
        'agent_id': 'hermes', 'trigger_type': 'task_assigned',
        'card_id': 'c1', 'card_title': 'Fix the LDA bug',
        'list_name': 'To Do', 'message': 'Please fix the convergence issue.', 'actor': 'human'})
    print('Trigger pushed:', trig)

    # 4. wait for the worker to reply + ack
    acked = wait_for(lambda: (http_json('/api/triggers')['triggers'] or [{}])[0].get('status') == 'acknowledged')
    print('Trigger acked by worker:', acked)
    triggers = http_json('/api/triggers')['triggers']
    print('Trigger status:', triggers[0]['status'])

    # 5. the browser would pull the update now
    pulled = http_json('/api/pull')
    print('Pull has update:', pulled.get('has_update'), '| message:', pulled.get('message'))
    assert pulled.get('has_update') and 'replied' in pulled.get('message', '')

    # 6. the reply comment should be in the board
    snaps = http_json('/api/snapshots')
    latest = json.load(open(os.path.join(REPO, 'snapshots', 'latest.json')))
    card = latest['board']['lists'][0]['cards'][0]
    print('Comment on card:', card['comments'][-1]['agent_id'], '->', card['comments'][-1]['text'][:60])
    assert card['comments'][-1]['agent_id'] == 'hermes'

    print('\n✅ SMOKE TEST PASSED — full loop: UI trigger → LLM → comment → browser push')
finally:
    server.terminate()
    try: server.wait(timeout=5)
    except subprocess.TimeoutExpired: server.kill()
    mock.shutdown()
    out = server.stdout.read() if server.stdout else ''
    if 'SMOKE TEST PASSED' not in ''.join(out) if out else True:
        pass
