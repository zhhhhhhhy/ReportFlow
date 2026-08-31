from __future__ import annotations

import asyncio
import json
from typing import Any, Protocol

import httpx
from pydantic import ValidationError

from .models import AgentAction


class DocumentPlanner(Protocol):
    include_document_text: bool

    async def next_action(self, context: dict[str, Any]) -> AgentAction: ...


class OpenAICompatibleDocumentPlanner:
    """A bounded JSON-action planner for OpenAI-compatible chat endpoints."""

    def __init__(
        self,
        *,
        endpoint: str,
        model: str,
        api_key: str,
        timeout: float = 20.0,
        include_document_text: bool = False,
        max_prompt_bytes: int = 1024 * 1024,
        max_response_bytes: int = 1024 * 1024,
        max_concurrent_requests: int = 4,
        acquire_timeout_seconds: float = 0.5,
        trust_env_proxy: bool = False,
    ) -> None:
        if timeout <= 0 or max_prompt_bytes < 1 or max_response_bytes < 1:
            raise ValueError("planner limits must be positive")
        if max_concurrent_requests < 1:
            raise ValueError("planner concurrency must be positive")
        if acquire_timeout_seconds <= 0 or acquire_timeout_seconds > timeout:
            raise ValueError("planner acquire timeout is invalid")
        self.endpoint = endpoint.rstrip("/")
        self.model = model
        self.api_key = api_key
        self.timeout = timeout
        self.include_document_text = include_document_text
        self.max_prompt_bytes = max_prompt_bytes
        self.max_response_bytes = max_response_bytes
        self.acquire_timeout_seconds = acquire_timeout_seconds
        self.trust_env_proxy = trust_env_proxy
        self._semaphore = asyncio.Semaphore(max_concurrent_requests)

    def _prompt(self, context: dict[str, Any]) -> str:
        payload = {
            "task": "Inspect a parsed DOCX template and produce a conservative field suggestion plan.",
            "rules": [
                "Return exactly one JSON action per response.",
                "Put every tool parameter inside the arguments object; never place block_uid, block_id, query, limit, context_window, section_title, block_type, or field_type at the top level.",
                "Allowed actions are inspect_block, search_blocks, validate_anchor, finalize.",
                "Use tools when structural evidence is insufficient.",
                "Field discovery is a goal: when exploration_candidates is non-empty, inspect an unobserved candidate before finalizing.",
                "Prefer an uncovered block over a block already targeted by a rule suggestion, and do not repeat an observation unless the prior result was ambiguous.",
                "For inspect_block, use the largest useful context_window up to tool_limits.max_context_window so one bounded read covers adjacent structure.",
                "Never invent block_id or block_uid; every target must come from the block index or a tool result.",
                "The finalize action carries the complete suggestions array; preserve safe rule candidates.",
                "Agent-added or retargeted fields will require human review.",
                "Do not request file, shell, database, network, or write tools.",
            ],
            "tool_contracts": {
                "inspect_block": {
                    "action": "inspect_block",
                    "arguments": {"block_uid": "string", "context_window": "0..3"},
                    "suggestions": [],
                    "rationale": "string"
                },
                "search_blocks": {
                    "action": "search_blocks",
                    "arguments": {
                        "query": "string",
                        "section_title": "optional string",
                        "block_type": "optional paragraph|table_cell|image"
                    },
                    "suggestions": [],
                    "rationale": "string"
                },
                "validate_anchor": {
                    "action": "validate_anchor",
                    "arguments": {
                        "block_id": "string",
                        "block_uid": "string",
                        "field_type": "text|textarea|number|date|select|image"
                    },
                    "suggestions": [],
                    "rationale": "string"
                },
                "finalize": {
                    "action": "finalize",
                    "arguments": {},
                    "suggestions": "complete FieldSuggestion[]",
                    "rationale": "string"
                },
            },
            "context": context,
        }
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))

    async def next_action(self, context: dict[str, Any]) -> AgentAction:
        prompt = self._prompt(context)
        if len(prompt.encode("utf-8")) > self.max_prompt_bytes:
            raise ValueError("agent planner prompt exceeds configured limit")
        try:
            await asyncio.wait_for(
                self._semaphore.acquire(),
                timeout=self.acquire_timeout_seconds,
            )
        except TimeoutError as exc:
            raise RuntimeError("agent planner capacity unavailable") from exc
        try:
            async with asyncio.timeout(self.timeout):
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
                                    "content": "You are a conservative document planning agent. Return a single bounded JSON action.",
                                },
                                {"role": "user", "content": prompt},
                            ],
                        },
                    ) as response:
                        response.raise_for_status()
                        chunks: list[bytes] = []
                        response_size = 0
                        async for chunk in response.aiter_bytes():
                            response_size += len(chunk)
                            if response_size > self.max_response_bytes:
                                raise ValueError(
                                    "agent planner response exceeds configured limit"
                                )
                            chunks.append(chunk)
            envelope = json.loads(b"".join(chunks))
            content = envelope["choices"][0]["message"]["content"]
            payload = json.loads(content)
            return AgentAction.model_validate(payload)
        except (KeyError, IndexError, TypeError, json.JSONDecodeError, ValidationError) as exc:
            raise ValueError("agent planner returned an invalid action") from exc
        finally:
            self._semaphore.release()
