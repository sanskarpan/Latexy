"""
BYOK (Bring Your Own Key) API routes for Phase 10
Handles user API key management and multi-provider configuration
"""

from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from fastapi import Depends, HTTPException
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.errors import error_body
from ..core.logging import get_logger
from ..database.connection import get_db
from ..middleware.auth_middleware import get_current_user_required, require_admin
from ..middleware.capability_router import CapabilityRouter as APIRouter
from ..middleware.entitlements import require_feature
from ..services.api_key_service import api_key_service
from ..services.llm_provider_service import LLMRequest, multi_provider_service

logger = get_logger(__name__)

router = APIRouter(prefix="/byok", tags=["byok"])


# Pydantic models
class AddAPIKeyRequest(BaseModel):
    provider: str = Field(
        ...,
        pattern=r"^(openai|anthropic|openrouter)$",
        description="Provider name (openai, anthropic, openrouter)",
    )
    api_key: str = Field(..., min_length=1, max_length=10_000, description="API key for the provider")
    key_name: Optional[str] = Field(None, max_length=100, description="Custom name for the API key")
    validate_key: bool = Field(True, description="Whether to validate the key with the provider")


class AddAPIKeyResponse(BaseModel):
    success: bool
    message: str
    key_id: Optional[str] = None
    provider: Optional[str] = None
    validated: Optional[bool] = None
    error: Optional[str] = None
    validation_details: Optional[Dict] = None


class APIKeyInfo(BaseModel):
    id: str
    provider: str
    key_name: str
    is_active: bool
    last_validated: Optional[str]
    created_at: str
    masked_key: str


class UserAPIKeysResponse(BaseModel):
    success: bool
    api_keys: List[APIKeyInfo]
    total_count: int


class ValidateAPIKeyRequest(BaseModel):
    provider: str = Field(..., pattern=r"^(openai|anthropic|openrouter)$")
    api_key: str = Field(..., min_length=1, max_length=10_000)


class ValidateAPIKeyResponse(BaseModel):
    valid: bool
    provider: str
    capabilities: Optional[Dict] = None
    available_models: Optional[List[str]] = None
    validated_at: Optional[str] = None
    error: Optional[str] = None
    error_kind: Optional[str] = None


class ProviderInfo(BaseModel):
    name: str
    display_name: str
    capabilities: Dict[str, Any]
    available_models: List[str]
    key_format: Dict[str, str]


class SupportedProvidersResponse(BaseModel):
    success: bool
    providers: List[ProviderInfo]
    total_count: int


class TestProviderRequest(BaseModel):
    provider: str = Field(..., pattern=r"^(openai|anthropic|openrouter)$")


class TestProviderResponse(BaseModel):
    success: bool
    provider: str
    validation_details: Optional[Dict] = None
    tested_at: Optional[str] = None
    error: Optional[str] = None


class ProviderUsageStats(BaseModel):
    requests: int
    tokens: int
    cost: float
    errors: int
    last_used: Optional[str]


class UsageStatsResponse(BaseModel):
    success: bool
    usage_stats: Dict[str, ProviderUsageStats]
    total_requests: int
    total_cost: float


class GenerateWithProviderRequest(BaseModel):
    provider: str = Field(..., pattern=r"^(openai|anthropic|openrouter)$")
    messages: List[Dict[str, str]] = Field(..., min_length=1, max_length=100)
    model: str = Field(..., min_length=1, max_length=200)
    max_tokens: Optional[int] = Field(None, ge=1, le=32_768)
    temperature: float = Field(0.7, ge=0, le=2, allow_inf_nan=False)
    stream: bool = False

    @field_validator("messages")
    @classmethod
    def validate_messages(cls, messages: List[Dict[str, str]]) -> List[Dict[str, str]]:
        total_chars = 0
        for message in messages:
            if set(message) != {"role", "content"}:
                raise ValueError("Each message must contain exactly role and content")
            if message["role"] not in {"system", "user", "assistant"}:
                raise ValueError("Message role must be system, user, or assistant")
            content = message["content"]
            if not content.strip():
                raise ValueError("Message content must not be empty")
            if len(content) > 100_000:
                raise ValueError("A message exceeds the 100000 character limit")
            total_chars += len(content)
        if total_chars > 200_000:
            raise ValueError("Messages exceed the 200000 character limit")
        return messages


class GenerateWithProviderResponse(BaseModel):
    success: bool
    content: Optional[str] = None
    model: Optional[str] = None
    provider: Optional[str] = None
    usage: Optional[Dict[str, int]] = None
    cost: Optional[float] = None
    pricing_known: Optional[bool] = None
    latency: Optional[float] = None
    error: Optional[str] = None


# A rejected key is a client-input failure, never a 500. Transient provider
# outages and storage failures are server-side failures and keep their own
# typed status so the UI does not tell the user their key is invalid.
_KEY_REJECTION_KINDS = frozenset({"rejected", "format"})
_TRANSIENT_VALIDATION_KINDS = frozenset({"network", "timeout", "rate_limited"})


def _add_api_key_failure(request: AddAPIKeyRequest, result: Dict[str, Any]) -> HTTPException:
    validation_details = result.get("validation_details") or {}
    error_kind = result.get("error_kind") or validation_details.get("error_kind") or "storage"
    message = result.get("message") or result.get("error") or "Could not add the API key."
    details = {"provider": request.provider, "error_kind": error_kind}

    if error_kind in _KEY_REJECTION_KINDS:
        return HTTPException(
            status_code=422,
            detail=error_body("byok_key_rejected", message, None, details=details),
        )
    if error_kind == "unsupported_provider":
        return HTTPException(
            status_code=400,
            detail=error_body("byok_provider_unsupported", message, None, details=details),
        )
    if error_kind in _TRANSIENT_VALIDATION_KINDS:
        return HTTPException(
            status_code=503,
            detail=error_body("byok_validation_unavailable", message, None, details=details),
            headers={"Retry-After": "5"},
        )
    if validation_details:
        # The provider answered with an error we cannot classify. The key is not
        # proven invalid, so do not return a 4xx key-rejection.
        return HTTPException(
            status_code=502,
            detail=error_body("byok_validation_failed", message, None, details=details),
        )
    return HTTPException(
        status_code=500,
        detail=error_body(
            "byok_key_store_failed",
            "Failed to store the API key. Please try again.",
            None,
            details=details,
        ),
    )


# API Key Management Endpoints
@router.post(
    "/api-keys",
    response_model=AddAPIKeyResponse,
    dependencies=[Depends(require_feature("byok"))],
)
async def add_api_key(
    request: AddAPIKeyRequest,
    db: AsyncSession = Depends(get_db),
    user_id: str = Depends(get_current_user_required)
):
    """Add a new API key for a user."""
    try:
        result = await api_key_service.add_api_key(
            db=db,
            user_id=user_id,
            provider=request.provider,
            api_key=request.api_key,
            key_name=request.key_name,
            validate_key=request.validate_key
        )

        if not result.get("success"):
            raise _add_api_key_failure(request, result)

        return AddAPIKeyResponse(**result)

    except HTTPException:
        raise
    except Exception as e:
        logger.error("Error adding API key (%s)", type(e).__name__)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get(
    "/api-keys",
    response_model=UserAPIKeysResponse,
    dependencies=[Depends(require_feature("d25"))],
)
async def get_user_api_keys(
    db: AsyncSession = Depends(get_db),
    user_id: str = Depends(get_current_user_required)
):
    """Get all API keys for the current user."""
    try:
        api_keys = await api_key_service.get_user_api_keys(db, user_id)

        return UserAPIKeysResponse(
            success=True,
            api_keys=[APIKeyInfo(**key) for key in api_keys],
            total_count=len(api_keys)
        )

    except Exception as e:
        logger.error("Error getting user API keys (%s)", type(e).__name__)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.delete("/api-keys/{key_id}")
async def delete_api_key(
    key_id: str,
    db: AsyncSession = Depends(get_db),
    user_id: str = Depends(get_current_user_required)
):
    """Delete an API key."""
    try:
        result = await api_key_service.delete_api_key(db, user_id, key_id)

        if not result["success"]:
            raise HTTPException(status_code=404, detail=result["error"])

        return result

    except HTTPException:
        raise
    except Exception as e:
        logger.error("Error deleting API key (%s)", type(e).__name__)
        raise HTTPException(status_code=500, detail="Internal server error")


# Provider Management Endpoints
@router.get("/providers", response_model=SupportedProvidersResponse)
async def get_supported_providers():
    """Get list of supported providers with their capabilities."""
    try:
        providers = api_key_service.get_supported_providers()

        return SupportedProvidersResponse(
            success=True,
            providers=[ProviderInfo(**provider) for provider in providers],
            total_count=len(providers)
        )

    except Exception as e:
        logger.error("Error getting supported providers (%s)", type(e).__name__)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.post("/validate", response_model=ValidateAPIKeyResponse)
async def validate_api_key(
    request: ValidateAPIKeyRequest,
    user_id: str = Depends(get_current_user_required),
):
    """Validate an API key with its provider. Requires auth to avoid acting as an
    open key-checking oracle / provider relay for anonymous callers."""
    try:
        result = await api_key_service.validate_api_key(request.provider, request.api_key)

        return ValidateAPIKeyResponse(
            valid=result["valid"],
            provider=request.provider,
            capabilities=result.get("capabilities"),
            available_models=result.get("available_models"),
            validated_at=result.get("validated_at"),
            error=result.get("error"),
            error_kind=result.get("error_kind"),
        )

    except Exception as e:
        logger.error("Error validating API key (%s)", type(e).__name__)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.post(
    "/test/{provider}",
    response_model=TestProviderResponse,
    dependencies=[Depends(require_feature("byok"))],
)
async def test_provider_connection(
    provider: str,
    db: AsyncSession = Depends(get_db),
    user_id: str = Depends(get_current_user_required)
):
    """Test connection to a user's configured provider."""
    try:
        result = await api_key_service.test_provider_connection(db, user_id, provider)

        return TestProviderResponse(**result)

    except Exception as e:
        logger.error("Error testing provider connection (%s)", type(e).__name__)
        raise HTTPException(status_code=500, detail="Internal server error")


# Usage and Statistics Endpoints
@router.get("/usage-stats", response_model=UsageStatsResponse)
async def get_usage_stats(
    user_id: str = Depends(get_current_user_required)
):
    """Get usage statistics for user's providers."""
    try:
        stats = await api_key_service.get_provider_usage_stats(user_id)

        total_requests = sum(stat.get("requests", 0) for stat in stats.values())
        total_cost = sum(stat.get("cost", 0.0) for stat in stats.values())

        return UsageStatsResponse(
            success=True,
            usage_stats={
                provider: ProviderUsageStats(**stat_data)
                for provider, stat_data in stats.items()
            },
            total_requests=total_requests,
            total_cost=total_cost
        )

    except Exception as e:
        logger.error("Error getting usage stats (%s)", type(e).__name__)
        raise HTTPException(status_code=500, detail="Internal server error")


# LLM Generation Endpoints
@router.post(
    "/generate",
    response_model=GenerateWithProviderResponse,
    dependencies=[Depends(require_feature("byok"))],
)
async def generate_with_provider(
    request: GenerateWithProviderRequest,
    db: AsyncSession = Depends(get_db),
    user_id: str = Depends(get_current_user_required)
):
    """Generate content using a specific provider."""
    # This endpoint returns a single JSON body; true token streaming is not
    # implemented here (and providers handle the flag inconsistently), so reject
    # stream=true explicitly rather than 500-ing or silently ignoring it.
    if request.stream:
        raise HTTPException(
            status_code=400,
            detail="stream=true is not supported on this endpoint; it returns a single JSON response.",
        )
    try:
        # Load user providers
        await api_key_service.load_user_providers(db, user_id)

        # Create LLM request
        llm_request = LLMRequest(
            messages=request.messages,
            model=request.model,
            max_tokens=request.max_tokens,
            temperature=request.temperature,
            stream=request.stream,
            user_id=user_id
        )

        # Generate with specific provider
        provider_name = f"{request.provider}_{user_id}"
        response = await multi_provider_service.generate(
            llm_request,
            provider_name=provider_name,
            fallback=False
        )

        return GenerateWithProviderResponse(
            success=True,
            content=response.content,
            model=response.model,
            provider=response.provider,
            usage=response.usage,
            cost=response.cost,
            pricing_known=response.pricing_known,
            latency=response.latency
        )

    except ValueError as e:
        logger.info("BYOK provider request rejected (%s)", type(e).__name__)
        raise HTTPException(status_code=400, detail="Provider request was invalid.") from e
    except Exception as e:
        logger.error("Error generating with provider (%s)", type(e).__name__)
        return GenerateWithProviderResponse(
            success=False,
            error="Provider request failed. Please try again."
        )


# System Health and Monitoring
@router.get("/system/health")
async def get_system_health(
    _admin_id: str = Depends(require_admin),
):
    """Get health status of the multi-provider system. Admin-only: exposes
    platform-wide request volume and spend. Provider names are aggregated by
    provider TYPE so per-user identifiers are never leaked in the response."""
    try:
        provider_health = multi_provider_service.get_provider_health()
        usage_stats = multi_provider_service.get_usage_stats()

        # Aggregate by provider type ("openai_<uuid>" -> "openai") so raw
        # user-id-bearing provider names are not exposed.
        health_by_type: Dict[str, Dict[str, Any]] = {}
        for name, health in provider_health.items():
            ptype = name.split("_", 1)[0]
            bucket = health_by_type.setdefault(
                ptype, {"providers": 0, "requests": 0, "total_cost": 0.0, "degraded": 0}
            )
            bucket["providers"] += 1
            bucket["requests"] += health.get("requests", 0)
            bucket["total_cost"] += health.get("total_cost", 0.0)
            if health.get("status") != "healthy":
                bucket["degraded"] += 1

        return {
            "success": True,
            "provider_health": health_by_type,
            "total_providers": len(multi_provider_service.providers),
            "total_requests": sum(stats.get("requests", 0) for stats in usage_stats.values()),
            "total_cost": sum(stats.get("cost", 0.0) for stats in usage_stats.values()),
            "timestamp": datetime.now(timezone.utc).isoformat()
        }

    except Exception as e:
        logger.error("Error getting system health (%s)", type(e).__name__)
        raise HTTPException(status_code=500, detail="Internal server error")


# Provider Configuration Management
@router.post(
    "/load-providers",
    dependencies=[Depends(require_feature("byok"))],
)
async def load_user_providers(
    db: AsyncSession = Depends(get_db),
    user_id: str = Depends(get_current_user_required)
):
    """Load all user providers into the service."""
    try:
        await api_key_service.load_user_providers(db, user_id)

        # Get loaded providers
        user_provider_names = [
            name for name in multi_provider_service.providers.keys()
            if name.endswith(f"_{user_id}")
        ]

        return {
            "success": True,
            "message": f"Loaded {len(user_provider_names)} providers",
            "loaded_providers": [name.replace(f"_{user_id}", "") for name in user_provider_names]
        }

    except Exception as e:
        logger.error("Error loading user providers (%s)", type(e).__name__)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/models/{provider}")
async def get_provider_models(provider: str):
    """Get available models for a specific provider."""
    try:
        if provider not in api_key_service.provider_classes:
            raise HTTPException(status_code=404, detail=f"Provider {provider} not supported")

        provider_class = api_key_service.provider_classes[provider]
        temp_instance = provider_class("dummy_key")
        models = temp_instance.get_available_models()

        return {
            "success": True,
            "provider": provider,
            "models": models,
            "total_count": len(models)
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error("Error getting provider models (%s)", type(e).__name__)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/capabilities/{provider}")
async def get_provider_capabilities(provider: str):
    """Get capabilities for a specific provider."""
    try:
        if provider not in api_key_service.provider_classes:
            raise HTTPException(status_code=404, detail=f"Provider {provider} not supported")

        provider_class = api_key_service.provider_classes[provider]
        temp_instance = provider_class("dummy_key")
        capabilities = temp_instance.get_capabilities()

        return {
            "success": True,
            "provider": provider,
            "capabilities": {
                "max_context_length": capabilities.max_context_length,
                "supports_streaming": capabilities.supports_streaming,
                "supports_function_calling": capabilities.supports_function_calling,
                "supports_vision": capabilities.supports_vision,
                "cost_per_1k_input_tokens": capabilities.cost_per_1k_input_tokens,
                "cost_per_1k_output_tokens": capabilities.cost_per_1k_output_tokens,
                "rate_limit_rpm": capabilities.rate_limit_rpm,
                "rate_limit_tpm": capabilities.rate_limit_tpm,
            }
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error("Error getting provider capabilities (%s)", type(e).__name__)
        raise HTTPException(status_code=500, detail="Internal server error")
