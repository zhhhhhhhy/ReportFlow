from __future__ import annotations

import io

import pytest
from docx import Document

from reportflow.errors import ArtifactValidationError, DocumentRenderTimeout
from reportflow.isolated_renderer import render_document_isolated
from reportflow.models import FieldAnnotation, ReplaceMode
from reportflow.parser import parse_docx


def _template() -> bytes:
    document = Document()
    document.add_paragraph("公司名称：旧公司")
    output = io.BytesIO()
    document.save(output)
    return output.getvalue()


def test_isolated_renderer_fills_real_docx_and_enforces_output_limit():
    source = _template()
    parsed = parse_docx(source, "render.docx")
    block = parsed.blocks[0]
    annotation = FieldAnnotation(
        block_id=block.block_id,
        block_uid=block.block_uid,
        field_key="company",
        field_label="公司名称",
        replace_mode=ReplaceMode.after_label,
    )
    output, summary = render_document_isolated(
        source,
        parsed.blocks,
        [annotation],
        {"company": "新公司"},
        {},
        convert_pdf=False,
        max_artifact_bytes=10 * 1024 * 1024,
        memory_limit_bytes=512 * 1024 * 1024,
        timeout_seconds=30,
    )
    rendered = Document(io.BytesIO(output))
    assert rendered.paragraphs[0].text == "公司名称：新公司"
    assert summary.filled_count == 1

    with pytest.raises(ArtifactValidationError, match="超过大小限制"):
        render_document_isolated(
            source,
            parsed.blocks,
            [annotation],
            {"company": "新公司"},
            {},
            convert_pdf=False,
            max_artifact_bytes=1024,
            memory_limit_bytes=512 * 1024 * 1024,
            timeout_seconds=30,
        )


def test_isolated_renderer_timeout_terminates_child_and_closes_pipes(monkeypatch):
    from reportflow import isolated_renderer

    class Connection:
        def __init__(self, parent: bool):
            self.parent = parent
            self.closed = False

        def close(self):
            self.closed = True

        def poll(self, timeout):
            assert self.parent
            assert timeout > 0
            return False

    class Process:
        def __init__(self):
            self.started = False
            self.terminated = False
            self.alive = False

        def start(self):
            self.started = True
            self.alive = True

        def is_alive(self):
            return self.alive

        def terminate(self):
            self.terminated = True
            self.alive = False

        def join(self, timeout):
            assert timeout > 0

    parent = Connection(True)
    child = Connection(False)
    process = Process()

    class Context:
        def Pipe(self, duplex):
            assert duplex is False
            return parent, child

        def Process(self, **kwargs):
            assert kwargs["daemon"] is True
            return process

    monkeypatch.setattr(isolated_renderer.mp, "get_context", lambda method: Context())
    with pytest.raises(DocumentRenderTimeout, match="超时"):
        render_document_isolated(
            b"not-used",
            [],
            [],
            {},
            {},
            convert_pdf=False,
            max_artifact_bytes=1024,
            memory_limit_bytes=256 * 1024 * 1024,
            timeout_seconds=1,
        )
    assert process.started is True
    assert process.terminated is True
    assert parent.closed is True
    assert child.closed is True
