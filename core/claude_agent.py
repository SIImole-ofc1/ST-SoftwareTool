"""Claude inside ST: a conversation where Claude can see and control this computer.

The agent loop runs here, in ST (plain Claude API through the official `anthropic` SDK):
each turn is streamed; when Claude asks for tools, ST runs them on this computer and sends
the results back, until Claude answers.

Tools:
- the computer toolset (computer_toolset_20260801): screenshots, mouse, keyboard;
- ST's own: open / quit apps, open websites and files, run a command, list and run the
  user's automations (core/automation.py).

The user decides how much needs approval (ASK_RISKY by default): looking (screenshots,
zoom, the cursor, scrolling, moving the mouse) and opening apps / websites / files run
freely; clicks, typing, keys, commands, quitting apps and automations ask first.

`host` is the app side (ui/claude_view.py): it takes screenshots, maps coordinates, asks for
approval and shows progress — on the UI thread, while this runs on a worker thread.
"""
from __future__ import annotations

import json
import sys
from typing import Callable, List, Optional, Tuple

from core import automation as auto

MODEL = 'claude-opus-5-5'
# Refusal fallback (server side, by refusal category) and readable progress notes between
# tool calls: both betas, on the beta Messages endpoint
BETAS = ['server-side-fallback-2026-07-01', 'thinking-display-updates-2026-08-18']
MAX_TOKENS = 32000
EFFORT = 'medium'

ASK_ALL, ASK_RISKY, ASK_NONE = 'all', 'risky', 'none'

COMPUTER = {
    'screenshot', 'zoom', 'left_click', 'right_click', 'middle_click', 'double_click',
    'triple_click', 'left_click_drag', 'mouse_move', 'left_mouse_down', 'left_mouse_up',
    'cursor_position', 'scroll', 'type', 'key', 'hold_key', 'wait',
}
SAFE_COMPUTER = {'screenshot', 'zoom', 'cursor_position', 'mouse_move', 'scroll', 'wait'}
SAFE_TOOLS = {'open_app', 'open_url', 'open_path', 'list_automations'}
HALT = 'Not executed: an earlier computer action in this turn failed.'


def _tool(name: str, description: str, props: dict, required: List[str]) -> dict:
    return {'name': name, 'description': description, 'eager_input_streaming': True,
            'input_schema': {'type': 'object', 'properties': props, 'required': required}}


_STR = {'type': 'string'}
TOOLS = [
    {'type': 'computer_toolset_20260801'},
    _tool('open_app', 'Open an app on this computer by name (e.g. "Safari", "Notes", "Terminal" on '
          'macOS; "notepad", "wt" on Windows) or by its path. Prefer this over clicking icons.',
          {'app': _STR}, ['app']),
    _tool('quit_app', 'Ask an app to quit by name (it may ask the user to save first).',
          {'app': _STR}, ['app']),
    _tool('open_url', 'Open a website in the default browser.', {'url': _STR}, ['url']),
    _tool('open_path', 'Open a file or folder with its default app (Finder / Explorer).',
          {'path': _STR}, ['path']),
    _tool('run_command', 'Run a shell command on this computer (zsh on macOS, cmd on Windows) '
          'and get its output. Waits up to 2 minutes.', {'command': _STR}, ['command']),
    _tool('list_automations', "List the user's one-click automations from ST's Automation tab.",
          {}, []),
    _tool('run_automation', "Run one of the user's automations by its exact name.",
          {'name': _STR}, ['name']),
]


def system_prompt(os_name: str) -> str:
    keys = ('Use cmd for shortcuts (cmd+c, cmd+space for Spotlight).' if os_name == 'macOS'
            else 'Use ctrl for shortcuts; super is the Windows key.')
    return (
        f'You are Claude, built into ST-SoftwareTool, an app on the user\'s {os_name} computer. '
        'The user talks to you by typing or by voice, and your answers may be read aloud: keep '
        'them short and natural (one to three sentences) unless they ask for detail, and avoid '
        'tables and long lists.\n\n'
        'You can see and control this real computer. Prefer the direct tools (open_app, '
        'open_url, open_path, run_command, run_automation) over clicking through the screen. '
        'Use the computer tools when you need to see the screen or interact with an app. Take '
        'a screenshot before acting on the screen, and end each group of actions with a '
        f'screenshot so you can verify the result before continuing. {keys}\n\n'
        'This is the user\'s own computer with their real files: never delete or overwrite '
        'anything, send messages, buy things or change security settings unless the user asked '
        'for exactly that. ST asks the user to approve risky actions; if they decline, do not '
        'retry the same action — ask what they would like instead. If something needs a '
        'permission (Accessibility, Screen Recording), say which one and where to turn it on.'
    )


NO_CREDITS = ('Your Anthropic account has no API credits, so Claude cannot answer yet. Add '
              'credits at console.anthropic.com › Plans & Billing. (A Claude.ai subscription '
              'does not pay for apps like ST; Claude Max, Ultra and Team plans include monthly '
              'API credits you can claim in Claude.ai › Settings › Billing.)')


def api_error_text(exc) -> str:
    """A refused request, in words: the API's own message instead of the raw error dump."""
    body = getattr(exc, 'body', None)
    message = ''
    if isinstance(body, dict):
        err = body.get('error') if isinstance(body.get('error'), dict) else body
        message = str(err.get('message', '')) if isinstance(err, dict) else ''
    if not message:
        message = str(getattr(exc, 'message', '') or exc)
    if 'credit balance' in message.lower():
        return NO_CREDITS
    status = getattr(exc, 'status_code', '')
    if status == 529 or 'overloaded' in message.lower():
        return 'Claude is very busy right now — please try again in a minute.'
    return f'Claude could not answer ({status}): {message}'


def needs_approval(mode: str, name: str) -> bool:
    if mode == ASK_NONE:
        return False
    if mode == ASK_ALL:
        return True
    return name not in SAFE_COMPUTER and name not in SAFE_TOOLS


def describe_action(name: str, args: dict) -> str:
    """Words for the approval question and the chat's activity line."""
    def at(key='coordinate'):
        c = args.get(key)
        return f' at {c[0]}, {c[1]}' if isinstance(c, (list, tuple)) and len(c) == 2 else ''
    if name == 'screenshot':
        return 'Look at the screen'
    if name == 'zoom':
        return 'Look closer at part of the screen'
    if name in ('left_click', 'right_click', 'middle_click', 'double_click', 'triple_click'):
        word = name.replace('_', ' ').replace('left click', 'click').capitalize()
        mods = f' (holding {args["text"]})' if args.get('text') else ''
        return f'{word}{at()}{mods}'
    if name == 'left_click_drag':
        return f'Drag{at("start_coordinate")} to{at()}'
    if name == 'mouse_move':
        return f'Move the mouse{at()}'
    if name in ('left_mouse_down', 'left_mouse_up'):
        return 'Press the mouse button' if name.endswith('down') else 'Release the mouse button'
    if name == 'cursor_position':
        return 'Check where the mouse is'
    if name == 'scroll':
        return f'Scroll {args.get("scroll_direction", "down")}{at()}'
    if name == 'type':
        text = str(args.get('text', ''))
        return f'Type "{text[:80]}{"…" if len(text) > 80 else ""}"'
    if name == 'key':
        rep = int(args.get('repeat', 1) or 1)
        return f'Press {args.get("text", "")}' + (f' {rep} times' if rep > 1 else '')
    if name == 'hold_key':
        return f'Hold {args.get("text", "")} for {args.get("duration", 0)} s'
    if name == 'wait':
        return f'Wait {args.get("duration", 1)} s'
    if name == 'open_app':
        return f'Open {args.get("app", "")}'
    if name == 'quit_app':
        return f'Quit {args.get("app", "")}'
    if name == 'open_url':
        return f'Open {args.get("url", "")}'
    if name == 'open_path':
        return f'Open {args.get("path", "")}'
    if name == 'run_command':
        return f'Run the command: {args.get("command", "")}'
    if name == 'list_automations':
        return 'Look at your automations'
    if name == 'run_automation':
        return f'Run your automation "{args.get("name", "")}"'
    return name


def _valid(name: str, args) -> bool:
    """Eager input streaming: the server no longer validates tool input, so check it here."""
    if not isinstance(args, dict):
        return False
    need = {'open_app': 'app', 'quit_app': 'app', 'open_url': 'url', 'open_path': 'path',
            'run_command': 'command', 'run_automation': 'name'}.get(name)
    return need is None or isinstance(args.get(need), str)


class ClaudeAgent:
    def __init__(self, client, host, mode: str = ASK_RISKY):
        self.client = client
        self.host = host
        self.mode = mode
        self.messages: List = []
        self._stop = False
        self._allow_all = False

    def stop(self) -> None:
        self._stop = True

    def reset(self) -> None:
        self.messages = []

    # ── one user turn ─────────────────────────────────────────────────────────

    def ask(self, text: str) -> str:
        """Send the user's message; run tools until Claude answers. Returns the answer."""
        import anthropic
        self._stop = False
        self._allow_all = False
        self.messages.append({'role': 'user', 'content': text})
        answer = ''
        bad_json = 0
        while not self._stop:
            try:
                response = self._stream_turn()
            except ValueError:                 # tool input JSON the SDK could not parse
                bad_json += 1
                if bad_json > 2:
                    raise
                continue
            except anthropic.AuthenticationError:
                self.host.emit_event('error', 'Your Claude API key was not accepted — check it in the '
                                         'Claude tab (⋯ › Change API key).')
                self._drop_last_user()
                return ''
            except anthropic.PermissionDeniedError:
                self.host.emit_event('error', 'This API key is not allowed to use Claude — check your '
                                         'account at console.anthropic.com.')
                self._drop_last_user()
                return ''
            except anthropic.RateLimitError:
                self.host.emit_event('error', 'Claude is busy or your usage limit is reached — try '
                                         'again in a minute.')
                self._drop_last_user()
                return ''
            except anthropic.APIConnectionError:
                self.host.emit_event('error', 'No connection to Claude — check your internet.')
                self._drop_last_user()
                return ''
            except anthropic.APIStatusError as exc:
                self.host.emit_event('error', api_error_text(exc))
                self._drop_last_user()
                return ''
            if response is None:               # stopped while it was writing
                break
            bad_json = 0
            self.messages.append({'role': 'assistant', 'content': response.content})
            answer = ''.join(b.text for b in response.content if b.type == 'text')
            if response.stop_reason == 'pause_turn':
                continue
            if response.stop_reason == 'refusal':
                self.host.emit_event('error', 'Claude declined to do this.')
                break
            uses = [b for b in response.content if b.type == 'tool_use']
            if not uses:
                break
            if response.stop_reason == 'max_tokens':
                self.host.emit_event('error', 'The answer got too long and was cut off.')
                break
            self.messages.append({'role': 'user', 'content': self._run_tools(uses)})
        return answer

    def _drop_last_user(self) -> None:
        """A failed request: forget the message so the conversation stays valid."""
        if self.messages and self.messages[-1].get('role') == 'user' \
                and isinstance(self.messages[-1].get('content'), str):
            self.messages.pop()

    def _stream_turn(self):
        with self.client.beta.messages.stream(
            model=MODEL,
            max_tokens=MAX_TOKENS,
            betas=BETAS,
            fallbacks='default',
            thinking={'type': 'adaptive', 'display': 'updates'},
            output_config={'effort': EFFORT},
            cache_control={'type': 'ephemeral'},
            system=system_prompt(self.host.os_name),
            tools=TOOLS,
            messages=self.messages,
        ) as stream:
            for event in stream:
                if self._stop:
                    return None
                if event.type == 'content_block_delta':
                    kind = getattr(event.delta, 'type', '')
                    if kind == 'text_delta':
                        self.host.emit_event('text', event.delta.text)
                    elif kind == 'thinking_delta' and event.delta.thinking:
                        self.host.emit_event('note', event.delta.thinking)
                elif event.type == 'content_block_start':
                    if getattr(event.content_block, 'type', '') == 'text':
                        self.host.emit_event('text_start', '')
            return stream.get_final_message()

    # ── tools ─────────────────────────────────────────────────────────────────

    def _approve(self, name: str, args: dict) -> bool:
        if self._allow_all or not needs_approval(self.mode, name):
            return True
        answer = self.host.approve(describe_action(name, args))
        if answer == 'allow_all':
            self._allow_all = True
        return answer in ('allow', 'allow_all')

    def _run_tools(self, uses) -> List[dict]:
        results = []
        computer_failed = False
        for block in uses:
            name, args = block.name, block.input
            is_computer = name in COMPUTER
            result = {'type': 'tool_result', 'tool_use_id': block.id}
            if is_computer:
                result['toolset_name'] = 'computer'
            if self._stop:
                result.update(is_error=True, content='Stopped by the user.')
                results.append(result)
                continue
            if is_computer and computer_failed:
                result.update(is_error=True, content=HALT)
                results.append(result)
                continue
            if not _valid(name, args):
                result.update(is_error=True,
                              content=json.dumps({'INVALID_JSON': json.dumps(args, default=str)}))
                computer_failed = computer_failed or is_computer
                results.append(result)
                continue
            self.host.emit_event('action', describe_action(name, args))
            if not self._approve(name, args):
                result.update(is_error=True, content='The user declined this action.')
                computer_failed = computer_failed or is_computer
                self.host.emit_event('declined', describe_action(name, args))
                results.append(result)
                continue
            try:
                ok, content = (self._computer(name, args) if is_computer
                               else self._st_tool(name, args))
            except Exception as exc:
                ok, content = False, f'Error: {exc}'
            if not ok:
                computer_failed = computer_failed or is_computer
                result['is_error'] = True
            result['content'] = content
            results.append(result)
        return results

    def _xy(self, args: dict, key: str = 'coordinate') -> Tuple[Optional[float], Optional[float]]:
        c = args.get(key)
        if isinstance(c, (list, tuple)) and len(c) == 2:
            return self.host.to_screen(float(c[0]), float(c[1]))
        return None, None

    def _computer(self, name: str, args: dict):
        """Do one computer toolset action. Returns (ok, tool_result content)."""
        ok_text = [{'type': 'text', 'text': 'OK'}]
        if name == 'screenshot':
            image = self.host.screenshot()
            if image is None:
                return False, 'Error: could not take a screenshot (on macOS allow ST in System ' \
                              'Settings › Privacy & Security › Screen Recording).'
            return True, [image]
        if name == 'zoom':
            region = args.get('region')
            if not (isinstance(region, (list, tuple)) and len(region) == 4):
                return False, 'Error: region must be [x0, y0, x1, y1]'
            image = self.host.zoom([float(v) for v in region])
            return (True, [image]) if image else (False, 'Error: could not zoom')
        if name == 'cursor_position':
            x, y = self.host.from_screen(*auto.cursor_position())
            return True, [{'type': 'text', 'text': f'X={int(x)}, Y={int(y)}'}]
        if name == 'wait':
            if not self.host.sleep(min(300.0, float(args.get('duration', 1)))):
                return False, 'Stopped by the user.'
            return True, ok_text
        if name == 'type':
            ok, msg = auto.type_text(str(args.get('text', '')))
        elif name == 'key':
            ok, msg = auto.press_combo(str(args.get('text', '')), 'tap',
                                       max(1, min(100, int(args.get('repeat', 1) or 1))))
        elif name == 'hold_key':
            combo = str(args.get('text', ''))
            ok, msg = auto.press_combo(combo, 'down')
            if ok:
                self.host.sleep(min(300.0, float(args.get('duration', 1))))
                ok, msg = auto.press_combo(combo, 'up')
        elif name == 'scroll':
            x, y = self._xy(args)
            ok, msg = auto.scroll(str(args.get('scroll_direction', 'down')),
                                  int(args.get('scroll_amount', 3) or 3), x, y,
                                  str(args.get('text', '') or ''))
        elif name == 'mouse_move':
            x, y = self._xy(args)
            ok, msg = auto.mouse('move', x, y) if x is not None else (False, 'Error: no coordinate')
        elif name in ('left_mouse_down', 'left_mouse_up'):
            ok, msg = auto.mouse('down' if name.endswith('down') else 'up')
        elif name == 'left_click_drag':
            sx, sy = self._xy(args, 'start_coordinate')
            ex, ey = self._xy(args)
            if sx is None or ex is None:
                return False, 'Error: drag needs start_coordinate and coordinate'
            ok, msg = auto.mouse('drag', sx, sy, to=(ex, ey), modifiers=str(args.get('text', '') or ''))
        else:   # the clicks
            x, y = self._xy(args)
            button = {'right_click': 'right', 'middle_click': 'middle'}.get(name, 'left')
            clicks = {'double_click': 2, 'triple_click': 3}.get(name, 1)
            ok, msg = auto.mouse('click', x, y, clicks=clicks, button=button,
                                 modifiers=str(args.get('text', '') or ''))
        return (True, ok_text) if ok else (False, f'Error: {msg}')

    def _st_tool(self, name: str, args: dict):
        if name == 'open_app':
            ok, msg = auto.run_step({'type': 'open_app', 'app': args['app']})
        elif name == 'quit_app':
            ok, msg = auto.run_step({'type': 'quit_app', 'app': args['app']})
        elif name == 'open_url':
            ok, msg = auto.run_step({'type': 'open_url', 'url': args['url']})
        elif name == 'open_path':
            ok, msg = auto.run_step({'type': 'open_path', 'path': args['path']})
        elif name == 'run_command':
            ok, msg = self.host.run_command(args['command'])
        elif name == 'list_automations':
            names = self.host.automation_names()
            ok, msg = True, ('The user has these automations: ' + ', '.join(names)
                             if names else 'The user has no automations yet.')
        elif name == 'run_automation':
            ok, msg = self.host.run_automation(args['name'])
        else:
            ok, msg = False, f'Unknown tool {name}'
        return ok, msg if ok else f'Error: {msg}'


def os_name() -> str:
    return 'macOS' if sys.platform == 'darwin' else 'Windows' if sys.platform == 'win32' else 'Linux'
