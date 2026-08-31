from __future__ import annotations

import io

import pytest

from reportflow.storage import LocalObjectStore, ObjectStoreError


def test_local_object_store_is_atomic_and_hashes_content(tmp_path):
    store = LocalObjectStore(tmp_path / "objects")
    metadata = store.put("tenants/t1/original.docx", b"docx-bytes", "application/vnd.openxmlformats")

    assert metadata.size_bytes == 10
    assert len(metadata.sha256) == 64
    assert store.get(metadata.key) == b"docx-bytes"
    target = io.BytesIO()
    copied = store.copy_to(metadata.key, target, max_bytes=10)
    assert target.getvalue() == b"docx-bytes"
    assert copied.size_bytes == metadata.size_bytes
    assert copied.sha256 == metadata.sha256
    with pytest.raises(ObjectStoreError, match="读取大小限制"):
        store.get(metadata.key, max_bytes=3)
    assert store.exists(metadata.key)
    store.ping()

    store.delete(metadata.key)
    assert not store.exists(metadata.key)


def test_local_object_store_rejects_path_escape(tmp_path):
    store = LocalObjectStore(tmp_path / "objects")

    with pytest.raises(ObjectStoreError):
        store.put("../outside", b"x", "text/plain")

    with pytest.raises(ObjectStoreError):
        store.get(chr(0) + "bad")


def test_s3_store_bounds_body_reads_and_closes_response():
    from reportflow.storage import S3ObjectStore

    class Body:
        def __init__(self, content: bytes):
            self.content = content
            self.offset = 0
            self.closed = False

        def read(self, size=-1):
            if size < 0:
                size = len(self.content)
            chunk = self.content[self.offset:self.offset + size]
            self.offset += len(chunk)
            return chunk

        def close(self):
            self.closed = True

    class Client:
        def __init__(self):
            self.body = None

        def get_object(self, **kwargs):
            self.body = Body(b"0123456789")
            return {"Body": self.body, "ContentLength": 10}

    client = Client()
    store = S3ObjectStore.__new__(S3ObjectStore)
    store.bucket = "reportflow"
    store.client = client
    store._errors = (RuntimeError,)
    store.server_side_encryption = ""
    store.kms_key_id = ""
    store.bucket_key_enabled = False

    with pytest.raises(ObjectStoreError, match="读取大小限制"):
        store.get("object", max_bytes=3)
    assert client.body is not None
    assert client.body.closed is True

    target = io.BytesIO()
    copied = store.copy_to("object", target, max_bytes=10)
    assert target.getvalue() == b"0123456789"
    assert copied.size_bytes == 10
    assert copied.sha256
    assert client.body.closed is True


def test_s3_store_configures_bounded_network_retries(monkeypatch):
    import boto3

    captured = []

    def fake_client(*args, **kwargs):
        captured.append(kwargs)
        return object()

    monkeypatch.setattr(boto3, "client", fake_client)
    from reportflow.storage import S3ObjectStore

    S3ObjectStore(
        "reportflow",
        connect_timeout=7,
        read_timeout=61,
        max_attempts=4,
        healthcheck_timeout=1.25,
    )
    assert len(captured) == 2
    operation_config = captured[0]["config"]
    assert operation_config.connect_timeout == 7
    assert operation_config.read_timeout == 61
    assert operation_config.retries["max_attempts"] == 4
    assert operation_config.retries["mode"] == "standard"

    healthcheck_config = captured[1]["config"]
    assert healthcheck_config.connect_timeout == 1.25
    assert healthcheck_config.read_timeout == 1.25
    assert healthcheck_config.retries["total_max_attempts"] == 1
    assert healthcheck_config.retries["mode"] == "standard"


def test_s3_ping_uses_only_the_fast_healthcheck_client():
    from reportflow.storage import S3ObjectStore

    class HealthcheckClient:
        def __init__(self):
            self.calls = []

        def head_bucket(self, **kwargs):
            self.calls.append(kwargs)

    class OperationClient:
        def head_bucket(self, **kwargs):
            raise AssertionError("operation client must not serve readiness")

    healthcheck_client = HealthcheckClient()
    store = S3ObjectStore.__new__(S3ObjectStore)
    store.bucket = "reportflow"
    store.client = OperationClient()
    store.healthcheck_client = healthcheck_client
    store._errors = (RuntimeError,)

    store.ping()
    assert healthcheck_client.calls == [{"Bucket": "reportflow"}]



def test_s3_store_enforces_aes256_on_write_read_and_probe():
    from reportflow.storage import S3ObjectStore

    class Body:
        def __init__(self, content):
            self.content = content
            self.offset = 0
            self.closed = False

        def read(self, size=-1):
            if size < 0:
                size = len(self.content)
            chunk = self.content[self.offset:self.offset + size]
            self.offset += len(chunk)
            return chunk

        def close(self):
            self.closed = True

    class Client:
        def __init__(self):
            self.put_calls = []
            self.deleted = []
            self.body = None

        def put_object(self, **kwargs):
            self.put_calls.append(kwargs)
            return {
                "ETag": '"etag"',
                "ServerSideEncryption": "AES256",
                "VersionId": "probe-version",
            }

        def get_object(self, **kwargs):
            self.body = Body(b"encrypted-bytes")
            return {
                "Body": self.body,
                "ContentLength": 15,
                "ContentType": "application/octet-stream",
                "ServerSideEncryption": "AES256",
            }

        def head_object(self, **kwargs):
            return {"ServerSideEncryption": "AES256"}

        def delete_object(self, **kwargs):
            self.deleted.append(kwargs)

    client = Client()
    store = S3ObjectStore.__new__(S3ObjectStore)
    store.bucket = "reportflow"
    store.client = client
    store._errors = (RuntimeError,)
    store.server_side_encryption = "AES256"
    store.kms_key_id = ""
    store.bucket_key_enabled = False
    store.require_versioning = True

    metadata = store.put(
        "tenants/t1/object",
        b"encrypted-bytes",
        "application/octet-stream",
    )
    assert client.put_calls[0]["ServerSideEncryption"] == "AES256"
    assert metadata.server_side_encryption == "AES256"
    assert metadata.version_id == "probe-version"
    target = io.BytesIO()
    copied = store.copy_to("tenants/t1/object", target, max_bytes=32)
    assert target.getvalue() == b"encrypted-bytes"
    assert copied.server_side_encryption == "AES256"
    assert client.body.closed is True

    store.verify_encryption()
    assert client.deleted[-1]["Key"].startswith("system/security-probes/")
    assert client.deleted[-1]["VersionId"] == "probe-version"


def test_s3_store_rolls_back_when_server_does_not_confirm_encryption():
    from reportflow.storage import S3ObjectStore

    class Client:
        def __init__(self):
            self.deleted = []

        def put_object(self, **kwargs):
            return {"ETag": '"etag"', "VersionId": "written-version"}

        def delete_object(self, **kwargs):
            self.deleted.append(kwargs)

    client = Client()
    store = S3ObjectStore.__new__(S3ObjectStore)
    store.bucket = "reportflow"
    store.client = client
    store._errors = (RuntimeError,)
    store.server_side_encryption = "AES256"
    store.kms_key_id = ""
    store.bucket_key_enabled = False
    store.require_versioning = True

    with pytest.raises(ObjectStoreError, match="未确认服务端加密"):
        store.put("object", b"bytes", "application/octet-stream")
    assert client.deleted == [{
        "Bucket": "reportflow",
        "Key": "object",
        "VersionId": "written-version",
    }]



def test_s3_probe_does_not_delete_when_put_fails():
    from reportflow.storage import S3ObjectStore

    class Client:
        def __init__(self):
            self.deleted = []

        def put_object(self, **kwargs):
            raise RuntimeError("write failed")

        def delete_object(self, **kwargs):
            self.deleted.append(kwargs)

    client = Client()
    store = S3ObjectStore.__new__(S3ObjectStore)
    store.bucket = "reportflow"
    store.client = client
    store._errors = (RuntimeError,)
    store.server_side_encryption = "AES256"
    store.kms_key_id = ""
    store.bucket_key_enabled = False
    store.require_versioning = True

    with pytest.raises(ObjectStoreError, match="对象写入失败"):
        store.verify_encryption()
    assert client.deleted == []


def test_s3_versioned_write_without_version_id_refuses_unsafe_delete():
    from reportflow.storage import S3ObjectStore

    class Client:
        def __init__(self):
            self.deleted = []

        def put_object(self, **kwargs):
            return {
                "ETag": '"etag"',
                "ServerSideEncryption": "AES256",
            }

        def delete_object(self, **kwargs):
            self.deleted.append(kwargs)

    client = Client()
    store = S3ObjectStore.__new__(S3ObjectStore)
    store.bucket = "reportflow"
    store.client = client
    store._errors = (RuntimeError,)
    store.server_side_encryption = "AES256"
    store.kms_key_id = ""
    store.bucket_key_enabled = False
    store.require_versioning = True

    with pytest.raises(ObjectStoreError, match="无法安全回滚"):
        store.put("object", b"bytes", "application/octet-stream")
    assert client.deleted == []

def test_s3_store_requires_exact_kms_response():
    from reportflow.storage import S3ObjectStore

    store = S3ObjectStore.__new__(S3ObjectStore)
    store.server_side_encryption = "aws:kms"
    store.kms_key_id = "arn:aws:kms:region:account:key/expected"
    store.bucket_key_enabled = True
    assert store._encryption_arguments() == {
        "ServerSideEncryption": "aws:kms",
        "SSEKMSKeyId": "arn:aws:kms:region:account:key/expected",
        "BucketKeyEnabled": True,
    }
    assert store._verify_encryption_response({
        "ServerSideEncryption": "aws:kms",
        "SSEKMSKeyId": "arn:aws:kms:region:account:key/expected",
        "BucketKeyEnabled": True,
    }) == "aws:kms"
    with pytest.raises(ObjectStoreError, match="KMS key 不匹配"):
        store._verify_encryption_response({
            "ServerSideEncryption": "aws:kms",
            "SSEKMSKeyId": "wrong-key",
            "BucketKeyEnabled": True,
        })



def test_s3_store_rejects_unencrypted_read_and_closes_body():
    from reportflow.storage import S3ObjectStore

    class Body:
        def __init__(self):
            self.closed = False

        def read(self, size=-1):
            return b"plaintext"

        def close(self):
            self.closed = True

    class Client:
        def __init__(self):
            self.body = Body()

        def get_object(self, **kwargs):
            return {"Body": self.body, "ContentLength": 9}

    client = Client()
    store = S3ObjectStore.__new__(S3ObjectStore)
    store.bucket = "reportflow"
    store.client = client
    store._errors = (RuntimeError,)
    store.server_side_encryption = "AES256"
    store.kms_key_id = ""
    store.bucket_key_enabled = False

    with pytest.raises(ObjectStoreError, match="未确认服务端加密"):
        store.get("legacy-unencrypted-object", max_bytes=32)
    assert client.body.closed is True


def test_build_object_store_wires_kms_settings_without_exposing_secret(monkeypatch):
    import reportflow.storage as storage
    from reportflow.config import Settings

    captured = {}

    class FakeS3Store:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    monkeypatch.setattr(storage, "S3ObjectStore", FakeS3Store)
    settings = Settings(
        REPORTFLOW_S3_ENDPOINT_URL="https://s3.example",
        REPORTFLOW_S3_SERVER_SIDE_ENCRYPTION="aws:kms",
        REPORTFLOW_S3_KMS_KEY_ID="canonical-key-id",
        REPORTFLOW_S3_BUCKET_KEY_ENABLED=True,
        REPORTFLOW_S3_REQUIRE_VERSIONING=True,
        _env_file=None,
    )
    storage.build_object_store(settings)
    assert captured["server_side_encryption"] == "aws:kms"
    assert captured["kms_key_id"] == "canonical-key-id"
    assert captured["bucket_key_enabled"] is True
    assert captured["require_versioning"] is True
    assert "canonical-key-id" not in repr(settings)



def test_s3_store_requires_enabled_bucket_versioning():
    from reportflow.storage import S3ObjectStore

    class Client:
        def __init__(self, status):
            self.status = status

        def get_bucket_versioning(self, **kwargs):
            return {"Status": self.status} if self.status else {}

    store = S3ObjectStore.__new__(S3ObjectStore)
    store.bucket = "reportflow"
    store._errors = (RuntimeError,)
    store.client = Client("Enabled")
    store.verify_versioning()
    store.client = Client("Suspended")
    with pytest.raises(ObjectStoreError, match="versioning 未启用"):
        store.verify_versioning()
