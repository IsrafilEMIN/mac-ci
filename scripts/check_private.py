#!/usr/bin/env python3
import argparse
import ipaddress
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

IPV4 = re.compile(r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?![\w.])")
IPV6 = re.compile(r"(?<![0-9A-Za-z:])(?=[0-9A-Fa-f:]*:)[0-9A-Fa-f:]{2,}(?![0-9A-Za-z:])")
MAC = re.compile(r"(?<![0-9A-Fa-f])(?:[0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}(?![0-9A-Fa-f])")
HOME_POSIX = re.compile(
    r"(?<![A-Za-z0-9_.-])/(?:Users|home)/([A-Za-z0-9._-]+)"
)
HOME_WIN = re.compile(
    r"(?<![A-Za-z0-9_])[A-Za-z]:[\\/]+Users[\\/]+([A-Za-z0-9._-]+)"
)
EMAIL = re.compile(
    r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+"
)
AT_ADDRESS = re.compile(
    r"(?<![A-Za-z0-9_./-])[A-Za-z][A-Za-z0-9._-]*@[A-Za-z][A-Za-z0-9.-]*(?![A-Za-z0-9.-])"
)
URL_USER = re.compile(r"://[^/\s@]+@[^/\s]+")

ALLOWED_V4 = tuple(ipaddress.ip_network(net) for net in (
    "192.0.2.0/24",
    "198.51.100.0/24",
    "203.0.113.0/24",
    "127.0.0.0/8",
    "0.0.0.0/32",
))
ALLOWED_V6 = tuple(ipaddress.ip_network(net) for net in (
    "2001:db8::/32",
    "::1/128",
    "::/128",
))
DOC_MAC_PREFIXES = ("00:00:5e:00:53:", "00:00:5e:00:54:")
ALLOWED_MAC = {"00:00:00:00:00:00", "ff:ff:ff:ff:ff:ff"}
SKIP_DIRS = {".git"}
SKIP_FILES = {".git"}


def _add(rules, rule):
    if rule not in rules:
        rules.append(rule)


def _in_network(address, networks):
    return any(address in network for network in networks)


def _line_rules(line):
    rules = []
    for match in IPV4.finditer(line):
        try:
            address = ipaddress.ip_address(match.group(0))
        except ValueError:
            address = None
        if address is None or not _in_network(address, ALLOWED_V4):
            _add(rules, "ipv4")
    for match in IPV6.finditer(line):
        try:
            address = ipaddress.ip_address(match.group(0))
        except ValueError:
            continue
        if not _in_network(address, ALLOWED_V6):
            _add(rules, "ipv6")
    for match in MAC.finditer(line):
        value = match.group(0).lower().replace("-", ":")
        if value not in ALLOWED_MAC and not value.startswith(DOC_MAC_PREFIXES):
            _add(rules, "mac")
    for pattern in (HOME_POSIX, HOME_WIN):
        for _match in pattern.finditer(line):
            _add(rules, "home_path")
    for _ in EMAIL.finditer(line):
        _add(rules, "email")
    for pattern in (AT_ADDRESS, URL_USER):
        for _ in pattern.finditer(line):
            _add(rules, "user_host")
    return tuple(rules)


def scan_text(text):
    findings = []
    for number, line in enumerate(text.splitlines(), 1):
        rules = _line_rules(line)
        if rules:
            findings.append((number, rules))
    return findings


def scan_bytes(data):
    if b"\0" in data[:8192]:
        return []
    return scan_text(data.decode("utf-8", "surrogateescape"))


def scan_tree(root):
    root = Path(root)
    findings = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(name for name in dirnames if name not in SKIP_DIRS)
        for name in sorted(filenames):
            if name in SKIP_FILES:
                continue
            path = Path(dirpath) / name
            if path.is_symlink() or not path.is_file():
                continue
            relative = path.relative_to(root).as_posix()
            for line, rules in scan_bytes(path.read_bytes()):
                findings.append((relative, line, rules))
    findings.sort(key=lambda item: (item[0], item[1]))
    return findings


def check(root, *, out=sys.stdout, err=sys.stderr):
    root = Path(root)
    if not root.is_dir():
        print("error: root is not a directory", file=err)
        return 2
    findings = scan_tree(root)
    for relative, line, _rules in findings:
        print(f"{relative}:{line}", file=out)
    return 1 if findings else 0


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="check_private.py",
        description="Reject private data; only file and line are printed.",
    )
    parser.add_argument("--root", default=str(ROOT))
    args = parser.parse_args(argv)
    return check(Path(args.root))


if __name__ == "__main__":
    raise SystemExit(main())
