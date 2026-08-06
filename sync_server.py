#!/usr/bin/env python3
"""
MyTrello Sync Server
- Serves index.html on port 8899 (localhost only)
- POST /snapshot  — browser pushes current board state (saves snapshot)
- GET  /api/pull  — browser polls for pending updates from AI
- POST /api/push  — AI pushes board updates to browser
- GET  /api/status  — current board status (text)
- GET  /api/diff    — latest diff (text)
- GET  /api/snapshots — snapshot history (JSON)

Usage: python3 sync_server.py [--port 8899]

Security:
- Binds 127.0.0.1 only (not exposed to network).
- CORS restricted to same-origin (no Access-Control-Allow-Origin: *).
- Only index.html is served as a static file; other project files (*.py,
  snapshots/, __pycache__, .git) are NOT web-accessible.
- Optional bearer token auth on POST endpoints: set MYTRELLO_TOKEN env var
  to require clients to send `Authorization: Bearer <token>`. The browser
  page reads the same env via /api/config; AI tools (push.py, mcp_server)
  read the env var directly. If unset, no token is required (rely on
  localhost binding + same-origin for isolation).
- POST bodies capped at 5 MB.
- JSON parse errors return 400 without leaking exception details.

Concurrency: uses ThreadingHTTPServer so a slow request doesn't block polling.
"""
import json, os, sys, argparse, threading, collections
from datetime import datetime
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
SNAPSHOT_DIR = os.path.join(SCRIPT_DIR, 'snapshots')
os.makedirs(SNAPSHOT_DIR, exist_ok=True)

sys.path.insert(0, SCRIPT_DIR)
from tracker import save_snapshot, load_snapshots, diff_snapshots, diff_to_text, board_to_text, get_latest_snapshot

# Optional bearer token. If set, POST endpoints require it.
_AUTH_TOKEN = os.environ.get('MYTRELLO_TOKEN')

# Maximum POST body size (bytes).
MAX_BODY = 5 * 1024 * 1024

# Pending updates queue for browser to pull (bounded; avoids lost updates
# when multiple AI pushes arrive between browser polls). The browser pulls
# one update per poll; the server returns the oldest first.
_pending_queue = collections.deque()
_pending_lock = threading.Lock()
MAX_PENDING = 50


def _check_auth(headers):
    """Return True if request is authorized. If no token configured, allow all."""
    if not _AUTH_TOKEN:
        return True
    auth = headers.get('Authorization', '')
    if auth.startswith('Bearer '):
        return auth[len('Bearer '):] == _AUTH_TOKEN
    return False


def _send_json(self, status, obj):
    self.send_response(status)
    self.send_header('Content-Type', 'application/json; charset=utf-8')
    self.end_headers()
    self.wfile.write(json.dumps(obj, ensure_ascii=False).encode())


def _send_text(self, status, text, content_type='text/plain; charset=utf-8'):
    self.send_response(status)
    self.send_header('Content-Type', content_type)
    self.end_headers()
    self.wfile.write(text.encode())


def _read_body(self):
    """Read and parse JSON body with size cap. Returns (data, error_msg)."""
    content_length = int(self.headers.get('Content-Length', 0))
    if content_length <= 0:
        return None, 'Empty body'
    if content_length > MAX_BODY:
        return None, 'Body too large'
    body = self.rfile.read(content_length)
    try:
        return json.loads(body), None
    except json.JSONDecodeError:
        return None, 'Invalid JSON'


class MyTrelloHandler(BaseHTTPRequestHandler):
    server_version = 'MyTrello/1.0'

    def do_POST(self):
        parsed = urlparse(self.path)

        if not _check_auth(self.headers):
            _send_json(self, 401, {'status': 'error', 'message': 'Unauthorized'})
            return

        if parsed.path == '/snapshot':
            data, err = _read_body(self)
            if err:
                _send_json(self, 400, {'status': 'error', 'message': err})
                return
            try:
                filepath, snapshot = save_snapshot(data, source_file='browser_sync')
                snapshots = load_snapshots()
                diff_text = ''
                if len(snapshots) >= 2:
                    diff = diff_snapshots(snapshots[-2], snapshots[-1])
                    diff_text = diff_to_text(diff)
                response = {
                    'status': 'ok',
                    'snapshot_file': os.path.basename(filepath),
                    'timestamp': snapshot['timestamp'],
                    'board_name': data.get('board_name', 'Unknown'),
                    'total_cards': data.get('total_cards', 0),
                    'total_lists': data.get('total_lists', 0),
                    'diff': diff_text,
                }
                _send_json(self, 200, response)
                print(f"\n📸 Snapshot saved: {snapshot['timestamp']}")
                print(f"   Board: {data.get('board_name', '?')} ({data.get('total_lists', 0)} lists, {data.get('total_cards', 0)} cards)")
                if diff_text:
                    print(diff_text)
                    print("-" * 40)
            except Exception as e:
                _send_json(self, 500, {'status': 'error', 'message': 'Snapshot failed'})
                print(f"   ⚠️  Snapshot error: {e}")

        elif parsed.path == '/api/push':
            data, err = _read_body(self)
            if err:
                _send_json(self, 400, {'status': 'error', 'message': err})
                return
            try:
                update = {
                    'timestamp': datetime.now().isoformat(),
                    'type': data.get('type', 'full_board'),
                    'board': data.get('board'),
                    'message': data.get('message', ''),
                }
                with _pending_lock:
                    _pending_queue.append(update)
                    # Drop oldest if over capacity.
                    while len(_pending_queue) > MAX_PENDING:
                        _pending_queue.popleft()
                print(f"\n📤 Push update queued for browser: {data.get('message', 'no message')} (queue depth: {len(_pending_queue)})")
                _send_json(self, 200, {'status': 'ok', 'message': 'Update queued'})
            except Exception as e:
                _send_json(self, 500, {'status': 'error', 'message': 'Push failed'})
                print(f"   ⚠️  Push error: {e}")
        else:
            _send_json(self, 404, {'status': 'error', 'message': 'Not found'})

    def do_GET(self):
        parsed = urlparse(self.path)

        if parsed.path == '/api/pull':
            with _pending_lock:
                update = _pending_queue.popleft() if _pending_queue else None
            if update:
                _send_json(self, 200, {'has_update': True, **update})
                print(f"\n📥 Update delivered to browser (queue depth: {len(_pending_queue)})")
            else:
                _send_json(self, 200, {'has_update': False})

        elif parsed.path == '/api/snapshots':
            snapshots = load_snapshots()
            summary = []
            for s in snapshots:
                summary.append({
                    'timestamp': s['timestamp'],
                    'board_name': s['board']['board_name'],
                    'total_cards': s['board']['total_cards'],
                    'total_lists': s['board']['total_lists'],
                })
            _send_json(self, 200, summary)

        elif parsed.path == '/api/diff':
            snapshots = load_snapshots()
            if len(snapshots) < 2:
                _send_text(self, 200, "Need at least 2 snapshots.")
                return
            diff = diff_snapshots(snapshots[-2], snapshots[-1])
            _send_text(self, 200, diff_to_text(diff))

        elif parsed.path == '/api/status':
            snap = get_latest_snapshot()
            if not snap:
                _send_text(self, 200, "No snapshots yet.")
                return
            _send_text(self, 200, board_to_text(snap['board']))

        elif parsed.path == '/api/config':
            # Tell the browser whether a token is in use (does not leak the token).
            _send_json(self, 200, {'token_required': bool(_AUTH_TOKEN)})

        elif parsed.path == '/' or parsed.path == '/index.html':
            # Serve only index.html — no other files are web-accessible.
            index_path = os.path.join(SCRIPT_DIR, 'index.html')
            if not os.path.isfile(index_path):
                _send_text(self, 404, 'index.html not found')
                return
            try:
                with open(index_path, 'r', encoding='utf-8') as f:
                    content = f.read()
                self.send_response(200)
                self.send_header('Content-Type', 'text/html; charset=utf-8')
                self.end_headers()
                self.wfile.write(content.encode())
            except Exception as e:
                _send_text(self, 500, 'Failed to read index.html')
                print(f"   ⚠️  Read index.html error: {e}")
        else:
            _send_text(self, 404, 'Not found')

    def do_OPTIONS(self):
        # Same-origin only; no CORS headers that would allow other sites.
        self.send_response(204)
        self.end_headers()

    def log_message(self, format, *args):
        if '/api/' not in args[0] and '/snapshot' not in args[0] and '/index' not in args[0]:
            super().log_message(format, *args)


def main():
    parser = argparse.ArgumentParser(description='MyTrello Sync Server')
    parser.add_argument('--port', type=int, default=8899, help='Port number')
    args = parser.parse_args()

    server = ThreadingHTTPServer(('127.0.0.1', args.port), MyTrelloHandler)
    print(f"🚀 MyTrello server running on http://localhost:{args.port}")
    print(f"   Open http://localhost:{args.port}/index.html in your browser")
    print(f"   Snapshots saved to: {SNAPSHOT_DIR}")
    print(f"   Endpoints: /snapshot, /api/pull, /api/push, /api/status, /api/diff, /api/config")
    if _AUTH_TOKEN:
        print(f"   🔒 Bearer token auth enabled (MYTRELLO_TOKEN)")
    print("-" * 40)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n👋 Server stopped.")
        server.server_close()


if __name__ == '__main__':
    main()