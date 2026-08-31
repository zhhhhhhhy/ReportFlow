from __future__ import annotations

import json
import logging
import sys
from types import SimpleNamespace


def test_json_log_formatter_allowlists_context_and_redacts_arbitrary_extras():
    from reportflow.logging_config import JsonLogFormatter

    try:
        raise RuntimeError("secret exception detail")
    except RuntimeError:
        exc_info = sys.exc_info()
    record = logging.LogRecord(
        name="reportflow.test",
        level=logging.ERROR,
        pathname=__file__,
        lineno=10,
        msg="operation failed",
        args=(),
        exc_info=exc_info,
    )
    record.request_id = "request-1"
    record.job_id = "job-1"
    record.form_data = {"secret": "form-value"}
    record.authorization = "Bearer secret-token"
    record.api_key = "secret-key"

    encoded = JsonLogFormatter().format(record)
    payload = json.loads(encoded)

    assert payload["request_id"] == "request-1"
    assert payload["job_id"] == "job-1"
    assert payload["exception"]["type"] == "RuntimeError"
    assert payload["exception"]["frames"]
    assert "form_data" not in payload
    assert "authorization" not in payload
    assert "api_key" not in payload
    assert "secret" not in encoded


def test_api_server_configures_logging_before_starting_uvicorn(monkeypatch):
    import reportflow.api_server as api_server

    events = []
    settings = SimpleNamespace(
        log_level="INFO",
        log_json=True,
        api_limit_concurrency=200,
        api_backlog=2048,
        api_timeout_keep_alive_seconds=5,
        api_graceful_shutdown_seconds=25,
        api_h11_max_incomplete_event_bytes=32768,
    )
    app = object()
    monkeypatch.setattr(api_server, "get_settings", lambda: settings)
    monkeypatch.setattr(
        api_server,
        "configure_logging",
        lambda level, json_logs: events.append(("logging", level, json_logs)),
    )
    monkeypatch.setattr(
        api_server,
        "create_production_app",
        lambda current_settings: app,
    )
    monkeypatch.setattr(
        api_server.uvicorn,
        "run",
        lambda current_app, **kwargs: events.append(("uvicorn", current_app, kwargs)),
    )

    api_server.main()

    assert events == [
        ("logging", "INFO", True),
        (
            "uvicorn",
            app,
            {
                "host": "0.0.0.0",
                "port": 8000,
                "log_config": None,
                "proxy_headers": False,
                "server_header": False,
                "limit_concurrency": 200,
                "backlog": 2048,
                "timeout_keep_alive": 5,
                "timeout_graceful_shutdown": 25,
                "h11_max_incomplete_event_size": 32768,
                "workers": 1,
            },
        ),
    ]


def test_worker_server_configures_logging_before_running_worker(monkeypatch):
    import reportflow.worker_server as worker_server

    events = []
    settings = SimpleNamespace(log_level="WARNING", log_json=True)

    async def fake_worker():
        events.append("worker")

    monkeypatch.setattr(worker_server, "get_settings", lambda: settings)
    monkeypatch.setattr(
        worker_server,
        "configure_logging",
        lambda level, json_logs: events.append(("logging", level, json_logs)),
    )
    monkeypatch.setattr(worker_server, "run_worker", fake_worker)

    worker_server.main()

    assert events == [("logging", "WARNING", True), "worker"]
