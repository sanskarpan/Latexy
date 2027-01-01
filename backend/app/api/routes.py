"""
API routes for the application.
"""

import asyncio
import hashlib
import json
from pathlib import Path
from typing import Literal, Optional
from uuid import uuid4

from fastapi import Depends, File, Form, Header, HTTPException, Query, Request, UploadFile
from fastapi.params import Depends as DependsParam
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.config import resolve_plan_family, settings
from ..core.log_sanitize import sanitize_for_log
from ..core.logging import get_logger
from ..core.modal_dispatch import submit_async
from ..core.observability import metrics_content_type, metrics_payload
from ..core.redis import redis_manager as _redis_manager
from ..core.serve_identity import deployment_target, redis_binding_fingerprint, serving_revision
from ..core.telemetry_metadata import validate_metadata
from ..database.connection import get_async_db_session, get_db
from ..database.models import Compilation, JobFinalization, Resume, User
from ..middleware.auth_middleware import get_current_user_optional
from ..middleware.auth_middleware import get_current_user_required as _require_user
from ..middleware.capability_router import CapabilityRouter as APIRouter
from ..middleware.capability_router import enforce_capabilities
from ..middleware.entitlements import require_feature
from ..models.llm_schemas import OptimizationRequest, OptimizationResponse
from ..models.schemas import CompilationResponse, HealthResponse, LogsResponse
from ..services.entitlement_service import ReadSessionScope, entitlement_service
from ..services.feature_flag_service import feature_flag_service
from ..services.latex_compiler import latex_compiler
from ..services.latex_service import latex_service
from ..services.llm_service import llm_service
from ..services.payment_service import payment_service
from ..services.posthog_service import posthog_service
from ..services.redis_capacity_service import redis_capacity_service
from ..services.trial_service import TRIAL_LIMIT as _TRIAL_LIMIT
from ..services.trial_service import get_trial_limit_for_user, trial_service
from ..utils.bounded_io import (
    MAX_COMPILED_PDF_BYTES,
    MAX_SYNCTEX_COMPRESSED_BYTES,
    MAX_SYNCTEX_DECOMPRESSED_BYTES,
    BoundedReadError,
    decode_base64_bounded,
    read_file_bounded,
    read_gzip_file_bounded,
    read_text_file_bounded,
)
from ..utils.file_utils import get_job_files, read_upload_capped, validate_file_upload, validate_job_id
from .job_metadata import parse_ownership_metadata

logger = get_logger(__name__)

router = APIRouter()

# Include job management routes
from .job_routes import _resolve_user_plan
from .job_routes import router as job_router

router.include_router(job_router)

# Include WebSocket routes (no prefix — endpoint is /ws/jobs)
from .ws_routes import ws_router

router.include_router(ws_router)

# Include ATS scoring routes
from .ats_routes import router as ats_router

router.include_router(ats_router)

# Include BYOK routes
from .byok_routes import router as byok_router

router.include_router(byok_router)

# Include Analytics routes
from .analytics_routes import router as analytics_router

router.include_router(analytics_router)

from .signup_funnel_routes import router as signup_funnel_router

router.include_router(signup_funnel_router)

# First-party consent choices and aggregate consent/replay coverage reporting.
from .consent_analytics_routes import admin_router as admin_consent_analytics_router
from .consent_analytics_routes import router as consent_analytics_router

router.include_router(consent_analytics_router)
router.include_router(admin_consent_analytics_router)

# First-party product feedback intake, admin triage inbox and CSV export.
from .product_feedback_routes import admin_router as admin_product_feedback_router
from .product_feedback_routes import router as product_feedback_router

router.include_router(product_feedback_router)
router.include_router(admin_product_feedback_router)

# Consent-covered feature-flag exposure capture and aggregate outcome joins.
from .admin_flag_exposure_routes import admin_router as admin_flag_exposure_router
from .admin_flag_exposure_routes import router as flag_exposure_router

router.include_router(flag_exposure_router)
router.include_router(admin_flag_exposure_router)

# Pre-registered A/B experiments: consent-covered first-party assignment and
# aggregate-only admin results (issue #2158).
from .admin_experiment_routes import admin_router as admin_experiment_router
from .admin_experiment_routes import router as experiment_assignment_router

router.include_router(experiment_assignment_router)
router.include_router(admin_experiment_router)

# Consent-gated in-app NPS/CSAT surveys and aggregate-only admin results
# (issue #2159).
from .survey_routes import admin_router as admin_survey_router
from .survey_routes import router as survey_router

router.include_router(survey_router)
router.include_router(admin_survey_router)

# Admin PostHog surveys/experiments proxy and consent-gated first-party
# exposure/completion samples (issue #2167).
from .admin_posthog_controls_routes import admin_router as admin_posthog_controls_router
from .admin_posthog_controls_routes import router as posthog_controls_router

router.include_router(posthog_controls_router)
router.include_router(admin_posthog_controls_router)

# Privacy-safe editor mode, auto-compile and SyncTeX usage (issue #2077).
from .editor_mode_telemetry_routes import router as editor_mode_telemetry_router

router.include_router(editor_mode_telemetry_router)

# Onboarding step completion and drop-off reporting. Kept in a dedicated module
# so ingestion can never reach document models or free-form event metadata.
from .onboarding_analytics_routes import admin_router as admin_onboarding_analytics_router
from .onboarding_analytics_routes import router as onboarding_analytics_router

router.include_router(onboarding_analytics_router)
router.include_router(admin_onboarding_analytics_router)

# UI localization usage, missing-key/fallback errors and aggregate reporting (#2150).
from .localization_analytics_routes import admin_router as admin_localization_analytics_router
from .localization_analytics_routes import router as localization_analytics_router

router.include_router(localization_analytics_router)
router.include_router(admin_localization_analytics_router)

# First-party UTM/referrer capture and aggregate growth reporting. Kept in a
# dedicated module so the public capture path cannot reach document models.
from .traffic_source_routes import admin_router as admin_traffic_source_router
from .traffic_source_routes import router as traffic_source_router

router.include_router(traffic_source_router)
router.include_router(admin_traffic_source_router)

# Consented trial -> account -> subscription linkage and cohort reporting.
from .trial_attribution_routes import admin_router as admin_trial_attribution_router
from .trial_attribution_routes import router as trial_attribution_router

router.include_router(trial_attribution_router)
router.include_router(admin_trial_attribution_router)

# Campaign cost ledger, audited corrections, bounded import and first-touch ROI.
from .campaign_cost_routes import router as campaign_cost_router

router.include_router(campaign_cost_router)

# Include Resume routes
from .pdf_import_routes import router as pdf_import_router

router.include_router(pdf_import_router)

from .resume_routes import router as resume_router

router.include_router(resume_router)

from .resume_engine_routes import public_router as resume_engine_public_router
from .resume_engine_routes import router as resume_engine_router

router.include_router(resume_engine_router)
router.include_router(resume_engine_public_router)

from .render_artifact_routes import router as render_artifact_router

router.include_router(render_artifact_router)

# Immutable per-element history (B52). Kept separate from the document editor
# routes so history writes cannot accidentally mutate the resume text.
from .element_version_routes import router as element_version_router

router.include_router(element_version_router)

# Server-authoritative suggesting-mode decisions. Proposal awareness remains
# ephemeral, but accepted document mutations are serialized and persisted here.
from .suggestion_routes import router as suggestion_router

router.include_router(suggestion_router)

# Include Format detection routes
from .format_routes import router as format_router

router.include_router(format_router)

# Include Export routes
from .document_delivery_routes import router as document_delivery_router
from .export_routes import router as export_router
from .google_drive_routes import router as google_drive_router

router.include_router(document_delivery_router)
router.include_router(export_router)
router.include_router(google_drive_router)

# Include Template routes
from .template_analytics_routes import router as template_analytics_router
from .template_routes import router as template_router

router.include_router(template_router)
router.include_router(template_analytics_router)

# Include Cover Letter routes
from .cover_letter_routes import router as cover_letter_router

router.include_router(cover_letter_router)

# Include AI tool routes
from .ai_routes import router as ai_router

router.include_router(ai_router)

# Include Reference (BibTeX) routes
from .reference_routes import router as reference_router

router.include_router(reference_router)

# Include Admin routes (feature flags + public config)
from .admin_abuse_routes import router as admin_abuse_router
from .admin_academic_funnel_routes import router as admin_academic_funnel_router
from .admin_access_review_routes import router as admin_access_review_router
from .admin_activity_routes import router as admin_activity_router
from .admin_ai_credential_mix_routes import router as admin_ai_credential_mix_router
from .admin_ai_fallbacks_routes import router as admin_ai_fallbacks_router
from .admin_ai_latency_retry_routes import router as admin_ai_latency_retry_router
from .admin_ai_prompt_versions_routes import router as admin_ai_prompt_versions_router
from .admin_alert_routes import router as admin_alert_router
from .admin_approval_routes import router as admin_approval_router
from .admin_artifact_lifecycle_routes import router as admin_artifact_lifecycle_router
from .admin_ats_coverage_routes import router as admin_ats_coverage_router
from .admin_ats_score_routes import router as admin_ats_score_router
from .admin_billing_reconciliation_routes import router as admin_billing_reconciliation_router
from .admin_billing_revenue_breakdown_routes import router as admin_billing_revenue_breakdown_router
from .admin_career_adoption_routes import router as admin_career_adoption_router
from .admin_changelog_routes import router as admin_changelog_router
from .admin_checkout_funnel_routes import router as admin_checkout_funnel_router
from .admin_cohort_routes import admin_router as admin_cohort_router
from .admin_cohort_routes import router as cohort_evaluation_router
from .admin_collaboration_routes import router as admin_collaboration_router
from .admin_compile_error_routes import router as admin_compile_error_router
from .admin_content_library_routes import router as admin_content_library_router
from .admin_control_routes import router as admin_control_router
from .admin_credential_health_routes import router as admin_credential_health_router
from .admin_daily_metrics_routes import router as admin_daily_metrics_router
from .admin_document_complexity_routes import router as admin_document_complexity_router
from .admin_dunning_routes import router as admin_dunning_router
from .admin_editor_mode_routes import router as admin_editor_mode_router
from .admin_email_health_routes import router as admin_email_health_router
from .admin_error_routes import router as admin_error_router
from .admin_export_routes import router as admin_export_router
from .admin_feature_adoption_routes import router as admin_feature_adoption_router
from .admin_feature_requests_routes import router as admin_feature_requests_router
from .admin_gdpr_routes import router as admin_gdpr_router
from .admin_hogql_routes import router as admin_hogql_router
from .admin_incident_routes import router as admin_incident_router
from .admin_integration_routes import router as admin_integration_router
from .admin_linter_routes import router as admin_linter_router
from .admin_operations_routes import router as admin_operations_router
from .admin_optimization_acceptance_routes import router as admin_optimization_acceptance_router
from .admin_path_analysis_routes import router as admin_path_analysis_router
from .admin_pdf_accessibility_routes import router as admin_pdf_accessibility_router
from .admin_plan_health_routes import router as admin_plan_health_router
from .admin_power_churn_routes import router as admin_power_churn_router
from .admin_privacy_breakdown_routes import router as admin_privacy_breakdown_router
from .admin_rate_limit_routes import router as admin_rate_limit_router
from .admin_referral_analytics_routes import router as admin_referral_analytics_router
from .admin_release_routes import router as admin_release_router
from .admin_retention_routes import router as admin_retention_router
from .admin_revenue_lifecycle_routes import router as admin_revenue_lifecycle_router
from .admin_routes import router as admin_router
from .admin_saved_views_routes import router as admin_saved_views_router
from .admin_search_console_routes import router as admin_search_console_router
from .admin_stuck_job_routes import router as admin_stuck_job_router
from .admin_subscription_routes import router as admin_subscription_router
from .admin_support_action_routes import router as admin_support_action_router
from .admin_surface_usage_routes import router as admin_surface_usage_router
from .admin_synthetic_checks_routes import router as admin_synthetic_checks_router
from .admin_team_seat_routes import router as admin_team_seat_router
from .admin_template_health_routes import router as admin_template_health_router
from .admin_template_performance_routes import router as admin_template_performance_router
from .admin_tenant_branding_routes import router as admin_tenant_branding_router
from .admin_tenant_routes import router as admin_tenant_router
from .admin_trial_health_routes import router as admin_trial_health_router
from .admin_user_notes_routes import router as admin_user_notes_router
from .admin_view_as_routes import router as admin_view_as_router
from .feature_requests_routes import router as feature_requests_router
from .landing_conversion_routes import router as landing_conversion_router

router.include_router(admin_router)
router.include_router(admin_control_router)
router.include_router(admin_cohort_router)
router.include_router(cohort_evaluation_router)
router.include_router(admin_approval_router)
router.include_router(admin_abuse_router)
router.include_router(admin_activity_router)
router.include_router(admin_access_review_router)
router.include_router(admin_ai_latency_retry_router)
router.include_router(admin_ai_fallbacks_router)
router.include_router(admin_ai_prompt_versions_router)
router.include_router(admin_ai_credential_mix_router)
router.include_router(admin_feature_adoption_router)
router.include_router(admin_billing_reconciliation_router)
router.include_router(admin_billing_revenue_breakdown_router)
router.include_router(admin_academic_funnel_router)
router.include_router(admin_career_adoption_router)
router.include_router(admin_changelog_router)
router.include_router(admin_checkout_funnel_router)
router.include_router(admin_collaboration_router)
router.include_router(admin_compile_error_router)
router.include_router(admin_credential_health_router)
router.include_router(admin_error_router)
router.include_router(admin_document_complexity_router)
router.include_router(admin_daily_metrics_router)
router.include_router(admin_content_library_router)
router.include_router(admin_operations_router)
router.include_router(admin_artifact_lifecycle_router)
router.include_router(admin_retention_router)
router.include_router(admin_optimization_acceptance_router)
router.include_router(admin_path_analysis_router)
router.include_router(admin_pdf_accessibility_router)
router.include_router(admin_hogql_router)
router.include_router(admin_ats_score_router)
router.include_router(admin_ats_coverage_router)
router.include_router(admin_plan_health_router)
router.include_router(admin_incident_router)
router.include_router(admin_linter_router)
router.include_router(admin_stuck_job_router)
router.include_router(admin_alert_router)
router.include_router(landing_conversion_router)
router.include_router(admin_privacy_breakdown_router)
router.include_router(admin_revenue_lifecycle_router)
router.include_router(admin_saved_views_router)
router.include_router(admin_search_console_router)
router.include_router(admin_feature_requests_router)
router.include_router(feature_requests_router)
router.include_router(admin_subscription_router)
router.include_router(admin_support_action_router)
router.include_router(admin_surface_usage_router)
router.include_router(admin_power_churn_router)
router.include_router(admin_synthetic_checks_router)
router.include_router(admin_user_notes_router)
router.include_router(admin_team_seat_router)
router.include_router(admin_tenant_branding_router)
router.include_router(admin_tenant_router)
router.include_router(admin_dunning_router)
router.include_router(admin_editor_mode_router)
router.include_router(admin_integration_router)
router.include_router(admin_template_performance_router)
router.include_router(admin_template_health_router)
router.include_router(admin_gdpr_router)
router.include_router(admin_email_health_router)
router.include_router(admin_export_router)
router.include_router(admin_trial_health_router)
router.include_router(admin_view_as_router)
router.include_router(admin_referral_analytics_router)
router.include_router(admin_rate_limit_router)
router.include_router(admin_release_router)

# Signed deploy-event ingestion hook. Like provider webhooks this is outside
# the browser admin surface; its HMAC signature is the authentication boundary.
from .deploy_event_routes import router as deploy_event_router

router.include_router(deploy_event_router)

# Signed Resend delivery/bounce/complaint evidence. Kept outside the admin
# surface: the provider must reach it without an account session, and the Svix
# signature is the authentication boundary.
from .email_webhook_routes import router as email_webhook_router

router.include_router(email_webhook_router)

# Signed synthetic-check ingestion. HMAC authentication is the boundary; the
# endpoint deliberately has no update/delete operations.
from .synthetic_check_routes import router as synthetic_check_router

router.include_router(synthetic_check_router)

# Data-subject GDPR rights are intentionally outside the admin capability
# surface: an account must be able to export or delete itself regardless of
# plan, feature flags or support status.
from .account_gdpr_routes import router as account_gdpr_router

router.include_router(account_gdpr_router)

# Account-scoped analytics opt-out propagation outbox (issue #2172).
from .account_privacy_routes import router as account_privacy_router

router.include_router(account_privacy_router)

# Counsel-only legal case holds and single-use case exports. Kept outside the
# admin capability surface: admins cannot read or mutate counsel holds/exports
# and legal accounts are denied product capabilities because "legal" is absent
# from CAPABILITY_ROLES.
from .legal_routes import router as legal_router

router.include_router(legal_router)

# Include Job Application Tracker routes
from .application_signal_routes import router as application_signal_router
from .email_status_routes import router as email_status_router
from .employer_outcome_routes import router as employer_outcome_router
from .outreach_routes import router as outreach_router
from .referral_routes import router as referral_router
from .tracker_outcome_routes import router as tracker_outcome_router
from .tracker_routes import router as tracker_router
from .tracker_workflow_routes import router as tracker_workflow_router

router.include_router(tracker_router)
router.include_router(tracker_workflow_router)
router.include_router(tracker_outcome_router)
router.include_router(application_signal_router)
router.include_router(employer_outcome_router)
router.include_router(email_status_router)
router.include_router(outreach_router)
router.include_router(referral_router)

# Include Interview Prep routes
from .interview_routes import resume_interview_router
from .interview_routes import router as interview_router

router.include_router(interview_router)
router.include_router(resume_interview_router)

# Include Settings routes (notification preferences — Feature 19)
from .settings_routes import router as settings_router

router.include_router(settings_router)

# Include Job Board URL Scraper routes (Feature 33)
from .scraper_routes import router as scraper_router

router.include_router(scraper_router)

# Include GitHub integration routes (Feature 37)
from .github_routes import router as github_router

router.include_router(github_router)

# Include external-source import routes (Feature 1 Phase 2 — URL project ingest)
from .sources_routes import router as sources_router

router.include_router(sources_router)

# Include Zotero integration routes (Feature 42)
from .zotero_routes import router as zotero_router

router.include_router(zotero_router)

# Include Mendeley integration routes (Feature 42)
from .mendeley_routes import router as mendeley_router

router.include_router(mendeley_router)

# Include Team Workspace routes (Feature 66)
from .workspace_routes import router as workspace_router

router.include_router(workspace_router)

# Include Resume Comment routes (Feature 74)
from .comment_routes import router as comment_router

router.include_router(comment_router)

# Anonymous peer/mentor review comments (B51d / #1392)
from .review_routes import router as review_router

router.include_router(review_router)

# Include Dropbox sync routes (Feature 77)
from .dropbox_routes import router as dropbox_router

router.include_router(dropbox_router)

# Private DigiLocker India identity verification pilot (#1343)
from .digilocker_routes import router as digilocker_router

router.include_router(digilocker_router)

# Include Portfolio routes (Feature 67)
from .portfolio_routes import router as portfolio_router

router.include_router(portfolio_router)

# Consent-gated public portfolio capture and aggregate admin reporting (issue #2082).
from .admin_share_portfolio_routes import router as admin_share_portfolio_router
from .portfolio_analytics_routes import router as portfolio_analytics_router

router.include_router(portfolio_analytics_router)
router.include_router(admin_share_portfolio_router)

# Include Career Path routes (Feature 80)
from .career_routes import admin_router as career_admin_router
from .career_routes import router as career_router

router.include_router(career_router)
router.include_router(career_admin_router)

# Include Snippet Marketplace routes (Feature 82)
from .snippet_routes import admin_router as snippet_admin_router
from .snippet_routes import router as snippet_router

router.include_router(snippet_router)
router.include_router(snippet_admin_router)

# Include Keyboard Macro routes (Feature 83)
from .macro_routes import router as macro_router

router.include_router(macro_router)

# Include Developer API routes (Feature 21)
from .developer_routes import router as developer_router
from .public_api_routes import router as public_api_router

router.include_router(developer_router)
router.include_router(public_api_router)

# Include Tenant admin routes (Feature 85)
from .tenant_routes import router as tenant_router

router.include_router(tenant_router)

# Include tenant billing/seat utilization routes (read-only + audited CTA)
from .tenant_billing_routes import router as tenant_billing_router

router.include_router(tenant_billing_router)

# Include Team billing seat routes (Feature 32)
from .team_routes import router as team_router

router.include_router(team_router)

# Include One-Click Application routes (Feature 87)
from .application_routes import router as application_router
from .error_telemetry_routes import router as error_telemetry_router
from .linter_telemetry_routes import router as linter_telemetry_router
from .telemetry_routes import router as telemetry_router

router.include_router(application_router)
router.include_router(telemetry_router)
router.include_router(error_telemetry_router)
router.include_router(linter_telemetry_router)

# Include per-change accept/reject review routes (Feature 2 / P0)
from .optimize_routes import router as optimize_review_router

router.include_router(optimize_review_router)


def _check_cors_origins_on_startup() -> None:
    """CONFIG-002: Warn if CORS origins include localhost in a production-like environment."""
    if settings.is_production_like():
        localhost_origins = [o for o in (settings.CORS_ORIGINS or []) if "localhost" in o]
        if localhost_origins:
            logger.warning(
                "CORS_ORIGINS contains localhost entries — ensure this is intentional for production (entries: %s)",
                localhost_origins,
            )


class MeResponse(BaseModel):
    id: str
    email: str
    plan: str
    role: str = "user"
    # Account-synced UI preferences (onboarding completion, theme). Cross-device,
    # so a user isn't re-onboarded / reset to light on a new browser.
    preferences: dict = Field(default_factory=dict)


class UserPreferencesUpdate(BaseModel):
    has_onboarded: Optional[bool] = None
    theme: Optional[str] = None  # 'light' | 'dark'
    spell_dictionary: Optional[list[str]] = Field(default=None, max_length=500)

    @field_validator("spell_dictionary")
    @classmethod
    def validate_spell_dictionary(cls, words: Optional[list[str]]) -> Optional[list[str]]:
        if words is None:
            return None
        normalized: list[str] = []
        seen: set[str] = set()
        for raw in words:
            word = raw.strip().lower()
            if not word or len(word) > 64 or any(char.isspace() or ord(char) < 32 for char in word):
                raise ValueError("dictionary words must be 1-64 non-whitespace characters")
            if word not in seen:
                seen.add(word)
                normalized.append(word)
        return normalized


def _user_preferences(user: User) -> dict:
    return dict((user.user_metadata or {}).get("preferences") or {})


@router.get("/me", response_model=MeResponse)
async def get_me(
    db: AsyncSession = Depends(get_db),
    user_id: str = Depends(_require_user),
):
    """Return the authenticated user's id, email, subscription plan, and prefs."""
    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()
    if user is None:
        raise HTTPException(status_code=404, detail="User not found")
    return MeResponse(
        id=user.id,
        email=user.email,
        plan=user.subscription_plan,
        role=user.role,
        preferences=_user_preferences(user),
    )


@router.patch("/me/preferences", response_model=MeResponse)
async def update_me_preferences(
    body: UserPreferencesUpdate,
    db: AsyncSession = Depends(get_db),
    user_id: str = Depends(_require_user),
):
    """Merge account-synced UI preferences into the user's metadata."""
    if body.theme is not None and body.theme not in ("light", "dark"):
        raise HTTPException(status_code=422, detail="theme must be 'light' or 'dark'")

    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()
    if user is None:
        raise HTTPException(status_code=404, detail="User not found")

    # JSONB columns need a fresh object assigned for SQLAlchemy to detect the change.
    meta = dict(user.user_metadata or {})
    prefs = dict(meta.get("preferences") or {})
    if body.has_onboarded is not None:
        prefs["has_onboarded"] = body.has_onboarded
    if body.theme is not None:
        prefs["theme"] = body.theme
    if body.spell_dictionary is not None:
        stored_dictionary = prefs.get("spell_dictionary")
        existing_words = {
            word.strip().lower()
            for word in stored_dictionary
            if isinstance(word, str) and word.strip()
        } if isinstance(stored_dictionary, list) else set()
        requested_words = set(body.spell_dictionary)
        # The dictionary belongs to c16, but OFF should not strand existing
        # account data: idempotent syncs and removals remain available. Check
        # the authenticated owner's current capability only before admitting
        # a genuinely new word, before any preference state is persisted.
        if requested_words - existing_words:
            await enforce_capabilities(("c16",), user.id)
        prefs["spell_dictionary"] = body.spell_dictionary
    meta["preferences"] = prefs
    user.user_metadata = meta
    await db.commit()

    return MeResponse(
        id=user.id,
        email=user.email,
        plan=user.subscription_plan,
        role=user.role,
        preferences=prefs,
    )


@router.get("/config/entitlements")
async def get_entitlements_for_user(
    db: AsyncSession = Depends(get_db),
    user_id: Optional[str] = Depends(get_current_user_optional),
    include_quotas: bool = Query(default=True),
) -> dict:
    """Return the effective per-feature allow map for the current user.

    Anonymous callers get the free-plan family map. Drives frontend gating.
    Authenticated callers also get their monthly quota usage so the UI can show
    how much of the plan's allowance is left before it hits a 402.
    """
    read_scope = ReadSessionScope() if user_id else None
    try:
        if read_scope is not None:
            snapshot = await entitlement_service.effective_snapshot(
                user_id, db, session=read_scope,
            )
        else:
            snapshot = await entitlement_service.effective_snapshot(user_id, db)
        if not snapshot["available"]:
            raise HTTPException(status_code=503, detail="Feature availability is temporarily unavailable. Your saved data remains accessible.")
        payload: dict = {
            "features": snapshot["features"],
            # Effective identity properties for analytics person segmentation. The
            # family is the stable free/basic/pro/byok/team bucket; the concrete SKU
            # is included only when the caller is authenticated.
            "plan": snapshot.get("plan_family") or "free",
            "plan_family": snapshot.get("plan_family") or "free",
        }
        if user_id:
            payload["plan_sku"] = snapshot.get("plan")
        if user_id and include_quotas:
            plan_state = snapshot.get("quota_plan_state") or snapshot.get("effective_plan_state")
            if plan_state is not None and read_scope is not None:
                payload["quotas"] = await entitlement_service.quota_snapshot(
                    user_id,
                    plan_state.effective_plan or "free",
                    effective_plan_state=plan_state,
                    session=read_scope,
                )
            else:
                payload["quotas"] = await entitlement_service.quota_snapshot(
                    user_id, await _resolve_user_plan(db, user_id)
                )
        return payload
    finally:
        if read_scope is not None:
            await read_scope.close()


@router.get("/health", response_model=HealthResponse)
async def health_check():
    """Health check endpoint."""
    import os

    # On Modal, LaTeX runs in a separate worker container — report as available
    latex_available = (
        True if os.environ.get("DEPLOY_TARGET") == "modal"
        else await asyncio.to_thread(latex_compiler.is_available)
    )
    llm_service.is_available()

    # OBS-001: probe DB and Redis connectivity
    db_status = "ok"
    redis_status = "ok"
    redis_cache_status = "ok"

    try:
        from sqlalchemy import text

        async with get_async_db_session() as session:
            await session.execute(text("SELECT 1"))
    except Exception as exc:
        logger.warning("Health check: database unavailable (%s)", type(exc).__name__)
        db_status = "unavailable"

    try:
        rc = _redis_manager.redis_client
        if rc is not None:
            await rc.ping()
        else:
            redis_status = "unavailable"
    except Exception as exc:
        logger.warning("Health check: redis unavailable (%s)", type(exc).__name__)
        redis_status = "unavailable"

    try:
        cache = _redis_manager.redis_cache_client
        if cache is not None:
            await cache.ping()
        else:
            redis_cache_status = "unavailable"
    except Exception as exc:
        logger.warning("Health check: cache Redis unavailable (%s)", type(exc).__name__)
        redis_cache_status = "unavailable"

    capacity = await redis_capacity_service.snapshot()

    # Object storage was the one backing service left unprobed, so this endpoint
    # answered "healthy" while every template thumbnail and preview PDF returned
    # 502 Storage unavailable in production — 0 of 147 served. Run it in a thread:
    # boto3 is synchronous and would otherwise block the event loop for up to the
    # client's 5s connect timeout.
    storage_status = "ok"
    try:
        from app.services import storage_service

        ok, detail = await asyncio.to_thread(storage_service.probe)
        if not ok:
            logger.warning("Health check: object storage unavailable (%s)", detail)
            storage_status = "unavailable"
    except Exception as exc:
        logger.warning("Health check: object storage probe failed (%s)", type(exc).__name__)
        storage_status = "unavailable"

    # Consider service healthy if LaTeX is available AND every backing service is up.
    # Unavailability degrades status but does not change the HTTP status code, so
    # availability probes that only check for 200 keep working.
    if (
        not latex_available
        or db_status != "ok"
        or redis_status != "ok"
        or redis_cache_status != "ok"
        or storage_status != "ok"
        or capacity.status in {"critical", "exhausted", "misconfigured"}
    ):
        status = "degraded"
    else:
        status = "healthy"

    return HealthResponse(
        status=status,
        version=settings.APP_VERSION,
        latex_available=latex_available,
        database=db_status,
        redis=redis_status,
        redis_cache=redis_cache_status,
        redis_capacity=capacity.public_dict(),
        storage=storage_status,
        commit_sha=serving_revision(),
        redis_binding_fingerprint=redis_binding_fingerprint(),
        deployment_target=deployment_target(),
        tagged_pdf_available=bool(getattr(settings, "PDF_ACCESSIBILITY_TAGGED_PDF_ENABLED", False)),
    )


@router.get("/livez", include_in_schema=False)
async def livez():
    """Liveness probe — always 200 if the process is running (no dependency checks)."""
    return {"status": "alive"}


@router.get("/readyz", include_in_schema=False)
async def readyz():
    """Readiness probe — 503 when a critical dependency (DB/Redis) is down.

    Orchestrators gate traffic on this; unlike /health it returns a non-200
    status when the service cannot serve requests.
    """
    from fastapi.responses import JSONResponse

    checks = {"database": "ok", "redis": "ok", "redis_cache": "ok"}
    try:
        from sqlalchemy import text

        async with get_async_db_session() as session:
            await session.execute(text("SELECT 1"))
    except Exception:
        checks["database"] = "unavailable"
    try:
        rc = _redis_manager.redis_client
        if rc is not None:
            await rc.ping()
        else:
            checks["redis"] = "unavailable"
    except Exception:
        checks["redis"] = "unavailable"
    try:
        cache = _redis_manager.redis_cache_client
        if cache is not None:
            await cache.ping()
        else:
            checks["redis_cache"] = "unavailable"
    except Exception:
        checks["redis_cache"] = "unavailable"
    ready = all(v == "ok" for v in checks.values())
    return JSONResponse(
        status_code=200 if ready else 503,
        content={"status": "ready" if ready else "not_ready", "checks": checks},
    )


@router.get("/metrics", include_in_schema=False)
async def metrics():
    """Prometheus scrape endpoint for backend metrics."""
    # Refresh authoritative provider-capacity gauges on the scrape path. The
    # service caches this management-API call, so scraping never amplifies
    # Upstash traffic or exposes management credentials.
    await redis_capacity_service.snapshot()
    # Sample live DB connection-pool saturation at scrape time.
    try:
        from ..core.observability import set_db_pool_stats
        from ..database.connection import engine as _engine

        pool = _engine.pool
        set_db_pool_stats(
            size=getattr(pool, "size", lambda: 0)(),
            checked_out=getattr(pool, "checkedout", lambda: 0)(),
            overflow=getattr(pool, "overflow", lambda: 0)(),
        )
    except Exception:
        pass
    return Response(content=metrics_payload(), media_type=metrics_content_type())


@router.post("/compile", response_model=CompilationResponse)
async def compile_latex_endpoint(
    latex_content: Optional[str] = Form(None),
    file: Optional[UploadFile] = File(None),
    user_id: str = Depends(_require_user),
    db: AsyncSession = Depends(get_db),
):
    """Compile LaTeX content to PDF.

    Authenticated only, and charged against the plan's monthly compilation
    allowance. Anonymous/trial compiles must use /public/compile, which enforces
    the device trial limit and rate limiting; this endpoint must never be an
    open, unmetered pdflatex execution path.
    """

    quota_ticket = None
    try:
        # Get LaTeX content from either form data or file upload
        if file:
            validate_file_upload(file)
            content = await read_upload_capped(file)
            latex_content = content.decode("utf-8")

        elif latex_content:
            pass  # Use provided content
        else:
            raise HTTPException(status_code=400, detail="Either latex_content or file must be provided")

        # Validate LaTeX content
        if not latex_service.validate_latex_content(latex_content):
            raise HTTPException(
                status_code=400,
                detail="Invalid LaTeX content. Must contain \\documentclass, \\begin{document}, and \\end{document}",
            )

        # Charge the allowance only once the input is known to be compilable.
        resolved_plan = await _resolve_user_plan(db, user_id)
        quota_ticket = await entitlement_service.enforce_quota(
            "compilations",
            user_id=user_id,
            plan=resolved_plan,
        )

        # Compile LaTeX
        result = await latex_service.compile_latex(latex_content)
        await _record_direct_compile_job_owner(result.job_id, user_id)

        if not result.success:
            await entitlement_service.refund_quota(quota_ticket)

        # The direct endpoint is metered before compiling, so it must also
        # produce the same durable evidence as the queued path: exactly one
        # Compilation row and one compile usage event per job.
        await _record_direct_compile(
            db,
            user_id=user_id,
            plan=resolved_plan,
            result=result,
        )

        # Schedule cleanup after retention period only if compilation was successful
        if result.success:
            job_dir = settings.TEMP_DIR / result.job_id
            latex_service.schedule_temp_cleanup(job_dir, settings.PDF_RETENTION_TIME)

        return result

    except HTTPException:
        raise
    except Exception as e:
        if quota_ticket is not None:
            await entitlement_service.refund_quota(quota_ticket)
        logger.error("Unexpected error in compile endpoint (%s)", type(e).__name__)
        raise HTTPException(status_code=500, detail="Internal server error")


async def _inspect_direct_compile_accessibility(result) -> Optional[dict]:
    """Inspect the synchronous compile's retained PDF and return bounded metadata."""

    from ..services.render_engine.tool_identity import compiler_version_from_log_file

    job_dir = Path(settings.TEMP_DIR) / str(getattr(result, "job_id", ""))
    pdf_bytes = None
    try:
        pdf_path = job_dir / "resume.pdf"
        if pdf_path.is_file():
            pdf_bytes = read_file_bounded(pdf_path, MAX_COMPILED_PDF_BYTES)
    except (BoundedReadError, OSError, ValueError):
        pdf_bytes = None
    compiler_version = compiler_version_from_log_file(job_dir / "resume.log")
    engine_fingerprint = None
    try:
        from ..services.render_engine.backend import effective_renderer_fingerprint

        engine_fingerprint = effective_renderer_fingerprint("pdflatex")
    except Exception:
        engine_fingerprint = None
    from ..services.render_engine.quality import inspect_pdf_accessibility

    return await asyncio.to_thread(
        inspect_pdf_accessibility,
        pdf_bytes,
        compiler="pdflatex",
        compiler_version=compiler_version,
        engine_fingerprint=engine_fingerprint,
    )


async def _record_direct_compile(
    db: AsyncSession,
    *,
    user_id: str,
    plan: Optional[str],
    result,
) -> None:
    """Persist the direct compile's Compilation row and usage event once.

    A database/analytics failure must never fail an already-successful compile,
    but it is logged so the metric gap is visible to operators. The row is
    keyed by the unique ``job_id``, so retries cannot duplicate it; the event is
    idempotent on ``compile:<job_id>:<status>``.
    """
    status = "completed" if bool(getattr(result, "success", False)) else "failed"
    compilation_time = getattr(result, "compilation_time", None)
    pdf_size = getattr(result, "pdf_size", None)
    accessibility = None
    if status == "completed":
        try:
            accessibility = await _inspect_direct_compile_accessibility(result)
        except Exception:
            accessibility = None
    try:
        row = (
            await db.execute(
                select(Compilation)
                .where(Compilation.job_id == result.job_id)
                .limit(1)
            )
        ).scalar_one_or_none()
        if row is None:
            row = Compilation(
                user_id=user_id,
                job_id=result.job_id,
                status=status,
                compilation_time=compilation_time,
                pdf_size=pdf_size,
                plan_family=resolve_plan_family(plan),
                compiler="pdflatex",
                pdf_accessibility=accessibility,
            )
            db.add(row)
        else:
            row.status = status
            row.user_id = row.user_id or user_id
            if compilation_time is not None:
                row.compilation_time = compilation_time
            if pdf_size is not None:
                row.pdf_size = pdf_size
            row.plan_family = row.plan_family or resolve_plan_family(plan)
            row.compiler = row.compiler or "pdflatex"
            if accessibility is not None:
                row.pdf_accessibility = accessibility
        await db.commit()
    except Exception as exc:
        try:
            await db.rollback()
        except Exception:
            pass
        logger.error(
            "Direct compile row persistence failed (%s)", type(exc).__name__
        )

    try:
        from ..services.analytics_service import analytics_service

        await analytics_service.track_compilation_event(
            db=db,
            user_id=user_id,
            device_fingerprint=None,
            compilation_id=result.job_id,
            status=status,
            compilation_time=compilation_time,
        )
    except Exception as exc:
        logger.error(
            "Direct compile usage event failed (%s)", type(exc).__name__
        )


async def _assert_job_download_access(job_id: str, user_id: Optional[str]) -> None:
    """Enforce ownership before serving a compiled PDF/SyncTeX (contains PII).

    Owned jobs (meta.user_id set) are only accessible to their owner; anonymous/
    trial jobs (explicitly represented by ``user_id: null``) remain downloadable
    by job_id. Ownership metadata is security-critical: a cache outage or missing
    metadata must never turn the local fallback into an unauthenticated file
    server.
    """
    from ..core.redis import get_redis_client

    try:
        r = await get_redis_client()
        meta_raw = await r.get(f"latexy:job:{job_id}:meta")
    except Exception as exc:  # pragma: no cover - redis transient
        logger.warning("Ownership metadata unavailable for job %s: %s", sanitize_for_log(job_id), type(exc).__name__)
        raise HTTPException(status_code=503, detail="Job ownership could not be verified") from exc
    if not meta_raw:
        raise HTTPException(status_code=404, detail="Job not found")
    try:
        metadata = parse_ownership_metadata(meta_raw, job_id)
        job_owner = metadata["user_id"]
    except (TypeError, ValueError, AttributeError) as exc:
        logger.warning("Invalid ownership metadata for job %s", sanitize_for_log(job_id))
        raise HTTPException(status_code=503, detail="Job ownership could not be verified") from exc
    if job_owner is not None and job_owner != user_id:
        raise HTTPException(status_code=403, detail="Access denied")


# Only these durable job families create a user-owned Compilation row.  In
# particular, an optimization-only finalization must never be made into a PDF
# download merely because a row happens to contain a path-like value.
_DURABLE_PDF_JOB_TYPES = frozenset({"latex_compilation", "auto_fit", "combined"})


async def _query_owned_durable_pdf(
    db: AsyncSession,
    *,
    job_id: str,
    user_id: Optional[str],
) -> dict[str, object]:
    """Find the immutable PDF pointer for one authenticated owner.

    This is deliberately narrower than the generic terminal-result recovery
    helper: a PDF requires an unexpired completed typed finalization *and* its
    exact user-owned completed Compilation relationship.  No row is created,
    refreshed, or inferred from nullable ownership fields here.
    """
    if not user_id:
        raise HTTPException(status_code=404, detail="PDF not found")

    try:
        result = await db.execute(
            select(JobFinalization, Compilation)
            .join(Compilation, Compilation.id == JobFinalization.compilation_id)
            .where(
                JobFinalization.job_id == job_id,
                JobFinalization.user_id == user_id,
                JobFinalization.job_type.in_(_DURABLE_PDF_JOB_TYPES),
                JobFinalization.state == "completed",
                JobFinalization.expires_at > func.clock_timestamp(),
                Compilation.job_id == job_id,
                Compilation.user_id == user_id,
                Compilation.status == "completed",
                Compilation.artifact_accepted.is_(True),
                JobFinalization.resume_id.is_not_distinct_from(Compilation.resume_id),
            )
        )
        pair = result.first()
    except Exception as exc:
        logger.warning(
            "Durable PDF lookup failed for job %s (%s)", sanitize_for_log(job_id), type(exc).__name__
        )
        raise HTTPException(status_code=503, detail="PDF ownership could not be verified") from exc

    if pair is None:
        raise HTTPException(status_code=404, detail="PDF not found")

    finalization, compilation = pair
    if (
        finalization.job_id != job_id
        or finalization.user_id != user_id
        or finalization.job_type not in _DURABLE_PDF_JOB_TYPES
        or finalization.state != "completed"
        or finalization.compilation_id != compilation.id
        or finalization.resume_id != compilation.resume_id
        or compilation.job_id != job_id
        or compilation.user_id != user_id
        or compilation.status != "completed"
        or getattr(compilation, "artifact_accepted", True) is not True
    ):
        raise HTTPException(status_code=404, detail="PDF not found")
    # Both rows must point at the same immutable object.  A path from either
    # row alone is not enough to establish that it belongs to this completed
    # compilation.
    if not finalization.pdf_path or finalization.pdf_path != compilation.pdf_path:
        raise HTTPException(status_code=404, detail="PDF not found")
    if isinstance((getattr(finalization, "result_payload", None) or {}).get("artifact"), dict):
        # New content-addressed paths are bound by a canonical private manifest,
        # not by relaxing the legacy compilation key check below.
        from ..core.redis import get_redis_client
        from .render_artifact_routes import _durable_fence, load_manifest

        redis = await get_redis_client()
        manifest = await load_manifest(db, redis, job_id, user_id, None)
        await _durable_fence(db, redis, manifest, user_id, export=True)
        return {"render_manifest": manifest, "render_user_id": user_id}
    try:
        from ..services.storage_service import compilation_pdf_key

        expected_path = compilation_pdf_key(job_id, finalization.owner_token)
    except (TypeError, ValueError):
        raise HTTPException(status_code=404, detail="PDF not found") from None
    if finalization.pdf_path != expected_path:
        raise HTTPException(status_code=404, detail="PDF not found")

    finalization_size = finalization.pdf_size
    compilation_size = compilation.pdf_size
    for persisted_size in (finalization_size, compilation_size):
        if persisted_size is not None and (
            not isinstance(persisted_size, int) or isinstance(persisted_size, bool) or persisted_size < 0
        ):
            raise HTTPException(status_code=404, detail="PDF not found")
    if (
        finalization_size is not None
        and compilation_size is not None
        and finalization_size != compilation_size
    ):
        raise HTTPException(status_code=404, detail="PDF not found")

    expected_size = finalization_size if finalization_size is not None else compilation_size
    if expected_size is not None and expected_size > MAX_COMPILED_PDF_BYTES:
        raise HTTPException(status_code=413, detail="Compiled PDF is too large")

    expected_hash = finalization.pdf_sha256
    if expected_hash is not None and (
        not isinstance(expected_hash, str) or len(expected_hash) != 64
    ):
        raise HTTPException(status_code=404, detail="PDF not found")
    return {
        "pdf_path": finalization.pdf_path,
        "pdf_size": expected_size,
        "pdf_sha256": expected_hash,
    }


async def _lookup_owned_durable_pdf(
    db: object,
    *,
    job_id: str,
    user_id: Optional[str],
) -> dict[str, object]:
    """Use the injected DB when available, preserving direct-call compatibility."""
    if db is not None and not isinstance(db, DependsParam):
        return await _query_owned_durable_pdf(db, job_id=job_id, user_id=user_id)  # type: ignore[arg-type]
    try:
        async with get_async_db_session() as session:
            return await _query_owned_durable_pdf(session, job_id=job_id, user_id=user_id)
    except HTTPException:
        raise
    except Exception as exc:
        logger.warning(
            "Durable PDF session unavailable for job %s (%s)", sanitize_for_log(job_id), type(exc).__name__
        )
        raise HTTPException(status_code=503, detail="PDF ownership could not be verified") from exc


async def _legacy_download_transport_allowed(job_id: str, db: object) -> bool:
    """Permit transient bytes only when no durable job authority exists.

    Durable rows remain authoritative while pending, committing, expired, or
    otherwise ineligible for recovery. Raw cache/local bytes cannot bypass an
    accepted-artifact decision, and database failures fail closed.
    """
    from ..services.job_result_recovery import has_durable_job_record

    try:
        if db is not None and not isinstance(db, DependsParam):
            return not await has_durable_job_record(db, job_id=job_id)
        async with get_async_db_session() as session:
            return not await has_durable_job_record(session, job_id=job_id)
    except Exception as exc:
        logger.warning("Durable download authority lookup unavailable (%s)", type(exc).__name__)
        raise HTTPException(status_code=503, detail="PDF ownership could not be verified") from exc


async def _serve_durable_pdf(artifact: dict[str, object], job_id: str) -> Response:
    """Download and integrity-check one already-authorized durable PDF."""
    from ..services import storage_service

    if artifact.get("render_manifest") is not None:
        from .render_artifact_routes import serve_artifact

        async with get_async_db_session() as session:
            return await serve_artifact(session, job_id, artifact["render_user_id"], None, export=True)

    try:
        pdf_bytes = await asyncio.to_thread(
            storage_service.download_bytes,
            str(artifact["pdf_path"]),
            max_bytes=MAX_COMPILED_PDF_BYTES,
        )
    except storage_service.StorageObjectTooLarge:
        raise HTTPException(status_code=413, detail="Compiled PDF is too large") from None
    except Exception as exc:
        logger.warning("Durable PDF storage lookup failed for job %s (%s)", sanitize_for_log(job_id), type(exc).__name__)
        raise HTTPException(status_code=503, detail="PDF storage is temporarily unavailable") from exc

    if pdf_bytes is None:
        raise HTTPException(status_code=404, detail="PDF not found")
    if not isinstance(pdf_bytes, bytes):
        raise HTTPException(status_code=404, detail="PDF not found")
    if len(pdf_bytes) > MAX_COMPILED_PDF_BYTES:
        raise HTTPException(status_code=413, detail="Compiled PDF is too large")
    if not pdf_bytes.startswith(b"%PDF-"):
        raise HTTPException(status_code=404, detail="PDF not found")

    expected_size = artifact.get("pdf_size")
    if expected_size is not None and len(pdf_bytes) != expected_size:
        raise HTTPException(status_code=404, detail="PDF not found")
    expected_hash = artifact.get("pdf_sha256")
    if expected_hash is not None and hashlib.sha256(pdf_bytes).hexdigest() != expected_hash:
        raise HTTPException(status_code=404, detail="PDF not found")

    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="resume_{job_id[:8]}.pdf"'},
    )


async def _record_direct_compile_job_owner(job_id: str, user_id: Optional[str]) -> None:
    """Persist ownership metadata for the synchronous compiler paths.

    The queued compiler writes this metadata before dispatch.  The legacy
    synchronous endpoints do not go through that queue, but their local PDFs
    still flow through the same download/log/synctex routes.
    """
    from ..core.redis import get_redis_client

    try:
        r = await get_redis_client()
        await r.set(
            f"latexy:job:{job_id}:meta",
            json.dumps({"job_id": job_id, "user_id": user_id}),
            ex=max(1, settings.PDF_RETENTION_TIME),
        )
    except Exception as exc:  # pragma: no cover - cache transient
        logger.warning("Could not persist ownership metadata for job %s: %s", job_id, type(exc).__name__)


@router.get("/download/{job_id}")
async def download_pdf(
    job_id: str,
    user_id: Optional[str] = Depends(get_current_user_optional),
    db: Optional[AsyncSession] = Depends(get_db),
    fingerprint: Optional[str] = Header(None, alias="X-Device-Fingerprint"),
):
    """Download compiled PDF."""
    from ..core.redis import get_redis_client

    validate_job_id(job_id)
    durable_artifact: Optional[dict[str, object]] = None
    metadata_verified = False
    try:
        await _assert_job_download_access(job_id, user_id)
        metadata_verified = True
    except HTTPException as access_error:
        # A missing Redis metadata key is the only ownership result that may
        # enter durable recovery, and only an authenticated caller may do so.
        # Preserve the existing 403/503 behavior for mismatches, malformed
        # metadata, and Redis outages.
        if access_error.status_code != 404 or not user_id:
            raise
        durable_artifact = await _lookup_owned_durable_pdf(
            db, job_id=job_id, user_id=user_id
        )
        # With no ownership metadata, the DB-verified immutable artifact is
        # the authority.  Do not let an unrelated/stale Redis or local copy
        # override its integrity checks.
        return await _serve_durable_pdf(durable_artifact, job_id)

    r = await get_redis_client()
    if await r.get(f"latexy:job:{job_id}:artifact"):
        from .render_artifact_routes import serve_artifact

        fp = fingerprint if isinstance(fingerprint, str) else None
        if db is not None and not isinstance(db, DependsParam):
            return await serve_artifact(db, job_id, user_id, fp, export=True)
        async with get_async_db_session() as session:
            return await serve_artifact(session, job_id, user_id, fp, export=True)

    # Keep durable finalizations authoritative even when the compact Redis
    # manifest has expired. Only the DB-verified accepted PDF may be served.
    if not await _legacy_download_transport_allowed(job_id, db):
        if not user_id:
            raise HTTPException(status_code=404, detail="PDF not found")
        durable_artifact = await _lookup_owned_durable_pdf(db, job_id=job_id, user_id=user_id)
        return await _serve_durable_pdf(durable_artifact, job_id)

    # Primary path: PDF bytes cached in Redis (works in serverless/multi-container envs).
    try:
        r = await get_redis_client()
        pdf_b64 = await r.get(f"latexy:job:{job_id}:pdf")
        if pdf_b64:
            pdf_bytes = decode_base64_bounded(pdf_b64, MAX_COMPILED_PDF_BYTES)
            return Response(
                content=pdf_bytes,
                media_type="application/pdf",
                headers={"Content-Disposition": f'attachment; filename="resume_{job_id[:8]}.pdf"'},
            )
    except BoundedReadError:
        raise HTTPException(status_code=413, detail="Compiled PDF is too large")
    except Exception as e:
        logger.warning("Redis PDF lookup failed for job %s (%s)", sanitize_for_log(job_id), type(e).__name__)

    # Fallback: local filesystem (works in single-process / Docker dev deployments).
    job_dir, pdf_file, _ = get_job_files(job_id)
    if pdf_file.exists():
        if pdf_file.stat().st_size > MAX_COMPILED_PDF_BYTES:
            raise HTTPException(status_code=413, detail="Compiled PDF is too large")
        try:
            return FileResponse(path=pdf_file, media_type="application/pdf", filename=f"resume_{job_id[:8]}.pdf")
        except Exception as e:
            logger.error("Error serving PDF for job %s (%s)", sanitize_for_log(job_id), type(e).__name__)
            raise HTTPException(status_code=500, detail="Error serving PDF file")

    # When Redis metadata was valid but both transient artifact paths are gone,
    # consult the same narrow durable record.  Anonymous jobs and metadata-less
    # unauthenticated calls never reach this branch.
    if durable_artifact is None and metadata_verified and user_id:
        durable_artifact = await _lookup_owned_durable_pdf(
            db, job_id=job_id, user_id=user_id
        )
    if durable_artifact is not None:
        return await _serve_durable_pdf(durable_artifact, job_id)

    raise HTTPException(
        status_code=404, detail="PDF not found. Job may have failed or files may have been cleaned up."
    )


@router.get("/download/{job_id}/synctex")
async def download_synctex(
    job_id: str,
    user_id: Optional[str] = Depends(get_current_user_optional),
    db: Optional[AsyncSession] = Depends(get_db),
    fingerprint: Optional[str] = Header(None, alias="X-Device-Fingerprint"),
):
    """Serve decompressed SyncTeX data for bidirectional editor↔PDF sync."""
    from fastapi.responses import Response

    from ..core.redis import get_redis_client

    validate_job_id(job_id)
    r = await get_redis_client()
    if await r.get(f"latexy:job:{job_id}:artifact"):
        from .render_artifact_routes import serve_artifact

        fp = fingerprint if isinstance(fingerprint, str) else None
        if db is not None and not isinstance(db, DependsParam):
            return await serve_artifact(db, job_id, user_id, fp, kind="synctex")
        async with get_async_db_session() as session:
            return await serve_artifact(session, job_id, user_id, fp, kind="synctex")
    await _assert_job_download_access(job_id, user_id)

    # Recover a durable accepted manifest if possible, but never fall through
    # to raw transient SyncTeX bytes for a job with durable authority.
    if not await _legacy_download_transport_allowed(job_id, db):
        if not user_id:
            raise HTTPException(status_code=404, detail="SyncTeX data not found")
        from .render_artifact_routes import serve_artifact

        fp = fingerprint if isinstance(fingerprint, str) else None
        if db is not None and not isinstance(db, DependsParam):
            return await serve_artifact(db, job_id, user_id, fp, kind="synctex")
        async with get_async_db_session() as session:
            return await serve_artifact(session, job_id, user_id, fp, kind="synctex")

    # Primary: SyncTeX text cached in Redis by the worker (the on-disk job_dir is
    # rmtree'd immediately after compilation, so the filesystem copy no longer exists
    # in the Celery/Modal deployment).
    try:
        r = await get_redis_client()
        synctex_cached = await r.get(f"latexy:job:{job_id}:synctex")
        if synctex_cached:
            return Response(content=synctex_cached, media_type="text/plain")
    except Exception as e:
        logger.warning("Redis synctex lookup failed for job %s (%s)", sanitize_for_log(job_id), type(e).__name__)

    # Fallback: local filesystem (single-process / Docker dev deployments).
    job_dir, _, _ = get_job_files(job_id)
    synctex_gz = job_dir / "resume.synctex.gz"
    synctex_plain = job_dir / "resume.synctex"

    try:
        if synctex_gz.exists():
            content = read_gzip_file_bounded(
                synctex_gz,
                max_compressed_bytes=MAX_SYNCTEX_COMPRESSED_BYTES,
                max_decompressed_bytes=MAX_SYNCTEX_DECOMPRESSED_BYTES,
            ).decode("utf-8", errors="replace")
        elif synctex_plain.exists():
            content = read_file_bounded(
                synctex_plain, MAX_SYNCTEX_DECOMPRESSED_BYTES
            ).decode("utf-8", errors="replace")
        else:
            raise HTTPException(status_code=404, detail="SyncTeX data not found")
        return Response(content=content, media_type="text/plain")
    except HTTPException:
        raise
    except BoundedReadError:
        raise HTTPException(status_code=413, detail="SyncTeX data is too large")
    except Exception as e:
        logger.error("Error serving synctex for job %s (%s)", sanitize_for_log(job_id), type(e).__name__)
        raise HTTPException(status_code=500, detail="Error serving SyncTeX file")


@router.get("/logs/{job_id}", response_model=LogsResponse)
async def get_compilation_logs(
    job_id: str,
    user_id: Optional[str] = Depends(get_current_user_optional),
):
    """Get compilation logs for debugging."""
    from ..core.redis import get_redis_client

    validate_job_id(job_id)
    # Logs can contain absolute paths and resume content — enforce ownership.
    await _assert_job_download_access(job_id, user_id)

    # Primary: Redis cache (works in serverless/multi-container envs).
    try:
        r = await get_redis_client()
        log_text = await r.get(f"latexy:job:{job_id}:log")
        if log_text:
            return LogsResponse(job_id=job_id, logs=log_text)
    except Exception as e:
        logger.warning("Redis log lookup failed for job %s (%s)", sanitize_for_log(job_id), type(e).__name__)

    # Fallback: local filesystem (Docker / single-process dev).
    _, _, log_file = get_job_files(job_id)
    if not log_file.exists():
        raise HTTPException(status_code=404, detail="Log file not found")

    try:
        log_content = read_text_file_bounded(log_file)
        return LogsResponse(job_id=job_id, logs=log_content)
    except Exception as e:
        logger.error("Error reading logs for job %s (%s)", sanitize_for_log(job_id), type(e).__name__)
        raise HTTPException(status_code=500, detail="Error reading log file")


@router.post(
    "/optimize",
    response_model=OptimizationResponse,
    dependencies=[Depends(require_feature("llm_optimize"))],
)
async def optimize_resume(
    request: OptimizationRequest,
    user_id: str = Depends(_require_user),
    db: AsyncSession = Depends(get_db),
):
    """Optimize resume using LLM for better ATS compatibility.

    Authenticated only, and metered against the plan's monthly optimization
    allowance: this runs a real LLM completion on the platform key, so it must
    never be an anonymous, unattributable spend path. Anonymous callers use the
    device-trial-metered /jobs/submit flow (see /try) or /api/v1 with a key.
    """

    if not llm_service.is_available():
        raise HTTPException(status_code=503, detail="LLM service is not available. Please configure OpenAI API key.")

    quota_ticket = None
    try:
        # Validate LaTeX content
        if not latex_service.validate_latex_content(request.latex_content):
            raise HTTPException(
                status_code=400,
                detail="Invalid LaTeX content. Must contain \\documentclass, \\begin{document}, and \\end{document}",
            )

        # Validate job description
        if not request.job_description.strip():
            raise HTTPException(status_code=400, detail="Job description cannot be empty")

        # Charge the allowance only once the request is known to be valid, and
        # hand it back below if the LLM call itself does not produce a result.
        quota_ticket = await entitlement_service.enforce_quota(
            "optimizations",
            user_id=user_id,
            plan=await _resolve_user_plan(db, user_id),
        )

        # Perform optimization
        result = await llm_service.optimize_resume(request)

        if not result.success:
            await entitlement_service.refund_quota(quota_ticket)

        return result

    except HTTPException:
        raise
    except Exception as e:
        if quota_ticket is not None:
            await entitlement_service.refund_quota(quota_ticket)
        logger.error("Unexpected error in optimize endpoint (%s)", type(e).__name__)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.post(
    "/optimize-and-compile",
    response_model=dict,
    dependencies=[Depends(require_feature("llm_optimize"))],
)
async def optimize_and_compile_resume(
    request: OptimizationRequest,
    user_id: str = Depends(_require_user),
    db: AsyncSession = Depends(get_db),
):
    """Optimize resume and compile to PDF in one step.

    Quota is charged once, inside optimize_resume — the compile is part of the
    same user-facing action, so it is not billed a second time.
    """

    try:
        # First optimize the resume
        optimization_result = await optimize_resume(request, user_id=user_id, db=db)

        if not optimization_result.success:
            return {"optimization": optimization_result, "compilation": None, "success": False}

        # Then compile the optimized LaTeX
        compilation_result = await latex_service.compile_latex(optimization_result.optimized_latex)
        await _record_direct_compile_job_owner(compilation_result.job_id, user_id)

        # Schedule cleanup after retention period only if compilation was successful
        if compilation_result.success:
            job_dir = settings.TEMP_DIR / compilation_result.job_id
            latex_service.schedule_temp_cleanup(job_dir, settings.PDF_RETENTION_TIME)

        return {
            "optimization": optimization_result,
            "compilation": compilation_result,
            "success": optimization_result.success and compilation_result.success,
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error("Unexpected error in optimize-and-compile endpoint (%s)", type(e).__name__)
        raise HTTPException(status_code=500, detail="Internal server error")


# Trial System Endpoints


async def _get_trial_limit(user_id: Optional[str], db: AsyncSession) -> int:
    """Return the effective trial limit for the given user.

    Delegates to ``trial_service.get_trial_limit_for_user`` so the logic lives
    in exactly one place (the service layer).
    """
    return await get_trial_limit_for_user(user_id, db)


class TrialStatusResponse(BaseModel):
    usageCount: int
    remainingUses: int
    blocked: bool
    lastUsed: Optional[str]
    canUse: bool
    trialLimit: int = _TRIAL_LIMIT


class TrackUsageRequest(BaseModel):
    deviceFingerprint: str = Field(..., min_length=1, max_length=255)
    sessionId: Optional[str] = Field(default=None, max_length=255)
    action: str = Field(..., min_length=1, max_length=100)
    resourceType: Optional[str] = Field(default=None, max_length=50)
    # Match the existing 500-character public-view telemetry cap.
    userAgent: Optional[str] = Field(default=None, max_length=500)
    metadata: Optional[dict] = None

    @field_validator("metadata")
    @classmethod
    def _validate_metadata(cls, value: Optional[dict]) -> Optional[dict]:
        return validate_metadata(value)


class TrackUsageResponse(BaseModel):
    success: bool
    usageCount: Optional[int] = None
    remainingUses: Optional[int] = None
    blocked: Optional[bool] = None
    error: Optional[str] = None
    waitTime: Optional[float] = None


@router.get("/public/trial-status", response_model=TrialStatusResponse)
async def get_trial_status(
    request: Request,
    fingerprint: str = Query(..., min_length=1, max_length=255),
    db: AsyncSession = Depends(get_db),
    user_id: Optional[str] = Depends(get_current_user_optional),
):
    """Get trial status for a device fingerprint."""
    try:
        ip_address = request.client.host if request.client else None
        limit = await _get_trial_limit(user_id, db)
        status = await trial_service.get_trial_status(
            db,
            fingerprint,
            ip_address,
            limit=limit,
            visitor_id=request.cookies.get("latexy_traffic_visitor"),
        )

        return TrialStatusResponse(
            usageCount=status["usageCount"],
            remainingUses=status["remainingUses"],
            blocked=status["blocked"],
            lastUsed=status["lastUsed"],
            canUse=status["canUse"],
            trialLimit=status["trialLimit"],
        )
    except Exception as e:
        logger.error("Error getting trial status (%s)", type(e).__name__)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.post("/public/track-usage", response_model=TrackUsageResponse)
async def track_usage(request_data: TrackUsageRequest, request: Request, db: AsyncSession = Depends(get_db)):
    """Track usage for anonymous users."""
    try:
        ip_address = request.client.host if request.client else None

        result = await trial_service.check_and_track_usage(
            db=db,
            device_fingerprint=request_data.deviceFingerprint,
            action=request_data.action,
            ip_address=ip_address,
            user_agent=request_data.userAgent,
            session_id=request_data.sessionId,
            resource_type=request_data.resourceType,
            metadata=request_data.metadata,
            visitor_id=request.cookies.get("latexy_traffic_visitor"),
        )

        return TrackUsageResponse(
            success=result["success"],
            usageCount=result.get("usageCount"),
            remainingUses=result.get("remainingUses"),
            blocked=result.get("blocked"),
            error=result.get("error"),
            waitTime=result.get("waitTime"),
        )
    except Exception as e:
        logger.error("Error tracking usage (%s)", type(e).__name__)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.post("/public/compile", response_model=CompilationResponse)
async def compile_latex_anonymous(
    latex_content: Optional[str] = Form(None),
    file: Optional[UploadFile] = File(None),
    device_fingerprint: str = Form(...),
    request: Request = None,
    db: AsyncSession = Depends(get_db),
    user_id: Optional[str] = Depends(get_current_user_optional),
):
    """Compile LaTeX content for anonymous users with trial limits."""

    # This route is metered by a client-supplied device fingerprint, which an
    # authenticated caller could rotate at will to compile outside their plan.
    # Signed-in users belong on /compile, where the plan meter is authoritative.
    if user_id is not None:
        raise HTTPException(
            status_code=400,
            detail="Authenticated callers must use /compile, which applies your plan allowance.",
        )

    # Form(...) only requires the field to be PRESENT, not non-empty — a client
    # that races ahead of its own fingerprint generation (or a stripped/blank
    # value) could otherwise slip an empty string past this point. Without this
    # guard, check_and_track_usage below would silently create (and then
    # permanently bind/block) ONE shared DeviceTrial row keyed on "" that every
    # such racing visitor collides into, instead of each getting their own
    # fresh per-device trial. Reject up front, same as job_routes._enforce_
    # anonymous_trial does for the /jobs/submit path.
    if not device_fingerprint or not device_fingerprint.strip():
        raise HTTPException(
            status_code=400,
            detail="device_fingerprint is required for anonymous compiles.",
        )

    try:
        # Validate the input before consuming the visitor's one trial. Otherwise a
        # malformed document permanently spends the allowance without compiling.
        if file:
            validate_file_upload(file)
            content = await read_upload_capped(file)
            latex_content = content.decode("utf-8")

        elif latex_content:
            pass  # Use provided content
        else:
            raise HTTPException(status_code=400, detail="Either latex_content or file must be provided")

        # Validate LaTeX content
        if not latex_service.validate_latex_content(latex_content):
            raise HTTPException(
                status_code=400,
                detail="Invalid LaTeX content. Must contain \\documentclass, \\begin{document}, and \\end{document}",
            )

        ip_address = request.client.host if request.client else None

        # Atomically check trial limit and increment usage (SELECT FOR UPDATE).
        usage_result = await trial_service.check_and_track_usage(
            db=db,
            device_fingerprint=device_fingerprint,
            action="compile",
            ip_address=ip_address,
            user_agent=request.headers.get("user-agent") if request else None,
            resource_type="resume",
            visitor_id=(
                request.cookies.get("latexy_traffic_visitor") if request else None
            ),
        )
        if not usage_result["success"]:
            error_messages = {
                "trial_limit_exceeded": "Free trial limit exceeded. Please sign up to continue.",
                "cooldown": f"Please wait {int(usage_result.get('waitTime') or 0)} seconds before trying again.",
                "blocked": "Device blocked due to abuse. Please contact support.",
                "daily_limit_exceeded": "Daily request limit exceeded. Please try again tomorrow.",
            }
            raise HTTPException(
                status_code=429,
                detail=error_messages.get(usage_result.get("error", ""), "Rate limit exceeded"),
            )

        # Compile LaTeX
        result = await latex_service.compile_latex(latex_content)
        await _record_direct_compile_job_owner(result.job_id, None)

        # Schedule cleanup after retention period only if compilation was successful
        if result.success:
            job_dir = settings.TEMP_DIR / result.job_id
            latex_service.schedule_temp_cleanup(job_dir, settings.PDF_RETENTION_TIME)

        return result

    except HTTPException:
        raise
    except Exception as e:
        logger.error("Unexpected error in anonymous compile endpoint (%s)", type(e).__name__)
        raise HTTPException(status_code=500, detail="Internal server error")


# Payment & Subscription Endpoints


class BillingStatusResponse(BaseModel):
    provider: Literal["dodo"] = "dodo"
    feature_enabled: bool
    mode: str
    available: bool
    reason: Optional[str] = None
    message: str


class SubscriptionPlanResponse(BaseModel):
    plans: dict
    billing: BillingStatusResponse


class CreateSubscriptionRequest(BaseModel):
    planId: str
    customerEmail: str
    customerName: str
    billingPeriod: str = "monthly"
    couponCode: Optional[str] = None
    studentEmail: Optional[str] = None


class CreateSubscriptionResponse(BaseModel):
    success: bool
    subscriptionId: Optional[str] = None
    checkoutSessionId: Optional[str] = None
    shortUrl: Optional[str] = None
    checkoutType: Optional[str] = None
    verificationRequired: bool = False
    verificationPreviewUrl: Optional[str] = None
    coupon: Optional[dict] = None
    error: Optional[str] = None
    message: Optional[str] = None


class CouponValidationRequest(BaseModel):
    code: str
    planId: str
    billingPeriod: str = "monthly"


class CouponValidationResponse(BaseModel):
    valid: bool
    message: str
    discountPercent: Optional[int] = None
    code: Optional[str] = None


class UserSubscriptionResponse(BaseModel):
    userId: str
    planId: str
    planName: str
    status: str
    features: dict
    subscriptionId: Optional[str] = None
    currentPeriodEnd: Optional[str] = None
    # Effective-vs-stored plan and trial/dunning copy share the same resolver as
    # quotas and capability enforcement, so the client cannot display a paid
    # plan while the server meters Free.
    storedPlanId: Optional[str] = None
    effectivePlanId: Optional[str] = None
    trial: Optional[dict] = None
    dunning: Optional[dict] = None


class CancelSubscriptionResponse(BaseModel):
    success: bool
    message: Optional[str] = None
    error: Optional[str] = None


class CheckoutReconcileResponse(BaseModel):
    success: bool
    status: str
    subscriptionId: Optional[str] = None
    planId: Optional[str] = None
    currentPeriodEnd: Optional[str] = None
    message: Optional[str] = None


@router.get("/subscription/plans", response_model=SubscriptionPlanResponse)
async def get_subscription_plans(
    db: AsyncSession = Depends(get_db),
    user_id: Optional[str] = Depends(get_current_user_optional),
):
    """Get available subscription plans."""
    try:
        feature_enabled = await feature_flag_service.get_flag("billing", db)
        plans = await payment_service.get_subscription_plans(db, feature_enabled=feature_enabled, user_id=user_id)
        return SubscriptionPlanResponse(
            plans=plans,
            billing=BillingStatusResponse(**payment_service.get_status(feature_enabled=feature_enabled)),
        )
    except Exception as e:
        logger.error("Error getting subscription plans (%s)", type(e).__name__)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.post("/subscription/create", response_model=CreateSubscriptionResponse)
@router.post("/billing/dodo/subscription/create", response_model=CreateSubscriptionResponse)
async def create_subscription(
    request_data: CreateSubscriptionRequest,
    db: AsyncSession = Depends(get_db),
    user_id: Optional[str] = Depends(get_current_user_optional),
):
    """Create a new subscription."""
    try:
        if not user_id:
            raise HTTPException(status_code=401, detail="Authentication required to create a subscription")

        # Checkout identity is server-authoritative. The request's customer
        # fields are retained for backwards-compatible clients but must never
        # be trusted for ownership, receipts, or entitlement activation.
        owner = await db.execute(select(User.email, User.name).where(User.id == user_id))
        owner_row = owner.one_or_none()
        if owner_row is None:
            raise HTTPException(status_code=401, detail="Authenticated user not found")
        customer_email = owner_row.email
        customer_name = owner_row.name or "Latexy customer"

        from ..services.plan_catalog_service import plan_catalog_service

        concrete_sku = payment_service._resolve_concrete_plan_id(request_data.planId, request_data.billingPeriod)
        await plan_catalog_service.require_new_purchase(db, concrete_sku, user_id=user_id)

        result = await payment_service.create_subscription(
            db=db,
            user_id=user_id,
            plan_id=request_data.planId,
            customer_email=customer_email,
            customer_name=customer_name,
            billing_period=request_data.billingPeriod,
            coupon_code=request_data.couponCode,
            student_email=request_data.studentEmail,
        )

        if not result.get("success") and result.get("error") == payment_service.get_status()["message"]:
            raise HTTPException(status_code=503, detail=result["error"])

        return CreateSubscriptionResponse(
            success=result["success"],
            subscriptionId=result.get("subscription_id"),
            checkoutSessionId=result.get("checkout_session_id"),
            shortUrl=result.get("short_url"),
            checkoutType=result.get("checkout_type"),
            verificationRequired=bool(result.get("verification_required")),
            verificationPreviewUrl=result.get("verification_preview_url"),
            coupon=result.get("coupon"),
            error=result.get("error"),
            message=result.get("message"),
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error("Error creating subscription (%s)", type(e).__name__)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.post("/subscription/reconcile", response_model=CheckoutReconcileResponse)
@router.post("/billing/dodo/subscription/reconcile", response_model=CheckoutReconcileResponse)
async def reconcile_subscription(
    db: AsyncSession = Depends(get_db),
    user_id: str = Depends(_require_user),
):
    """Reconcile the authenticated user's current checkout from Dodo API reads."""
    # Existing Dodo checkouts remain recoverable when new sales are disabled.
    result = await payment_service.reconcile_checkout(db, user_id)
    if result.get("status") == "pending" and result.get("message") == "Checkout recovery is already in progress.":
        raise HTTPException(status_code=429, detail=result["message"])
    if result.get("status") == "unavailable":
        raise HTTPException(status_code=503, detail=result.get("message") or "Payment status could not be checked yet.")
    return CheckoutReconcileResponse(
        success=bool(result.get("success")),
        status=str(result.get("status") or "pending"),
        subscriptionId=result.get("subscriptionId"),
        planId=result.get("planId"),
        currentPeriodEnd=result.get("currentPeriodEnd"),
        message=result.get("message"),
    )


@router.get("/subscription/student/verify/{token}")
@router.get("/billing/dodo/subscription/student/verify/{token}")
async def verify_student_subscription(
    token: str,
    db: AsyncSession = Depends(get_db),
):
    """Activate a student plan after email verification."""
    from ..services.plan_catalog_service import plan_catalog_service

    await plan_catalog_service.require_sale_available(db, "student")
    result = await payment_service.verify_student_subscription(db, token)
    if not result.get("success"):
        raise HTTPException(status_code=400, detail=result.get("error") or "Verification failed")
    return result


@router.post("/billing/validate-coupon", response_model=CouponValidationResponse)
async def validate_coupon(
    body: CouponValidationRequest,
    db: AsyncSession = Depends(get_db),
    user_id: Optional[str] = Depends(get_current_user_optional),
):
    """Validate a coupon code for the requested subscription plan."""
    concrete_plan_id = body.planId
    if body.billingPeriod == "annual" and concrete_plan_id in {"basic", "pro", "byok"}:
        concrete_plan_id = f"{concrete_plan_id}_annual"

    result = await payment_service.validate_coupon(
        db=db,
        code=body.code,
        plan_id=concrete_plan_id,
        user_id=user_id,
    )
    return CouponValidationResponse(
        valid=bool(result.get("valid")),
        message=result.get("message", ""),
        discountPercent=result.get("discount_percent"),
        code=result.get("code"),
    )


@router.get("/subscription/current", response_model=UserSubscriptionResponse)
async def get_current_subscription(
    db: AsyncSession = Depends(get_db), user_id: Optional[str] = Depends(get_current_user_optional)
):
    """Get current user's subscription."""
    try:
        if not user_id:
            raise HTTPException(status_code=401, detail="Authentication required")

        subscription = await payment_service.get_user_subscription(db, user_id)

        if not subscription:
            raise HTTPException(status_code=404, detail="Subscription not found")

        return UserSubscriptionResponse(
            userId=subscription["user_id"],
            planId=subscription["plan_id"],
            planName=subscription["plan_name"],
            status=subscription["status"],
            features=subscription["features"],
            subscriptionId=subscription["subscription_id"],
            currentPeriodEnd=subscription["current_period_end"],
            storedPlanId=subscription.get("stored_plan_id"),
            effectivePlanId=subscription.get("effective_plan_id"),
            trial=subscription.get("trial"),
            dunning=subscription.get("dunning"),
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error("Error getting current subscription (%s)", type(e).__name__)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.post("/subscription/cancel", response_model=CancelSubscriptionResponse)
@router.post("/billing/dodo/subscription/cancel", response_model=CancelSubscriptionResponse)
async def cancel_subscription(
    db: AsyncSession = Depends(get_db), user_id: Optional[str] = Depends(get_current_user_optional)
):
    """Cancel current user's subscription."""
    try:
        # Existing Dodo mandates remain cancellable when new sales are disabled.
        if not user_id:
            raise HTTPException(status_code=401, detail="Authentication required")

        result = await payment_service.cancel_subscription(db, user_id)

        if not result["success"] and result.get("error") == payment_service.get_status()["message"]:
            raise HTTPException(status_code=503, detail=result["error"])

        return CancelSubscriptionResponse(
            success=result["success"], message=result.get("message"), error=result.get("error")
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error("Error cancelling subscription (%s)", type(e).__name__)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.post("/billing/webhook")
@router.post("/billing/dodo/webhook")
async def dodo_webhook(request: Request, db: AsyncSession = Depends(get_db)):
    """Verify and process Dodo Standard Webhooks using the raw request body."""
    try:
        payload = await request.body()
        result = await payment_service.handle_webhook(db, payload, dict(request.headers))

        if result["success"]:
            return {"status": "ok"}
        else:
            logger.error("Dodo webhook rejected or failed", extra={"retryable": bool(result.get("retryable"))})
            raise HTTPException(status_code=500 if result.get("retryable") else 400,
                                detail="Webhook processing failed")

    except HTTPException:
        raise
    except Exception as e:
        logger.error("Error processing webhook (%s)", type(e).__name__)
        raise HTTPException(status_code=500, detail="Internal server error")


# ── Public share link endpoint ────────────────────────────────────────────────


def _normalize_referrer(raw: str) -> Optional[str]:
    """Return scheme+host only (strips path/query) — or None if empty/unparseable."""
    if not raw:
        return None
    try:
        from urllib.parse import urlparse

        parsed = urlparse(raw if raw.startswith("http") else f"https://{raw}")
        if parsed.hostname:
            return f"{parsed.scheme}://{parsed.hostname}"
    except Exception:
        pass
    return raw[:200] if raw else None


async def _record_resume_view(
    request: Request,
    db: AsyncSession,
    resume_id: str,
    share_token: str,
    owner_user_id: str,
    resume_title: str,
) -> bool:
    """Insert a resume_views row with atomic Redis SET-NX 5-minute debounce (Feature 43)."""
    if not await entitlement_service.has_feature("h07", user=owner_user_id):
        return False
    import hashlib

    from ..core.redis import redis_cache_client
    from ..database.models import ResumeView

    redis_key: Optional[str] = None
    debounce_claimed = False
    try:
        ip = request.client.host if request.client else "unknown"
        ua = request.headers.get("user-agent", "")
        raw_referrer = request.headers.get("referer", "") or request.headers.get("referrer", "")
        referrer = _normalize_referrer(raw_referrer)

        # session_id = sha256(ip+ua)[:16] — never persists raw IP
        session_id = hashlib.sha256(f"{ip}{ua}".encode()).hexdigest()[:16]

        # Atomic Redis debounce: SET NX (only one caller wins the slot per session/5 min)
        redis_key = f"rateview:{share_token}:{session_id}"
        if redis_cache_client:
            claimed = await redis_cache_client.set(redis_key, "1", ex=300, nx=True)
            if not claimed:
                return False  # already counted recently (another request beat us)
            debounce_claimed = True

        # Country detection via configurable GeoIP provider
        country_code: Optional[str] = None
        if settings.GEOIP_PROVIDER_URL and ip and ip != "unknown":
            try:
                import httpx

                url = settings.GEOIP_PROVIDER_URL.replace("{ip}", ip)
                async with httpx.AsyncClient(timeout=2.0) as client:
                    resp = await client.get(url)
                    if resp.status_code == 200:
                        data = resp.json()
                        country_code = data.get("countryCode") or data.get("country_code")
                        if country_code:
                            country_code = country_code[:2].upper()
            except Exception:
                pass  # GeoIP is best-effort

        view = ResumeView(
            resume_id=resume_id,
            share_token=share_token,
            country_code=country_code,
            user_agent=ua[:500] if ua else None,
            referrer=referrer,
            session_id=session_id,
        )
        db.add(view)
        await db.commit()

        # Public share views are attributed to the document owner, so the
        # person-scoped PostHog mirror carries no viewer identity.
        posthog_service.capture_event(
            user_id=owner_user_id,
            event_type="share_viewed",
            metadata={
                "resume_id": resume_id,
                "country": country_code,
                "referrer_host": referrer,
                "surface": "share",
            },
        )

        # The notification corresponds to a durable analytics row, never to a
        # mere request. Its worker checks the owner's opt-in before sending.
        try:
            from ..workers.email_worker import submit_share_viewed_email

            await submit_async(
                submit_share_viewed_email,
                owner_user_id,
                resume_id,
                resume_title,
                country_code,
                referrer,
            )
        except Exception as exc:
            logger.warning("Failed to dispatch resume-view notification (%s)", type(exc).__name__)
        return True

    except Exception as exc:
        # Never let analytics failure break the share page
        logger.warning("Failed to record resume view (%s)", type(exc).__name__)
        await db.rollback()
        if debounce_claimed and redis_cache_client and redis_key:
            try:
                await redis_cache_client.delete(redis_key)
            except Exception:
                pass
        return False


class SharedResumeResponse(BaseModel):
    resume_title: str
    share_token: str
    pdf_url: Optional[str]
    compiled_at: Optional[str]
    accessible_text: str
    is_anonymous: bool = False
    # True while the redacted anonymous PDF is still being compiled
    anonymous_processing: bool = False
    # Separate capability: a public viewer may post sticky review comments
    # only when the owner explicitly enabled it for this live share token.
    review_comments: bool = False


def _shared_accessible_text(latex_content: str, *, anonymous: bool) -> str:
    """Build the public text alternative, applying anonymous redaction first."""
    try:
        if anonymous:
            from ..services.latex_pii_redactor import redact

            latex_content = redact(latex_content)
        from ..services.latex_text_extractor import extract_prose

        segments = extract_prose(latex_content)
        accessible_text = "\n".join(segment.text for segment in segments if segment.text.strip())
        if not accessible_text.strip():
            from ..services.document_export_service import document_export_service

            accessible_text = document_export_service.to_text(latex_content)
        return accessible_text[:200_000]
    except Exception as exc:
        logger.warning("Could not build shared-resume text alternative (%s)", type(exc).__name__)
        return ""


async def _accepted_anonymous_share_pdf(
    db: AsyncSession,
    resume: Resume,
    job_id: str,
) -> Optional[str]:
    """Presign only the accepted redacted artifact for this resume revision.

    Redis/local PDF bytes and an existing share object are not authority. Every
    request reloads and validates the immutable manifest, then delegates owner,
    terminal-state, cancellation, and accepted-compilation checks to
    ``serve_artifact(export=True)`` before creating a short-lived URL. The
    anonymous_share finalization family is intentionally not a Compilation.
    """
    try:
        from ..core.redis import get_redis_client
        from ..services.latex_pii_redactor import redact
        from ..services.render_engine.artifacts import sha256
        from ..services.storage_service import generate_presigned_url
        from .render_artifact_routes import load_manifest, serve_artifact

        if not isinstance(resume.user_id, str) or not resume.user_id:
            return None
        redacted_source_sha256 = sha256(redact(resume.latex_content))
        redis = await get_redis_client()
        manifest = await load_manifest(db, redis, job_id, resume.user_id, None)
        if (
            manifest.job_id != job_id
            or manifest.owner_scope_kind != "user"
            or manifest.document_id != str(resume.id)
            or manifest.source_sha256 != redacted_source_sha256
            or manifest.branch != "draft"
        ):
            return None
        revision = getattr(resume, "content_revision", None)
        if (type(revision) is not int or type(manifest.content_revision) is not int
                or manifest.content_revision != revision):
            return None

        response = await serve_artifact(
            db,
            job_id,
            resume.user_id,
            None,
            artifact_id=manifest.artifact_id,
            kind="pdf",
            export=True,
        )
        if response.status_code != 200 or not response.body.startswith(b"%PDF-"):
            return None
        return generate_presigned_url(
            manifest.pdf.key, ttl=settings.SHARE_PDF_URL_TTL_SECONDS
        )
    except HTTPException:
        # Pending, failed, cancelled, unaccepted, or otherwise unavailable
        # artifacts remain in the existing no-URL/processing response state.
        return None
    except Exception as exc:
        logger.warning("Accepted anonymous artifact unavailable (%s)", type(exc).__name__)
        return None


@router.get("/share/{share_token}", response_model=SharedResumeResponse)
async def get_shared_resume(
    share_token: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """
    Public endpoint — no auth required.
    Returns metadata + a short-lived presigned PDF URL for a shared resume.
    The URL lifetime is capped at the revocation SLO so revoking the token
    cannot leave a leaked bucket capability usable for an hour.
    If the share was created with anonymous=True, serves the redacted PDF.
    Records a view in resume_views with Redis-based 5-min debounce (Feature 43).
    """
    from sqlalchemy import select as sa_select

    # Find resume by share token
    result = await db.execute(sa_select(Resume).where(Resume.share_token == share_token))
    resume = result.scalar_one_or_none()
    if not resume:
        raise HTTPException(
            status_code=404,
            detail="Share link not found or has been revoked",
        )

    meta: dict = resume.resume_settings or {}
    is_anonymous = bool(meta.get("share_anonymous", False))
    for capability in (("f01", "f02") if is_anonymous else ("f01",)):
        if not await entitlement_service.has_feature(capability, user=resume.user_id):
            raise HTTPException(status_code=404, detail="Share link not found or has been revoked")
    review_comments = bool(meta.get("share_review_comments", False)) and await entitlement_service.has_feature(
        "f03", user=resume.user_id
    )
    public_title = "Anonymous Resume" if is_anonymous else resume.title
    accessible_text = _shared_accessible_text(
        resume.latex_content,
        anonymous=is_anonymous,
    )
    anonymous_processing = False  # set True if anon PDF not ready yet

    # ── Anonymous mode: try to serve the pre-compiled redacted PDF ───────────
    if is_anonymous:
        anon_job_id: Optional[str] = meta.get("share_anonymous_job_id")
        # This value is normally server-generated, but it lives in mutable JSON
        # metadata. Validate it before using it in either object-store keys or a
        # local fallback path.
        if anon_job_id:
            try:
                validate_job_id(str(anon_job_id))
            except HTTPException:
                anon_job_id = None
        pdf_url = (
            await _accepted_anonymous_share_pdf(db, resume, str(anon_job_id))
            if anon_job_id
            else None
        )

        if pdf_url:
            # Record view only when a real PDF is being served (Feature 43)
            try:
                await _record_resume_view(
                    request,
                    db,
                    resume.id,
                    share_token,
                    resume.user_id,
                    resume.title,
                )
            except Exception as exc:
                    logger.warning("View recording failed (%s)", type(exc).__name__)
            return SharedResumeResponse(
                resume_title=public_title,
                share_token=share_token,
                pdf_url=pdf_url,
                compiled_at=None,
                accessible_text=accessible_text,
                is_anonymous=True,
                review_comments=review_comments,
            )
        # Never fall through to the normal compilation: that artifact contains
        # the PII anonymous mode exists to remove.
        logger.info(f"Anonymous PDF not ready yet for resume {resume.id}")
        return SharedResumeResponse(
            resume_title=public_title,
            share_token=share_token,
            pdf_url=None,
            compiled_at=None,
            accessible_text=accessible_text,
            is_anonymous=True,
            anonymous_processing=True,
            review_comments=review_comments,
        )

    # ── Normal mode (or anonymous not ready yet) ─────────────────────────────

    # Find latest completed compilation for this resume
    comp_result = await db.execute(
        sa_select(Compilation)
        .where(
            Compilation.resume_id == resume.id,
            Compilation.status == "completed",
            Compilation.artifact_accepted.is_(True),
        )
        .order_by(Compilation.created_at.desc())
        .limit(1)
    )
    compilation = comp_result.scalar_one_or_none()

    if not compilation:
        raise HTTPException(
            status_code=404,
            detail="No compiled PDF available yet. Please compile your resume first.",
        )

    pdf_url = None

    # Try MinIO first (persistent storage)
    if compilation.pdf_path:
        try:
            from ..services.storage_service import generate_presigned_url

            pdf_url = generate_presigned_url(
                compilation.pdf_path, ttl=settings.SHARE_PDF_URL_TTL_SECONDS
            )
        except Exception as exc:
            logger.warning("Could not generate presigned URL (%s)", type(exc).__name__)

    # Fallback: temp dir (PDF may still be within retention window).  Only a
    # legacy row with no durable path is eligible for repair.  If a stable
    # owner-tokenized path exists but its presign fails, never replace that
    # historical pointer with a mutable resume-wide share key.
    if not pdf_url and not compilation.pdf_path:
        try:
            _, temp_pdf, _ = get_job_files(str(compilation.job_id))
        except HTTPException:
            temp_pdf = None
        pdf_bytes: Optional[bytes] = None
        if temp_pdf is not None and temp_pdf.exists():
            try:
                pdf_bytes = read_file_bounded(temp_pdf, MAX_COMPILED_PDF_BYTES)
            except BoundedReadError as exc:
                logger.warning("Shared PDF exceeds cache limit (%s)", type(exc).__name__)
        else:
            # Modal workers do not share the API container's temp directory;
            # use the same bounded Redis handoff as share creation.
            try:
                from ..core.redis import get_redis_client

                redis_client = await get_redis_client()
                encoded_pdf = await redis_client.get(f"latexy:job:{compilation.job_id}:pdf")
                if encoded_pdf:
                    pdf_bytes = decode_base64_bounded(encoded_pdf, MAX_COMPILED_PDF_BYTES)
            except Exception as exc:
                logger.warning("Could not retrieve shared PDF from Redis (%s)", type(exc).__name__)
        if pdf_bytes:
            try:
                from ..services.storage_service import (
                    compilation_pdf_key,
                    delete_object,
                    generate_presigned_url,
                    upload_bytes,
                )

                # Every repair attempt gets a distinct owner token.  A
                # deterministic resume-wide fallback key lets concurrent
                # repairs overwrite one another before the CAS below wins.
                repair_owner = f"share-fallback:{uuid4()}"
                share_key = compilation_pdf_key(str(compilation.job_id), repair_owner)
                upload_bytes(
                    share_key,
                    pdf_bytes,
                    "application/pdf",
                )
                repaired = await db.execute(
                    update(Compilation)
                    .where(
                        Compilation.id == compilation.id,
                        Compilation.pdf_path.is_(None),
                    )
                    .values(pdf_path=share_key)
                )
                if repaired.rowcount:
                    compilation.pdf_path = share_key
                    await db.commit()
                    pdf_url = generate_presigned_url(
                        share_key, ttl=settings.SHARE_PDF_URL_TTL_SECONDS
                    )
                else:
                    # Another worker repaired the row while the upload was in
                    # flight.  Preserve its winner and presign that path.
                    await db.refresh(compilation)
                    if compilation.pdf_path:
                        if compilation.pdf_path != share_key:
                            try:
                                delete_object(share_key)
                            except Exception as exc:
                                logger.warning(
                                    "Could not remove losing share repair object (%s)",
                                    type(exc).__name__,
                                )
                        pdf_url = generate_presigned_url(
                            compilation.pdf_path,
                            ttl=settings.SHARE_PDF_URL_TTL_SECONDS,
                        )
            except Exception as exc:
                logger.error("Could not upload PDF from temp dir for share (%s)", type(exc).__name__)

    if not pdf_url:
        raise HTTPException(
            status_code=404,
            detail="PDF no longer available. Please recompile your resume and regenerate the share link.",
        )

    # Record view only when a real PDF is being served (Feature 43)
    try:
        await _record_resume_view(
            request,
            db,
            resume.id,
            share_token,
            resume.user_id,
            resume.title,
        )
    except Exception as exc:
        logger.warning("View recording failed (%s)", type(exc).__name__)

    return SharedResumeResponse(
        resume_title=resume.title,
        share_token=share_token,
        pdf_url=pdf_url,
        compiled_at=compilation.created_at.isoformat() if compilation.created_at else None,
        accessible_text=accessible_text,
        is_anonymous=is_anonymous,
        anonymous_processing=anonymous_processing,
        review_comments=review_comments,
    )
