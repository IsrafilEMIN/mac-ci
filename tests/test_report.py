import copy
import json
import unittest
from pathlib import Path
from unittest import mock

from mac_ci.common import Error
from mac_ci.github import APIError
from mac_ci.report import pending, report

ROOT = Path(__file__).resolve().parents[1]
SPEC = json.loads((ROOT / 'spec/report.json').read_text())


class Seq:
    def __init__(self, values):
        self.values = list(values)

    def pop(self):
        if not self.values:
            raise AssertionError('gate sequence exhausted')
        return self.values.pop(0)


class FakeAPI:
    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def request(self, path, method='GET', data=None):
        self.calls.append({'method': method, 'path': path, 'data': copy.deepcopy(data)})
        key = (method, path)
        if key not in self.routes:
            raise AssertionError(f'unexpected request {method} {path}')
        value = self.routes[key]
        if isinstance(value, Seq):
            value = value.pop()
        if isinstance(value, Exception):
            raise value
        return copy.deepcopy(value)


class StatefulAPI:
    def __init__(self, pull):
        self.pull = pull
        self.comments = []
        self.statuses = []
        self.calls = []
        self.next_id = 100

    def request(self, path, method='GET', data=None):
        self.calls.append((method, path, copy.deepcopy(data)))
        if method == 'GET' and path == '/repos/example/widgets/pulls/7':
            return copy.deepcopy(self.pull)
        if method == 'GET' and path == '/repos/example/widgets/issues/7/comments?per_page=100&page=1':
            return copy.deepcopy(self.comments)
        if method == 'POST' and path == '/repos/example/widgets/issues/7/comments':
            self.next_id += 1
            item = {'id': self.next_id, 'body': data['body'], 'user': {'login': 'mac-ci[bot]', 'type': 'Bot'}}
            self.comments.append(item)
            return copy.deepcopy(item)
        if method == 'PATCH' and path.startswith('/repos/example/widgets/issues/comments/'):
            comment_id = int(path.rsplit('/', 1)[1])
            for item in self.comments:
                if item['id'] == comment_id:
                    item['body'] = data['body']
                    return copy.deepcopy(item)
            raise AssertionError(f'missing comment {comment_id}')
        if method == 'POST' and path.startswith('/repos/example/widgets/statuses/'):
            self.statuses.append(copy.deepcopy(data))
            return {'id': len(self.statuses)}
        raise AssertionError(f'unexpected stateful request {method} {path}')


def make_exception(info):
    if 'status' in info:
        return APIError(info['status'], info['detail'])
    return Error(info.get('code', 69), info['detail'])


def route_entry(entry):
    if isinstance(entry, str) and entry in SPEC:
        return copy.deepcopy(SPEC[entry])
    if isinstance(entry, dict) and 'api_error' in entry:
        return make_exception(entry['api_error'])
    return copy.deepcopy(entry)


def report_routes(case):
    repo = case.get('repo', SPEC['repo'])
    repo_name = repo['name'] if isinstance(repo, dict) and isinstance(repo.get('name'), str) else 'example/widgets'
    pr = case.get('pr', SPEC['pr'])
    sha = case.get('sha', SPEC['sha'])
    per_page = case.get('per_page', 100)
    pages = case.get('comment_pages', [[]])
    routes = {}
    comments_base = f'/repos/{repo_name}/issues/{pr}/comments'
    for index, page in enumerate(pages, 1):
        path = f'{comments_base}?per_page={per_page}&page={index}'
        if isinstance(page, dict) and 'api_error' in page:
            routes[('GET', path)] = make_exception(page['api_error'])
        else:
            routes[('GET', path)] = copy.deepcopy(page)
    routes.setdefault(('GET', f'{comments_base}?per_page={per_page}&page={len(pages) + 1}'), [])
    gate_path = f'/repos/{repo_name}/pulls/{pr}'
    if 'gate_sequence' in case:
        routes[('GET', gate_path)] = Seq([route_entry(entry) for entry in case['gate_sequence']])
    elif 'gate_error' in case:
        routes[('GET', gate_path)] = make_exception(case['gate_error'])
    elif 'gate' in case:
        routes[('GET', gate_path)] = copy.deepcopy(SPEC[case['gate']])
    else:
        routes[('GET', gate_path)] = copy.deepcopy(case.get('pull', SPEC['pull']))
    routes[('POST', comments_base)] = {'id': 500}
    for page in pages:
        if isinstance(page, list):
            for item in page:
                if isinstance(item, dict) and type(item.get('id')) is int:
                    comment_id = item['id']
                    routes.setdefault(('PATCH', f'/repos/{repo_name}/issues/comments/{comment_id}'), {'id': comment_id})
    if 'patch_error' in case:
        comment_id = case.get('patch_id', 55)
        routes[('PATCH', f'/repos/{repo_name}/issues/comments/{comment_id}')] = make_exception(case['patch_error'])
    status_path = f'/repos/{repo_name}/statuses/{sha}'
    if 'status_error' in case:
        routes[('POST', status_path)] = make_exception(case['status_error'])
    else:
        routes[('POST', status_path)] = {'id': 1}
    return routes


def index_of(calls, target):
    for index, call in enumerate(calls):
        if call is target:
            return index
    raise AssertionError('call not found')


class ReportTests(unittest.TestCase):
    def call_report(self, case):
        repo = case.get('repo', SPEC['repo'])
        pr = case.get('pr', SPEC['pr'])
        sha = case.get('sha', SPEC['sha'])
        status_name = case.get('status_name', SPEC['status_name'])
        result = case.get('result', SPEC['default_result'])
        per_page = case.get('per_page', 100)
        max_pages = case.get('max_pages', 100)
        api = FakeAPI(report_routes(case))
        returned = None
        error = None
        with mock.patch.multiple('mac_ci.report', PER_PAGE=per_page, MAX_PAGES=max_pages):
            try:
                returned = report(api, repo, pr, sha, status_name, result)
            except Exception as exc:
                error = exc
        return returned, error, api

    def fail_with(self, error, code, detail_has):
        self.assertIsNotNone(error, 'expected an error')
        self.assertIsInstance(error, Error)
        self.assertEqual(error.code, code)
        for text in detail_has or []:
            self.assertIn(text, error.detail)

    def comment_writes(self, calls):
        return [call for call in calls if call['method'] in ('POST', 'PATCH')
                and call['path'].startswith('/repos/example/widgets/issues/')]

    def status_calls(self, calls):
        return [call for call in calls if call['method'] == 'POST'
                and call['path'].startswith('/repos/example/widgets/statuses/')]

    def test_result_cases(self):
        for case in SPEC['result_cases']:
            with self.subTest(case['name']):
                returned, error, api = self.call_report(case)
                self.assertIsNone(error)
                self.assertIsNone(returned)
                calls = api.calls
                gate_path = '/repos/example/widgets/pulls/7'
                gate_calls = [i for i, call in enumerate(calls)
                              if call['method'] == 'GET' and call['path'] == gate_path]
                self.assertEqual(len(gate_calls), 2)
                writes = self.comment_writes(calls)
                self.assertEqual(len(writes), 1)
                write = writes[0]
                write_index = index_of(calls, write)
                status = self.status_calls(calls)
                self.assertEqual(len(status), 1)
                status_index = index_of(calls, status[0])
                self.assertEqual(gate_calls[0], write_index - 1)
                self.assertEqual(gate_calls[1], write_index + 1)
                self.assertEqual(status_index, write_index + 2)
                comment_reads = [i for i, call in enumerate(calls)
                                 if call['method'] == 'GET' and call['path'].startswith('/repos/example/widgets/issues/7/comments')]
                self.assertTrue(comment_reads)
                self.assertTrue(all(i < gate_calls[0] for i in comment_reads))
                body = write['data']['body']
                data = status[0]['data']
                self.assertTrue(body.startswith('<!-- mac-local -->\n'))
                self.assertEqual(data['state'], case['expect_state'])
                self.assertEqual(data['context'], case.get('status_name', SPEC['status_name']))
                self.assertLessEqual(len(data['description']), 140)
                self.assertTrue(data['description'])
                for text in case.get('description_has', []):
                    self.assertIn(text, data['description'])
                for text in case.get('comment_has', []):
                    self.assertIn(text, body)
                for text in case.get('comment_not_contains', []):
                    self.assertNotIn(text, body)

    def test_malformed_result_cases(self):
        for case in SPEC['malformed_result_cases']:
            with self.subTest(case['name']):
                returned, error, api = self.call_report(case)
                self.assertIsNone(returned)
                self.fail_with(error, 70, case['detail_has'])
                self.assertEqual(api.calls, [])

    def test_invalid_arg_cases(self):
        for case in SPEC['invalid_arg_cases']:
            with self.subTest(case['name']):
                returned, error, api = self.call_report(case)
                self.assertIsNone(returned)
                if case.get('expect_value_error'):
                    self.assertIsInstance(error, ValueError)
                    self.assertNotIsInstance(error, Error)
                else:
                    self.fail_with(error, case['expect_error'], case['detail_has'])
                self.assertEqual(api.calls, [])

    def test_comment_cases(self):
        for case in SPEC['comment_cases']:
            with self.subTest(case['name']):
                returned, error, api = self.call_report(case)
                if 'expect_error' in case:
                    self.assertIsNone(returned)
                    self.fail_with(error, case['expect_error'], case.get('detail_has'))
                    if 'expect_comment_writes' in case:
                        self.assertEqual(len(self.comment_writes(api.calls)), case['expect_comment_writes'])
                    if 'expect_status_attempt' in case:
                        expected = 1 if case['expect_status_attempt'] else 0
                        self.assertEqual(len(self.status_calls(api.calls)), expected)
                else:
                    self.assertIsNone(error)
                    self.assertIsNone(returned)
                    writes = self.comment_writes(api.calls)
                    self.assertEqual(len(writes), 1)
                    write = writes[0]
                    expected = case['expect_write']
                    self.assertEqual(write['method'], expected['method'])
                    self.assertEqual(write['path'], expected['path'])
                    body = write['data']['body']
                    self.assertTrue(body.startswith('<!-- mac-local -->\n'))
                    for text in expected.get('contains', []):
                        self.assertIn(text, body)
                    for text in expected.get('not_contains', []):
                        self.assertNotIn(text, body)
                    status = self.status_calls(api.calls)
                    if case.get('expect_status'):
                        self.assertEqual(len(status), 1)
                        self.assertEqual(status[0]['data']['state'], 'success')
                if 'expect_calls' in case:
                    self.assertEqual(len(api.calls), case['expect_calls'])

    def test_stale_cases(self):
        for case in SPEC['stale_cases']:
            with self.subTest(case['name']):
                returned, error, api = self.call_report(case)
                self.assertIsNone(returned)
                self.fail_with(error, case['expect_error'], case.get('detail_has'))
                self.assertEqual(len(self.comment_writes(api.calls)), case.get('expect_comment_writes', 0))
                self.assertEqual(len(self.status_calls(api.calls)), case.get('expect_status_writes', 0))

    def test_pending_cases(self):
        for case in SPEC['pending_cases']:
            with self.subTest(case['name']):
                repo = case.get('repo', SPEC['repo'])
                sha = case.get('sha', SPEC['sha'])
                status_name = case.get('status_name', SPEC['status_name'])
                repo_name = repo['name'] if isinstance(repo, dict) and isinstance(repo.get('name'), str) else 'example/widgets'
                path = f'/repos/{repo_name}/statuses/{sha}'
                routes = {}
                if 'api_error' in case:
                    routes[('POST', path)] = make_exception(case['api_error'])
                else:
                    routes[('POST', path)] = {'id': 1}
                api = FakeAPI(routes)
                returned = None
                error = None
                try:
                    returned = pending(api, repo, sha, status_name)
                except Exception as exc:
                    error = exc
                if 'expect_error' in case:
                    self.assertIsNone(returned)
                    self.fail_with(error, case['expect_error'], case.get('detail_has'))
                else:
                    self.assertIsNone(error)
                    self.assertIsNone(returned)
                    self.assertEqual(api.calls[0]['method'], 'POST')
                    self.assertEqual(api.calls[0]['path'], path)
                    self.assertEqual(api.calls[0]['data'], case['expect_data'])
                if 'expect_calls' in case:
                    self.assertEqual(len(api.calls), case['expect_calls'])

    def test_idempotent_cases(self):
        repo = SPEC['repo']
        for case in SPEC['idempotent_cases']:
            with self.subTest(case['name']):
                api = StatefulAPI(copy.deepcopy(SPEC['pull']))
                for result in case['results']:
                    self.assertIsNone(report(api, repo, SPEC['pr'], SPEC['sha'], SPEC['status_name'], result))
                self.assertEqual(len(api.comments), 1)
                self.assertEqual(len(api.statuses), len(case['results']))
                self.assertEqual([status['state'] for status in api.statuses], case['expect_states'])
                body = api.comments[0]['body']
                self.assertTrue(body.startswith('<!-- mac-local -->\n'))
                for text in case.get('comment_has', []):
                    self.assertIn(text, body)
                for text in case.get('comment_not_contains', []):
                    self.assertNotIn(text, body)
                gate_calls = [call for call in api.calls if call[0] == 'GET' and call[1] == '/repos/example/widgets/pulls/7']
                comment_reads = [call for call in api.calls if call[0] == 'GET'
                                 and call[1].startswith('/repos/example/widgets/issues/7/comments')]
                comment_posts = [call for call in api.calls if call[0] == 'POST'
                                 and call[1] == '/repos/example/widgets/issues/7/comments']
                comment_patches = [call for call in api.calls if call[0] == 'PATCH'
                                   and call[1].startswith('/repos/example/widgets/issues/comments/')]
                status_posts = [call for call in api.calls if call[0] == 'POST'
                                and call[1].startswith('/repos/example/widgets/statuses/')]
                self.assertEqual(len(gate_calls), 2 * len(case['results']))
                self.assertEqual(len(comment_reads), len(case['results']))
                self.assertEqual(len(comment_posts), 1)
                self.assertEqual(len(comment_patches), len(case['results']) - 1)
                self.assertEqual(len(status_posts), len(case['results']))


if __name__ == '__main__':
    unittest.main()
