"""Uploader tests: key/kwargs construction, error classification, SFTP protocol.

No boto3 or paramiko needed.
"""

from __future__ import annotations

import socket
from pathlib import Path

import pytest

from conftest import (
    AuthenticationException,
    BadHostKeyException,
    FakeClientError,
    FakeS3Client,
    FakeSftpConn,
    SSHException,
)
from promcsv import uploader
from promcsv.config import ConfigError, S3Cfg, SFTP_ENV_PASSWORD, SftpCfg, UploadCfg
from promcsv.uploader import (
    S3Uploader,
    SftpUploader,
    UploadError,
    Uploader,
    _classify,
    _classify_sftp,
    make_uploader,
    remote_subpath,
)


def s3cfg(**overrides) -> S3Cfg:
    base = dict(
        bucket="bkt",
        prefix="pre/",
        region="us-east-1",
        endpoint_url=None,
        sse=None,
        kms_key_id=None,
        storage_class=None,
    )
    base.update(overrides)
    return S3Cfg(**base)


@pytest.fixture
def csv_file(tmp_path) -> Path:
    path = tmp_path / "t1-20260721.csv"
    path.write_bytes(b"timestamp,metric,value\n2026-07-21T00:00:00Z,up,1\n")
    return path


# --- make_uploader ---------------------------------------------------------


def test_make_uploader_none_returns_none():
    assert make_uploader(UploadCfg(target="none", s3=None)) is None


def test_make_uploader_s3_builds_s3_uploader(monkeypatch):
    seen = {}

    def fake_init(self, cfg, client=None, layout="flat"):
        seen["cfg"] = cfg
        seen["layout"] = layout
        self.cfg = cfg
        self.client = client

    monkeypatch.setattr(uploader.S3Uploader, "__init__", fake_init)
    cfg = s3cfg()
    up = make_uploader(UploadCfg(target="s3", s3=cfg))
    assert isinstance(up, S3Uploader)
    assert seen["cfg"] is cfg


def test_make_uploader_unknown_target_raises():
    with pytest.raises(ConfigError) as e:
        make_uploader(UploadCfg(target="ftp", s3=None))
    assert "ftp" in str(e.value)


# --- S3Uploader.upload -----------------------------------------------------


def test_upload_puts_object_with_expected_kwargs(fake_s3_client, csv_file):
    up = S3Uploader(s3cfg(), client=fake_s3_client, layout="per-target")
    up.upload(csv_file, "mme")
    assert len(fake_s3_client.calls) == 1
    call = fake_s3_client.calls[0]
    assert call["Bucket"] == "bkt"
    assert call["Key"] == f"pre/mme/{csv_file.name}"
    assert call["Body"] == csv_file.read_bytes()
    assert call["ContentType"] == "text/csv"


def test_upload_empty_prefix(fake_s3_client, csv_file):
    up = S3Uploader(s3cfg(prefix=""), client=fake_s3_client, layout="per-target")
    up.upload(csv_file, "mme")
    assert fake_s3_client.calls[0]["Key"] == f"mme/{csv_file.name}"


def test_upload_sse_kwargs_passthrough(fake_s3_client, csv_file):
    cfg = s3cfg(sse="aws:kms", kms_key_id="k", storage_class="STANDARD_IA")
    up = S3Uploader(cfg, client=fake_s3_client)
    up.upload(csv_file, "mme")
    call = fake_s3_client.calls[0]
    assert call["ServerSideEncryption"] == "aws:kms"
    assert call["SSEKMSKeyId"] == "k"
    assert call["StorageClass"] == "STANDARD_IA"


def test_upload_omits_optional_kwargs_when_unset(fake_s3_client, csv_file):
    up = S3Uploader(s3cfg(), client=fake_s3_client)
    up.upload(csv_file, "mme")
    call = fake_s3_client.calls[0]
    assert "ServerSideEncryption" not in call
    assert "SSEKMSKeyId" not in call
    assert "StorageClass" not in call


@pytest.mark.parametrize(
    "exc,retryable",
    [
        (FakeClientError("AccessDenied", 403), False),
        (FakeClientError("SlowDown", 503), True),
        (FakeClientError("InternalError", 500), True),
        (FakeClientError("NoSuchBucket", 404), False),
        (ConnectionError("connection reset"), True),
    ],
)
def test_put_object_errors_become_upload_errors(csv_file, exc, retryable):
    client = FakeS3Client()
    client.exceptions.append(exc)
    up = S3Uploader(s3cfg(), client=client)
    with pytest.raises(UploadError) as e:
        up.upload(csv_file, "mme")
    assert e.value.retryable is retryable
    assert len(client.calls) == 1


def test_unreadable_file_is_permanent_and_skips_put(fake_s3_client, tmp_path):
    up = S3Uploader(s3cfg(), client=fake_s3_client)
    with pytest.raises(UploadError) as e:
        up.upload(tmp_path / "does-not-exist.csv", "mme")
    assert e.value.retryable is False
    assert fake_s3_client.calls == []


# --- _classify -------------------------------------------------------------


class _RespAttr(Exception):
    """Exception carrying an arbitrary .response attribute."""

    def __init__(self, response):
        self.response = response
        super().__init__("boom")


@pytest.mark.parametrize(
    "exc,expected",
    [
        (FakeClientError("AccessDenied", 403), False),
        (FakeClientError("SignatureDoesNotMatch", 403), False),
        (FakeClientError("NoSuchBucket", 404), False),
        (FakeClientError("InvalidObjectName", 400), False),
        (FakeClientError("SlowDown", 503), True),
        (FakeClientError("RequestTimeout", 400), True),
        (FakeClientError("RequestTimeoutException", 400), True),
        (FakeClientError("InternalError", 500), True),
        (FakeClientError("ServiceUnavailable", 503), True),
        (FakeClientError("Throttling", 400), True),
        (FakeClientError("ThrottlingException", 400), True),
        (FakeClientError("SomethingUnknown", 502), True),  # 5xx status alone
        (_RespAttr({}), False),  # response dict shape but no error info -> permanent
        (_RespAttr(None), True),  # non-dict response (requests-style) -> safe default
        (ConnectionError("reset"), True),
        (TimeoutError(), True),
        (RuntimeError("could not connect to endpoint"), True),
    ],
)
def test_classify_table(exc, expected):
    assert _classify(exc) is expected


# --- boto3 lazy import / close / base class --------------------------------


def test_missing_boto3_raises_config_error():
    with pytest.raises(ConfigError) as e:
        S3Uploader(s3cfg())
    msg = str(e.value)
    assert "boto3 is not installed" in msg
    assert "pip install" in msg


def test_close_tolerates_client_without_close():
    up = S3Uploader(s3cfg(), client=object())
    up.close()  # must not raise


def test_close_with_fake_client(fake_s3_client):
    up = S3Uploader(s3cfg(), client=fake_s3_client)
    up.close()


def test_base_uploader_interface(csv_file):
    up = Uploader()
    with pytest.raises(NotImplementedError):
        up.upload(csv_file, "x")
    up.close()  # default no-op


# --- UploadError.kind / S3 ContentType --------------------------------------


def test_upload_error_kind_defaults_to_none():
    e = UploadError("boom", retryable=True)
    assert e.kind is None
    assert e.retryable is True


@pytest.mark.parametrize(
    "exc,kind",
    [
        (FakeClientError("AccessDenied", 403), "AccessDenied"),
        (FakeClientError("SlowDown", 503), "SlowDown"),
        (ConnectionError("reset"), "ConnectionError"),
        (_RespAttr({}), "_RespAttr"),  # response dict without a code -> type name
    ],
)
def test_put_object_error_kind(csv_file, exc, kind):
    client = FakeS3Client()
    client.exceptions.append(exc)
    up = S3Uploader(s3cfg(), client=client)
    with pytest.raises(UploadError) as e:
        up.upload(csv_file, "mme")
    assert e.value.kind == kind


def test_unreadable_file_kind_is_type_name(fake_s3_client, tmp_path):
    up = S3Uploader(s3cfg(), client=fake_s3_client)
    with pytest.raises(UploadError) as e:
        up.upload(tmp_path / "does-not-exist.csv", "mme")
    assert e.value.kind == "FileNotFoundError"


def test_upload_gz_gets_gzip_content_type(fake_s3_client, tmp_path):
    path = tmp_path / "t1-20260721.csv.gz"
    path.write_bytes(b"\x1f\x8b-fake-gzip-bytes")
    up = S3Uploader(s3cfg(), client=fake_s3_client)
    up.upload(path, "mme")
    assert fake_s3_client.calls[0]["ContentType"] == "application/gzip"


def test_upload_csv_keeps_text_csv_content_type(fake_s3_client, csv_file):
    up = S3Uploader(s3cfg(), client=fake_s3_client)
    up.upload(csv_file, "mme")
    assert fake_s3_client.calls[0]["ContentType"] == "text/csv"


# --- SftpUploader helpers ----------------------------------------------------


def sftpcfg(tmp_path, **overrides) -> SftpCfg:
    """SftpCfg with a readable known_hosts file created under tmp_path."""
    known_hosts = tmp_path / "known_hosts"
    if not known_hosts.exists():
        known_hosts.write_text("sftp.example.com ssh-ed25519 AAAA\n", encoding="utf-8")
    base = dict(
        host="sftp.example.com",
        port=22,
        username="prom",
        key_file=tmp_path / "id_ed25519",
        remote_dir="/up/mc",
        known_hosts=known_hosts,
    )
    base.update(overrides)
    return SftpCfg(**base)


class CountingFactory:
    """client_factory stand-in: counts calls, raises queued connect exceptions."""

    def __init__(self, conn=None):
        self.conn = conn or FakeSftpConn()
        self.count = 0
        self.exceptions: list[Exception] = []  # popped one per call, FIFO

    def __call__(self):
        self.count += 1
        if self.exceptions:
            raise self.exceptions.pop(0)
        return self.conn


# --- SftpUploader construction ----------------------------------------------


def test_sftp_constructs_with_key_file(tmp_path):
    up = SftpUploader(sftpcfg(tmp_path), client_factory=CountingFactory())
    assert up._conn is None


def test_sftp_constructs_with_env_password(tmp_path, monkeypatch):
    monkeypatch.setenv(SFTP_ENV_PASSWORD, "hunter2")
    SftpUploader(sftpcfg(tmp_path, key_file=None), client_factory=CountingFactory())


def test_sftp_no_key_and_no_password_raises(tmp_path, monkeypatch):
    monkeypatch.delenv(SFTP_ENV_PASSWORD, raising=False)
    with pytest.raises(ConfigError) as e:
        SftpUploader(sftpcfg(tmp_path, key_file=None), client_factory=CountingFactory())
    assert SFTP_ENV_PASSWORD in str(e.value)


def test_sftp_missing_known_hosts_raises(tmp_path):
    cfg = sftpcfg(tmp_path, known_hosts=tmp_path / "absent")
    with pytest.raises(ConfigError) as e:
        SftpUploader(cfg, client_factory=CountingFactory())
    assert "cannot read" in str(e.value)


def test_sftp_known_hosts_directory_raises(tmp_path):
    kh_dir = tmp_path / "kh_dir"
    kh_dir.mkdir()
    with pytest.raises(ConfigError) as e:
        SftpUploader(sftpcfg(tmp_path, known_hosts=kh_dir), client_factory=CountingFactory())
    assert "cannot read" in str(e.value)


def test_missing_paramiko_raises_config_error(tmp_path):
    # paramiko is genuinely absent on this host; client_factory=None takes
    # the live import path.
    with pytest.raises(ConfigError) as e:
        SftpUploader(sftpcfg(tmp_path))
    msg = str(e.value)
    assert "paramiko is not installed" in msg
    assert "pip install" in msg


# --- SftpUploader connection lifecycle ---------------------------------------


def test_sftp_factory_lazy_and_cached(tmp_path, csv_file):
    factory = CountingFactory()
    up = SftpUploader(sftpcfg(tmp_path), client_factory=factory)
    assert factory.count == 0  # not called at construction
    up.upload(csv_file, "mme")
    assert factory.count == 1  # called on first upload
    up.upload(csv_file, "mme")
    assert factory.count == 1  # cached, not called again


def test_sftp_reconnects_after_retryable_failure(tmp_path, csv_file):
    factory = CountingFactory()
    factory.conn.exceptions["putfo"] = [ConnectionResetError("reset")]
    up = SftpUploader(sftpcfg(tmp_path), client_factory=factory)
    with pytest.raises(UploadError) as e:
        up.upload(csv_file, "mme")
    assert e.value.retryable is True
    assert e.value.kind == "ConnectionResetError"
    assert factory.conn.closed is True  # connection dropped
    up.upload(csv_file, "mme")
    assert factory.count == 2  # reconnected


def test_sftp_keeps_connection_after_permanent_failure(tmp_path, csv_file):
    factory = CountingFactory()
    factory.conn.exceptions["putfo"] = [PermissionError("denied")]
    up = SftpUploader(sftpcfg(tmp_path), client_factory=factory)
    with pytest.raises(UploadError) as e:
        up.upload(csv_file, "mme")
    assert e.value.retryable is False
    assert e.value.kind == "PermissionError"
    assert factory.conn.closed is False  # connection kept
    up.upload(csv_file, "mme")
    assert factory.count == 1  # no reconnect


# --- SftpUploader.upload protocol ---------------------------------------------


def test_sftp_upload_protocol(tmp_path, csv_file):
    fake = FakeSftpConn()
    up = SftpUploader(
        sftpcfg(tmp_path), client_factory=CountingFactory(conn=fake), layout="per-target"
    )
    up.upload(csv_file, "mme")
    name = csv_file.name
    assert fake.calls == [
        ("mkdir", "/up"),
        ("mkdir", "/up/mc"),
        ("mkdir", "/up/mc/mme"),
        ("putfo", f"/up/mc/mme/{name}.part"),
        ("posix_rename", f"/up/mc/mme/{name}.part", f"/up/mc/mme/{name}"),
    ]
    assert fake.files[f"/up/mc/mme/{name}"] == csv_file.read_bytes()
    assert f"/up/mc/mme/{name}.part" not in fake.files
    # Second upload to the same label: directory creation is cached.
    up.upload(csv_file, "mme")
    assert [c for c in fake.calls if c[0] == "mkdir"] == [
        ("mkdir", "/up"),
        ("mkdir", "/up/mc"),
        ("mkdir", "/up/mc/mme"),
    ]


def test_sftp_relative_remote_dir(tmp_path, csv_file):
    fake = FakeSftpConn()
    up = SftpUploader(
        sftpcfg(tmp_path, remote_dir="up"),
        client_factory=CountingFactory(conn=fake),
        layout="per-target",
    )
    up.upload(csv_file, "mme")
    assert [c for c in fake.calls if c[0] == "mkdir"] == [
        ("mkdir", "up"),
        ("mkdir", "up/mme"),
    ]
    assert fake.files[f"up/mme/{csv_file.name}"] == csv_file.read_bytes()


def test_sftp_mkdir_exists_tolerated(tmp_path, csv_file):
    fake = FakeSftpConn()
    fake.exceptions["mkdir"] = [IOError("exists"), IOError("exists"), IOError("exists")]
    up = SftpUploader(
        sftpcfg(tmp_path), client_factory=CountingFactory(conn=fake), layout="per-target"
    )
    up.upload(csv_file, "mme")  # must not raise
    assert fake.files[f"/up/mc/mme/{csv_file.name}"] == csv_file.read_bytes()


def test_sftp_posix_rename_unsupported_falls_back(tmp_path, csv_file):
    fake = FakeSftpConn()
    fake.exceptions["posix_rename"] = [IOError("Operation unsupported")]
    up = SftpUploader(
        sftpcfg(tmp_path), client_factory=CountingFactory(conn=fake), layout="per-target"
    )
    up.upload(csv_file, "mme")
    name = csv_file.name
    # remove(final) is attempted (its FileNotFoundError tolerated), then rename.
    assert fake.calls[-2] == ("remove", f"/up/mc/mme/{name}")
    assert fake.calls[-1] == ("rename", f"/up/mc/mme/{name}.part", f"/up/mc/mme/{name}")
    assert fake.files[f"/up/mc/mme/{name}"] == csv_file.read_bytes()


def test_sftp_posix_rename_permission_error_no_fallback(tmp_path, csv_file):
    fake = FakeSftpConn()
    fake.exceptions["posix_rename"] = [PermissionError("denied")]
    up = SftpUploader(sftpcfg(tmp_path), client_factory=CountingFactory(conn=fake))
    with pytest.raises(UploadError) as e:
        up.upload(csv_file, "mme")
    assert e.value.retryable is False
    assert not any(c[0] in ("remove", "rename") for c in fake.calls)


# --- SftpUploader classification through upload() -----------------------------


def test_sftp_connect_failure_is_retryable(tmp_path, csv_file):
    factory = CountingFactory()
    factory.exceptions.append(ConnectionRefusedError("refused"))
    up = SftpUploader(sftpcfg(tmp_path), client_factory=factory)
    with pytest.raises(UploadError) as e:
        up.upload(csv_file, "mme")
    assert e.value.retryable is True
    assert e.value.kind == "ConnectionRefusedError"
    assert "connect" in str(e.value)
    assert factory.conn.calls == []  # no remote ops attempted


def test_sftp_putfo_socket_timeout_is_retryable(tmp_path, csv_file):
    exc = socket.timeout("timed out")
    factory = CountingFactory()
    factory.conn.exceptions["putfo"] = [exc]
    up = SftpUploader(sftpcfg(tmp_path), client_factory=factory)
    with pytest.raises(UploadError) as e:
        up.upload(csv_file, "mme")
    assert e.value.retryable is True
    # socket.timeout is TimeoutError since py3.10; don't hardcode the name.
    assert e.value.kind == type(exc).__name__
    up.upload(csv_file, "mme")
    assert factory.count == 2  # connection was dropped, factory called again


def test_sftp_putfo_auth_exception_is_retryable(tmp_path, csv_file):
    fake = FakeSftpConn()
    fake.exceptions["putfo"] = [AuthenticationException("auth failed")]
    up = SftpUploader(sftpcfg(tmp_path), client_factory=CountingFactory(conn=fake))
    with pytest.raises(UploadError) as e:
        up.upload(csv_file, "mme")
    assert e.value.retryable is True
    assert e.value.kind == "AuthenticationException"


def test_sftp_missing_local_file_no_remote_calls(tmp_path):
    factory = CountingFactory()
    up = SftpUploader(sftpcfg(tmp_path), client_factory=factory)
    with pytest.raises(UploadError) as e:
        up.upload(tmp_path / "does-not-exist.csv", "mme")
    assert e.value.retryable is False
    assert e.value.kind == "FileNotFoundError"
    assert factory.count == 0
    assert factory.conn.calls == []


# --- _classify_sftp -----------------------------------------------------------


@pytest.mark.parametrize(
    "exc,expected",
    [
        (SSHException("banner error"), True),
        (AuthenticationException("auth failed"), True),
        (BadHostKeyException("host key mismatch"), True),
        (EOFError(), True),
        (ConnectionResetError("reset"), True),
        (TimeoutError(), True),
        (BrokenPipeError("pipe"), True),
        (PermissionError("denied"), False),
        (FileNotFoundError("gone"), False),
        (IOError("Failure"), False),
        (RuntimeError("boom"), True),
    ],
)
def test_classify_sftp_table(exc, expected):
    assert _classify_sftp(exc) is expected


def test_fake_sftp_conn_matches_paramiko_conn_contract():
    """FakeSftpConn must expose exactly the _ParamikoConn surface SftpUploader uses.

    settimeout/set_keepalive live inside the pragma'd paramiko-only _connect
    path and are exercised only with paramiko installed, like boto3's client
    construction.
    """
    fake = FakeSftpConn()
    for op in ("mkdir", "putfo", "posix_rename", "rename", "remove", "close"):
        assert callable(getattr(fake, op))


# --- SftpUploader.close --------------------------------------------------------


def test_sftp_close_before_any_upload(tmp_path):
    factory = CountingFactory()
    up = SftpUploader(sftpcfg(tmp_path), client_factory=factory)
    up.close()  # never connected: no factory call, no error
    assert factory.count == 0


def test_sftp_close_after_upload_and_double_close(tmp_path, csv_file):
    fake = FakeSftpConn()
    up = SftpUploader(sftpcfg(tmp_path), client_factory=CountingFactory(conn=fake))
    up.upload(csv_file, "mme")
    up.close()
    assert fake.closed is True
    up.close()  # double close is safe


def test_sftp_close_swallows_conn_close_error(tmp_path, csv_file):
    fake = FakeSftpConn()
    fake.exceptions["close"] = [RuntimeError("boom")]
    up = SftpUploader(sftpcfg(tmp_path), client_factory=CountingFactory(conn=fake))
    up.upload(csv_file, "mme")
    up.close()  # must not raise


# --- make_uploader (sftp) -------------------------------------------------------


def test_make_uploader_sftp_builds_sftp_uploader(monkeypatch, tmp_path):
    seen = {}

    def fake_init(self, cfg, client_factory=None, layout="flat"):
        seen["cfg"] = cfg
        seen["layout"] = layout
        self.cfg = cfg

    monkeypatch.setattr(uploader.SftpUploader, "__init__", fake_init)
    cfg = sftpcfg(tmp_path)
    up = make_uploader(UploadCfg(target="sftp", s3=None, sftp=cfg))
    assert isinstance(up, SftpUploader)
    assert seen["cfg"] is cfg
    assert seen["layout"] == "flat"  # default layout flows through the factory


# --- v1.2: remote layout (flat | per-target) ---------------------------------


@pytest.mark.parametrize(
    ("layout", "label", "name", "expected"),
    [
        ("flat", "mme", "mme_x.csv", "mme_x.csv"),
        ("flat", "sgw-cp", "sgw-cp_x.csv.gz", "sgw-cp_x.csv.gz"),
        ("per-target", "mme", "mme_x.csv", "mme/mme_x.csv"),
        ("per-target", "core.v2_node-1", "f.csv", "core.v2_node-1/f.csv"),
    ],
)
def test_remote_subpath_table(layout, label, name, expected):
    assert remote_subpath(layout, label, name) == expected


def test_s3_flat_layout_is_default(fake_s3_client, csv_file):
    up = S3Uploader(s3cfg(), client=fake_s3_client)
    up.upload(csv_file, "mme")
    assert fake_s3_client.calls[0]["Key"] == f"pre/{csv_file.name}"  # no label dir


def test_s3_flat_empty_prefix_key_is_filename(fake_s3_client, csv_file):
    up = S3Uploader(s3cfg(prefix=""), client=fake_s3_client)
    up.upload(csv_file, "mme")
    assert fake_s3_client.calls[0]["Key"] == csv_file.name


def test_sftp_flat_layout_is_default(tmp_path, csv_file):
    fake = FakeSftpConn()
    up = SftpUploader(sftpcfg(tmp_path), client_factory=CountingFactory(conn=fake))
    up.upload(csv_file, "mme")
    name = csv_file.name
    assert fake.calls == [
        ("mkdir", "/up"),
        ("mkdir", "/up/mc"),  # remote_dir itself is still ensured; no label dir
        ("putfo", f"/up/mc/{name}.part"),
        ("posix_rename", f"/up/mc/{name}.part", f"/up/mc/{name}"),
    ]
    assert fake.files[f"/up/mc/{name}"] == csv_file.read_bytes()


@pytest.mark.parametrize("layout", ["flat", "per-target"])
def test_cross_backend_layout_consistency(tmp_path, csv_file, fake_s3_client, layout):
    """S3 key (empty prefix) and SFTP path relative to remote_dir agree with remote_subpath."""
    expected = remote_subpath(layout, "mme", csv_file.name)

    s3 = S3Uploader(s3cfg(prefix=""), client=fake_s3_client, layout=layout)
    s3.upload(csv_file, "mme")
    assert fake_s3_client.calls[0]["Key"] == expected

    fake = FakeSftpConn()
    sftp = SftpUploader(
        sftpcfg(tmp_path), client_factory=CountingFactory(conn=fake), layout=layout
    )
    sftp.upload(csv_file, "mme")
    assert f"/up/mc/{expected}" in fake.files


@pytest.mark.parametrize(
    ("layout", "mkdirs", "final_fmt"),
    [
        ("flat", [], "/{name}"),
        ("per-target", [("mkdir", "/mme")], "/mme/{name}"),
    ],
)
def test_sftp_chrooted_root_remote_dir(tmp_path, csv_file, layout, mkdirs, final_fmt):
    """remote_dir '/' (chrooted SFTP account): no '//' in paths, no mkdir of root."""
    fake = FakeSftpConn()
    up = SftpUploader(
        sftpcfg(tmp_path, remote_dir="/"),
        client_factory=CountingFactory(conn=fake),
        layout=layout,
    )
    up.upload(csv_file, "mme")
    name = csv_file.name
    final = final_fmt.format(name=name)
    assert [c for c in fake.calls if c[0] == "mkdir"] == mkdirs
    assert ("putfo", f"{final}.part") in fake.calls
    assert fake.files[final] == csv_file.read_bytes()
    assert not any("//" in str(part) for call in fake.calls for part in call[1:])


def test_make_uploader_passes_layout_per_target(monkeypatch):
    seen = {}

    def fake_init(self, cfg, client=None, layout="flat"):
        seen["layout"] = layout
        self.cfg = cfg
        self.client = client

    monkeypatch.setattr(uploader.S3Uploader, "__init__", fake_init)
    make_uploader(UploadCfg(target="s3", s3=s3cfg(), layout="per-target"))
    assert seen["layout"] == "per-target"


def test_sftp_gz_filename_preserved_end_to_end(tmp_path):
    fake = FakeSftpConn()
    up = SftpUploader(sftpcfg(tmp_path), client_factory=CountingFactory(conn=fake))
    gz = tmp_path / "app-1_20260101T000000Z.csv.gz"
    gz.write_bytes(b"\x1f\x8bgzbytes")
    up.upload(gz, "app-1")
    assert ("putfo", "/up/mc/app-1_20260101T000000Z.csv.gz.part") in fake.calls
    assert fake.files["/up/mc/app-1_20260101T000000Z.csv.gz"] == b"\x1f\x8bgzbytes"
