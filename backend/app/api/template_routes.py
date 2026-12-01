"""
Resume Template API Routes.

Endpoints:
  GET  /templates/categories       — category list with counts
  GET  /templates/                 — list all active templates (optional ?category= ?search=)
  GET  /templates/{id}             — full template detail (includes latex_content)
  GET  /templates/{id}/thumbnail   — PNG thumbnail from MinIO
  GET  /templates/{id}/pdf         — compiled PDF from MinIO
  POST /templates/{id}/use         — authenticated; create a Resume from this template
  POST /templates                  — admin; create a template
  PUT  /templates/{id}             — admin; replace template fields
  PATCH /templates/{id}/activate   — admin; mark active
  PATCH /templates/{id}/deactivate — admin; mark inactive
  DELETE /templates/{id}           — admin; delete template
"""

import re
import uuid as _uuid
from typing import List, Optional

from fastapi import Depends, HTTPException, Query, Request, status
from fastapi.responses import RedirectResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.config import settings
from ..core.logging import get_logger
from ..database.connection import get_db
from ..database.models import Resume, ResumeTemplate
from ..middleware.auth_middleware import (
    get_current_user_optional,
    get_current_user_required,
    require_admin_actor,
)
from ..middleware.capability_router import CapabilityRouter as APIRouter
from ..middleware.capability_router import enforce_capabilities
from ..middleware.entitlements import require_feature
from ..services import storage_service
from ..services.admin_audit_service import AdminActor, record_admin_audit
from ..services.entitlement_service import entitlement_service
from ..services.europecv import configure_europecv_latex, is_europecv_source
from ..services.template_analytics_service import template_analytics_service

logger = get_logger(__name__)

router = APIRouter(prefix="/templates", tags=["templates"])

_MAX_TEMPLATE_THUMBNAIL_BYTES = 4 * 1024 * 1024
_MAX_TEMPLATE_PDF_BYTES = 20 * 1024 * 1024

# ------------------------------------------------------------------ #
#  Constants                                                          #
# ------------------------------------------------------------------ #

VALID_CATEGORIES = frozenset({
    "software_engineering", "finance", "academic", "creative",
    "minimal", "ats_safe", "two_column", "executive",
    "marketing", "medical", "legal", "graduate", "regional", "presentation",
})

CATEGORY_LABELS: dict[str, str] = {
    "software_engineering": "Software Engineering",
    "finance":              "Finance",
    "academic":             "Academic / Research",
    "creative":             "Creative & Design",
    "minimal":              "Minimal / Clean",
    "ats_safe":             "ATS-Safe",
    "two_column":           "Two-Column",
    "executive":            "Executive",
    "marketing":            "Marketing & Sales",
    "medical":              "Medical / Healthcare",
    "legal":                "Legal",
    "graduate":             "Graduate / Entry-Level",
    "regional":             "Regional Formats",
    "presentation":         "Presentations",
}

_DOCUMENT_CLASS_RE = re.compile(
    r"(?m)^[ \t]*+\\documentclass(?:\[[^\]\r\n]{0,1000}+\])?"
    r"[ \t]*+\{[ \t]*+([^}\r\n]{1,100}+)[ \t]*+\}"
)
_NON_TAGGABLE_RESUME_CLASSES = frozenset({"beamer", "beamerarticle"})

# ------------------------------------------------------------------ #
#  Pydantic schemas                                                   #
# ------------------------------------------------------------------ #

class TemplateCategoryCount(BaseModel):
    category: str
    label: str
    count: int


class TemplateResponse(BaseModel):
    id: str
    name: str
    description: Optional[str]
    category: str
    category_label: str
    tags: List[str]
    thumbnail_url: Optional[str]
    pdf_url: Optional[str]
    sort_order: int
    document_type: str


class TemplateDetailResponse(TemplateResponse):
    latex_content: str


class UseTemplateRequest(BaseModel):
    title: Optional[str] = None
    # Only the genuine europecv template accepts this bounded locale selector.
    # Other templates remain byte-for-byte source-owned and reject the field.
    locale: Optional[str] = Field(default=None, min_length=2, max_length=10)


class TemplateAdminUpsertRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=255)
    description: Optional[str] = Field(default=None, max_length=1000)
    category: str = Field(..., min_length=1, max_length=100)
    tags: List[str] = Field(default_factory=list)
    thumbnail_url: Optional[str] = Field(default=None, max_length=1000)
    latex_content: str = Field(..., min_length=1)
    is_active: bool = True
    sort_order: int = 0


# ------------------------------------------------------------------ #
#  Helpers                                                            #
# ------------------------------------------------------------------ #

def _validate_uuid(value: str) -> str:
    """Validate that value is a proper UUID string. Raises 404 if not."""
    try:
        _uuid.UUID(value)
    except (ValueError, AttributeError):
        raise HTTPException(status_code=404, detail="Template not found")
    return value


def _category_label(category: str) -> str:
    return CATEGORY_LABELS.get(category, category.replace("_", " ").title())


def _require_valid_category(category: str) -> str:
    normalized = category.strip()
    if normalized not in VALID_CATEGORIES:
        raise HTTPException(status_code=400, detail=f"Unknown category: '{category}'")
    return normalized


def _reject_non_taggable_resume_template(category: str, latex_content: str) -> None:
    """Keep presentation-only document classes out of the resume gallery."""
    if category == "presentation":
        return

    match = _DOCUMENT_CLASS_RE.search(latex_content)
    if match and match.group(1).strip().lower() in _NON_TAGGABLE_RESUME_CLASSES:
        raise HTTPException(
            status_code=422,
            detail=(
                "Beamer document classes are presentation-only and cannot be added "
                "to the resume gallery because they are incompatible with the "
                "tagged-PDF accessibility pipeline"
            ),
        )


def _template_audit_snapshot(template: ResumeTemplate) -> dict[str, object]:
    """Curated mutable fields only; template source is never audited."""
    return {
        "name": template.name,
        "category": template.category,
        "is_active": bool(template.is_active),
        "sort_order": template.sort_order,
        "document_type": template.document_type,
    }


def _to_response(t: ResumeTemplate, request: Request) -> TemplateResponse:
    base = str(request.base_url).rstrip("/")
    return TemplateResponse(
        id=t.id,
        name=t.name,
        description=t.description,
        category=t.category,
        category_label=_category_label(t.category),
        tags=t.tags or [],
        thumbnail_url=f"{base}/templates/{t.id}/thumbnail",
        pdf_url=f"{base}/templates/{t.id}/pdf",
        sort_order=t.sort_order,
        document_type=t.document_type,
    )


def _to_detail(t: ResumeTemplate, request: Request) -> TemplateDetailResponse:
    base = str(request.base_url).rstrip("/")
    return TemplateDetailResponse(
        id=t.id,
        name=t.name,
        description=t.description,
        category=t.category,
        category_label=_category_label(t.category),
        tags=t.tags or [],
        thumbnail_url=f"{base}/templates/{t.id}/thumbnail",
        pdf_url=f"{base}/templates/{t.id}/pdf",
        sort_order=t.sort_order,
        document_type=t.document_type,
        latex_content=t.latex_content,
    )


# ------------------------------------------------------------------ #
#  Endpoints                                                          #
# ------------------------------------------------------------------ #

@router.get("/categories", response_model=List[TemplateCategoryCount])
async def list_categories(db: AsyncSession = Depends(get_db), user_id=Depends(get_current_user_optional)):
    """List template categories with per-category counts."""
    rows = (await db.execute(
        select(ResumeTemplate.category, func.count().label("cnt"))
        .where(ResumeTemplate.is_active.is_(True))
        .group_by(ResumeTemplate.category)
        .order_by(ResumeTemplate.category)
    )).all()
    specialized = await entitlement_service.has_feature("b05", user=user_id)
    return [
        TemplateCategoryCount(
            category=row.category,
            label=_category_label(row.category),
            count=row.cnt,
        )
        for row in rows if specialized or row.category not in {"academic", "regional", "presentation"}
    ]


@router.get("/", response_model=List[TemplateResponse])
async def list_templates(
    request: Request,
    category: Optional[str] = Query(None, description="Filter by category slug"),
    search: Optional[str] = Query(None, description="Search by name (case-insensitive)"),
    db: AsyncSession = Depends(get_db),
    user_id=Depends(get_current_user_optional),
):
    """List all active templates. Optionally filter by category or search by name."""
    stmt = (
        select(ResumeTemplate)
        .where(ResumeTemplate.is_active.is_(True))
    )

    if category and category.lower() != "all":
        if category not in VALID_CATEGORIES:
            raise HTTPException(status_code=400, detail=f"Unknown category: '{category}'")
        stmt = stmt.where(ResumeTemplate.category == category)

    if search:
        stmt = stmt.where(
            func.lower(ResumeTemplate.name).contains(search.strip().lower())
        )

    if not await entitlement_service.has_feature("b05", user=user_id):
        stmt = stmt.where(ResumeTemplate.category.notin_(["academic", "regional", "presentation"]))

    stmt = stmt.order_by(ResumeTemplate.category, ResumeTemplate.sort_order, ResumeTemplate.name)
    templates = (await db.execute(stmt)).scalars().all()
    return [_to_response(t, request) for t in templates]


async def _template_asset_access(
    template_id: str, db: AsyncSession = Depends(get_db), user_id=Depends(get_current_user_optional),
):
    _validate_uuid(template_id)
    template = await db.get(ResumeTemplate, template_id)
    if not template or not template.is_active:
        raise HTTPException(status_code=404, detail="Template not found")
    if template.category in {"academic", "regional", "presentation"}:
        await enforce_capabilities(("b05",), user_id)


@router.head("/{template_id}/thumbnail", dependencies=[Depends(_template_asset_access)])
async def head_template_thumbnail(template_id: str):
    """Check if a thumbnail exists in MinIO (lightweight — no body download)."""
    _validate_uuid(template_id)
    try:
        if not storage_service.file_exists(f"templates/{template_id}.png"):
            raise HTTPException(status_code=404, detail="Thumbnail not found")
    except HTTPException:
        raise
    except Exception:
        logger.exception("MinIO error checking thumbnail for %s", template_id)
        raise HTTPException(status_code=502, detail="Storage unavailable")
    return Response(
        media_type="image/png",
        headers={"Cache-Control": "private, no-store"},
    )


@router.get("/{template_id}/thumbnail", dependencies=[Depends(_template_asset_access)])
async def get_template_thumbnail(template_id: str):
    """Redirect to the PNG thumbnail on object storage (R2).

    Serving via a presigned redirect lets the browser fetch straight from the
    storage/CDN edge instead of proxying every image through the backend
    (backend->R2->backend->client). Across a 147-template grid that removes a
    round-trip per thumbnail. Falls back to streaming if presigning is
    unavailable so a misconfigured environment still works.
    """
    _validate_uuid(template_id)
    key = f"templates/{template_id}.png"
    try:
        url = storage_service.generate_presigned_url(key, ttl=86400)
        return RedirectResponse(
            url,
            status_code=307,
            headers={"Cache-Control": "private, no-store"},
        )
    except Exception:
        logger.warning("Presign failed for thumbnail %s; streaming instead", template_id)
    try:
        data = storage_service.download_bytes(key, _MAX_TEMPLATE_THUMBNAIL_BYTES)
    except Exception:
        logger.exception("MinIO error fetching thumbnail for %s", template_id)
        raise HTTPException(status_code=502, detail="Storage unavailable")
    if data is None:
        raise HTTPException(status_code=404, detail="Thumbnail not found")
    return Response(
        content=data,
        media_type="image/png",
        headers={"Cache-Control": "private, no-store"},
    )


@router.head("/{template_id}/pdf", dependencies=[Depends(_template_asset_access)])
async def head_template_pdf(template_id: str):
    """Check if a PDF exists in MinIO (lightweight — no body download)."""
    _validate_uuid(template_id)
    try:
        if not storage_service.file_exists(f"templates/{template_id}.pdf"):
            raise HTTPException(status_code=404, detail="PDF not found")
    except HTTPException:
        raise
    except Exception:
        logger.exception("MinIO error checking PDF for %s", template_id)
        raise HTTPException(status_code=502, detail="Storage unavailable")
    return Response(
        media_type="application/pdf",
        headers={"Cache-Control": "private, no-store"},
    )


@router.get("/{template_id}/pdf", dependencies=[Depends(_template_asset_access)])
async def get_template_pdf(template_id: str):
    """Redirect to the pre-compiled PDF on object storage (R2).

    Same rationale as the thumbnail: the browser fetches from the storage/CDN
    edge instead of streaming through the backend, which also renders the
    preview <iframe> faster. R2 serves the object without X-Frame-Options, so
    it embeds cleanly. Falls back to streaming if presigning is unavailable.
    """
    _validate_uuid(template_id)
    key = f"templates/{template_id}.pdf"
    try:
        url = storage_service.generate_presigned_url(key, ttl=86400)
        return RedirectResponse(
            url,
            status_code=307,
            headers={"Cache-Control": "private, no-store"},
        )
    except Exception:
        logger.warning("Presign failed for PDF %s; streaming instead", template_id)
    try:
        data = storage_service.download_bytes(key, _MAX_TEMPLATE_PDF_BYTES)
    except Exception:
        logger.exception("MinIO error fetching PDF for %s", template_id)
        raise HTTPException(status_code=502, detail="Storage unavailable")
    if data is None:
        raise HTTPException(status_code=404, detail="PDF not found")
    return Response(
        content=data,
        media_type="application/pdf",
        headers={"Cache-Control": "private, no-store"},
    )


@router.get("/{template_id}", response_model=TemplateDetailResponse)
async def get_template(
    template_id: str, request: Request, db: AsyncSession = Depends(get_db),
    user_id=Depends(get_current_user_optional),
):
    """Get full template details including latex_content."""
    _validate_uuid(template_id)
    t = await db.get(ResumeTemplate, template_id)
    if not t or not t.is_active:
        raise HTTPException(status_code=404, detail="Template not found")
    if t.category in {"academic", "regional", "presentation"}:
        await enforce_capabilities(("b05",), user_id)
    return _to_detail(t, request)


@router.post(
    "/{template_id}/use",
    dependencies=[Depends(require_feature("templates"))],
)
async def use_template(
    template_id: str,
    body: UseTemplateRequest,
    db: AsyncSession = Depends(get_db),
    user_id: str = Depends(get_current_user_required),
):
    """Create a new resume from a template. Requires authentication."""
    _validate_uuid(template_id)
    t = await db.get(ResumeTemplate, template_id)
    if not t or not t.is_active:
        raise HTTPException(status_code=404, detail="Template not found")

    if t.category in {"academic", "regional", "presentation"}:
        await enforce_capabilities(("b05",), user_id)
    if t.document_type == "presentation":
        await enforce_capabilities(("c14",), user_id)

    title = (body.title or "").strip() or t.name
    latex_content = t.latex_content
    compiler = settings.DEFAULT_NEW_RESUME_COMPILER
    if body.locale is not None and not is_europecv_source(t.latex_content):
        raise HTTPException(status_code=422, detail="locale is only supported for the europecv template")
    if is_europecv_source(t.latex_content):
        try:
            latex_content, compiler = configure_europecv_latex(t.latex_content, body.locale or "en")
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="Unsupported template locale.") from exc
    resume = Resume(
        user_id=user_id,
        title=title,
        latex_content=latex_content,
        is_template=False,
        tags=[t.category],
        document_type=t.document_type,
        resume_settings={"compiler": compiler},
        selected_template_id=template_id,
    )
    db.add(resume)
    await db.commit()
    await db.refresh(resume)
    resume_id = str(resume.id)
    resume_title = resume.title

    # Aggregate-only catalog attribution; analytics failure never blocks use.
    await template_analytics_service.record_use(
        db,
        template_id=template_id,
        user_id=user_id,
        resume_id=resume_id,
    )

    logger.info("Resume %s created from a catalog template", resume_id)
    return {"resume_id": resume_id, "title": resume_title}


@router.post("", response_model=TemplateDetailResponse, status_code=status.HTTP_201_CREATED)
async def create_template(
    body: TemplateAdminUpsertRequest,
    request: Request,
    actor: AdminActor = Depends(require_admin_actor),
    db: AsyncSession = Depends(get_db),
):
    category = _require_valid_category(body.category)
    _reject_non_taggable_resume_template(category, body.latex_content)
    template = ResumeTemplate(
        name=body.name.strip(),
        description=body.description.strip() if body.description else None,
        category=category,
        tags=[tag.strip() for tag in body.tags if tag.strip()],
        thumbnail_url=body.thumbnail_url.strip() if body.thumbnail_url else None,
        latex_content=body.latex_content,
        is_active=body.is_active,
        sort_order=body.sort_order,
        document_type="presentation" if category == "presentation" else "resume",
    )
    db.add(template)
    await db.flush()
    await record_admin_audit(
        db,
        actor=actor,
        action="template.create",
        target_type="resume_template",
        target_id=str(template.id),
        after=_template_audit_snapshot(template),
        request=request,
    )
    await db.commit()
    await db.refresh(template)
    return _to_detail(template, request)


@router.put("/{template_id}", response_model=TemplateDetailResponse)
async def update_template(
    template_id: str,
    body: TemplateAdminUpsertRequest,
    request: Request,
    actor: AdminActor = Depends(require_admin_actor),
    db: AsyncSession = Depends(get_db),
):
    _validate_uuid(template_id)
    template = await db.get(ResumeTemplate, template_id)
    if not template:
        raise HTTPException(status_code=404, detail="Template not found")

    category = _require_valid_category(body.category)
    _reject_non_taggable_resume_template(category, body.latex_content)
    before = _template_audit_snapshot(template)

    template.name = body.name.strip()
    template.description = body.description.strip() if body.description else None
    template.category = category
    template.tags = [tag.strip() for tag in body.tags if tag.strip()]
    template.thumbnail_url = body.thumbnail_url.strip() if body.thumbnail_url else None
    template.latex_content = body.latex_content
    template.is_active = body.is_active
    template.sort_order = body.sort_order
    template.document_type = "presentation" if template.category == "presentation" else "resume"
    await db.flush()
    await record_admin_audit(
        db,
        actor=actor,
        action="template.update",
        target_type="resume_template",
        target_id=template_id,
        before=before,
        after=_template_audit_snapshot(template),
        request=request,
    )
    await db.commit()
    await db.refresh(template)
    return _to_detail(template, request)


@router.patch("/{template_id}/activate", response_model=TemplateDetailResponse)
async def activate_template(
    template_id: str,
    request: Request,
    actor: AdminActor = Depends(require_admin_actor),
    db: AsyncSession = Depends(get_db),
):
    _validate_uuid(template_id)
    template = await db.get(ResumeTemplate, template_id)
    if not template:
        raise HTTPException(status_code=404, detail="Template not found")
    before = _template_audit_snapshot(template)
    template.is_active = True
    await db.flush()
    await record_admin_audit(
        db,
        actor=actor,
        action="template.activate",
        target_type="resume_template",
        target_id=template_id,
        before=before,
        after=_template_audit_snapshot(template),
        request=request,
    )
    await db.commit()
    await db.refresh(template)
    return _to_detail(template, request)


@router.patch("/{template_id}/deactivate", response_model=TemplateDetailResponse)
async def deactivate_template(
    template_id: str,
    request: Request,
    actor: AdminActor = Depends(require_admin_actor),
    db: AsyncSession = Depends(get_db),
):
    _validate_uuid(template_id)
    template = await db.get(ResumeTemplate, template_id)
    if not template:
        raise HTTPException(status_code=404, detail="Template not found")
    before = _template_audit_snapshot(template)
    template.is_active = False
    await db.flush()
    await record_admin_audit(
        db,
        actor=actor,
        action="template.deactivate",
        target_type="resume_template",
        target_id=template_id,
        before=before,
        after=_template_audit_snapshot(template),
        request=request,
    )
    await db.commit()
    await db.refresh(template)
    return _to_detail(template, request)


@router.delete("/{template_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_template(
    template_id: str,
    request: Request,
    actor: AdminActor = Depends(require_admin_actor),
    db: AsyncSession = Depends(get_db),
):
    _validate_uuid(template_id)
    template = await db.get(ResumeTemplate, template_id)
    if not template:
        raise HTTPException(status_code=404, detail="Template not found")
    before = _template_audit_snapshot(template)
    await db.delete(template)
    await record_admin_audit(
        db,
        actor=actor,
        action="template.delete",
        target_type="resume_template",
        target_id=template_id,
        before=before,
        request=request,
    )
    await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
