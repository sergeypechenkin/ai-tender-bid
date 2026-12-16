"""ASGI entry point: ``uvicorn src.webapp.main:create --factory``."""

from __future__ import annotations

from fastapi import FastAPI

from src.shared.config import get_settings
from src.shared.safe_logging import configure_logging
from src.webapp.app import create_app
from src.webapp.auth import TokenVerifier


def create() -> FastAPI:
    # Before any SDK client exists: records from SDKs are reduced to level and logger name, so
    # debug logging that carries prompts or completions can never reach the output.
    configure_logging()
    settings = get_settings()
    return create_app(settings, TokenVerifier(settings))
