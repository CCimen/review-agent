"""One bounded, checkout-free comparison, executed only by the App gateway."""

from __future__ import annotations

import base64
import os
from pathlib import Path
import re
import resource
import signal
import subprocess
import sys
import tempfile
from typing import IO
import zlib

MAX_FILES = 20_000
MAX_COMPRESSED = 6 * 1024**2
MAX_DIFF = 24 * 1024**2
_MAX_INVENTORY = 6 * 1024**2
MAX_SNAPSHOT = MAX_DIFF + _MAX_INVENTORY
_MAX_PACKS = 24 * 1024**2
_MAX_BLOBS = 40 * 1024**2
DOWNLOAD_SECONDS = 36
_UNSUPPORTED = 65
_OID = re.compile(r"[0-9a-f]{40}")


class SnapshotUnavailable(ValueError):
    """No complete result can be supplied within the gateway's limits."""


def fetch_snapshot(repository: str, comparison: str, head: str, token: str) -> bytes:
    """A fresh process group owns all Git children. Never pass credentials in argv."""
    if (
        not re.fullmatch(r"[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+", repository)
        or any(part in {".", ".."} for part in repository.split("/"))
        or not _OID.fullmatch(comparison)
        or not _OID.fullmatch(head)
    ):
        raise SnapshotUnavailable
    with tempfile.TemporaryDirectory(prefix="review-git-") as directory:
        # Keep host configuration, inherited credential helpers and unrelated
        # service settings out of every subprocess.
        env = {
            "PATH": os.environ["PATH"], "HOME": directory, "TMPDIR": directory,
            "LC_ALL": "C", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_TERMINAL_PROMPT": "0", "GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": "",
        }
        with subprocess.Popen(
            [sys.executable, "-I", "-S", os.path.abspath(__file__), repository, comparison, head],
            env=env, cwd=directory, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, start_new_session=True,
        ) as process:
            try:
                result, _ = process.communicate(token.encode(), timeout=DOWNLOAD_SECONDS)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait()
                raise TimeoutError("Git comparison timed out") from None
        if process.returncode == _UNSUPPORTED or len(result) > MAX_COMPRESSED:
            raise SnapshotUnavailable
        if process.returncode or not result:
            # Unknown exits, including interrupted network reads, must not
            # turn an otherwise complete review into a permanent REST prefix.
            raise OSError("Git comparison interrupted")
        return result


def _command(*args: str) -> list[str]:
    # Force fetched objects into one pack rather than thousands of loose files.
    return [
        "git", "-c", "credential.helper=", "-c", "http.followRedirects=false",
        "-c", "fetch.unpackLimit=1", "-c", "pack.threads=1", "-c", "core.quotePath=true",
        "-c", "core.deltaBaseCacheLimit=8m", "-c", "core.packedGitLimit=16m",
        *args,
    ]


def _git(*args: str, data: bytes = b"", auth: str | None = None, limit: int = 0) -> bytes:
    env = os.environ.copy()
    if auth is not None:
        env["GIT_ALLOW_PROTOCOL"] = "https"
        if auth:
            env.update(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="http.https://github.com/.extraHeader",
                       GIT_CONFIG_VALUE_0="Authorization: Basic " + auth)
    with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as errors:
        result = subprocess.run(_command(*args), input=data, stdout=output, stderr=errors, env=env)
        if result.returncode == -signal.SIGXFSZ or output.tell() > limit:
            raise SnapshotUnavailable
        result.check_returncode()
        if errors.tell():
            raise SnapshotUnavailable
        output.seek(0)
        return output.read()


def snapshot_limit(prefix: bytes) -> int:
    """Only Git's raw and numstat records can use the extra inventory space."""
    boundary = prefix.find(b"\0\0", 0, _MAX_INVENTORY)
    # A longer inventory still counts against the total, including when
    # the separator crosses the end of the buffered prefix.
    return MAX_DIFF + (boundary + 2 if boundary >= 0 else _MAX_INVENTORY)


def _compress_diff(stream: IO[bytes]) -> bytes:
    # A buffered read fills the prefix or reaches EOF. Keep Git's global
    # rename pass and full object IDs without spooling the patch to disk.
    chunk = stream.read(_MAX_INVENTORY)
    remaining = snapshot_limit(chunk)
    compressor = zlib.compressobj(1, wbits=31)
    packed = bytearray()
    while chunk:
        remaining -= len(chunk)
        if remaining < 0:
            raise SnapshotUnavailable
        packed.extend(compressor.compress(chunk))
        if len(packed) > MAX_COMPRESSED:
            raise SnapshotUnavailable
        chunk = stream.read(min(256 * 1024, remaining + 1))
    packed.extend(compressor.flush())
    if len(packed) > MAX_COMPRESSED:
        raise SnapshotUnavailable
    return bytes(packed)


def _comparison(*args: str) -> bytes:
    # Keep stderr separate. Even a successful exit can warn about skipped renames.
    with tempfile.TemporaryFile() as errors, subprocess.Popen(
        _command(*args), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=errors,
    ) as process:
        assert process.stdout is not None
        try:
            packed = _compress_diff(process.stdout)
        except SnapshotUnavailable:
            process.kill()
            raise
        if status := process.wait():
            raise subprocess.CalledProcessError(status, process.args)
        if errors.tell():
            raise SnapshotUnavailable
        return packed


def _download(repository: str, comparison: str, head: str, token: bytes) -> bytes:
    """Runs only in the isolated child. No repository code or checkout."""
    auth = base64.b64encode(b"x-access-token:" + token).decode() if token else ""
    _git("init", "--quiet", "--bare", "--template=")
    _git("remote", "add", "origin", f"https://github.com/{repository}.git")

    used = 0

    def fetch(args: tuple[str, ...], data: bytes = b"") -> None:
        nonlocal used
        resource.setrlimit(resource.RLIMIT_FSIZE, (_MAX_PACKS - used, MAX_DIFF))
        try:
            _git("-c", "fetch.negotiationAlgorithm=noop", "fetch", "--quiet", "--no-tags",
                 "--no-write-fetch-head", "--no-auto-gc", "--no-recurse-submodules",
                 *args, data=data, auth=auth)
        finally:
            resource.setrlimit(resource.RLIMIT_FSIZE, (MAX_DIFF, MAX_DIFF))
            # index-pack can hit the file limit and leave a full temporary
            # pack while its parent just reports a generic fetch failure.
            used = sum(p.stat().st_size for p in Path("objects").rglob("*") if p.is_file())
            if used >= _MAX_PACKS:
                raise SnapshotUnavailable

    # GitHub has already resolved the merge base. A shallow local merge-base
    # search could return a plausible but different ancestor.
    fetch(("--depth=1", "--filter=blob:none", "origin", comparison, head))
    flags = ("diff", "--no-color", "--no-ext-diff", "--no-textconv", "--no-abbrev", "--raw", "-z")
    raw = _git(*flags, "--no-renames", comparison, head, "--", limit=_MAX_INVENTORY)
    fields = raw.removesuffix(b"\0").split(b"\0")
    if len(fields) % 2 or len(fields) > 4 * MAX_FILES:
        raise SnapshotUnavailable
    objects: set[bytes] = set()
    for header in fields[::2]:
        old_mode, new_mode, old, new, _ = header[1:].split()
        if {old_mode, new_mode} - {b"100644", b"100755", b"000000"}:
            raise SnapshotUnavailable
        objects.update((old, new))
    del raw, fields
    objects.discard(b"0" * 40)
    if not objects or len(objects) > 2 * MAX_FILES:
        raise SnapshotUnavailable
    ids = sorted(objects)
    expanded = 0
    for start in range(0, len(ids), 2000):
        group = ids[start:start + 2000]
        request = b"\n".join(group) + b"\n"
        fetch(("--stdin", "origin"), request)
        sizes = _git("cat-file", "--batch-check", data=request, limit=200_000)
        for expected, line in zip(group, sizes.splitlines(), strict=True):
            oid, kind, size = line.split()
            expanded += int(size)
            if oid != expected or kind != b"blob" or int(size) > 2_000_000 or expanded > _MAX_BLOBS:
                raise SnapshotUnavailable
    return _comparison(
        *flags, "--numstat", "-p", "--full-index", "--find-renames=50%",
        "-l2500", comparison, head, "--",
    )


if __name__ == "__main__":
    # Avoid preexec_fn in the threaded gateway. Limits apply before any Git I/O.
    resource.setrlimit(resource.RLIMIT_FSIZE, (MAX_DIFF, MAX_DIFF))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    if sys.platform == "linux":
        resource.setrlimit(resource.RLIMIT_AS, (144 * 1024**2, 144 * 1024**2))
    try:
        snapshot = _download(sys.argv[1], sys.argv[2], sys.argv[3], sys.stdin.buffer.read())
    except SnapshotUnavailable:
        sys.exit(_UNSUPPORTED)
    sys.stdout.buffer.write(snapshot)
