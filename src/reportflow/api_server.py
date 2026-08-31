from __future__ import annotations

import uvicorn

from .config import get_settings
from .logging_config import configure_logging
from .production_api import create_production_app


def main() -> None:
    settings = get_settings()
    configure_logging(settings.log_level, json_logs=settings.log_json)
    uvicorn.run(
        create_production_app(settings),
        host="0.0.0.0",
        port=8000,
        log_config=None,
        proxy_headers=False,
        server_header=False,
        limit_concurrency=settings.api_limit_concurrency,
        backlog=settings.api_backlog,
        timeout_keep_alive=settings.api_timeout_keep_alive_seconds,
        timeout_graceful_shutdown=settings.api_graceful_shutdown_seconds,
        h11_max_incomplete_event_size=settings.api_h11_max_incomplete_event_bytes,
        workers=1,
    )


if __name__ == "__main__":
    main()
