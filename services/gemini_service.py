"""Reusable Google Gemini API service backed by the official `google-genai` SDK."""

from __future__ import annotations

import logging
import time
from typing import Any, TypeVar

from google import genai
from google.genai import errors as genai_errors
from google.genai import types
from pydantic import BaseModel, ValidationError

from config.settings import Settings, load_settings

logger = logging.getLogger("browserpilot.gemini")

T = TypeVar("T", bound=BaseModel)


class GeminiServiceError(Exception):
    """Base controlled exception for Gemini operations."""


class GeminiConfigurationError(GeminiServiceError):
    """Raised when GEMINI_API_KEY or GEMINI_MODEL is missing."""


class GeminiAuthenticationError(GeminiServiceError):
    """Raised when the configured API key is rejected."""


class GeminiQuotaError(GeminiServiceError):
    """Raised when rate limits or quotas are exceeded."""


class GeminiTimeoutError(GeminiServiceError):
    """Raised when a Gemini request times out or fails at transport level."""


class GeminiResponseError(GeminiServiceError):
    """Raised when Gemini returns an empty or malformed response."""


class GeminiUnavailableError(GeminiServiceError):
    """Raised when Gemini models are temporarily unavailable (HTTP 503 / high demand)."""


_TRANSIENT_FALLBACK_MODELS: tuple[str, ...] = (
    "gemini-2.5-flash-lite",
    "gemini-2.0-flash",
    "gemini-2.0-flash-lite",
)


class GeminiConnectionStatus(BaseModel):
    """Result of verifying Gemini credentials, model availability, and generation."""

    connected: bool
    model: str
    model_available: bool
    message: str
    response_preview: str | None = None


class GeminiService:
    """Wrapper around `google.genai.Client` with validation and controlled errors."""

    def __init__(self, settings: Settings | None = None, client: Any | None = None) -> None:
        self._settings = settings or load_settings()
        self._client = client

    @property
    def model(self) -> str:
        return self._settings.gemini_model.strip()

    def _ensure_configured(self) -> None:
        if not self._settings.has_gemini_api_key():
            raise GeminiConfigurationError(
                "GEMINI_API_KEY is not configured. Set it locally in your .env file."
            )
        if not self._settings.has_gemini_model():
            raise GeminiConfigurationError(
                "GEMINI_MODEL is not configured. Set a model name (e.g. gemini-2.5-flash) in .env."
            )

    def _get_client(self) -> Any:
        self._ensure_configured()
        if self._client is None:
            timeout_ms = self._settings.request_timeout_seconds * 1000
            self._client = genai.Client(
                api_key=self._settings.gemini_api_key,
                http_options=types.HttpOptions(timeout=timeout_ms),
            )
        return self._client

    def _sanitize_error_message(self, exc: Exception) -> str:
        text = str(exc)
        key = self._settings.gemini_api_key
        if key and key in text:
            text = text.replace(key, "[REDACTED]")
        return text

    def _map_exception(self, exc: Exception) -> GeminiServiceError:
        if isinstance(exc, GeminiServiceError):
            return exc

        clean_msg = self._sanitize_error_message(exc)
        lower_msg = clean_msg.lower()

        if isinstance(exc, TimeoutError) or "timeout" in lower_msg or "timed out" in lower_msg:
            return GeminiTimeoutError(f"Gemini request timed out: {clean_msg}")

        if isinstance(exc, genai_errors.APIError):
            code = getattr(exc, "code", None)
            if code in {401, 403} or "api key" in lower_msg or "permission" in lower_msg:
                return GeminiAuthenticationError(
                    "Gemini authentication failed. Verify your GEMINI_API_KEY and permissions."
                )
            if code == 429 or "quota" in lower_msg or "rate limit" in lower_msg or "resource_exhausted" in lower_msg:
                return GeminiQuotaError(
                    "Gemini quota or rate limit exceeded. Wait and retry or check your API quota."
                )
            if code == 404 or "not found" in lower_msg:
                return GeminiConfigurationError(
                    f"Configured GEMINI_MODEL '{self.model}' was not found or is unavailable to this key."
                )
            if code in {408, 504}:
                return GeminiTimeoutError(f"Gemini request timed out (status {code}).")
            if code in {500, 502, 503} or "unavailable" in lower_msg or "high demand" in lower_msg or "overloaded" in lower_msg:
                return GeminiUnavailableError(
                    f"Gemini service is temporarily busy (HTTP {code or 503}). Please retry or use local fallback."
                )
            return GeminiServiceError(f"Gemini API error (status {code}): {clean_msg}")

        if "unavailable" in lower_msg or "503" in lower_msg or "high demand" in lower_msg or "overloaded" in lower_msg:
            return GeminiUnavailableError(
                "Gemini service is temporarily busy (503 UNAVAILABLE). Please retry or use local fallback."
            )

        if "api key" in lower_msg or "unauthorized" in lower_msg:
            return GeminiAuthenticationError(
                "Gemini authentication failed. Verify your GEMINI_API_KEY."
            )
        if "quota" in lower_msg or "429" in lower_msg:
            return GeminiQuotaError("Gemini quota or rate limit exceeded.")

        return GeminiServiceError(f"Unexpected Gemini error: {clean_msg}")

    def check_model_available(self) -> bool:
        """Verify whether the configured model is accessible to the configured key."""
        client = self._get_client()
        try:
            model_info = client.models.get(model=self.model)
            return model_info is not None
        except Exception as exc:
            mapped = self._map_exception(exc)
            logger.warning("Model availability check failed for '%s': %s", self.model, mapped)
            raise mapped from exc

    def _generate_with_503_fallback(
        self,
        client: Any,
        *,
        contents: str,
        config: types.GenerateContentConfig,
    ) -> Any:
        """Call Gemini and automatically retry / try lighter fallback models on transient 503 overload."""
        models_to_try: list[str] = [self.model, self.model]
        for fallback in _TRANSIENT_FALLBACK_MODELS:
            if fallback.lower() != self.model.lower():
                models_to_try.append(fallback)

        last_unavailable: GeminiUnavailableError | None = None
        for idx, model_name in enumerate(models_to_try):
            try:
                if idx > 0:
                    time.sleep(0.6)
                return client.models.generate_content(
                    model=model_name,
                    contents=contents,
                    config=config,
                )
            except Exception as exc:
                mapped = self._map_exception(exc)
                if isinstance(mapped, GeminiUnavailableError):
                    last_unavailable = mapped
                    logger.warning(
                        "Gemini model '%s' returned transient 503/unavailable; trying next fallback.",
                        model_name,
                    )
                    continue
                if idx >= 2 and isinstance(mapped, GeminiConfigurationError):
                    # Fallback model not available on this key; try remaining fallbacks
                    continue
                raise mapped from exc

        assert last_unavailable is not None
        raise last_unavailable

    def generate_text(
        self,
        prompt: str,
        system_instruction: str | None = None,
        temperature: float = 0.2,
    ) -> str:
        """Generate plain text using the configured Gemini model."""
        if not prompt or not prompt.strip():
            raise ValueError("Prompt must not be empty.")

        client = self._get_client()
        config = types.GenerateContentConfig(
            temperature=temperature,
            system_instruction=system_instruction,
        )

        try:
            logger.info("Sending text generation request to Gemini model '%s'.", self.model)
            response = self._generate_with_503_fallback(client, contents=prompt, config=config)
        except GeminiServiceError as mapped:
            logger.error("Gemini text generation failed: %s", mapped)
            raise
        except Exception as exc:
            mapped = self._map_exception(exc)
            logger.error("Gemini text generation failed: %s", mapped)
            raise mapped from exc

        text = (getattr(response, "text", None) or "").strip()
        if not text:
            raise GeminiResponseError("Gemini returned an empty text response.")
        return text

    def generate_structured(
        self,
        prompt: str,
        response_model: type[T],
        system_instruction: str | None = None,
        temperature: float = 0.1,
    ) -> T:
        """Generate and validate Pydantic-structured JSON output (max 1 retry on malformed output)."""
        if not prompt or not prompt.strip():
            raise ValueError("Prompt must not be empty.")

        client = self._get_client()
        last_error: Exception | None = None

        for attempt in range(2):
            effective_prompt = prompt
            if attempt == 1 and last_error is not None:
                effective_prompt = (
                    f"{prompt}\n\n"
                    "IMPORTANT: Your previous response could not be validated against the required JSON schema. "
                    f"Validation error: {last_error}. Return strictly valid JSON matching the schema."
                )

            config = types.GenerateContentConfig(
                temperature=temperature,
                system_instruction=system_instruction,
                response_mime_type="application/json",
                response_schema=response_model,
            )

            try:
                logger.info(
                    "Sending structured generation request (attempt %d/2, schema=%s, model=%s).",
                    attempt + 1,
                    response_model.__name__,
                    self.model,
                )
                response = self._generate_with_503_fallback(
                    client, contents=effective_prompt, config=config
                )
            except GeminiServiceError as mapped:
                logger.error("Gemini structured generation API call failed: %s", mapped)
                raise
            except Exception as exc:
                mapped = self._map_exception(exc)
                logger.error("Gemini structured generation API call failed: %s", mapped)
                raise mapped from exc

            parsed = getattr(response, "parsed", None)
            if isinstance(parsed, response_model):
                return parsed
            if isinstance(parsed, dict):
                try:
                    return response_model.model_validate(parsed)
                except ValidationError as exc:
                    last_error = exc
                    logger.warning("Structured response dict failed Pydantic validation: %s", exc)
                    continue

            raw_text = (getattr(response, "text", None) or "").strip()
            if not raw_text:
                last_error = GeminiResponseError("Gemini returned an empty structured response.")
                logger.warning("Attempt %d returned empty structured output.", attempt + 1)
                continue

            try:
                return response_model.model_validate_json(raw_text)
            except ValidationError as exc:
                last_error = exc
                logger.warning("Structured response JSON failed Pydantic validation: %s", exc)
                continue

        raise GeminiResponseError(
            f"Failed to parse valid {response_model.__name__} from Gemini after retry: {last_error}"
        )

    def test_connection(self) -> GeminiConnectionStatus:
        """Verify configuration, model access, and a minimal generation call."""
        try:
            self._ensure_configured()
            model_ok = self.check_model_available()
            reply = self.generate_text(
                prompt="Reply with the single word OK.",
                temperature=0.0,
            )
            return GeminiConnectionStatus(
                connected=True,
                model=self.model,
                model_available=model_ok,
                message="Successfully connected to Gemini API and verified model response.",
                response_preview=reply[:80],
            )
        except GeminiServiceError as exc:
            return GeminiConnectionStatus(
                connected=False,
                model=self.model or "Not configured",
                model_available=False,
                message=str(exc),
                response_preview=None,
            )


def create_gemini_service(settings: Settings | None = None) -> GeminiService:
    """Factory function returning a configured GeminiService."""
    return GeminiService(settings=settings)
