#!/usr/bin/env python3
"""
MyTrello Push Tool — lets AI push board updates to the browser.

Usage:
  python3 push.py --status                          # Show current board
  python3 push.py --add-card "List Name" "Card title" [--label blue]
  python3 push.py --move-card "Card title" --to "List Name"
  python3 push.py --rename-card "Old title" "New title"
  python3 push.py --delete-card "Card title"
  python3 push.py --add-list "List Name"
  python3 push.py --rename-list "Old name" "New name"
  python3 push.py --full-board updated_board.json    # Push full board JSON
"""
import json, sys, os, argparse, requests

SERVER = 'http://localhost:8899'

def get_latest_board():
    """Get the latest snapshot board data."""
    r = requests.get(f'{SERVER}/api/status', timeout=5)
    if r.status_code != 200:
        return None
    # If no snapshots, we can't get board — return None
    text = r.text
    if 'No snapshots' in text:
        return None
    # We need the JSON board, not text. Check latest.json
    snap_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'snapshots')
    latest_path = os.path.join(snap_dir, 'latest.json')
    if os.path.exists(latest_path):
        with open(latest_path, 'r') as f:
            return json.load(f)['board']
    return None

def push_update(board, message=''):
    """Push a full board update to the browser."""
    payload = {
        'type': 'full_board',
        'board': board,
        'message': message
    }
    r = requests.post(f'{SERVER}/api/push', json=payload, timeout=5)
    return r.json()

def find_card(board, title):
    """Find a card by title (fuzzy). Returns (list_obj, card_obj) or None."""
    title_lower = title.lower()
    for lst in board['lists']:
        for card in lst['cards']:
            if title_lower in card['title'].lower():
                return lst, card
    return None

def find_list(board, name):
    """Find a list by name (fuzzy)."""
    name_lower = name.lower()
    for lst in board['lists']:
        if name_lower in lst['name'].lower():
            return lst
    return None

def cmd_status(args):
    r = requests.get(f'{SERVER}/api/status', timeout=5)
    print(r.text)

def cmd_add_card(args):
    board = get_latest_board()
    if not board:
        print("❌ No snapshot available. Ask user to click 📸 Snapshot first.")
        return
    
    lst = find_list(board, args.list)
    if not lst:
        print(f"❌ List '{args.list}' not found. Available: {[l['name'] for l in board['lists']]}")
        return
    
    card = {
        'id': f'card_push_{int(__import__("time").time())}',
        'title': args.title,
        'labels': [{'color': args.label, 'title': args.label}] if args.label else [],
        'attachments': 0,
        'cover_url': None,
        'url': None
    }
    lst['cards'].append(card)
    board['total_cards'] = sum(len(l['cards']) for l in board['lists'])
    
    result = push_update(board, f'Added card "{args.title}" to {lst["name"]}')
    print(f"✅ {result.get('message', 'Done')}: added '{args.title}' to '{lst['name']}'")

def cmd_move_card(args):
    board = get_latest_board()
    if not board:
        print("❌ No snapshot available.")
        return
    
    found = find_card(board, args.title)
    if not found:
        print(f"❌ Card '{args.title}' not found.")
        return
    
    old_list, card = found
    target_list = find_list(board, args.to)
    if not target_list:
        print(f"❌ List '{args.to}' not found.")
        return
    
    old_list['cards'] = [c for c in old_list['cards'] if c['id'] != card['id']]
    target_list['cards'].append(card)
    
    result = push_update(board, f'Moved "{card["title"]}" from {old_list["name"]} to {target_list["name"]}')
    print(f"✅ {result.get('message', 'Done')}: moved '{card['title']}' → '{target_list['name']}'")

def cmd_rename_card(args):
    board = get_latest_board()
    if not board:
        print("❌ No snapshot available.")
        return
    
    found = find_card(board, args.old_title)
    if not found:
        print(f"❌ Card '{args.old_title}' not found.")
        return
    
    _, card = found
    old_name = card['title']
    card['title'] = args.new_title
    
    result = push_update(board, f'Renamed "{old_name}" → "{args.new_title}"')
    print(f"✅ {result.get('message', 'Done')}: renamed '{old_name}' → '{args.new_title}'")

def cmd_delete_card(args):
    board = get_latest_board()
    if not board:
        print("❌ No snapshot available.")
        return
    
    found = find_card(board, args.title)
    if not found:
        print(f"❌ Card '{args.title}' not found.")
        return
    
    lst, card = found
    lst['cards'] = [c for c in lst['cards'] if c['id'] != card['id']]
    board['total_cards'] = sum(len(l['cards']) for l in board['lists'])
    
    result = push_update(board, f'Deleted card "{card["title"]}"')
    print(f"✅ {result.get('message', 'Done')}: deleted '{card['title']}'")

def cmd_add_list(args):
    board = get_latest_board()
    if not board:
        print("❌ No snapshot available.")
        return
    
    if find_list(board, args.name):
        print(f"❌ List '{args.name}' already exists.")
        return
    
    board['lists'].append({'name': args.name, 'cards': []})
    board['total_lists'] = len(board['lists'])
    
    result = push_update(board, f'Added list "{args.name}"')
    print(f"✅ {result.get('message', 'Done')}: added list '{args.name}'")

def cmd_rename_list(args):
    board = get_latest_board()
    if not board:
        print("❌ No snapshot available.")
        return
    
    lst = find_list(board, args.old_name)
    if not lst:
        print(f"❌ List '{args.old_name}' not found.")
        return
    
    old_name = lst['name']
    lst['name'] = args.new_name
    
    result = push_update(board, f'Renamed list "{old_name}" → "{args.new_name}"')
    print(f"✅ {result.get('message', 'Done')}: renamed list '{old_name}' → '{args.new_name}'")

def cmd_full_board(args):
    with open(args.json_file, 'r') as f:
        board = json.load(f)
    result = push_update(board, args.message or 'Full board update')
    print(f"✅ {result.get('message', 'Done')}")

if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='Push updates to MyTrello board')
    sub = parser.add_subparsers(dest='command')
    
    sub.add_parser('status', help='Show current board status')
    
    p_add = sub.add_parser('add-card', help='Add a card to a list')
    p_add.add_argument('list', help='List name')
    p_add.add_argument('title', help='Card title')
    p_add.add_argument('--label', help='Label color (red/orange/yellow/green/blue/purple/pink/sky/black)')
    
    p_move = sub.add_parser('move-card', help='Move a card to another list')
    p_move.add_argument('title', help='Card title (fuzzy match)')
    p_move.add_argument('--to', required=True, help='Target list name')
    
    p_rename = sub.add_parser('rename-card', help='Rename a card')
    p_rename.add_argument('old_title', help='Current title (fuzzy match)')
    p_rename.add_argument('new_title', help='New title')
    
    p_del = sub.add_parser('delete-card', help='Delete a card')
    p_del.add_argument('title', help='Card title (fuzzy match)')
    
    p_addlist = sub.add_parser('add-list', help='Add a new list')
    p_addlist.add_argument('name', help='List name')
    
    p_renamelist = sub.add_parser('rename-list', help='Rename a list')
    p_renamelist.add_argument('old_name', help='Current name (fuzzy match)')
    p_renamelist.add_argument('new_name', help='New name')
    
    p_full = sub.add_parser('full-board', help='Push a full board JSON file')
    p_full.add_argument('json_file', help='Path to board JSON file')
    p_full.add_argument('--message', help='Update message')
    
    args = parser.parse_args()
    
    cmds = {
        'status': cmd_status,
        'add-card': cmd_add_card,
        'move-card': cmd_move_card,
        'rename-card': cmd_rename_card,
        'delete-card': cmd_delete_card,
        'add-list': cmd_add_list,
        'rename-list': cmd_rename_list,
        'full-board': cmd_full_board,
    }
    
    if args.command in cmds:
        cmds[args.command](args)
    else:
        parser.print_help()