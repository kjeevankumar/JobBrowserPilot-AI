"""Phase 1 foundation unit tests (config, secret-safe logging, mocked Gemini service, Streamlit shell)."""

from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import BaseModel
from streamlit.testing.v1 import AppTest

from config.settings import SecretRedactingFilter, Settings, configure_logging, load_settings
from services.gemini_service import (
    GeminiConfigurationError,
    GeminiResponseError,
    GeminiService,
)


class _SampleSchema(BaseModel):
    role: str
    skills: list[str]


class _FakeModelsAPI:
    def __init__(self, get_result=None, generate_results=None, raise_on_generate=None) -> None:
        self._get_result = get_result
        self._generate_results = list(generate_results or [])
        self._raise_on_generate = raise_on_generate
        self.calls: list[dict] = []

    def get(self, model: str):
        if isinstance(self._get_result, Exception):
            raise self._get_result
        return self._get_result or SimpleNamespace(name=model)

    def generate_content(self, model: str, contents: str, config):
        self.calls.append({"model": model, "contents": contents, "config": config})
        if self._raise_on_generate is not None:
            raise self._raise_on_generate
        if not self._generate_results:
            return SimpleNamespace(text="", parsed=None)
        result = self._generate_results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


class _FakeClient:
    def __init__(self, models_api: _FakeModelsAPI) -> None:
        self.models = models_api


def test_settings_load_and_secret_not_in_repr_or_summary(tmp_path: Path, monkeypatch) -> None:
    secret_value = "AIzaSyDummySecretValue1234567890"
    monkeypatch.setenv("GEMINI_API_KEY", secret_value)
    monkeypatch.setenv("GEMINI_MODEL", "gemini-2.5-flash")
    monkeypatch.setenv("GREENHOUSE_BOARD_TOKENS", "stripe, figma, stripe")
    monkeypatch.setenv("ARBEITNOW_ENABLED", "true")

    settings = load_settings(env_file=tmp_path / ".env", project_root=tmp_path)

    assert settings.is_gemini_configured() is True
    assert settings.greenhouse_board_tokens == ["stripe", "figma"]
    assert settings.arbeitnow_enabled is True
    assert secret_value not in repr(settings)
    summary = settings.safe_summary()
    assert summary["gemini_api_key_configured"] is True
    assert secret_value not in str(summary)


def test_logging_redacts_api_keys(tmp_path: Path) -> None:
    secret_value = "AIzaSyTopSecretKey9876543210ABC"
    settings = Settings(
        project_root=tmp_path,
        gemini_api_key=secret_value,
        gemini_model="gemini-2.5-flash",
        database_path=tmp_path / "data" / "browserpilot.db",
        resumes_dir=tmp_path / "storage" / "resumes",
        generated_documents_dir=tmp_path / "storage" / "generated_documents",
        logs_dir=tmp_path / "logs",
    )
    logger = configure_logging(settings, log_filename="test_redact.log", force_reconfigure=True)
    logger.info("Connecting with key=%s and inline AIzaSyAnotherFakeKey1234567890", secret_value)
    for handler in logger.handlers:
        handler.flush()

    log_text = (tmp_path / "logs" / "test_redact.log").read_text(encoding="utf-8")
    assert secret_value not in log_text
    assert "AIzaSyAnotherFakeKey1234567890" not in log_text
    assert "[REDACTED" in log_text

    # Clean up handlers so tmp_path can be removed cleanly
    for handler in list(logger.handlers):
        handler.close()
        logger.removeHandler(handler)


def test_secret_filter_redacts_dict_args() -> None:
    flt = SecretRedactingFilter(["supersecret123"])
    record = logging.LogRecord(
        name="test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="Payload %(token)s",
        args=({"token": "supersecret123"},),
        exc_info=None,
    )
    flt.filter(record)
    assert record.args["token"] == "[REDACTED]"


def test_gemini_service_missing_config_raises_controlled_error(tmp_path: Path) -> None:
    settings = Settings(
        project_root=tmp_path,
        gemini_api_key="",
        gemini_model="",
        database_path=tmp_path / "data" / "browserpilot.db",
        resumes_dir=tmp_path / "storage" / "resumes",
        generated_documents_dir=tmp_path / "storage" / "generated_documents",
        logs_dir=tmp_path / "logs",
    )
    service = GeminiService(settings=settings)
    with pytest.raises(GeminiConfigurationError):
        service.generate_text("Hello")

    status = service.test_connection()
    assert status.connected is False
    assert "GEMINI_API_KEY" in status.message


def test_gemini_service_mocked_text_and_connection(tmp_path: Path) -> None:
    settings = Settings(
        project_root=tmp_path,
        gemini_api_key="AIzaSyFakeKeyForTesting1234567890",
        gemini_model="gemini-2.5-flash",
        database_path=tmp_path / "data" / "browserpilot.db",
        resumes_dir=tmp_path / "storage" / "resumes",
        generated_documents_dir=tmp_path / "storage" / "generated_documents",
        logs_dir=tmp_path / "logs",
    )
    fake_models = _FakeModelsAPI(generate_results=[SimpleNamespace(text="OK", parsed=None)])
    service = GeminiService(settings=settings, client=_FakeClient(fake_models))

    status = service.test_connection()
    assert status.connected is True
    assert status.model_available is True
    assert status.response_preview == "OK"


def test_gemini_service_structured_retry_once_then_succeeds(tmp_path: Path) -> None:
    settings = Settings(
        project_root=tmp_path,
        gemini_api_key="AIzaSyFakeKeyForTesting1234567890",
        gemini_model="gemini-2.5-flash",
        database_path=tmp_path / "data" / "browserpilot.db",
        resumes_dir=tmp_path / "storage" / "resumes",
        generated_documents_dir=tmp_path / "storage" / "generated_documents",
        logs_dir=tmp_path / "logs",
    )
    fake_models = _FakeModelsAPI(
        generate_results=[
            SimpleNamespace(text="{not valid json", parsed=None),
            SimpleNamespace(
                text='{"role": "Backend Engineer", "skills": ["Python", "SQL"]}',
                parsed=None,
            ),
        ]
    )
    service = GeminiService(settings=settings, client=_FakeClient(fake_models))

    parsed = service.generate_structured("Extract role", _SampleSchema)
    assert parsed.role == "Backend Engineer"
    assert parsed.skills == ["Python", "SQL"]
    assert len(fake_models.calls) == 2


def test_gemini_service_structured_fails_after_single_retry(tmp_path: Path) -> None:
    settings = Settings(
        project_root=tmp_path,
        gemini_api_key="AIzaSyFakeKeyForTesting1234567890",
        gemini_model="gemini-2.5-flash",
        database_path=tmp_path / "data" / "browserpilot.db",
        resumes_dir=tmp_path / "storage" / "resumes",
        generated_documents_dir=tmp_path / "storage" / "generated_documents",
        logs_dir=tmp_path / "logs",
    )
    fake_models = _FakeModelsAPI(
        generate_results=[
            SimpleNamespace(text="bad-json-1", parsed=None),
            SimpleNamespace(text="bad-json-2", parsed=None),
        ]
    )
    service = GeminiService(settings=settings, client=_FakeClient(fake_models))

    with pytest.raises(GeminiResponseError):
        service.generate_structured("Extract role", _SampleSchema)
    assert len(fake_models.calls) == 2


def test_gemini_service_empty_text_raises(tmp_path: Path) -> None:
    settings = Settings(
        project_root=tmp_path,
        gemini_api_key="AIzaSyFakeKeyForTesting1234567890",
        gemini_model="gemini-2.5-flash",
        database_path=tmp_path / "data" / "browserpilot.db",
        resumes_dir=tmp_path / "storage" / "resumes",
        generated_documents_dir=tmp_path / "storage" / "generated_documents",
        logs_dir=tmp_path / "logs",
    )
    fake_models = _FakeModelsAPI(generate_results=[SimpleNamespace(text="   ", parsed=None)])
    service = GeminiService(settings=settings, client=_FakeClient(fake_models))

    with pytest.raises(GeminiResponseError):
        service.generate_text("Hello")


def test_streamlit_shell_smoke_renders(monkeypatch) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_MODEL", raising=False)
    app_path = Path(__file__).resolve().parent.parent / "app.py"
    app_test = AppTest.from_file(app_path)
    app_test.run(timeout=15)
    assert not app_test.exception
    assert len(app_test.header) >= 1
    assert app_test.header[0].value == "Dashboard"

    # Verify navigating to Settings / API Status works without errors
    app_test.sidebar.radio[0].set_value("Settings / API Status").run(timeout=15)
    assert not app_test.exception
    assert app_test.header[0].value == "Settings / API Status"
