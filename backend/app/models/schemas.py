"""
Pydantic models for request/response schemas.
"""

from typing import Optional

from pydantic import BaseModel, Field


class CompilationResponse(BaseModel):
    """Response model for LaTeX compilation."""
    success: bool
    job_id: str
    message: str
    compilation_time: Optional[float] = None
    pdf_size: Optional[int] = None
    log_output: Optional[str] = None


class HealthResponse(BaseModel):
    """Response model for health check."""
    status: str
    version: str
    latex_available: bool
    database: str = "ok"
    redis: str = "ok"
    redis_cache: str = "ok"
    redis_capacity: dict[str, object] = Field(default_factory=dict)
    # Object storage was unprobed, so /health reported "healthy" while every
    # template thumbnail and preview PDF returned 502 Storage unavailable.
    storage: str = "ok"
    # Exact revision of the process answering this request, when the runtime
    # carries a validated value. The backend previously reported only the static
    # APP_VERSION, so a frontend and backend serving different commits could not
    # be distinguished from the response itself while both looked healthy.
    commit_sha: Optional[str] = None
    redis_binding_fingerprint: Optional[str] = None
    deployment_target: str = "local"
    # Server rollout capability for the opt-in LuaLaTeX tagged-PDF pilot.
    tagged_pdf_available: bool = False


class CompilationRequest(BaseModel):
    """Request model for LaTeX compilation."""
    latex_content: str


class LogsResponse(BaseModel):
    """Response model for compilation logs."""
    job_id: str
    logs: str
