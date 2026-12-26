import copy
import json
import unittest
from pathlib import Path
from unittest import mock

from mac_ci.common import Error
from mac_ci.github import APIError
from mac_ci.rules import rules

ROOT = Path(__file__).resolve().parents[1]
SPEC = json.loads((ROOT / 'spec/rules.json').read_text())
DETAILS = SPEC['details']
PROTECTIONS = SPEC['protections']
META_PATH = '/repos/example/widgets'
LIST_BASE = '/repos/example/widgets/rulesets'
PROTECTION_PATH = '/repos/example/widgets/branches/trunk/protection'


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


def build_routes(case, per_page):
    routes = {}
    if 'meta_error' in case:
        routes[('GET', META_PATH)] = make_exception(case['meta_error'])
    elif 'meta_value' in case:
        routes[('GET', META_PATH)] = copy.deepcopy(case['meta_value'])
    else:
        routes[('GET', META_PATH)] = copy.deepcopy(case.get('meta', SPEC['meta']))
    first_list = f'{LIST_BASE}?per_page={per_page}&page=1'
    if 'list_error' in case:
        routes[('GET', first_list)] = make_exception(case['list_error'])
    elif 'list_value' in case:
        routes[('GET', first_list)] = copy.deepcopy(case['list_value'])
    elif 'ruleset_pages' in case:
        pages = case['ruleset_pages']
        for index, page in enumerate(pages, 1):
            value = make_exception(page['api_error']) if isinstance(page, dict) and 'api_error' in page else copy.deepcopy(page)
            routes[('GET', f'{LIST_BASE}?per_page={per_page}&page={index}')] = value
        next_page = f'{LIST_BASE}?per_page={per_page}&page={len(pages) + 1}'
        routes.setdefault(('GET', next_page), [])
    else:
        routes[('GET', first_list)] = copy.deepcopy(case.get('rulesets', []))
        next_page = f'{LIST_BASE}?per_page={per_page}&page=2'
        routes.setdefault(('GET', next_page), [])
    for ruleset_id, ref in case.get('details', {}).items():
        path = f'{LIST_BASE}/{ruleset_id}'
        if isinstance(ref, str) and ref in DETAILS:
            routes[('GET', path)] = copy.deepcopy(DETAILS[ref])
        elif isinstance(ref, dict) and 'api_error' in ref:
            routes[('GET', path)] = make_exception(ref['api_error'])
        else:
            routes[('GET', path)] = copy.deepcopy(ref)
    if 'protection' in case:
        ref = case['protection']
        if isinstance(ref, str) and ref in PROTECTIONS:
            routes[('GET', PROTECTION_PATH)] = copy.deepcopy(PROTECTIONS[ref])
        elif isinstance(ref, dict) and 'api_error' in ref:
            routes[('GET', PROTECTION_PATH)] = make_exception(ref['api_error'])
        else:
            routes[('GET', PROTECTION_PATH)] = copy.deepcopy(ref)
    else:
        routes[('GET', PROTECTION_PATH)] = APIError(
            404, f'GitHub API returned 404 for GET {PROTECTION_PATH}: Not Found')
    return routes


class RulesTests(unittest.TestCase):
    def test_cases(self):
        for case in SPEC['cases']:
            with self.subTest(case['name']):
                per_page = case.get('per_page', 100)
                max_pages = case.get('max_pages', 100)
                api = FakeAPI(build_routes(case, per_page))
                with mock.patch.multiple('mac_ci.rules', PER_PAGE=per_page, MAX_PAGES=max_pages):
                    if 'expect' in case:
                        self.assertEqual(rules(api, SPEC['repo'], SPEC['status_name']), case['expect'])
                    else:
                        with self.assertRaises(Error) as caught:
                            rules(api, SPEC['repo'], SPEC['status_name'])
                        error = caught.exception
                        self.assertEqual(error.code, case['expect_error'])
                        for text in case.get('detail_has', []):
                            self.assertIn(text, error.detail)
                        if 'error_status' in case:
                            self.assertEqual(getattr(error, 'status', None), case['error_status'])
                if 'expect_calls' in case:
                    self.assertEqual(len(api.calls), case['expect_calls'])

    def test_config_cases(self):
        for case in SPEC['config_cases']:
            with self.subTest(case['name']):
                repo = case.get('repo', SPEC['repo'])
                status_name = case.get('status_name', SPEC['status_name'])
                api = FakeAPI({})
                self.assertFalse(rules(api, repo, status_name))
                self.assertEqual(api.calls, [])


if __name__ == '__main__':
    unittest.main()
