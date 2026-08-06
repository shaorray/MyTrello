#!/usr/bin/env python3
"""
Extract board structure from a saved Trello HTML page.
Outputs clean JSON or text summary — only lists, cards, labels, attachments.
Usage:
  python3 extract_trello.py <saved.html> [--json|--text]
"""
import re, json, sys, argparse
from html import unescape

def extract_board(html_content):
    """Parse a Trello saved HTML page and return a clean board dict."""
    
    # Board name
    name_m = re.search(r'data-testid="board-name-input"[^>]*value="([^"]+)"', html_content)
    board_name = unescape(name_m.group(1)) if name_m else 'Unknown Board'
    
    # Board background color
    bg_m = re.search(r'--dynamic-background:\s*([^;]+);', html_content)
    bg_color = bg_m.group(1).strip() if bg_m else None
    
    # Split by list-wrapper
    list_blocks = re.split(r'data-testid="list-wrapper"', html_content)[1:]
    
    lists = []
    for block in list_blocks:
        # List name
        name_m = re.search(r'data-testid="list-name"[^>]*>.*?<span[^>]*>([^<]+)</span>', block, re.DOTALL)
        list_name = unescape(name_m.group(1).strip()) if name_m else '???'
        
        # Card count from header
        count_m = re.search(r'data-testid="list-header".*?<div role="presentation"><span>(\d+)</span>', block, re.DOTALL)
        card_count = int(count_m.group(1)) if count_m else 0
        
        # Cards
        card_splits = re.split(r'data-testid="trello-card"', block)[1:]
        cards = []
        for cs in card_splits:
            # Card name
            name_m = re.search(r'data-testid="card-name"[^>]*>([^<]+)</a>', cs)
            if not name_m:
                continue
            card_name = unescape(name_m.group(1).strip())
            
            # Card ID from data attribute
            id_m = re.search(r'data-card-id="([^"]+)"', cs)
            card_id = id_m.group(1) if id_m else None
            
            # Labels — extract color + title
            labels = []
            for label_m in re.finditer(
                r'data-testid="compact-card-label"[^>]*aria-label="Color:\s*([^,]+),\s*title:\s*"([^"]*)"[^>]*>([^<]*)</button>',
                cs[:3000]
            ):
                color = label_m.group(1).strip()
                title = unescape(label_m.group(2).strip())
                # Sometimes the text content is the title
                text_content = unescape(label_m.group(3).strip())
                labels.append({
                    'color': color,
                    'title': title or text_content or color
                })
            
            # Attachment count
            attach_m = re.search(r'data-testid="card-attachments-count".*?>(\d+)</span>', cs, re.DOTALL)
            attachments = int(attach_m.group(1)) if attach_m else 0
            
            # Card cover image
            cover_m = re.search(r'data-testid="card-front-cover".*?background-image:\s*url\("([^"]+)"\)', cs)
            cover_url = cover_m.group(1) if cover_m else None
            
            # Card URL
            url_m = re.search(r'href="(https://trello.com/c/[^"]+)"[^>]*data-testid="card-name"', cs)
            card_url = url_m.group(1) if url_m else None
            
            cards.append({
                'id': card_id,
                'title': card_name,
                'labels': labels,
                'attachments': attachments,
                'cover_url': cover_url,
                'url': card_url
            })
        
        lists.append({
            'name': list_name,
            'card_count': card_count,
            'cards': cards
        })
    
    return {
        'board_name': board_name,
        'background': bg_color,
        'total_lists': len(lists),
        'total_cards': sum(len(l['cards']) for l in lists),
        'lists': lists
    }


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
    
    with open(args.html_file, 'r', encoding='utf-8') as f:
        html_content = f.read()
    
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