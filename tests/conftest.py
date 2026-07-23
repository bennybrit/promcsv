"""Shared fixtures: config builder, fake HTTP session, fake S3 client, local HTTP server."""

from __future__ import annotations

import http.server
import threading
import time
from pathlib import Path

import pytest
import yaml

from promcsv.config import Config, load_config

DATA_DIR = Path(__file__).parent / "data"

MINIMAL_CONFIG = {
    "output_dir": "OVERRIDDEN-PER-TEST",
    "targets": [{"label": "t1", "url": "http://127.0.0.1:1/metrics"}],
}


def _deep_merge(base: dict, override: dict) -> dict:
    out = dict(base)
    for k, val in override.items():
        if isinstance(val, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], val)
        else:
            out[k] = val
    return out


@pytest.fixture
def write_config(tmp_path):
    """Write a config YAML (minimal defaults deep-merged with overrides), return its path."""

    def _write(overrides: dict | None = None, *, raw: str | None = None) -> Path:
        cfg_path = tmp_path / "config.yaml"
        if raw is not None:
            cfg_path.write_text(raw, encoding="utf-8")
            return cfg_path
        data = _deep_merge(MINIMAL_CONFIG, overrides or {})
        if data.get("output_dir") == "OVERRIDDEN-PER-TEST":
            data["output_dir"] = str(tmp_path / "out")
        cfg_path.write_text(yaml.safe_dump(data), encoding="utf-8")
        return cfg_path

    return _write


@pytest.fixture
def make_config(write_config):
    """Build a validated Config object from overrides (through the real loader)."""

    def _make(overrides: dict | None = None) -> Config:
        return load_config(write_config(overrides))

    return _make


class FakeResponse:
    def __init__(self, status_code=200, body=b"", encoding="utf-8", chunk_size=None):
        self.status_code = status_code
        self._body = body if isinstance(body, bytes) else body.encode("utf-8")
        self.encoding = encoding
        self.headers = {}
        self._chunk_size = chunk_size

    def iter_content(self, chunk_size=65536):
        size = self._chunk_size or chunk_size
        for i in range(0, len(self._body), size):
            yield self._body[i : i + size]

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class FakeSession:
    """requests.Session stand-in: returns canned responses or raises canned exceptions."""

    def __init__(self, response=None, exc=None):
        self.response = response
        self.exc = exc
        self.calls = []
        self.headers = {}

    def get(self, url, **kwargs):
        self.calls.append({"url": url, **kwargs})
        if self.exc is not None:
            raise self.exc
        return self.response

    def close(self):
        pass


class FakeClientError(Exception):
    """Duck-typed botocore ClientError: carries the .response dict shape."""

    def __init__(self, code="AccessDenied", status=403, message="denied"):
        self.response = {
            "Error": {"Code": code, "Message": message},
            "ResponseMetadata": {"HTTPStatusCode": status},
        }
        super().__init__(f"An error occurred ({code}): {message}")


class FakeS3Client:
    """Records put_object calls; raises a queued exception if configured."""

    def __init__(self):
        self.calls: list[dict] = []
        self.exceptions: list[Exception] = []  # popped one per call, FIFO

    def put_object(self, **kwargs):
        self.calls.append(kwargs)
        if self.exceptions:
            raise self.exceptions.pop(0)
        return {}

    def close(self):
        pass


@pytest.fixture
def fake_s3_client():
    return FakeS3Client()


class FakeSftpConn:
    """Duck-typed _ParamikoConn: records ops, raises queued per-op exceptions,
    simulates a remote fs."""

    def __init__(self):
        self.calls: list[tuple] = []  # ("mkdir", "/up"), ("putfo", "/up/x.part"), ...
        self.exceptions: dict[str, list[Exception]] = {}  # op name -> FIFO of exceptions
        self.files: dict[str, bytes] = {}
        self.dirs: set[str] = set()
        self.closed = False

    def _op(self, name, *args):
        """Record the call, then raise the next queued exception for that op (if any)."""
        self.calls.append((name, *args))
        queue = self.exceptions.get(name)
        if queue:
            raise queue.pop(0)

    def mkdir(self, path):
        self._op("mkdir", path)
        self.dirs.add(path)

    def putfo(self, fh, path):
        self._op("putfo", path)
        self.files[path] = fh.read()

    def posix_rename(self, old, new):
        self._op("posix_rename", old, new)
        self._move(old, new)

    def rename(self, old, new):
        self._op("rename", old, new)
        self._move(old, new)

    def _move(self, old, new):
        try:
            self.files[new] = self.files.pop(old)
        except KeyError:
            raise IOError(f"no such file: {old}") from None

    def remove(self, path):
        self._op("remove", path)
        if path not in self.files:
            raise FileNotFoundError(path)
        del self.files[path]

    def close(self):
        self.closed = True
        self._op("close")


class SSHException(Exception):
    """Duck-typed paramiko.SSHException: only the class NAME matters to _classify_sftp."""


class AuthenticationException(SSHException):
    """Duck-typed paramiko.AuthenticationException (SSHException subclass, as in paramiko)."""


class BadHostKeyException(Exception):
    """Duck-typed paramiko.BadHostKeyException (name-matched on its own)."""


class _CorpusHandler(http.server.BaseHTTPRequestHandler):
    body: bytes = b""
    status: int = 200
    delay: float = 0.0

    def do_GET(self):
        if self.delay:
            time.sleep(self.delay)
        self.send_response(self.status)
        self.send_header("Content-Type", "text/plain; version=0.0.4")
        self.end_headers()
        self.wfile.write(self.body)

    def log_message(self, *args):
        pass


@pytest.fixture
def local_metrics_server():
    """Start stdlib HTTP servers serving given bodies; yields a factory, cleans up after."""
    servers = []

    def _start(body: bytes | str = b"", status: int = 200, delay: float = 0.0) -> str:
        handler = type(
            "Handler",
            (_CorpusHandler,),
            {
                "body": body if isinstance(body, bytes) else body.encode("utf-8"),
                "status": status,
                "delay": delay,
            },
        )
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        servers.append(srv)
        return f"http://127.0.0.1:{srv.server_address[1]}/metrics"

    yield _start
    for srv in servers:
        srv.shutdown()
        srv.server_close()


def corpus(name: str) -> str:
    return (DATA_DIR / f"{name}.prom").read_text(encoding="utf-8")
