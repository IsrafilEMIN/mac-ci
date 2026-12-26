import json
import sys
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from mac_ci.common import Error, ROOT
from mac_ci.records import Store


SPEC = json.loads((ROOT / 'spec/records.json').read_text())
NOW = 1798761660
STAMP = '2027-01-01T00:01:00Z'


class Records(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cfg = {'data_dir': self.root / 'data', 'log_days': 1, 'alert': [],
                    'repos': [{'name': 'org/a'}, {'name': 'org/b'}]}
        self.store = Store(self.cfg)

    @patch('mac_ci.records.time.time', return_value=NOW)
    def test_status(self, clock):
        other = Store(self.cfg)
        self.assertEqual([], list(other.logs()))
        self.assertEqual('ok', other.status()['state'])
        self.assertFalse(self.cfg['data_dir'].exists())
        self.store.save('org/a', 'last', dict(pr=3, sha='abc', code=1, time='2027-01-01T00:00:00Z'))
        self.store.save('org/a', 'waiting', [4, 8])
        self.store.save('org/a', 'rules', dict(ok=True, time=NOW - 60))
        self.store.save('', 'expires', NOW + 60)
        self.assertEqual(SPEC['status'], other.status())
        self.assertEqual([], other.get('org/b', 'waiting', []))
        for expires, state in SPEC['expires']:
            self.store.save('', 'expires', expires)
            before = self.store.state.read_bytes()
            with patch('subprocess.run', side_effect=AssertionError), patch('socket.socket', side_effect=AssertionError):
                self.assertEqual(state, other.status()['state'])
            self.assertEqual(before, self.store.state.read_bytes())
        self.store.save('org/a', 'rules', dict(ok=True, time=NOW - 0.5))
        self.assertEqual(NOW - 0.5, other.get('org/a', 'rules')['time'])

    def test_corrupt_records_are_not_overwritten(self):
        self.store.state.parent.mkdir()
        self.store.state.write_text('{')
        with self.assertRaises(Error) as failure:
            self.store.save('', 'expires', None)
        self.assertEqual(78, failure.exception.code)
        self.assertEqual('{', self.store.state.read_text())

    def test_messages_retry_in_order(self):
        target = self.root / 'events'
        self.cfg['alert'] = [sys.executable, '-c', 'raise SystemExit(1)']
        for index, (id, text, action, active) in enumerate(SPEC['messages']):
            with patch('mac_ci.records.stamp', return_value=f'2027-01-01T00:00:0{index}Z'):
                self.store.message(id, text, action)
            status = Store(self.cfg).status()
            self.assertEqual(active, [m['id'] for m in status['messages']])
            self.assertEqual('attention' if active else 'ok', status['state'])
        self.store.flush()
        self.cfg['alert'] = [sys.executable, '-c',
                             'import sys; open(sys.argv[1], "a").write(sys.stdin.read())', str(target)]
        Store(self.cfg).flush()
        Store(self.cfg).flush()
        expected = [dict(format=1, program='mac-ci', event=event, id=id, text=text, do=action,
                         since='2027-01-01T00:00:0' + ('0' if id == 'a' else '3') + 'Z')
                    for event, id, text, action in SPEC['events']]
        self.assertEqual(expected, [json.loads(line) for line in target.read_text().splitlines()])

    def test_messages_without_alert_stay_local(self):
        with patch('mac_ci.records.stamp', return_value=STAMP):
            self.store.message('note', 'hello', 'look')
        self.store.flush()
        self.assertEqual([{'id': 'note', 'text': 'hello', 'do': 'look', 'since': STAMP}],
                         self.store.status()['messages'])
        self.assertEqual([], json.loads(self.store.state.read_text())['alerts'])
        self.store.message('note')
        self.assertEqual([], self.store.status()['messages'])
        self.assertEqual('ok', self.store.status()['state'])

    @patch('mac_ci.records.time.time', return_value=NOW)
    def test_attention_and_unsafe_rules(self, clock):
        with patch('mac_ci.records.stamp', return_value=STAMP):
            self.store.message('repo:org/a', 'boom', 'fix it')
        self.store.save('org/a', 'rules', dict(ok=False, time=NOW - 5))
        status = Store(self.cfg).status()
        self.assertEqual('attention', status['state'])
        self.assertEqual([{'id': 'repo:org/a', 'text': 'boom', 'do': 'fix it', 'since': STAMP}],
                         status['messages'])
        rules = [fact['text'] for fact in status['facts'] if fact['name'] == 'org/a rules']
        self.assertEqual(['unsafe at 2027-01-01T00:00:55Z, 5s ago'], rules)

    def test_bad_inputs(self):
        with self.assertRaises(Error) as bad_level:
            self.store.log('1', 'test', 'x', 'debug')
        self.assertEqual(78, bad_level.exception.code)
        with self.assertRaises(Error) as bad_last:
            list(self.store.logs(-1))
        self.assertEqual(64, bad_last.exception.code)
        with self.assertRaises(Error) as bad_value:
            self.store.save('', 'x', float('nan'))
        self.assertEqual(78, bad_value.exception.code)

    @patch('mac_ci.records.stamp', return_value=STAMP)
    @patch('mac_ci.records.time.time', return_value=NOW)
    def test_logs(self, clock, stamp):
        expected = []
        for run, level, text in SPEC['log']:
            self.store.log(run, 'test', text, level)
            expected.append(dict(format=1, time=STAMP, run=run, level=level, block='test', text=text))
        with self.store.path.open('ab') as out:
            out.write(b'{"partial"')
        before = self.store.path.read_bytes()
        for last, run, indices in SPEC['filters']:
            self.assertEqual([expected[i] for i in indices], list(Store(self.cfg).logs(last, run)))
        self.assertEqual(before, self.store.path.read_bytes())
        self.store.log('3', 'gate', 'recovered')
        self.assertEqual('recovered', next(self.store.logs(1))['text'])

    def test_reads_do_not_prune_logs(self):
        with patch('mac_ci.records.stamp', return_value='2000-01-01T00:00:00Z'):
            self.store.log('1', 'test', 'old')
        self.assertEqual([], list(self.store.logs(0)))
        self.assertEqual(['old'], [row['text'] for row in Store(self.cfg).logs()])
        Store(self.cfg).status()
        self.assertEqual(['old'], [row['text'] for row in Store(self.cfg).logs()])
        Store(self.cfg).log('2', 'test', 'new')
        self.assertEqual(['new'], [row['text'] for row in Store(self.cfg).logs()])

    def test_readers_run_during_writes(self):
        self.store.message('live', 'initial', 'act')
        done = threading.Event()
        errors = []
        def writer():
            try:
                for index in range(30):
                    store = Store(self.cfg)
                    store.save('org/a', 'waiting', [index])
                    store.log(str(index), 'test', f'line {index}')
                    store.message('live', f'text {index}', 'act')
            except BaseException as exc:
                errors.append(exc)
            finally:
                done.set()
        def reader():
            try:
                seen = set()
                while not done.is_set():
                    status = Store(self.cfg).status()
                    self.assertEqual('attention', status['state'])
                    for row in Store(self.cfg).logs():
                        seen.add(row['run'])
                for row in Store(self.cfg).logs():
                    seen.add(row['run'])
                self.assertTrue(seen <= {str(index) for index in range(30)})
            except BaseException as exc:
                errors.append(exc)
        with patch('subprocess.run', side_effect=AssertionError), \
                patch('socket.socket', side_effect=AssertionError):
            threads = [threading.Thread(target=writer)]
            threads += [threading.Thread(target=reader) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(10)
            self.assertFalse(any(thread.is_alive() for thread in threads))
        self.assertEqual([], errors)
        final = Store(self.cfg)
        self.assertEqual([str(index) for index in range(30)],
                         [row['run'] for row in final.logs()])
        self.assertEqual([29], final.get('org/a', 'waiting'))
        self.assertEqual('text 29', final.status()['messages'][0]['text'])

    def test_follow_across_retention(self):
        with patch('mac_ci.records.stamp', return_value='2000-01-01T00:00:00Z'):
            self.store.log('1', 'test', 'old')
        self.store.log('1', 'test', 'keep')
        stream = Store(self.cfg).logs(1, '1', True)
        self.addCleanup(stream.close)
        self.assertEqual('keep', next(stream)['text'])
        writer = Store(self.cfg)
        writer.log('2', 'test', 'skip')
        writer.log('1', 'test', 'next')
        with patch('mac_ci.records.time.sleep', side_effect=[None, AssertionError('follow stalled')]):
            self.assertEqual('next', next(stream)['text'])
        self.assertEqual(['keep', 'skip', 'next'], [row['text'] for row in self.store.logs()])
