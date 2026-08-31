from __future__ import annotations

import hashlib
import io
import os
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, BinaryIO, Protocol
from uuid import uuid4

if TYPE_CHECKING:
    from .config import Settings


class ObjectStoreError(RuntimeError):
    pass


@dataclass(frozen=True)
class ObjectMetadata:
    key: str
    content_type: str
    size_bytes: int
    sha256: str
    etag: str = ""
    server_side_encryption: str = ""
    version_id: str = ""


class ObjectStore(Protocol):
    def ping(self) -> None:
        ...

    def put(self, key: str, content: bytes, content_type: str) -> ObjectMetadata:
        ...

    def get(self, key: str, max_bytes: int | None = None) -> bytes:
        ...

    def copy_to(
        self,
        key: str,
        target: BinaryIO,
        max_bytes: int | None = None,
    ) -> ObjectMetadata:
        ...

    def delete(self, key: str) -> None:
        ...

    def exists(self, key: str) -> bool:
        ...

    def verify_encryption(self) -> None:
        ...

    def verify_versioning(self) -> None:
        ...


def _read_stream(stream, max_bytes: int | None = None) -> bytes:
    target = io.BytesIO()
    _copy_stream(stream, target, max_bytes)
    return target.getvalue()


def _copy_stream(
    stream,
    target: BinaryIO,
    max_bytes: int | None = None,
) -> tuple[int, str]:
    if max_bytes is not None and max_bytes < 0:
        raise ObjectStoreError("对象读取上限无效")
    digest = hashlib.sha256()
    total = 0
    try:
        target.seek(0)
        target.truncate(0)
        while True:
            read_size = 1024 * 1024
            if max_bytes is not None:
                read_size = min(read_size, max_bytes - total + 1)
            chunk = stream.read(read_size)
            if not chunk:
                break
            total += len(chunk)
            if max_bytes is not None and total > max_bytes:
                raise ObjectStoreError("对象超过读取大小限制")
            target.write(chunk)
            digest.update(chunk)
        target.flush()
    except ObjectStoreError:
        raise
    except OSError as exc:
        raise ObjectStoreError("对象流式读取失败") from exc
    return total, digest.hexdigest()


def _metadata(key: str, content: bytes, content_type: str, etag: str = "") -> ObjectMetadata:
    return ObjectMetadata(
        key=key,
        content_type=content_type,
        size_bytes=len(content),
        sha256=hashlib.sha256(content).hexdigest(),
        etag=etag,
    )


class LocalObjectStore:
    """Atomic filesystem adapter for development and single-node deployments."""

    def __init__(self, root: str | Path):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def _resolve(self, key: str) -> Path:
        if not key or key.startswith("/") or "\x00" in key:
            raise ObjectStoreError("对象 key 无效")
        candidate = (self.root / key).resolve()
        if candidate != self.root and self.root not in candidate.parents:
            raise ObjectStoreError("对象 key 越界")
        return candidate

    def ping(self) -> None:
        if not self.root.is_dir():
            raise ObjectStoreError("本地对象存储不可用")

    def put(self, key: str, content: bytes, content_type: str) -> ObjectMetadata:
        target = self._resolve(key)
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_name(f".{target.name}.{uuid4().hex}.tmp")
        try:
            temporary.write_bytes(content)
            os.replace(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)
        metadata = _metadata(key, content, content_type)
        metadata_target = target.with_suffix(target.suffix + ".meta")
        metadata_temporary = metadata_target.with_name(
            f".{metadata_target.name}.{uuid4().hex}.tmp"
        )
        try:
            metadata_temporary.write_text(
                f"{content_type}\n{metadata.sha256}\n{metadata.size_bytes}\n",
                encoding="utf-8",
            )
            os.replace(metadata_temporary, metadata_target)
        finally:
            metadata_temporary.unlink(missing_ok=True)
        return metadata

    def get(self, key: str, max_bytes: int | None = None) -> bytes:
        target = io.BytesIO()
        self.copy_to(key, target, max_bytes)
        return target.getvalue()

    def copy_to(
        self,
        key: str,
        target: BinaryIO,
        max_bytes: int | None = None,
    ) -> ObjectMetadata:
        path = self._resolve(key)
        try:
            if max_bytes is not None and path.stat().st_size > max_bytes:
                raise ObjectStoreError("对象超过读取大小限制")
            with path.open("rb") as stream:
                size_bytes, sha256 = _copy_stream(stream, target, max_bytes)
        except (FileNotFoundError, IsADirectoryError) as exc:
            raise ObjectStoreError("对象不存在") from exc
        except OSError as exc:
            raise ObjectStoreError("对象流式读取失败") from exc
        return ObjectMetadata(
            key=key,
            content_type="application/octet-stream",
            size_bytes=size_bytes,
            sha256=sha256,
        )

    def delete(self, key: str) -> None:
        path = self._resolve(key)
        path.unlink(missing_ok=True)
        path.with_suffix(path.suffix + ".meta").unlink(missing_ok=True)

    def exists(self, key: str) -> bool:
        return self._resolve(key).is_file()

    def verify_encryption(self) -> None:
        raise ObjectStoreError("本地对象存储不支持服务端加密")

    def verify_versioning(self) -> None:
        raise ObjectStoreError("本地对象存储不支持 bucket versioning")


class S3ObjectStore:
    """S3/MinIO adapter; boto3 is imported only when this adapter is selected."""

    def __init__(
        self,
        bucket: str,
        endpoint_url: str | None = None,
        region: str = "us-east-1",
        access_key_id: str | None = None,
        secret_access_key: str | None = None,
        force_path_style: bool = True,
        connect_timeout: float = 5.0,
        read_timeout: float = 60.0,
        max_attempts: int = 3,
        healthcheck_timeout: float = 1.0,
        server_side_encryption: str | None = None,
        kms_key_id: str | None = None,
        bucket_key_enabled: bool = False,
        require_versioning: bool = False,
    ):
        try:
            import boto3
            from botocore.exceptions import BotoCoreError, ClientError
        except ImportError as exc:  # pragma: no cover - dependency-gated
            raise ObjectStoreError("S3 存储需要 boto3 依赖") from exc

        self._errors = (BotoCoreError, ClientError)
        self.bucket = bucket
        self.server_side_encryption = (server_side_encryption or "").strip()
        self.kms_key_id = (kms_key_id or "").strip()
        self.bucket_key_enabled = bucket_key_enabled
        self.require_versioning = require_versioning
        if self.server_side_encryption not in {"", "AES256", "aws:kms"}:
            raise ObjectStoreError("S3 服务端加密配置无效")
        if self.server_side_encryption == "aws:kms" and not self.kms_key_id:
            raise ObjectStoreError("S3 KMS key ID 缺失")
        if self.server_side_encryption != "aws:kms" and (
            self.kms_key_id or self.bucket_key_enabled
        ):
            raise ObjectStoreError("S3 KMS 参数与加密模式不匹配")
        client_arguments = {
            "endpoint_url": endpoint_url,
            "region_name": region,
            "aws_access_key_id": access_key_id,
            "aws_secret_access_key": secret_access_key,
        }
        addressing = {"addressing_style": "path"} if force_path_style else {}
        self.client = boto3.client(
            "s3",
            **client_arguments,
            config=boto3.session.Config(
                connect_timeout=connect_timeout,
                read_timeout=read_timeout,
                retries={"max_attempts": max_attempts, "mode": "standard"},
                s3=addressing,
            ),
        )
        self.healthcheck_client = boto3.client(
            "s3",
            **client_arguments,
            config=boto3.session.Config(
                connect_timeout=healthcheck_timeout,
                read_timeout=healthcheck_timeout,
                retries={"total_max_attempts": 1, "mode": "standard"},
                s3=addressing,
            ),
        )

    def ping(self) -> None:
        try:
            self.healthcheck_client.head_bucket(Bucket=self.bucket)
        except self._errors as exc:
            raise ObjectStoreError("对象存储不可用") from exc

    def _encryption_arguments(self) -> dict[str, object]:
        if not self.server_side_encryption:
            return {}
        arguments: dict[str, object] = {
            "ServerSideEncryption": self.server_side_encryption,
        }
        if self.server_side_encryption == "aws:kms":
            arguments["SSEKMSKeyId"] = self.kms_key_id
            arguments["BucketKeyEnabled"] = self.bucket_key_enabled
        return arguments

    def _verify_encryption_response(self, response: dict) -> str:
        expected = self.server_side_encryption
        if not expected:
            return ""
        if response.get("ServerSideEncryption") != expected:
            raise ObjectStoreError("对象存储未确认服务端加密")
        if expected == "aws:kms":
            if response.get("SSEKMSKeyId") != self.kms_key_id:
                raise ObjectStoreError("对象存储返回的 KMS key 不匹配")
            if self.bucket_key_enabled and response.get("BucketKeyEnabled") is not True:
                raise ObjectStoreError("对象存储未确认 KMS bucket key")
        return expected

    def _rollback_failed_write(self, key: str, version_id: str = "") -> None:
        if self.require_versioning and not version_id:
            raise ObjectStoreError("对象版本缺失，无法安全回滚写入")
        arguments = {"Bucket": self.bucket, "Key": key}
        if version_id:
            arguments["VersionId"] = version_id
        try:
            self.client.delete_object(**arguments)
        except self._errors as exc:
            raise ObjectStoreError("对象加密校验失败且回滚失败") from exc

    def put(self, key: str, content: bytes, content_type: str) -> ObjectMetadata:
        metadata = _metadata(key, content, content_type)
        written = False
        version_id = ""
        try:
            response = self.client.put_object(
                Bucket=self.bucket,
                Key=key,
                Body=io.BytesIO(content),
                ContentType=content_type,
                Metadata={"sha256": metadata.sha256},
                **self._encryption_arguments(),
            )
            written = True
            version_id = str(response.get("VersionId") or "")
            if self.require_versioning and not version_id:
                raise ObjectStoreError("对象存储未返回 version ID")
            encryption = self._verify_encryption_response(response)
        except ObjectStoreError:
            if written:
                self._rollback_failed_write(key, version_id)
            raise
        except self._errors as exc:
            raise ObjectStoreError("对象写入失败") from exc
        return ObjectMetadata(
            key=key,
            content_type=content_type,
            size_bytes=metadata.size_bytes,
            sha256=metadata.sha256,
            etag=str(response.get("ETag", "")).strip('"'),
            server_side_encryption=encryption,
            version_id=version_id,
        )

    def get(self, key: str, max_bytes: int | None = None) -> bytes:
        target = io.BytesIO()
        self.copy_to(key, target, max_bytes)
        return target.getvalue()

    def copy_to(
        self,
        key: str,
        target: BinaryIO,
        max_bytes: int | None = None,
    ) -> ObjectMetadata:
        body = None
        try:
            response = self.client.get_object(Bucket=self.bucket, Key=key)
            body = response.get("Body")
            if body is None:
                raise ObjectStoreError("对象响应缺少内容")
            encryption = self._verify_encryption_response(response)
            content_length = response.get("ContentLength")
            if (
                max_bytes is not None
                and content_length is not None
                and int(content_length) > max_bytes
            ):
                raise ObjectStoreError("对象超过读取大小限制")
            size_bytes, sha256 = _copy_stream(body, target, max_bytes)
            return ObjectMetadata(
                key=key,
                content_type=str(response.get("ContentType") or "application/octet-stream"),
                size_bytes=size_bytes,
                sha256=sha256,
                etag=str(response.get("ETag", "")).strip(chr(34)),
                server_side_encryption=encryption,
            )
        except ObjectStoreError:
            raise
        except self._errors as exc:
            raise ObjectStoreError("对象读取失败") from exc
        finally:
            if body is not None:
                body.close()

    def delete(self, key: str) -> None:
        try:
            self.client.delete_object(Bucket=self.bucket, Key=key)
        except self._errors as exc:
            raise ObjectStoreError("对象删除失败") from exc

    def exists(self, key: str) -> bool:
        try:
            self.client.head_object(Bucket=self.bucket, Key=key)
            return True
        except self._errors:
            return False

    def verify_encryption(self) -> None:
        if not self.server_side_encryption:
            raise ObjectStoreError("对象存储未配置服务端加密")
        key = f"system/security-probes/{uuid4().hex}.bin"
        version_id = ""
        created = False
        try:
            metadata = self.put(
                key,
                b"reportflow-encryption-probe",
                "application/octet-stream",
            )
            version_id = metadata.version_id
            created = True
            head_arguments = {"Bucket": self.bucket, "Key": key}
            if version_id:
                head_arguments["VersionId"] = version_id
            response = self.client.head_object(**head_arguments)
            self._verify_encryption_response(response)
        except ObjectStoreError:
            raise
        except self._errors as exc:
            raise ObjectStoreError("对象存储加密探测失败") from exc
        finally:
            if created:
                delete_arguments = {"Bucket": self.bucket, "Key": key}
                if version_id:
                    delete_arguments["VersionId"] = version_id
                try:
                    self.client.delete_object(**delete_arguments)
                except self._errors as exc:
                    raise ObjectStoreError("对象存储加密探测清理失败") from exc

    def verify_versioning(self) -> None:
        try:
            response = self.client.get_bucket_versioning(Bucket=self.bucket)
        except self._errors as exc:
            raise ObjectStoreError("无法读取对象存储 versioning 状态") from exc
        if response.get("Status") != "Enabled":
            raise ObjectStoreError("对象存储 bucket versioning 未启用")


def build_object_store(settings: Settings) -> ObjectStore:
    if settings.s3_endpoint_url or settings.s3_access_key_id:
        return S3ObjectStore(
            bucket=settings.s3_bucket,
            endpoint_url=settings.s3_endpoint_url,
            region=settings.s3_region,
            access_key_id=settings.s3_access_key_id,
            secret_access_key=(
                settings.s3_secret_access_key.get_secret_value()
                if settings.s3_secret_access_key is not None
                else None
            ),
            force_path_style=settings.s3_force_path_style,
            connect_timeout=settings.s3_connect_timeout_seconds,
            read_timeout=settings.s3_read_timeout_seconds,
            max_attempts=settings.s3_max_attempts,
            healthcheck_timeout=settings.s3_healthcheck_timeout_seconds,
            server_side_encryption=settings.s3_server_side_encryption,
            kms_key_id=(
                settings.s3_kms_key_id.get_secret_value()
                if settings.s3_kms_key_id is not None
                else None
            ),
            bucket_key_enabled=settings.s3_bucket_key_enabled,
            require_versioning=settings.s3_require_versioning,
        )
    return LocalObjectStore(settings.data_dir / "objects")
