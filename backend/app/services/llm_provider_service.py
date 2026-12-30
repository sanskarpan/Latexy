"""
Multi-Provider LLM Service for Phase 10 - BYOK System
Supports multiple LLM providers with user-supplied API keys
"""

import time
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import Dict, List, Optional

import httpx
from openai import (
    APIConnectionError,
    APIStatusError,
    APITimeoutError,
    AsyncOpenAI,
    AuthenticationError,
    PermissionDeniedError,
    RateLimitError,
)

from ..core.config import settings
from ..core.log_sanitize import sanitize_for_log
from ..core.logging import get_logger
from ..core.observability import record_llm_call
from ..core.openai_origin import resolve_openai_base_url
from ..core.tracing import traced
from .llm_attempt_recording import (
    classify_exception,
    classify_fallback_reason,
    models_match,
    normalize_provider_key,
    record_llm_attempt_async_best_effort,
)
from .prompt_registry import BYOK_GENERATE

logger = get_logger(__name__)


class LLMProvider(Enum):
    """Supported LLM providers"""
    OPENAI = "openai"
    ANTHROPIC = "anthropic"
    GEMINI = "gemini"
    OPENROUTER = "openrouter"


@dataclass
class ProviderCapabilities:
    """Provider capabilities and limitations"""
    max_context_length: int
    supports_streaming: bool
    supports_function_calling: bool
    supports_vision: bool
    cost_per_1k_input_tokens: float
    cost_per_1k_output_tokens: float
    rate_limit_rpm: int  # requests per minute
    rate_limit_tpm: int  # tokens per minute


@dataclass
class LLMRequest:
    """Standardized LLM request"""
    messages: List[Dict[str, str]]
    model: str
    max_tokens: Optional[int] = None
    temperature: float = 0.7
    stream: bool = False
    functions: Optional[List[Dict]] = None
    user_id: Optional[str] = None
    provider_specific_params: Optional[Dict] = None


@dataclass
class LLMResponse:
    """Standardized LLM response"""
    content: str
    model: str
    provider: str
    usage: Dict[str, int]
    cost: float
    latency: float
    finish_reason: str
    pricing_known: bool = True
    raw_response: Optional[Dict] = None


class BaseLLMProvider(ABC):
    """Base class for all LLM providers"""

    # Per-model pricing in USD per 1K tokens as (input, output). Ordered
    # most-specific-prefix first for correct prefix matching. Overridden per
    # provider. Unknown model prices are reported as unavailable, never guessed.
    MODEL_PRICING: Dict[str, tuple] = {}

    # Expected key prefix used for a cheap client-side format check before ever
    # calling the provider. None disables the check for providers with no fixed
    # prefix convention.
    KEY_PREFIX: Optional[str] = None
    KEY_PREFIX_HINT: str = ""
    # Human-readable provider name for error messages (e.g. "OpenAI", not the
    # lowercase internal provider_name). Falls back to provider_name.title().
    DISPLAY_NAME: str = ""

    def __init__(self, api_key: str, provider_config: Optional[Dict] = None):
        self.api_key = api_key
        self.provider_config = provider_config or {}
        self.provider_name = self.__class__.__name__.lower().replace('provider', '')
        # Populated by validate_api_key() on failure so callers can surface a
        # specific, actionable reason instead of a flat "invalid key" message.
        # kind is one of: "format" (malformed before any network call),
        # "rejected" (provider reached, key/permissions denied), "network"
        # (couldn't reach the provider), "unknown" (unexpected error).
        self.last_validation_error: Optional[Dict[str, str]] = None

    def _set_validation_error(self, kind: str, message: str) -> None:
        self.last_validation_error = {"kind": kind, "message": message}

    def _check_key_format(self) -> bool:
        """Cheap client-side format check, run before any provider round-trip.

        Returns True (and leaves last_validation_error untouched) when the key
        looks plausible or no prefix convention is configured for this provider.
        """
        self.last_validation_error = None
        if self.KEY_PREFIX and not (self.api_key or "").startswith(self.KEY_PREFIX):
            display_name = self.DISPLAY_NAME or self.provider_name.title()
            self._set_validation_error(
                "format",
                f"This doesn't look like a valid {display_name} key — "
                f"{display_name} keys start with '{self.KEY_PREFIX}'. "
                f"{self.KEY_PREFIX_HINT}".strip(),
            )
            return False
        return True

    @abstractmethod
    async def generate(self, request: LLMRequest) -> LLMResponse:
        """Generate response from the LLM"""
        pass

    @abstractmethod
    async def validate_api_key(self) -> bool:
        """Validate the API key"""
        pass

    @abstractmethod
    def get_capabilities(self) -> ProviderCapabilities:
        """Get provider capabilities"""
        pass

    @abstractmethod
    def get_available_models(self) -> List[str]:
        """Get list of available models"""
        pass

    def get_model_pricing(self, model: str) -> Optional[tuple]:
        """Return (input_per_1k, output_per_1k) USD pricing for a model.

        Uses the provider's per-model table (exact then prefix match). Unknown
        models return None so telemetry cannot silently record a wrong price.
        """
        if model:
            for prefix, price in self.MODEL_PRICING.items():
                if model == prefix or model.startswith(prefix):
                    return price
        return None

    def calculate_cost(self, usage: Dict[str, int], model: str) -> float:
        """Calculate cost based on usage and the specific model used"""
        pricing = self.get_model_pricing(model)
        if pricing is None:
            logger.warning("Pricing unavailable for %s model %s", self.provider_name, model)
            return 0.0
        input_per_1k, output_per_1k = pricing
        input_tokens = usage.get('prompt_tokens', 0)
        output_tokens = usage.get('completion_tokens', 0)

        input_cost = (input_tokens / 1000) * input_per_1k
        output_cost = (output_tokens / 1000) * output_per_1k

        return input_cost + output_cost


class OpenAIProvider(BaseLLMProvider):
    """OpenAI provider implementation"""

    KEY_PREFIX = "sk-"
    KEY_PREFIX_HINT = "Copy the key again from platform.openai.com/api-keys."
    DISPLAY_NAME = "OpenAI"

    # USD per 1K tokens (input, output). Most-specific prefixes first.
    MODEL_PRICING = {
        "gpt-4o-mini": (0.00015, 0.0006),
        "gpt-4o": (0.005, 0.015),
        "gpt-4-turbo": (0.01, 0.03),
        "gpt-4": (0.03, 0.06),
        "gpt-3.5-turbo": (0.0005, 0.0015),
    }

    def __init__(self, api_key: str, provider_config: Optional[Dict] = None):
        super().__init__(api_key, provider_config)
        # A BYOK key must never inherit the platform OPENAI_BASE_URL. Only the
        # configured platform key may use that proxy.
        self.client = AsyncOpenAI(
            api_key=api_key,
            base_url=resolve_openai_base_url(api_key),
        )

    async def generate(self, request: LLMRequest) -> LLMResponse:
        start_time = time.time()

        try:
            # Prepare OpenAI-specific parameters
            params = {
                "model": request.model,
                "messages": request.messages,
                "temperature": request.temperature,
                "stream": request.stream,
            }

            if request.max_tokens:
                params["max_tokens"] = request.max_tokens

            # GPT-6 reasoning models accept only ``max_completion_tokens`` and
            # reject non-default temperatures. Older chat models are unchanged.
            # Match after any gateway provider prefix (``openai/gpt-6-luna``).
            model_family = (request.model or "").strip().lower().rsplit("/", 1)[-1]
            if model_family.startswith("gpt-6"):
                params.pop("temperature", None)
                if "max_tokens" in params:
                    params["max_completion_tokens"] = params.pop("max_tokens")

            if request.functions:
                params["functions"] = request.functions

            # Add provider-specific parameters
            if request.provider_specific_params:
                params.update(request.provider_specific_params)

            response = await self.client.chat.completions.create(**params)

            latency = time.time() - start_time

            # Extract response data
            content = response.choices[0].message.content or ""
            usage = {
                "prompt_tokens": response.usage.prompt_tokens,
                "completion_tokens": response.usage.completion_tokens,
                "total_tokens": response.usage.total_tokens,
            }

            cost = self.calculate_cost(usage, request.model)

            return LLMResponse(
                content=content,
                model=response.model,
                provider="openai",
                usage=usage,
                cost=cost,
                latency=latency,
                finish_reason=response.choices[0].finish_reason,
                pricing_known=self.get_model_pricing(request.model) is not None,
                raw_response=response.model_dump() if hasattr(response, 'model_dump') else None
            )

        except Exception as e:
            logger.error("OpenAI generation error (%s)", type(e).__name__)
            raise

    async def validate_api_key(self) -> bool:
        if not self._check_key_format():
            return False
        try:
            # Validate via the auth-only /models endpoint rather than a chat
            # completion against a hardcoded model — a key scoped to only newer
            # models (no gpt-3.5 access) is still valid.
            await self.client.models.list()
            return True
        except AuthenticationError as e:
            logger.error("OpenAI API key validation failed (auth, %s)", type(e).__name__)
            self._set_validation_error(
                "rejected",
                "OpenAI rejected this key as invalid or revoked. Generate a new key at "
                "platform.openai.com/api-keys and try again.",
            )
            return False
        except PermissionDeniedError as e:
            logger.error("OpenAI API key validation failed (permission, %s)", type(e).__name__)
            self._set_validation_error(
                "rejected",
                "This key's format is valid but OpenAI denied access — check that the key's "
                "project/organization has API access enabled.",
            )
            return False
        except RateLimitError as e:
            logger.error("OpenAI API key validation failed (rate limit, %s)", type(e).__name__)
            self._set_validation_error(
                "rejected",
                "OpenAI rate-limited the validation request for this key. Wait a moment and try again.",
            )
            return False
        except (APITimeoutError, APIConnectionError) as e:
            logger.error("OpenAI API key validation failed (network, %s)", type(e).__name__)
            self._set_validation_error(
                "network",
                "Could not reach OpenAI to validate this key — check your network connection and try again.",
            )
            return False
        except APIStatusError as e:
            # The auth-only /models endpoint can answer a malformed/revoked
            # credential with any 4xx (401 is the usual case). Classify client
            # errors as a provider rejection so BYOK validation returns a typed
            # "rejected" result instead of "unknown".
            logger.error("OpenAI API key validation failed (status %s)", e.status_code)
            if 400 <= e.status_code < 500:
                self._set_validation_error(
                    "rejected",
                    "OpenAI rejected this key as invalid, revoked, or lacking API access.",
                )
            else:
                self._set_validation_error("unknown", "OpenAI validation failed unexpectedly.")
            return False
        except Exception as e:
            logger.error("OpenAI API key validation failed (%s)", type(e).__name__)
            self._set_validation_error("unknown", "OpenAI validation failed unexpectedly.")
            return False

    def get_capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            max_context_length=128000,  # GPT-4 Turbo
            supports_streaming=True,
            supports_function_calling=True,
            supports_vision=True,
            cost_per_1k_input_tokens=0.01,  # GPT-4 Turbo pricing
            cost_per_1k_output_tokens=0.03,
            rate_limit_rpm=10000,
            rate_limit_tpm=2000000
        )

    def get_available_models(self) -> List[str]:
        # BYOK and the resume engine must advertise the same operator-priced
        # OpenAI catalog. Legacy static names are only a last-resort display
        # fallback when no prices are configured at all.
        from .resume_engine.provider import configured_models

        priced = configured_models("openai")
        if priced:
            return priced
        return [
            "gpt-4o-mini",
            "gpt-4o",
            "gpt-4-turbo",
            "gpt-4",
            "gpt-3.5-turbo",
        ]


class AnthropicProvider(BaseLLMProvider):
    """Anthropic Claude provider implementation"""

    KEY_PREFIX = "sk-ant-"
    KEY_PREFIX_HINT = "Copy the key again from console.anthropic.com/settings/keys."
    DISPLAY_NAME = "Anthropic"

    # USD per 1K tokens (input, output). Most-specific prefixes first.
    MODEL_PRICING = {
        "claude-3-5-sonnet": (0.003, 0.015),
        "claude-3-5-haiku": (0.0008, 0.004),
        "claude-3-opus": (0.015, 0.075),
        "claude-3-sonnet": (0.003, 0.015),
        "claude-3-haiku": (0.00025, 0.00125),
    }

    def __init__(self, api_key: str, provider_config: Optional[Dict] = None):
        super().__init__(api_key, provider_config)
        self.base_url = "https://api.anthropic.com/v1/messages"
        self.models_url = "https://api.anthropic.com/v1/models"
        self.headers = {
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json"
        }

    async def generate(self, request: LLMRequest) -> LLMResponse:
        start_time = time.time()

        try:
            # Convert OpenAI format to Anthropic format
            system_message = ""
            messages = []

            for msg in request.messages:
                if msg["role"] == "system":
                    system_message = msg["content"]
                else:
                    messages.append({
                        "role": msg["role"],
                        "content": msg["content"]
                    })

            params = {
                "model": request.model,
                "messages": messages,
                "max_tokens": request.max_tokens or 4096,
                "temperature": request.temperature,
            }

            if system_message:
                params["system"] = system_message

            async with httpx.AsyncClient() as client:
                response = await client.post(
                    self.base_url,
                    headers=self.headers,
                    json=params,
                    timeout=60.0
                )
                response.raise_for_status()
                data = response.json()

            latency = time.time() - start_time

            # Extract response data
            content = data["content"][0]["text"] if data.get("content") else ""
            usage = {
                "prompt_tokens": data.get("usage", {}).get("input_tokens", 0),
                "completion_tokens": data.get("usage", {}).get("output_tokens", 0),
                "total_tokens": data.get("usage", {}).get("input_tokens", 0) + data.get("usage", {}).get("output_tokens", 0),
            }

            cost = self.calculate_cost(usage, request.model)

            return LLMResponse(
                content=content,
                model=data.get("model", request.model),
                provider="anthropic",
                usage=usage,
                cost=cost,
                latency=latency,
                finish_reason=data.get("stop_reason", "stop"),
                pricing_known=self.get_model_pricing(request.model) is not None,
                raw_response=data
            )

        except Exception as e:
            logger.error("Anthropic generation error (%s)", type(e).__name__)
            raise

    async def validate_api_key(self) -> bool:
        if not self._check_key_format():
            return False
        try:
            async with httpx.AsyncClient() as client:
                response = await client.get(
                    self.models_url,
                    headers=self.headers,
                    timeout=30.0
                )

            if response.status_code == 200:
                return True

            if response.status_code == 401:
                self._set_validation_error(
                    "rejected",
                    "Anthropic rejected this key as invalid or revoked. Generate a new key at "
                    "console.anthropic.com/settings/keys and try again.",
                )
            elif response.status_code == 403:
                self._set_validation_error(
                    "rejected",
                    "This key's format is valid but Anthropic denied access — check that the key's "
                    "organization has API access enabled.",
                )
            elif response.status_code == 429:
                self._set_validation_error(
                    "rejected",
                    "Anthropic rate-limited the validation request for this key. Wait a moment and try again.",
                )
            else:
                self._set_validation_error(
                    "rejected",
                    "Anthropic rejected this key; check that it is valid and active.",
                )
            return False
        except httpx.RequestError as e:
            logger.error("Anthropic API key validation failed (network, %s)", type(e).__name__)
            self._set_validation_error(
                "network",
                "Could not reach Anthropic to validate this key — check your network connection and try again.",
            )
            return False
        except Exception as e:
            logger.error("Anthropic API key validation failed (%s)", type(e).__name__)
            self._set_validation_error("unknown", "Anthropic validation failed unexpectedly.")
            return False

    def get_capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            max_context_length=200000,  # Claude 3
            supports_streaming=True,
            supports_function_calling=False,
            supports_vision=True,
            cost_per_1k_input_tokens=0.0025,  # Claude 3 Haiku pricing
            cost_per_1k_output_tokens=0.0125,
            rate_limit_rpm=5000,
            rate_limit_tpm=1000000
        )

    def get_available_models(self) -> List[str]:
        return [
            "claude-opus-4-6",
            "claude-sonnet-4-6",
            "claude-haiku-4-5-20251001",
        ]


class OpenRouterProvider(BaseLLMProvider):
    """OpenRouter provider implementation (supports multiple models)"""

    KEY_PREFIX = "sk-or-"
    KEY_PREFIX_HINT = "Copy the key again from openrouter.ai/keys."
    DISPLAY_NAME = "OpenRouter"

    def __init__(self, api_key: str, provider_config: Optional[Dict] = None):
        super().__init__(api_key, provider_config)
        self.client = AsyncOpenAI(
            api_key=api_key,
            base_url="https://openrouter.ai/api/v1"
        )

    async def generate(self, request: LLMRequest) -> LLMResponse:
        start_time = time.time()

        try:
            params = {
                "model": request.model,
                "messages": request.messages,
                "temperature": request.temperature,
            }

            if request.max_tokens:
                params["max_tokens"] = request.max_tokens

            response = await self.client.chat.completions.create(**params)

            latency = time.time() - start_time

            content = response.choices[0].message.content or ""
            usage = {
                "prompt_tokens": response.usage.prompt_tokens,
                "completion_tokens": response.usage.completion_tokens,
                "total_tokens": response.usage.total_tokens,
            }

            cost = self.calculate_cost(usage, request.model)

            return LLMResponse(
                content=content,
                model=response.model,
                provider="openrouter",
                usage=usage,
                cost=cost,
                latency=latency,
                finish_reason=response.choices[0].finish_reason,
                pricing_known=self.get_model_pricing(request.model) is not None,
                raw_response=response.model_dump() if hasattr(response, 'model_dump') else None
            )

        except Exception as e:
            logger.error("OpenRouter generation error (%s)", type(e).__name__)
            raise

    async def validate_api_key(self) -> bool:
        if not self._check_key_format():
            return False
        try:
            # Auth-only /models check — avoids rejecting keys that lack access to
            # a specific hardcoded model.
            await self.client.models.list()
            return True
        except AuthenticationError as e:
            logger.error("OpenRouter API key validation failed (auth, %s)", type(e).__name__)
            self._set_validation_error(
                "rejected",
                "OpenRouter rejected this key as invalid or revoked. Generate a new key at "
                "openrouter.ai/keys and try again.",
            )
            return False
        except PermissionDeniedError as e:
            logger.error("OpenRouter API key validation failed (permission, %s)", type(e).__name__)
            self._set_validation_error(
                "rejected",
                "This key's format is valid but OpenRouter denied access to the requested resource.",
            )
            return False
        except RateLimitError as e:
            logger.error("OpenRouter API key validation failed (rate limit, %s)", type(e).__name__)
            self._set_validation_error(
                "rejected",
                "OpenRouter rate-limited the validation request for this key. Wait a moment and try again.",
            )
            return False
        except (APITimeoutError, APIConnectionError) as e:
            logger.error("OpenRouter API key validation failed (network, %s)", type(e).__name__)
            self._set_validation_error(
                "network",
                "Could not reach OpenRouter to validate this key — check your network connection and try again.",
            )
            return False
        except Exception as e:
            logger.error("OpenRouter API key validation failed (%s)", type(e).__name__)
            self._set_validation_error("unknown", "OpenRouter validation failed unexpectedly.")
            return False

    def get_capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            max_context_length=128000,
            supports_streaming=True,
            supports_function_calling=True,
            supports_vision=False,
            cost_per_1k_input_tokens=0.005,  # Average pricing
            cost_per_1k_output_tokens=0.015,
            rate_limit_rpm=1000,
            rate_limit_tpm=100000
        )

    def get_available_models(self) -> List[str]:
        return [
            "openai/gpt-4-turbo-preview",
            "openai/gpt-4",
            "openai/gpt-3.5-turbo",
            "anthropic/claude-3-opus",
            "anthropic/claude-3-sonnet",
            "anthropic/claude-3-haiku",
            "meta-llama/llama-2-70b-chat",
            "mistralai/mistral-7b-instruct"
        ]


class MultiProviderLLMService:
    """Main service for managing multiple LLM providers"""

    def __init__(self):
        self.providers: Dict[str, BaseLLMProvider] = {}
        self.default_provider = None
        self.usage_stats: Dict[str, Dict] = {}
        self.rate_limiters: Dict[str, Dict] = {}

    def add_provider(self, provider_name: str, provider: BaseLLMProvider, is_default: bool = False):
        """Add a provider to the service"""
        self.providers[provider_name] = provider
        if is_default or not self.default_provider:
            self.default_provider = provider_name

        # Initialize usage stats
        self.usage_stats[provider_name] = {
            "requests": 0,
            "tokens": 0,
            "cost": 0.0,
            "errors": 0,
            "last_used": None
        }

        logger.info(f"Added LLM provider: {provider_name}")

    def remove_provider(self, provider_name: str):
        """Remove a provider from the service"""
        if provider_name in self.providers:
            del self.providers[provider_name]
            # Drop stale usage/cost stats so deleted keys stop showing in
            # usage-stats / system-health totals.
            self.usage_stats.pop(provider_name, None)
            if self.default_provider == provider_name:
                self.default_provider = next(iter(self.providers.keys())) if self.providers else None
            logger.info(f"Removed LLM provider: {provider_name}")

    def get_provider(self, provider_name: Optional[str] = None) -> BaseLLMProvider:
        """Get a specific provider or the default one"""
        if not provider_name:
            provider_name = self.default_provider

        if not provider_name or provider_name not in self.providers:
            raise ValueError(f"Provider {provider_name} not found")

        return self.providers[provider_name]

    async def generate(self, request: LLMRequest, provider_name: Optional[str] = None, fallback: bool = False) -> LLMResponse:
        """Generate response with optional fallback to other providers.

        Fallback is OFF by default and, when enabled, is scoped to the SAME user's
        providers only (names ending in ``_{request.user_id}``). This prevents
        serving/billing a request on another tenant's API key or the platform key.
        Every primary/fallback attempt is recorded as aggregate-only telemetry
        using the provider TYPE (never the user-id-bearing provider key).
        """
        provider_name = provider_name or self.default_provider

        if not provider_name:
            raise ValueError("No provider specified and no default provider set")

        requested_provider = normalize_provider_key(provider_name)
        requested_model = request.model
        feature = getattr(request, "feature", None) or "byok_generate"
        plan = getattr(request, "plan", None) or "byok"
        run_id = getattr(request, "run_id", None)

        async def _record(
            *,
            provider_type: str,
            model: str,
            status: str,
            latency_ms: float,
            fallback_reason: str = "none",
            retry_reason: Optional[str] = None,
            error_class: Optional[str] = None,
            exc: Optional[BaseException] = None,
            response: Optional[LLMResponse] = None,
        ) -> None:
            usage = response.usage if response is not None and isinstance(response.usage, dict) else {}
            prompt_tokens = usage.get("prompt_tokens")
            completion_tokens = usage.get("completion_tokens")
            cost_usd = None
            if response is not None and getattr(response, "pricing_known", True):
                cost_usd = response.cost
            await record_llm_attempt_async_best_effort(
                provider=provider_type,
                model=model,
                feature=feature,
                plan=plan,
                run_id=run_id,
                attempt_number=1,
                status=status,
                retry_reason=retry_reason,
                error_class=error_class,
                latency_ms=latency_ms,
                exc=exc,
                requested_provider=requested_provider,
                requested_model=requested_model,
                fallback_reason=fallback_reason,
                prompt_id=BYOK_GENERATE.prompt_id,
                prompt_version=BYOK_GENERATE.prompt_version,
                input_tokens=prompt_tokens if isinstance(prompt_tokens, int) and not isinstance(prompt_tokens, bool) else None,
                output_tokens=completion_tokens if isinstance(completion_tokens, int) and not isinstance(completion_tokens, bool) else None,
                cost_usd=cost_usd,
            )

        attempt_started = time.perf_counter()
        try:
            provider = self.get_provider(provider_name)
            with traced("llm.provider_call", provider=provider.provider_name, model=request.model):
                response = await provider.generate(request)

            # Update usage stats
            self.update_usage_stats(provider_name, response)
            actual_provider = normalize_provider_key(provider_name)
            actual_model = getattr(response, "model", None) or requested_model
            fallback_reason = (
                "model_override"
                if actual_provider != requested_provider
                or not models_match(actual_model, requested_model)
                else "none"
            )
            await _record(
                provider_type=actual_provider,
                model=actual_model,
                status="success",
                latency_ms=(time.perf_counter() - attempt_started) * 1000,
                fallback_reason=fallback_reason,
                response=response,
            )
            return response

        except Exception as e:
            primary_failure_reason = classify_fallback_reason(e)
            failure_status, failure_class, failure_retry_reason = classify_exception(e)
            await _record(
                provider_type=requested_provider,
                model=requested_model,
                status=failure_status,
                latency_ms=(time.perf_counter() - attempt_started) * 1000,
                fallback_reason="none",
                retry_reason=failure_retry_reason,
                error_class=failure_class,
                exc=e,
            )
            logger.error("Error with provider %s (%s)", sanitize_for_log(provider_name), type(e).__name__)

            # Update error stats
            if provider_name in self.usage_stats:
                self.usage_stats[provider_name]["errors"] += 1

            # Try fallback if enabled — but ONLY to the same user's other providers,
            # never to a different tenant's key or the shared platform key.
            if fallback and request.user_id:
                suffix = f"_{request.user_id}"
                for fallback_provider in self.providers.keys():
                    if fallback_provider != provider_name and fallback_provider.endswith(suffix):
                        fallback_started = time.perf_counter()
                        fallback_type = normalize_provider_key(fallback_provider)
                        try:
                            logger.info(f"Falling back to provider: {sanitize_for_log(fallback_provider)}")
                            provider = self.get_provider(fallback_provider)
                            response = await provider.generate(request)
                            self.update_usage_stats(fallback_provider, response)
                            await _record(
                                provider_type=fallback_type,
                                model=getattr(response, "model", None) or requested_model,
                                status="success",
                                latency_ms=(time.perf_counter() - fallback_started) * 1000,
                                fallback_reason=primary_failure_reason,
                                response=response,
                            )
                            return response
                        except Exception as fallback_error:
                            logger.error(
                                "Fallback provider %s also failed (%s)",
                                sanitize_for_log(fallback_provider),
                                type(fallback_error).__name__,
                            )
                            fallback_status, fallback_class, fallback_retry_reason = classify_exception(fallback_error)
                            await _record(
                                provider_type=fallback_type,
                                model=requested_model,
                                status=fallback_status,
                                latency_ms=(time.perf_counter() - fallback_started) * 1000,
                                fallback_reason=primary_failure_reason,
                                retry_reason=fallback_retry_reason,
                                error_class=fallback_class,
                                exc=fallback_error,
                            )
                            continue

            # If all providers failed, raise the original error
            raise e

    def update_usage_stats(self, provider_name: str, response: LLMResponse):
        """Update usage statistics for a provider"""
        if provider_name in self.usage_stats:
            stats = self.usage_stats[provider_name]
            stats["requests"] += 1
            stats["tokens"] += response.usage.get("total_tokens", 0)
            stats["cost"] += response.cost
            stats["last_used"] = datetime.now().isoformat()

        # Single central point where every successful multi-provider call's tokens
        # and cost are known. This BYOK path is distinct from llm_worker /
        # llm_service (which record their own calls), so recording here does not
        # double-count. Label by provider TYPE + model (never per-key name).
        record_llm_call(
            response.provider,
            response.model,
            "success",
            total_seconds=response.latency,
            provider_call_seconds=response.latency,
            prompt_tokens=response.usage.get("prompt_tokens") or None,
            completion_tokens=response.usage.get("completion_tokens") or None,
            total_tokens=response.usage.get("total_tokens") or None,
            cost_usd=response.cost or None,
        )

    async def validate_provider(self, provider_name: str) -> bool:
        """Validate a provider's API key"""
        try:
            provider = self.get_provider(provider_name)
            return await provider.validate_api_key()
        except Exception as e:
            logger.error("Provider validation failed for %s (%s)", provider_name, type(e).__name__)
            return False

    def get_provider_capabilities(self, provider_name: str) -> ProviderCapabilities:
        """Get capabilities for a specific provider"""
        provider = self.get_provider(provider_name)
        return provider.get_capabilities()

    def get_available_models(self, provider_name: str) -> List[str]:
        """Get available models for a specific provider"""
        provider = self.get_provider(provider_name)
        return provider.get_available_models()

    def get_usage_stats(self) -> Dict[str, Dict]:
        """Get usage statistics for all providers"""
        return self.usage_stats.copy()

    def get_provider_health(self) -> Dict[str, Dict]:
        """Get health status for all providers"""
        health = {}
        for provider_name in self.providers.keys():
            stats = self.usage_stats.get(provider_name, {})
            health[provider_name] = {
                "status": "healthy" if stats.get("errors", 0) < 5 else "degraded",
                "requests": stats.get("requests", 0),
                "error_rate": stats.get("errors", 0) / max(stats.get("requests", 1), 1),
                "last_used": stats.get("last_used"),
                "total_cost": stats.get("cost", 0.0)
            }
        return health


# Global service instance
multi_provider_service = MultiProviderLLMService()

# Initialize default provider if available
if settings.OPENAI_API_KEY:
    multi_provider_service.add_provider(
        "openai_default",
        OpenAIProvider(settings.OPENAI_API_KEY),
        is_default=True
    )
