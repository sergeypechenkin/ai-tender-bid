"""ASGI entry point: ``uvicorn src.webapp.main:create --factory``."""

from __future__ import annotations

from fastapi import FastAPI

from src.shared.config import get_settings
from src.webapp.app import create_app
from src.webapp.auth import TokenVerifier


def create() -> FastAPI:
    settings = get_settings()
    return create_app(settings, TokenVerifier(settings))
