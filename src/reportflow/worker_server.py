from __future__ import annotations

import asyncio

from .config import get_settings
from .generation_worker import run_worker
from .logging_config import configure_logging


def main() -> None:
    settings = get_settings()
    configure_logging(settings.log_level, json_logs=settings.log_json)
    asyncio.run(run_worker())


if __name__ == "__main__":
    main()
