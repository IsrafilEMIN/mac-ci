import json
import os
import re
import select
import signal
import stat
import subprocess
import time
from pathlib import Path

from ..common import Error, load_json, stamp

HEAD_BYTES = 128 * 1024
TAIL_BYTES = 128 * 1024
TAIL_SLACK = 512
MAX_RESULT_BYTES = 64 * 1024
MAX_MARKER_BYTES = 64 * 1024
ALLOWED_ENV = ('PATH', 'HOME', 'TMPDIR', 'TMP', 'TEMP', 'USER', 'LOGNAME',
               'LANG', 'LC_ALL', 'LC_CTYPE', 'SHELL', 'TERM')
NOT_FOUND = object()
SECRET_PATTERNS = (
    (re.compile(rb'(?i)authorization:\s*(?:bearer|token|basic)\s+\S+'),
     rb'Authorization: [redacted]'),
    (re.compile(rb'(?i)(https?://)[^/\s:@]+:[^/\s@]+@'), rb'\1[redacted]@'),
    (re.compile(rb'(?:gh[pousr]_|github_pat_)[A-Za-z0-9_]{8,}'), rb'[redacted]'),
)


def _run_token(run_id):
    raw = run_id if isinstance(run_id, str) else str(run_id)
    safe = re.sub(r'[^A-Za-z0-9_.-]+', '_', raw).strip('._-')[:48]
    return safe or 'run'


def _state_dir(cfg, name, *, create):
    path = Path(cfg['data_dir']) / name
    if create:
        try:
            path.mkdir(parents=True, exist_ok=True, mode=0o700)
        except OSError as exc:
            raise Error(1, f'cannot create {name} folder: {exc.strerror or exc}',
                        'check data_dir permissions') from None
        try:
            os.chmod(path, 0o700)
        except OSError:
            pass
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        if create:
            raise Error(1, f'cannot create {name} folder', 'check data_dir permissions')
        return None
    except OSError as exc:
        if not create:
            return None
        raise Error(1, f'cannot inspect {name} folder: {exc.strerror or exc}',
                    'check data_dir permissions') from None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        if not create:
            return None
        raise Error(1, f'{name} folder is not a plain directory',
                    'remove it or choose another data_dir')
    chflags = getattr(os, 'chflags', None)
    if chflags is not None:
        try:
            chflags(path, 0)
        except (OSError, TypeError):
            pass
    return path


def _validate_recipe(raw):
    if not isinstance(raw, dict):
        raise Error(78, 'recipe must be a JSON object',
                    'pass the command list and optional env from .mac-ci.yml')
    for key in raw:
        if key not in ('command', 'env'):
            raise Error(78, f'unknown field {key!r} in recipe',
                        'use only command and env in .mac-ci.yml')
    command = raw.get('command')
    if (not isinstance(command, list) or not command
            or not all(isinstance(part, str) and '\x00' not in part for part in command)
            or not command[0]):
        raise Error(78, 'recipe command must be a non-empty list of strings',
                    'set command to an argv list in .mac-ci.yml')
    env = raw.get('env', {})
    if not isinstance(env, dict) or not all(
            isinstance(key, str) and key and '=' not in key and '\x00' not in key
            and isinstance(value, str) and '\x00' not in value
            for key, value in env.items()):
        raise Error(78, 'recipe env must map plain names to strings',
                    'set env to a map of names to plain values')
    return {'command': list(command), 'env': dict(env)}


def _unlink_quiet(path):
    try:
        os.unlink(path)
    except OSError:
        pass


def _kill_group(pgid):
    try:
        os.killpg(pgid, signal.SIGKILL)
    except OSError:
        pass


def _ps_start(pid):
    try:
        out = subprocess.run(['ps', '-p', str(pid), '-o', 'lstart='],
                             stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, text=True, timeout=5, check=False)
    except (OSError, subprocess.SubprocessError):
        return ''
    if out.returncode != 0:
        return ''
    return ' '.join(out.stdout.split())


def _leader_matches(pgid, start):
    if not isinstance(start, str) or not start.strip():
        return False
    current = _ps_start(pgid)
    return bool(current) and current == ' '.join(start.split())


def _write_marker(path, marker):
    data = json.dumps(marker, sort_keys=True, separators=(',', ':')).encode('utf-8')
    tmp = path.with_name(path.name + '.tmp')
    try:
        _unlink_quiet(tmp)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC
                     | getattr(os, 'O_NOFOLLOW', 0), 0o600)
        with os.fdopen(fd, 'wb') as handle:
            handle.write(data)
        os.replace(tmp, path)
    except OSError as exc:
        _unlink_quiet(tmp)
        raise Error(1, f'cannot write test marker: {exc.strerror or exc}',
                    'check data_dir permissions') from None


def _write_log(path, data):
    try:
        _unlink_quiet(path)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC
                     | getattr(os, 'O_NOFOLLOW', 0), 0o600)
        with os.fdopen(fd, 'wb') as handle:
            handle.write(data)
    except OSError as exc:
        raise Error(1, f'cannot write test log: {exc.strerror or exc}',
                    'check data_dir permissions') from None


def _redact(data):
    for pattern, replacement in SECRET_PATTERNS:
        data = pattern.sub(replacement, data)
    return data


def _counts(obj):
    if not isinstance(obj, dict):
        return None
    values = []
    for key in ('planned', 'passed', 'failed'):
        value = obj.get(key)
        if type(value) is not int or value < 0:
            return None
        values.append(value)
    return tuple(values)


def _result_file_counts(path):
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return NOT_FOUND
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_RESULT_BYTES:
        return None
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
        with os.fdopen(fd, 'rb') as handle:
            raw = handle.read(MAX_RESULT_BYTES + 1)
    except OSError:
        return None
    if len(raw) > MAX_RESULT_BYTES:
        return None
    try:
        return _counts(load_json(raw.decode('utf-8')))
    except (UnicodeError, Error):
        return None


def _last_json_counts(raw):
    text = raw.decode('utf-8', 'replace')
    for line in reversed(text.splitlines()):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            return _counts(load_json(stripped))
        except Error:
            if stripped.startswith(('{', '[')):
                return None
    return None


def _drain(fd, add):
    while True:
        try:
            ready, _, _ = select.select([fd], [], [], 0)
        except (OSError, ValueError):
            return
        if not ready:
            return
        try:
            chunk = os.read(fd, 65536)
        except BlockingIOError:
            return
        except OSError:
            return
        if not chunk:
            return
        add(chunk)


def _start_failure(log_path, detail):
    message = f'[mac-ci: could not start test command: {detail}]\n'.encode('utf-8', 'replace')
    _write_log(log_path, _redact(message))
    return {'code': 1, 'planned': 0, 'passed': 0, 'failed': 0, 'log': str(log_path)}


def test(cfg, folder, recipe, run_id):
    recipe = _validate_recipe(recipe)
    folder = Path(folder)
    limit = cfg.get('time_limit')
    if type(limit) is not int or limit <= 0:
        raise Error(78, 'time_limit must be a positive number of seconds',
                    'correct time_limit in settings')
    if not folder.is_dir():
        raise Error(1, f'test folder {folder.name!r} does not exist', 'run checkout first')
    token = _run_token(run_id)
    logs = _state_dir(cfg, 'test-logs', create=True)
    results = _state_dir(cfg, 'test-results', create=True)
    active = _state_dir(cfg, 'test-active', create=True)
    log_path = logs / f'{token}.log'
    result_path = results / f'{token}.json'
    marker_path = active / f'{token}.json'
    _unlink_quiet(result_path)
    _unlink_quiet(marker_path)
    env = {}
    for key in ALLOWED_ENV:
        value = os.environ.get(key)
        if value is not None:
            env[key] = value
    if 'PATH' not in env:
        env['PATH'] = '/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin'
    env.update(recipe['env'])
    env['MAC_CI_RESULT'] = str(result_path)
    env['MAC_CI_RUN'] = token
    try:
        proc = subprocess.Popen(recipe['command'], cwd=str(folder), env=env,
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, start_new_session=True,
                                close_fds=True)
    except (OSError, ValueError) as exc:
        detail = exc.strerror if isinstance(exc, OSError) else str(exc)
        return _start_failure(log_path, detail or str(exc))
    start = _ps_start(proc.pid)
    marker = {'run': token, 'pid': proc.pid, 'pgid': proc.pid,
              'start': start, 'time': stamp()}
    try:
        _write_marker(marker_path, marker)
    except Error:
        _kill_group(proc.pid)
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
            except OSError:
                pass
        try:
            proc.stdout.close()
        except (OSError, ValueError):
            pass
        _unlink_quiet(marker_path)
        raise
    head = bytearray()
    tail = bytearray()
    total = 0
    timed_out = False

    def add(chunk):
        nonlocal total
        if not chunk:
            return
        total += len(chunk)
        if len(head) < HEAD_BYTES:
            take = HEAD_BYTES - len(head)
            head.extend(chunk[:take])
            chunk = chunk[take:]
        if not chunk:
            return
        tail.extend(chunk)
        extra = len(tail) - (TAIL_BYTES + TAIL_SLACK)
        if extra > 0:
            del tail[:extra]

    try:
        fd = proc.stdout.fileno()
        os.set_blocking(fd, False)
        deadline = time.monotonic() + limit
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                break
            if proc.poll() is not None:
                _drain(fd, add)
                break
            try:
                ready, _, _ = select.select([fd], [], [], min(remaining, 0.2))
            except InterruptedError:
                continue
            except (OSError, ValueError):
                break
            if not ready:
                continue
            try:
                chunk = os.read(fd, 65536)
            except BlockingIOError:
                continue
            except OSError:
                break
            if not chunk:
                remaining = deadline - time.monotonic()
                if remaining > 0:
                    try:
                        proc.wait(timeout=remaining)
                    except subprocess.TimeoutExpired:
                        timed_out = True
                else:
                    timed_out = True
                break
            add(chunk)
        _kill_group(proc.pid)
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
            except OSError:
                pass
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        _drain(fd, add)
        try:
            proc.stdout.close()
        except (OSError, ValueError):
            pass
    except BaseException:
        _kill_group(proc.pid)
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
            except OSError:
                pass
        try:
            proc.stdout.close()
        except (OSError, ValueError):
            pass
        raise
    finally:
        _unlink_quiet(marker_path)
    head_raw = bytes(head)
    tail_raw = bytes(tail)
    omitted = total - len(head_raw) - len(tail_raw)
    if omitted < 0:
        omitted = 0
    if omitted > 0:
        marker_bytes = (b'\n[mac-ci: output truncated; ' + str(omitted).encode('ascii')
                        + b' bytes omitted]\n')
        content = _redact(head_raw) + marker_bytes + _redact(tail_raw)
    else:
        content = _redact(head_raw + tail_raw)
    if timed_out:
        content += (b'\n[mac-ci: time limit of ' + str(limit).encode('ascii')
                    + b' seconds passed; process group stopped]\n')
    _write_log(log_path, content)
    counts = _result_file_counts(result_path)
    if counts is NOT_FOUND:
        # Never stitch a result line across a gap in captured output.
        counts = _last_json_counts(tail_raw.partition(b'\n')[2] if omitted > 0 else head_raw + tail_raw)
    exit_code = proc.returncode if proc.returncode is not None else -1
    if counts is None:
        planned = passed = failed = 0
    else:
        planned, passed, failed = counts
    if timed_out:
        code = 124
    elif counts is None:
        code = 1
    elif exit_code != 0 or planned == 0 or failed != 0 or passed != planned:
        code = 1
    else:
        code = 0
    _unlink_quiet(result_path)
    return {'code': code, 'planned': planned, 'passed': passed,
            'failed': failed, 'log': str(log_path)}


def recover(cfg):
    try:
        active = _state_dir(cfg, 'test-active', create=False)
        if active is not None:
            _recover_markers(active)
        results = _state_dir(cfg, 'test-results', create=False)
        if results is not None:
            _remove_entries(results)
        logs = _state_dir(cfg, 'test-logs', create=False)
        if logs is not None:
            _prune_logs(logs, cfg.get('log_days', 30))
    except (OSError, Error):
        pass
    return None


def _recover_markers(active):
    try:
        entries = list(os.scandir(active))
    except OSError:
        return
    for entry in entries:
        path = Path(entry.path)
        try:
            st = entry.stat(follow_symlinks=False)
        except OSError:
            continue
        if stat.S_ISLNK(st.st_mode):
            _unlink_quiet(path)
            continue
        if not stat.S_ISREG(st.st_mode):
            continue
        if st.st_size > MAX_MARKER_BYTES:
            _unlink_quiet(path)
            continue
        try:
            fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
            with os.fdopen(fd, 'rb') as handle:
                raw = handle.read(MAX_MARKER_BYTES + 1)
        except OSError:
            _unlink_quiet(path)
            continue
        if len(raw) > MAX_MARKER_BYTES:
            _unlink_quiet(path)
            continue
        try:
            marker = load_json(raw.decode('utf-8'))
        except (UnicodeError, Error):
            _unlink_quiet(path)
            continue
        if not isinstance(marker, dict):
            _unlink_quiet(path)
            continue
        run = marker.get('run')
        pid = marker.get('pid')
        pgid = marker.get('pgid')
        start = marker.get('start')
        if (not isinstance(run, str) or not run or len(run) > 80
                or type(pid) is not int or type(pgid) is not int
                or not isinstance(start, str)):
            _unlink_quiet(path)
            continue
        if pgid != pid or pgid <= 1 or pgid == os.getpgrp():
            _unlink_quiet(path)
            continue
        if _leader_matches(pgid, start):
            _kill_group(pgid)
        _unlink_quiet(path)


def _remove_entries(directory):
    try:
        entries = list(os.scandir(directory))
    except OSError:
        return
    for entry in entries:
        try:
            st = entry.stat(follow_symlinks=False)
        except OSError:
            continue
        if stat.S_ISLNK(st.st_mode) or stat.S_ISREG(st.st_mode):
            _unlink_quiet(Path(entry.path))


def _prune_logs(directory, log_days):
    if type(log_days) is not int or log_days <= 0:
        return
    cutoff = time.time() - log_days * 86400
    try:
        entries = list(os.scandir(directory))
    except OSError:
        return
    for entry in entries:
        try:
            st = entry.stat(follow_symlinks=False)
        except OSError:
            continue
        if stat.S_ISREG(st.st_mode) and st.st_mtime < cutoff:
            _unlink_quiet(Path(entry.path))
