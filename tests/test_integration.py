import base64
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import unquote

from mac_ci.common import ROOT
from mac_ci.config import settings
from mac_ci.records import Store
from mac_ci.run import run

CASE = json.loads((ROOT / 'spec/integration.json').read_text())


class LocalRun(unittest.TestCase):
    def test_exact_checkout_trusted_recipe_and_publication(self):
        for algorithm in ('sha1', 'sha256'):
            with self.subTest(algorithm=algorithm):
                self.check_run(algorithm)

    def check_run(self, algorithm):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            cfg, _ = settings(ROOT / 'example-config.yml')
            cfg['data_dir'] = base / 'data'
            repo = cfg['repos'][0]
            source = base / (repo['name'] + '.git')
            source.mkdir(parents=True)
            git_env = dict(os.environ, GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull,
                           GIT_AUTHOR_NAME='Example', GIT_COMMITTER_NAME='Example',
                           GIT_AUTHOR_EMAIL='example', GIT_COMMITTER_EMAIL='example')

            def git(*args, data=None):
                return subprocess.run(['git', *args], input=data, cwd=source, check=True,
                                      capture_output=True, text=True, env=git_env).stdout.strip()

            git('init', '--bare', '-q', f'--object-format={algorithm}')
            body = json.dumps(CASE['expected'])
            script = f"test -f .mac-ci.yml && printf '%s\\n' '{body}' > \"$MAC_CI_RESULT\"\n"
            entries = []
            for name, content in [('.mac-ci.yml', json.dumps(CASE['untrusted'])), ('verify.sh', script)]:
                blob = git('hash-object', '-w', '--stdin', data=content)
                entries.append(f'100644 blob {blob}\t{name}\n')
            tree = git('mktree', data=''.join(entries))
            sha = git('commit-tree', tree, '-m', 'test head')
            git('update-ref', 'refs/heads/change', sha)
            pr = CASE['pr']
            origin = {'full_name': repo['name']}
            posts = []

            class Fixture:
                def token(self):
                    return 'example'

                def request(self, path, method='GET', data=None):
                    path = unquote(path)
                    if method == 'POST':
                        posts.append((path, data))
                        return {'id': 7}
                    if path.endswith(f'/pulls/{pr}'):
                        return {'number': pr, 'state': 'open', 'draft': False,
                                'user': {'login': repo['authors'][0]},
                                'base': {'repo': origin}, 'head': {'repo': origin, 'sha': sha}}
                    if '/files?' in path:
                        return CASE['changed']
                    if '/comments?' in path:
                        return []
                    if '/contents/.mac-ci.yml?' in path and path.endswith(CASE['branch']):
                        content = base64.b64encode(json.dumps(CASE['trusted']).encode()).decode()
                        return {'type': 'file', 'encoding': 'base64', 'content': content}
                    raise AssertionError(path)

            store = Store(cfg)
            with patch('mac_ci.checkout.GIT_BASE', base.as_uri()):
                result = run(cfg, store, Fixture(), repo, pr, 'integration', sha)
            self.assertEqual(result['code'], 0, result)
            self.assertEqual(result['sha'], sha)
            for field, count in CASE['expected'].items():
                self.assertEqual(result[field], count)
            statuses = [data for path, data in posts if path.endswith('/statuses/' + sha)]
            self.assertEqual(statuses[-1]['state'], CASE['status'])
            self.assertEqual(statuses[-1]['context'], cfg['status_name'])
            self.assertTrue(any(path.endswith(f'/issues/{pr}/comments') for path, _ in posts))
            self.assertEqual(list((cfg['data_dir'] / 'work').iterdir()), [])
