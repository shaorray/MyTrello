#!/usr/bin/env python3
"""
Extract board structure from a saved Trello HTML page.
Outputs clean JSON or text summary — only lists, cards, labels, attachments.
Usage:
  python3 extract_trello.py <saved.html> [--json|--text]
"""
import json, sys, argparse, os
from html import unescape

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SCRIPT_DIR)
from tracker import extract_board  # single source of truth — avoid divergence


def to_text(board):
    """Compact text summary for LLM consumption."""
    lines = []
    lines.append(f"Board: {board['board_name']}")
    lines.append(f"Lists: {board['total_lists']} | Cards: {board['total_cards']}")
    lines.append("=" * 60)
    
    for lst in board['lists']:
        cards = lst['cards']
        header = f"\n📋 {lst['name']} ({len(cards)})"
        if len(cards) == 0:
            header += " — empty"
        lines.append(header)
        
        for card in cards:
            label_str = ''
            if card['labels']:
                label_str = ' [' + ', '.join(
                    f"{l['color']}:{l['title']}" for l in card['labels']
                ) + ']'
            
            attach_str = f" 📎{card['attachments']}" if card['attachments'] else ''
            lines.append(f"  • {card['title']}{label_str}{attach_str}")
    
    return '\n'.join(lines)


def to_json(board):
    """Clean JSON output."""
    return json.dumps(board, indent=2, ensure_ascii=False)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='Extract Trello board from saved HTML')
    parser.add_argument('html_file', help='Path to saved Trello HTML page')
    parser.add_argument('--json', action='store_true', help='Output JSON instead of text')
    parser.add_argument('--output', '-o', help='Write to file instead of stdout')
    args = parser.parse_args()
    
    if not os.path.isfile(args.html_file):
        print(f"❌ File not found: {args.html_file}", file=sys.stderr)
        sys.exit(1)
    try:
        with open(args.html_file, 'r', encoding='utf-8') as f:
            html_content = f.read()
    except OSError as e:
        print(f"❌ Failed to read file: {e}", file=sys.stderr)
        sys.exit(1)
    
    board = extract_board(html_content)
    
    if args.json:
        result = to_json(board)
    else:
        result = to_text(board)
    
    if args.output:
        with open(args.output, 'w', encoding='utf-8') as f:
            f.write(result)
        print(f"Written to {args.output}")
    else:
        print(result)