import json
import tempfile
import unittest
from contextlib import ExitStack, nullcontext
from pathlib import Path
from unittest.mock import patch

from mac_ci.common import Error, ROOT
from mac_ci.records import Store
from mac_ci.run import run
from mac_ci.watch import check_rules, watch

SPEC = json.loads((ROOT / 'spec/scheduler.json').read_text())


class Scheduler(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        folder = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.repo, self.other = [{'name': 'example/' + name, 'authors': ['dev'], 'default_branch': 'trunk'}
                                 for name in ('one', 'two')]
        self.cfg = dict(data_dir=folder, repos=[self.repo, self.other], interval=10,
                        status_name='local', alert=[], log_days=30)
        self.store = Store(self.cfg)
        self.name = self.repo['name']
        self.clock = self.replace('time.time', return_value=0)
        self.rules = self.replace('mac_ci.watch.rules', return_value=True)
        self.pulls = self.replace('mac_ci.watch.pulls', return_value=[])
        self.heads = {1: 'a'}
        self.replace('mac_ci.watch.gate', side_effect=lambda api, repo, pr: self.heads[pr])
        self.gate = self.replace('mac_ci.run.gate', side_effect=lambda api, repo, pr, sha: sha or 'a')
        self.docs = self.replace('mac_ci.run.docs_only', return_value=False)
        self.recipe = self.replace('mac_ci.run.recipe', return_value={'command': ['check']})
        self.checkout = self.replace('mac_ci.run.checkout', return_value=nullcontext(folder))
        self.pending = self.replace('mac_ci.run.pending')
        self.test = self.replace('mac_ci.run.test', return_value=dict(code=0, planned=1, passed=1, failed=0))
        self.report = self.replace('mac_ci.run.report')

    def replace(self, path, **options):
        return self.stack.enter_context(patch(path, **options))

    def round(self, elapsed):
        self.clock.return_value = elapsed
        watch(self.cfg, self.store, None, once=True)

    def test_results_and_events(self):
        for case in SPEC['run']:
            with self.subTest(case=case['name']):
                name = 'example/' + case['name'].replace(' ', '-')
                repo = {**self.repo, 'name': name}
                store = Store({**self.cfg, 'repos': [repo], 'data_dir': self.cfg['data_dir'] / name})
                self.recipe.side_effect = self.report.side_effect = None
                self.report.reset_mock()
                self.pending.reset_mock()
                self.checkout.reset_mock()
                self.docs.return_value = case.get('result', {}).get('skipped', False)
                code = case['code']
                if 'error' in case:
                    self.test.side_effect = None
                    getattr(self, case['error']).side_effect = Error(code, case['name'])
                    with self.assertRaises(Error) as error:
                        run(self.cfg, store, None, repo, 1, 'manual')
                    self.assertEqual(error.exception.code, code)
                    self.assertFalse(store.get(name, 'tested'))
                    self.assertEqual(bool(store.get(name, 'retry')), code != 2)
                else:
                    expected = dict(case['result'], code=code)
                    self.test.return_value = expected
                    result = run(self.cfg, store, None, repo, 1, 'manual')
                    self.assertEqual(result, dict(expected, sha='a'))
                    self.report.assert_called_once_with(None, repo, 1, 'a', 'local', expected)
                    self.assertEqual(store.get(name, 'last')['code'], code)
                    self.assertIn('a', store.get(name, 'tested'))
                    self.assertIn('PR #1 a', store.status()['facts'][0]['text'])
                if not self.docs.return_value and case.get('error') != 'recipe':
                    self.pending.assert_called_once_with(None, repo, 'a', 'local')
                else:
                    self.pending.assert_not_called()
                if self.docs.return_value or case.get('error') == 'recipe':
                    self.checkout.assert_not_called()
                level = 'info' if code in (0, 2) else 'error'
                self.assertIn((case['block'], level), [(r['block'], r['level']) for r in store.logs(run='manual')])
                self.assertEqual(store.status()['state'], 'ok' if code in (0, 2) else 'attention')

    def test_first_pending_failure_is_recorded_before_test(self):
        self.docs.return_value = False
        self.test.side_effect = Error(1, 'cannot write test log')
        self.pulls.side_effect = lambda api, repo: [1] if repo == self.repo else []
        self.round(0)
        self.pending.assert_called_once_with(None, self.repo, 'a', 'local')
        self.report.assert_called_once_with(None, self.repo, 1, 'a', 'local',
                                            {'code': 1, 'planned': 0, 'passed': 0, 'failed': 0})
        self.assertFalse(self.store.get(self.name, 'tested'))
        self.assertEqual(self.store.get(self.name, 'retry')['count'], 1)
        self.assertEqual(self.store.status()['state'], 'attention')
        self.assertEqual([(r['block'], r['level']) for r in self.store.logs() if r['level'] == 'error'],
                         [('test', 'error')])

    def test_turns_stored_heads_daily_rules_and_waiting(self):
        self.rules.return_value = False
        self.pulls.side_effect = lambda api, repo: list(self.heads)
        for row in SPEC['rounds']:
            self.heads = {int(pr): sha for pr, sha in row['heads'].items()}
            self.report.reset_mock()
            self.round(row['time'])
            self.assertEqual([(c.args[1], c.args[2], c.args[3]) for c in self.report.call_args_list],
                             [(repo, pr, self.heads[pr]) for repo in self.cfg['repos'] for pr in row['runs']])
            self.assertEqual(self.store.get(self.name, 'waiting', []), row['waiting'])
        ids = [c.args[3] for c in self.test.call_args_list]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertTrue(any(r['block'] == 'watch' and r['level'] == 'info'
                            and 'already tested' in r['text'] for r in self.store.logs()))
        self.assertEqual(self.rules.call_count, 4)
        self.assertFalse(self.store.get(self.name, 'rules')['ok'])
        self.assertEqual(self.store.status()['state'], 'attention')
        self.rules.return_value = True
        check_rules(self.cfg, self.store, None)
        self.assertEqual(self.store.status()['state'], 'ok')

    def test_isolated_backoff_reset_and_recovery(self):
        attempts = []

        def pulls(api, repo):
            if repo == self.other:
                return [1]
            attempts.append(self.clock.return_value)
            if len(attempts) <= 3:
                raise Error(69, 'offline', retry_at=90 if len(attempts) == 3 else 0)
            return []

        self.pulls.side_effect = pulls
        for row in SPEC['backoff']:
            self.round(row['time'])
            self.assertEqual(len(attempts), row['attempts'])
            self.assertEqual(self.store.get(self.other['name'], 'tested'), ['a'])
        self.assertEqual(self.store.status()['state'], 'ok')
        self.assertFalse(self.store.get(self.name, 'retry'))

    def test_recipe_failure_survives_successful_poll(self):
        self.pulls.side_effect = lambda api, repo: [1] if repo == self.repo else []
        self.recipe.side_effect = [Error(78, 'no recipe'), Error(78, 'no recipe'),
                                   Error(69, 'offline', retry_at=90), {'command': ['check']}]
        with patch.object(self.store, 'message', wraps=self.store.message) as messages:
            for row in SPEC['backoff']:
                self.round(row['time'])
                self.assertEqual(self.recipe.call_count, row['attempts'])
            cleared = [c for c in messages.call_args_list if c.args == ('retry:' + self.name,)]
            self.assertEqual(len(cleared), 1)
        self.assertEqual(self.store.status()['state'], 'ok')
        self.report.assert_called_once()

    def test_round_flushes_and_stop_passes_through(self):
        with patch.object(self.store, 'flush', wraps=self.store.flush) as flush:
            self.round(0)
            self.assertEqual(flush.call_count, 1)
        with patch('time.sleep', side_effect=SystemExit(143)) as sleeping:
            with self.assertRaises(SystemExit) as stopped:
                watch(self.cfg, self.store, None)
        self.assertEqual(stopped.exception.code, 143)
        sleeping.assert_called_once_with(10)

    def test_rules_continue_after_network_failure(self):
        self.rules.side_effect = [Error(69, 'offline'), True]
        with self.assertRaises(Error) as caught:
            check_rules(self.cfg, self.store, None)
        self.assertEqual(caught.exception.code, 69)
        self.assertTrue(self.store.get(self.other['name'], 'rules')['ok'])
        self.assertIsNone(self.store.get(self.name, 'rules'))

    def test_rechecks_head_after_fetch_before_pending(self):
        self.gate.side_effect = ['a', Error(2, 'pull request closed')]
        with self.assertRaises(Error) as caught:
            run(self.cfg, self.store, None, self.repo, 1, 'manual')
        self.assertEqual(caught.exception.code, 2)
        self.pending.assert_not_called()
        self.test.assert_not_called()
        self.report.assert_not_called()
        self.assertFalse(self.store.get(self.name, 'tested'))
        self.assertEqual([(r['block'], r['level']) for r in self.store.logs(run='manual')],
                         [('gate', 'info')])

    def test_tested_history_is_bounded(self):
        old = [f'{i:040x}' for i in range(500)]
        self.store.save(self.name, 'tested', old)
        run(self.cfg, self.store, None, self.repo, 1, 'manual')
        tested = self.store.get(self.name, 'tested')
        self.assertLess(len(tested), 500)
        self.assertEqual(tested[-1], 'a')
        self.assertIn(old[-1], tested)
        self.assertNotIn(old[0], tested)

    def test_invalid_test_resolves_pending_and_retries_same_head(self):
        self.test.side_effect = Error(78, 'invalid command')
        self.pulls.side_effect = lambda api, repo: [1] if repo == self.repo else []
        self.round(0)
        self.report.assert_called_once_with(None, self.repo, 1, 'a', 'local',
                                            dict(code=78, planned=0, passed=0, failed=0))
        self.assertFalse(self.store.get(self.name, 'tested'))
        self.test.side_effect = None
        self.round(10)
        self.assertEqual(self.store.get(self.name, 'tested'), ['a'])
        self.assertEqual(self.store.status()['state'], 'ok')

    def test_pending_interrupted_manual_rerun_retries(self):
        self.store.save(self.name, 'tested', ['a'])
        self.test.side_effect = SystemExit(143)
        with self.assertRaises(SystemExit):
            run(self.cfg, self.store, None, self.repo, 1, 'manual')
        self.test.side_effect = None
        self.pulls.side_effect = [[1], []]
        self.round(0)
        self.report.assert_called_once_with(None, self.repo, 1, 'a', 'local', self.test.return_value)
