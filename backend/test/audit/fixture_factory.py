"""Reusable, isolated fixture factory for the #2359 HTTP disposition sweep.

Every row created here is scoped to one run id (``audit2359-<runid>``) and is
deleted by :meth:`AuditFixtureFactory.cleanup`.  The factory only talks to the
database URL supplied by the caller (``backend/test/conftest.py`` forces a
``*_test`` database); it never reads production configuration.

The factory intentionally uses SQLAlchemy Core inserts rather than the API so a
single fixture can cover every domain in one transaction-free setup.  Tests then
exercise the real ASGI application against the committed rows.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable

from sqlalchemy import and_, delete, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

UTC = timezone.utc
SAMPLE_LATEX = r"""\documentclass[letterpaper,11pt]{article}
\usepackage[empty]{fullpage}
\begin{document}
\begin{center}\textbf{Audit Candidate}\\audit2359@example.test\end{center}
\section*{Experience}
\textbf{Engineer} at \textit{Fixture Corp} \hfill 2020--Present
\begin{itemize}\item Built deterministic local test fixtures.\end{itemize}
\end{document}
"""


def _jsonb(value: Any) -> Any:
    """Return a value SQLAlchemy's JSONB bind processor can serialise once."""

    return value


@dataclass
class AuditFixtureFactory:
    """Create and clean one isolated domain-fixture graph.

    Parameters
    ----------
    session_factory:
        Async session factory bound to the local test engine.
    run_id:
        Short unique run suffix.  The public prefix is always ``audit2359-``.
    """

    session_factory: async_sessionmaker[AsyncSession]
    run_id: str = field(default_factory=lambda: datetime.now(UTC).strftime("%Y%m%d%H%M%S") + secrets.token_hex(3))
    ids: dict[str, str] = field(default_factory=dict)
    emails: dict[str, str] = field(default_factory=dict)
    tokens: dict[str, str] = field(default_factory=dict)
    _inserted: list[tuple[str, dict[str, Any]]] = field(default_factory=list, repr=False)
    _setup_done: bool = field(default=False, repr=False)

    # ------------------------------------------------------------------ #
    # helpers
    # ------------------------------------------------------------------ #
    @property
    def prefix(self) -> str:
        return f"audit2359-{self.run_id}"

    @property
    def email_domain(self) -> str:
        return "audit2359.example.test"

    def email(self, cohort: str) -> str:
        return f"{self.prefix}-{cohort}@{self.email_domain}"

    def _table(self, name: str):
        from app.database.connection import Base

        return Base.metadata.tables[name]

    async def _insert(self, session: AsyncSession, table_name: str, values: dict[str, Any]) -> dict[str, Any]:
        table = self._table(table_name)
        pk = {col.name: values.get(col.name) for col in table.primary_key.columns if col.name in values}
        await session.execute(table.insert().values(**values))
        self._inserted.append((table_name, pk))
        return values

    async def _scalar(self, session: AsyncSession, sql: str, params: dict[str, Any] | None = None):
        result = await session.execute(text(sql), params or {})
        return result.scalar()

    async def _rows(self, session: AsyncSession, sql: str, params: dict[str, Any] | None = None):
        result = await session.execute(text(sql), params or {})
        return result.fetchall()

    # ------------------------------------------------------------------ #
    # setup
    # ------------------------------------------------------------------ #
    async def setup(self) -> "AuditFixtureFactory":
        if self._setup_done:
            return self
        # The local audit database is a long-lived snapshot and can lag the
        # model metadata even though the app test-schema guard passes.  Create
        # only missing tables (``checkfirst``) so this fixture is self-contained;
        # existing rows/schemas are never altered.
        from app.database import models as _models  # noqa: F401  (registers metadata)
        from app.database.connection import Base

        async with self.session_factory() as schema_session:
            connection = await schema_session.connection()
            await connection.run_sync(Base.metadata.create_all)
            await schema_session.commit()

        async with self.session_factory() as session:
            async with session.begin():
                await self._create_users(session)
                await self._create_billing(session)
                await self._create_resumes(session)
                await self._create_jobs(session)
                await self._create_tracker(session)
                await self._create_workspaces(session)
                await self._create_tenants(session)
                await self._create_content(session)
                await self._create_analytics(session)
                await self._create_admin(session)
        self._setup_done = True
        return self

    async def _create_users(self, session: AsyncSession) -> None:
        now = datetime.now(UTC)
        specs = {
            "free": dict(plan="free", status="active", role="user"),
            "basic": dict(plan="basic", status="active", role="user"),
            "pro": dict(plan="pro", status="active", role="user"),
            "byok": dict(plan="byok", status="active", role="user"),
            "admin": dict(plan="free", status="active", role="admin"),
            "admin2": dict(plan="free", status="active", role="admin"),
            "team_owner": dict(plan="team", status="active", role="user"),
            "team_member": dict(plan="team", status="active", role="user"),
            "outsider": dict(plan="free", status="active", role="user"),
            "target": dict(plan="free", status="active", role="user"),
        }
        for cohort, spec in specs.items():
            uid = str(uuid.uuid4())
            email = self.email(cohort)
            self.ids[f"user_{cohort}"] = uid
            self.emails[cohort] = email
            await self._insert(
                session,
                "users",
                {
                    "id": uid,
                    "email": email,
                    "name": f"Audit 2359 {cohort}",
                    "role": spec["role"],
                    "email_verified": True,
                    "subscription_plan": spec["plan"],
                    "subscription_status": spec["status"],
                    "trial_used": cohort != "free",
                    "auth_provider": "email",
                    "user_metadata": _jsonb({"audit2359": True, "cohort": cohort}),
                    "public_username": f"{self.prefix}-{cohort}".lower(),
                    "portfolio_enabled": cohort == "pro",
                    "created_at": now,
                },
            )
            token = f"audit2359_sess_{self.run_id}_{cohort}"
            self.tokens[cohort] = token
            await session.execute(
                text(
                    'INSERT INTO session (id, "userId", "expiresAt", token, "userAgent") '
                    "VALUES (:id, :uid, :exp, :tok, :ua)"
                ),
                {
                    "id": f"audit2359-{self.run_id}-{cohort}",
                    "uid": uid,
                    "exp": now + timedelta(days=2),
                    "tok": token,
                    "ua": "audit2359 local disposition sweep",
                },
            )

        # A second admin is required for two-person approval flows.
        for cohort in ("admin", "admin2"):
            await self._insert(
                session,
                "user_api_keys",
                {
                    "id": str(uuid.uuid4()),
                    "user_id": self.ids[f"user_{cohort}"],
                    "provider": "openai",
                    "encrypted_key": "audit2359-not-a-real-key",
                    "key_name": "audit2359 fake byok",
                    "is_active": True,
                    "created_at": now,
                },
            )

        # BYOK/developer key rows used by admin revocation paths.
        dev_key = f"lx_sk_{self.run_id}_{secrets.token_hex(8)}"
        dev_key_id = str(uuid.uuid4())
        self.ids["developer_key_id"] = dev_key_id
        self.tokens["developer_key"] = dev_key
        await self._insert(
            session,
            "developer_api_keys",
            {
                "id": dev_key_id,
                "user_id": self.ids["user_pro"],
                "key_hash": hashlib.sha256(dev_key.encode()).hexdigest(),
                "key_prefix": dev_key[:16],
                "name": f"{self.prefix}-developer-key",
                "scopes": ["compile", "optimize", "ats", "export"],
                "is_active": True,
                "created_at": now,
            },
        )

    async def _create_billing(self, session: AsyncSession) -> None:
        now = datetime.now(UTC)
        for cohort in ("basic", "pro", "byok", "team_owner", "team_member"):
            sub_id = str(uuid.uuid4())
            self.ids[f"subscription_{cohort}"] = sub_id
            await self._insert(
                session,
                "subscriptions",
                {
                    "id": sub_id,
                    "user_id": self.ids[f"user_{cohort}"],
                    "plan_id": self.ids.get(f"plan_{cohort}", "pro" if cohort == "pro" else cohort),
                    "status": "active",
                    "provider": "dodo",
                    "provider_subscription_id": f"{self.prefix}-sub-{cohort}",
                    "current_period_start": now - timedelta(days=10),
                    "current_period_end": now + timedelta(days=20),
                    "created_at": now,
                    "updated_at": now,
                },
            )
            await self._insert(
                session,
                "subscription_history",
                {
                    "id": str(uuid.uuid4()),
                    "user_id": self.ids[f"user_{cohort}"],
                    "subscription_id": sub_id,
                    "plan_id": cohort if cohort != "team_owner" else "team",
                    "status": "active",
                    "event_type": "subscription_created",
                    "reason": "audit2359_fixture",
                    "source": "billing",
                    "effective_at": now,
                },
            )
            await self._insert(
                session,
                "team_seats",
                {
                    "id": str(uuid.uuid4()),
                    "owner_user_id": self.ids["user_team_owner"],
                    "member_email": self.emails[cohort] if cohort != "team_owner" else self.email("team-member"),
                    "member_user_id": self.ids[f"user_{cohort}"],
                    "status": "active",
                    "invited_at": now,
                    "joined_at": now,
                    "created_at": now,
                },
            )

        payment_id = str(uuid.uuid4())
        self.ids["payment_id"] = payment_id
        await self._insert(
            session,
            "payments",
            {
                "id": payment_id,
                "user_id": self.ids["user_pro"],
                "subscription_id": self.ids["subscription_pro"],
                "provider": "dodo",
                "provider_payment_id": f"{self.prefix}-payment",
                "amount": 199900,
                "currency": "INR",
                "status": "succeeded",
                "created_at": now,
            },
        )
        alt_payment_id = str(uuid.uuid4())
        self.ids["payment_id_alt"] = alt_payment_id
        await self._insert(
            session,
            "payments",
            {
                "id": alt_payment_id,
                "user_id": self.ids["user_pro"],
                "subscription_id": self.ids["subscription_pro"],
                "provider": "dodo",
                "provider_payment_id": f"{self.prefix}-payment-alt",
                "amount": 100,
                "currency": "INR",
                "status": "succeeded",
                "created_at": now,
            },
        )

    async def _create_resumes(self, session: AsyncSession) -> None:
        now = datetime.now(UTC)
        template_id = str(uuid.uuid4())
        self.ids["template_id"] = template_id
        await self._insert(
            session,
            "resume_templates",
            {
                "id": template_id,
                "name": f"{self.prefix} Fixture Template",
                "description": "Isolated #2359 fixture template",
                "category": "audit2359",
                "tags": ["audit2359"],
                "latex_content": SAMPLE_LATEX,
                "is_active": True,
                "sort_order": 9999,
                "document_type": "resume",
                "created_at": now,
            },
        )

        resumes = {
            "resume": dict(title=f"{self.prefix} Primary Resume", content_source="manual_latex"),
            "resume_builder": dict(
                title=f"{self.prefix} Builder Resume",
                content_source="builder",
                builder_status="ready",
            ),
            "resume_archived": dict(title=f"{self.prefix} Archived Resume", archived=True),
            "resume_shared": dict(title=f"{self.prefix} Shared Resume", share=True),
            "resume_variant_parent": dict(title=f"{self.prefix} Variant Parent", builder=True),
            "resume_variant_child": dict(title=f"{self.prefix} Variant Child", builder=True),
        }
        for key, spec in resumes.items():
            rid = str(uuid.uuid4())
            self.ids[key if key != "resume" else "resume"] = rid
            share_token = None
            if spec.get("share"):
                share_token = f"{self.prefix}-share-{secrets.token_hex(8)}"
                self.ids["share_token"] = share_token
            await self._insert(
                session,
                "resumes",
                {
                    "id": rid,
                    "user_id": self.ids["user_pro"],
                    "title": spec["title"],
                    "latex_content": SAMPLE_LATEX,
                    "structured_content": _jsonb(
                        {"sections": [{"id": "audit2359", "title": "Experience", "items": []}]}
                    )
                    if spec.get("builder")
                    else None,
                    "structured_version": 1,
                    "content_revision": 1,
                    "selected_template_id": template_id if spec.get("builder") else None,
                    "content_source": spec.get("content_source", "manual_latex"),
                    "builder_status": spec.get("builder_status", "detached"),
                    "share_token": share_token,
                    "share_token_created_at": now if share_token else None,
                    "archived_at": now if spec.get("archived") else None,
                    "document_type": "resume",
                    "created_at": now,
                    "updated_at": now,
                },
            )
        self.ids["resume_variant_child"] = self.ids["resume_variant_child"]
        await session.execute(
            text("UPDATE resumes SET parent_resume_id = :parent, variant_visibility = :vis WHERE id = :child"),
            {
                "parent": self.ids["resume_variant_parent"],
                "vis": json.dumps({"experience": {"hidden": []}}),
                "child": self.ids["resume_variant_child"],
            },
        )

        # Builder/import/engine rows.
        import_id = str(uuid.uuid4())
        self.ids["import_id"] = import_id
        await self._insert(
            session,
            "resume_pdf_imports",
            {
                "id": import_id,
                "user_id": self.ids["user_pro"],
                "resume_id": self.ids["resume"],
                "filename": f"{self.prefix}.pdf",
                "source_sha256": hashlib.sha256(self.prefix.encode()).hexdigest(),
                "size_bytes": len(b"%PDF-1.4\n% audit2359 fixture\n"),
                "original_pdf": b"%PDF-1.4\n% audit2359 fixture\n",
                "structured_seed": _jsonb({"basics": {"name": "Audit Candidate"}}),
                "extraction_status": "completed",
                "expires_at": now + timedelta(days=2),
                "created_at": now,
            },
        )

        opt_id = str(uuid.uuid4())
        self.ids["optimization_id"] = opt_id
        await self._insert(
            session,
            "optimizations",
            {
                "id": opt_id,
                "user_id": self.ids["user_pro"],
                "resume_id": self.ids["resume"],
                "job_description": "Audit2359 local fixture job description",
                "original_latex": SAMPLE_LATEX,
                "optimized_latex": SAMPLE_LATEX,
                "provider": "openai",
                "model": "audit2359-local",
                "tokens_used": 10,
                "optimization_time": 0.01,
                "ats_score": 80,
                "ats_score_before": 70,
                "ats_score_after": 80,
                "industry": "technology",
                "profile": "professional",
                "changes_made": _jsonb([{"type": "fixture"}]),
                "created_at": now,
            },
        )

        run_id = f"{self.prefix}-opt-run"
        self.ids["optimization_run_id"] = run_id

        version_id = str(uuid.uuid4())
        self.ids["element_version_id"] = version_id
        await self._insert(
            session,
            "resume_element_versions",
            {
                "id": version_id,
                "user_id": self.ids["user_pro"],
                "resume_id": self.ids["resume"],
                "element_key": "experience.0.bullet.0",
                "element_type": "bullet",
                "content": "Built deterministic audit fixtures.",
                "content_hash": hashlib.sha256(b"fixture").hexdigest(),
                "root_version_id": version_id,
                "operation": "create",
                "source": "manual",
                "provenance": _jsonb({"audit2359": True}),
                "created_at": now,
            },
        )

        suggestion_id = f"{self.prefix}-suggestion"
        self.ids["suggestion_id"] = suggestion_id
        await self._insert(
            session,
            "resume_suggestion_decisions",
            {
                "id": str(uuid.uuid4()),
                "resume_id": self.ids["resume"],
                "suggestion_id": suggestion_id,
                "status": "accepted",
                "decided_by_user_id": self.ids["user_pro"],
                "decided_by_role": "owner",
                "expected_content_sha256": hashlib.sha256(SAMPLE_LATEX.encode()).hexdigest(),
                "result_content": SAMPLE_LATEX,
                "created_at": now,
            },
        )

        collab_id = str(uuid.uuid4())
        self.ids["collaborator_id"] = self.ids["user_outsider"]
        await self._insert(
            session,
            "resume_collaborators",
            {
                "id": collab_id,
                "resume_id": self.ids["resume"],
                "user_id": self.ids["user_outsider"],
                "role": "viewer",
                "invited_by": self.ids["user_pro"],
                "joined_at": now,
                "created_at": now,
            },
        )

        comment_id = str(uuid.uuid4())
        self.ids["comment_id"] = comment_id
        await self._insert(
            session,
            "resume_comments",
            {
                "id": comment_id,
                "resume_id": self.ids["resume"],
                "author_id": self.ids["user_pro"],
                "content": "Audit2359 fixture comment",
                "line_number": 1,
                "resolved": False,
                "created_at": now,
                "updated_at": now,
            },
        )
        review_id = str(uuid.uuid4())
        self.ids["review_comment_id"] = review_id
        await self._insert(
            session,
            "resume_review_comments",
            {
                "id": review_id,
                "resume_id": self.ids["resume_shared"],
                "share_token_hash": hashlib.sha256(self.ids["share_token"].encode()).hexdigest(),
                "reviewer_label": "Reviewer AUDIT",
                "content": "Audit2359 public review comment",
                "line_number": 1,
                "resolved": False,
                "created_at": now,
                "updated_at": now,
            },
        )

        cover_id = str(uuid.uuid4())
        self.ids["cover_letter_id"] = cover_id
        await self._insert(
            session,
            "cover_letters",
            {
                "id": cover_id,
                "user_id": self.ids["user_pro"],
                "resume_id": self.ids["resume"],
                "job_description": "Audit2359 cover letter fixture",
                "company_name": "Fixture Corp",
                "role_title": "Engineer",
                "tone": "formal",
                "length_preference": "3_paragraphs",
                "latex_content": SAMPLE_LATEX,
                "created_at": now,
                "updated_at": now,
            },
        )

        prep_id = str(uuid.uuid4())
        self.ids["interview_prep_id"] = prep_id
        await self._insert(
            session,
            "interview_prep",
            {
                "id": prep_id,
                "user_id": self.ids["user_pro"],
                "resume_id": self.ids["resume"],
                "job_description": "Audit2359 interview fixture",
                "company_name": "Fixture Corp",
                "role_title": "Engineer",
                "questions": _jsonb([{"question": "Audit fixture question?"}]),
                "created_at": now,
                "updated_at": now,
            },
        )

        bullet_id = str(uuid.uuid4())
        self.ids["bullet_variant_id"] = bullet_id
        await self._insert(
            session,
            "bullet_variant_sets",
            {
                "id": bullet_id,
                "user_id": self.ids["user_pro"],
                "resume_id": self.ids["resume"],
                "source_text": "Built audit fixtures.",
                "source_hash": hashlib.sha256(b"source").hexdigest(),
                "job_context_hash": hashlib.sha256(b"context").hexdigest(),
                "target_label": "Audit",
                "options": _jsonb(["Built audit fixtures."]),
                "created_at": now,
                "updated_at": now,
            },
        )

    async def _create_jobs(self, session: AsyncSession) -> None:
        now = datetime.now(UTC)
        job_id = f"{self.prefix}-job"
        self.ids["job_id"] = job_id
        compilation_id = str(uuid.uuid4())
        self.ids["compilation_id"] = compilation_id
        await self._insert(
            session,
            "compilations",
            {
                "id": compilation_id,
                "user_id": self.ids["user_pro"],
                "resume_id": self.ids["resume"],
                "job_id": job_id,
                "status": "completed",
                "pdf_path": f"audit2359/{self.run_id}/fixture.pdf",
                "artifact_branch": "candidate",
                "artifact_accepted": True,
                "compilation_time": 0.01,
                "plan_family": "pro",
                "compiler": "pdflatex",
                "template_id": self.ids["template_id"],
                "pdf_size": 128,
                "page_count": 1,
                "section_count": 1,
                "error_class": "unknown",
                "created_at": now,
            },
        )
        finalization_id = str(uuid.uuid4())
        self.ids["job_finalization_id"] = finalization_id
        await self._insert(
            session,
            "job_finalizations",
            {
                "id": finalization_id,
                "job_id": job_id,
                "user_id": self.ids["user_pro"],
                "job_type": "compile",
                "compilation_id": compilation_id,
                "resume_id": self.ids["resume"],
                "owner_epoch": 1,
                "state": "completed",
                "terminal_result": "success",
                "result_payload": _jsonb({"pdf_path": f"audit2359/{self.run_id}/fixture.pdf"}),
                "pdf_path": f"audit2359/{self.run_id}/fixture.pdf",
                "pdf_sha256": hashlib.sha256(b"audit2359-pdf").hexdigest(),
                "pdf_size": 128,
                "expires_at": now + timedelta(days=2),
                "decided_at": now,
                "created_at": now,
                "updated_at": now,
            },
        )
        run_id = f"{self.prefix}-opt-run"
        self.ids["optimization_run_id"] = run_id
        await self._insert(
            session,
            "resume_optimization_runs",
            {
                "id": run_id,
                "job_id": job_id,
                "resume_id": self.ids["resume"],
                "user_id": self.ids["user_pro"],
                "base_revision": 1,
                "source_sha256": hashlib.sha256(SAMPLE_LATEX.encode()).hexdigest(),
                "context_hash": hashlib.sha256(b"audit2359-context").hexdigest(),
                "effort": "standard",
                "provider": "openai",
                "model": "audit2359-local",
                "credential_scope": "platform",
                "status": "completed",
                "snapshot": _jsonb({"revision": 1}),
                "context_payload": _jsonb({"job_description": "fixture"}),
                "budget": _jsonb({"max_tokens": 100}),
                "result": _jsonb({"change_count": 0}),
                "decisions": _jsonb({}),
                "expires_at": now + timedelta(days=2),
                "created_at": now,
                "updated_at": now,
            },
        )

        failed_job = f"{self.prefix}-failed-job"
        self.ids["failed_job_id"] = failed_job
        await self._insert(
            session,
            "compilations",
            {
                "id": str(uuid.uuid4()),
                "user_id": self.ids["user_pro"],
                "resume_id": self.ids["resume"],
                "job_id": failed_job,
                "status": "failed",
                "artifact_branch": "draft",
                "artifact_accepted": False,
                "error_message": "audit2359 deterministic fixture failure",
                "error_class": "syntax",
                "plan_family": "pro",
                "compiler": "pdflatex",
                "created_at": now,
            },
        )
        await self._insert(
            session,
            "job_finalizations",
            {
                "id": str(uuid.uuid4()),
                "job_id": failed_job,
                "user_id": self.ids["user_pro"],
                "job_type": "compile",
                "resume_id": self.ids["resume"],
                "owner_epoch": 1,
                "state": "failed",
                "terminal_result": "failure",
                "failure_code": "audit2359_fixture",
                "expires_at": now + timedelta(days=2),
                "decided_at": now,
                "created_at": now,
                "updated_at": now,
            },
        )

        batch_id = f"{self.prefix}-batch"
        self.ids["batch_id"] = batch_id
        artifact_id = f"{self.prefix}-artifact"
        self.ids["artifact_id"] = artifact_id
        await self._insert(
            session,
            "render_artifact_manifests",
            {
                "artifact_id": artifact_id,
                "job_id": job_id,
                "owner_epoch": 1,
                "owner_token_sha256": hashlib.sha256(b"audit2359-owner").hexdigest(),
                "owner_scope_kind": "user",
                "manifest_key": f"audit2359/{self.run_id}/manifest.json",
                "pdf_key": f"audit2359/{self.run_id}/fixture.pdf",
                "synctex_key": f"audit2359/{self.run_id}/fixture.synctex.gz",
                "geometry_key": f"audit2359/{self.run_id}/fixture.geometry.json",
                "payload": _jsonb({"pages": 1}),
                "created_at": now,
                "expires_at": now + timedelta(days=2),
            },
        )

        delivery_id = str(uuid.uuid4())
        self.ids["email_delivery_id"] = delivery_id
        await self._insert(
            session,
            "document_email_deliveries",
            {
                "id": delivery_id,
                "user_id": self.ids["user_pro"],
                "resume_id": self.ids["resume"],
                "compilation_id": compilation_id,
                "recipient_email": self.email("delivery"),
                "idempotency_key": f"{self.prefix}-delivery",
                "provider": "resend",
                "status": "accepted",
                "attempts": 1,
                "accepted_at": now,
                "created_at": now,
                "updated_at": now,
            },
        )

    async def _create_tracker(self, session: AsyncSession) -> None:
        now = datetime.now(UTC)
        app_id = str(uuid.uuid4())
        self.ids["tracker_app_id"] = app_id
        await self._insert(
            session,
            "job_applications",
            {
                "id": app_id,
                "user_id": self.ids["user_pro"],
                "company_name": "Fixture Corp",
                "role_title": "Audit Engineer",
                "status": "applied",
                "resume_id": self.ids["resume"],
                "ats_score_at_submission": 80,
                "job_description_text": "Audit2359 tracker fixture",
                "job_url": "https://example.test/audit2359",
                "notes": "audit2359 local fixture",
                "created_at": now,
                "applied_at": now,
                "updated_at": now,
            },
        )
        interview_id = str(uuid.uuid4())
        self.ids["interview_id"] = interview_id
        await self._insert(
            session,
            "application_interviews",
            {
                "id": interview_id,
                "user_id": self.ids["user_pro"],
                "application_id": app_id,
                "round_name": "Audit Round",
                "interview_format": "video",
                "starts_at": now + timedelta(days=1),
                "duration_minutes": 30,
                "timezone": "UTC",
                "location": "Local",
                "interviewers": _jsonb([{"name": "Audit Interviewer"}]),
                "notes": "audit2359 fixture",
                "created_at": now,
                "updated_at": now,
            },
        )
        reminder_id = str(uuid.uuid4())
        self.ids["reminder_id"] = reminder_id
        await self._insert(
            session,
            "application_reminders",
            {
                "id": reminder_id,
                "user_id": self.ids["user_pro"],
                "application_id": app_id,
                "remind_at": now + timedelta(days=1),
                "note": "Audit2359 reminder",
                "created_at": now,
            },
        )
        company_id = str(uuid.uuid4())
        self.ids["company_id"] = company_id
        await self._insert(
            session,
            "tracker_companies",
            {
                "id": company_id,
                "user_id": self.ids["user_pro"],
                "name": f"{self.prefix} Fixture Corp",
                "website": "https://example.test",
                "notes": "audit2359 fixture",
                "created_at": now,
            },
        )
        contact_id = str(uuid.uuid4())
        self.ids["contact_id"] = contact_id
        await self._insert(
            session,
            "tracker_contacts",
            {
                "id": contact_id,
                "user_id": self.ids["user_pro"],
                "company_id": company_id,
                "name": "Audit Contact",
                "role_title": "Recruiter",
                "email": self.email("contact"),
                "phone": "+10000000000",
                "linkedin_url": "https://example.test/audit2359",
                "notes": "audit2359 fixture",
                "created_at": now,
                "updated_at": now,
            },
        )
        saved_job_id = str(uuid.uuid4())
        self.ids["saved_job_id"] = saved_job_id
        await self._insert(
            session,
            "saved_jobs",
            {
                "id": saved_job_id,
                "user_id": self.ids["user_pro"],
                "company_name": "Fixture Corp",
                "role_title": "Saved Audit Role",
                "job_url": "https://example.test/saved",
                "job_description_text": "Audit2359 saved job",
                "notes": "audit2359 fixture",
                "created_at": now,
                "updated_at": now,
            },
        )
        alert_id = str(uuid.uuid4())
        self.ids["job_alert_id"] = alert_id
        await self._insert(
            session,
            "job_alerts",
            {
                "id": alert_id,
                "user_id": self.ids["user_pro"],
                "query": "Audit Engineer",
                "company_name": "Fixture Corp",
                "location": "Remote",
                "source_url": "https://example.test/alerts",
                "frequency": "daily",
                "active": True,
                "created_at": now,
                "updated_at": now,
            },
        )
        submission_id = str(uuid.uuid4())
        self.ids["submission_id"] = submission_id
        await self._insert(
            session,
            "application_submissions",
            {
                "id": submission_id,
                "user_id": self.ids["user_pro"],
                "resume_id": self.ids["resume"],
                "job_tracker_id": app_id,
                "platform": "manual",
                "application_url": "https://example.test/apply",
                "job_title": "Audit Engineer",
                "company_name": "Fixture Corp",
                "status": "pending",
                "created_at": now,
            },
        )

    async def _create_workspaces(self, session: AsyncSession) -> None:
        now = datetime.now(UTC)
        workspace_id = str(uuid.uuid4())
        self.ids["workspace_id"] = workspace_id
        await self._insert(
            session,
            "workspaces",
            {
                "id": workspace_id,
                "name": f"{self.prefix} Workspace",
                "owner_id": self.ids["user_pro"],
                "plan_id": "pro",
                "max_members": 5,
                "created_at": now,
                "updated_at": now,
            },
        )
        await self._insert(
            session,
            "workspace_members",
            {
                "workspace_id": workspace_id,
                "user_id": self.ids["user_pro"],
                "role": "owner",
                "invited_by": self.ids["user_pro"],
                "invited_at": now,
                "joined_at": now,
            },
        )
        await self._insert(
            session,
            "workspace_members",
            {
                "workspace_id": workspace_id,
                "user_id": self.ids["user_team_member"],
                "role": "viewer",
                "invited_by": self.ids["user_pro"],
                "invited_at": now,
                "joined_at": now,
            },
        )
        await self._insert(
            session,
            "workspace_resumes",
            {
                "workspace_id": workspace_id,
                "resume_id": self.ids["resume"],
                "shared_by": self.ids["user_pro"],
                "shared_at": now,
            },
        )
        note_id = str(uuid.uuid4())
        self.ids["recruiter_note_id"] = note_id
        await self._insert(
            session,
            "recruiter_notes",
            {
                "id": note_id,
                "workspace_id": workspace_id,
                "resume_id": self.ids["resume"],
                "author_id": self.ids["user_pro"],
                "content": "Audit2359 recruiter note",
                "created_at": now,
                "updated_at": now,
            },
        )

    async def _create_tenants(self, session: AsyncSession) -> None:
        now = datetime.now(UTC)
        tenant_id = str(uuid.uuid4())
        self.ids["tenant_id"] = tenant_id
        await self._insert(
            session,
            "tenants",
            {
                "id": tenant_id,
                "slug": f"{self.prefix}-tenant",
                "name": f"{self.prefix} Tenant",
                "owner_id": self.ids["user_team_owner"],
                "plan_id": "team",
                "max_members": 5,
                "active": True,
                "created_at": now,
            },
        )
        for cohort, role in (("team_owner", "owner"), ("team_member", "member")):
            await self._insert(
                session,
                "tenant_members",
                {
                    "tenant_id": tenant_id,
                    "user_id": self.ids[f"user_{cohort}"],
                    "role": role,
                    "joined_at": now,
                },
            )
        await self._insert(
            session,
            "tenant_domain_events",
            {
                "id": str(uuid.uuid4()),
                "tenant_id": tenant_id,
                "domain": "audit2359.example.test",
                "event_type": "verified",
                "checked_at": now,
            },
        )
        self.ids["team_join_token"] = f"{self.prefix}-join-token"

    async def _create_content(self, session: AsyncSession) -> None:
        now = datetime.now(UTC)
        snippet_id = str(uuid.uuid4())
        self.ids["snippet_id"] = snippet_id
        await self._insert(
            session,
            "snippets",
            {
                "id": snippet_id,
                "author_id": self.ids["user_pro"],
                "title": f"{self.prefix} Snippet",
                "description": "Audit2359 snippet",
                "content": "\\section*{Audit2359}",
                "category": "audit2359",
                "tags": ["audit2359"],
                "is_official": False,
                "created_at": now,
                "updated_at": now,
            },
        )
        macro_id = str(uuid.uuid4())
        self.ids["macro_id"] = macro_id
        await self._insert(
            session,
            "user_macros",
            {
                "id": macro_id,
                "user_id": self.ids["user_pro"],
                "name": f"{self.prefix} Macro",
                "description": "Audit2359 macro",
                "shortcut": "a2359",
                "actions": _jsonb([{"type": "insert", "text": "audit2359"}]),
                "script": "return 'audit2359'",
                "script_version": 1,
                "script_hash": hashlib.sha256(b"return 'audit2359'").hexdigest(),
                "created_at": now,
                "updated_at": now,
            },
        )
        analysis_id = str(uuid.uuid4())
        self.ids["career_analysis_id"] = analysis_id
        await self._insert(
            session,
            "career_analyses",
            {
                "id": analysis_id,
                "user_id": self.ids["user_pro"],
                "resume_id": self.ids["resume"],
                "target_role_freetext": "Audit Engineer",
                "current_skills": ["Python"],
                "gap_skills": ["Audit"],
                "skill_taxonomy": "esco",
                "timeline_months": 12,
                "llm_analysis": "audit2359 fixture",
                "created_at": now,
            },
        )

    async def _create_analytics(self, session: AsyncSession) -> None:
        now = datetime.now(UTC)
        for action in ("page_view", "compile", "optimize", "signup_completed"):
            await self._insert(
                session,
                "usage_analytics",
                {
                    "id": str(uuid.uuid4()),
                    "user_id": self.ids["user_pro"],
                    "action": action,
                    "resource_type": "audit2359",
                    "event_metadata": _jsonb({"audit2359": True}),
                    "created_at": now,
                },
            )
        for event in ("signup_started", "signup_completed"):
            await self._insert(
                session,
                "signup_funnel_events",
                {
                    "id": str(uuid.uuid4()),
                    "user_id": self.ids["user_pro"],
                    "event": event,
                    "provider": "email",
                    "created_at": now,
                },
            )
        trial_id = str(uuid.uuid4())
        self.ids["device_trial_id"] = trial_id
        await session.execute(
            text(
                "INSERT INTO device_trials (id, device_fingerprint, usage_count, blocked, created_at) "
                "VALUES (:id, :fp, 1, false, :created)"
            ),
            {"id": trial_id, "fp": f"{self.prefix}-device", "created": now},
        )
        await self._insert(
            session,
            "trial_attributions",
            {
                "id": str(uuid.uuid4()),
                "trial_id": trial_id,
                "user_id": self.ids["user_pro"],
                "consent_granted": True,
                "acquisition_source": "audit2359",
                "plan_id": "pro",
                "trial_started_at": now,
                "created_at": now,
                "updated_at": now,
            },
        )

    async def _create_admin(self, session: AsyncSession) -> None:
        now = datetime.now(UTC)
        approval_id = str(uuid.uuid4())
        self.ids["approval_id"] = approval_id
        await self._insert(
            session,
            "admin_approvals",
            {
                "id": approval_id,
                "request_type": "bulk_entitlement_change",
                "resource_type": "entitlement_bulk",
                "resource_id": None,
                "payload_hash": hashlib.sha256(self.prefix.encode()).hexdigest(),
                "payload": _jsonb({"changes": []}),
                "reason": "Audit2359 local fixture approval",
                "status": "pending",
                "requested_by": self.ids["user_admin"],
                "expires_at": now + timedelta(hours=1),
                "created_at": now,
                "updated_at": now,
            },
        )
        alert_id = str(uuid.uuid4())
        self.ids["admin_alert_id"] = alert_id
        await self._insert(
            session,
            "admin_alerts",
            {
                "id": alert_id,
                "kind": "audit2359",
                "severity": "medium",
                "owner": "audit",
                "title": f"{self.prefix} Alert",
                "dedupe_key": f"{self.prefix}-alert",
                "payload": _jsonb({"audit2359": True}),
                "state": "open",
                "first_seen_at": now,
                "last_seen_at": now,
                "created_at": now,
                "updated_at": now,
            },
        )
        incident_id = str(uuid.uuid4())
        self.ids["admin_incident_id"] = incident_id
        await self._insert(
            session,
            "admin_incidents",
            {
                "id": incident_id,
                "status": "open",
                "severity": "medium",
                "title": f"{self.prefix} Incident",
                "summary": "Audit2359 local fixture incident",
                "services": _jsonb(["audit"]),
                "owner": "audit",
                "links": _jsonb([]),
                "related_alert_keys": _jsonb([]),
                "started_at": now,
                "created_by": self.ids["user_admin"],
                "updated_by": self.ids["user_admin"],
                "created_at": now,
                "updated_at": now,
            },
        )
        saved_view_id = str(uuid.uuid4())
        self.ids["admin_saved_view_id"] = saved_view_id
        await self._insert(
            session,
            "admin_saved_views",
            {
                "id": saved_view_id,
                "owner_user_id": self.ids["user_admin"],
                "name": f"{self.prefix} View",
                "name_key": f"{self.prefix}-view",
                "scope": "analytics",
                "filters": _jsonb({}),
                "columns": _jsonb(["email"]),
                "shared": False,
                "is_default": False,
                "created_at": now,
                "updated_at": now,
            },
        )
        segment_id = str(uuid.uuid4())
        self.ids["admin_segment_id"] = segment_id
        await self._insert(
            session,
            "admin_segments",
            {
                "id": segment_id,
                "owner_user_id": self.ids["user_admin"],
                "name": f"{self.prefix} Segment",
                "name_key": f"{self.prefix}-segment",
                "description": "Audit2359 fixture segment",
                "definition": _jsonb({"rules": []}),
                "shared": False,
                "created_at": now,
                "updated_at": now,
            },
        )
        experiment_id = str(uuid.uuid4())
        self.ids["admin_experiment_id"] = experiment_id
        await self._insert(
            session,
            "admin_experiments",
            {
                "id": experiment_id,
                "experiment_key": f"audit2359_experiment_{self.run_id}",
                "name": f"{self.prefix} Experiment",
                "hypothesis": "Audit2359 fixture hypothesis for local disposition coverage",
                "primary_metric": "activation",
                "guardrail_metrics": _jsonb(["compile_success"]),
                "variants": _jsonb([{"key": "control", "weight": 50}, {"key": "test", "weight": 50}]),
                "minimum_sample_per_variant": 10,
                "status": "preregistered",
                "registration_hash": hashlib.sha256(b"audit2359-experiment").hexdigest(),
                "created_by": self.ids["user_admin"],
                "created_at": now,
                "updated_at": now,
            },
        )
        gdpr_request_id = str(uuid.uuid4())
        self.ids["gdpr_request_id"] = gdpr_request_id
        await self._insert(
            session,
            "gdpr_requests",
            {
                "id": gdpr_request_id,
                "user_id": self.ids["user_outsider"],
                "request_type": "deletion",
                "status": "approved",
                "legal_review_status": "approved",
                "identity_verified_at": now,
                "reauthenticated_at": now,
                "confirmed_at": now,
                "legal_reviewed_by": self.ids["user_admin"],
                "legal_reviewed_at": now,
                "legal_review_note": "Audit2359 fixture review",
                "attempts": 0,
                "created_at": now,
                "updated_at": now,
            },
        )
        legal_case_id = str(uuid.uuid4())
        self.ids["legal_case_id"] = legal_case_id
        await self._insert(
            session,
            "legal_cases",
            {
                "id": legal_case_id,
                "case_number": f"AUDIT2359-{self.run_id[:24]}",
                "title": "Audit2359 local fixture legal case",
                "created_by": self.ids["user_admin"],
                "created_by_email": self.emails["admin"],
                "created_at": now,
            },
        )
        hold_id = str(uuid.uuid4())
        self.ids["legal_hold_id"] = hold_id
        await self._insert(
            session,
            "gdpr_legal_holds",
            {
                "id": hold_id,
                "case_id": legal_case_id,
                "user_id": self.ids["user_outsider"],
                "scope_type": "user",
                "scope_id": self.ids["user_outsider"],
                "active": True,
                "reason": "Audit2359 local fixture legal hold",
                "placed_by": self.ids["user_admin"],
                "placed_email": self.emails["admin"],
                "placed_at": now,
            },
        )
        refund_id = str(uuid.uuid4())
        self.ids["refund_request_id"] = refund_id
        await self._insert(
            session,
            "admin_refund_requests",
            {
                "id": refund_id,
                "payment_id": self.ids["payment_id"],
                "status": "pending",
                "amount": 100,
                "currency": "INR",
                "tax_inclusive": True,
                "reason": "Audit2359 fixture refund",
                "requested_by": self.ids["user_admin"],
                "requested_email": self.emails["admin"],
                "requested_at": now,
                "updated_at": now,
            },
        )
        abuse_id = str(uuid.uuid4())
        self.ids["abuse_item_id"] = abuse_id
        await self._insert(
            session,
            "abuse_review_items",
            {
                "id": abuse_id,
                "signal_type": "blocked_device",
                "subject_type": "device",
                "subject_key": f"{self.prefix}-device",
                "severity": "medium",
                "status": "open",
                "dedupe_key": f"{self.prefix}-abuse",
                "occurrence_count": 1,
                "window_days": 30,
                "first_seen_at": now,
                "last_seen_at": now,
                "evidence": _jsonb({"audit2359": True}),
                "evidence_links": _jsonb([]),
                "created_at": now,
                "updated_at": now,
            },
        )
        cohort_id = str(uuid.uuid4())
        self.ids["cohort_id"] = cohort_id
        await self._insert(
            session,
            "feature_cohorts",
            {
                "id": cohort_id,
                "key": f"{self.prefix}-cohort",
                "name": f"{self.prefix} Cohort",
                "description": "Audit2359 fixture cohort",
                "minimum_size": 5,
                "sync_state": "never_synced",
                "created_at": now,
                "updated_at": now,
            },
        )
        await self._insert(
            session,
            "feature_flags",
            {
                "key": f"audit2359_flag_{self.run_id}",
                "enabled": True,
                "label": f"{self.prefix} flag",
                "description": "Audit2359 local fixture flag",
            },
        )
        await self._insert(
            session,
            "feature_cohort_flag_mappings",
            {
                "cohort_id": cohort_id,
                "flag_key": f"audit2359_flag_{self.run_id}",
                "created_at": now,
            },
        )

    # ------------------------------------------------------------------ #
    # cleanup
    # ------------------------------------------------------------------ #
    async def cleanup(self) -> dict[str, int]:
        """Delete every tracked row and return leftover counts (all must be 0)."""

        async with self.session_factory() as session:
            # Delete tracked rows in reverse insertion order.  This handles
            # explicit dependencies without guessing the full FK graph.
            async with session.begin():
                # Audit-only cleanup: bypass append-only guard triggers on the
                # local test database so a test fixture can be fully removed.
                # ``SET LOCAL`` is scoped to this transaction and this database
                # session; it does not change cluster configuration.
                await session.execute(text("SET LOCAL session_replication_role = replica"))
                for table_name, pk in reversed(self._inserted):
                    table = self._table(table_name)
                    clauses = []
                    for column in table.primary_key.columns:
                        if column.name in pk:
                            clauses.append(column == pk[column.name])
                    if clauses:
                        await session.execute(delete(table).where(and_(*clauses)))

                # Endpoint-created rows are scoped by the run prefix.  Delete
                # these explicitly before the users so FK SET NULL rows cannot
                # survive as leftovers.
                prefix_like = f"%{self.prefix}%"
                user_ids = [uid for key, uid in self.ids.items() if key.startswith("user_")]
                if user_ids:
                    for table_name, column in (
                        ("resumes", "user_id"),
                        ("compilations", "user_id"),
                        ("job_finalizations", "user_id"),
                        ("optimizations", "user_id"),
                        ("resume_pdf_imports", "user_id"),
                        ("resume_optimization_runs", "user_id"),
                        ("resume_element_versions", "user_id"),
                        ("resume_suggestion_decisions", "decided_by_user_id"),
                        ("resume_comments", "author_id"),
                        ("cover_letters", "user_id"),
                        ("interview_prep", "user_id"),
                        ("bullet_variant_sets", "user_id"),
                        ("job_applications", "user_id"),
                        ("application_interviews", "user_id"),
                        ("application_reminders", "user_id"),
                        ("tracker_companies", "user_id"),
                        ("tracker_contacts", "user_id"),
                        ("saved_jobs", "user_id"),
                        ("job_alerts", "user_id"),
                        ("application_submissions", "user_id"),
                        ("workspaces", "owner_id"),
                        ("recruiter_notes", "author_id"),
                        ("tenants", "owner_id"),
                        ("snippets", "author_id"),
                        ("user_macros", "user_id"),
                        ("career_analyses", "user_id"),
                        ("usage_analytics", "user_id"),
                        ("signup_funnel_events", "user_id"),
                        ("trial_attributions", "user_id"),
                        ("document_email_deliveries", "user_id"),
                        ("admin_user_notes", "target_user_id"),
                        ("admin_user_tags", "target_user_id"),
                        ("admin_view_as_sessions", "target_user_id"),
                    ):
                        await session.execute(
                            text(f'DELETE FROM "{table_name}" WHERE {column}::text = ANY(CAST(:uids AS text[]))'),
                            {"uids": user_ids},
                        )

                # Prefix-scoped globals, children before parents.
                await session.execute(
                    text("DELETE FROM admin_saved_views WHERE name LIKE 'audit2359%'")
                )
                await session.execute(
                    text("DELETE FROM admin_segments WHERE name LIKE 'audit2359%'")
                )
                await session.execute(
                    text(
                        "DELETE FROM feature_cohort_members WHERE cohort_id IN "
                        "(SELECT id FROM feature_cohorts WHERE key LIKE :p)"
                    ),
                    {"p": prefix_like},
                )
                await session.execute(
                    text(
                        "DELETE FROM feature_cohort_flag_mappings WHERE cohort_id IN "
                        "(SELECT id FROM feature_cohorts WHERE key LIKE :p)"
                    ),
                    {"p": prefix_like},
                )
                for table_name, where in (
                    ("resume_templates", "name LIKE :p"),
                    ("snippets", "title LIKE :p"),
                    ("feature_cohorts", "key LIKE :p"),
                    ("admin_experiments", "experiment_key LIKE :p"),
                    ("admin_saved_views", "name LIKE :p"),
                    ("admin_segments", "name LIKE :p"),
                    ("admin_alerts", "title LIKE :p"),
                    ("admin_incidents", "title LIKE :p"),
                    ("abuse_review_items", "subject_key LIKE :p"),
                    ("device_trials", "device_fingerprint LIKE :p"),
                ):
                    await session.execute(text(f'DELETE FROM "{table_name}" WHERE {where}'), {"p": prefix_like})

                # Sessions then users.
                await session.execute(
                    text("DELETE FROM session WHERE token LIKE :p OR id LIKE :p"), {"p": prefix_like}
                )
                if user_ids:
                    await session.execute(text("DELETE FROM users WHERE id = ANY(CAST(:uids AS uuid[]))"), {"uids": user_ids})

            return await self.leftover_counts(session)

    async def leftover_counts(self, session: AsyncSession | None = None) -> dict[str, int]:
        """Count every fixture-scoped row that survived cleanup."""

        async def _counts(s: AsyncSession) -> dict[str, int]:
            checks = {
                "users": ("users", "email LIKE :p"),
                "session": ("session", "token LIKE :p OR id LIKE :p"),
                "resumes": ("resumes", "title LIKE :p"),
                "compilations": ("compilations", "job_id LIKE :p"),
                "job_finalizations": ("job_finalizations", "job_id LIKE :p"),
                "resume_templates": ("resume_templates", "name LIKE :p"),
                "snippets": ("snippets", "title LIKE :p"),
                "feature_cohorts": ("feature_cohorts", "key LIKE :p"),
                "admin_experiments": ("admin_experiments", "experiment_key LIKE :p"),
                "admin_saved_views": ("admin_saved_views", "name LIKE 'audit2359%'"),
                "admin_segments": ("admin_segments", "name LIKE 'audit2359%'"),
                "admin_alerts": ("admin_alerts", "title LIKE :p"),
                "admin_incidents": ("admin_incidents", "title LIKE :p"),
                "abuse_review_items": ("abuse_review_items", "subject_key LIKE :p"),
            }
            out: dict[str, int] = {}
            for label, (table, where) in checks.items():
                try:
                    value = await s.scalar(text(f'SELECT count(*) FROM "{table}" WHERE {where}'), {"p": prefix_like})
                    out[label] = int(value or 0)
                except Exception:
                    out[label] = -1
            return out

        prefix_like = f"%{self.prefix}%"
        if session is not None:
            return await _counts(session)
        async with self.session_factory() as s:
            return await _counts(s)

    # ------------------------------------------------------------------ #
    # helpers for tests
    # ------------------------------------------------------------------ #
    def headers(self, cohort: str) -> dict[str, str]:
        if cohort == "anonymous":
            return {}
        if cohort not in self.tokens:
            raise KeyError(f"unknown audit cohort {cohort!r}")
        return {"Authorization": f"Bearer {self.tokens[cohort]}"}

    def fixture_ids(self) -> dict[str, Any]:
        return dict(self.ids)

    async def count_rows(self, table_name: str, where_sql: str, params: dict[str, Any] | None = None) -> int:
        async with self.session_factory() as session:
            value = await session.scalar(text(f'SELECT count(*) FROM "{table_name}" WHERE {where_sql}'), params or {})
            return int(value or 0)


def merge_headers(*parts: dict[str, str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for part in parts:
        out.update(part)
    return out


def jsonb(value: Any) -> str:
    return _jsonb(value)


def ids_where(column: str, values: Iterable[str]) -> tuple[str, dict[str, Any]]:
    return f"{column} = ANY(:v)", {"v": list(values)}
