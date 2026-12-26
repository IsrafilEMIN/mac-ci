import base64
import binascii
import email.utils
import http.client
import json
import math
import subprocess
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

from ..common import Error, load_json

API_ROOT = 'https://api.github.com'
REQUEST_TIMEOUT = 30
TOKEN_TIMEOUT = 60
MAX_BODY = 16 * 1024 * 1024
DEFAULT_RETRY = 60
METHODS = frozenset({'GET', 'POST', 'PATCH', 'PUT', 'DELETE'})


class APIError(Error):
    def __init__(self, status, detail, action=None, *, retry_at=0):
        super().__init__(69, detail, action, retry_at=retry_at)
        self.status = status


def _now():
    return time.time()


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, 'redirect refused', headers, fp)


_OPENER = urllib.request.build_opener(_NoRedirect())


def _urlopen(request, timeout):
    return _OPENER.open(request, timeout=timeout)


def _brief(value, limit=200):
    text = ' '.join(str(value).split())
    return text[:limit]


def _iso(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')


def _header(headers, name):
    if headers is None:
        return None
    try:
        value = headers.get(name)
    except AttributeError:
        value = None
    if value is not None:
        return value
    try:
        items = headers.items()
    except AttributeError:
        return None
    wanted = name.lower()
    for key, value in items:
        if isinstance(key, str) and key.lower() == wanted:
            return value
    return None


def _positive_number(value):
    if value is None:
        return None
    try:
        number = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or number <= 0:
        return None
    return int(number) if number.is_integer() else number


def _seconds(value):
    if value is None:
        return None
    try:
        number = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or number < 0:
        return None
    return number


def _http_date(value):
    try:
        parsed = email.utils.parsedate_to_datetime(str(value))
    except (TypeError, ValueError, IndexError):
        return None
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return max(int(parsed.timestamp()), 1)


def _message(raw):
    if not raw:
        return ''
    if isinstance(raw, (bytes, bytearray)):
        try:
            text = raw.decode('utf-8')
        except UnicodeError:
            return ''
    else:
        text = str(raw)
    try:
        obj = json.loads(text)
    except (ValueError, RecursionError):
        return ''
    if isinstance(obj, dict) and isinstance(obj.get('message'), str):
        return _brief(obj['message'])
    return ''


def _build_error(status, headers, raw, method, path, now):
    message = _message(raw)
    remaining = _header(headers, 'x-ratelimit-remaining')
    retry_header = _header(headers, 'retry-after')
    rate_limited = status == 429 or (status == 403 and (
        (remaining is not None and str(remaining).strip() == '0')
        or retry_header is not None
        or 'rate limit' in message.casefold()
        or 'abuse detection' in message.casefold()
    ))
    if rate_limited:
        candidates = []
        reset = _positive_number(_header(headers, 'x-ratelimit-reset'))
        if reset is not None:
            candidates.append(reset)
        if retry_header is not None:
            seconds = _seconds(retry_header)
            if seconds is not None:
                candidates.append(int(now) + int(math.ceil(seconds)))
            else:
                date = _http_date(retry_header)
                if date is not None:
                    candidates.append(date)
        floor = int(now) + 1
        retry_at = max(candidates) if candidates else int(now) + DEFAULT_RETRY
        retry_at = max(retry_at, floor)
        detail = f'GitHub rate limit reached for {method} {path} until {_iso(retry_at)}'
        if message:
            detail = f'{detail}: {message}'
        return APIError(status, detail, 'wait until the rate limit resets, then retry', retry_at=retry_at)
    detail = f'GitHub API returned {status} for {method} {path}'
    if message:
        detail = f'{detail}: {message}'
    if status == 401:
        action = 'renew the GitHub token with github_token_cmd, then retry'
    elif status == 403:
        action = 'give the GitHub token the access this repository needs, then retry'
    else:
        action = None
    return APIError(status, detail, action)


def _jwt_expiry(token):
    parts = token.split('.')
    if len(parts) != 3:
        return None
    payload = parts[1]
    try:
        raw = base64.urlsafe_b64decode(payload + '=' * (-len(payload) % 4))
        obj = json.loads(raw.decode('utf-8'))
    except (ValueError, TypeError, UnicodeError, RecursionError, binascii.Error):
        return None
    if not isinstance(obj, dict):
        return None
    exp = obj.get('exp')
    if isinstance(exp, bool) or not isinstance(exp, (int, float)) or not math.isfinite(exp):
        return None
    return int(exp)


def _header_expiry(headers):
    value = _header(headers, 'github-authentication-token-expiration')
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        if text.endswith(' UTC'):
            text = text[:-4].strip().replace(' ', 'T', 1) + '+00:00'
        elif text.endswith('Z'):
            text = text[:-1] + '+00:00'
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.timestamp())


class GitHub:
    def __init__(self, cfg, store):
        self.cfg = cfg
        self.store = store
        self._token = None
        self._expires = None

    def _save_expires(self, epoch):
        self._expires = None if epoch is None else int(epoch)
        self.store.save('', 'expires', self._expires)

    def _mark_expired(self):
        self._token = None
        self._save_expires(int(_now()))

    def _fetch_token(self):
        command = self.cfg.get('github_token_cmd') if isinstance(self.cfg, dict) else None
        if not isinstance(command, list) or not command or not all(isinstance(arg, str) and arg for arg in command):
            raise Error(78, 'github_token_cmd must be a command argument list', 'set github_token_cmd in the config')
        try:
            done = subprocess.run(command, capture_output=True, text=True, timeout=TOKEN_TIMEOUT)
        except FileNotFoundError as exc:
            self._save_expires(int(_now()))
            raise Error(69, f'GitHub token command not found: {command[0]}',
                        'install the token command or correct github_token_cmd, then retry') from exc
        except subprocess.TimeoutExpired as exc:
            self._save_expires(int(_now()))
            raise Error(69, 'GitHub token command did not finish',
                        'check github_token_cmd, then retry') from exc
        except (OSError, UnicodeError) as exc:
            self._save_expires(int(_now()))
            raise Error(69, f'GitHub token command could not run: {_brief(exc)}',
                        'check github_token_cmd, then retry') from exc
        if done.returncode != 0:
            self._save_expires(int(_now()))
            raise Error(69, f'GitHub token command failed with exit code {done.returncode}',
                        'check github_token_cmd and sign in again, then retry')
        token = done.stdout.strip()
        if not token or any(ch.isspace() for ch in token):
            self._save_expires(int(_now()))
            raise Error(69, 'GitHub token command printed an empty or invalid token',
                        'check github_token_cmd, then retry')
        return token

    def token(self):
        now = _now()
        if self._token is not None and (self._expires is None or self._expires > now):
            return self._token
        self._token = None
        self._expires = None
        token = self._fetch_token()
        expiry = _jwt_expiry(token)
        self._token = token
        self._save_expires(expiry)
        if expiry is not None and expiry <= now:
            self._token = None
            raise Error(69, f'GitHub token expired at {_iso(expiry)}',
                        'get a fresh token from github_token_cmd, then retry')
        return token

    def request(self, path, method='GET', data=None):
        if not isinstance(path, str) or not path.startswith('/') or path.startswith('//'):
            raise ValueError('GitHub path must start with a single /')
        if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in path):
            raise ValueError('GitHub path must not contain whitespace or control characters')
        if not isinstance(method, str) or method.upper() not in METHODS:
            raise ValueError('unsupported GitHub request method')
        method = method.upper()
        body = None
        if data is not None:
            body = json.dumps(data, allow_nan=False, separators=(',', ':')).encode('utf-8')
        retried = False
        while True:
            token = self.token()
            try:
                return self._send(path, method, body, token)
            except APIError as exc:
                if exc.status == 401:
                    self._mark_expired()
                    if not retried:
                        retried = True
                        continue
                raise

    def _send(self, path, method, body, token):
        url = API_ROOT + path
        headers = {
            'Authorization': f'Bearer {token}',
            'Accept': 'application/vnd.github+json',
            'X-GitHub-Api-Version': '2022-11-28',
            'User-Agent': 'mac-ci',
        }
        if body is not None:
            headers['Content-Type'] = 'application/json'
        request = urllib.request.Request(url, data=body, headers=headers, method=method)
        now = _now()
        try:
            response = _urlopen(request, REQUEST_TIMEOUT)
        except urllib.error.HTTPError as exc:
            try:
                raw = exc.read(65536)
            except (OSError, ValueError, http.client.HTTPException):
                raw = b''
            finally:
                close = getattr(exc, 'close', None)
                if close is not None:
                    try:
                        close()
                    except (OSError, ValueError):
                        pass
            raise _build_error(exc.code, exc.headers, raw, method, path, now) from None
        except (urllib.error.URLError, OSError, TimeoutError) as exc:
            reason = getattr(exc, 'reason', exc)
            raise APIError(0, f'GitHub did not answer for {method} {path}: {_brief(reason)}',
                           'check the network, then retry') from exc
        try:
            status = getattr(response, 'status', 200)
            status = 200 if status is None else int(status)
            response_headers = getattr(response, 'headers', None)
            raw = response.read(MAX_BODY + 1)
        except (OSError, ValueError, http.client.HTTPException) as exc:
            raise APIError(0, f'GitHub connection broke while reading {method} {path}: {_brief(exc)}',
                           'check the network, then retry') from exc
        finally:
            close = getattr(response, 'close', None)
            if close is not None:
                try:
                    close()
                except (OSError, ValueError):
                    pass
        if status < 200 or status >= 300:
            raise _build_error(status, response_headers, raw, method, path, now)
        expiry = _header_expiry(response_headers)
        if expiry is not None and expiry != self._expires:
            self._save_expires(expiry)
        if not raw:
            return None
        if isinstance(raw, (bytes, bytearray)):
            if len(raw) > MAX_BODY:
                raise APIError(status, f'GitHub response for {method} {path} is too large',
                               'check the repository data, then retry')
            try:
                text = raw.decode('utf-8')
            except UnicodeError as exc:
                raise APIError(status, f'GitHub returned invalid UTF-8 for {method} {path}',
                               'check GitHub API access, then retry') from exc
        else:
            text = str(raw)
        if not text.strip():
            return None
        try:
            return load_json(text)
        except Error as exc:
            raise APIError(status, f'GitHub returned invalid JSON for {method} {path}: {exc.detail}',
                           'check GitHub API access, then retry') from exc


__all__ = ['APIError', 'GitHub']
