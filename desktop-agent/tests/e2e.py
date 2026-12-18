#!/usr/bin/env python3
"""End-to-end test of the desktop agent on the real GNOME session.

Runs the MCP server like Claude Code does and drives a fullscreen test window (target.py) on
each shared monitor, checking what the window received against what was asked:
click positions and counts, buttons, scrolling, typing (ASCII as keys with an input method on,
Vietnamese through the clipboard), key combinations, the clipboard, drag paths, zoom and batch.
Then it restarts the server to check that GNOME's remembered approval starts a new session
without a dialog.

    /usr/bin/python3 desktop-agent/tests/e2e.py [--monitor CONNECTOR] [--out DIR]

The first run shows GNOME's dialog: pick every monitor, turn on remote interaction and
"Remember", click Share. Each test window covers its monitor for about 20 seconds. Input is sent
only after a screenshot shows the test window in front; if GNOME opened it behind another
window, only a magenta part of it (or its thumbnail in the overview) is clicked. The clipboard's
text is put back at the end (other content, such as an image, is not kept). Screenshots of the
real screen are checked but never saved.
"""
import argparse
import base64
import io
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import threading
import time

from PIL import Image

HERE = os.path.dirname(os.path.abspath(__file__))
SERVER = os.path.join(HERE, '..', 'server', 'desktop_agent.py')
TARGET = os.path.join(HERE, 'target.py')
results = []


def check(name, ok, info=''):
    results.append(bool(ok))
    print(f'{"PASS" if ok else "FAIL"}  {name}' + (f'\n      {str(info)[:600]}' if not ok and info else ''), flush=True)
    return ok


class Mcp:
    def __init__(self, stderr_path):
        self.stderr = open(stderr_path, 'a', encoding='utf-8')
        self.proc = subprocess.Popen([sys.executable, SERVER], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=self.stderr, text=True, encoding='utf-8')
        self.next_id = 0
        self.responses = {}
        self.ready = threading.Condition()
        threading.Thread(target=self._read, daemon=True).start()
        self.request('initialize', {'protocolVersion': '2025-06-18', 'capabilities': {},
                                    'clientInfo': {'name': 'e2e', 'version': '1'}})
        self.proc.stdin.write(json.dumps({'jsonrpc': '2.0', 'method': 'notifications/initialized'}) + '\n')
        self.proc.stdin.flush()

    def _read(self):
        for line in self.proc.stdout:
            message = json.loads(line)
            with self.ready:
                self.responses[message.get('id')] = message
                self.ready.notify_all()

    def request(self, method, params=None, timeout=60):
        self.next_id += 1
        request_id = self.next_id
        self.proc.stdin.write(json.dumps({'jsonrpc': '2.0', 'id': request_id, 'method': method,
                                          'params': params or {}}) + '\n')
        self.proc.stdin.flush()
        with self.ready:
            if not self.ready.wait_for(lambda: request_id in self.responses, timeout):
                raise TimeoutError(f'{method} timed out')
            return self.responses.pop(request_id)['result']

    def call(self, name, args=None, timeout=60):
        return self.request('tools/call', {'name': name, 'arguments': args or {}}, timeout)

    def close(self):
        self.proc.stdin.close()
        try:
            self.proc.wait(10)
        except subprocess.TimeoutExpired:
            self.proc.kill()
        self.stderr.close()


def text_of(result):
    return ' '.join(c.get('text', '') for c in result.get('content', []) if c['type'] == 'text')


def image_of(result):
    images = [c for c in result.get('content', []) if c['type'] == 'image']
    return Image.open(io.BytesIO(base64.b64decode(images[-1]['data']))).convert('RGB') if images else None


def ime_state():
    """fcitx5's state as the user sees it: the last focused field's input method and on/off state,
    and the group's default input method. '' without fcitx5."""
    def call(method, *args):
        try:
            out = subprocess.run(['busctl', '--user', '--json=short', 'call', 'org.fcitx.Fcitx5', '/controller',
                                  'org.fcitx.Fcitx.Controller1', method, *args],
                                 capture_output=True, text=True, timeout=2).stdout
            return json.loads(out)['data'] if out else None
        except (OSError, ValueError, KeyError):
            return None

    state, current, group = call('State'), call('CurrentInputMethod'), call('CurrentInputMethodGroup')
    if not (state and current and group):
        return ''
    info = call('FullInputMethodGroupInfo', 's', group[0]) or ['', '?']
    return f'{current[0]} {"on" if state[0] == 2 else "off"}, default {info[1]}'


def magenta_spot(image):
    """The middle of the largest magenta area of a screenshot, or None: a pixel whose surroundings
    (8 px each way) are magenta too, so a click there is sure to land on the test window."""
    if image is None:
        return None
    width, height = image.size
    pixels = image.load()

    def is_magenta(x, y):
        r, g, b = pixels[x, y][:3]
        return r > 190 and g < 90 and b > 190

    inner = [(x, y) for y in range(8, height - 8, 4) for x in range(8, width - 8, 4)
             if all(is_magenta(x + dx, y + dy) for dx in (-8, 0, 8) for dy in (-8, 0, 8))]
    if not inner:
        return None
    mx = sorted(x for x, _ in inner)[len(inner) // 2]
    my = sorted(y for _, y in inner)[len(inner) // 2]
    return min(inner, key=lambda p: (p[0] - mx) ** 2 + (p[1] - my) ** 2)


def bring_to_front(mcp, name):
    """GNOME can open the test window behind the focused window (focus stealing prevention). Click
    a part of it that shows, or else its thumbnail in the Activities overview. Only pixels seen to
    be magenta are clicked, so no other window gets input."""
    for overview in (False, True):
        if overview:
            mcp.call('key', {'text': 'super'})
            time.sleep(1.2)
        spot = magenta_spot(image_of(mcp.call('screenshot', {'monitor': name})))
        if spot:
            mcp.call('left_click', {'coordinate': list(spot), 'monitor': name})
            time.sleep(1.2)
            return f'clicked its {"thumbnail" if overview else "visible part"} at {spot}'
        if overview:
            mcp.call('key', {'text': 'Escape'})
    return None


def magenta(image, x, y):
    r, g, b = image.getpixel((int(x), int(y)))
    return r > 190 and g < 90 and b > 190


class Target:
    """The fullscreen test window and its event log."""

    def __init__(self, connector, folder):
        self.log = os.path.join(folder, f'target-{connector}.jsonl')
        open(self.log, 'w').close()
        self.stderr = open(os.path.join(folder, f'target-{connector}.stderr'), 'w')
        self.proc = subprocess.Popen([sys.executable, TARGET, self.log, connector],
                                     stdout=subprocess.DEVNULL, stderr=self.stderr)
        self.seen = 0
        self.layout = self.wait(lambda e: e['kind'] == 'layout', 15)

    def events(self):
        with open(self.log, encoding='utf-8') as file:
            return [json.loads(line) for line in file if line.strip()]

    def wait(self, predicate, timeout=3):
        """The first new event matching predicate (events seen before are skipped)."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            events = self.events()
            for index in range(self.seen, len(events)):
                if predicate(events[index]):
                    self.seen = index + 1
                    return events[index]
            time.sleep(0.05)
        return None

    def mark(self):
        self.seen = len(self.events())

    def last_text(self, settle=0.6):
        time.sleep(settle)
        texts = [e['text'] for e in self.events() if e['kind'] == 'text']
        return texts[-1] if texts else ''

    def close(self):
        self.proc.terminate()
        try:
            self.proc.wait(5)
        except subprocess.TimeoutExpired:
            self.proc.kill()


def monitors_from(status):
    found = re.findall(r'#(\d+) (\S+)(?: \(primary\))?: (\d+)x(\d+) screenshots of a (\d+)x(\d+) screen', status)
    return [{'index': int(i), 'connector': c, 'image': (int(iw), int(ih)), 'logical': (int(lw), int(lh))}
            for i, c, iw, ih, lw, lh in found]


def run_monitor(mcp, monitor, folder):
    name = monitor['connector']
    iw, ih = monitor['image']
    lw, lh = monitor['logical']
    to_logical = lambda x, y: ((x + 0.5) * lw / iw, (y + 0.5) * lh / ih)  # noqa: E731
    to_image = lambda x, y: (int(x * iw / lw), int(y * ih / lh))  # noqa: E731
    near = lambda event, x, y, tolerance=2.5: (event is not None and abs(event['x'] - x) <= tolerance  # noqa: E731
                                               and abs(event['y'] - y) <= tolerance)
    print(f'--- {name}: {iw}x{ih} screenshots of {lw}x{lh}', flush=True)
    target = Target(name, folder)
    try:
        if not check(f'{name}: test window is fullscreen on the monitor', target.layout
                     and target.layout['window'] == [lw, lh], target.layout):
            return
        time.sleep(0.8)

        def covers(image):
            return image is not None and image.size == (iw, ih) and all(
                magenta(image, x, y) for x, y in [(iw * 0.5, ih * 0.6), (iw * 0.9, ih * 0.9), (iw * 0.2, ih * 0.85)])

        shot = mcp.call('screenshot', {'monitor': name})
        image = image_of(shot)
        if image is not None and not covers(image):
            how = bring_to_front(mcp, name)
            print(f'      the test window opened behind another window; {how or "could not bring it forward"}',
                  flush=True)
            shot = mcp.call('screenshot', {'monitor': name})
            image = image_of(shot)
        safe = covers(image)
        if image and safe:  # only the test window: never keep a picture of the user's screen
            image.save(os.path.join(folder, f'screenshot-{name}.jpg'))
        if not check(f'{name}: screenshot has the expected size and shows the test window', safe, text_of(shot)):
            print('      Stopping on this monitor: input could reach other windows.', flush=True)
            return

        # Pointer: positions, buttons, multi-clicks.
        point = (round(iw * 0.5), round(ih * 0.6))
        x, y = to_logical(*point)
        target.mark()
        mcp.call('left_click', {'coordinate': list(point), 'monitor': name})
        press = target.wait(lambda e: e['kind'] == 'press')
        check(f'{name}: left_click lands on the asked pixel', press and press['button'] == 1 and press['n'] == 1
              and near(press, x, y), f'expected ({x:.1f}, {y:.1f}), got {press}')
        time.sleep(0.5)  # not a double click with the next one
        target.mark()
        mcp.call('double_click', {'coordinate': list(point)})
        check(f'{name}: double_click is a double click', target.wait(lambda e: e['kind'] == 'press' and e['n'] == 2))
        time.sleep(0.5)
        target.mark()
        mcp.call('triple_click', {'coordinate': list(point)})
        check(f'{name}: triple_click is a triple click', target.wait(lambda e: e['kind'] == 'press' and e['n'] == 3))
        time.sleep(0.5)
        for tool, button in [('right_click', 3), ('middle_click', 2)]:
            target.mark()
            mcp.call(tool, {'coordinate': [point[0] - 40, point[1]]})
            check(f'{name}: {tool} sends button {button}', target.wait(
                lambda e, b=button: e['kind'] == 'press' and e['button'] == b))
        corner = (round(iw * 0.95), round(ih * 0.95))
        target.mark()
        mcp.call('left_click', {'coordinate': list(corner)})
        press = target.wait(lambda e: e['kind'] == 'press')
        check(f'{name}: click near the bottom-right corner is exact', near(press, *to_logical(*corner)), press)

        for direction in ['down', 'up', 'right', 'left']:
            target.mark()
            mcp.call('scroll', {'coordinate': list(point), 'scroll_direction': direction, 'scroll_amount': 2})
            event = target.wait(lambda e: e['kind'] == 'scroll')
            dx, dy = (event['dx'], event['dy']) if event else (0, 0)
            check(f'{name}: scroll {direction}', {'down': dy > 0, 'up': dy < 0, 'right': dx > 0, 'left': dx < 0}[direction],
                  event)

        # Keyboard: focus the entry, type ASCII as keys, Vietnamese through the clipboard.
        ex, ey, ew, eh = target.layout['entry']
        entry = to_image(ex + ew / 2, ey + eh / 2)
        mcp.call('left_click', {'coordinate': list(entry)})
        # Words a Vietnamese Telex input method would rewrite (dd -> đ, aa -> â, ] -> ư) must come through.
        ime_before = ime_state()
        ascii_text = 'Hello, World! address book seed dd aa ow uw [x] {y} ~ 123 @#$%^&*()_+'
        result = mcp.call('type', {'text': ascii_text})
        check(f'{name}: type ASCII as keys, untouched by the input method', target.last_text() == ascii_text
              and 'Typed' in text_of(result), f'{target.last_text()!r} / {text_of(result)}')
        check(f'{name}: the input method is back as it was ({ime_before or "none"})', ime_state() == ime_before)
        # The test window copies the ASCII text: typing through the clipboard must give it back.
        mcp.call('key', {'text': 'ctrl+a ctrl+c'})
        time.sleep(0.3)
        mcp.call('key', {'text': 'ctrl+a'})
        vietnamese = 'Xin chào Việt Nam — đặt hàng ✓'
        result = mcp.call('type', {'text': vietnamese})
        check(f'{name}: type Vietnamese through the clipboard', target.last_text() == vietnamese,
              f'{target.last_text()!r} / {text_of(result)}')
        mcp.call('key', {'text': 'BackSpace', 'repeat': 2})
        check(f'{name}: key with repeat', target.last_text() == vietnamese[:-2], repr(target.last_text()))
        target.mark()
        mcp.call('key', {'text': 'ctrl+a BackSpace'})
        check(f'{name}: key sequence ctrl+a BackSpace empties the field', target.last_text() == '')
        keys = [e for e in target.events()[target.seen:] if e['kind'] == 'key']
        check(f'{name}: ctrl+a arrives with the Control modifier', any(
            e['name'] == 'a' and e['state'] & 4 for e in keys), keys)
        mcp.call('key', {'text': 'ctrl+v'})
        check(f'{name}: typing through the clipboard gave back what it held', target.last_text() == ascii_text,
              repr(target.last_text()))

        clip = 'clipboard ✓ thử nghiệm'
        mcp.call('clipboard_write', {'text': clip})
        check(f'{name}: clipboard round trip', text_of(mcp.call('clipboard_read')) == clip)
        mcp.call('key', {'text': 'ctrl+a ctrl+v'})
        check(f'{name}: ctrl+v pastes clipboard_write\'s text', target.last_text() == clip, repr(target.last_text()))

        zoom = mcp.call('zoom', {'region': [max(0, entry[0] - 200), max(0, entry[1] - 40),
                                            min(iw, entry[0] + 200), min(ih, entry[1] + 40)]})
        zoomed = image_of(zoom)
        check(f'{name}: zoom returns a full-resolution crop', zoomed and zoomed.width >= 400, text_of(zoom))
        if zoomed:
            zoomed.save(os.path.join(folder, f'zoom-{name}.jpg'))

        start, end = (round(iw * 0.3), round(ih * 0.7)), (round(iw * 0.6), round(ih * 0.8))
        target.mark()
        before = target.seen
        mcp.call('left_click_drag', {'start_coordinate': list(start), 'coordinate': list(end)})
        press = target.wait(lambda e: e['kind'] == 'drag-begin')
        release = target.wait(lambda e: e['kind'] == 'drag-end')
        check(f'{name}: drag presses at the start and releases at the end',
              near(press, *to_logical(*start)) and near(release, *to_logical(*end), 3), f'{press} {release}')
        # Every point on the way lies on the line from start to end: no jump elsewhere with the button down.
        (sx, sy), (ex, ey) = to_logical(*start), to_logical(*end)
        length = math.hypot(ex - sx, ey - sy)

        def off_line(m):
            distance = abs((ex - sx) * (m['y'] - sy) - (ey - sy) * (m['x'] - sx)) / length
            inside = min(sx, ex) - 3 <= m['x'] <= max(sx, ex) + 3 and min(sy, ey) - 3 <= m['y'] <= max(sy, ey) + 3
            return distance > 3 or not inside

        moves = [e for e in target.events()[before:] if e['kind'] == 'drag-move']
        off = [m for m in moves if off_line(m)]
        check(f'{name}: drag moves straight from start to end', len(moves) >= 5 and not off,
              f'{len(moves)} moves, off the line: {off[:3]}')

        result = mcp.call('batch', {'actions': [
            {'action': 'left_click', 'coordinate': list(entry)},
            {'action': 'key', 'text': 'ctrl+a'},
            {'action': 'type', 'text': 'batch ok'},
        ], 'screenshot': True})
        check(f'{name}: batch runs in order and ends with a screenshot',
              target.last_text() == 'batch ok' and image_of(result) is not None and not result.get('isError'),
              text_of(result))
        result = mcp.call('batch', {'actions': [{'action': 'key', 'text': 'nosuchkey'}, {'action': 'type', 'text': 'x'}]})
        check(f'{name}: batch stops at the first failure', result.get('isError') and target.last_text() == 'batch ok',
              text_of(result))
        check(f'{name}: cursor_position reports the last pointer spot', name in text_of(mcp.call('cursor_position')))
        result = mcp.call('left_click', {'coordinate': [iw + 5, 10]})
        check(f'{name}: a coordinate outside the screenshot is refused', result.get('isError'), text_of(result))
    finally:
        target.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--monitor', action='append', help='connector to test on (default: every shared one)')
    parser.add_argument('--out', default=tempfile.mkdtemp(prefix='desktop-agent-e2e-'))
    args = parser.parse_args()
    os.makedirs(args.out, exist_ok=True)
    print(f'Output: {args.out}', flush=True)
    stderr_path = os.path.join(args.out, 'server.log')

    mcp = Mcp(stderr_path)
    tools = {t['name'] for t in mcp.request('tools/list')['tools']}
    check('tools listed', {'screenshot', 'left_click', 'type', 'key', 'batch', 'zoom'} <= tools, tools)
    token = os.path.join(os.environ.get('XDG_STATE_HOME') or os.path.expanduser('~/.local/state'),
                         'claude-desktop-agent', 'restore-token')
    print('Starting desktop control. If GNOME asks: pick every monitor, allow remote interaction, tick Remember, '
          'click Share.', flush=True)
    started = time.time()
    first = mcp.call('screenshot', timeout=320)  # the user's real screen: checked, not saved
    check('first screenshot after starting the session', image_of(first) is not None, text_of(first))
    print(f'      session started in {time.time() - started:.1f} s', flush=True)
    # The tests write to the clipboard: keep the user's text (never printed) and put it back at the end.
    saved = mcp.call('clipboard_read')
    saved = None if saved.get('isError') else text_of(saved)
    status = text_of(mcp.call('desktop_status'))
    monitors = monitors_from(status)
    check('desktop_status lists the shared monitors', monitors, status)
    for monitor in monitors:
        if not args.monitor or monitor['connector'] in args.monitor:
            run_monitor(mcp, monitor, args.out)
    if saved is not None:
        mcp.call('clipboard_write', {'text': '' if saved == '(the clipboard is empty)' else saved})
    result = mcp.call('end_session')
    check('end_session stops sharing', 'Stopped' in text_of(result) and 'not started' in text_of(mcp.call('desktop_status')))
    mcp.close()

    remembered = os.path.exists(token)
    check('GNOME remembered the approval (restore token saved)', remembered)
    if remembered:
        mcp = Mcp(stderr_path)
        started = time.time()
        shot = mcp.call('screenshot', timeout=320)
        took = time.time() - started
        check(f'a new session starts without a dialog ({took:.1f} s)', image_of(shot) is not None and took < 8,
              text_of(shot))
        if saved is not None:
            again = mcp.call('clipboard_read')
            check("the user's clipboard text is back after the session ended", text_of(again) == saved,
                  'differs (content not shown)')
        mcp.call('end_session')
        mcp.close()

    passed = sum(results)
    print(f'\n{passed}/{len(results)} passed', flush=True)
    sys.exit(0 if passed == len(results) else 1)


if __name__ == '__main__':
    main()
