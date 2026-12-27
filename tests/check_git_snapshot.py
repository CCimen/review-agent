"""Offline image check for the installed gateway's isolated Git process."""

import base64
import gzip
from http.server import BaseHTTPRequestHandler, HTTPServer
import os
from pathlib import Path
import random
import secrets
import select
import shutil
import ssl
import subprocess
import threading
import tempfile
import time
from unittest.mock import patch

from review_agent.cli import github_gateway  # noqa: F401 - include the service's normal imports
from review_agent.github import git_changes, git_snapshot
from review_agent.github.client import GitHubReadClient
from review_agent.github.source import ReviewFileCache, ReviewFileKey


def make_revision(git: str, remote: Path, version: str) -> str:
    with subprocess.Popen(
        [git, "-C", remote, "fast-import", "--quiet"], stdin=subprocess.PIPE
    ) as proc:
        assert proc.stdin
        out = proc.stdin
        out.write(b"commit refs/heads/main\ncommitter Fixture <ci@example.test> 1712345671 +0000\ndata 3\nrun\n")
        if version != "A":
            out.write(b"from refs/heads/main^0\n")
        random_bytes = random.Random(44)
        counts = {"A": 20_000, "B": 20_000, "blob": 1, "aggregate": 21, "snapshot": 16, "pack": 3001, "small": 3001}
        for i in range(counts[version]):
            if version in {"blob", "aggregate", "snapshot"}:
                # Zeroes keep the pack and binary diff small. Distinct lengths
                # prevent Git from deduplicating the 21 blobs totalling >40 MiB.
                size = 2_000_001 if version == "blob" else 2_000_000 - i
                out.write(f"M 100644 inline {version}/{i}.bin\ndata {size}\n".encode())
                # Sixteen text files fit the blob budget but exceed the raw
                # transport limit even though their contents compress well.
                out.write(b"x" * size if version == "snapshot" else bytes(size))
                out.write(b"\n")
                continue
            if version == "pack":
                # Incompressible additions exceed the 24 MiB pack budget.
                out.write(f"M 100644 inline extra/{i}.bin\ndata 10000\n".encode()
                          + random_bytes.randbytes(10_000) + b"\n")
                continue
            if version == "small":
                out.write(f"M 100644 inline small/{i:04}.txt\ndata 5\n{i:04}\n\n".encode())
                continue
            # Exercise the inexact rename search up to its configured limit.
            moved = i < 2500
            # Repeated paths push headers plus hunks past 24 MiB.
            name = f"src/components/navigation/pages/{i:05}.txt"
            if moved and version == "B":
                out.write(f"D {name}\n".encode())
                name = f"new/renamed_{i:05}.txt"
            data = "".join(
                f"{'A' if moved and j else version} abcdefghij{i:05} {j:02}\n" for j in range(25)
            ).encode()
            out.write(f"M 100644 inline {name}\ndata {len(data)}\n".encode() + data + b"\n")
        out.write(b"done\n")
        out.close()
        assert proc.wait(timeout=60) == 0
    return subprocess.check_output([git, "-C", remote, "rev-parse", "refs/heads/main"], text=True).strip()


def upstream(root: Path, git: str, expected_auth: str) -> HTTPServer:
    """A loopback HTTPS remote in the network-disabled test container."""
    cert, key = root / "localhost.crt", root / "localhost.key"
    subprocess.run([
        "openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
        "-nodes", "-days", "1", "-subj", "/CN=localhost", "-addext", "subjectAltName=IP:127.0.0.1",
        "-out", cert, "-keyout", key,
    ], check=True, stderr=subprocess.DEVNULL)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(cert, key)
    key.unlink()

    class UploadPack(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self) -> None:
            path, _, query = self.path.partition("?")
            if path not in {"/upstream/info/refs", "/upstream/git-upload-pack"}:
                self.send_error(404)
                return
            if self.headers.get_all("Authorization") != [expected_auth]:
                self.send_error(403)
                return
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            with subprocess.Popen(
                [git, "http-backend"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                env={
                    "PATH": os.environ["PATH"], "GIT_PROJECT_ROOT": str(root), "GIT_HTTP_EXPORT_ALL": "1",
                    "REQUEST_METHOD": self.command, "PATH_INFO": path, "QUERY_STRING": query,
                    "CONTENT_TYPE": self.headers.get("Content-Type", ""), "CONTENT_LENGTH": str(len(body)),
                    "HTTP_GIT_PROTOCOL": self.headers.get("Git-Protocol", ""),
                    "HTTP_CONTENT_ENCODING": self.headers.get("Content-Encoding", ""),
                },
            ) as response:
                assert response.stdin and response.stdout
                response.stdin.write(body)
                response.stdin.close()
                # Frame the CGI body explicitly. A bare TLS close without a
                # length or terminating chunk is an interrupted read in GnuTLS.
                self.send_response_only(200)
                self.send_header("Transfer-Encoding", "chunked")
                self.send_header("Connection", "close")
                self.flush_headers()
                try:
                    while line := response.stdout.readline():
                        self.wfile.write(line)
                        if line in (b"\r\n", b"\n"):
                            break
                    while data := response.stdout.read(64 * 1024):
                        self.wfile.write(f"{len(data):x}\r\n".encode() + data + b"\r\n")
                    self.wfile.write(b"0\r\n\r\n")
                except (BrokenPipeError, ConnectionResetError, ssl.SSLEOFError):
                    # An oversized pack is cut off while Git is still sending.
                    response.stdout.close()
                    return
                assert response.wait(timeout=30) == 0

        do_POST = do_GET

    server = HTTPServer(("127.0.0.1", 0), UploadPack)
    server.socket = tls.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def filled_file_cache() -> ReviewFileCache:
    # Full 500-character paths with four-byte Unicode and distinct, resident payloads.
    prefix = ("\U0001f4c1" * 49 + "/") * 9
    keys = [ReviewFileKey(1, f"{i:040x}", f"{prefix}{i:050d}") for i in range(1, 257)]
    cache = ReviewFileCache()
    # Only the entry limit can evict an empty file at exactly 4 MB.
    empty = ReviewFileKey(1, "a" * 40, "empty.txt")
    cache.put(empty, b"")
    assert cache.get(empty) == b""
    for key in keys:
        cache.put(key, key.commit_sha.encode().ljust(4_000_000 // len(keys), b"."))
    assert cache.get(empty) is None
    assert all(cache.get(key) is not None for key in keys)
    return cache


def check(root: Path) -> None:
    git = shutil.which("git")
    assert git
    helpers = Path(subprocess.check_output([git, "--exec-path"], text=True).strip())
    assert os.access(helpers / "git-remote-https", os.X_OK)
    remote = root / "upstream"
    subprocess.run([git, "init", "--bare", "--quiet", "--object-format=sha1", remote], check=True)
    for option in ("allowFilter", "allowAnySHA1InWant"):
        subprocess.run([git, "-C", remote, "config", f"uploadpack.{option}", "true"], check=True)
    base = make_revision(git, remote, "A")
    head = make_revision(git, remote, "B")

    token = secrets.token_hex(16)
    client = GitHubReadClient(token)
    encoded = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    server = upstream(root, git, f"Basic {encoded}")
    url = f"https://127.0.0.1:{server.server_port}/upstream"
    # The child has no test-URL option. Redirect only this fixture URL, with
    # TLS verification against the disposable server certificate.
    wrapper = root / "git"
    interrupt = root / "interrupt-fetch"
    diagnostic = root / "comparison-status"
    wrapper.write_text(
        # Save diagnostics only in this offline fixture. Preserve stderr so
        # the gateway still rejects Git warnings such as skipped renames.
        '#!/bin/sh\n'
        # Only the URL scope changes. Git must forward the original header to
        # both discovery and upload-pack, including the later blob fetches.
        'if [ "$GIT_ALLOW_PROTOCOL" = https ]; then\n'
        '  [ "$GIT_CONFIG_KEY_0" = "http.https://github.com/.extraHeader" ] || exit 1\n'
        '  case " $* " in\n'
        '    *" fetch "*)\n'
        f'      if [ -p "{interrupt}" ]; then\n'
        f'        exec 3>"{interrupt}"\n'
        '        echo ready >&3\n'
        '        exec sleep 15\n'
        '      fi\n'
        f'      if [ -f "{interrupt}" ]; then rm "{interrupt}"; exit 1; fi ;;\n'
        '  esac\n'
        f'  export GIT_CONFIG_KEY_0="http.{url}.extraHeader"\n'
        'fi\n'
        f'"{git}" -c "http.sslCAInfo={root}/localhost.crt" '
        f'-c "url.{url}.insteadOf=https://github.com/test/repo.git" "$@" 2>"{root}/git.err"\n'
        f'status=$?\ncat "{root}/git.err" >&2\n'
        'case " $* " in\n'
        '  *" --numstat "*)\n'
        f'    if [ "$status" = 0 ] && [ -f "{diagnostic}" ]; then\n'
        f'      status=$(cat "{diagnostic}"); rm "{diagnostic}"\n'
        '      echo "comparison diagnostic" >&2\n'
        '    fi ;;\n'
        'esac\n'
        'exit "$status"\n'
    )
    wrapper.chmod(0o700)
    os.environ["PATH"] = str(root) + os.pathsep + os.environ["PATH"]
    scratch = Path(tempfile.gettempdir())
    before = set(scratch.glob("review-git-*"))
    file_cache = filled_file_cache()
    comparisons = b"x" * (2 * git_snapshot.MAX_COMPRESSED)
    try:
        interrupt.touch()
        try:
            client.request_large_diff("test/repo", base, head)
        except OSError:
            assert not interrupt.exists(), "Git failed before the first fetch"
        else:
            raise AssertionError("Expected an interrupted Git fetch")

        # A stalled Git child holds the pipe open even if the Python helper
        # exits. Require both a started fetch and EOF before the next request.
        os.mkfifo(interrupt)
        with (
            os.fdopen(os.open(interrupt, os.O_RDONLY | os.O_NONBLOCK), "rb", buffering=0) as pipe,
            patch.object(git_snapshot, "DOWNLOAD_SECONDS", 3),
        ):
            try:
                client.request_large_diff("test/repo", base, head)
            except TimeoutError:
                assert pipe.read(6) == b"ready\n", "Timed out before Git started fetching"
                assert select.select([pipe], [], [], 2)[0] and pipe.read(1) == b"", "Git survived timeout"
            else:
                raise AssertionError("Expected a stalled Git fetch to time out")
        interrupt.unlink()
        assert set(scratch.glob("review-git-*")) == before

        start = time.monotonic()
        packed = client.request_large_diff("test/repo", base, head)
        elapsed = time.monotonic() - start
        for limit in ("blob", "aggregate", "snapshot", "pack"):
            overflow = make_revision(git, remote, limit)
            try:
                client.request_large_diff("test/repo", head, overflow)
            except git_snapshot.SnapshotUnavailable:
                pass
            else:
                raise AssertionError(f"Git {limit} size limit was not enforced")
            head = overflow  # Isolate each limit from the previous additions.

        # Unchanged objects in the oversized parent must not consume the next
        # comparison's transfer budget.
        child = make_revision(git, remote, "small")
        # A failed comparison must remain retryable even when it also warns.
        for status, error in (("1", OSError), ("0", git_snapshot.SnapshotUnavailable)):
            diagnostic.write_text(status)
            try:
                client.request_large_diff("test/repo", head, child)
            except error:
                assert not diagnostic.exists(), "Git failed before the comparison"
            else:
                raise AssertionError(f"Accepted a Git diagnostic with exit status {status}")
        additions = git_changes.parse_changes(
            gzip.decompress(client.request_large_diff("test/repo", head, child)),
            reported=3001, additions=3001, deletions=0,
        )
        assert [f["path"] for f in additions] == [f"small/{i:04}.txt" for i in range(3001)]
        assert all(f["status"] == "added" for f in additions)
        del additions
    except Exception:
        diagnostics = root / "git.err"
        if diagnostics.exists():
            message = diagnostics.read_text(errors="replace")
            print("Offline Git stderr:", message.replace(token, "[redacted]").replace(encoded, "[redacted]")[-1200:])
        raise
    finally:
        server.shutdown()
        server.server_close()
        events = Path("/sys/fs/cgroup/memory.events")
        if events.exists():
            peak = events.with_name("memory.peak")
            if peak.exists():
                print("Peak cgroup bytes:", peak.read_text().strip())
            assert "oom_kill 0" in events.read_text().splitlines(), events.read_text()
    del file_cache, comparisons
    assert set(scratch.glob("review-git-*")) == before
    raw = gzip.decompress(packed)
    headers_and_hunks = len(raw) - raw.index(b"\0\0") - 2
    assert headers_and_hunks > git_changes.MAX_HUNK_BYTES and len(raw) <= git_snapshot.MAX_SNAPSHOT
    lines = 2500 + 17_500 * 25
    files = git_changes.parse_changes(raw, reported=20_000, additions=lines, deletions=lines)
    assert sum(file["status"] == "renamed" for file in files) == 2500
    assert files[0]["path"] == "new/renamed_00000.txt"
    assert files[0]["previous_path"] == "src/components/navigation/pages/00000.txt"
    assert files[-1]["path"] == "src/components/navigation/pages/19999.txt"
    assert files[-1]["patch"].endswith("+B abcdefghij19999 24\n")
    print(f"Git fixture: {elapsed:.2f}s, {len(packed)} compressed, {len(raw)} bytes, overflow rejected")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(dir=os.environ.get("FIXTURE_DIR")) as folder:
        check(Path(folder).resolve())
