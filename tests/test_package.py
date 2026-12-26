import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import build_release
import check_private
import pre_push

SPEC = json.loads((ROOT / "spec" / "package.json").read_text(encoding="utf-8"))


def case_text(case):
    if "value" in case:
        return case["value"]
    return case.get("joiner", "").join(case["parts"])


class ScannerTests(unittest.TestCase):
    def test_spec_cases(self):
        for case in SPEC["scanner_cases"]:
            with self.subTest(case=case["name"]):
                text = case_text(case)
                findings = check_private.scan_text(text)
                self.assertEqual(bool(findings), not case["ok"])
                if not case["ok"] and "rule" in case:
                    rules = {rule for _line, line_rules in findings for rule in line_rules}
                    self.assertIn(case["rule"], rules)

    def test_failure_prints_location_only(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            leaked = ".".join(["192", "168", "70", "9"])
            (root / "sample.txt").write_text(
                f"clean first line\n{leaked}\n", encoding="utf-8"
            )
            out = io.StringIO()
            err = io.StringIO()
            code = check_private.check(root, out=out, err=err)
            self.assertEqual(code, 1)
            self.assertEqual(out.getvalue(), "sample.txt:2\n")
            self.assertNotIn(leaked, out.getvalue())
            self.assertEqual(err.getvalue(), "")


class ReleaseTests(unittest.TestCase):
    def make_tree(self, root):
        for relative in SPEC["package_required_members"]:
            path = root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            if relative == "mac-ci":
                path.write_text("#!/usr/bin/env python3\n", encoding="utf-8")
                path.chmod(0o755)
            else:
                path.write_text(relative + "\n", encoding="utf-8")
        for relative in SPEC["package_ignored_members"]:
            path = root / relative
            if relative == ".git":
                path.write_text("gitdir: elsewhere\n", encoding="utf-8")
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("ignored\n", encoding="utf-8")

    def test_reproducible_archive_and_checksum(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "repo"
            root.mkdir()
            self.make_tree(root)
            out_a = Path(temporary) / "a"
            out_b = Path(temporary) / "b"
            archive_a, checksum_a, digest_a = build_release.build(root, out_a)
            os.utime(root / "example-config.yml", (1, 1))
            archive_b, checksum_b, digest_b = build_release.build(root, out_b)
            data_a = archive_a.read_bytes()
            data_b = archive_b.read_bytes()
            self.assertEqual(data_a, data_b)
            digest = hashlib.sha256(data_a).hexdigest()
            self.assertEqual(digest_a, digest)
            self.assertEqual(digest_b, digest)
            self.assertEqual(checksum_a.read_text(encoding="ascii"), f"{digest}  {archive_a.name}\n")
            self.assertEqual(checksum_b.read_text(encoding="ascii"), f"{digest}  {archive_b.name}\n")
            with tarfile.open(archive_a, "r:gz") as archive:
                members = archive.getmembers()
                by_name = {member.name.rstrip("/"): member for member in members}
                for relative in SPEC["package_required_members"]:
                    self.assertIn(relative, by_name)
                for relative in SPEC["package_ignored_members"]:
                    self.assertNotIn(relative, by_name)
                self.assertEqual(by_name["mac-ci"].mode & 0o777, 0o755)
                self.assertEqual(by_name["mac_ci/__init__.py"].mode & 0o777, 0o644)
                for member in members:
                    self.assertEqual(member.mtime, 0)
                    self.assertEqual(member.uid, 0)
                    self.assertEqual(member.gid, 0)
                    self.assertFalse(member.name.startswith("/"))
                    self.assertNotIn("..", member.name.split("/"))


class DriverTests(unittest.TestCase):
    def run_driver(self, files, environment=None):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            tests = root / "tests"
            tests.mkdir()
            (tests / "__init__.py").write_text("", encoding="utf-8")
            for name, content in files.items():
                (tests / name).write_text(content, encoding="utf-8")
            env = os.environ.copy()
            env.pop("MAC_CI_RESULT", None)
            if environment:
                env.update(environment)
            proc = subprocess.run(
                [sys.executable, str(SCRIPTS / "run_tests.py"), "--root", str(root)],
                cwd=root,
                env=env,
                capture_output=True,
                text=True,
            )
            lines = [line for line in proc.stdout.splitlines() if line.strip()]
            counts = json.loads(lines[-1]) if lines else None
            return proc.returncode, counts, proc.stdout, proc.stderr

    def test_counts_discover_skipped_mac_file_and_write_result(self):
        sample = "\n".join([
            "import unittest",
            "class Sample(unittest.TestCase):",
            "    def test_one(self):",
            "        self.assertEqual(1, 1)",
            "    def test_two(self):",
            "        self.assertTrue(True)",
            "    @unittest.skip('skip demo')",
            "    def test_three(self):",
            "        self.fail('never')",
            "",
        ])
        mac_locked = "\n".join([
            "import unittest",
            "class MacLocked(unittest.TestCase):",
            "    @unittest.skip('simulated locked file skip')",
            "    def test_locked_file_is_cleaned(self):",
            "        self.fail('never')",
            "",
        ])
        with tempfile.TemporaryDirectory() as temporary:
            target = Path(temporary) / "result.json"
            code, counts, _stdout, stderr = self.run_driver(
                {"test_sample.py": sample, "test_mac_locked.py": mac_locked},
                {"MAC_CI_RESULT": str(target)},
            )
            self.assertEqual(code, 0)
            self.assertEqual(counts, {"planned": 2, "passed": 2, "failed": 0})
            self.assertIn("test_locked_file_is_cleaned", stderr)
            self.assertEqual(json.loads(target.read_text(encoding="utf-8")), counts)

        code, counts, *_ = self.run_driver({"test_mac_locked.py": mac_locked})
        self.assertEqual(code, 1)
        self.assertEqual(counts, {"planned": 0, "passed": 0, "failed": 0})

    def test_failures_and_zero_tests_fail(self):
        failing = "\n".join([
            "import unittest",
            "class Failing(unittest.TestCase):",
            "    def test_ok(self):",
            "        self.assertTrue(True)",
            "    def test_bad(self):",
            "        self.fail('boom')",
            "",
        ])
        code, counts, _stdout, _stderr = self.run_driver({"test_fail.py": failing})
        self.assertEqual(code, 1)
        self.assertEqual(counts, {"planned": 2, "passed": 1, "failed": 1})
        code, counts, _stdout, _stderr = self.run_driver({})
        self.assertEqual(code, 1)
        self.assertEqual(counts, {"planned": 0, "passed": 0, "failed": 0})


class PrePushTests(unittest.TestCase):
    def git(self, repo, *args):
        env = os.environ.copy()
        address = "example" + "@" + "example.invalid"
        env.update({
            "GIT_AUTHOR_NAME": "Example",
            "GIT_AUTHOR_EMAIL": address,
            "GIT_COMMITTER_NAME": "Example",
            "GIT_COMMITTER_EMAIL": address,
        })
        proc = subprocess.run(
            ["git", "-c", "commit.gpgsign=false", *args],
            cwd=repo,
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        return proc.stdout.strip()

    def test_every_pushed_commit_is_scanned(self):
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary)
            self.git(repo, "init", "-q")
            notes = repo / "notes.txt"
            notes.write_text("clean\n", encoding="utf-8")
            self.git(repo, "add", "-A")
            self.git(repo, "commit", "-q", "-m", "base")
            base = self.git(repo, "rev-parse", "HEAD")
            leaked = ".".join(["192", "168", "40", "5"])
            notes.write_text(f"line one\n{leaked}\n", encoding="utf-8")
            self.git(repo, "add", "-A")
            self.git(repo, "commit", "-q", "-m", "leak")
            leaked_commit = self.git(repo, "rev-parse", "HEAD")
            notes.write_text("clean again\n", encoding="utf-8")
            self.git(repo, "add", "-A")
            self.git(repo, "commit", "-q", "-m", "remove")
            head = self.git(repo, "rev-parse", "HEAD")
            refs = f"refs/heads/main {head} refs/heads/main {base}\n"
            out = io.StringIO()
            err = io.StringIO()
            code = pre_push.run_hook(refs, repo, out=out, err=err)
            self.assertEqual(code, 1)
            self.assertIn("notes.txt:2", out.getvalue())
            self.assertNotIn(leaked, out.getvalue())
            self.assertNotIn(leaked, err.getvalue())
            self.assertEqual(err.getvalue(), "")
            refs = f"refs/heads/main {head} refs/heads/main {leaked_commit}\n"
            out = io.StringIO()
            err = io.StringIO()
            code = pre_push.run_hook(refs, repo, out=out, err=err)
            self.assertEqual(code, 0)
            self.assertEqual(out.getvalue(), "")
            self.assertEqual(err.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
