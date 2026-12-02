"""Short-lived, owner-scoped download links for terminal render results.

The URL is created only after the durable finalization commit, so a terminal
payload can never advertise an object the arbiter did not accept. It is an
additive convenience field: the stable ``artifact.preview_url`` and manifest
keys remain the durable references and are never replaced.

Presigned URLs are bearer secrets for their short lifetime. This module never
logs the URL, the object key, or the manifest identity.
"""
from __future__ import annotations

import time
from typing import Any

from ...core.config import settings
from ...core.logging import get_logger
from .artifacts import get_job_manifest, sha256

logger = get_logger(__name__)


def attach_terminal_pdf_url(
    redis_client: Any,
    job_id: str,
    result: dict[str, Any],
    *,
    owner_scope: str | None,
    ttl: int | None = None,
) -> str | None:
    """Attach a presigned PDF URL to an already-committed terminal result.

    ``result`` must be the canonical payload returned by the durable
    finalization commit. The manifest lookup is revalidated against that payload
    and the caller's owner scope, so a stale/replaced manifest or a different
    tenant can never be presigned. Any failure is non-fatal: the job is still
    successfully completed and the existing stable preview URL remains.

    The caller must never invoke this before ``commit_latex_finalization``
    accepts the result (or on a failure/cancelled path).
    """
    if not owner_scope or not isinstance(result, dict):
        return None
    artifact = result.get("artifact")
    if not isinstance(artifact, dict):
        return None
    try:
        manifest = get_job_manifest(redis_client, job_id)
        if manifest is None:
            return None
        if (
            manifest.expires_at <= int(time.time())
            or manifest.owner_scope_sha256 != sha256(owner_scope)
            or artifact.get("artifact_id") != manifest.artifact_id
            or artifact.get("source_sha256") != manifest.source_sha256
            or artifact.get("pdf_sha256") != manifest.pdf.sha256
            or artifact.get("pdf_size") != manifest.pdf.size
        ):
            return None
        effective_ttl = int(ttl if ttl is not None else settings.TERMINAL_PDF_URL_TTL_SECONDS)
        if effective_ttl <= 0:
            return None
        from ...core import compile_spans
        from .. import storage_service

        with compile_spans.span("terminal_pdf_url", ttl_seconds=effective_ttl) as span:
            url = storage_service.generate_presigned_url(manifest.pdf.key, ttl=effective_ttl)
            span.set("issued", bool(url))
        if not isinstance(url, str) or not url:
            return None
    except Exception as exc:
        # Never include the key or URL in the log line.
        logger.warning(
            "Could not attach terminal PDF URL for %s (%s)",
            job_id,
            type(exc).__name__,
        )
        return None
    result["pdf_url"] = url
    result["pdf_url_expires_at"] = int(time.time()) + effective_ttl
    return url


def terminal_pdf_link_fields(result: dict[str, Any]) -> dict[str, Any]:
    """Return only the additive terminal-link fields present in ``result``."""
    fields: dict[str, Any] = {}
    url = result.get("pdf_url")
    if isinstance(url, str) and url:
        fields["pdf_url"] = url
    expires_at = result.get("pdf_url_expires_at")
    if isinstance(expires_at, int) and not isinstance(expires_at, bool) and expires_at > 0:
        fields["pdf_url_expires_at"] = expires_at
    return fields
