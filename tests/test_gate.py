import copy
import json
import unittest
from pathlib import Path
from unittest import mock

from mac_ci.common import Error
from mac_ci.gate import docs_only, gate, pulls
from mac_ci.github import APIError

ROOT = Path(__file__).resolve().parents[1]
SPEC = json.loads((ROOT / 'spec/gate.json').read_text())
FIXTURES = SPEC['pull_fixtures']


class FakeAPI:
    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def request(self, path, method='GET', data=None):
        self.calls.append((method, path, data))
        key = (method, path)
        if key not in self.routes:
            raise AssertionError(f'unexpected request {method} {path}')
        value = self.routes[key]
        if isinstance(value, Exception):
            raise value
        return copy.deepcopy(value)


def make_exception(info):
    if 'status' in info:
        return APIError(info['status'], info['detail'])
    return Error(info.get('code', 69), info['detail'])


def resolve_item(item):
    if isinstance(item, str) and item in FIXTURES:
        return copy.deepcopy(FIXTURES[item])
    if (isinstance(item, list) and len(item) == 2 and isinstance(item[0], str)
            and item[0] in FIXTURES and type(item[1]) is int):
        obj = copy.deepcopy(FIXTURES[item[0]])
        obj['number'] = item[1]
        return obj
    return copy.deepcopy(item)


def resolve_page(page):
    if isinstance(page, dict) and 'api_error' in page:
        return make_exception(page['api_error'])
    if isinstance(page, list):
        return [resolve_item(entry) for entry in page]
    return copy.deepcopy(page)


def page_routes(base, pages, per_page, prefix=''):
    routes = {}
    for index, page in enumerate(pages, 1):
        routes[('GET', f'{base}?{prefix}per_page={per_page}&page={index}')] = resolve_page(page)
    next_path = f'{base}?{prefix}per_page={per_page}&page={len(pages) + 1}'
    routes.setdefault(('GET', next_path), [])
    return routes


class GateTests(unittest.TestCase):
    def fail_with(self, call, code, detail_has):
        with self.assertRaises(Error) as caught:
            call()
        self.assertEqual(caught.exception.code, code)
        for text in detail_has or []:
            self.assertIn(text, caught.exception.detail)
        return caught.exception

    def test_gate_cases(self):
        repo = SPEC['repo']
        for case in SPEC['gate_cases']:
            with self.subTest(case['name']):
                pr = case['pr']
                path = f'/repos/example/widgets/pulls/{pr}'
                if 'api_error' in case:
                    routes = {('GET', path): make_exception(case['api_error'])}
                else:
                    routes = {('GET', path): resolve_item(case['pull'])}
                api = FakeAPI(routes)
                if 'expect_sha' in case:
                    if 'sha_arg' in case:
                        actual = gate(api, repo, pr, case['sha_arg'])
                    else:
                        actual = gate(api, repo, pr)
                    self.assertEqual(actual, case['expect_sha'])
                else:
                    call = (lambda: gate(api, repo, pr, case['sha_arg'])) if 'sha_arg' in case else (lambda: gate(api, repo, pr))
                    self.fail_with(call, case['expect_error'], case.get('detail_has'))
                self.assertEqual(len(api.calls), case.get('expect_calls', 1))
                self.assertEqual(api.calls[0][1], path)

    def test_config_cases(self):
        for case in SPEC['config_cases']:
            with self.subTest(case['name']):
                repo = case['repo']
                for label, call in (
                    ('gate', lambda api: gate(api, repo, SPEC['pr'])),
                    ('pulls', lambda api: pulls(api, repo)),
                    ('docs_only', lambda api: docs_only(api, repo, SPEC['pr'])),
                ):
                    with self.subTest(label):
                        api = FakeAPI({})
                        self.fail_with(lambda: call(api), 2, case['detail_has'])
                        self.assertEqual(api.calls, [])

    def test_pulls_cases(self):
        repo = SPEC['repo']
        base = '/repos/example/widgets/pulls'
        for case in SPEC['pulls_cases']:
            with self.subTest(case['name']):
                per_page = case.get('per_page', 100)
                max_pages = case.get('max_pages', 100)
                pages = case['pages']
                api = FakeAPI(page_routes(base, pages, per_page, prefix='state=open&'))
                with mock.patch.multiple('mac_ci.gate', PER_PAGE=per_page, MAX_PAGES=max_pages, MAX_FILES=3000):
                    if 'expect' in case:
                        self.assertEqual(pulls(api, repo), case['expect'])
                    else:
                        self.fail_with(lambda: pulls(api, repo), case['expect_error'], case.get('detail_has'))
                if 'expect_calls' in case:
                    self.assertEqual(len(api.calls), case['expect_calls'])

    def test_docs_cases(self):
        base = '/repos/example/widgets/pulls/7/files'
        for case in SPEC['docs_cases']:
            with self.subTest(case['name']):
                repo = case.get('repo', SPEC['repo'])
                per_page = case.get('per_page', 100)
                max_pages = case.get('max_pages', 100)
                max_files = case.get('max_files', 3000)
                pages = case['pages']
                api = FakeAPI(page_routes(base, pages, per_page))
                with mock.patch.multiple('mac_ci.gate', PER_PAGE=per_page, MAX_PAGES=max_pages, MAX_FILES=max_files):
                    if 'expect' in case:
                        self.assertEqual(docs_only(api, repo, SPEC['pr']), case['expect'])
                    else:
                        self.fail_with(lambda: docs_only(api, repo, SPEC['pr']), case['expect_error'], case.get('detail_has'))
                if 'expect_calls' in case:
                    self.assertEqual(len(api.calls), case['expect_calls'])

    def test_invalid_pr_number_is_value_error(self):
        with self.assertRaises(ValueError):
            gate(FakeAPI({}), SPEC['repo'], 0)
        with self.assertRaises(ValueError):
            docs_only(FakeAPI({}), SPEC['repo'], 0)


if __name__ == '__main__':
    unittest.main()
