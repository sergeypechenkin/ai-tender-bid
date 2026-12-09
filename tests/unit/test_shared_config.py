from __future__ import annotations

import pytest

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
