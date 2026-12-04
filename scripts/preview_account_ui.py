"""Loopback-only design preview with sample data and disabled account mutations.

Run: python3 scripts/preview_account_ui.py
Open: http://127.0.0.1:57402/review
The installed app, cloud account and saved preferences are not accessed.

Routes: / (dashboard), /onboarding, /account, /connection, /review.
GET /preview/dictate plays one synthetic dictation over /events
(recording, partial words, audio levels, final text with its response speed,
new history row). GET /preview/interrupt plays one that loses its connection.
Add ?levels=0 to leave out audio_level events and see the fallback line.
Settings, snippets and history edits are kept in memory for this process only.
"""
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import urlsplit, parse_qs
import datetime
import json
import math
import queue
import random
import threading
import time

ROOT = Path(__file__).resolve().parents[1] / 'voiceflow' / 'web' / 'ui'
PAGES = {'/': 'index.html', '/account': 'account.html', '/connection': 'connection.html',
         '/onboarding': 'onboarding.html', '/ui/account.js': 'account.js',
         '/ui/live_transcript.js': 'live_transcript.js'}
RAW = 'um so I think we should move the meeting to 4 no wait 3 pm tomorrow and send the notes to the whole team'
FINAL = 'I think we should move the meeting to 3 pm tomorrow and send the notes to the whole team.'
SAMPLES = [
    ('Can you share the latest build before lunch? I want to test it on the train.', 'Slack'),
    ('Thanks for the quick turnaround, the second draft reads much better.', 'Mail'),
    ('Pick up the monitor arm, return the cable, book the dentist for Friday.', 'Notes'),
    ('Sample dictation for the design preview.', 'TextEdit'),
    ('Let us move the review to Thursday so the whole team can join the call and nobody has to read the notes afterwards.', ''),
]


def stamp(seconds_ago):
    moment = datetime.datetime.fromtimestamp(time.time() - seconds_ago, datetime.timezone.utc)
    return moment.isoformat()


def sample_entry(index, seconds_ago):
    clean, app = SAMPLES[index % len(SAMPLES)]
    return {'id': index, 'ts': stamp(seconds_ago), 'clean': clean,
            'raw': clean.lower().replace(',', '').replace('.', '').replace('?', ''),
            'level': ('light', 'medium', 'none', 'high')[index % 4], 'words': len(clean.split()),
            'app': app, 'status': 'final'}


lock = threading.Lock()
state = {'status': 'idle', 'status_updated_at': time.time(), 'hotkey': 'ctrl_l', 'cleanup_level': 'light',
         'ollama_model': 'llama3.2:3b'}
history = [sample_entry(i, 180 + i * 1700 + (86400 if i > 9 else 0)) for i in range(1, 16)]
snippets = [{'name': 'Work intro', 'shortcut': 'work intro',
             'text': 'Hi, I lead design engineering at the studio.', 'version': 'v1'}]
permissions = {'microphone': True, 'input_monitoring': False, 'accessibility': False}
onboarding = {'step': 1}
subscribers = []
next_id = [100]
dictating = threading.Lock()


def publish(event):
    with lock:
        targets = list(subscribers)
    for target in targets:
        target.put(event)


def set_status(value):
    with lock:
        state['status'] = value
        state['status_updated_at'] = time.time()
        updated = state['status_updated_at']
    publish({'type': 'status', 'value': value, 'updated_at': updated})


def dictate(levels=True):
    """One synthetic utterance, paced like speech."""
    if not dictating.acquire(blocking=False):
        return
    try:
        session = 'preview-%d' % int(time.time() * 1000)
        words = RAW.split()
        set_status('recording')
        started = time.time()
        shown = 0
        next_word = started + 0.45
        while shown < len(words):
            now = time.time()
            if levels:
                swell = 0.32 + 0.24 * math.sin(now * 7.0) + random.uniform(-0.12, 0.2)
                publish({'type': 'audio_level', 'value': round(max(0.03, min(1.0, swell)), 3)})
            if now >= next_word:
                shown += random.choice((1, 1, 2))
                shown = min(shown, len(words))
                text = ' '.join(words[:shown])
                if shown == 12:  # a revision of an earlier word must not re-animate the line
                    text = text.replace('um so', 'Um, so')
                publish({'type': 'partial_transcript', 'session_id': session, 'revision': shown, 'text': text,
                         'stable_text': ' '.join(text.split()[:-2]), 'provisional_text': ' '.join(text.split()[-2:])})
                next_word = now + random.uniform(0.16, 0.36)
            time.sleep(1 / 15)
        time.sleep(0.25)
        set_status('processing')
        time.sleep(0.9)
        publish({'type': 'transcript_ready', 'session_id': session, 'text': FINAL})
        with lock:
            next_id[0] += 1
            entry = {'id': next_id[0], 'ts': stamp(0), 'clean': FINAL, 'raw': RAW, 'level': state['cleanup_level'],
                     'words': len(FINAL.split()), 'app': 'Notes', 'status': 'final'}
            history.insert(0, entry)
        time.sleep(0.15)
        publish({'type': 'final_transcript', 'session_id': session, 'text': FINAL, 'history_status': 'saved'})
        speed = {'first_words_ms': 412.0, 'final_ms': 318.5, 'warm_connection': True}
        with lock:
            state['last_speed'] = speed
        publish({'type': 'dictation_speed', **speed})
        publish({'type': 'new_entry', 'entry': entry})
        set_status('idle')
    finally:
        dictating.release()


def dictate_interrupted():
    """A dictation whose connection ends half way: the words heard so far are kept."""
    if not dictating.acquire(blocking=False):
        return
    try:
        session = 'preview-%d' % int(time.time() * 1000)
        words = RAW.split()[:11]
        set_status('recording')
        for shown in range(1, len(words) + 1):
            text = ' '.join(words[:shown])
            publish({'type': 'audio_level', 'value': round(random.uniform(0.2, 0.7), 3)})
            publish({'type': 'partial_transcript', 'session_id': session, 'revision': shown, 'text': text,
                     'stable_text': ' '.join(text.split()[:-2]), 'provisional_text': ' '.join(text.split()[-2:])})
            time.sleep(0.22)
        set_status('processing')
        time.sleep(0.4)
        kept = ' '.join(words)
        entry = {'id': 'incomplete-%d' % int(time.time() * 1000), 'ts': int(time.time() * 1000), 'text': kept,
                 'reason': 'connection lost', 'label': 'Incomplete: connection lost'}
        with lock:
            state.setdefault('incomplete_dictations', []).insert(0, entry)
        publish({'type': 'session_error', 'message': 'Cloud connection closed unexpectedly.',
                 'text': kept, 'incomplete': entry})
        set_status('idle')
    finally:
        dictating.release()


class Preview(BaseHTTPRequestHandler):
    def reply(self, code, payload, kind='application/json', cookie=None):
        body = (payload if isinstance(payload, str) else json.dumps(payload)).encode()
        self.send_response(code)
        self.send_header('Content-Type', kind)
        if cookie:
            self.send_header('Set-Cookie', cookie)
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(body)

    def body(self):
        length = int(self.headers.get('Content-Length') or 0)
        try:
            return json.loads(self.rfile.read(length) or b'{}')
        except ValueError:
            return {}

    def snippet_payload(self):
        return {'snippets': [dict(item, index=index) for index, item in enumerate(snippets)],
                'path': '(design preview, kept in memory)'}

    def do_GET(self):
        parts = urlsplit(self.path)
        path = parts.path
        if path == '/review':
            return self.reply(200, '''<!doctype html><html><meta name="viewport" content="width=device-width,initial-scale=1"><title>Hush account preview</title><body style="font:16px/1.6 system-ui;background:#09090a;color:#f1f1f3;max-width:720px;margin:8vh auto;padding:24px"><h1>Hush screens</h1><p>Design preview with sample data. Your installed app, account and cloud service are unchanged.</p><p><a style="color:#b69cff" href="/account">Sign in</a> · <a style="color:#b69cff" href="/account?mode=connect#port=57403&state=''' + 's' * 43 + '&challenge=' + 'c' * 43 + '''">Connect your Mac</a> · <a style="color:#b69cff" href="/connection">Return to Hush</a> · <a style="color:#b69cff" href="/">Dashboard</a> · <a style="color:#b69cff" href="/onboarding">Onboarding</a> · <a style="color:#b69cff" href="/preview/dictate">Play a dictation</a></p><p>Use your browser’s back button to return here.</p></body></html>''', 'text/html; charset=utf-8')
        if path in PAGES:
            kind = 'text/javascript' if path.endswith('.js') else 'text/html; charset=utf-8'
            cookie = None
            if path == '/account':  # the page drops its query string, so remember the sample mode
                cookie = 'preview_mode=%s; Path=/; SameSite=Strict' % ('connect' if 'mode=connect' in parts.query else 'signin')
            return self.reply(200, (ROOT / PAGES[path]).read_text(), kind, cookie)
        if path == '/preview/dictate':
            levels = parse_qs(parts.query).get('levels', ['1'])[0] != '0'
            threading.Thread(target=dictate, args=(levels,), daemon=True).start()
            return self.reply(200, {'ok': True, 'levels': levels})
        if path == '/preview/interrupt':
            threading.Thread(target=dictate_interrupted, daemon=True).start()
            return self.reply(200, {'ok': True})
        if path == '/account/session':
            return self.reply(200, {'connected': 'preview_mode=connect' in self.headers.get('Cookie', ''), 'dashboard': True})
        if path == '/status':
            with lock:
                payload = dict(state)
            payload.update({'asr_engine': 'whisper', 'web_model': 'base.en', 'live_sessions': [],
                            'desktop_account': {'connected': True, 'connecting': False,
                                                'expires_at': time.time() + 86400}})
            return self.reply(200, payload)
        if path == '/stats':
            with lock:
                words = 1180 + sum(entry['words'] for entry in history if entry['id'] > 100)
            return self.reply(200, {'total_words': words, 'avg_wpm': 126 + (words - 1180) // 6, 'active_days': 2})
        if path == '/history':
            with lock:
                return self.reply(200, list(history))
        if path == '/snippets':
            return self.reply(200, self.snippet_payload())
        if path == '/recordings':
            return self.reply(200, [])
        if path == '/permissions':
            return self.reply(200, dict(permissions))
        if path == '/onboarding/state':
            return self.reply(200, dict(onboarding))
        if path == '/events':
            mine = queue.Queue()
            with lock:
                subscribers.append(mine)
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream')
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            try:
                while True:
                    try:
                        frame = 'data: ' + json.dumps(mine.get(timeout=10)) + '\n\n'
                    except queue.Empty:
                        frame = ': preview\n\n'
                    self.wfile.write(frame.encode())
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                with lock:
                    subscribers.remove(mine)
            return
        self.reply(404, {'error': 'Not found'})

    def do_POST(self):
        path = urlsplit(self.path).path
        if path == '/settings':
            changes = {key: value for key, value in self.body().items()
                       if key in ('hotkey', 'cleanup_level', 'ollama_model')}
            with lock:
                state.update(changes)
                payload = dict(state)
            return self.reply(200, {'ok': True, 'state': payload, 'restart_required': []})
        if path == '/snippets':
            item = self.body()
            snippets.append({'name': item.get('name', ''), 'shortcut': item.get('shortcut', ''),
                             'text': item.get('text', ''), 'version': 'v%d' % int(time.time() * 1000)})
            return self.reply(200, self.snippet_payload())
        if path == '/onboarding/state':
            onboarding.update(self.body())
            return self.reply(200, dict(onboarding))
        if path.startswith('/permissions/request/'):
            permissions[path.rsplit('/', 1)[1]] = True
            return self.reply(200, {'ok': True, 'opened_settings': False})
        if path in ('/onboarding/reconnect', '/onboarding/complete'):
            return self.reply(200, {'ok': True})
        return self.reply(409, {'error': 'Design preview only. No account changes were made.'})

    def do_PUT(self):
        path = urlsplit(self.path).path
        if path.startswith('/snippets/'):
            index = int(path.rsplit('/', 1)[1])
            item = self.body()
            if 0 <= index < len(snippets):
                snippets[index].update({key: item.get(key, '') for key in ('name', 'shortcut', 'text')})
            return self.reply(200, self.snippet_payload())
        return self.reply(409, {'error': 'Design preview only. No account changes were made.'})

    def do_DELETE(self):
        path = urlsplit(self.path).path
        if path == '/history':
            with lock:
                history.clear()
            return self.reply(200, {'ok': True})
        if path.startswith('/history/'):
            with lock:
                history[:] = [entry for entry in history if str(entry['id']) != path.rsplit('/', 1)[1]]
            return self.reply(200, {'ok': True})
        if path.startswith('/snippets/'):
            index = int(path.rsplit('/', 1)[1])
            if 0 <= index < len(snippets):
                snippets.pop(index)
            return self.reply(200, {'ok': True})
        return self.reply(409, {'error': 'Design preview only. No account changes were made.'})

    def log_message(self, *args):
        pass


if __name__ == '__main__':
    print('Hush account design preview: http://127.0.0.1:57402/review', flush=True)
    ThreadingHTTPServer(('127.0.0.1', 57402), Preview).serve_forever()
