from __future__ import annotations

import io
import multiprocessing as mp
import time
import zipfile
from collections.abc import Mapping

from .errors import TemplateValidationError
from .models import ParsedDocument
from .parser import parse_docx
from .process_limits import apply_process_resource_limits as _apply_resource_limits


def _validate_and_parse(
    content: bytes,
    filename: str,
    *,
    max_upload_bytes: int,
    max_docx_members: int,
    max_docx_uncompressed_bytes: int,
    max_docx_compression_ratio: float,
) -> ParsedDocument:
    if not filename.lower().endswith(".docx"):
        raise TemplateValidationError("仅支持 .docx 模板")
    if len(content) > max_upload_bytes:
        raise TemplateValidationError(f"模板大小不能超过 {max_upload_bytes} 字节")
    if not content.startswith(b"PK"):
        raise TemplateValidationError("上传文件不是有效的 DOCX 压缩包")
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            infos = archive.infolist()
            if len(infos) > max_docx_members:
                raise TemplateValidationError("DOCX 文件条目过多")
            names = {info.filename for info in infos}
            if len(names) != len(infos):
                raise TemplateValidationError("DOCX 文件包含重复条目")
            if not {"[Content_Types].xml", "word/document.xml"}.issubset(names):
                raise TemplateValidationError("DOCX 文件结构不完整")
            total_uncompressed = 0
            for info in infos:
                parts = info.filename.replace("\\", "/").split("/")
                if info.filename.startswith("/") or ".." in parts or chr(0) in info.filename:
                    raise TemplateValidationError("DOCX 文件路径无效")
                compressed_size = info.compress_size
                if info.file_size > 0 and (
                    compressed_size <= 0
                    or info.file_size / compressed_size > max_docx_compression_ratio
                ):
                    raise TemplateValidationError("DOCX 压缩比过高")
                total_uncompressed += max(info.file_size, 0)
            if total_uncompressed > max_docx_uncompressed_bytes:
                raise TemplateValidationError("DOCX 解压后体积过大")
        return parse_docx(content, filename)
    except TemplateValidationError:
        raise
    except (OSError, zipfile.BadZipFile, RuntimeError) as exc:
        raise TemplateValidationError("DOCX 压缩包无效") from exc
    except Exception as exc:  # noqa: BLE001
        raise TemplateValidationError("DOCX 模板解析失败") from exc


def _parse_child(connection, args: Mapping[str, object]) -> None:
    try:
        _apply_resource_limits(float(args["timeout_seconds"]), int(args["memory_limit_bytes"]))
        parsed = _validate_and_parse(
            args["content"],  # type: ignore[arg-type]
            args["filename"],  # type: ignore[arg-type]
            max_upload_bytes=int(args["max_upload_bytes"]),
            max_docx_members=int(args["max_docx_members"]),
            max_docx_uncompressed_bytes=int(args["max_docx_uncompressed_bytes"]),
            max_docx_compression_ratio=float(args["max_docx_compression_ratio"]),
        )
        connection.send(("ok", parsed.model_dump(mode="json")))
    except TemplateValidationError as exc:
        connection.send(("validation", str(exc)))
    except BaseException:  # noqa: BLE001
        connection.send(("error", "DOCX 模板解析失败"))
    finally:
        connection.close()


def parse_docx_isolated(
    content: bytes,
    filename: str,
    *,
    max_upload_bytes: int,
    max_docx_members: int,
    max_docx_uncompressed_bytes: int,
    max_docx_compression_ratio: float,
    memory_limit_bytes: int,
    timeout_seconds: float,
) -> ParsedDocument:
    """Parse untrusted DOCX in a child process with a hard parent deadline."""
    if timeout_seconds <= 0:
        raise ValueError("DOCX parse timeout must be positive")
    if memory_limit_bytes <= 0:
        raise ValueError("DOCX parse memory limit must be positive")
    context = mp.get_context("spawn")
    parent_connection, child_connection = context.Pipe(duplex=False)
    process = context.Process(
        target=_parse_child,
        args=(
            child_connection,
            {
                "content": content,
                "filename": filename,
                "max_upload_bytes": max_upload_bytes,
                "max_docx_members": max_docx_members,
                "max_docx_uncompressed_bytes": max_docx_uncompressed_bytes,
                "max_docx_compression_ratio": max_docx_compression_ratio,
                "memory_limit_bytes": memory_limit_bytes,
                "timeout_seconds": timeout_seconds,
            },
        ),
        daemon=True,
    )
    started = time.monotonic()
    try:
        process.start()
    except Exception:
        child_connection.close()
        parent_connection.close()
        raise
    child_connection.close()
    try:
        remaining = max(0.0, timeout_seconds - (time.monotonic() - started))
        if not parent_connection.poll(remaining):
            if process.is_alive():
                process.terminate()
            process.join(timeout=2.0)
            if process.is_alive() and hasattr(process, "kill"):
                process.kill()
                process.join(timeout=2.0)
            raise TemplateValidationError("DOCX 模板解析超时")
        try:
            result, payload = parent_connection.recv()
        except (EOFError, OSError) as exc:
            raise TemplateValidationError("DOCX 模板解析失败") from exc
    finally:
        parent_connection.close()
        process.join(timeout=1.0)
    if result == "validation":
        raise TemplateValidationError(str(payload))
    if result == "ok":
        return ParsedDocument.model_validate(payload)
    raise TemplateValidationError("DOCX 模板解析失败")
