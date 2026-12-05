"""One get_logger(). Phase 2 switches the format to JSON here, in this one place."""

import logging
import os

_configured = False


def _configure() -> None:
    global _configured
    if _configured:
        return
    service = os.environ.get("SERVICE_NAME", "service")
    version = os.environ.get("SERVICE_VERSION", "dev")
    handler = logging.StreamHandler()
    handler.setFormatter(
        logging.Formatter(f"%(asctime)s %(levelname)s [{service}@{version}] %(name)s: %(message)s")
    )
    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(os.environ.get("LOG_LEVEL", "INFO").upper())
    _configured = True


def get_logger(name: str) -> logging.Logger:
    _configure()
    return logging.getLogger(name)
