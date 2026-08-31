from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any

import httpx

from .metrics import LLM_LATENCY, LLM_REQUESTS
from .models import FieldSuggestion

logger = logging.getLogger(__name__)


class OpenAICompatibleRefiner:
    """Optional metadata-only refinement with a fail-open bulkhead and circuit."""

    def __init__(
        self,
        endpoint: str,
        model: str,
        api_key: str,
        timeout: float = 20.0,
        send_document_text: bool = False,
        max_prompt_bytes: int = 1 * 1024 * 1024,
        max_response_bytes: int = 1 * 1024 * 1024,
        max_concurrent_requests: int = 4,
        acquire_timeout_seconds: float = 0.5,
        circuit_failure_threshold: int = 3,
        circuit_open_seconds: float = 60.0,
        trust_env_proxy: bool = False,
    ):
        self.endpoint = endpoint.rstrip("/")
        self.model = model
        self.api_key = api_key
        if timeout <= 0:
            raise ValueError("LLM timeout must be positive")
        if max_prompt_bytes < 1 or max_response_bytes < 1:
            raise ValueError("LLM prompt/response limits must be positive")
        if max_concurrent_requests < 1:
            raise ValueError("LLM concurrency must be positive")
        if acquire_timeout_seconds <= 0 or acquire_timeout_seconds > timeout:
            raise ValueError("LLM acquire timeout must be positive and not exceed request timeout")
        if circuit_failure_threshold < 1 or circuit_open_seconds <= 0:
            raise ValueError("LLM circuit settings must be positive")
        self.timeout = timeout
        self.send_document_text = send_document_text
        self.max_prompt_bytes = max_prompt_bytes
        self.max_response_bytes = max_response_bytes
        self.max_concurrent_requests = max_concurrent_requests
        self.acquire_timeout_seconds = acquire_timeout_seconds
        self.circuit_failure_threshold = circuit_failure_threshold
        self.circuit_open_seconds = circuit_open_seconds
        self.trust_env_proxy = trust_env_proxy
        self._semaphore = asyncio.Semaphore(max_concurrent_requests)
        self._circuit_lock = asyncio.Lock()
        self._consecutive_failures = 0
        self._circuit_open_until = 0.0
        self._half_open_probe = False

    def _finish(
        self,
        started: float,
        outcome: str,
        values: list[FieldSuggestion],
        accepted: bool,
    ) -> tuple[list[FieldSuggestion], bool]:
        LLM_REQUESTS.labels(outcome).inc()
        LLM_LATENCY.observe(time.perf_counter() - started)
        return values, accepted

    async def _allow_request(self) -> bool:
        now = time.monotonic()
        async with self._circuit_lock:
            if self._circuit_open_until == 0.0:
                return True
            if now < self._circuit_open_until:
                return False
            if self._half_open_probe:
                return False
            self._half_open_probe = True
            return True

    async def _record_success(self) -> None:
        async with self._circuit_lock:
            self._consecutive_failures = 0
            self._circuit_open_until = 0.0
            self._half_open_probe = False

    async def _record_failure(self) -> None:
        async with self._circuit_lock:
            if self._half_open_probe:
                self._consecutive_failures = self.circuit_failure_threshold
            else:
                self._consecutive_failures += 1
            self._half_open_probe = False
            if self._consecutive_failures >= self.circuit_failure_threshold:
                self._circuit_open_until = (
                    time.monotonic() + self.circuit_open_seconds
                )

    def _prompt(self, suggestions: list[FieldSuggestion]) -> str:
        prompt_suggestions = [item.model_dump(mode="json") for item in suggestions]
        if not self.send_document_text:
            for item in prompt_suggestions:
                for target in item.get("targets", []):
                    target["text"] = ""
        prompt = {
            "task": "Review report template field suggestions. Return JSON {suggestions:[...]}",
            "rules": [
                "Keep suggestion_id, field_key and targets unchanged.",
                "Only correct field_label, field_type, required, replace_mode, confidence and reason.",
                "Do not invent new targets.",
            ],
            "suggestions": prompt_suggestions,
        }
        return json.dumps(prompt, ensure_ascii=False)

    async def _request(self, prompt_content: str) -> dict[str, Any]:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(self.timeout),
            trust_env=self.trust_env_proxy,
        ) as client:
            async with client.stream(
                "POST",
                f"{self.endpoint}/chat/completions",
                headers={"Authorization": f"Bearer {self.api_key}"},
                json={
                    "model": self.model,
                    "temperature": 0,
                    "response_format": {"type": "json_object"},
                    "messages": [
                        {
                            "role": "system",
                            "content": "You are a conservative form-schema reviewer.",
                        },
                        {"role": "user", "content": prompt_content},
                    ],
                },
            ) as response:
                response.raise_for_status()
                response_chunks: list[bytes] = []
                response_bytes = 0
                async for chunk in response.aiter_bytes():
                    response_bytes += len(chunk)
                    if response_bytes > self.max_response_bytes:
                        raise ValueError(
                            f"LLM response exceeds {self.max_response_bytes} bytes"
                        )
                    response_chunks.append(chunk)
        try:
            envelope = json.loads(b"".join(response_chunks))
            content = envelope["choices"][0]["message"]["content"]
            if not isinstance(content, str):
                raise ValueError("LLM message content must be a string")
            payload = json.loads(content)
        except (KeyError, IndexError, TypeError, json.JSONDecodeError) as exc:
            raise ValueError("LLM response envelope is invalid") from exc
        if not isinstance(payload, dict):
            raise ValueError("LLM response payload must be an object")
        return payload

    @staticmethod
    def _apply_refinements(
        suggestions: list[FieldSuggestion],
        payload: dict[str, Any],
    ) -> tuple[list[FieldSuggestion], bool]:
        raw_suggestions = payload.get("suggestions")
        if not isinstance(raw_suggestions, list):
            return suggestions, False
        by_id = {item.suggestion_id: item for item in suggestions}
        refined_by_id: dict[str, FieldSuggestion] = {}
        mutable_fields = (
            "field_label",
            "field_type",
            "required",
            "replace_mode",
            "confidence",
            "reason",
        )
        for raw in raw_suggestions:
            if not isinstance(raw, dict):
                continue
            suggestion_id = raw.get("suggestion_id")
            original = by_id.get(suggestion_id)
            if original is None or suggestion_id in refined_by_id:
                continue
            allowed = original.model_dump()
            for key in mutable_fields:
                if key in raw:
                    allowed[key] = raw[key]
            try:
                refined_by_id[suggestion_id] = FieldSuggestion.model_validate(allowed)
            except ValueError:
                continue
        if not refined_by_id:
            return suggestions, False
        return (
            [
                refined_by_id.get(item.suggestion_id, item)
                for item in suggestions
            ],
            True,
        )

    async def refine_with_outcome(
        self,
        suggestions: list[FieldSuggestion],
    ) -> tuple[list[FieldSuggestion], bool]:
        if not suggestions:
            return [], False
        started = time.perf_counter()
        prompt_content = self._prompt(suggestions)
        prompt_bytes = len(prompt_content.encode("utf-8"))
        if prompt_bytes > self.max_prompt_bytes:
            logger.warning(
                "LLM prompt limit exceeded; keeping rule suggestions",
                extra={
                    "prompt_bytes": prompt_bytes,
                    "max_prompt_bytes": self.max_prompt_bytes,
                },
            )
            return self._finish(
                started,
                "fallback_prompt_limit",
                suggestions,
                False,
            )

        try:
            await asyncio.wait_for(
                self._semaphore.acquire(),
                timeout=self.acquire_timeout_seconds,
            )
        except TimeoutError:
            return self._finish(
                started,
                "fallback_capacity",
                suggestions,
                False,
            )

        try:
            if not await self._allow_request():
                return self._finish(
                    started,
                    "fallback_circuit",
                    suggestions,
                    False,
                )
            try:
                async with asyncio.timeout(self.timeout):
                    payload = await self._request(prompt_content)
            except TimeoutError:
                await self._record_failure()
                logger.warning("LLM refinement timed out; keeping rule suggestions")
                return self._finish(
                    started,
                    "fallback_timeout",
                    suggestions,
                    False,
                )
            except ValueError as exc:
                await self._record_failure()
                logger.warning(
                    "LLM refinement response rejected; keeping rule suggestions",
                    extra={"error_type": type(exc).__name__},
                )
                return self._finish(
                    started,
                    "fallback_invalid",
                    suggestions,
                    False,
                )
            except Exception as exc:  # noqa: BLE001
                await self._record_failure()
                logger.warning(
                    "LLM refinement failed; keeping rule suggestions",
                    extra={"error_type": type(exc).__name__},
                )
                return self._finish(
                    started,
                    "fallback_remote",
                    suggestions,
                    False,
                )

            refined, accepted = self._apply_refinements(suggestions, payload)
            if not accepted:
                await self._record_failure()
                return self._finish(
                    started,
                    "fallback_invalid",
                    suggestions,
                    False,
                )
            await self._record_success()
            return self._finish(started, "accepted", refined, True)
        finally:
            self._semaphore.release()

    async def refine(self, suggestions: list[FieldSuggestion]) -> list[FieldSuggestion]:
        values, _accepted = await self.refine_with_outcome(suggestions)
        return values
