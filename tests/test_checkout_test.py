import base64
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from mac_ci import checkout
from mac_ci import test as test_block
from mac_ci.common import Error

SPEC = json.loads(
    (Path(__file__).resolve().parents[1] / 'spec' / 'checkout_test.json').read_text(encoding='utf-8')
)


class FakeAPIError(Error):
    def __init__(self, status, detail):
        super().__init__(69, detail)
        self.status = status


class FakeAPI:
    def __init__(self, response=None, error=None, token='token-value'):
        self.response = response
        self.error = error
        self.token_value = token
        self.paths = []

    def request(self, path, method='GET', data=None):
        self.paths.append(path)
        if self.error is not None:
            raise self.error
        return self.response

    def token(self):
        return self.token_value


class RecipeTests(unittest.TestCase):
    def setUp(self):
        self.repo_base = SPEC['recipe']['repo']

    def _repo(self, branch):
        repo = dict(self.repo_base)
        repo['default_branch'] = branch
        return repo

    def _contents(self, raw):
        return {
            'type': 'file',
            'encoding': 'base64',
            'size': len(raw),
            'content': base64.b64encode(raw).decode('ascii'),
        }

    def test_valid_recipes(self):
        for case in SPEC['recipe']['valid']:
            with self.subTest(case['name']):
                raw = json.dumps(case['file']).encode('utf-8')
                api = FakeAPI(response=self._contents(raw))
                got = checkout.recipe(api, self._repo(case['branch']))
                self.assertEqual(got, case['expect'])
                self.assertEqual(api.paths, [case['path']])

    def test_invalid_recipe_files(self):
        for case in SPEC['recipe']['invalid_file']:
            with self.subTest(case['name']):
                raw = json.dumps(case['file']).encode('utf-8')
                api = FakeAPI(response=self._contents(raw))
                with self.assertRaises(Error) as caught:
                    checkout.recipe(api, self._repo('trunk'))
                self.assertEqual(caught.exception.code, 78)
                self.assertIn(case['detail'], caught.exception.detail)

    def test_invalid_recipe_text(self):
        for case in SPEC['recipe']['invalid_text']:
            with self.subTest(case['name']):
                raw = case['text'].encode('utf-8')
                api = FakeAPI(response=self._contents(raw))
                with self.assertRaises(Error) as caught:
                    checkout.recipe(api, self._repo('trunk'))
                self.assertEqual(caught.exception.code, 78)
                self.assertIn(case['detail'], caught.exception.detail)
        for case in SPEC['recipe']['invalid_raw_hex']:
            with self.subTest(case['name']):
                raw = bytes.fromhex(case['hex'])
                api = FakeAPI(response=self._contents(raw))
                with self.assertRaises(Error) as caught:
                    checkout.recipe(api, self._repo('trunk'))
                self.assertEqual(caught.exception.code, 78)
                self.assertIn(case['detail'], caught.exception.detail)

    def test_bad_recipe_responses(self):
        for case in SPEC['recipe']['bad_responses']:
            with self.subTest(case['name']):
                response = case['response']
                if isinstance(response, dict) and 'fill' in case:
                    response = dict(response)
                    response['content'] = base64.b64encode(b'x' * case['fill']).decode('ascii')
                api = FakeAPI(response=response)
                with self.assertRaises(Error) as caught:
                    checkout.recipe(api, self._repo('trunk'))
                self.assertEqual(caught.exception.code, 78)
                self.assertIn(case['detail'], caught.exception.detail)

    def test_recipe_api_errors(self):
        for case in SPEC['recipe']['api_errors']:
            with self.subTest(case['name']):
                if case['status'] == 404:
                    error = FakeAPIError(404, 'GitHub API returned 404 for GET /x: Not Found')
                else:
                    error = Error(69, case['detail'])
                api = FakeAPI(error=error)
                with self.assertRaises(Error) as caught:
                    checkout.recipe(api, self._repo('trunk'))
                self.assertEqual(caught.exception.code, case['code'])
                self.assertIn(case['detail'], caught.exception.detail)

    def test_recipe_needs_valid_repo_and_branch(self):
        missing = SPEC['recipe']['missing_branch']
        api = FakeAPI(response=self._contents(b'{"command": ["true"]}'))
        with self.assertRaises(Error) as caught:
            checkout.recipe(api, missing['repo'])
        self.assertEqual(caught.exception.code, missing['code'])
        self.assertIn(missing['detail'], caught.exception.detail)
        bad = SPEC['recipe']['bad_repo']
        with self.assertRaises(Error) as caught:
            checkout.recipe(api, bad['repo'])
        self.assertEqual(caught.exception.code, bad['code'])
        self.assertIn(bad['detail'], caught.exception.detail)


class TestBlockTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data = Path(self.tmp.name) / 'data'
        self.data.mkdir()
        self.folder = Path(self.tmp.name) / 'repo'
        self.folder.mkdir()
        self.cfg = {
            'data_dir': self.data,
            'time_limit': 2,
            'interval': 60,
            'log_days': 30,
            'alert': [],
            'status_name': 'mac-local',
            'github_token_cmd': ['false'],
            'repos': [],
        }

    def _wait_gone(self, pid):
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            try:
                out = subprocess.run(['ps', '-p', str(pid), '-o', 'stat='],
                                     stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL, text=True, timeout=2,
                                     check=False)
            except (OSError, subprocess.SubprocessError):
                return True
            state = out.stdout.strip()
            if out.returncode != 0 or not state or state.startswith('Z'):
                return True
            time.sleep(0.05)
        return False

    def test_result_cases(self):
        fields = SPEC['result']['fields']
        for index, case in enumerate(SPEC['result']['cases']):
            with self.subTest(case['name']):
                cfg = dict(self.cfg, time_limit=case.get('time_limit', 2))
                folder = Path(self.tmp.name) / f'repo-{index}'
                folder.mkdir()
                recipe = {'command': case['command'], 'env': case.get('env', {})}
                result = test_block.test(cfg, folder, recipe, f'case-{index}')
                self.assertEqual(set(result), set(fields))
                self.assertEqual(result['code'], case['code'])
                self.assertEqual(result['planned'], case['planned'])
                self.assertEqual(result['passed'], case['passed'])
                self.assertEqual(result['failed'], case['failed'])
                log_path = Path(result['log'])
                self.assertTrue(log_path.is_file())
                self.assertTrue(str(log_path).startswith(str(self.data)))
                log_text = log_path.read_text(encoding='utf-8', errors='replace')
                if 'log_contains' in case:
                    self.assertIn(case['log_contains'], log_text)
                if case.get('check_child_dead'):
                    child_pid = int((folder / 'child.pid').read_text(encoding='utf-8').strip())
                    self.assertTrue(self._wait_gone(child_pid), f'child {child_pid} still alive')

    def test_malformed_recipe_raises_before_run(self):
        for case in SPEC['recipe']['invalid_file']:
            with self.subTest(case['name']):
                with self.assertRaises(Error) as caught:
                    test_block.test(self.cfg, self.folder, case['file'], 'bad-recipe')
                self.assertEqual(caught.exception.code, 78)
                self.assertIn(case['detail'], caught.exception.detail)

    def test_missing_folder_fails(self):
        missing = Path(self.tmp.name) / 'missing-folder'
        with self.assertRaises(Error) as caught:
            test_block.test(self.cfg, missing, {'command': ['python3', '-c', 'pass']}, 'missing')
        self.assertEqual(caught.exception.code, 1)

    def test_bounded_output(self):
        case = SPEC['bounded_output']
        result = test_block.test(self.cfg, self.folder, {'command': case['command']}, 'bounded')
        self.assertEqual(result['code'], case['code'])
        self.assertEqual(result['planned'], case['planned'])
        self.assertEqual(result['passed'], case['passed'])
        self.assertEqual(result['failed'], case['failed'])
        log = Path(result['log']).read_bytes()
        self.assertLessEqual(len(log), case['max_log_bytes'])
        self.assertIn(case['marker'].encode('ascii'), log)
        self.assertTrue(log.startswith(case['head_marker'].encode('ascii')))
        self.assertIn(case['tail_marker'].encode('ascii'), log)
        self.assertNotIn(b'x' * case['bytes'], log)

    def test_secret_output_is_redacted(self):
        case = SPEC['secrets']
        lines = list(case['lines']) + [''.join(case['url_parts'])]
        script = 'print(' + repr('\n'.join(lines)) + ')'
        result = test_block.test(self.cfg, self.folder,
                                 {'command': ['python3', '-c', script]}, 'secrets')
        text = Path(result['log']).read_text(encoding='utf-8', errors='replace')
        for secret in case['forbidden']:
            self.assertNotIn(secret, text)
        self.assertIn(case['marker'], text)

    def test_parent_secret_environment_not_inherited(self):
        with mock.patch.dict(os.environ, {'MAC_CI_TEST_SECRET': 'do-not-leak'}):
            script = ("import json, os; ok = 'MAC_CI_TEST_SECRET' not in os.environ; "
                      "print(json.dumps({'planned': 1, 'passed': int(ok), 'failed': int(not ok)}))")
            result = test_block.test(self.cfg, self.folder,
                                     {'command': ['python3', '-c', script]}, 'env-isolated')
        self.assertEqual(result['code'], 0)
        self.assertEqual(result['failed'], 0)
        text = Path(result['log']).read_text(encoding='utf-8', errors='replace')
        self.assertNotIn('do-not-leak', text)

    def _end_group(self, pgid):
        try:
            os.killpg(pgid, signal.SIGKILL)
        except OSError:
            pass

    def _stop(self, proc):
        self._end_group(proc.pid)
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass

    def test_recover_kills_orphan_group(self):
        active = self.data / 'test-active'
        active.mkdir(parents=True, exist_ok=True)
        pid_file = Path(self.tmp.name) / 'child.pid'
        script = ("import subprocess, sys, time; "
                  "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
                  "open(sys.argv[1], 'w').write(str(p.pid)); time.sleep(60)")
        proc = subprocess.Popen([sys.executable, '-c', script, str(pid_file)],
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, start_new_session=True)
        self.addCleanup(self._stop, proc)
        deadline = time.monotonic() + 5
        while not pid_file.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue(pid_file.exists())
        child_pid = int(pid_file.read_text(encoding='utf-8').strip())
        start = test_block._ps_start(proc.pid)
        self.assertTrue(start)
        marker = {'run': 'orphan', 'pid': proc.pid, 'pgid': proc.pid,
                  'start': start, 'time': 'now'}
        marker_path = active / 'orphan.json'
        marker_path.write_text(json.dumps(marker), encoding='utf-8')
        test_block.recover(self.cfg)
        proc.wait(timeout=5)
        self.assertFalse(marker_path.exists())
        self.assertTrue(self._wait_gone(child_pid), f'child {child_pid} still alive')

    def test_recover_skips_unverified_group(self):
        active = self.data / 'test-active'
        active.mkdir(parents=True, exist_ok=True)
        proc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'],
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, start_new_session=True)
        self.addCleanup(self._stop, proc)
        marker = {'run': 'other', 'pid': proc.pid, 'pgid': proc.pid,
                  'start': 'Thu Jan  1 00:00:00 1970', 'time': 'now'}
        marker_path = active / 'other.json'
        marker_path.write_text(json.dumps(marker), encoding='utf-8')
        try:
            test_block.recover(self.cfg)
            self.assertIsNone(proc.poll())
            self.assertFalse(marker_path.exists())
        finally:
            self._end_group(proc.pid)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass

    def test_recover_cleans_state_and_prunes_logs(self):
        cleanup_spec = SPEC['cleanup']
        active = self.data / 'test-active'
        results = self.data / 'test-results'
        logs = self.data / 'test-logs'
        for folder in (active, results, logs):
            folder.mkdir(parents=True, exist_ok=True)
        bad = active / 'bad.json'
        bad.write_text('{broken', encoding='utf-8')
        outside = Path(self.tmp.name) / cleanup_spec['outside_name']
        outside.write_text('keep', encoding='utf-8')
        link = active / 'link.json'
        link.symlink_to(outside)
        left = results / 'left.json'
        left.write_text('{}', encoding='utf-8')
        stale = logs / 'old.log'
        stale.write_text('old', encoding='utf-8')
        fresh = logs / 'new.log'
        fresh.write_text('new', encoding='utf-8')
        now = time.time()
        old_time = now - cleanup_spec['stale_days'] * 86400
        new_time = now - cleanup_spec['fresh_days'] * 86400
        os.utime(stale, (old_time, old_time))
        os.utime(fresh, (new_time, new_time))
        test_block.recover(self.cfg)
        self.assertFalse(bad.exists())
        self.assertFalse(link.exists())
        self.assertTrue(outside.exists())
        self.assertEqual(outside.read_text(encoding='utf-8'), 'keep')
        self.assertFalse(left.exists())
        self.assertFalse(stale.exists())
        self.assertTrue(fresh.exists())

    def test_recover_ignores_symlink_state_dir(self):
        outside = Path(self.tmp.name) / 'outside-active'
        outside.mkdir()
        marker = outside / 'marker.json'
        marker.write_text('{}', encoding='utf-8')
        (self.data / 'test-active').symlink_to(outside)
        test_block.recover(self.cfg)
        self.assertTrue(marker.exists())

    def test_recover_without_state_is_quiet(self):
        self.assertIsNone(test_block.recover(self.cfg))


class CheckoutTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data = Path(self.tmp.name) / 'data'
        self.data.mkdir()
        self.cfg = {
            'data_dir': self.data,
            'time_limit': 5,
            'interval': 60,
            'log_days': 30,
            'alert': [],
            'status_name': 'mac-local',
            'github_token_cmd': ['false'],
            'repos': [],
        }

    def _git_out(self, cwd, args, env):
        out = subprocess.run(['git', '-C', str(cwd)] + args,
                             stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, env=env, check=True,
                             timeout=30, text=True)
        return out.stdout.strip()

    def _make_remote(self):
        if shutil.which('git') is None:
            self.skipTest('git is not available')
        spec = SPEC['git']
        base = Path(self.tmp.name) / 'remotes'
        repo_dir = base / 'example' / 'widgets.git'
        repo_dir.parent.mkdir(parents=True)
        seed = Path(self.tmp.name) / 'seed'
        seed.mkdir()
        env = dict(os.environ)
        env.update({
            'GIT_CONFIG_NOSYSTEM': '1',
            'GIT_CONFIG_GLOBAL': os.devnull,
            'GIT_AUTHOR_NAME': 'test',
            'GIT_AUTHOR_EMAIL': 'test',
            'GIT_COMMITTER_NAME': 'test',
            'GIT_COMMITTER_EMAIL': 'test',
        })

        def git(*args):
            subprocess.run(['git'] + list(args), stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           env=env, check=True, timeout=30)

        git('init', '-q', str(seed))
        (seed / spec['file']).write_text(spec['content'], encoding='utf-8')
        git('-C', str(seed), 'add', '-A')
        git('-C', str(seed), 'commit', '-q', '-m', 'one')
        sha1 = self._git_out(seed, ['rev-parse', 'HEAD'], env)
        git('init', '-q', '--bare', str(repo_dir))
        git('-C', str(repo_dir), 'config', 'uploadpack.allowAnySHA1InWant', 'true')
        git('-C', str(seed), 'push', '-q', str(repo_dir), 'HEAD:refs/heads/main')
        (seed / spec['other']).write_text(spec['other_content'], encoding='utf-8')
        git('-C', str(seed), 'add', '-A')
        git('-C', str(seed), 'commit', '-q', '-m', 'two')
        sha2 = self._git_out(seed, ['rev-parse', 'HEAD'], env)
        git('-C', str(seed), 'push', '-q', str(repo_dir), 'HEAD:refs/heads/main')
        return base.as_uri(), sha1, sha2

    def test_local_checkout_exact_commit(self):
        base_uri, sha1, sha2 = self._make_remote()
        spec = SPEC['git']
        api = FakeAPI()
        with mock.patch.object(checkout, 'GIT_BASE', base_uri):
            with checkout.checkout(self.cfg, api, spec['repo'], sha1.upper()) as folder:
                self.assertEqual((folder / spec['file']).read_text(encoding='utf-8'), spec['content'])
                self.assertFalse((folder / spec['other']).exists())
            self.assertEqual(list((self.data / 'work').iterdir()), [])
            with checkout.checkout(self.cfg, api, spec['repo'], sha2) as folder:
                self.assertEqual((folder / spec['other']).read_text(encoding='utf-8'),
                                 spec['other_content'])
            self.assertEqual(list((self.data / 'work').iterdir()), [])

    def test_checkout_unknown_commit_fails_and_cleans(self):
        base_uri, _sha1, _sha2 = self._make_remote()
        spec = SPEC['git']
        with mock.patch.object(checkout, 'GIT_BASE', base_uri):
            with self.assertRaises(Error) as caught:
                with checkout.checkout(self.cfg, FakeAPI(), spec['repo'], '0' * 40):
                    self.fail('checkout should not yield')
            self.assertEqual(caught.exception.code, 69)
        self.assertEqual(list((self.data / 'work').iterdir()), [])

    def test_checkout_rejects_bad_commit_and_repo(self):
        with self.assertRaises(Error) as caught:
            with checkout.checkout(self.cfg, FakeAPI(), SPEC['git']['repo'], 'abc'):
                self.fail('checkout should not yield')
        self.assertEqual(caught.exception.code, 2)
        with self.assertRaises(Error) as caught:
            with checkout.checkout(self.cfg, FakeAPI(), {'name': 'bad name'}, '0' * 40):
                self.fail('checkout should not yield')
        self.assertEqual(caught.exception.code, 78)

    def test_cleanup_removes_only_stale_checkout_dirs(self):
        cleanup_spec = SPEC['cleanup']
        work = self.data / 'work'
        work.mkdir(parents=True)
        stale = work / cleanup_spec['stale_checkout']
        sub = stale / 'sub'
        sub.mkdir(parents=True)
        (sub / 'file.txt').write_text('x', encoding='utf-8')
        read_only = sub / 'ro.txt'
        read_only.write_text('ro', encoding='utf-8')
        os.chmod(read_only, 0o000)
        os.chmod(sub, 0o555)
        outside = Path(self.tmp.name) / cleanup_spec['outside_name']
        outside.write_text('keep', encoding='utf-8')
        (stale / 'link').symlink_to(outside)
        unrelated_dir = work / cleanup_spec['unrelated_dir']
        unrelated_dir.mkdir()
        (unrelated_dir / 'note.txt').write_text('keep', encoding='utf-8')
        unrelated_file = work / cleanup_spec['unrelated_file']
        unrelated_file.write_text('keep', encoding='utf-8')
        target_dir = Path(self.tmp.name) / 'target'
        target_dir.mkdir()
        (target_dir / 'x.txt').write_text('keep', encoding='utf-8')
        unrelated_link = work / cleanup_spec['unrelated_link']
        unrelated_link.symlink_to(target_dir)
        self.assertIsNone(checkout.cleanup(self.cfg))
        self.assertFalse(stale.exists())
        self.assertTrue(outside.exists())
        self.assertEqual(outside.read_text(encoding='utf-8'), 'keep')
        self.assertTrue((unrelated_dir / 'note.txt').exists())
        self.assertTrue(unrelated_file.exists())
        self.assertTrue(unrelated_link.is_symlink())
        self.assertTrue((target_dir / 'x.txt').exists())

    def test_cleanup_without_work_dir_is_quiet(self):
        self.assertIsNone(checkout.cleanup(self.cfg))

    def test_cleanup_does_not_follow_work_symlink(self):
        real = Path(self.tmp.name) / 'real-work'
        real.mkdir()
        keep = real / 'checkout-keep'
        keep.mkdir()
        (self.data / 'work').symlink_to(real)
        self.assertIsNone(checkout.cleanup(self.cfg))
        self.assertTrue(keep.exists())

    def test_cleanup_continues_after_stubborn_entry(self):
        work = self.data / 'work'
        work.mkdir(parents=True)
        locked = work / 'checkout-locked'
        locked.mkdir()
        (locked / 'a.txt').write_text('x', encoding='utf-8')
        good = work / 'checkout-good'
        good.mkdir()
        (good / 'b.txt').write_text('y', encoding='utf-8')
        original = checkout._remove_path

        def flaky(path):
            if Path(path).name == 'checkout-locked':
                raise Error(1, 'simulated lock')
            return original(path)

        with mock.patch.object(checkout, '_remove_path', side_effect=flaky):
            self.assertIsNone(checkout.cleanup(self.cfg))
        self.assertTrue(locked.exists())
        self.assertFalse(good.exists())

    @unittest.skipUnless(hasattr(os, 'chflags') and hasattr(stat, 'UF_IMMUTABLE'),
                         'macOS locked file flags')
    def test_cleanup_locked_file_macos(self):
        cleanup_spec = SPEC['cleanup']
        work = self.data / 'work'
        work.mkdir(parents=True)
        stale = work / cleanup_spec['stale_checkout']
        locked_dir = stale / cleanup_spec['locked_dir']
        locked_dir.mkdir(parents=True)
        locked_file = locked_dir / cleanup_spec['locked_file']
        locked_file.write_text('locked', encoding='utf-8')
        inside = stale / cleanup_spec['inside_locked']
        inside.write_text('inside', encoding='utf-8')

        def unlock(paths):
            for path in paths:
                try:
                    os.chflags(path, 0)
                except OSError:
                    pass

        self.addCleanup(unlock, [locked_file, locked_dir])
        try:
            os.chflags(locked_file, stat.UF_IMMUTABLE)
            os.chflags(locked_dir, stat.UF_IMMUTABLE)
        except OSError:
            unlock([locked_file, locked_dir])
            self.skipTest('this filesystem does not allow macOS locked flags')
        self.assertIsNone(checkout.cleanup(self.cfg))
        self.assertFalse(stale.exists())
        if shutil.which('git') is not None:
            base_uri, sha1, _sha2 = self._make_remote()
            spec = SPEC['git']
            with mock.patch.object(checkout, 'GIT_BASE', base_uri):
                with checkout.checkout(self.cfg, FakeAPI(), spec['repo'], sha1) as folder:
                    locked_checkout = folder / cleanup_spec['locked_file']
                    locked_checkout.write_text('locked in checkout', encoding='utf-8')
                    self.addCleanup(unlock, [locked_checkout])
                    os.chflags(locked_checkout, stat.UF_IMMUTABLE)
                self.assertFalse(locked_checkout.exists())
            self.assertEqual(list(work.iterdir()), [])
