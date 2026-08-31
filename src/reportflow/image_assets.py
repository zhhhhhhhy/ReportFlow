from __future__ import annotations

import asyncio
import hashlib
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

from docx.image.image import Image
from pydantic import ValidationError

from .errors import TemplateValidationError
from .models import FieldAnnotation, ImageAssetRef
from .repositories import AuditContext
from .storage import ObjectStoreError

SUPPORTED_IMAGE_CONTENT_TYPES = frozenset(
    {"image/png", "image/jpeg", "image/gif", "image/bmp", "image/tiff"}
)
MAX_IMAGE_PIXELS = 40_000_000


@dataclass(frozen=True)
class ImageReplacement:
    content: bytes
    content_type: str
    sha256: str


def inspect_image(content: bytes, max_bytes: int) -> str:
    """Parse the image header and return a canonical supported content type."""
    if not content:
        raise TemplateValidationError("图片不能为空")
    if len(content) > max_bytes:
        raise TemplateValidationError(f"图片大小不能超过 {max_bytes} 字节")
    try:
        image = Image.from_blob(content)
    except Exception as exc:  # noqa: BLE001
        raise TemplateValidationError("图片格式无效或暂不支持") from exc
    content_type = (image.content_type or "").lower()
    if content_type not in SUPPORTED_IMAGE_CONTENT_TYPES:
        raise TemplateValidationError("图片格式暂不支持，仅支持 PNG/JPEG/GIF/BMP/TIFF")
    width = int(getattr(image, "px_width", 0) or 0)
    height = int(getattr(image, "px_height", 0) or 0)
    if width <= 0 or height <= 0 or width * height > MAX_IMAGE_PIXELS:
        raise TemplateValidationError("图片尺寸超过安全限制")
    return content_type


async def store_image_asset(
    runtime,
    tenant_id: str,
    content: bytes,
    *,
    content_type_hint: str = "",
    request_id: str | None = None,
    actor_id: str | None = None,
):
    """Validate and durably store an image, rolling back the object on DB failure."""
    content_type = inspect_image(content, runtime.settings.max_image_asset_bytes)
    hinted = (content_type_hint or "").split(";", 1)[0].strip().lower()
    if hinted and hinted not in {"application/octet-stream", content_type}:
        raise TemplateValidationError("上传声明的图片类型与实际内容不一致")
    asset_id = uuid4().hex
    object_key = f"tenants/{tenant_id}/image-assets/{asset_id}.bin"
    metadata = None
    try:
        metadata = await asyncio.to_thread(
            runtime.object_store.put,
            object_key,
            content,
            content_type,
        )
        expires_at = None
        retention_hours = runtime.settings.image_asset_retention_hours
        if retention_hours is not None:
            expires_at = datetime.now(timezone.utc) + timedelta(hours=retention_hours)
        return await runtime.image_assets.create(
            tenant_id=tenant_id,
            object_key=object_key,
            content_type=content_type,
            sha256=metadata.sha256,
            size_bytes=metadata.size_bytes,
            expires_at=expires_at,
            audit=(
                AuditContext(
                    request_id=request_id,
                    actor_id=actor_id,
                    action="image_asset.uploaded",
                    resource_type="image_asset",
                    outcome="success",
                    metadata={
                        "content_type": content_type,
                        "size_bytes": metadata.size_bytes,
                    },
                )
                if request_id is not None
                else None
            ),
        )
    except Exception:
        if metadata is not None:
            try:
                await asyncio.to_thread(runtime.object_store.delete, object_key)
            except Exception:  # noqa: BLE001
                pass
        raise


async def resolve_image_replacements(
    runtime,
    tenant_id: str,
    blocks: list[Any],
    annotations: list[FieldAnnotation],
    form_data: dict[str, Any],
) -> dict[str, ImageReplacement]:
    """Resolve tenant-scoped image references and verify bytes before rendering."""
    replacements: dict[str, ImageReplacement] = {}
    total_bytes = 0
    blocks_by_id = {block.block_id: block for block in blocks}
    for annotation in annotations:
        block = blocks_by_id.get(annotation.block_id)
        if block is None or annotation.field_type.value != "image":
            continue
        if annotation.field_key not in form_data or form_data[annotation.field_key] is None:
            continue
        try:
            reference = ImageAssetRef.model_validate(form_data[annotation.field_key])
        except ValidationError as exc:
            raise TemplateValidationError(
                f"图片字段 {annotation.field_key} 的资产引用无效"
            ) from exc
        asset = await runtime.image_assets.get_active(tenant_id, reference.asset_id)
        if asset.size_bytes > runtime.settings.max_image_asset_bytes:
            raise TemplateValidationError("图片资产超过当前安全限制")
        previous = replacements.get(annotation.field_key)
        if (
            previous is None
            and total_bytes + asset.size_bytes
            > runtime.settings.max_generation_image_bytes_per_job
        ):
            raise TemplateValidationError("单任务图片资产总大小超过安全限制")
        try:
            content = await asyncio.to_thread(
                runtime.object_store.get,
                asset.object_key,
                runtime.settings.max_image_asset_bytes,
            )
        except ObjectStoreError as exc:
            raise TemplateValidationError("图片资产不可读取") from exc
        if len(content) != asset.size_bytes or hashlib.sha256(content).hexdigest() != asset.sha256:
            raise TemplateValidationError("图片资产校验失败")
        detected_type = inspect_image(content, runtime.settings.max_image_asset_bytes)
        if detected_type != asset.content_type:
            raise TemplateValidationError("图片资产类型校验失败")
        replacement = ImageReplacement(
            content=content,
            content_type=detected_type,
            sha256=asset.sha256,
        )
        if previous is not None and previous.sha256 != replacement.sha256:
            raise TemplateValidationError(f"图片字段 {annotation.field_key} 引用了多个资产")
        replacements[annotation.field_key] = replacement
        if previous is None:
            total_bytes += len(content)
    return replacements
