#!/usr/bin/env python3
import subprocess
import sys
from pathlib import Path

import check_private

ROOT = Path(__file__).resolve().parents[1]


def _zero(sha):
    return not sha or set(sha) == {"0"}


def _git(repo, args, *, check=False):
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        capture_output=True,
        check=check,
    )


def commits_to_scan(repo, local_sha, remote_sha):
    if _zero(local_sha):
        return []
    if not _zero(remote_sha):
        proc = _git(repo, ["rev-list", "--reverse", f"{remote_sha}..{local_sha}"])
        if proc.returncode == 0:
            return [line for line in proc.stdout.decode("ascii", "replace").splitlines() if line]
    proc = _git(repo, ["rev-list", "--reverse", local_sha, "--not", "--remotes"])
    if proc.returncode == 0:
        return [line for line in proc.stdout.decode("ascii", "replace").splitlines() if line]
    proc = _git(repo, ["rev-list", "--reverse", local_sha], check=True)
    return [line for line in proc.stdout.decode("ascii", "replace").splitlines() if line]


def scan_commits(repo, commits):
    findings = []
    for sha in commits:
        listing = _git(repo, ["ls-tree", "-r", "-z", sha])
        if listing.returncode != 0:
            raise RuntimeError("cannot list commit")
        for entry in listing.stdout.split(b"\0"):
            if not entry:
                continue
            try:
                meta, name = entry.split(b"\t", 1)
                mode, kind, obj = meta.decode("ascii").split()
            except ValueError:
                continue
            if kind != "blob" or mode not in ("100644", "100755"):
                continue
            blob = _git(repo, ["cat-file", "blob", obj])
            if blob.returncode != 0:
                raise RuntimeError("cannot read file")
            if b"\0" in blob.stdout[:8192]:
                continue
            relative = name.decode("utf-8", "surrogateescape")
            text = blob.stdout.decode("utf-8", "surrogateescape")
            for line, rules in check_private.scan_text(text):
                findings.append((sha, relative, line, rules))
    return findings


def run_hook(input_text, repo, *, out=sys.stdout, err=sys.stderr):
    findings = []
    seen = set()
    try:
        for line in input_text.splitlines():
            if not line.strip():
                continue
            parts = line.split()
            if len(parts) != 4:
                print("error: unexpected pre-push ref line", file=err)
                return 2
            _local_ref, local_sha, _remote_ref, remote_sha = parts
            if _zero(local_sha):
                continue
            for sha in commits_to_scan(repo, local_sha, remote_sha):
                if sha in seen:
                    continue
                seen.add(sha)
                findings.extend(scan_commits(repo, [sha]))
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"error: {exc}", file=err)
        return 2
    for sha, relative, line, _rules in findings:
        print(f"{sha[:12]}:{relative}:{line}", file=out)
    return 1 if findings else 0


def main():
    input_text = sys.stdin.read()
    return run_hook(
        input_text,
        ROOT,
        out=sys.stdout,
        err=sys.stderr,
    )


if __name__ == "__main__":
    raise SystemExit(main())
