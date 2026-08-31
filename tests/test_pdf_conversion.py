from __future__ import annotations

import io
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pymupdf
import pytest
from docx import Document

from reportflow import renderer
from reportflow.config import Settings


def _docx_bytes() -> bytes:
    document = Document()
    document.add_paragraph("PDF 转换测试")
    output = io.BytesIO()
    document.save(output)
    return output.getvalue()


def _pdf_bytes() -> bytes:
    document = pymupdf.open()
    document.new_page()
    try:
        return document.tobytes()
    finally:
        document.close()


def test_libreoffice_conversion_uses_private_profile_and_validates_pdf(monkeypatch):
    captured = {}

    def fake_run(command, **kwargs):
        captured["command"] = command
        captured["kwargs"] = kwargs
        output_dir = command[command.index("--outdir") + 1]
        Path(output_dir, "input.pdf").write_bytes(_pdf_bytes())
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(renderer.subprocess, "run", fake_run)
    output = renderer.convert_docx_to_pdf(
        _docx_bytes(),
        converter_path="/opt/reportflow/bin/soffice",
        timeout_seconds=7,
        max_output_bytes=1024 * 1024,
    )
    assert output.startswith(b"%PDF")
    command = captured["command"]
    assert isinstance(command, list)
    assert command[0] == "/opt/reportflow/bin/soffice"
    assert "--headless" in command
    assert "pdf:writer_pdf_Export" in command
    assert any(item.startswith("-env:UserInstallation=file://") for item in command)
    assert captured["kwargs"]["timeout"] == 7
    assert captured["kwargs"]["stdin"] is subprocess.DEVNULL
    assert captured["kwargs"]["stdout"] is subprocess.DEVNULL
    assert captured["kwargs"]["stderr"] is subprocess.DEVNULL


def test_pdf_converter_probe_performs_a_real_conversion_contract(monkeypatch, tmp_path):
    converter = tmp_path / "soffice"
    converter.write_text("placeholder", encoding="utf-8")
    converter.chmod(0o700)
    calls = []

    def fake_run(command, **kwargs):
        calls.append(command)
        Path(command[command.index("--outdir") + 1], "input.pdf").write_bytes(
            _pdf_bytes()
        )
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(renderer.subprocess, "run", fake_run)
    renderer.probe_pdf_converter(converter, timeout_seconds=3)
    assert len(calls) == 1
    assert calls[0][0] == str(converter)


@pytest.mark.parametrize("failure", ["exit", "timeout", "malformed", "oversized"])
def test_libreoffice_conversion_fails_closed(monkeypatch, failure):
    def fake_run(command, **kwargs):
        if failure == "timeout":
            raise subprocess.TimeoutExpired(command, kwargs["timeout"])
        output_path = Path(command[command.index("--outdir") + 1], "input.pdf")
        if failure == "malformed":
            output_path.write_bytes(b"%PDF-broken\n%%EOF")
        elif failure == "oversized":
            output_path.write_bytes(b"%PDF" + b"x" * 2048)
        return SimpleNamespace(returncode=1 if failure == "exit" else 0)

    monkeypatch.setattr(renderer.subprocess, "run", fake_run)
    with pytest.raises(RuntimeError):
        renderer.convert_docx_to_pdf(
            _docx_bytes(),
            converter_path="/opt/reportflow/bin/soffice",
            timeout_seconds=1,
            max_output_bytes=1024,
        )


def test_libreoffice_conversion_rejects_relative_path():
    with pytest.raises(RuntimeError, match="绝对路径"):
        renderer.convert_docx_to_pdf(_docx_bytes(), converter_path="soffice")



def test_enabled_pdf_conversion_requires_absolute_converter_path():
    with pytest.raises(ValueError, match="绝对路径"):
        Settings(
            REPORTFLOW_PDF_CONVERSION_ENABLED=True,
            REPORTFLOW_PDF_CONVERTER_PATH="soffice",
            _env_file=None,
        )
