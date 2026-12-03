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
EXPECTED_CLIENT_VERSION = 'agile-trello-v5'  # must match TRELLO_VERSION in index.html
SNAPSHOT_DIR = os.path.join(SCRIPT_DIR, 'snapshots')
os.makedirs(SNAPSHOT_DIR, exist_ok=True)

sys.path.insert(0, SCRIPT_DIR)
from tracker import save_snapshot, load_snapshots, diff_snapshots, diff_to_text, board_to_text, get_latest_snapshot, normalize_board
from triggers import (
    add_trigger as _add_trigger,
    poll_triggers as _poll_triggers,
    load_triggers as _load_triggers,
    get_pending_count as _get_pending_count,
)
from reconcile import start_reconciler, stop_reconciler, render_all_tasks
from llm_bridge import worker_loop as _llm_worker_loop, llm_config_summary as _llm_config_summary

# Optional bearer token. If set, POST endpoints require it.
_AUTH_TOKEN = os.environ.get('MYTRELLO_TOKEN')

# Maximum POST body size (bytes).
MAX_BODY = 5 * 1024 * 1024

# Pending updates queue for browser to pull.
# Each entry: {update_id, timestamp, type, board, message, delivered_at}
# - push  appends → delivered_at is None
# - pull  returns the oldest undelivered (delivered_at None) OR oldest
#         delivered-but-unacked (re-delivery). Marks delivered_at.
# - ack   removes by update_id once the browser confirms it applied.
# The queue persists to snapshots/pending.json so undelivered updates
# survive a server restart.
_pending_queue = collections.deque()
_pending_lock = threading.Lock()
MAX_PENDING = 50
PENDING_PATH = os.path.join(SNAPSHOT_DIR, 'pending.json')

# Delivery timeout: an update that was delivered but never acked is
# re-delivered after this many seconds (so a crashed browser tab gets
# another chance on next open). After 24h with no ack it's dropped.
ACK_REDELIVER_SECONDS = 30
ACK_EXPIRE_SECONDS = 24 * 60 * 60

import uuid as _uuid


def _atomic_write_json(path, data):
    """Write JSON data to path atomically (temp file + os.replace)."""
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    os.replace(tmp, path)


def _persist_pending():
    """Atomically write the pending queue to disk (best-effort)."""
    try:
        with _pending_lock:
            snapshot = list(_pending_queue)
        tmp = PENDING_PATH + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(snapshot, f, ensure_ascii=False)
        os.replace(tmp, PENDING_PATH)
    except Exception:
        pass  # persistence is best-effort


def _load_pending():
    """Load the pending queue from disk on startup."""
    if not os.path.exists(PENDING_PATH):
        return
    try:
        with open(PENDING_PATH, 'r', encoding='utf-8') as f:
            saved = json.load(f)
        with _pending_lock:
            _pending_queue.clear()
            for item in saved[-MAX_PENDING:]:
                _pending_queue.append(item)
        print(f"   Loaded {len(_pending_queue)} pending update(s) from disk")
    except (json.JSONDecodeError, OSError):
        pass


def _prune_expired(now_iso):
    """Drop entries older than ACK_EXPIRE_SECONDS that were never acked."""
    import time as _time
    now_ts = _time.time()
    kept = collections.deque()
    dropped = 0
    with _pending_lock:
        for item in _pending_queue:
            item_ts = _time.mktime(_time.strptime(item.get('timestamp', '')[:19], '%Y-%m-%dT%H:%M:%S')) if item.get('timestamp') else 0
            if now_ts - item_ts > ACK_EXPIRE_SECONDS:
                dropped += 1
                continue
            kept.append(item)
        _pending_queue.clear()
        _pending_queue.extend(kept)
    if dropped:
        print(f"   Dropped {dropped} expired pending update(s) (>24h unacked)")


def _enqueue_llm_update(update):
    """Push callback for the LLM bridge worker: enqueue an update for the
    browser exactly like POST /api/push does, without an HTTP round-trip."""
    item = {
        'update_id': _uuid.uuid4().hex,
        'timestamp': datetime.now().isoformat(),
        'type': update.get('type', 'card_update'),
        'board': update.get('board'),
        'message': update.get('message', ''),
        'delivered_at': None,
    }
    with _pending_lock:
        _pending_queue.append(item)
        while len(_pending_queue) > MAX_PENDING:
            _pending_queue.popleft()
    _persist_pending()
    print(f"\n🤖 LLM bridge pushed update for browser: {item['message']} (id={item['update_id'][:8]}, queue depth: {len(_pending_queue)})")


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
            # Stale-client guard: pushes must come from the current client version
            # (old tabs run old JS and clobber server state with stale boards).
            if data.get('client_version') != EXPECTED_CLIENT_VERSION:
                _send_json(self, 409, {'status': 'error', 'message': 'stale client — reload the page'})
                print("\n🛑 Rejected stale-client snapshot push (no/wrong client_version)")
                return
            # Duplicate-id guard: a board with duplicate card ids is a stale
            # merged state; saving it would resurrect deleted cards.
            _ids = [c.get('id') for lst in (data.get('lists') or [])
                    for c in (lst.get('cards') or []) if c.get('id')]
            if len(_ids) != len(set(_ids)):
                _send_json(self, 409, {'status': 'error', 'message': 'duplicate card ids — reload the page'})
                print(f"\n🛑 Rejected snapshot push with duplicate ids ({len(_ids) - len(set(_ids))} dupes)")
                return
            try:
                # Dedup check: if the incoming board has duplicate card titles,
                # skip rendering task files — the browser is pushing stale state
                incoming_cards = []
                for lst in data.get('lists', []):
                    for c in lst.get('cards', []):
                        incoming_cards.append(c.get('title', '').lower())
                has_dups = len(incoming_cards) != len(set(incoming_cards))
                incoming_count = len(incoming_cards)

                filepath, snapshot = save_snapshot(data, source_file='browser_sync')
                # Never render task files from browser sync — the browser may
                # have stale state with duplicate cards. Task files are only
                # written by render_all_tasks() called from the MCP server
                # (controlled agent writes) or the reconcile loop itself.
                # This was the root cause of card duplication: browser pushes
                # stale 42-card state → render_all_tasks creates task files for
                # all of them → reconcile adopts the orphaned ones as new cards.
                pass  # no render_all_tasks on browser sync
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

        elif parsed.path == '/api/sprints/adopt':
            data, err = _read_body(self)
            if err:
                _send_json(self, 400, {'status': 'error', 'message': err})
                return
            week = (data or {}).get('week')
            if not week:
                _send_json(self, 400, {'status': 'error', 'message': 'week required'})
                return
            try:
                import sprint_sync as _sp
                rc = _sp.cmd_adopt(week, (data or {}).get('tier'))
            except Exception as e:
                _send_json(self, 500, {'status': 'error', 'message': str(e)})
                return
            _send_json(self, 200 if rc == 0 else 404,
                       {'status': 'ok' if rc == 0 else 'error', 'week': week})

        elif parsed.path == '/api/push':
            data, err = _read_body(self)
            if err:
                _send_json(self, 400, {'status': 'error', 'message': err})
                return
            try:
                update = {
                    'update_id': _uuid.uuid4().hex,
                    'timestamp': datetime.now().isoformat(),
                    'type': data.get('type', 'full_board'),
                    'board': data.get('board'),
                    'message': data.get('message', ''),
                    'delivered_at': None,
                }
                with _pending_lock:
                    _pending_queue.append(update)
                    while len(_pending_queue) > MAX_PENDING:
                        _pending_queue.popleft()
                _persist_pending()
                print(f"\n📤 Push update queued for browser: {data.get('message', 'no message')} (id={update['update_id'][:8]}, queue depth: {len(_pending_queue)})")
                _send_json(self, 200, {'status': 'ok', 'message': 'Update queued', 'update_id': update['update_id']})
            except Exception as e:
                _send_json(self, 500, {'status': 'error', 'message': 'Push failed'})
                print(f"   ⚠️  Push error: {e}")

        elif parsed.path == '/api/ack':
            data, err = _read_body(self)
            if err:
                _send_json(self, 400, {'status': 'error', 'message': err})
                return
            uid_ack = data.get('update_id')
            if not uid_ack:
                _send_json(self, 400, {'status': 'error', 'message': 'update_id required'})
                return
            with _pending_lock:
                before = len(_pending_queue)
                for i, item in enumerate(_pending_queue):
                    if item.get('update_id') == uid_ack:
                        del _pending_queue[i]
                        break
                removed = before - len(_pending_queue)
            if removed:
                _persist_pending()
                print(f"\n✅ Update acked by browser: {uid_ack[:8]} (queue depth: {len(_pending_queue)})")
                _send_json(self, 200, {'status': 'ok', 'message': 'Acked'})
            else:
                _send_json(self, 200, {'status': 'ok', 'message': 'Already acked or unknown'})

        elif parsed.path == '/api/agents/save':
            data, err = _read_body(self)
            if err:
                _send_json(self, 400, {'status': 'error', 'message': err})
                return
            if not isinstance(data, list):
                _send_json(self, 400, {'status': 'error', 'message': 'Expected a list of agents'})
                return
            agents_path = os.path.join(SCRIPT_DIR, 'agents.json')
            try:
                _atomic_write_json(agents_path, data)
                _send_json(self, 200, {'status': 'ok', 'message': f'Saved {len(data)} agent(s)'})
                print(f"🤖 Agents config saved: {len(data)} agent(s)")
            except Exception as e:
                _send_json(self, 500, {'status': 'error', 'message': 'Save failed'})
                print(f"   ⚠️  Agents save error: {e}")

        elif parsed.path == '/api/trigger':
            # Push a trigger to an agent's queue.
            # Body: {agent_id, trigger_type, card_id?, card_title?,
            #         list_name?, message?, actor?}
            data, err = _read_body(self)
            if err:
                _send_json(self, 400, {'status': 'error', 'message': err})
                return
            agent_id = data.get('agent_id', '')
            if not agent_id:
                _send_json(self, 400, {'status': 'error', 'message': 'agent_id is required'})
                return
            tid = _add_trigger(
                agent_id=agent_id,
                trigger_type=data.get('trigger_type', 'automation'),
                card_id=data.get('card_id', ''),
                card_title=data.get('card_title', ''),
                list_name=data.get('list_name', ''),
                message=data.get('message', ''),
                actor=data.get('actor', 'api'),
            )
            _send_json(self, 200, {'status': 'ok', 'trigger_id': tid})

        else:
            _send_json(self, 404, {'status': 'error', 'message': 'Not found'})

    def do_GET(self):
        parsed = urlparse(self.path)

        if not _check_auth(self.headers):
            _send_json(self, 401, {'status': 'error', 'message': 'Unauthorized'})
            return

        if parsed.path == '/api/pull':
            # Return the oldest update. Prefer one never delivered; if all
            # pending have been delivered, re-deliver the oldest whose
            # delivered_at is older than ACK_REDELIVER_SECONDS.
            import time as _time
            now_ts = _time.time()
            update = None
            with _pending_lock:
                # First: oldest never-delivered
                for i, item in enumerate(_pending_queue):
                    if item.get('delivered_at') is None:
                        update = item
                        break
                # Else: oldest delivered-but-unacked past re-deliver window
                if update is None:
                    for item in _pending_queue:
                        da = item.get('delivered_at')
                        if da and (now_ts - da) > ACK_REDELIVER_SECONDS:
                            update = item
                            break
                if update is not None:
                    update['delivered_at'] = now_ts
                depth = len(_pending_queue)
            _persist_pending()
            if update:
                _send_json(self, 200, {'has_update': True, **update})
                print(f"\n📥 Update delivered to browser: {update.get('update_id','?')[:8]} (queue depth: {depth})")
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

        elif parsed.path == '/api/board':
            # The canonical board, for a fresh client to seed from (used by the
            # version-bump reload path in index.html).
            snap = get_latest_snapshot()
            _send_json(self, 200, {'board': normalize_board(snap['board']) if snap else None})

        elif parsed.path == '/api/sprints':
            # Sprint metadata (one JSON per ISO week) for the sidebar calendar.
            import sprint_sync as _sp
            _send_json(self, 200, {'sprints': list(_sp.load_sprints().values())})

        elif parsed.path == '/api/config':
            # Tell the browser whether a token is in use (does not leak the token).
            _send_json(self, 200, {'token_required': bool(_AUTH_TOKEN)})

        elif parsed.path == '/api/agents':
            # Return the list of configurable agents from agents.json.
            agents_path = os.path.join(SCRIPT_DIR, 'agents.json')
            try:
                with open(agents_path, 'r', encoding='utf-8') as f:
                    _send_json(self, 200, json.load(f))
            except (FileNotFoundError, json.JSONDecodeError):
                _send_json(self, 200, [])

        elif parsed.path == '/api/llm/status':
            # Expose the LLM bridge config (no secrets) so the UI can show
            # whether agents will auto-reply.
            _send_json(self, 200, _llm_config_summary())

        elif parsed.path == '/api/triggers' or parsed.path.startswith('/api/triggers?'):
            # Return triggers, optionally filtered by agent_id query param.
            from urllib.parse import parse_qs
            qs = parse_qs(parsed.query)
            agent_id = qs.get('agent_id', [None])[0]
            if agent_id:
                triggers = _poll_triggers(agent_id)
            else:
                triggers = _load_triggers()
            _send_json(self, 200, {
                'triggers': triggers,
                'pending_count': _get_pending_count(agent_id),
            })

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

    # Restore undelivered pending updates from disk.
    _load_pending()
    _prune_expired(datetime.now().isoformat())
    
    # Start the file-based agent reconcile loop
    start_reconciler()

    server = ThreadingHTTPServer(('127.0.0.1', args.port), MyTrelloHandler)
    print(f"🚀 MyTrello server running on http://localhost:{args.port}")
    print(f"   Open http://localhost:{args.port}/index.html in your browser")
    print(f"   Snapshots saved to: {SNAPSHOT_DIR}")
    print(f"   Task files: {os.path.join(SCRIPT_DIR, 'tasks')}/")
    print(f"   Endpoints: /snapshot, /api/pull, /api/push, /api/ack, /api/status, /api/diff, /api/config, /api/agents, /api/trigger, /api/triggers, /api/llm/status")
    if _AUTH_TOKEN:
        print(f"   🔒 Bearer token auth enabled (MYTRELLO_TOKEN)")

    # Start the LLM bridge worker so assigned cards get an AI reply.
    _llm_stop = threading.Event()
    threading.Thread(
        target=_llm_worker_loop,
        kwargs={'push_callback': _enqueue_llm_update, 'stop_event': _llm_stop},
        daemon=True,
    ).start()

    print("-" * 40)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n👋 Server stopped.")
        stop_reconciler()
        _llm_stop.set()
        _persist_pending()
        server.server_close()


if __name__ == '__main__':
    main()