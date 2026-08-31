from __future__ import annotations

from collections.abc import Iterable

from ..models import BlockType, DocumentBlock, FieldType
from .models import AgentPolicy, AgentToolTrace, BlockEvidence


class AgentBudgetExceeded(RuntimeError):
    pass


def _bounded_utf8(value: object, max_bytes: int) -> str:
    raw = str(value or "")
    encoded = raw.encode("utf-8")
    if len(encoded) <= max_bytes:
        return raw
    return encoded[:max_bytes].decode("utf-8", errors="ignore")


class ReadOnlyDocumentTools:
    """Bounded, snapshot-local tools that expose no write capability."""

    _CONTEXT_KEYS = (
        "current_section",
        "previous_paragraph",
        "left_label",
        "top_label",
    )

    def __init__(
        self,
        blocks: Iterable[DocumentBlock],
        policy: AgentPolicy,
        *,
        include_document_text: bool = True,
        max_tool_calls: int | None = None,
    ):
        self.policy = policy
        self.include_document_text = include_document_text
        self.max_tool_calls = max_tool_calls or policy.max_tool_calls
        self.blocks = tuple(sorted(blocks, key=lambda item: item.order_index))
        self._by_uid = {block.block_uid: block for block in self.blocks}
        self._by_id = {block.block_id: block for block in self.blocks}
        self._trace: list[AgentToolTrace] = []

    @property
    def trace(self) -> list[AgentToolTrace]:
        return list(self._trace)

    def _record(
        self,
        tool_name: str,
        arguments: dict[str, str | int | None],
        outcome: str,
        result_count: int,
    ) -> None:
        if len(self._trace) >= self.max_tool_calls:
            raise AgentBudgetExceeded("Agent tool-call budget exhausted")
        self._trace.append(
            AgentToolTrace(
                sequence=len(self._trace) + 1,
                tool_name=tool_name,
                arguments=arguments,
                outcome=outcome,
                result_count=result_count,
            )
        )

    def _evidence(self, block: DocumentBlock, *, is_target: bool = False) -> BlockEvidence:
        text_limit = self.policy.max_evidence_text_bytes
        context = (
            {
                key: _bounded_utf8(block.context.get(key, ""), text_limit)
                for key in self._CONTEXT_KEYS
                if block.context.get(key) not in (None, "")
            }
            if self.include_document_text
            else {}
        )
        return BlockEvidence(
            block_id=block.block_id,
            block_uid=block.block_uid,
            block_type=block.block_type,
            order_index=block.order_index,
            page_index=block.page_index,
            section_title=(
                _bounded_utf8(block.section_title, text_limit)
                if self.include_document_text
                else ""
            ),
            text=(
                _bounded_utf8(block.text, text_limit)
                if self.include_document_text
                else ""
            ),
            context=context,
            is_target=is_target,
        )

    def block_index(self, limit: int = 200) -> list[BlockEvidence]:
        bounded_limit = min(max(limit, 1), 500)
        return [self._evidence(block) for block in self.blocks[:bounded_limit]]

    def inspect_block(
        self,
        block_uid: str,
        context_window: int | None = None,
    ) -> list[BlockEvidence]:
        window = self.policy.context_window if context_window is None else context_window
        if window < 0 or window > self.policy.context_window:
            self._record(
                "inspect_block",
                {"block_uid": block_uid, "context_window": window},
                "rejected",
                0,
            )
            return []
        block = self._by_uid.get(block_uid)
        if block is None:
            self._record(
                "inspect_block",
                {"block_uid": block_uid, "context_window": window},
                "not_found",
                0,
            )
            return []
        position = self.blocks.index(block)
        selected = self.blocks[max(0, position - window) : position + window + 1]
        result = [
            self._evidence(item, is_target=item.block_uid == block_uid)
            for item in selected
        ]
        self._record(
            "inspect_block",
            {"block_uid": block_uid, "context_window": window},
            "ok",
            len(result),
        )
        return result

    def search_blocks(
        self,
        query: str,
        *,
        block_type: BlockType | None = None,
        section_title: str | None = None,
        limit: int = 10,
    ) -> list[BlockEvidence]:
        normalized = " ".join(query.split()).casefold()
        bounded_limit = min(
            max(limit, 1),
            self.policy.max_search_results,
        )
        if not normalized or len(normalized.encode("utf-8")) > 256:
            self._record(
                "search_blocks",
                {
                    "query": "",
                    "block_type": block_type.value if block_type else None,
                    "section_title": section_title,
                    "limit": bounded_limit,
                },
                "rejected",
                0,
            )
            return []
        matches: list[BlockEvidence] = []
        for block in self.blocks:
            if block_type is not None and block.block_type != block_type:
                continue
            if section_title and block.section_title != section_title:
                continue
            haystack = " ".join(
                [
                    block.text,
                    block.section_title,
                    str(block.context.get("left_label", "")),
                    str(block.context.get("top_label", "")),
                ]
            ).casefold()
            if normalized in haystack:
                matches.append(self._evidence(block))
            if len(matches) >= bounded_limit:
                break
        self._record(
            "search_blocks",
            {
                "query": _bounded_utf8(normalized, 256),
                "block_type": block_type.value if block_type else None,
                "section_title": section_title,
                "limit": bounded_limit,
            },
            "ok",
            len(matches),
        )
        return matches

    def validate_anchor(
        self,
        block_id: str,
        block_uid: str,
        field_type: FieldType | str | None = None,
    ) -> bool:
        block = self._by_id.get(block_id)
        valid = block is not None and block.block_uid == block_uid
        normalized_type: FieldType | None = None
        if valid and field_type is not None:
            try:
                normalized_type = FieldType(field_type)
            except ValueError:
                valid = False
            else:
                valid = (block.block_type == BlockType.image) == (
                    normalized_type == FieldType.image
                )
        self._record(
            "validate_anchor",
            {
                "block_id": block_id,
                "block_uid": block_uid,
                "field_type": normalized_type.value if normalized_type else None,
            },
            "ok" if valid else "rejected",
            1 if valid else 0,
        )
        return valid
