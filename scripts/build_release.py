#!/usr/bin/env python3
import argparse
import gzip
import hashlib
import io
import os
import stat
import sys
import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ARCHIVE_NAME = "mac-ci.tar.gz"
CHECKSUM_SUFFIX = ".sha256"
MTIME = 0
ALLOWED_FILES = (
    "mac-ci",
    "example-config.yml",
    "spec/exit-codes.json",
    "README.md",
    "LICENSE",
    "omp/index.ts",
)
ALLOWED_GLOBS = ("mac_ci/**/*.py",)


class ReleaseError(Exception):
    pass


def _relative(root, path):
    try:
        relative = path.relative_to(root)
    except ValueError as exc:
        raise ReleaseError("path escapes the repository") from exc
    return relative.as_posix()


def _regular_file(root, path):
    current = root
    for part in path.relative_to(root).parts:
        current = current / part
        if current.is_symlink():
            raise ReleaseError(f"refusing symlink: {_relative(root, current)}")
    try:
        info = path.stat()
    except OSError as exc:
        raise ReleaseError(f"cannot read: {_relative(root, path)}") from exc
    if not stat.S_ISREG(info.st_mode):
        raise ReleaseError(f"refusing non-regular file: {_relative(root, path)}")
    return info


def _collect(root):
    root = Path(root).resolve()
    files = {}
    for relative in ALLOWED_FILES:
        path = root / relative
        if path.exists() or path.is_symlink():
            info = _regular_file(root, path)
            mode = 0o755 if info.st_mode & 0o111 else 0o644
            files[_relative(root, path)] = (path, mode)
    for pattern in ALLOWED_GLOBS:
        package = root / pattern.split("/**", 1)[0]
        if not package.exists() and not package.is_symlink():
            continue
        if package.is_symlink():
            raise ReleaseError(f"refusing symlink: {_relative(root, package)}")
        for path in sorted(package.glob("**/*.py")):
            info = _regular_file(root, path)
            mode = 0o755 if info.st_mode & 0o111 else 0o644
            files[_relative(root, path)] = (path, mode)
    entries = []
    directories = set()
    for relative, (_path, _mode) in files.items():
        parts = relative.split("/")
        for index in range(1, len(parts)):
            directories.add("/".join(parts[:index]))
    for directory in sorted(directories):
        entries.append((directory + "/", None, True, 0o755))
    for relative in sorted(files):
        path, mode = files[relative]
        entries.append((relative, path, False, mode))
    entries.sort(key=lambda item: item[0])
    return entries


def _tar_gz(root):
    buffer = io.BytesIO()
    with gzip.GzipFile(
        filename="",
        mode="wb",
        fileobj=buffer,
        mtime=MTIME,
        compresslevel=9,
    ) as gz:
        with tarfile.open(fileobj=gz, mode="w", format=tarfile.GNU_FORMAT) as tar:
            for name, path, is_dir, mode in _collect(root):
                info = tarfile.TarInfo(name)
                info.mtime = MTIME
                info.uid = 0
                info.gid = 0
                info.uname = ""
                info.gname = ""
                info.mode = mode
                if is_dir:
                    info.type = tarfile.DIRTYPE
                    info.size = 0
                    tar.addfile(info)
                else:
                    data = path.read_bytes()
                    info.type = tarfile.REGTYPE
                    info.size = len(data)
                    tar.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def build(root, output_dir):
    root = Path(root).resolve()
    output_dir = Path(output_dir).resolve()
    if output_dir == root:
        raise ReleaseError("output directory cannot be the repository root")
    archive = output_dir / ARCHIVE_NAME
    checksum = output_dir / (ARCHIVE_NAME + CHECKSUM_SUFFIX)
    data = _tar_gz(root)
    digest = hashlib.sha256(data).hexdigest()
    output_dir.mkdir(parents=True, exist_ok=True)
    temp_archive = output_dir / (ARCHIVE_NAME + ".tmp")
    temp_checksum = output_dir / (archive.name + CHECKSUM_SUFFIX + ".tmp")
    try:
        temp_archive.write_bytes(data)
        temp_checksum.write_text(f"{digest}  {archive.name}\n", encoding="ascii")
        os.replace(temp_archive, archive)
        os.replace(temp_checksum, checksum)
    finally:
        for temporary in (temp_archive, temp_checksum):
            if temporary.exists():
                temporary.unlink()
    return archive, checksum, digest


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="build_release.py",
        description="Build a reproducible release archive and checksum locally.",
    )
    parser.add_argument("--output-dir", default=str(ROOT / "dist"))
    args = parser.parse_args(argv)
    try:
        archive, _checksum, digest = build(ROOT, Path(args.output_dir))
    except (OSError, ReleaseError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(f"{digest}  {archive}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
