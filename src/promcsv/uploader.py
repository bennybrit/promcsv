"""Upload backends for finished CSV files (S3, SFTP).

boto3 and paramiko are optional dependencies: each is imported lazily inside
its uploader so the rest of the tool (and the test suite) works without them
installed.
"""

from __future__ import annotations

import os
import posixpath
from pathlib import Path

from promcsv.config import ConfigError, S3Cfg, SFTP_ENV_PASSWORD, SftpCfg, UploadCfg

_RETRYABLE_CODES = frozenset(
    {
        "SlowDown",
        "RequestTimeout",
        "RequestTimeoutException",
        "InternalError",
        "ServiceUnavailable",
        "Throttling",
        "ThrottlingException",
    }
)


class UploadError(Exception):
    """An upload failed; retryable says whether trying again may help.

    kind is a short machine-readable identifier for logging: the S3 error
    code (e.g. "AccessDenied") or the exception type name.
    """

    def __init__(self, message: str, retryable: bool, kind: str | None = None):
        super().__init__(message)
        self.retryable = retryable
        self.kind = kind


def _classify(exc: BaseException) -> bool:
    """Return True if the exception is worth retrying.

    Exceptions carrying a botocore-style ``response`` dict are retryable on
    5xx status or a known throttling/transient error code; other client errors
    (4xx: AccessDenied, signature errors, ...) are permanent. Anything without
    that shape (connection errors, socket timeouts, endpoint errors) defaults
    to retryable.
    """
    response = getattr(exc, "response", None)
    if isinstance(response, dict):
        status = response.get("ResponseMetadata", {}).get("HTTPStatusCode")
        code = response.get("Error", {}).get("Code", "")
        return bool(status and status >= 500) or code in _RETRYABLE_CODES
    return True


def _error_kind(exc: BaseException) -> str:
    """Short identifier for a failure: the botocore error code, or the type name."""
    response = getattr(exc, "response", None)
    if isinstance(response, dict):
        return response.get("Error", {}).get("Code") or type(exc).__name__
    return type(exc).__name__


_SFTP_CONN_EXC_NAMES = frozenset(
    {
        "SSHException",
        "AuthenticationException",
        "BadHostKeyException",
        "NoValidConnectionsError",
        "ChannelException",
        "ProxyCommandFailure",
    }
)


def _classify_sftp(exc: BaseException) -> bool:
    """Return True if the exception is worth retrying (connection presumed dead).

    Like ``_classify`` for botocore, this duck-types paramiko by class name so
    it needs no paramiko import. Order matters: ConnectionResetError,
    BrokenPipeError and socket.timeout (an alias of TimeoutError since 3.10)
    are OSError subclasses and must be recognized as transient before the
    OSError catch, which covers SFTP status errors (permission denied, no such
    file, generic failure) and local file errors — those are permanent.
    Anything else defaults to retryable, same as S3.
    """
    if isinstance(exc, (ConnectionError, TimeoutError, EOFError)):
        return True
    if any(c.__name__ in _SFTP_CONN_EXC_NAMES for c in type(exc).__mro__):
        return True
    if isinstance(exc, OSError):
        return False
    return True


class Uploader:
    """Abstract upload backend."""

    def upload(self, path: Path, label: str) -> None:
        raise NotImplementedError

    def close(self) -> None:
        pass


def remote_subpath(layout: str, label: str, filename: str) -> str:
    """Relative remote path for a file: '<label>/<filename>' or just '<filename>' (flat).

    The single place that knows what an upload layout means; both uploaders
    route through it.
    """
    return f"{label}/{filename}" if layout == "per-target" else filename


class S3Uploader(Uploader):
    """Uploads CSV files to s3://{bucket}/{prefix}<subpath>.

    <subpath> is the file name (layout "flat", the default) or
    {label}/{filename} (layout "per-target").
    """

    def __init__(self, cfg: S3Cfg, client=None, layout: str = "flat"):
        self.cfg = cfg
        self.layout = layout
        if client is None:
            try:
                import boto3
                import botocore.config  # pragma: no cover - unreachable without boto3
            except ImportError:
                raise ConfigError(
                    [
                        'upload.target is "s3" but boto3 is not installed; install with: '
                        'python3.12 -m pip install boto3 (or pip install "promcsv[s3]")'
                    ]
                ) from None
            client = boto3.client(  # pragma: no cover - requires boto3
                "s3",
                region_name=cfg.region,
                endpoint_url=cfg.endpoint_url,
                config=botocore.config.Config(
                    retries={"max_attempts": 4, "mode": "standard"},
                    connect_timeout=10,
                    read_timeout=30,
                ),
            )
        self.client = client

    def upload(self, path: Path, label: str) -> None:
        """PUT the file's bytes; raises UploadError (with retryable) on failure."""
        try:
            body = path.read_bytes()
        except OSError as e:
            raise UploadError(
                f"cannot read {path}: {e}", retryable=False, kind=type(e).__name__
            ) from e
        key = f"{self.cfg.prefix}{remote_subpath(self.layout, label, path.name)}"
        kwargs: dict = {
            "Bucket": self.cfg.bucket,
            "Key": key,
            "Body": body,
            "ContentType": "application/gzip" if path.name.endswith(".gz") else "text/csv",
        }
        if self.cfg.sse is not None:
            kwargs["ServerSideEncryption"] = self.cfg.sse
        if self.cfg.kms_key_id is not None:
            kwargs["SSEKMSKeyId"] = self.cfg.kms_key_id
        if self.cfg.storage_class is not None:
            kwargs["StorageClass"] = self.cfg.storage_class
        try:
            self.client.put_object(**kwargs)
        except Exception as e:
            raise UploadError(
                f"upload of {path} to s3://{self.cfg.bucket}/{key} failed: {e}",
                retryable=_classify(e),
                kind=_error_kind(e),
            ) from e

    def close(self) -> None:
        close = getattr(self.client, "close", None)
        if close is not None:
            close()


class _ParamikoConn:  # pragma: no cover - requires paramiko
    """Thin holder for a connected paramiko SSH client + SFTP session.

    Exposes exactly the operations SftpUploader needs, so tests can substitute
    a duck-typed fake through the client_factory hook.
    """

    def __init__(self, ssh, sftp):
        self._ssh = ssh
        self._sftp = sftp

    def mkdir(self, path: str) -> None:
        self._sftp.mkdir(path)

    def putfo(self, fh, path: str) -> None:
        self._sftp.putfo(fh, path)

    def posix_rename(self, old: str, new: str) -> None:
        self._sftp.posix_rename(old, new)

    def rename(self, old: str, new: str) -> None:
        self._sftp.rename(old, new)

    def remove(self, path: str) -> None:
        self._sftp.remove(path)

    def close(self) -> None:
        try:
            self._sftp.close()
        finally:
            self._ssh.close()


class SftpUploader(Uploader):
    """Uploads CSV files to sftp://{host}{remote_dir}/<subpath>.

    <subpath> is the file name (layout "flat", the default) or
    {label}/{filename} (layout "per-target"). Files are written to a ".part"
    name and renamed into place so consumers never observe partial files. The
    connection is opened lazily on first upload and kept across cycles; on a
    retryable failure it is dropped so the next upload reconnects.
    """

    def __init__(self, cfg: SftpCfg, client_factory=None, layout: str = "flat"):
        self.cfg = cfg
        self.layout = layout
        if client_factory is None:
            try:
                import paramiko  # noqa: F401 - availability check; _connect imports it
            except ImportError:
                raise ConfigError(
                    [
                        'upload.target is "sftp" but paramiko is not installed; install with: '
                        'python3.12 -m pip install paramiko (or pip install "promcsv[sftp]")'
                    ]
                ) from None
            client_factory = self._connect  # pragma: no cover - requires paramiko
        # Auth presence and known_hosts are config problems, not transport
        # problems, so they are checked even with an injected factory.
        if cfg.key_file is None and not os.environ.get(SFTP_ENV_PASSWORD):
            raise ConfigError(
                [
                    f"upload.sftp: no key_file configured and {SFTP_ENV_PASSWORD} is not set; "
                    f"provide one (see README, SFTP upload)"
                ]
            )
        if not cfg.known_hosts.is_file() or not os.access(cfg.known_hosts, os.R_OK):
            raise ConfigError([f"upload.sftp.known_hosts: cannot read {cfg.known_hosts}"])
        self._client_factory = client_factory
        self._conn = None
        self._known_dirs: set[str] = set()

    def _connect(self) -> _ParamikoConn:  # pragma: no cover - requires paramiko
        """Open the SSH connection + SFTP session per the configured auth."""
        import paramiko

        cfg = self.cfg
        ssh = paramiko.SSHClient()
        ssh.load_host_keys(str(cfg.known_hosts))
        ssh.set_missing_host_key_policy(paramiko.RejectPolicy())
        ssh.connect(
            cfg.host,
            port=cfg.port,
            username=cfg.username,
            key_filename=str(cfg.key_file) if cfg.key_file else None,
            password=None if cfg.key_file else os.environ[SFTP_ENV_PASSWORD],
            timeout=10,
            allow_agent=False,
            look_for_keys=False,
        )
        sftp = ssh.open_sftp()
        # A stalled channel op raises socket.timeout instead of hanging the
        # main loop until the systemd watchdog fires.
        sftp.get_channel().settimeout(30.0)
        # Dead-peer detection; also keeps NAT/firewall state alive across the
        # ~5-minute inter-cycle idle.
        ssh.get_transport().set_keepalive(30)
        return _ParamikoConn(ssh, sftp)

    def _ensure_conn(self):
        """Return the cached connection, opening one on first use."""
        if self._conn is None:
            try:
                self._conn = self._client_factory()
            except Exception as e:
                raise UploadError(
                    f"sftp connect to {self.cfg.host}:{self.cfg.port} failed: {e}",
                    retryable=True,
                    kind=type(e).__name__,
                ) from e
        return self._conn

    def _ensure_remote_dir(self, conn, rdir: str) -> None:
        """mkdir -p for rdir; existing components are tolerated, results cached."""
        if rdir in self._known_dirs:
            return
        prefix = "/" if rdir.startswith("/") else ""
        current = ""
        for part in [p for p in rdir.split("/") if p]:
            current = f"{current}/{part}" if current else f"{prefix}{part}"
            try:
                conn.mkdir(current)
            except OSError:
                pass  # exists (or truly broken: the following putfo will fail)
        self._known_dirs.add(rdir)

    def upload(self, path: Path, label: str) -> None:
        """PUT the file via a temporary .part name, then rename into place."""
        cfg = self.cfg
        # posixpath.join (not an f-string): remote_dir "/" (chrooted SFTP
        # accounts) must yield "/<name>", never "//<name>".
        final = posixpath.join(cfg.remote_dir, remote_subpath(self.layout, label, path.name))
        part = final + ".part"
        rdir = posixpath.dirname(final)
        try:
            fh = path.open("rb")
        except OSError as e:
            raise UploadError(
                f"cannot read {path}: {e}", retryable=False, kind=type(e).__name__
            ) from e
        try:
            with fh:
                conn = self._ensure_conn()
                self._ensure_remote_dir(conn, rdir)
                conn.putfo(fh, part)
            try:
                conn.posix_rename(part, final)
            except OSError as e:
                if "unsupported" not in str(e).lower():
                    raise
                # Server without the posix-rename@openssh.com extension:
                # emulate by deleting any previous file, then plain rename.
                try:
                    conn.remove(final)
                except OSError:
                    pass
                conn.rename(part, final)
        except UploadError:
            raise
        except Exception as e:
            retryable = _classify_sftp(e)
            self._known_dirs.clear()  # remote state unknown
            if retryable:
                # Connection presumed dead; the next upload reconnects.
                self._disconnect()
            raise UploadError(
                f"upload of {path} to sftp://{cfg.host}{final} failed: {e}",
                retryable=retryable,
                kind=type(e).__name__,
            ) from e

    def _disconnect(self) -> None:
        conn, self._conn = self._conn, None
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    def close(self) -> None:
        self._disconnect()


def make_uploader(upload_cfg: UploadCfg) -> Uploader | None:
    """Build the configured uploader ("none" -> None); defensive on unknown targets."""
    if upload_cfg.target == "none":
        return None
    if upload_cfg.target == "s3":
        return S3Uploader(upload_cfg.s3, layout=upload_cfg.layout)
    if upload_cfg.target == "sftp":
        return SftpUploader(upload_cfg.sftp, layout=upload_cfg.layout)
    raise ConfigError([f"upload.target: unsupported target {upload_cfg.target!r}"])
