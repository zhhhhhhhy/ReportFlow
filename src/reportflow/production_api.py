from __future__ import annotations

import asyncio
import hashlib
import logging
import string
import tempfile
import time
from dataclasses import replace
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import quote
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.exceptions import RequestValidationError
from fastapi.staticfiles import StaticFiles
from starlette.background import BackgroundTask
from starlette.datastructures import UploadFile as StarletteUploadFile
from starlette.exceptions import HTTPException as StarletteHTTPException
from pydantic import BaseModel, ConfigDict, Field

from .agent import AgentPolicy, DocumentAgent, OpenAICompatibleDocumentPlanner
from sqlalchemy.exc import SQLAlchemyError
from .auth import AuthError, AuthUnavailable, Principal, TokenAuthenticator, require_role
from .config import Settings, get_settings
from .errors import (
    PUBLIC_FORM_VALIDATION_MESSAGE,
    FormValidationError,
    TemplateValidationError,
    public_form_validation_issues,
)
from .image_assets import store_image_asset
from .models import AnnotationPayload
from .production_service import ProductionTemplateService
from .repositories import (
    AuditContext,
    CapacityExceeded,
    IdempotencyConflict,
    IdempotencyMigrationWindowExpired,
    IdentityNotProvisioned,
    ImageAssetNotFound,
    RecordNotFound,
    RepositoryError,
)
from .queue import QueueError
from .runtime import ProductionRuntime
from .storage import ObjectStoreError
from .validation import image_asset_ids, validate_form_data
from .llm_refiner import OpenAICompatibleRefiner
from .jobs import public_job_error
from .idempotency import validate_idempotency_key
from .db import ping_database, verify_schema_revision
from .readiness import (
    ReadinessDependencyError,
    ReadinessProbeTimeout,
    SingleFlightReadinessProbe,
)
from .metrics import (
    API_DEPENDENCY_READY,
    API_READINESS_CHECKS,
    API_READINESS_DURATION,
    ARTIFACT_DOWNLOAD_ACTIVE,
    ARTIFACT_DOWNLOADS,
    AUDIT_FAILURES,
    AUTHENTICATION_FAILURES,
    AUTHORIZATION_DENIALS,
    GENERATION_CAPACITY_REJECTIONS,
    GENERATION_JOBS,
    IDEMPOTENCY_DUAL_WRITE_DEADLINE,
    IDEMPOTENCY_DUAL_WRITE_REJECTIONS,
    HTTP_BOUNDARY_REJECTIONS,
    HTTP_LATENCY,
    HTTP_REQUESTS,
    PROCESS_INFO,
    RATE_LIMIT_REJECTIONS,
    SECURITY_EVENT_FAILURES,
    render_metrics,
    start_metrics_http_server,
)

logger = logging.getLogger(__name__)


class _RequestBodyTooLarge(Exception):
    """Internal control-flow signal for a bounded request spool."""


class _RequestBodyTimeout(Exception):
    """Internal control-flow signal for a request body that missed its deadline."""


class ProductionGenerationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    template_version_id: str = Field(min_length=1, max_length=128)
    form_data: dict[str, Any] = Field(default_factory=dict)
    convert_pdf: bool = False


def _refiner(settings: Settings) -> OpenAICompatibleRefiner | None:
    if settings.deepseek_api_key is None:
        return None
    api_key = settings.deepseek_api_key.get_secret_value().strip()
    if not api_key:
        return None
    return OpenAICompatibleRefiner(
        endpoint=settings.deepseek_base_url,
        model=settings.deepseek_model,
        api_key=api_key,
        timeout=settings.deepseek_timeout_seconds,
        send_document_text=settings.deepseek_send_document_text,
        max_prompt_bytes=settings.deepseek_max_prompt_bytes,
        max_response_bytes=settings.deepseek_max_response_bytes,
        max_concurrent_requests=settings.deepseek_max_concurrent_requests,
        acquire_timeout_seconds=settings.deepseek_acquire_timeout_seconds,
        circuit_failure_threshold=settings.deepseek_circuit_failure_threshold,
        circuit_open_seconds=settings.deepseek_circuit_open_seconds,
        trust_env_proxy=settings.deepseek_trust_env_proxy,
    )


def _document_agent(
    settings: Settings,
    refiner: OpenAICompatibleRefiner | None,
) -> DocumentAgent:
    policy = AgentPolicy(
        max_steps=settings.document_agent_max_steps,
        max_run_seconds=settings.document_agent_max_run_seconds,
        max_tool_calls=settings.document_agent_max_tool_calls,
        max_search_results=settings.document_agent_max_search_results,
    )
    planner = None
    if settings.document_agent_enabled and settings.deepseek_api_key is not None:
        api_key = settings.deepseek_api_key.get_secret_value().strip()
        if api_key:
            planner = OpenAICompatibleDocumentPlanner(
                endpoint=settings.deepseek_base_url,
                model=settings.deepseek_model,
                api_key=api_key,
                timeout=settings.deepseek_timeout_seconds,
                include_document_text=settings.deepseek_send_document_text,
                max_prompt_bytes=settings.deepseek_max_prompt_bytes,
                max_response_bytes=settings.deepseek_max_response_bytes,
                max_concurrent_requests=settings.deepseek_max_concurrent_requests,
                acquire_timeout_seconds=settings.deepseek_acquire_timeout_seconds,
                trust_env_proxy=settings.deepseek_trust_env_proxy,
            )
    return DocumentAgent(
        policy=policy,
        planner=planner,
        refiner=refiner if planner is None else None,
    )


def _job_payload(job) -> dict:
    error_code, error_message = public_job_error(job.status, job.error_code)
    return {
        "job_id": job.id,
        "status": job.status,
        "template_version_id": job.template_version_id,
        "attempts": job.attempts,
        "artifact_id": job.artifact_id,
        "error_code": error_code,
        "error_message": error_message,
        "canceled_at": job.canceled_at.isoformat() if job.canceled_at else None,
        "created_at": job.created_at.isoformat() if job.created_at else None,
        "updated_at": job.updated_at.isoformat() if job.updated_at else None,
    }


def _prepare_download_temp_dir(path: Path) -> None:
    if path in {Path("/"), Path("/tmp"), Path("/var/tmp")}:
        raise RuntimeError("下载临时目录不能使用共享根目录")
    if path.is_symlink():
        raise RuntimeError("下载临时目录不能是符号链接")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.is_symlink() or not path.is_dir():
        raise RuntimeError("下载临时目录无效")
    for child in path.iterdir():
        if not child.name.startswith("reportflow-artifact-"):
            continue
        if child.is_dir() and not child.is_symlink():
            raise RuntimeError("下载临时目录包含异常子目录")
        child.unlink()


def _safe_artifact_filename(value: str) -> str:
    if (
        not value
        or value in {".", ".."}
        or len(value) > 255
        or Path(value).name != value
        or any(ord(char) < 32 or ord(char) == 127 for char in value)
        or any(char in value for char in (chr(34), chr(92)))
    ):
        raise ValueError("artifact filename is unsafe")
    return value


def _artifact_content_disposition(value: str) -> str:
    filename = _safe_artifact_filename(value)
    ascii_safe = all(
        char.isascii() and (char.isalnum() or char in " ._-")
        for char in filename
    )
    if ascii_safe:
        fallback = filename
    else:
        suffix = Path(filename).suffix
        safe_suffix = (
            suffix
            if len(suffix) <= 16
            and all(
                char.isascii() and (char.isalnum() or char == ".")
                for char in suffix
            )
            else ""
        )
        fallback = f"artifact{safe_suffix}"
    return (
        "attachment; filename="
        + chr(34)
        + fallback
        + chr(34)
        + "; filename*=UTF-8''"
        + quote(filename, safe="")
    )


def create_production_app(settings: Settings | None = None) -> FastAPI:
    configured_settings = settings or get_settings()
    environment = configured_settings.environment.strip().lower()
    separate_api_metrics = (
        configured_settings.api_metrics_enabled
        and environment in {"staging", "production"}
    )
    PROCESS_INFO.labels("api").set(1)
    readiness_components = ("database", "redis", "object_store")
    for component in readiness_components:
        API_DEPENDENCY_READY.labels(component).set(0)
    dual_write_deadline = configured_settings.idempotency_dual_write_expires_at
    IDEMPOTENCY_DUAL_WRITE_DEADLINE.set(
        dual_write_deadline.timestamp()
        if configured_settings.idempotency_key_storage_mode.strip().lower()
        == "dual"
        and dual_write_deadline is not None
        else 0
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        runtime = ProductionRuntime.create(configured_settings)
        metrics_server = None
        readiness_probe = None
        try:
            await asyncio.to_thread(
                _prepare_download_temp_dir,
                configured_settings.artifact_download_temp_dir,
            )
            if separate_api_metrics:
                metrics_server = start_metrics_http_server(
                    configured_settings.api_metrics_port,
                    configured_settings.api_metrics_host,
                )

            async def database_ready() -> None:
                await ping_database(runtime.engine)
                if environment == "production":
                    await verify_schema_revision(runtime.engine)

            async def redis_ready() -> None:
                await runtime.queue.redis.ping()

            async def object_store_ready() -> None:
                await asyncio.to_thread(runtime.object_store.ping)

            readiness_probe = SingleFlightReadinessProbe(
                {
                    "database": database_ready,
                    "redis": redis_ready,
                    "object_store": object_store_ready,
                },
                configured_settings.readiness_timeout_seconds,
            )
            app.state.runtime = runtime
            app.state.readiness_probe = readiness_probe
            app.state.authenticator = TokenAuthenticator(configured_settings)
            app.state.refiner = _refiner(configured_settings)
            app.state.document_agent = _document_agent(
                configured_settings,
                app.state.refiner,
            )
            yield
        finally:
            if readiness_probe is not None:
                await readiness_probe.close()
            for component in readiness_components:
                API_DEPENDENCY_READY.labels(component).set(0)
            if metrics_server is not None:
                try:
                    metrics_server.close()
                except Exception:  # noqa: BLE001
                    logger.exception("API metrics server shutdown failed")
            await runtime.close()

    upload_semaphore = asyncio.Semaphore(
        configured_settings.max_concurrent_template_uploads
    )
    allowed_hosts = frozenset(configured_settings.allowed_hostnames())
    production_environment = (
        configured_settings.environment.strip().lower() == "production"
    )
    download_semaphore = asyncio.Semaphore(
        configured_settings.max_concurrent_artifact_downloads
    )
    app = FastAPI(
        title="ReportFlow Production API",
        version="1.0.0",
        lifespan=lifespan,
        docs_url="/docs" if configured_settings.docs_enabled else None,
        redoc_url="/redoc" if configured_settings.docs_enabled else None,
        openapi_url="/openapi.json" if configured_settings.docs_enabled else None,
    )
    app.state.artifact_download_semaphore = download_semaphore
    app.state.upload_semaphore = upload_semaphore
    ui_root = Path(__file__).with_name("web")
    if ui_root.is_dir():
        app.mount("/ui", StaticFiles(directory=ui_root), name="reportflow-ui")

        @app.get("/", include_in_schema=False)
        async def ui_index():
            return FileResponse(ui_root / "index.html")

    def request_id_for(request: Request) -> str:
        return getattr(request.state, "request_id", uuid4().hex)

    def normalized_request_host(request: Request) -> str:
        raw_host = request.headers.get("host", "").strip().lower()
        if not raw_host or len(raw_host) > 255 or raw_host.startswith("["):
            return ""
        if raw_host.count(":") > 1:
            return ""
        if ":" in raw_host:
            host, port = raw_host.rsplit(":", 1)
            if not port.isdigit() or not 1 <= int(port) <= 65535:
                return ""
        else:
            host = raw_host
        return host.rstrip(".")

    def request_body_policy(request: Request, content_type: str) -> tuple[int | None, bool]:
        if content_type == "application/json":
            return configured_settings.max_json_body_bytes, False
        if request.method == "POST" and content_type == "multipart/form-data":
            if request.url.path == "/api/v1/templates":
                return (
                    configured_settings.max_upload_bytes
                    + configured_settings.max_multipart_overhead_bytes,
                    True,
                )
            if request.url.path == "/api/v1/image-assets":
                return (
                    configured_settings.max_image_asset_bytes
                    + configured_settings.max_multipart_overhead_bytes,
                    True,
                )
        return None, False

    @app.exception_handler(StarletteHTTPException)
    async def handled_http_exception(
        request: Request,
        exc: StarletteHTTPException,
    ):
        status_code = exc.status_code
        codes = {
            400: "BAD_REQUEST",
            401: "AUTHENTICATION_REQUIRED",
            403: "FORBIDDEN",
            404: "NOT_FOUND",
            409: "CONFLICT",
            413: "REQUEST_BODY_TOO_LARGE",
            422: "VALIDATION_FAILED",
            429: "RATE_LIMITED",
            503: "DEPENDENCY_UNAVAILABLE",
        }
        messages = {
            400: "请求无效",
            401: "需要认证",
            403: "无权执行此操作",
            404: "资源不存在",
            409: "请求冲突",
            413: "请求体过大",
            422: "请求参数校验失败",
            429: "请求过于频繁",
            503: "服务暂不可用",
        }
        if status_code >= 500 and status_code not in codes:
            code = "INTERNAL_ERROR"
            message = "服务内部错误"
        else:
            code = codes.get(status_code, "HTTP_ERROR")
            message = messages.get(status_code, "请求失败")
        headers = dict(exc.headers or {})
        headers["X-Request-ID"] = request_id_for(request)
        return JSONResponse(
            status_code=status_code,
            content={"code": code, "message": message},
            headers=headers,
        )

    @app.exception_handler(RequestValidationError)
    async def handled_request_validation_error(request: Request, exc: RequestValidationError):
        issues = [
            {
                "location": ".".join(str(item) for item in error.get("loc", ())),
                "code": error.get("type", "validation_error"),
                "message": error.get("msg", "请求参数无效"),
            }
            for error in exc.errors()
        ]
        return JSONResponse(
            status_code=422,
            content={
                "code": "REQUEST_VALIDATION_FAILED",
                "message": "请求参数校验失败",
                "issues": issues,
            },
            headers={"X-Request-ID": request_id_for(request)},
        )

    @app.exception_handler(SQLAlchemyError)
    async def database_exception(request: Request, exc: SQLAlchemyError):
        request_id = request_id_for(request)
        logger.exception("production API database operation failed", extra={"request_id": request_id})
        return JSONResponse(
            status_code=503,
            content={"code": "DATABASE_UNAVAILABLE", "message": "数据库暂时不可用"},
            headers={"X-Request-ID": request_id, "Retry-After": "5"},
        )

    @app.exception_handler(Exception)
    async def unhandled_exception(request: Request, exc: Exception):
        request_id = request_id_for(request)
        logger.exception("unhandled production API exception", extra={"request_id": request_id})
        return JSONResponse(
            status_code=500,
            content={"code": "INTERNAL_ERROR", "message": "服务内部错误"},
            headers={"X-Request-ID": request_id},
        )

    async def rate_limit_response(request: Request, request_id: str) -> JSONResponse | None:
        if not configured_settings.rate_limit_enabled:
            return None
        if request.url.path in {"/health/live", "/health/ready", "/metrics"}:
            return None
        runtime = getattr(request.app.state, "runtime", None)
        if runtime is None:
            return None
        client_host = request.client.host if request.client else "unknown"
        authorization = request.headers.get("Authorization")
        credential_material: str | None = None
        if (
            authorization
            and len(authorization.encode("utf-8", "ignore"))
            <= configured_settings.max_auth_header_bytes
        ):
            credential_material = f"authorization:{authorization}"
        elif configured_settings.dev_auth_enabled:
            demo_tenant = request.headers.get("X-ReportFlow-Demo-Tenant")
            if demo_tenant:
                credential_material = f"demo:{demo_tenant}"
        bucket = int(time.time() // configured_settings.rate_limit_window_seconds)
        source_digest = hashlib.sha256(
            client_host.encode("utf-8", "replace")
        ).hexdigest()[:32]
        source_limit = (
            configured_settings.rate_limit_source_requests
            if credential_material is not None
            else configured_settings.rate_limit_requests
        )
        checks = [
            (
                "source",
                f"reportflow:ratelimit:{bucket}:source:{source_digest}",
                source_limit,
            )
        ]
        if credential_material is not None:
            credential_digest = hashlib.sha256(
                credential_material.encode("utf-8", "replace")
            ).hexdigest()[:32]
            checks.append(
                (
                    "credential",
                    f"reportflow:ratelimit:{bucket}:credential:{credential_digest}",
                    configured_settings.rate_limit_requests,
                )
            )
        try:
            async with runtime.queue.redis.pipeline(transaction=True) as pipe:
                for _reason, key, _limit in checks:
                    pipe.incr(key)
                    pipe.expire(
                        key,
                        configured_settings.rate_limit_window_seconds + 1,
                    )
                results = await pipe.execute()
            counts = [
                int(results[index * 2])
                for index in range(len(checks))
            ]
        except Exception as exc:  # noqa: BLE001
            if configured_settings.environment.strip().lower() == "production":
                logger.exception("rate limiter unavailable", extra={"request_id": request_id})
                return JSONResponse(
                    status_code=503,
                    content={"code": "RATE_LIMIT_UNAVAILABLE", "message": "限流服务不可用"},
                    headers={"X-Request-ID": request_id},
                )
            logger.warning("rate limiter unavailable in non-production", exc_info=exc)
            return None
        rejection_reason = next(
            (
                reason
                for (reason, _key, limit), count in zip(
                    checks,
                    counts,
                    strict=True,
                )
                if count > limit
            ),
            None,
        )
        if rejection_reason is not None:
            RATE_LIMIT_REJECTIONS.labels(
                request.method,
                rejection_reason,
            ).inc()
            retry_after = configured_settings.rate_limit_window_seconds - int(time.time() % configured_settings.rate_limit_window_seconds)
            return JSONResponse(
                status_code=429,
                content={"code": "RATE_LIMITED", "message": "请求过于频繁"},
                headers={"Retry-After": str(max(retry_after, 1)), "X-Request-ID": request_id},
            )
        return None

    def oversized_json_response(request_id: str) -> JSONResponse:
        return JSONResponse(
            status_code=413,
            content={"code": "REQUEST_BODY_TOO_LARGE", "message": "请求体过大"},
            headers={"X-Request-ID": request_id},
        )

    def apply_security_headers(request: Request, response: Response) -> Response:
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault(
            "Permissions-Policy",
            "camera=(), microphone=(), geolocation=()",
        )
        if production_environment:
            response.headers.setdefault(
                "Strict-Transport-Security",
                "max-age=31536000",
            )
        if request.url.path.startswith("/api/v1/") or request.url.path == "/" or request.url.path.startswith("/ui/"):
            response.headers.setdefault("Cache-Control", "no-store")
        if request.url.path == "/" or request.url.path.startswith("/ui/"):
            response.headers.setdefault(
                "Content-Security-Policy",
                "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self' data: blob:; object-src 'none'; base-uri 'none'; frame-ancestors 'none'",
            )
        return response

    async def receive_before_deadline(
        receive,
        deadline: float,
    ) -> dict[str, Any]:
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            raise _RequestBodyTimeout
        try:
            return await asyncio.wait_for(receive(), timeout=remaining)
        except TimeoutError as exc:
            raise _RequestBodyTimeout from exc

    async def buffer_json_body(
        request: Request,
        limit: int,
        timeout_seconds: float,
    ) -> bool:
        """Read at most limit+1 bytes and replay the bounded JSON body."""
        original_receive = request._receive
        deadline = asyncio.get_running_loop().time() + timeout_seconds
        chunks: list[bytes] = []
        total = 0
        while True:
            message = await receive_before_deadline(original_receive, deadline)
            if message.get("type") == "http.disconnect":
                raise _RequestBodyTimeout
            if message.get("type") != "http.request":
                continue
            chunk = message.get("body", b"")
            total += len(chunk)
            if total > limit:
                return False
            chunks.append(chunk)
            if not message.get("more_body", False):
                break

        body = b"".join(chunks)
        replayed = False

        async def replay_receive():
            nonlocal replayed
            if replayed:
                return {"type": "http.disconnect"}
            replayed = True
            return {"type": "http.request", "body": body, "more_body": False}

        request._body = body
        request._receive = replay_receive
        return True

    async def spool_multipart_body(
        request: Request,
        limit: int,
        timeout_seconds: float,
    ):
        """Bound chunked uploads before Starlette allocates multipart temp files."""
        original_receive = request._receive
        deadline = asyncio.get_running_loop().time() + timeout_seconds
        spool = tempfile.SpooledTemporaryFile(
            max_size=configured_settings.upload_spool_memory_threshold_bytes,
            mode="w+b",
        )
        total = 0
        try:
            while True:
                message = await receive_before_deadline(original_receive, deadline)
                if message.get("type") == "http.disconnect":
                    raise _RequestBodyTimeout
                if message.get("type") != "http.request":
                    continue
                chunk = message.get("body", b"")
                total += len(chunk)
                if total > limit:
                    raise _RequestBodyTooLarge
                if chunk:
                    spool.write(chunk)
                if not message.get("more_body", False):
                    break
            spool.seek(0)

            async def replay_receive():
                chunk = await asyncio.to_thread(spool.read, 1024 * 1024)
                return {
                    "type": "http.request",
                    "body": chunk,
                    "more_body": bool(chunk),
                }

            request._receive = replay_receive
            return spool
        except BaseException:
            spool.close()
            raise

    @app.middleware("http")
    async def request_id_middleware(request: Request, call_next):
        started = time.perf_counter()
        supplied_request_id = request.headers.get("X-Request-ID", "")
        request_id_alphabet = string.ascii_letters + string.digits + "-_.:"
        if supplied_request_id and len(supplied_request_id) <= 128 and all(
            character in request_id_alphabet for character in supplied_request_id
        ):
            request_id = supplied_request_id
        else:
            request_id = uuid4().hex
        request.state.request_id = request_id

        def reject(
            route: str,
            response: JSONResponse,
            reason: str,
        ) -> Response:
            HTTP_BOUNDARY_REJECTIONS.labels(reason).inc()
            elapsed = time.perf_counter() - started
            HTTP_REQUESTS.labels(request.method, route, str(response.status_code)).inc()
            HTTP_LATENCY.labels(request.method, route).observe(elapsed)
            return apply_security_headers(request, response)

        if normalized_request_host(request) not in allowed_hosts:
            return reject(
                "host_validation",
                JSONResponse(
                    status_code=400,
                    content={"code": "INVALID_HOST", "message": "请求 Host 不受信任"},
                    headers={"X-Request-ID": request_id},
                ),
                "invalid_host",
            )

        content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        body_limit, upload_request = request_body_policy(request, content_type)
        content_length = request.headers.get("content-length")
        if body_limit is not None and content_length:
            try:
                parsed_content_length = int(content_length)
                too_large = parsed_content_length < 0 or parsed_content_length > body_limit
            except ValueError:
                too_large = True
            if too_large:
                return reject(
                    "request_body_too_large",
                    oversized_json_response(request_id),
                    "body_too_large",
                )

        limited_response = await rate_limit_response(request, request_id)
        if limited_response is not None:
            elapsed = time.perf_counter() - started
            HTTP_REQUESTS.labels(request.method, "rate_limiter", str(limited_response.status_code)).inc()
            HTTP_LATENCY.labels(request.method, "rate_limiter").observe(elapsed)
            return apply_security_headers(request, limited_response)

        upload_acquired = False
        upload_spool = None
        if upload_request:
            try:
                await asyncio.wait_for(
                    upload_semaphore.acquire(),
                    timeout=configured_settings.upload_acquire_timeout_seconds,
                )
                upload_acquired = True
            except TimeoutError:
                return reject(
                    "upload_capacity",
                    JSONResponse(
                        status_code=503,
                        content={
                            "code": "UPLOAD_CAPACITY_EXCEEDED",
                            "message": "上传服务当前繁忙，请稍后重试",
                        },
                        headers={
                            "X-Request-ID": request_id,
                            "Retry-After": str(configured_settings.upload_retry_after_seconds),
                        },
                    ),
                    "upload_capacity",
                )

        try:
            if upload_request and body_limit is not None:
                upload_spool = await spool_multipart_body(
                    request,
                    body_limit,
                    configured_settings.request_body_timeout_seconds,
                )
            elif content_type == "application/json":
                if not await buffer_json_body(
                    request,
                    configured_settings.max_json_body_bytes,
                    configured_settings.request_body_timeout_seconds,
                ):
                    return reject(
                        "request_body_too_large",
                        oversized_json_response(request_id),
                        "body_too_large",
                    )
            response = await call_next(request)
        except _RequestBodyTooLarge:
            return reject(
                "request_body_too_large",
                oversized_json_response(request_id),
                "body_too_large",
            )
        except _RequestBodyTimeout:
            return reject(
                "request_body_timeout",
                JSONResponse(
                    status_code=408,
                    content={
                        "code": "REQUEST_BODY_TIMEOUT",
                        "message": "请求体传输超时",
                    },
                    headers={"X-Request-ID": request_id},
                ),
                "body_timeout",
            )
        finally:
            if upload_spool is not None:
                upload_spool.close()
            if upload_acquired:
                upload_semaphore.release()

        route = getattr(request.scope.get("route"), "path", "unmatched")
        elapsed = time.perf_counter() - started
        HTTP_REQUESTS.labels(request.method, route, str(response.status_code)).inc()
        HTTP_LATENCY.labels(request.method, route).observe(elapsed)
        response.headers["X-Request-ID"] = request_id
        return apply_security_headers(request, response)

    async def principal(request: Request) -> Principal:
        try:
            user = await asyncio.to_thread(
                request.app.state.authenticator.authenticate,
                request.headers.get("Authorization"),
                request.headers.get("X-ReportFlow-Demo-Tenant"),
            )
        except AuthUnavailable as exc:
            AUTHENTICATION_FAILURES.labels("identity_provider_unavailable").inc()
            await record_security_event(
                request,
                action="security.authentication_unavailable",
                outcome="failure",
                metadata={"reason": "identity_provider_unavailable"},
            )
            logger.warning(
                "identity provider unavailable",
                extra={"request_id": request.state.request_id},
            )
            raise HTTPException(
                status_code=503,
                detail="身份提供商不可用",
                headers={"Retry-After": "5"},
            ) from exc
        except AuthError as exc:
            AUTHENTICATION_FAILURES.labels("invalid_credentials").inc()
            await record_security_event(
                request,
                action="security.authentication_rejected",
                outcome="failure",
                metadata={"reason": "invalid_credentials"},
            )
            logger.info(
                "authentication rejected",
                extra={"request_id": request.state.request_id},
            )
            raise HTTPException(status_code=401, detail=str(exc)) from exc
        try:
            user_id = await request.app.state.runtime.identities.ensure_principal(user)
            roles = await request.app.state.runtime.identities.effective_roles(
                user.tenant_id,
                user_id,
            )
        except IdentityNotProvisioned as exc:
            AUTHORIZATION_DENIALS.labels("identity_not_provisioned").inc()
            await record_security_event(
                request,
                action="security.authorization_denied",
                outcome="failure",
                metadata={
                    "reason": "identity_not_provisioned",
                    "attempted_tenant_id": user.tenant_id,
                },
            )
            raise HTTPException(status_code=403, detail="用户未配置租户权限") from exc
        except Exception as exc:  # noqa: BLE001
            logger.exception("identity provisioning failed", extra={"tenant_id": user.tenant_id})
            await record_security_event(
                request,
                action="security.authorization_unavailable",
                outcome="failure",
                metadata={
                    "reason": "identity_service_unavailable",
                    "attempted_tenant_id": user.tenant_id,
                },
            )
            raise HTTPException(status_code=503, detail="身份服务不可用") from exc
        return replace(user, user_id=user_id, roles=roles)

    async def require_role_or_403(
        request: Request,
        user: Principal,
        role: str,
    ) -> None:
        try:
            require_role(user, role)
        except AuthError as exc:
            AUTHORIZATION_DENIALS.labels(f"required_role:{role}").inc()
            await record_security_event(
                request,
                action="security.authorization_denied",
                outcome="failure",
                tenant_id=user.tenant_id,
                actor_id=user.user_id,
                metadata={"reason": "required_role", "required_role": role},
            )
            logger.info(
                "authorization denied",
                extra={"tenant_id": user.tenant_id, "user_id": user.user_id, "required_role": role},
            )
            raise HTTPException(status_code=403, detail=str(exc)) from exc

    async def record_security_event(
        request: Request,
        *,
        action: str,
        outcome: str,
        tenant_id: str | None = None,
        actor_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        try:
            await request.app.state.runtime.security_events.append(
                tenant_id=tenant_id,
                actor_id=actor_id,
                request_id=request.state.request_id,
                action=action,
                resource_type="http_request",
                resource_id=request.url.path,
                outcome=outcome,
                metadata=metadata,
            )
        except Exception:  # noqa: BLE001
            SECURITY_EVENT_FAILURES.inc()
            logger.exception(
                "security event write failed",
                extra={"request_id": request.state.request_id, "action": action},
            )

    async def audit_best_effort(runtime: ProductionRuntime, **kwargs) -> None:
        try:
            await runtime.audits.append(**kwargs)
        except Exception:  # noqa: BLE001
            AUDIT_FAILURES.inc()
            logger.exception(
                "audit write failed",
                extra={"resource_id": kwargs.get("resource_id")},
            )

    async def read_upload_limited(file: UploadFile, limit: int, label: str = "文件") -> bytes:
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = await file.read(1024 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > limit:
                raise TemplateValidationError(f"{label}大小不能超过 {limit} 字节")
            chunks.append(chunk)
        return b"".join(chunks)

    if not separate_api_metrics:
        @app.get("/metrics")
        async def metrics():
            payload, content_type = render_metrics()
            return Response(content=payload, media_type=content_type)

    @app.get("/health/live")
    async def live() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/health/ready")
    async def ready(request: Request):
        started = time.perf_counter()
        probe: SingleFlightReadinessProbe = request.app.state.readiness_probe
        try:
            healthy_components = await probe.check()
        except ReadinessProbeTimeout as exc:
            for component in exc.healthy_components:
                API_DEPENDENCY_READY.labels(component).set(1)
            for component in (
                exc.failed_components + exc.timed_out_components
            ):
                API_DEPENDENCY_READY.labels(component).set(0)
            API_READINESS_CHECKS.labels("timeout").inc()
            logger.warning(
                "API readiness check timed out",
                extra={
                    "request_id": request.state.request_id,
                    "context": "timeout:" + ",".join(exc.timed_out_components),
                },
            )
            raise HTTPException(
                status_code=503,
                detail="依赖未就绪",
                headers={"Retry-After": "5"},
            ) from exc
        except ReadinessDependencyError as exc:
            for component in exc.healthy_components:
                API_DEPENDENCY_READY.labels(component).set(1)
            for component in exc.failed_components:
                API_DEPENDENCY_READY.labels(component).set(0)
            API_READINESS_CHECKS.labels("dependency_failure").inc()
            logger.warning(
                "API readiness dependency check failed",
                extra={
                    "request_id": request.state.request_id,
                    "context": ",".join(exc.failed_components),
                },
            )
            raise HTTPException(
                status_code=503,
                detail="依赖未就绪",
                headers={"Retry-After": "5"},
            ) from exc
        else:
            for component in healthy_components:
                API_DEPENDENCY_READY.labels(component).set(1)
            API_READINESS_CHECKS.labels("ready").inc()
            return {"status": "ready"}
        finally:
            API_READINESS_DURATION.observe(time.perf_counter() - started)

    @app.post("/api/v1/templates", status_code=201)
    async def upload_template(request: Request):
        user = await principal(request)
        await require_role_or_403(request, user, "member")
        try:
            async with request.form(
                max_files=1,
                max_fields=1,
                max_part_size=configured_settings.max_multipart_form_field_bytes,
            ) as form:
                file = form.get("file")
                if not isinstance(file, StarletteUploadFile):
                    raise HTTPException(status_code=422, detail="必须提供一个模板文件")
                raw_template_id = form.get("template_id")
                if raw_template_id in {None, ""}:
                    template_id = None
                elif not isinstance(raw_template_id, str) or len(raw_template_id) > 128:
                    raise HTTPException(status_code=422, detail="template_id 无效")
                else:
                    template_id = raw_template_id
                content = await read_upload_limited(
                    file,
                    configured_settings.max_upload_bytes,
                )
                filename = file.filename or "template.docx"
        except TemplateValidationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        runtime: ProductionRuntime = request.app.state.runtime
        service = ProductionTemplateService(runtime)
        try:
            version = await service.upload(
                tenant_id=user.tenant_id,
                content=content,
                filename=filename,
                request_id=request.state.request_id,
                template_id=template_id,
                actor_id=user.user_id,
            )
        except TemplateValidationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except RecordNotFound as exc:
            raise HTTPException(status_code=404, detail="模板不存在") from exc
        except ObjectStoreError as exc:
            raise HTTPException(status_code=503, detail="对象存储不可用") from exc
        except Exception as exc:  # noqa: BLE001
            logger.exception("production template upload failed")
            raise HTTPException(status_code=500, detail="模板上传失败") from exc
        return {
            "template_version_id": version.id,
            "template_id": version.template_id,
            "status": version.status,
            "version": version.version,
            "original_filename": version.original_filename,
            "sha256": version.original_sha256,
            "size_bytes": version.original_size_bytes,
        }

    @app.post("/api/v1/image-assets", status_code=201)
    async def upload_image_asset(request: Request):
        user = await principal(request)
        await require_role_or_403(request, user, "member")
        try:
            async with request.form(
                max_files=1,
                max_fields=0,
                max_part_size=configured_settings.max_multipart_form_field_bytes,
            ) as form:
                file = form.get("file")
                if not isinstance(file, StarletteUploadFile):
                    raise HTTPException(status_code=422, detail="必须提供一个图片文件")
                content = await read_upload_limited(
                    file,
                    configured_settings.max_image_asset_bytes,
                    label="图片",
                )
                content_type_hint = file.content_type or ""
        except TemplateValidationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        runtime: ProductionRuntime = request.app.state.runtime
        try:
            asset = await store_image_asset(
                runtime,
                user.tenant_id,
                content,
                content_type_hint=content_type_hint,
                request_id=request.state.request_id,
                actor_id=user.user_id,
            )
        except TemplateValidationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except ObjectStoreError as exc:
            raise HTTPException(status_code=503, detail="对象存储不可用") from exc
        except Exception as exc:  # noqa: BLE001
            logger.exception("production image asset upload failed")
            raise HTTPException(status_code=500, detail="图片上传失败") from exc
        return {
            "asset_id": asset.id,
            "content_type": asset.content_type,
            "sha256": asset.sha256,
            "size_bytes": asset.size_bytes,
            "expires_at": asset.expires_at.isoformat() if asset.expires_at else None,
        }

    @app.get("/api/v1/templates")
    async def list_templates(
        request: Request,
        include_archived: bool = Query(False),
        limit: int = Query(100, ge=1, le=500),
    ):
        user = await principal(request)
        await require_role_or_403(request, user, "member")
        runtime: ProductionRuntime = request.app.state.runtime
        versions = await runtime.templates.list_versions(
            user.tenant_id,
            include_archived=include_archived,
            limit=limit,
        )
        return {
            "templates": [
                {
                    "template_version_id": version.id,
                    "template_id": version.template_id,
                    "status": version.status,
                    "version": version.version,
                    "original_filename": version.original_filename,
                    "sha256": version.original_sha256,
                    "size_bytes": version.original_size_bytes,
                    "created_at": version.created_at.isoformat()
                    if version.created_at
                    else None,
                    "archived_at": version.archived_at.isoformat()
                    if version.archived_at
                    else None,
                }
                for version in versions
            ]
        }

    @app.get("/api/v1/templates/{version_id}")
    async def get_template(request: Request, version_id: str):
        user = await principal(request)
        await require_role_or_403(request, user, "member")
        runtime: ProductionRuntime = request.app.state.runtime
        try:
            version = await runtime.templates.get_version(
                user.tenant_id, version_id, include_archived=True
            )
        except RecordNotFound as exc:
            raise HTTPException(status_code=404, detail="模板版本不存在") from exc
        return {
            "template_version_id": version.id,
            "template_id": version.template_id,
            "status": version.status,
            "version": version.version,
            "original_filename": version.original_filename,
            "sha256": version.original_sha256,
            "size_bytes": version.original_size_bytes,
            "archived_at": version.archived_at.isoformat()
            if version.archived_at
            else None,
            "form_schema": version.form_schema,
        }

    @app.post("/api/v1/templates/{version_id}/archive")
    async def archive_template(request: Request, version_id: str):
        user = await principal(request)
        await require_role_or_403(request, user, "editor")
        runtime: ProductionRuntime = request.app.state.runtime
        try:
            version = await runtime.templates.archive_version(
                user.tenant_id,
                version_id,
                audit=AuditContext(
                    request_id=request.state.request_id,
                    actor_id=user.user_id,
                    action="template.archived",
                    resource_type="template_version",
                    outcome="success",
                ),
            )
        except RecordNotFound as exc:
            raise HTTPException(status_code=404, detail="模板版本不存在") from exc
        except RepositoryError as exc:
            raise HTTPException(status_code=409, detail="模板版本当前不可归档") from exc
        return {
            "template_version_id": version.id,
            "template_id": version.template_id,
            "status": version.status,
            "archived_at": version.archived_at.isoformat()
            if version.archived_at
            else None,
        }

    @app.get("/api/v1/templates/{version_id}/suggestions")
    async def suggestions(request: Request, version_id: str):
        user = await principal(request)
        await require_role_or_403(request, user, "member")
        runtime: ProductionRuntime = request.app.state.runtime
        try:
            result = await ProductionTemplateService(runtime).suggestions_with_agent(
                user.tenant_id,
                version_id,
                agent=request.app.state.document_agent,
            )
        except RecordNotFound as exc:
            raise HTTPException(status_code=404, detail="模板版本不存在") from exc
        return {
            "template_version_id": version_id,
            "suggestion_source": result.suggestion_source,
            "suggestions": [
                item.model_dump(mode="json") for item in result.suggestions
            ],
            "agent_run": result.run.model_dump(mode="json"),
        }

    @app.put("/api/v1/templates/{version_id}/annotations")
    async def save_annotations(
        request: Request,
        version_id: str,
        payload: AnnotationPayload,
    ):
        user = await principal(request)
        await require_role_or_403(request, user, "editor")
        runtime: ProductionRuntime = request.app.state.runtime
        try:
            version = await ProductionTemplateService(runtime).save_annotations(
                user.tenant_id,
                version_id,
                payload.annotations,
                request_id=request.state.request_id,
                actor_id=user.user_id,
            )
        except RecordNotFound as exc:
            raise HTTPException(status_code=404, detail="模板版本不存在") from exc
        except TemplateValidationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except RepositoryError as exc:
            raise HTTPException(status_code=409, detail="归档模板版本不可修改") from exc
        return {
            "template_version_id": version.id,
            "form_schema": version.form_schema,
            "annotations": version.annotations,
        }

    @app.post("/api/v1/generation-jobs")
    async def create_generation_job(request: Request, payload: ProductionGenerationRequest):
        user = await principal(request)
        await require_role_or_403(request, user, "member")
        try:
            idempotency_key = validate_idempotency_key(
                request.headers.get("Idempotency-Key")
            )
        except ValueError:
            raise HTTPException(status_code=400, detail="必须提供有效的 Idempotency-Key")

        runtime: ProductionRuntime = request.app.state.runtime
        if payload.convert_pdf and not configured_settings.pdf_conversion_enabled:
            raise HTTPException(status_code=422, detail="PDF 转换当前未启用")
        try:
            version = await runtime.templates.get_version(user.tenant_id, payload.template_version_id)
            service = ProductionTemplateService(runtime)
            record = service.as_record(version)
            form_data = validate_form_data(
                record.form_schema,
                payload.form_data,
                max_fields=configured_settings.max_form_fields,
                max_value_bytes=configured_settings.max_form_value_bytes,
            )
            job, created = await runtime.jobs.create_or_get(
                tenant_id=user.tenant_id,
                template_version_id=version.id,
                request_id=request.state.request_id,
                form_data=form_data,
                form_schema_snapshot=record.form_schema,
                annotation_snapshot=record.annotations,
                idempotency_key=idempotency_key,
                convert_pdf=payload.convert_pdf,
                image_asset_ids=image_asset_ids(record.form_schema, form_data),
                max_active_jobs_per_tenant=(
                    configured_settings.max_active_generation_jobs_per_tenant
                ),
                max_active_jobs_global=(
                    configured_settings.max_active_generation_jobs_global
                ),
                audit=AuditContext(
                    request_id=request.state.request_id,
                    actor_id=user.user_id,
                    action="generation.requested",
                    resource_type="generation_job",
                    outcome="accepted",
                ),
            )
            if job.status in {"queued", "failed_retryable"}:
                try:
                    message_id = await runtime.queue.enqueue(job.id)
                except QueueError:
                    logger.warning(
                        "fast-path job publish failed; outbox dispatcher will retry",
                        extra={"job_id": job.id, "request_id": request.state.request_id},
                    )
                else:
                    try:
                        # The durable outbox remains the recovery path if this request
                        # crashes between the database commit and this fast-path publish.
                        await runtime.jobs.mark_outbox_published_for_job(job.id, message_id)
                    except Exception:  # noqa: BLE001
                        logger.exception(
                            "fast-path outbox acknowledgement failed",
                            extra={"job_id": job.id},
                        )
        except ImageAssetNotFound as exc:
            raise HTTPException(status_code=422, detail="图片资产不存在或已过期") from exc
        except RecordNotFound as exc:
            raise HTTPException(status_code=404, detail="模板版本不存在") from exc
        except FormValidationError as exc:
            return JSONResponse(
                status_code=422,
                content={
                    "code": "FORM_VALIDATION_FAILED",
                    "message": PUBLIC_FORM_VALIDATION_MESSAGE,
                    "issues": public_form_validation_issues(
                        exc.issues,
                        allowed_field_keys={
                            field.field_key for field in record.form_schema.fields
                        },
                    ),
                },
            )
        except IdempotencyConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except IdempotencyMigrationWindowExpired:
            IDEMPOTENCY_DUAL_WRITE_REJECTIONS.inc()
            await audit_best_effort(
                runtime,
                tenant_id=user.tenant_id,
                request_id=request.state.request_id,
                actor_id=user.user_id,
                action="generation.rejected",
                resource_type="template_version",
                resource_id=payload.template_version_id,
                outcome="migration_window_expired",
                metadata={"reason": "idempotency_dual_write_expired"},
            )
            return JSONResponse(
                status_code=503,
                content={
                    "code": "IDEMPOTENCY_MIGRATION_WINDOW_EXPIRED",
                    "message": "服务迁移窗口已结束，请稍后重试",
                },
                headers={"Retry-After": "60"},
            )
        except CapacityExceeded as exc:
            GENERATION_CAPACITY_REJECTIONS.labels(exc.reason).inc()
            await audit_best_effort(
                runtime,
                tenant_id=user.tenant_id,
                request_id=request.state.request_id,
                actor_id=user.user_id,
                action="generation.rejected",
                resource_type="template_version",
                resource_id=payload.template_version_id,
                outcome="capacity_rejected",
                metadata={"reason": exc.reason},
            )
            message = (
                "租户活动生成任务已达上限，请稍后重试"
                if exc.reason == "tenant_active_jobs"
                else "生成服务当前繁忙，请稍后重试"
            )
            return JSONResponse(
                status_code=429,
                content={
                    "code": "GENERATION_CAPACITY_EXCEEDED",
                    "message": message,
                },
                headers={
                    "Retry-After": str(
                        configured_settings.generation_capacity_retry_after_seconds
                    )
                },
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception("generation job creation failed")
            raise HTTPException(status_code=503, detail="任务服务不可用") from exc
        return JSONResponse(
            status_code=202 if created else 200,
            content=_job_payload(job),
            headers={"Location": f"/api/v1/generation-jobs/{job.id}"},
        )

    @app.get("/api/v1/generation-jobs/{job_id}")
    async def get_generation_job(request: Request, job_id: str):
        user = await principal(request)
        await require_role_or_403(request, user, "member")
        try:
            job = await request.app.state.runtime.jobs.get(user.tenant_id, job_id)
        except RecordNotFound as exc:
            raise HTTPException(status_code=404, detail="生成任务不存在") from exc
        return _job_payload(job)

    @app.post("/api/v1/generation-jobs/{job_id}/cancel")
    async def cancel_generation_job(request: Request, job_id: str):
        user = await principal(request)
        await require_role_or_403(request, user, "member")
        runtime: ProductionRuntime = request.app.state.runtime
        try:
            job, canceled = await runtime.jobs.cancel(
                user.tenant_id,
                job_id,
                audit=AuditContext(
                    request_id=request.state.request_id,
                    actor_id=user.user_id,
                    action="generation.canceled",
                    resource_type="generation_job",
                    outcome="success",
                ),
            )
        except RecordNotFound as exc:
            raise HTTPException(status_code=404, detail="生成任务不存在") from exc
        except RepositoryError as exc:
            raise HTTPException(status_code=409, detail="终态生成任务不能取消") from exc

        if canceled:
            GENERATION_JOBS.labels("canceled").inc()
        return _job_payload(job)

    @app.get("/api/v1/artifacts/{artifact_id}/download")
    async def download_artifact(request: Request, artifact_id: str):
        user = await principal(request)
        await require_role_or_403(request, user, "member")
        runtime: ProductionRuntime = request.app.state.runtime
        try:
            artifact = await runtime.jobs.get_artifact(user.tenant_id, artifact_id)
        except RecordNotFound as exc:
            raise HTTPException(status_code=404, detail="产物不存在") from exc
        if artifact.size_bytes > configured_settings.max_artifact_bytes:
            logger.error(
                "artifact exceeds configured limit",
                extra={"artifact_id": artifact_id},
            )
            raise HTTPException(status_code=500, detail="产物超过安全限制")

        try:
            await asyncio.wait_for(
                download_semaphore.acquire(),
                timeout=(
                    configured_settings.artifact_download_acquire_timeout_seconds
                ),
            )
        except TimeoutError:
            ARTIFACT_DOWNLOADS.labels("capacity_rejected").inc()
            return JSONResponse(
                status_code=503,
                content={
                    "code": "ARTIFACT_DOWNLOAD_CAPACITY_EXCEEDED",
                    "message": "下载服务当前繁忙，请稍后重试",
                },
                headers={
                    "Retry-After": str(
                        configured_settings.artifact_download_retry_after_seconds
                    )
                },
            )

        ARTIFACT_DOWNLOAD_ACTIVE.inc()
        temporary_path: Path | None = None
        slot_owned = True

        def release_resources() -> None:
            nonlocal slot_owned
            if not slot_owned:
                return
            slot_owned = False
            if temporary_path is not None:
                try:
                    temporary_path.unlink(missing_ok=True)
                except OSError:
                    logger.exception(
                        "artifact download temporary cleanup failed",
                        extra={"artifact_id": artifact_id},
                    )
            ARTIFACT_DOWNLOAD_ACTIVE.dec()
            download_semaphore.release()

        try:
            content_disposition = _artifact_content_disposition(artifact.filename)
            with tempfile.NamedTemporaryFile(
                mode="w+b",
                prefix="reportflow-artifact-",
                suffix=".part",
                dir=configured_settings.artifact_download_temp_dir,
                delete=False,
            ) as temporary:
                temporary_path = Path(temporary.name)
                copied = await asyncio.to_thread(
                    runtime.object_store.copy_to,
                    artifact.object_key,
                    temporary,
                    configured_settings.max_artifact_bytes,
                )
            if (
                copied.size_bytes != artifact.size_bytes
                or copied.size_bytes > configured_settings.max_artifact_bytes
                or copied.sha256 != artifact.sha256
            ):
                ARTIFACT_DOWNLOADS.labels("integrity_failed").inc()
                logger.error(
                    "artifact checksum mismatch",
                    extra={"artifact_id": artifact_id},
                )
                raise HTTPException(status_code=500, detail="产物校验失败")
        except ObjectStoreError as exc:
            ARTIFACT_DOWNLOADS.labels("storage_failed").inc()
            release_resources()
            raise HTTPException(status_code=503, detail="对象存储不可用") from exc
        except HTTPException:
            release_resources()
            raise
        except (OSError, ValueError) as exc:
            ARTIFACT_DOWNLOADS.labels("preparation_failed").inc()
            logger.exception(
                "artifact download preparation failed",
                extra={"artifact_id": artifact_id},
            )
            release_resources()
            raise HTTPException(status_code=500, detail="产物下载准备失败") from exc

        async def finalize_stream(outcome: str) -> None:
            if not slot_owned:
                return
            release_resources()
            ARTIFACT_DOWNLOADS.labels(outcome).inc()
            await audit_best_effort(
                runtime,
                tenant_id=user.tenant_id,
                request_id=request.state.request_id,
                actor_id=user.user_id,
                action="artifact.downloaded",
                resource_type="artifact",
                resource_id=artifact_id,
                outcome=outcome,
            )

        async def stream_content():
            completed = False
            try:
                with temporary_path.open("rb") as stream:
                    while True:
                        chunk = await asyncio.to_thread(stream.read, 1024 * 1024)
                        if not chunk:
                            completed = True
                            break
                        yield chunk
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                logger.exception(
                    "artifact response stream failed",
                    extra={"artifact_id": artifact_id},
                )
                raise
            finally:
                await finalize_stream("completed" if completed else "interrupted")

        try:
            return StreamingResponse(
                stream_content(),
                media_type=artifact.content_type,
                headers={
                    "Content-Disposition": content_disposition,
                    "Content-Length": str(copied.size_bytes),
                    "X-Artifact-SHA256": artifact.sha256,
                },
                background=BackgroundTask(finalize_stream, "interrupted"),
            )
        except Exception as exc:  # noqa: BLE001
            ARTIFACT_DOWNLOADS.labels("preparation_failed").inc()
            logger.exception(
                "artifact response preparation failed",
                extra={"artifact_id": artifact_id},
            )
            release_resources()
            raise HTTPException(status_code=500, detail="产物下载准备失败") from exc


    return app


app = create_production_app()
