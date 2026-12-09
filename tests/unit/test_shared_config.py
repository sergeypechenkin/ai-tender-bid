from __future__ import annotations

import logging
import sys
from typing import Any

import pytest

from src.shared import telemetry
from src.shared.clients import ConfigurationError, blob_service_client
from src.shared.config import Settings


def test_defaults_and_env_override(monkeypatch: pytest.MonkeyPatch) -> None:
    s = Settings()
    assert (s.region, s.retention_days, s.profile_blob) == ("swedencentral", 30, None)
    assert (s.search_index, s.catalog_search_index) == ("package-chunks", "catalog-chunks")
    monkeypatch.setenv("TRA_RETENTION_DAYS", "7")
    monkeypatch.setenv("TRA_PROFILE_BLOB", "  ")
    s = Settings()
    assert s.retention_days == 7 and s.profile_blob is None


def test_no_secret_settings_exist() -> None:
    names = " ".join(Settings.model_fields).lower()
    assert not any(word in names for word in ("key", "sas", "password", "secret"))


def test_client_factory_requires_endpoint() -> None:
    with pytest.raises(ConfigurationError):
        blob_service_client(Settings(), credential=None)  # type: ignore[arg-type]


def test_telemetry_configuration_is_conservative_and_sanitises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(telemetry, "configure_azure_monitor", lambda **kw: calls.append(kw))
    old_factory = logging.getLogRecordFactory()
    try:
        assert telemetry.configure_telemetry(Settings(), credential=None) is False
        assert not calls
        on = Settings(applicationinsights_connection_string="InstrumentationKey=00000000")
        assert telemetry.configure_telemetry(on, credential=object()) is True  # type: ignore[arg-type]
        kw = calls[0]
        assert kw["logger_name"] == "tra" and kw["enable_live_metrics"] is False
        assert all(not o["enabled"] for o in kw["instrumentation_options"].values())
        assert {"azure_sdk", "requests", "httpx", "httpx2", "fastapi"} <= set(
            kw["instrumentation_options"]
        )
        # The sanitising factory is active, so the exporter's handler gets safe records only.
        assert getattr(logging.getLogRecordFactory(), "_tra_safe", False)
    finally:
        logging.setLogRecordFactory(old_factory)


def test_telemetry_fails_closed_when_instrumentation_discovery_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(sys.modules, "azure.monitor.opentelemetry._constants", None)
    with pytest.raises(RuntimeError, match="Cannot verify supported telemetry"):
        telemetry.disabled_instrumentations()
