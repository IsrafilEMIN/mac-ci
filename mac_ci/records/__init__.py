import json
import os
import subprocess
import time
from collections import deque
from contextlib import contextmanager
from datetime import datetime, timezone
from tempfile import NamedTemporaryFile

from ..common import Error, load_json, stamp


@contextmanager
def _replace(path):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = NamedTemporaryFile(dir=path.parent, delete=False)
    try:
        with tmp:
            yield tmp
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp.name, path)
    finally:
        if os.path.exists(tmp.name):
            os.unlink(tmp.name)


def _iso(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')


def _expired(expires):
    return {'id': 'token:expired', 'text': 'The GitHub token has expired.',
            'do': 'Renew the token from github_token_cmd.', 'since': _iso(expires)}


def _bad(value):
    raise ValueError


def _recent(line, cutoff):
    if not line.endswith(b'\n'):
        return False
    try:
        row = load_json(line)
    except Error:
        return False
    return isinstance(row, dict) and isinstance(row.get('time'), str) and row['time'] >= cutoff


class Store:

    def __init__(self, cfg):
        self.cfg = cfg
        self.state = cfg['data_dir'] / 'state.json'
        self.path = cfg['data_dir'] / 'log.jsonl'
        self.next_prune = 0

    def _read(self):
        try:
            text = self.state.read_text(encoding='utf-8')
        except FileNotFoundError:
            return {'data': {}, 'messages': {}, 'alerts': []}
        try:
            state = json.loads(text, parse_constant=_bad)
            if (isinstance(state['data'], dict) and isinstance(state['messages'], dict)
                    and isinstance(state['alerts'], list)):
                return state
        except (ValueError, KeyError, TypeError):
            pass
        raise Error(78, 'invalid state.json', 'restore the local records from a good copy')

    def _write(self, state):
        with _replace(self.state) as out:
            out.write(json.dumps(state, allow_nan=False).encode())

    def get(self, repo_name, key, default=None):
        return self._read()['data'].get(repo_name, {}).get(key, default)

    def save(self, repo_name, key, value):
        try:
            json.dumps(value, allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise Error(78, 'saved value must be JSON without non-finite numbers') from exc
        state = self._read()
        state['data'].setdefault(repo_name, {})[key] = value
        self._write(state)

    def _change(self, state, id, new):
        messages = state['messages']
        old = messages.get(id)
        if old == new:
            return
        if new is None:
            del messages[id]
        else:
            messages[id] = new
        if (self.cfg.get('alert') or []) and (old is None or new is None):
            state['alerts'].append({**(new or old), 'format': 1, 'program': 'mac-ci',
                                    'event': 'begin' if new else 'end'})
        self._write(state)

    def message(self, id, text=None, action=None):
        id = str(id)
        state = self._read()
        new = None
        if text is not None:
            old = state['messages'].get(id)
            new = {'id': id, 'text': str(text), 'do': '' if action is None else str(action),
                   'since': old['since'] if old else stamp()}
        self._change(state, id, new)

    def flush(self):
        state = self._read()
        expires = state['data'].get('', {}).get('expires')
        expired = expires is not None and expires <= time.time()
        self._change(state, 'token:expired', _expired(expires) if expired else None)
        argv = self.cfg.get('alert') or []
        while argv and state['alerts']:
            payload = json.dumps(state['alerts'][0]) + '\n'
            try:
                result = subprocess.run(argv, input=payload, text=True, timeout=10,
                                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except (OSError, subprocess.TimeoutExpired):
                break
            if result.returncode:
                break
            del state['alerts'][0]
            self._write(state)

    def status(self):
        state = self._read()
        now = time.time()
        facts = []
        for repo in self.cfg.get('repos') or []:
            name = repo['name']
            data = state['data'].get(name, {})
            last = data.get('last')
            result = (f"PR #{last.get('pr')} {last.get('sha')} exit {last.get('code')} "
                      f"at {last.get('time')}" if isinstance(last, dict) else 'no result')
            waiting = data.get('waiting')
            waiting = ', '.join(f'#{pr}' for pr in waiting) if isinstance(waiting, list) else ''
            check = data.get('rules')
            rules = 'not checked'
            if isinstance(check, dict) and isinstance(check.get('time'), (int, float)):
                age = max(0, int(now - check['time']))
                rules = f"{'safe' if check.get('ok') else 'unsafe'} at {_iso(check['time'])}, {age}s ago"
            for key, text in [('last', result), ('waiting', waiting or 'none'), ('rules', rules)]:
                facts.append({'name': f'{name} {key}', 'text': text})
        expires = state['data'].get('', {}).get('expires')
        facts.append({'name': 'token expiry', 'text': _iso(expires) if expires is not None else 'unknown'})
        messages = dict(state['messages'])
        if expires is not None and expires <= now:
            messages['token:expired'] = _expired(expires)
        else:
            messages.pop('token:expired', None)
        return {'format': 1, 'program': 'mac-ci', 'state': 'attention' if messages else 'ok',
                'facts': facts, 'messages': list(messages.values())}

    def _prune(self, now):
        cutoff = _iso(now - self.cfg.get('log_days', 30) * 86400)
        try:
            src = self.path.open('rb')
        except FileNotFoundError:
            return
        with src:
            first = src.readline()
            if not first or _recent(first, cutoff):
                return
            with _replace(self.path) as out:
                for line in src:
                    if _recent(line, cutoff):
                        out.write(line)

    def log(self, run_id, block, text, level='info'):
        if level not in ('info', 'warning', 'error'):
            raise Error(78, 'invalid log level')
        now = time.time()
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            with self.path.open('r+b') as out:
                out.seek(0, os.SEEK_END)
                end = out.tell()
                pos = end
                if end:
                    out.seek(end - 1)
                    if out.read(1) != b'\n':
                        while pos:
                            start = max(0, pos - 4096)
                            out.seek(start)
                            index = out.read(pos - start).rfind(b'\n')
                            if index >= 0:
                                pos = start + index + 1
                                break
                            pos = start
                        out.truncate(pos)
        except FileNotFoundError:
            pass
        if now >= self.next_prune:
            self._prune(now)
            self.next_prune = now + 3600
        row = {'format': 1, 'time': stamp(), 'level': level, 'run': str(run_id),
               'block': block, 'text': text, 'seq': time.time_ns()}
        with self.path.open('ab') as out:
            out.write(json.dumps(row).encode() + b'\n')

    def logs(self, last=None, run=None, follow=False):
        if last is not None and last < 0:
            raise Error(64, 'last must not be negative')
        tail = deque(maxlen=last) if last is not None else None
        offset = seen = 0
        inode = None
        while True:
            try:
                src = self.path.open('rb')
            except FileNotFoundError:
                src = None
            if src:
                with src:
                    stat = os.fstat(src.fileno())
                    rotated = inode != stat.st_ino or stat.st_size < offset
                    previous = seen
                    if rotated:
                        inode, offset = stat.st_ino, 0
                    src.seek(offset)
                    while offset < stat.st_size:
                        line = src.readline()
                        if not line.endswith(b'\n'):
                            break
                        offset += len(line)
                        try:
                            row = load_json(line)
                        except Error:
                            continue
                        if not isinstance(row, dict):
                            continue
                        seq = row.pop('seq', 0)
                        if rotated and seq and seq <= previous:
                            continue
                        seen = seq
                        if run is None or str(row.get('run')) == str(run):
                            if tail is None:
                                yield row
                            else:
                                tail.append(row)
                if tail is not None:
                    yield from tail
                    tail = None
            if not follow:
                return
            time.sleep(0.2)
