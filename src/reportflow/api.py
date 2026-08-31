from __future__ import annotations

import logging
import os
from uuid import uuid4

from fastapi import FastAPI, File, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse, Response

from .agent import AgentPolicy, DocumentAgent, OpenAICompatibleDocumentPlanner
from .llm_refiner import OpenAICompatibleRefiner
from .models import AnnotationPayload, GenerateRequest
from .service import FormValidationError, TemplateNotFound, TemplateService, TemplateValidationError


logger = logging.getLogger(__name__)


def _require_local_api_environment() -> None:
    environment = os.getenv("REPORTFLOW_ENVIRONMENT", "development").strip().lower()
    if environment != "development":
        raise RuntimeError(
            "本地兼容 API 只允许 development；staging/production 必须使用 "
            "reportflow.api_server"
        )


def _build_refiner() -> OpenAICompatibleRefiner | None:
    api_key = os.getenv("DEEPSEEK_API_KEY", "").strip()
    if not api_key:
        return None
    try:
        timeout = float(os.getenv("DEEPSEEK_TIMEOUT", "20"))
    except ValueError:
        timeout = 20.0
    return OpenAICompatibleRefiner(
        endpoint=os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com"),
        model=os.getenv("DEEPSEEK_MODEL", "deepseek-chat"),
        api_key=api_key,
        timeout=timeout,
        send_document_text=os.getenv("DEEPSEEK_SEND_DOCUMENT_TEXT", "false").strip().lower() == "true",
        trust_env_proxy=os.getenv("DEEPSEEK_TRUST_ENV_PROXY", "false").strip().lower() == "true",
    )


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except ValueError:
        return default


def _build_document_agent(
    refiner: OpenAICompatibleRefiner | None,
) -> DocumentAgent:
    policy = AgentPolicy(
        max_steps=_env_int("REPORTFLOW_DOCUMENT_AGENT_MAX_STEPS", 8),
        max_run_seconds=_env_float(
            "REPORTFLOW_DOCUMENT_AGENT_MAX_RUN_SECONDS",
            60.0,
        ),
        max_tool_calls=_env_int("REPORTFLOW_DOCUMENT_AGENT_MAX_TOOL_CALLS", 6),
        max_search_results=_env_int("REPORTFLOW_DOCUMENT_AGENT_MAX_SEARCH_RESULTS", 8),
    )
    enabled = (
        os.getenv("REPORTFLOW_DOCUMENT_AGENT_ENABLED", "false").strip().lower()
        == "true"
    )
    api_key = os.getenv("DEEPSEEK_API_KEY", "").strip()
    planner = None
    if enabled and api_key:
        try:
            timeout = float(os.getenv("DEEPSEEK_TIMEOUT", "20"))
        except ValueError:
            timeout = 20.0
        planner = OpenAICompatibleDocumentPlanner(
            endpoint=os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com"),
            model=os.getenv("DEEPSEEK_MODEL", "deepseek-chat"),
            api_key=api_key,
            timeout=timeout,
            include_document_text=(
                os.getenv("DEEPSEEK_SEND_DOCUMENT_TEXT", "false").strip().lower()
                == "true"
            ),
            max_prompt_bytes=_env_int("DEEPSEEK_MAX_PROMPT_BYTES", 1024 * 1024),
            max_response_bytes=_env_int("DEEPSEEK_MAX_RESPONSE_BYTES", 1024 * 1024),
            max_concurrent_requests=_env_int("DEEPSEEK_MAX_CONCURRENT_REQUESTS", 4),
            trust_env_proxy=(
                os.getenv("DEEPSEEK_TRUST_ENV_PROXY", "false").strip().lower()
                == "true"
            ),
        )
    return DocumentAgent(
        policy=policy,
        planner=planner,
        refiner=refiner if planner is None else None,
    )


def create_app(service: TemplateService | None = None) -> FastAPI:
    _require_local_api_environment()
    if service is None:
        refiner = _build_refiner()
        template_service = TemplateService(
            refiner=refiner,
            document_agent=_build_document_agent(refiner),
        )
    else:
        template_service = service
    app = FastAPI(title="ReportFlow Standalone", version="0.1.0")

    @app.middleware("http")
    async def request_id_middleware(request: Request, call_next):
        request_id = request.headers.get("X-Request-ID") or uuid4().hex
        request.state.request_id = request_id
        response = await call_next(request)
        response.headers["X-Request-ID"] = request_id
        return response

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/health/live")
    def liveness() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/health/ready")
    def readiness() -> dict[str, str]:
        return {"status": "ready"}

    async def read_upload_limited(file: UploadFile) -> bytes:
        chunks: list[bytes] = []
        total = 0
        chunk_size = 1024 * 1024
        while True:
            chunk = await file.read(chunk_size)
            if not chunk:
                break
            total += len(chunk)
            if total > template_service.max_upload_bytes:
                raise TemplateValidationError(f"模板大小不能超过 {template_service.max_upload_bytes} 字节")
            chunks.append(chunk)
        return b"".join(chunks)

    @app.post("/templates")
    async def upload_template(file: UploadFile = File(...)):
        try:
            record = template_service.create_template(
                await read_upload_limited(file),
                file.filename or "template.docx",
            )
        except TemplateValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:  # noqa: BLE001
            logger.exception("template upload failed")
            raise HTTPException(status_code=500, detail="模板上传失败") from exc
        return record.model_dump(mode="json")

    @app.get("/templates/{template_id}")
    def get_template(template_id: str):
        try:
            return template_service.get_template(template_id).model_dump(mode="json")
        except TemplateNotFound as exc:
            raise HTTPException(status_code=404, detail="模板不存在") from exc

    @app.get("/templates/{template_id}/suggestions")
    async def suggest_fields(template_id: str):
        try:
            result = await template_service.suggest_fields_with_agent(template_id)
        except TemplateNotFound as exc:
            raise HTTPException(status_code=404, detail="模板不存在") from exc
        return {
            "template_id": template_id,
            "suggestion_source": result.suggestion_source,
            "suggestions": [
                item.model_dump(mode="json") for item in result.suggestions
            ],
            "agent_run": result.run.model_dump(mode="json"),
        }

    @app.put("/templates/{template_id}/annotations")
    def save_annotations(template_id: str, payload: AnnotationPayload):
        try:
            record = template_service.save_annotations(template_id, payload.annotations)
        except TemplateNotFound as exc:
            raise HTTPException(status_code=404, detail="模板不存在") from exc
        except TemplateValidationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {"template_id": template_id, "schema": record.form_schema.model_dump(mode="json"), "annotations": [item.model_dump(mode="json") for item in record.annotations]}

    @app.post("/templates/{template_id}/generate")
    def generate_report(template_id: str, request: GenerateRequest):
        try:
            artifact = template_service.generate(template_id, request.form_data, request.convert_pdf)
        except TemplateNotFound as exc:
            raise HTTPException(status_code=404, detail="模板不存在") from exc
        except FormValidationError as exc:
            return JSONResponse(
                status_code=422,
                content={
                    "code": "FORM_VALIDATION_FAILED",
                    "message": str(exc),
                    "issues": exc.issues,
                },
            )
        except RuntimeError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return Response(
            content=artifact.content,
            media_type=artifact.content_type,
            headers={
                "Content-Disposition": f'attachment; filename="{artifact.filename}"',
                "X-Fill-Count": str(artifact.summary.filled_count),
                "X-Skipped-Count": str(artifact.summary.skipped_count),
            },
        )

    return app


app = create_app()
