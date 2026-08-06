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
"""
import json, os, sys, argparse, threading
from datetime import datetime
from http.server import HTTPServer, SimpleHTTPRequestHandler
from urllib.parse import urlparse

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
SNAPSHOT_DIR = os.path.join(SCRIPT_DIR, 'snapshots')
os.makedirs(SNAPSHOT_DIR, exist_ok=True)

sys.path.insert(0, SCRIPT_DIR)
from tracker import save_snapshot, load_snapshots, diff_snapshots, diff_to_text, board_to_text, get_latest_snapshot

# Pending update for browser to pull
_pending_update = None
_pending_lock = threading.Lock()

class MyTrelloHandler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=SCRIPT_DIR, **kwargs)
    
    def do_POST(self):
        parsed = urlparse(self.path)
        
        if parsed.path == '/snapshot':
            content_length = int(self.headers.get('Content-Length', 0))
            body = self.rfile.read(content_length)
            
            try:
                board_data = json.loads(body)
                filepath, snapshot = save_snapshot(board_data, source_file='browser_sync')
                
                snapshots = load_snapshots()
                diff_text = ''
                if len(snapshots) >= 2:
                    diff = diff_snapshots(snapshots[-2], snapshots[-1])
                    diff_text = diff_to_text(diff)
                
                response = {
                    'status': 'ok',
                    'snapshot_file': os.path.basename(filepath),
                    'timestamp': snapshot['timestamp'],
                    'board_name': board_data.get('board_name', 'Unknown'),
                    'total_cards': board_data.get('total_cards', 0),
                    'total_lists': board_data.get('total_lists', 0),
                    'diff': diff_text
                }
                
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Access-Control-Allow-Origin', '*')
                self.end_headers()
                self.wfile.write(json.dumps(response, ensure_ascii=False).encode())
                
                print(f"\n📸 Snapshot saved: {snapshot['timestamp']}")
                print(f"   Board: {board_data.get('board_name', '?')} ({board_data.get('total_lists',0)} lists, {board_data.get('total_cards',0)} cards)")
                if diff_text:
                    print(diff_text)
                    print("-" * 40)
            except Exception as e:
                self.send_response(400)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Access-Control-Allow-Origin', '*')
                self.end_headers()
                self.wfile.write(json.dumps({'status': 'error', 'message': str(e)}).encode())
        
        elif parsed.path == '/api/push':
            # AI pushes an update for the browser to apply
            content_length = int(self.headers.get('Content-Length', 0))
            body = self.rfile.read(content_length)
            
            try:
                update = json.loads(body)
                with _pending_lock:
                    global _pending_update
                    _pending_update = {
                        'timestamp': datetime.now().isoformat(),
                        'type': update.get('type', 'full_board'),
                        'board': update.get('board'),
                        'message': update.get('message', '')
                    }
                
                print(f"\n📤 Push update queued for browser: {update.get('message', 'no message')}")
                
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Access-Control-Allow-Origin', '*')
                self.end_headers()
                self.wfile.write(json.dumps({'status': 'ok', 'message': 'Update queued'}).encode())
            except Exception as e:
                self.send_response(400)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Access-Control-Allow-Origin', '*')
                self.end_headers()
                self.wfile.write(json.dumps({'status': 'error', 'message': str(e)}).encode())
        else:
            self.send_response(404)
            self.end_headers()
    
    def do_GET(self):
        parsed = urlparse(self.path)
        
        if parsed.path == '/api/pull':
            # Browser polls for pending updates
            with _pending_lock:
                global _pending_update
                update = _pending_update
                _pending_update = None  # Clear after delivery
            
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Access-Control-Allow-Origin', '*')
            self.end_headers()
            
            if update:
                self.wfile.write(json.dumps({'has_update': True, **update}, ensure_ascii=False).encode())
                print(f"\n📥 Update delivered to browser")
            else:
                self.wfile.write(json.dumps({'has_update': False}).encode())
        
        elif parsed.path == '/api/snapshots':
            snapshots = load_snapshots()
            summary = []
            for s in snapshots:
                summary.append({
                    'timestamp': s['timestamp'],
                    'board_name': s['board']['board_name'],
                    'total_cards': s['board']['total_cards'],
                    'total_lists': s['board']['total_lists']
                })
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Access-Control-Allow-Origin', '*')
            self.end_headers()
            self.wfile.write(json.dumps(summary, ensure_ascii=False).encode())
            
        elif parsed.path == '/api/diff':
            snapshots = load_snapshots()
            if len(snapshots) < 2:
                self.send_response(200)
                self.send_header('Content-Type', 'text/plain; charset=utf-8')
                self.send_header('Access-Control-Allow-Origin', '*')
                self.end_headers()
                self.wfile.write("Need at least 2 snapshots.".encode())
                return
            diff = diff_snapshots(snapshots[-2], snapshots[-1])
            self.send_response(200)
            self.send_header('Content-Type', 'text/plain; charset=utf-8')
            self.send_header('Access-Control-Allow-Origin', '*')
            self.end_headers()
            self.wfile.write(diff_to_text(diff).encode())
            
        elif parsed.path == '/api/status':
            snap = get_latest_snapshot()
            if not snap:
                self.send_response(200)
                self.send_header('Content-Type', 'text/plain; charset=utf-8')
                self.send_header('Access-Control-Allow-Origin', '*')
                self.end_headers()
                self.wfile.write("No snapshots yet.".encode())
                return
            self.send_response(200)
            self.send_header('Content-Type', 'text/plain; charset=utf-8')
            self.send_header('Access-Control-Allow-Origin', '*')
            self.end_headers()
            self.wfile.write(board_to_text(snap['board']).encode())
        else:
            super().do_GET()
    
    def do_OPTIONS(self):
        self.send_response(200)
        self.send_header('Access-Control-Allow-Origin', '*')
        self.send_header('Access-Control-Allow-Methods', 'GET, POST, OPTIONS')
        self.send_header('Access-Control-Allow-Headers', 'Content-Type')
        self.end_headers()
    
    def log_message(self, format, *args):
        if '/api/' not in args[0] and '/snapshot' not in args[0]:
            super().log_message(format, *args)

def main():
    parser = argparse.ArgumentParser(description='MyTrello Sync Server')
    parser.add_argument('--port', type=int, default=8899, help='Port number')
    args = parser.parse_args()
    
    server = HTTPServer(('127.0.0.1', args.port), MyTrelloHandler)
    print(f"🚀 MyTrello server running on http://localhost:{args.port}")
    print(f"   Open http://localhost:{args.port}/index.html in your browser")
    print(f"   Snapshots saved to: {SNAPSHOT_DIR}")
    print(f"   Endpoints: /snapshot, /api/pull, /api/push, /api/status, /api/diff")
    print("-" * 40)
    
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n👋 Server stopped.")
        server.server_close()

if __name__ == '__main__':
    main()