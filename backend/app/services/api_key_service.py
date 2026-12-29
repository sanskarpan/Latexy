"""
API Key Management Service for Phase 10 - BYOK System
Handles secure storage, validation, and management of user API keys
"""

from datetime import datetime, timezone
from typing import Dict, List, Optional

from fastapi import HTTPException
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.log_sanitize import sanitize_for_log
from ..core.logging import get_logger
from ..database.models import UserAPIKey
from .encryption_service import EncryptionService
from .llm_provider_service import (
    AnthropicProvider,
    LLMProvider,
    OpenAIProvider,
    OpenRouterProvider,
    multi_provider_service,
)

logger = get_logger(__name__)


def _safe_validation_error(detail: Dict[str, str]) -> str:
    """Return a provider-independent validation message.

    SDK/provider error bodies can contain request URLs, account identifiers, or
    other sensitive diagnostics.  They are useful in server-side telemetry but
    must not be relayed through BYOK response models.
    """
    messages = {
        "format": "The API key format is invalid.",
        "rejected": "The provider rejected this API key.",
        "network": "The provider could not be reached to validate this key.",
        "unknown": "The provider validation failed unexpectedly.",
    }
    return messages.get(detail.get("kind", "unknown"), messages["unknown"])


class APIKeyEncryption:
    """
    Thin wrapper around EncryptionService for BYOK key storage.

    Delegates key-strategy to EncryptionService, which enforces a hard
    requirement for API_KEY_ENCRYPTION_KEY only in staging/production and uses a
    development-only fallback otherwise. This avoids crashing import (and thus the
    whole API) in dev/CI when the env var is unset, while keeping production strict.
    """

    def __init__(self, encryption_key: Optional[str] = None):
        self._svc = EncryptionService(encryption_key)

    def encrypt(self, api_key: str) -> str:
        """Encrypt an API key."""
        return self._svc.encrypt(api_key)

    def decrypt(self, encrypted_key: str) -> str:
        """Decrypt an API key."""
        return self._svc.decrypt(encrypted_key)


class APIKeyService:
    """Service for managing user API keys"""

    def __init__(self):
        self.encryption = APIKeyEncryption()
        self.provider_classes = {
            LLMProvider.OPENAI.value: OpenAIProvider,
            LLMProvider.ANTHROPIC.value: AnthropicProvider,
            LLMProvider.OPENROUTER.value: OpenRouterProvider,
        }

    async def add_api_key(
        self,
        db: AsyncSession,
        user_id: str,
        provider: str,
        api_key: str,
        key_name: Optional[str] = None,
        validate_key: bool = True
    ) -> Dict[str, any]:
        """Add a new API key for a user"""
        try:
            # Validate provider
            if provider not in self.provider_classes:
                return {
                    "success": False,
                    "message": "Unsupported provider.",
                    "error": f"Unsupported provider: {provider}",
                    "error_kind": "unsupported_provider",
                    "supported_providers": list(self.provider_classes.keys())
                }

            # Validate API key if requested
            if validate_key:
                validation_result = await self.validate_api_key(provider, api_key)
                if not validation_result["valid"]:
                    message = validation_result.get("error") or "The provider rejected this API key."
                    return {
                        "success": False,
                        "message": message,
                        "error": message,
                        # Promote the provider-independent kind so the route can
                        # distinguish a rejected key from a transient provider
                        # outage without inspecting provider diagnostics.
                        "error_kind": validation_result.get("error_kind", "unknown"),
                        "validation_details": validation_result
                    }

            # Check if user already has a key for this provider.
            # Use ordered .first() (not scalar_one_or_none) so a pre-existing
            # duplicate-active-row state can't raise MultipleResultsFound here.
            existing_key = await db.execute(
                select(UserAPIKey).where(
                    UserAPIKey.user_id == user_id,
                    UserAPIKey.provider == provider,
                    UserAPIKey.is_active
                ).order_by(UserAPIKey.created_at.desc())
            )
            existing = existing_key.scalars().first()

            if existing:
                # Update existing key. created_at is the key set/replaced
                # timestamp used for rotation age, so a replacement resets it.
                updated_at = datetime.now(timezone.utc)
                existing.encrypted_key = self.encryption.encrypt(api_key)
                existing.key_name = key_name or existing.key_name
                existing.last_validated = updated_at if validate_key else None
                existing.created_at = updated_at
                await db.commit()

                # Update provider in service
                await self.update_provider_in_service(user_id, provider, api_key)

                return {
                    "success": True,
                    "message": "API key updated successfully",
                    "key_id": existing.id,
                    "provider": provider,
                    "validated": validate_key
                }
            else:
                # Create new key. created_at records when the key material was
                # set and is refreshed when a key is replaced.
                created_at = datetime.now(timezone.utc)
                encrypted_key = self.encryption.encrypt(api_key)

                new_key = UserAPIKey(
                    user_id=user_id,
                    provider=provider,
                    encrypted_key=encrypted_key,
                    key_name=key_name or f"{provider.title()} API Key",
                    is_active=True,
                    last_validated=created_at if validate_key else None,
                    created_at=created_at,
                )

                db.add(new_key)
                await db.commit()
                await db.refresh(new_key)

                # Add provider to service
                await self.update_provider_in_service(user_id, provider, api_key)

                return {
                    "success": True,
                    "message": "API key added successfully",
                    "key_id": new_key.id,
                    "provider": provider,
                    "validated": validate_key
                }

        except Exception as e:
            logger.error("Error adding API key (%s)", type(e).__name__)
            await db.rollback()
            return {
                "success": False,
                "message": "Failed to add API key. Please try again.",
                "error": "Failed to add API key. Please try again.",
                # Storage/encryption failures are server errors. They must not
                # be reported as a rejected provider key (PB-D02).
                "error_kind": "storage"
            }

    async def get_user_api_keys(self, db: AsyncSession, user_id: str) -> List[Dict[str, any]]:
        """Get all API keys for a user (without decrypting them)"""
        try:
            result = await db.execute(
                select(UserAPIKey).where(
                    UserAPIKey.user_id == user_id,
                    UserAPIKey.is_active
                ).order_by(UserAPIKey.created_at.desc())
            )
            keys = result.scalars().all()

            return [
                {
                    "id": key.id,
                    "provider": key.provider,
                    "key_name": key.key_name,
                    "is_active": key.is_active,
                    "last_validated": key.last_validated.isoformat() if key.last_validated else None,
                    "created_at": key.created_at.isoformat(),
                    "masked_key": self.mask_api_key(key.provider)
                }
                for key in keys
            ]

        except Exception as e:
            logger.error("Error getting user API keys (%s)", type(e).__name__)
            return []

    async def delete_api_key(self, db: AsyncSession, user_id: str, key_id: str) -> Dict[str, any]:
        """Delete an API key"""
        try:
            result = await db.execute(
                select(UserAPIKey).where(
                    UserAPIKey.id == key_id,
                    UserAPIKey.user_id == user_id
                )
            )
            key = result.scalar_one_or_none()

            if not key:
                return {
                    "success": False,
                    "error": "API key not found"
                }

            # Remove from database
            await db.delete(key)
            await db.commit()

            # Remove provider from service
            provider_name = f"{key.provider}_{user_id}"
            multi_provider_service.remove_provider(provider_name)

            return {
                "success": True,
                "message": "API key deleted successfully",
                "provider": key.provider
            }

        except Exception as e:
            logger.error("Error deleting API key (%s)", type(e).__name__)
            await db.rollback()
            return {
                "success": False,
                "error": "Failed to delete API key. Please try again."
            }

    async def validate_api_key(self, provider: str, api_key: str) -> Dict[str, any]:
        """Validate an API key with the provider"""
        try:
            if provider not in self.provider_classes:
                return {
                    "valid": False,
                    "error": f"Unsupported provider: {provider}"
                }

            provider_class = self.provider_classes[provider]
            provider_instance = provider_class(api_key)

            is_valid = await provider_instance.validate_api_key()

            if not is_valid:
                detail = getattr(provider_instance, "last_validation_error", None) or {}
                return {
                    "valid": False,
                    "error": _safe_validation_error(detail),
                    "error_kind": detail.get("kind", "unknown"),
                }

            capabilities = provider_instance.get_capabilities()
            models = provider_instance.get_available_models()

            return {
                "valid": True,
                "provider": provider,
                "capabilities": {
                    "max_context_length": capabilities.max_context_length,
                    "supports_streaming": capabilities.supports_streaming,
                    "supports_function_calling": capabilities.supports_function_calling,
                    "cost_per_1k_input_tokens": capabilities.cost_per_1k_input_tokens,
                    "cost_per_1k_output_tokens": capabilities.cost_per_1k_output_tokens,
                },
                "available_models": models[:10],  # Limit to first 10 models
                "validated_at": datetime.now(timezone.utc).isoformat()
            }

        except Exception as e:
            logger.error("Error validating API key for %s (%s)", sanitize_for_log(provider), type(e).__name__)
            return {
                "valid": False,
                "error": "Unexpected error while validating the key — please try again in a moment.",
                "error_kind": "unknown",
            }

    async def get_user_provider(self, db: AsyncSession, user_id: str, provider: str) -> Optional[str]:
        """Get decrypted API key for a user's provider"""
        try:
            # Ordered .first() (not scalar_one_or_none) so a duplicate-active-row
            # state degrades gracefully to the newest key instead of a 500.
            result = await db.execute(
                select(UserAPIKey).where(
                    UserAPIKey.user_id == user_id,
                    UserAPIKey.provider == provider,
                    UserAPIKey.is_active
                ).order_by(UserAPIKey.created_at.desc())
            )
            key = result.scalars().first()

            if key:
                # Recheck use, not just key creation. Never return None for a
                # disabled stored key: callers may interpret None as consent
                # to spend the platform's key/quota instead.
                from ..middleware.capability_router import enforce_capabilities

                await enforce_capabilities(("d25",), user_id)
                return self.encryption.decrypt(key.encrypted_key)
            return None

        except HTTPException:
            raise
        except Exception as e:
            logger.error("Error getting user provider key (%s)", type(e).__name__)
            return None

    async def update_provider_in_service(self, user_id: str, provider: str, api_key: str):
        """Update or add provider in the multi-provider service"""
        try:
            provider_name = f"{provider}_{user_id}"
            provider_class = self.provider_classes[provider]
            provider_instance = provider_class(api_key)

            # Remove existing provider if it exists
            if provider_name in multi_provider_service.providers:
                multi_provider_service.remove_provider(provider_name)

            # Add new provider
            multi_provider_service.add_provider(provider_name, provider_instance)

            logger.info(f"Updated provider {sanitize_for_log(provider)} for user {sanitize_for_log(user_id)}")

        except Exception as e:
            logger.error("Error updating provider in service (%s)", type(e).__name__)

    async def load_user_providers(self, db: AsyncSession, user_id: str):
        """Load all active providers for a user into the service"""
        from ..middleware.capability_router import enforce_capabilities

        await enforce_capabilities(("d25",), user_id)
        try:
            result = await db.execute(
                select(UserAPIKey).where(
                    UserAPIKey.user_id == user_id,
                    UserAPIKey.is_active
                )
            )
            keys = result.scalars().all()

            for key in keys:
                try:
                    api_key = self.encryption.decrypt(key.encrypted_key)
                    await self.update_provider_in_service(user_id, key.provider, api_key)
                except Exception as e:
                    logger.error(
                        "Error loading provider %s for user %s (%s)",
                        sanitize_for_log(key.provider),
                        sanitize_for_log(user_id),
                        type(e).__name__,
                    )

            logger.info(f"Loaded {len(keys)} providers for user {sanitize_for_log(user_id)}")

        except Exception as e:
            logger.error("Error loading user providers (%s)", type(e).__name__)

    def mask_api_key(self, provider: str) -> str:
        """Return a masked version of the API key for display"""
        masks = {
            "openai": "sk-...****",
            "anthropic": "sk-ant-...****",
            "openrouter": "sk-or-...****",
            "gemini": "AI...****"
        }
        return masks.get(provider, "****...****")

    async def get_provider_usage_stats(self, user_id: str) -> Dict[str, Dict]:
        """Get usage statistics for user's providers"""
        try:
            user_providers = {}
            all_stats = multi_provider_service.get_usage_stats()

            for provider_name, stats in all_stats.items():
                if provider_name.endswith(f"_{user_id}"):
                    provider_type = provider_name.replace(f"_{user_id}", "")
                    user_providers[provider_type] = stats

            return user_providers

        except Exception as e:
            logger.error("Error getting provider usage stats (%s)", type(e).__name__)
            return {}

    async def test_provider_connection(self, db: AsyncSession, user_id: str, provider: str) -> Dict[str, any]:
        """Test connection to a user's provider"""
        try:
            api_key = await self.get_user_provider(db, user_id, provider)
            if not api_key:
                return {
                    "success": False,
                    "error": "No API key found for this provider"
                }

            validation_result = await self.validate_api_key(provider, api_key)

            if validation_result["valid"]:
                # Update last_validated timestamp
                await db.execute(
                    update(UserAPIKey).where(
                        UserAPIKey.user_id == user_id,
                        UserAPIKey.provider == provider,
                        UserAPIKey.is_active
                    ).values(last_validated=datetime.now(timezone.utc))
                )
                await db.commit()

            return {
                "success": validation_result["valid"],
                "provider": provider,
                "validation_details": validation_result,
                "tested_at": datetime.now(timezone.utc).isoformat()
            }

        except Exception as e:
            logger.error("Error testing provider connection (%s)", type(e).__name__)
            return {
                "success": False,
                "error": "Connection test failed. Please try again."
            }

    def get_supported_providers(self) -> List[Dict[str, any]]:
        """Get list of supported providers with their details"""
        providers = []

        for provider_enum in LLMProvider:
            provider_name = provider_enum.value
            if provider_name in self.provider_classes:
                provider_class = self.provider_classes[provider_name]

                # Create a temporary instance to get capabilities (without API key)
                try:
                    temp_instance = provider_class("dummy_key")
                    capabilities = temp_instance.get_capabilities()
                    models = temp_instance.get_available_models()

                    providers.append({
                        "name": provider_name,
                        "display_name": provider_name.title(),
                        "capabilities": {
                            "max_context_length": capabilities.max_context_length,
                            "supports_streaming": capabilities.supports_streaming,
                            "supports_function_calling": capabilities.supports_function_calling,
                            "supports_vision": capabilities.supports_vision,
                            "cost_per_1k_input_tokens": capabilities.cost_per_1k_input_tokens,
                            "cost_per_1k_output_tokens": capabilities.cost_per_1k_output_tokens,
                        },
                        "available_models": models,
                        "key_format": self.get_key_format_info(provider_name)
                    })
                except Exception as e:
                    logger.error(
                        "Error getting provider info for %s (%s)",
                        provider_name,
                        type(e).__name__,
                    )

        return providers

    def get_key_format_info(self, provider: str) -> Dict[str, str]:
        """Get API key format information for a provider"""
        formats = {
            "openai": {
                "prefix": "sk-",
                "length": "51 characters",
                "example": "sk-1234567890abcdef...",
                "description": "OpenAI API keys start with 'sk-' and are 51 characters long"
            },
            "anthropic": {
                "prefix": "sk-ant-",
                "length": "variable",
                "example": "sk-ant-api03-1234567890abcdef...",
                "description": "Anthropic API keys start with 'sk-ant-'"
            },
            "openrouter": {
                "prefix": "sk-or-",
                "length": "variable",
                "example": "sk-or-1234567890abcdef...",
                "description": "OpenRouter API keys start with 'sk-or-'"
            }
        }
        return formats.get(provider, {
            "prefix": "unknown",
            "length": "variable",
            "example": "Check provider documentation",
            "description": "Refer to provider documentation for key format"
        })


# Global service instance
api_key_service = APIKeyService()
