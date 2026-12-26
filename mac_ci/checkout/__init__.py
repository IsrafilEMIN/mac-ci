import base64
import binascii
import os
import re
import signal
import stat
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import quote

from ..common import SHA_RE, Error, load_json
REPO_RE = re.compile(r'[\w-]+/[\w.-]+', re.ASCII)
GIT_BASE = 'https://github.com'
WORK_PREFIX = 'checkout-'
FETCH_TIMEOUT = 120
MAX_RECIPE_BYTES = 64 * 1024


def _work_root(cfg):
    return Path(cfg['data_dir']) / 'work'


def _ensure_private_dir(path):
    try:
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
    except OSError as exc:
        raise Error(1, f'cannot create work folder: {exc.strerror or exc}',
                    'check data_dir permissions') from None
    try:
        st = os.lstat(path)
    except OSError as exc:
        raise Error(1, f'cannot inspect work folder: {exc.strerror or exc}',
                    'check data_dir permissions') from None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise Error(1, 'work folder is not a plain directory',
                    'remove it or choose another data_dir')
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


def _repo_name(repo):
    name = repo.get('name') if isinstance(repo, dict) else None
    if (not isinstance(name, str) or not REPO_RE.fullmatch(name)
            or name.split('/')[1] in ('.', '..')):
        raise Error(78, 'repo needs name owner/repository', 'correct repos[].name in settings')
    return name


def _commit(sha):
    if not isinstance(sha, str) or not SHA_RE.fullmatch(sha.lower()):
        raise Error(2, 'checkout needs a full commit ID (40 or 64 hex characters)',
                    'pass the exact commit from gate')
    return sha.lower()


def _kill_group(pgid):
    try:
        os.killpg(pgid, signal.SIGKILL)
    except OSError:
        pass


def _git(folder, label, args, env, timeout, fail_code):
    cmd = ['git', '-C', str(folder)] + args
    try:
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, env=env, start_new_session=True)
    except FileNotFoundError:
        raise Error(1, 'git is not installed', 'install git and put it on PATH') from None
    except OSError as exc:
        raise Error(fail_code, f'cannot start git: {exc.strerror or exc}',
                    'check git on PATH') from None
    try:
        out, _err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_group(proc.pid)
        try:
            proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
            except OSError:
                pass
        raise Error(fail_code, f'git {label} did not finish within {timeout} s',
                    'check the network and retry') from None
    if proc.returncode != 0:
        action = ('check the network and repository access, then retry'
                  if fail_code == 69 else 'check the local checkout and retry')
        raise Error(fail_code, f'git {label} failed with status {proc.returncode}', action)
    return (out or b'').decode('utf-8', 'replace')


def _fetch(api, name, folder, sha):
    token = api.token()
    if token is None:
        token = ''
    if not isinstance(token, str):
        raise Error(69, 'GitHub token is not text', 'check github_token_cmd in settings')
    base = GIT_BASE.rstrip('/')
    url = f'{base}/{name}.git'
    env = {
        'PATH': os.environ.get('PATH', '/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin'),
        'HOME': str(folder),
        'TMPDIR': os.environ.get('TMPDIR', '/tmp'),
        'LANG': os.environ.get('LANG', 'C'),
        'LC_ALL': 'C',
        'GIT_CONFIG_NOSYSTEM': '1',
        'GIT_CONFIG_GLOBAL': os.devnull,
        'GIT_TERMINAL_PROMPT': '0',
        'GIT_LFS_SKIP_SMUDGE': '1',
        'GIT_ASKPASS': '',
    }
    for key in ('HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'NO_PROXY',
                'http_proxy', 'https_proxy', 'all_proxy', 'no_proxy',
                'SSL_CERT_FILE', 'SSL_CERT_DIR', 'CURL_CA_BUNDLE'):
        if key in os.environ:
            env[key] = os.environ[key]
    hooks = 'core.hooksPath=' + os.devnull
    algorithm = 'sha256' if len(sha) == 64 else 'sha1'
    _git(folder, 'init', ['init', '-q', '--template=', f'--object-format={algorithm}'], env, 30, 1)
    _git(folder, 'remote', ['remote', 'add', 'origin', url], env, 30, 1)
    fetch_env = env
    if token:
        encoded = base64.b64encode(f'x-access-token:{token}'.encode('utf-8')).decode('ascii')
        fetch_env = dict(env)
        fetch_env['GIT_CONFIG_COUNT'] = '1'
        fetch_env['GIT_CONFIG_KEY_0'] = 'http.https://github.com/.extraheader'
        fetch_env['GIT_CONFIG_VALUE_0'] = f'Authorization: Basic {encoded}'
    _git(folder, 'fetch',
         ['-c', hooks, '-c', 'core.fsmonitor=false', 'fetch', '--no-tags',
          '--depth=1', '--quiet', 'origin', sha], fetch_env, FETCH_TIMEOUT, 69)
    _git(folder, 'checkout',
         ['-c', hooks, '-c', 'core.fsmonitor=false', 'checkout', '--quiet',
          '--detach', '--force', 'FETCH_HEAD'], env, 120, 1)
    out = _git(folder, 'verify', ['rev-parse', '--verify', 'HEAD'], env, 30, 1)
    lines = [line.strip().lower() for line in out.splitlines() if line.strip()]
    actual = lines[-1] if lines else ''
    if actual != sha:
        raise Error(1, f'checked out {actual or "unknown"} instead of {sha}',
                    'retry; the checkout did not match the requested commit')


@contextmanager
def checkout(cfg, api, repo, sha):
    name = _repo_name(repo)
    commit = _commit(sha)
    root = _work_root(cfg)
    _ensure_private_dir(root)
    try:
        folder = Path(tempfile.mkdtemp(prefix=WORK_PREFIX, dir=str(root)))
    except OSError as exc:
        raise Error(1, f'cannot create checkout folder: {exc.strerror or exc}',
                    'check data_dir permissions') from None
    ok = False
    try:
        _fetch(api, name, folder, commit)
        yield folder
        ok = True
    finally:
        if ok:
            _remove_path(folder)
        else:
            try:
                _remove_path(folder)
            except Error:
                pass


def recipe(api, repo):
    name = _repo_name(repo)
    branch = repo.get('default_branch') if isinstance(repo, dict) else None
    if not isinstance(branch, str) or not branch or not branch.strip() or '\x00' in branch:
        raise Error(78, 'repo needs a default_branch',
                    'correct repos[].default_branch in settings')
    ref = quote(f'refs/heads/{branch}', safe='')
    path = f'/repos/{quote(name, safe="/")}/contents/.mac-ci.yml?ref={ref}'
    try:
        data = api.request(path)
    except Error as exc:
        if getattr(exc, 'status', None) == 404 or 'returned 404' in str(exc.detail):
            raise Error(78, f'no .mac-ci.yml on {name} at {branch}',
                        f'add .mac-ci.yml with a command list on {branch}') from None
        raise
    if not isinstance(data, dict) or data.get('type') != 'file':
        raise Error(78, f'.mac-ci.yml on {branch} is not a file',
                    'store one JSON file .mac-ci.yml on the default branch')
    content = data.get('content')
    if data.get('encoding') != 'base64' or not isinstance(content, str):
        raise Error(78, f'.mac-ci.yml on {branch} has no base64 content',
                    'fix .mac-ci.yml on the default branch')
    try:
        decoded = base64.b64decode(''.join(content.split()), validate=True)
    except (ValueError, binascii.Error):
        raise Error(78, f'.mac-ci.yml on {branch} has invalid base64 content',
                    'fix .mac-ci.yml on the default branch') from None
    if len(decoded) > MAX_RECIPE_BYTES:
        raise Error(78, f'.mac-ci.yml on {branch} is larger than {MAX_RECIPE_BYTES} bytes',
                    'shorten .mac-ci.yml on the default branch')
    try:
        raw = load_json(decoded.decode('utf-8'))
    except UnicodeError:
        raise Error(78, f'.mac-ci.yml on {branch} is not UTF-8 text',
                    'fix .mac-ci.yml on the default branch') from None
    except Error as exc:
        raise Error(78, f'.mac-ci.yml on {branch} is invalid: {exc.detail}',
                    'fix .mac-ci.yml on the default branch') from None
    return _validate_recipe(raw, f'.mac-ci.yml on {branch}')


def _validate_recipe(raw, where):
    if not isinstance(raw, dict):
        raise Error(78, f'{where} must be a JSON object', 'write command and optional env')
    for key in raw:
        if key not in ('command', 'env'):
            raise Error(78, f'unknown field {key!r} in {where}', 'use only command and env')
    command = raw.get('command')
    if (not isinstance(command, list) or not command
            or not all(isinstance(part, str) and '\x00' not in part for part in command)
            or not command[0]):
        raise Error(78, f'{where} command must be a non-empty list of strings',
                    'set command to an argv list in .mac-ci.yml')
    env = raw.get('env', {})
    if not isinstance(env, dict) or not all(
            isinstance(key, str) and key and '=' not in key and '\x00' not in key
            and isinstance(value, str) and '\x00' not in value
            for key, value in env.items()):
        raise Error(78, f'{where} env must map plain names to strings',
                    'set env to a map of names to plain values')
    return {'command': list(command), 'env': dict(env)}


def _clear_flags(path):
    chflags = getattr(os, 'chflags', None)
    if chflags is not None:
        try:
            chflags(path, 0, follow_symlinks=False)
        except (OSError, NotImplementedError, TypeError):
            try:
                chflags(path, 0)
            except (OSError, NotImplementedError, TypeError):
                pass
        return
    if sys.platform == 'darwin':
        try:
            subprocess.run(['/usr/bin/chflags', '0', str(path)],
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=5, check=False)
        except (OSError, subprocess.SubprocessError):
            pass


def _chmod(path, mode):
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def _remove_path(path):
    path = Path(path)
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    except OSError as exc:
        raise Error(1, f'cannot inspect {path.name!r} for cleanup',
                    'check data_dir permissions and retry') from None
    if stat.S_ISDIR(st.st_mode):
        _clear_flags(path)
        _chmod(path, 0o700)
        try:
            with os.scandir(path) as entries:
                children = [Path(entry.path) for entry in entries]
        except FileNotFoundError:
            return
        except OSError as exc:
            raise Error(1, f'cannot list {path.name!r} for cleanup',
                        'check data_dir permissions and retry') from None
        for child in children:
            _remove_path(child)
        for attempt in (0, 1):
            try:
                os.rmdir(path)
                return
            except FileNotFoundError:
                return
            except OSError as exc:
                if attempt:
                    raise Error(1, f'cannot remove folder {path.name!r}: {exc.strerror or exc}',
                                'remove or unlock it and retry') from None
                _clear_flags(path)
                _chmod(path, 0o700)
    else:
        for attempt in (0, 1):
            try:
                os.unlink(path)
                return
            except FileNotFoundError:
                return
            except OSError as exc:
                if attempt:
                    raise Error(1, f'cannot remove file {path.name!r}: {exc.strerror or exc}',
                                'remove or unlock it and retry') from None
                if not stat.S_ISLNK(st.st_mode):
                    _clear_flags(path)
                    _chmod(path, 0o600)


def cleanup(cfg):
    root = _work_root(cfg)
    try:
        st = os.lstat(root)
    except OSError:
        return None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        return None
    _clear_flags(root)
    _chmod(root, 0o700)
    try:
        with os.scandir(root) as entries:
            names = [entry.name for entry in entries]
    except OSError:
        return None
    for name in names:
        if not name.startswith(WORK_PREFIX):
            continue
        path = root / name
        try:
            st = os.lstat(path)
        except OSError:
            continue
        if not stat.S_ISDIR(st.st_mode):
            continue
        try:
            _remove_path(path)
        except Error:
            pass
    return None
