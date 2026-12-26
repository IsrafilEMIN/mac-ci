import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mac_ci import cli
from mac_ci.common import ROOT, Error, load_json
from mac_ci.config import settings
from mac_ci.records import Store

SPEC = json.loads((ROOT / 'spec/cli.json').read_text())
CODES = json.loads((ROOT / 'spec/exit-codes.json').read_text())


class Interface(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'settings.yml'
        self.example = json.loads((ROOT / 'example-config.yml').read_text())
        self.example['data_dir'] = str(self.path.parent / 'records')
        self.path.write_text(json.dumps(self.example))
        self.cfg, _ = settings(self.path)

    def invoke(self, *args):
        return subprocess.run([str(ROOT / 'mac-ci'), *args, '--json'], capture_output=True,
                              text=True, timeout=5, env=dict(os.environ, HOME=str(self.path.parent)))

    def test_example_without_network_or_credentials(self):
        for key, value in SPEC['defaults'].items():
            self.assertEqual(self.cfg[key], value)
        status = self.invoke('--config', str(ROOT / 'example-config.yml'), 'status')
        self.assertEqual(status.returncode, 0, status.stdout)
        self.assertLessEqual(set(SPEC['status']), json.loads(status.stdout).keys())
        self.assertEqual(json.loads(self.invoke('help', 'exits').stdout)['exits'], CODES)

    def test_invalid(self):
        for key, value in SPEC['invalid'].items():
            with self.subTest(key=key):
                cfg = json.loads(json.dumps(self.example))
                target = cfg['repos'][0] if '.' in key else cfg
                field = key.split('.')[-1]
                target[field] = value
                self.path.write_text(json.dumps(cfg))
                with self.assertRaises(Error) as caught:
                    settings(self.path)
                self.assertEqual(caught.exception.code, 78)
                self.assertIn(field, str(caught.exception))
        for text in ('{"repos":[],"repos":[]}', '{"a": NaN}', '{"a":1e500}'):
            with self.assertRaises(Error):
                load_json(text)

    def test_argv(self):
        for args in SPEC['syntax']:
            self.assertEqual(self.invoke(*args).returncode, 64)
        missing = self.invoke('status')
        self.assertEqual(missing.returncode, 78)
        self.assertIn('--config', json.loads(missing.stdout)['error'])

    def test_one_invalid_entry(self):
        self.example['repos'].append({'authors': []})
        self.path.write_text(json.dumps(self.example))
        cfg, invalid = settings(self.path, isolate=True)
        self.assertEqual(cfg['repos'], self.example['repos'][:1])
        self.assertIn('repos[1]', invalid[0])

    def test_local_records(self):
        store = Store(self.cfg)
        store.message('issue', 'tests failed', 'read log')
        store.log('run1', 'test', 'tests failed', 'error')
        status = self.invoke('status', '--config', str(self.path))
        self.assertEqual(status.returncode, 1)
        self.assertLessEqual(set(SPEC['message']), json.loads(status.stdout)['messages'][0].keys())
        log = self.invoke('log', '--run', 'run1', '--config', str(self.path))
        self.assertLessEqual(set(SPEC['log']), json.loads(log.stdout).keys())

    def test_lock_and_account(self):
        with cli.exclusive(self.cfg['data_dir']):
            result = self.invoke('rules', '--config', str(self.path))
            self.assertEqual(result.returncode, 75)
        with patch.object(cli.os, 'geteuid', return_value=0):
            with self.assertRaises(Error) as root:
                cli.require_agent()
            self.assertEqual(root.exception.code, 77)
        with patch.object(cli.os, 'geteuid', return_value=501), patch.object(cli.pwd, 'getpwuid') as user:
            user.return_value.pw_name = 'owner'
            with self.assertRaises(Error) as owner:
                cli.require_agent()
            self.assertEqual(owner.exception.code, 77)

    def test_only_local_receipt_may_be_reported(self):
        name = self.cfg['repos'][0]['name']
        store = Store(self.cfg)
        args = cli.arguments(['report', name, '3'])
        with patch.object(cli, 'gate', return_value='a' * 40), patch.object(cli, 'report') as send:
            for receipt in (None, {'sha': 'b' * 40, 'pr': 3}, {'sha': 'a' * 40, 'pr': 4}):
                store.save(name, 'receipt', receipt)
                with self.assertRaises(Error) as refused:
                    cli.perform(args, self.cfg, store, None, 'manual')
                self.assertEqual(refused.exception.code, 2)
            send.assert_not_called()
