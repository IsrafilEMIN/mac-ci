import base64
import io
import json
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

from mac_ci.common import Error
from mac_ci.github import GitHub, _NoRedirect

ROOT = Path(__file__).resolve().parents[1]
SPEC = json.loads((ROOT / 'spec/github.json').read_text())


class FakeStore:
    def __init__(self):
        self.saved = {}

    def save(self, repo_name, key, value):
        self.saved[(repo_name, key)] = value


class FakeResponse:
    def __init__(self, item):
        self.status = item.get('status', 200)
        self.headers = item.get('headers', {})
        self.closed = False
        if 'raw' in item:
            raw = item['raw']
            self.body = raw.encode('utf-8') if isinstance(raw, str) else raw
        elif item.get('body') is not None:
            self.body = json.dumps(item['body']).encode('utf-8')
        else:
            self.body = b''

    def read(self, size):
        return self.body[:size]

    def close(self):
        self.closed = True


def build_jwt(exp):
    payload = base64.urlsafe_b64encode(json.dumps({'exp': exp}).encode()).decode().rstrip('=')
    return 'e30.' + payload + '.sig'


def token_command(tmpdir, case):
    if case.get('no_token_cmd'):
        return None
    if 'token_cmd' in case:
        info = case['token_cmd']
        if 'exit' in info:
            return [sys.executable, '-c', f'import sys; sys.exit({info["exit"]})']
        if 'print' in info:
            return [sys.executable, '-c', f'import sys; sys.stdout.write({json.dumps(info["print"])})']
    if 'jwt_exp' in case:
        tokens = [build_jwt(case['jwt_exp'])]
    else:
        tokens = list(case.get('tokens', []))
    script = Path(tmpdir) / 'token_command.py'
    data = Path(tmpdir) / 'tokens.json'
    counter = Path(tmpdir) / 'tokens.count'
    data.write_text(json.dumps(tokens))
    script.write_text(
        'import json, pathlib, sys\n'
        'p = pathlib.Path(sys.argv[1])\n'
        'counter = pathlib.Path(sys.argv[2])\n'
        'n = int(counter.read_text()) if counter.exists() else 0\n'
        'counter.write_text(str(n + 1))\n'
        'items = json.loads(p.read_text())\n'
        'if n >= len(items):\n'
        '    raise SystemExit(9)\n'
        'sys.stdout.write(items[n] + "\\n")\n'
    )
    return [sys.executable, str(script), str(data), str(counter)]


class GitHubTests(unittest.TestCase):
    def execute(self, case, action):
        with tempfile.TemporaryDirectory() as tmp:
            command = token_command(tmp, case)
            cfg = {} if command is None else {'github_token_cmd': command}
            store = FakeStore()
            api = GitHub(cfg, store)
            scripted = list(case.get('responses', []))
            calls = []

            def fake_urlopen(request, timeout):
                calls.append({
                    'method': request.get_method(),
                    'path': request.full_url.removeprefix('https://api.github.com'),
                    'url': request.full_url,
                    'auth': request.get_header('Authorization'),
                    'content_type': request.get_header('Content-type'),
                    'data': json.loads(request.data.decode('utf-8')) if request.data else None,
                    'timeout': timeout,
                })
                if not scripted:
                    raise AssertionError(f'unexpected HTTP request {request.full_url}')
                item = scripted.pop(0)
                if 'network_error' in item:
                    raise urllib.error.URLError(item['network_error'])
                response = FakeResponse(item)
                if response.status >= 400:
                    raise urllib.error.HTTPError(
                        request.full_url, response.status, 'error', response.headers,
                        io.BytesIO(response.body),
                    )
                return response

            result = None
            error = None
            now = case.get('now', SPEC.get('now', 1700000000))
            with mock.patch('mac_ci.github._urlopen', side_effect=fake_urlopen), \
                    mock.patch('mac_ci.github._now', return_value=now):
                try:
                    if action == 'token':
                        result = api.token()
                        for _ in range(case.get('repeat', 1) - 1):
                            result = api.token()
                    elif action == 'path_invalid':
                        api.request(case['path'], method=case.get('method', 'GET'))
                    else:
                        result = api.request(case['path'], method=case.get('method', 'GET'), data=case.get('data'))
                except Exception as exc:
                    error = exc
            return result, error, store, calls

    def check_error(self, case, error):
        self.assertIsNotNone(error, 'expected an error')
        self.assertIsInstance(error, Error)
        expected = case['expect_error']
        self.assertEqual(error.code, expected['code'])
        if 'status' in expected:
            self.assertEqual(getattr(error, 'status', None), expected['status'])
        if 'retry_at' in expected:
            self.assertEqual(error.retry_at, expected['retry_at'])
        for text in expected.get('detail_has', []):
            self.assertIn(text, error.detail)
        if 'action_has' in expected:
            self.assertIn(expected['action_has'], error.action)

    def check_saved(self, case, store):
        if case.get('expect_expires_missing'):
            self.assertNotIn(('', 'expires'), store.saved)
        elif 'expect_expires' in case:
            self.assertIn(('', 'expires'), store.saved)
            self.assertEqual(store.saved[('', 'expires')], case['expect_expires'])

    def check_calls(self, case, calls):
        expected_calls = case.get('expect_calls')
        if expected_calls is None:
            return
        self.assertEqual(len(calls), len(expected_calls))
        for actual, expected in zip(calls, expected_calls):
            self.assertEqual(actual['method'], expected['method'])
            self.assertEqual(actual['path'], expected['path'])
            self.assertEqual(actual['auth'], expected['auth'])
            self.assertTrue(actual['url'].startswith('https://api.github.com/'))
            self.assertEqual(actual['timeout'], 30)
            if 'content_type' in expected:
                self.assertEqual(actual['content_type'], expected['content_type'])
            if 'data' in expected:
                self.assertEqual(actual['data'], expected['data'])

    def test_request_cases(self):
        for case in SPEC['request_cases']:
            with self.subTest(case['name']):
                result, error, store, calls = self.execute(case, 'request')
                if 'expect_error' in case:
                    self.check_error(case, error)
                else:
                    self.assertIsNone(error)
                    self.assertEqual(result, case['expect'])
                self.check_saved(case, store)
                self.check_calls(case, calls)

    def test_token_cases(self):
        for case in SPEC['token_cases']:
            with self.subTest(case['name']):
                result, error, store, calls = self.execute(case, 'token')
                if 'expect_error' in case:
                    self.check_error(case, error)
                else:
                    self.assertIsNone(error)
                    self.assertEqual(result, case['expect_token'])
                self.assertEqual(calls, [])
                self.check_saved(case, store)

    def test_invalid_cases(self):
        for case in SPEC['invalid_cases']:
            with self.subTest(case['name']):
                result, error, store, calls = self.execute(case, 'path_invalid')
                self.assertIsNone(result)
                self.assertIsInstance(error, ValueError)
                self.assertNotIsInstance(error, Error)
                self.assertEqual(calls, [])

    def test_redirect_cases(self):
        for case in SPEC['redirect_cases']:
            with self.subTest(case['name']):
                request = urllib.request.Request('https://api.github.com/repos/example/widgets')
                request.add_header('Authorization', 'Bearer secret-token')
                with self.assertRaises(urllib.error.HTTPError) as caught:
                    _NoRedirect().redirect_request(request, None, case['code'], 'Found', {}, case['url'])
                caught.exception.close()
                self.assertEqual(caught.exception.code, case['code'])


if __name__ == '__main__':
    unittest.main()
