#!/usr/bin/env python3
"""
MyTrello LLM Bridge — built-in AI worker that makes agents respond from the UI.

Watches snapshots/triggers.json for pending triggers (task_assigned,
comment_mention, chat). For each pending trigger it calls a configured LLM
with the card content + agent instruction template, then:

  1. Posts the LLM's reply onto the card as a comment from that agent
     (the browser sees it within ~3s via the existing /api/pull loop),
  2. Appends a provenance event to snapshots/events.jsonl,
  3. Acknowledges the trigger (or marks it failed if the LLM call errored).

LLM providers — any OpenAI-compatible chat/completions endpoint:
  1. Remote API   — set MYTRELLO_LLM_BASE_URL (+ MYTRELLO_LLM_API_KEY,
                    MYTRELLO_LLM_MODEL). Works with DeepSeek, OpenAI,
                    OpenRouter, vLLM, ... (all speak the same wire format).
  2. Local Ollama  — fallback when no base URL is set: uses
                    http://localhost:11434/v1 with no key. Model defaults
                    to 'llama3' unless MYTRELLO_LLM_MODEL is set.

Env vars:
  MYTRELLO_LLM_BASE_URL      OpenAI-compatible base URL, e.g. https://api.deepseek.com/v1
  MYTRELLO_LLM_API_KEY       bearer key (optional for Ollama / local servers)
  MYTRELLO_LLM_MODEL         model name (default: deepseek-chat on remote, llama3 on Ollama)
  MYTRELLO_LLM_TIMEOUT       request timeout seconds (default 60)
  MYTRELLO_LLM_TEMPERATURE   sampling temperature (default 0.7)
  MYTRELLO_LLM_MAX_TOKENS    max output tokens (default 1024)
  MYTRELLO_LLM_DISABLE=1     disable the worker entirely (server keeps running)

Run standalone:  python3 llm_bridge.py --once        (process one pending trigger)
                 python3 llm_bridge.py               (loop forever, same as in-server)
"""
import json
import os
import sys
import time
import urllib.request
import urllib.error
from datetime import datetime

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SCRIPT_DIR)

from tracker import (  # noqa: E402
    save_snapshot, get_latest_snapshot, normalize_board,
    append_event, BoardLockedError,
)
from triggers import (  # noqa: E402
    load_triggers, ack_trigger, mark_failed,
)

POLL_INTERVAL_SECONDS = 2.0
DEFAULT_MAX_TOKENS = 1024
DEFAULT_TEMPERATURE = 0.7
DEFAULT_TIMEOUT = 60


class LLMBridgeError(Exception):
    """Raised when the LLM cannot be reached or returns something unusable."""


# ===== Config =====

def llm_config():
    """Resolve the LLM endpoint from environment variables.

    Returns a dict: {base_url, api_key, model, provider, enabled}.
    """
    base_url = os.environ.get('MYTRELLO_LLM_BASE_URL', '').strip().rstrip('/')
    api_key = os.environ.get('MYTRELLO_LLM_API_KEY', '').strip()
    model = os.environ.get('MYTRELLO_LLM_MODEL', '').strip()
    timeout = float(os.environ.get('MYTRELLO_LLM_TIMEOUT', DEFAULT_TIMEOUT))
    temperature = float(os.environ.get('MYTRELLO_LLM_TEMPERATURE', DEFAULT_TEMPERATURE))
    max_tokens = int(os.environ.get('MYTRELLO_LLM_MAX_TOKENS', DEFAULT_MAX_TOKENS))
    disabled = os.environ.get('MYTRELLO_LLM_DISABLE', '') == '1'

    if base_url:
        provider = 'openai-compatible'
        resolved_model = model or 'deepseek-chat'
    elif api_key:
        # Key set but no URL — assume the standard OpenAI endpoint.
        base_url = 'https://api.openai.com/v1'
        provider = 'openai'
        resolved_model = model or 'gpt-4o-mini'
    else:
        # Nothing configured — default to local Ollama (no key needed).
        base_url = 'http://localhost:11434/v1'
        provider = 'ollama'
        resolved_model = model or 'llama3'

    return {
        'base_url': base_url,
        'api_key': api_key,
        'model': resolved_model,
        'provider': provider,
        'enabled': not disabled,
        'timeout': timeout,
        'temperature': temperature,
        'max_tokens': max_tokens,
    }


def llm_config_summary():
    """Human-readable one-liner for server startup logs / /api/llm/status."""
    cfg = llm_config()
    if not cfg['enabled']:
        return {'enabled': False, 'provider': 'disabled', 'detail': 'MYTRELLO_LLM_DISABLE=1'}
    if cfg['provider'] == 'ollama':
        detail = (f"Ollama @ {cfg['base_url']} (model: {cfg['model']}) — "
                  "set MYTRELLO_LLM_BASE_URL/MYTRELLO_LLM_API_KEY to use a remote API")
    else:
        detail = f"{cfg['provider']} @ {cfg['base_url']} (model: {cfg['model']})"
    return {
        'enabled': True,
        'provider': cfg['provider'],
        'base_url': cfg['base_url'],
        'model': cfg['model'],
        'detail': detail,
    }


# ===== LLM call (OpenAI-compatible chat/completions) =====

def call_llm(system_prompt, user_prompt, cfg=None):
    """Call the configured LLM and return the reply text.

    Raises LLMBridgeError with a human-readable message on any failure.
    """
    cfg = cfg or llm_config()
    if not cfg['enabled']:
        raise LLMBridgeError('LLM bridge is disabled (MYTRELLO_LLM_DISABLE=1)')

    url = cfg['base_url'] + '/chat/completions'
    payload = {
        'model': cfg['model'],
        'messages': [
            {'role': 'system', 'content': system_prompt},
            {'role': 'user', 'content': user_prompt},
        ],
        'temperature': cfg['temperature'],
        'max_tokens': cfg['max_tokens'],
    }
    body = json.dumps(payload).encode('utf-8')
    headers = {'Content-Type': 'application/json'}
    if cfg.get('api_key'):
        headers['Authorization'] = 'Bearer ' + cfg['api_key']

    req = urllib.request.Request(url, data=body, headers=headers, method='POST')
    try:
        with urllib.request.urlopen(req, timeout=cfg['timeout']) as resp:
            data = json.loads(resp.read().decode('utf-8'))
    except urllib.error.HTTPError as e:
        detail = e.read().decode('utf-8', 'replace')[:300]
        raise LLMBridgeError(f"LLM API returned HTTP {e.code}: {detail}")
    except urllib.error.URLError as e:
        hint = ''
        if cfg['provider'] == 'ollama':
            hint = (" — is Ollama running? Try `ollama serve`, or set "
                    "MYTRELLO_LLM_BASE_URL + MYTRELLO_LLM_API_KEY for a remote API")
        raise LLMBridgeError(f"Could not reach LLM at {cfg['base_url']}: {e.reason}{hint}")
    except (json.JSONDecodeError, ValueError) as e:
        raise LLMBridgeError(f"Invalid response from LLM at {cfg['base_url']}: {e}")
    except Exception as e:
        raise LLMBridgeError(f"LLM call failed: {e}")

    try:
        text = data['choices'][0]['message']['content'].strip()
    except (KeyError, IndexError, TypeError, AttributeError):
        raise LLMBridgeError(
            f"Unexpected LLM response shape from {cfg['base_url']}: "
            f"{json.dumps(data)[:300]}")
    if not text:
        raise LLMBridgeError('LLM returned an empty reply.')
    return text


# ===== Prompt building =====

def _load_agent_templates():
    """Read agents.json → {agent_id: {name, instruction_template}}."""
    path = os.path.join(SCRIPT_DIR, 'agents.json')
    try:
        with open(path, 'r', encoding='utf-8') as f:
            agents = json.load(f)
        return {a.get('id'): a for a in agents if a.get('id')}
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def format_card(card, list_name=''):
    """Render a card as readable text for the LLM prompt."""
    lines = []
    lines.append(f"Title: {card.get('title', '?')}")
    if list_name:
        lines.append(f"List: {list_name}")
    if card.get('desc'):
        lines.append(f"Description: {card.get('desc')}")
    if card.get('priority'):
        lines.append(f"Priority: {card.get('priority')}")
    if card.get('due'):
        lines.append(f"Due: {card.get('due')}")
    labels = card.get('labels') or []
    if labels:
        lines.append(f"Labels: {', '.join(labels)}")
    checklists = card.get('checklists') or []
    for cl in checklists:
        items = cl.get('items') or []
        done = [i for i in items if i.get('done')]
        lines.append(f"Checklist '{cl.get('title', '')}': {len(done)}/{len(items)} done")
        for item in items:
            mark = 'x' if item.get('done') else ' '
            lines.append(f"  [{mark}] {item.get('text', '')}")
    comments = card.get('comments') or []
    if comments:
        lines.append("Recent comments:")
        for cm in comments[-5:]:
            who = cm.get('agent_id', '?')
            text = str(cm.get('text', ''))[:300]
            lines.append(f"  {who}: {text}")
    return '\n'.join(lines)


def build_assignment_prompt(trigger, card, list_name):
    """Build (system, user) prompts for a trigger.

    system = the agent's identity + instruction template from agents.json.
    user   = the human's message (instruction / @mention / chat text) plus
             the card context.
    """
    agent_id = trigger.get('agent_id', 'agent')
    templates = _load_agent_templates()
    agent = templates.get(agent_id, {})
    agent_name = agent.get('name') or agent_id
    template = agent.get('instruction_template') or (
        "Work on this card. Report progress via add_comment. "
        "Move to Done when complete.")

    trigger_type = trigger.get('trigger_type', 'automation')
    if trigger_type == 'chat':
        system = (
            f"You are '{agent_name}', an AI agent assigned to help with a "
            "kanban board card. The human sent you a direct message. "
            "Respond helpfully and concisely (a few sentences, no markdown "
            "headers). You can say what you will do, ask clarifying "
            "questions, or report status. Do NOT claim you performed actions "
            "you cannot perform; you can only reply here.\n\n"
            f"Your standing instructions: {template}"
        )
    elif trigger_type == 'comment_mention':
        system = (
            f"You are '{agent_name}', an AI agent mentioned on a kanban card. "
            "Respond to the mention helpfully and concisely (a few sentences, "
            "no markdown headers).\n\n"
            f"Your standing instructions: {template}"
        )
    else:  # task_assigned / automation
        system = (
            f"You are '{agent_name}', an AI agent that has just been assigned "
            "a card on a kanban board. Acknowledge the assignment and, if the "
            "task is clear, briefly state your plan. Ask clarifying questions "
            "if anything is ambiguous. Keep it concise (a few sentences, no "
            "markdown headers). You can only reply here — you cannot edit the "
            "board yourself.\n\n"
            f"Your standing instructions: {template}"
        )

    message = (trigger.get('message') or '').strip()
    user_parts = []
    if message:
        user_parts.append(f"Message from the human:\n{message}")
    user_parts.append("Card context:\n" + format_card(card, list_name))
    return system, '\n\n'.join(user_parts)


# ===== Board mutation (same path as MCP writes) =====

def _load_board():
    """Latest board from snapshots (latest.json pointer), normalized."""
    snap = get_latest_snapshot()
    if snap:
        return normalize_board(snap['board'])
    latest_path = os.path.join(SCRIPT_DIR, 'snapshots', 'latest.json')
    if os.path.exists(latest_path):
        try:
            with open(latest_path, 'r', encoding='utf-8') as f:
                return normalize_board(json.load(f)['board'])
        except (json.JSONDecodeError, KeyError):
            return None
    return None


def _find_card(board, card_id, card_title):
    """Locate (list_name, card) by id (exact) then title (exact, then fuzzy)."""
    if not board:
        return None
    lists = board.get('lists') or []
    t = (card_title or '').lower()
    # By id first
    if card_id:
        for lst in lists:
            for c in lst.get('cards') or []:
                if c.get('id') == card_id:
                    return lst.get('name', ''), c
    # By title: exact
    for lst in lists:
        for c in lst.get('cards') or []:
            if c.get('title', '').lower() == t:
                return lst.get('name', ''), c
    # By title: fuzzy
    for lst in lists:
        for c in lst.get('cards') or []:
            if t and t in c.get('title', '').lower():
                return lst.get('name', ''), c
    return None


def _save_board(board, agent_id):
    """Persist the board (latest.json + timestamped snapshot). save_snapshot
    takes the shared board lock internally, so we must NOT hold it here
    (flock treats separate fds as independent and would deadlock)."""
    try:
        save_snapshot(board, source_file='llm_bridge', author=agent_id)
        return True
    except (BoardLockedError, Exception):
        return False


def _push_card_update(list_name, card_title, fields, message):
    """Default push target: the sync server HTTP API (used standalone)."""
    payload = json.dumps({
        'type': 'card_update',
        'message': message,
        'board': {'lists': [{'name': list_name, 'cards': [{'title': card_title, **fields}]}]},
    }).encode('utf-8')
    req = urllib.request.Request(
        'http://localhost:8899/api/push', data=payload,
        headers={'Content-Type': 'application/json'}, method='POST')
    try:
        with urllib.request.urlopen(req, timeout=3) as resp:
            return json.loads(resp.read().decode())
    except Exception:
        return {'status': 'error'}


# ===== Trigger processing =====

def process_trigger(trigger, push_callback=None):
    """Handle one pending trigger: LLM call → comment on card → ack.

    Returns a short result string for logging. Never raises — failures are
    recorded on the trigger itself (status='failed', error=...).
    """
    agent_id = trigger.get('agent_id', '')
    trigger_id = trigger.get('id', '')
    if not agent_id:
        mark_failed(trigger_id, 'Trigger has no agent_id')
        return 'skip (no agent_id)'

    board = _load_board()
    found = _find_card(board, trigger.get('card_id', ''), trigger.get('card_title', '')) if board else None
    if not found:
        # Card may not exist yet in the latest snapshot (browser is source of
        # truth). Don't burn an LLM call — leave pending for retry later.
        return f"skip (card '{trigger.get('card_title', '?')}' not in latest board)"

    list_name, card = found
    try:
        system, user = build_assignment_prompt(trigger, card, list_name)
        reply = call_llm(system, user)
    except LLMBridgeError as e:
        mark_failed(trigger_id, str(e))
        print(f"   🤖 LLM bridge: trigger {trigger_id[:20]} failed — {e}")
        return f'failed: {e}'

    # Append the reply as a comment from the assigned agent.
    comments = card.get('comments') or []
    comments.append({'ts': datetime.now().isoformat(), 'agent_id': agent_id, 'text': reply})
    card['comments'] = comments

    saved = _save_board(board, agent_id)
    if not saved:
        mark_failed(trigger_id, 'Board lock busy — retry later')
        return 'failed (board lock busy)'

    try:
        append_event(agent_id, 'llm_reply', card_id=card.get('id'),
                     card_title=card.get('title'), list_name=list_name,
                     details={'trigger_id': trigger_id,
                              'trigger_type': trigger.get('trigger_type'),
                              'reply_len': len(reply)})
    except Exception:
        pass  # event log is best-effort

    # Push to the browser (in-process callback when running inside sync_server).
    push = push_callback or (lambda upd: _push_card_update(
        list_name, card.get('title'), {'comments': comments},
        f'🤖 {agent_id} replied on "{card.get("title")}"'))
    try:
        push({'type': 'card_update', 'message': f'🤖 {agent_id} replied',
              'board': {'lists': [{'name': list_name, 'cards': [
                  {'title': card.get('title'), 'comments': comments}]}]}})
    except Exception:
        pass  # push is best-effort; the snapshot already has the comment

    ack_trigger(trigger_id)
    print(f"   🤖 LLM bridge: {agent_id} replied on '{card.get('title')}' "
          f"({len(reply)} chars, trigger {trigger_id[:12]} acked)")
    return f'ok ({len(reply)} chars)'


def worker_loop(push_callback=None, poll_interval=POLL_INTERVAL_SECONDS, stop_event=None):
    """Poll triggers.json and process pending triggers forever (until stop)."""
    if not llm_config()['enabled']:
        print("   🤖 LLM bridge disabled (MYTRELLO_LLM_DISABLE=1) — agents won't auto-reply")
        return
    print(f"   🤖 LLM bridge running → {llm_config_summary()['detail']}")
    while stop_event is None or not stop_event.is_set():
        try:
            pending = [t for t in load_triggers() if t.get('status') == 'pending']
            if pending:
                # Oldest first.
                pending.sort(key=lambda t: t.get('created_at', ''))
                result = process_trigger(pending[0], push_callback=push_callback)
                if result.startswith('skip'):
                    # Card not found — wait a bit longer before retrying so
                    # we don't spin while the browser hasn't synced yet.
                    time.sleep(poll_interval * 3)
                    continue
        except Exception as e:
            print(f"   ⚠️  LLM bridge worker error: {e}")
        time.sleep(poll_interval)
    print("   🤖 LLM bridge worker stopped.")


# ===== Standalone CLI =====

def main():
    import argparse
    parser = argparse.ArgumentParser(description='MyTrello LLM bridge (standalone worker)')
    parser.add_argument('--once', action='store_true', help='Process one pending trigger, then exit')
    args = parser.parse_args()

    summary = llm_config_summary()
    print(f"🤖 LLM bridge config: {summary['detail']}")
    if not summary['enabled']:
        sys.exit(1)
    if args.once:
        pending = [t for t in load_triggers() if t.get('status') == 'pending']
        if not pending:
            print("   No pending triggers.")
            return
        pending.sort(key=lambda t: t.get('created_at', ''))
        print(f"   Processing trigger {pending[0]['id']} ...")
        result = process_trigger(pending[0])
        print(f"   Result: {result}")
        return
    worker_loop()


if __name__ == '__main__':
    main()
