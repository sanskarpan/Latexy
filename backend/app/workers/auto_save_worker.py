"""
Auto-save worker — creates checkpoint records after successful compilations.

Runs on the 'cleanup' queue (lightweight, no Redis pub/sub needed).
Uses async DB access wrapped in asyncio.run() for compatibility with
Celery's prefork worker pool.
"""

from __future__ import annotations

import hashlib
import logging
import os
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from ..core.celery_app import celery_app
from ..services.resume_source_service import apply_source_change

logger = logging.getLogger(__name__)


class ResumePersistenceConflict(RuntimeError):
    """The source changed after a generated job was dispatched."""


async def apply_resume_content(
    session,
    *,
    resume_id: str,
    user_id: str,
    latex_content: str,
    expected_latex_sha256: str | None,
) -> bool:
    """Apply generated content while the caller owns the surrounding transaction.

    The row lock and source-snapshot check are deliberately kept separate from
    ``commit``.  Finalization can therefore update the resume, Compilation,
    and its arbiter row in one database transaction; a later object-storage
    failure cannot leave a resume applied behind a failed terminal decision.
    """
    from sqlalchemy import select

    from ..database.models import Resume

    if not isinstance(latex_content, str):
        raise ValueError("latex_content must be a string")
    if not expected_latex_sha256:
        raise ResumePersistenceConflict("generated persistence requires a source snapshot")
    resume = await session.scalar(
        select(Resume)
        .where(Resume.id == resume_id, Resume.user_id == user_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if resume is None:
        return False
    # Redelivery after a successful commit is idempotent. This check must
    # precede the dispatch-snapshot comparison.
    if resume.latex_content == latex_content:
        return True
    current_hash = hashlib.sha256((resume.latex_content or "").encode("utf-8")).hexdigest()
    if current_hash != expected_latex_sha256:
        raise ResumePersistenceConflict(
            f"resume {resume_id} changed after generated job dispatch"
        )
    apply_source_change(resume, latex_content)
    return True


@celery_app.task(
    name="app.workers.auto_save_worker.record_auto_save_checkpoint",
    queue="cleanup",
    max_retries=1,
    soft_time_limit=30,
    time_limit=60,
    ignore_result=True,
)
def record_auto_save_checkpoint(
    resume_id: str,
    user_id: str,
    latex_content: str,
) -> None:
    """
    Create an auto-save checkpoint after a successful compile.

    Dedup: skip if latest auto-save for this resume is < 5 minutes old.
    Pruning: keep at most 20 auto-saves per resume (delete oldest).
    """
    import asyncio

    asyncio.run(_do_auto_save(resume_id, user_id, latex_content))


async def _do_auto_save(
    resume_id: str,
    user_id: str,
    latex_content: str,
    session_factory=None,
) -> None:
    """
    Core auto-save logic.

    Args:
        session_factory: Optional async session factory for dependency injection
            (used in tests). When None, creates its own engine from DATABASE_URL.
    """
    from sqlalchemy import delete as sa_delete
    from sqlalchemy import select

    from ..database.models import Optimization, Resume, User

    engine = None
    if session_factory is None:
        import os

        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

        from ..utils.db_url import normalize_database_url

        raw_url = os.environ.get("DATABASE_URL", "")
        if not raw_url:
            logger.warning("DATABASE_URL not set — cannot auto-save checkpoint")
            return
        db_url = normalize_database_url(raw_url)
        engine = create_async_engine(db_url, echo=False)
        session_factory = async_sessionmaker(engine, expire_on_commit=False)

    try:
        async with session_factory() as session:
            resume_owner_id = await session.scalar(
                select(Resume.user_id).where(Resume.id == resume_id)
            )
            if resume_owner_id is None:
                logger.warning(
                    "Skipping auto-save for missing resume %s", resume_id
                )
                return

            effective_user_id = user_id
            if effective_user_id != resume_owner_id:
                logger.warning(
                    "Auto-save queued with mismatched user for resume %s; "
                    "queued=%s owner=%s. Using current owner.",
                    resume_id,
                    effective_user_id,
                    resume_owner_id,
                )
                effective_user_id = resume_owner_id

            if effective_user_id is not None:
                user_exists = await session.scalar(
                    select(User.id).where(User.id == effective_user_id)
                )
                if user_exists is None:
                    logger.warning(
                        "Auto-save owner %s missing for resume %s; "
                        "saving checkpoint without user reference",
                        effective_user_id,
                        resume_id,
                    )
                    effective_user_id = None

            # Dedup: check if latest auto-save is < 5 min old
            result = await session.execute(
                select(Optimization)
                .where(
                    Optimization.resume_id == resume_id,
                    Optimization.is_auto_save.is_(True),
                )
                .order_by(Optimization.created_at.desc())
                .limit(1)
            )
            latest = result.scalar_one_or_none()

            if latest and latest.created_at:
                # Make comparison timezone-aware
                latest_time = latest.created_at
                if latest_time.tzinfo is None:
                    latest_time = latest_time.replace(tzinfo=timezone.utc)
                threshold = datetime.now(timezone.utc) - timedelta(minutes=5)
                if latest_time > threshold:
                    logger.debug(
                        f"Skipping auto-save for resume {resume_id}: "
                        f"last auto-save was {latest_time}"
                    )
                    return

            from ..services.legal_service import is_user_held

            owner_held = await is_user_held(
                session, resume_owner_id or effective_user_id
            )

            # Insert new auto-save checkpoint
            now = datetime.now(timezone.utc)
            label = f"Auto-save — {now.strftime('%b %d, %H:%M')}"

            cp = Optimization(
                id=str(uuid4()),
                user_id=effective_user_id,
                resume_id=resume_id,
                original_latex=latex_content,
                optimized_latex=latex_content,
                job_description="",
                provider="auto_save",
                model="auto",
                is_checkpoint=True,
                is_auto_save=True,
                checkpoint_label=label,
            )
            session.add(cp)
            await session.commit()

            # Pruning: keep at most 20 auto-saves per resume. Active legal
            # holds freeze deletions of the owner's retained records.
            if owner_held:
                logger.info(
                    "Skipping auto-save pruning for legal-held resume %s",
                    resume_id,
                )
            else:
                count_result = await session.execute(
                    select(Optimization.id)
                    .where(
                        Optimization.resume_id == resume_id,
                        Optimization.is_auto_save.is_(True),
                    )
                    .order_by(Optimization.created_at.desc())
                )
                all_ids = [row[0] for row in count_result.all()]

                if len(all_ids) > 20:
                    ids_to_delete = all_ids[20:]
                    await session.execute(
                        sa_delete(Optimization).where(
                            Optimization.id.in_(ids_to_delete)
                        )
                    )
                    await session.commit()
                    logger.info(
                        f"Pruned {len(ids_to_delete)} old auto-saves for resume {resume_id}"
                    )

            logger.info(f"Auto-save checkpoint created for resume {resume_id}")
    finally:
        if engine is not None:
            await engine.dispose()


async def _persist_resume_content(
    resume_id: str,
    user_id: str,
    latex_content: str,
    expected_latex_content: str,
    session_factory=None,
) -> bool:
    """Persist generated content into an owner-scoped résumé row."""


    engine = None
    if not isinstance(expected_latex_content, str):
        raise ValueError("expected_latex_content is required for generated persistence")
    if session_factory is None:
        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

        from ..utils.db_url import resolve_database_url

        db_url = resolve_database_url()
        if not db_url:
            logger.warning("DATABASE_URL not set — cannot persist resume %s", resume_id)
            return False
        engine = create_async_engine(db_url, echo=False)
        session_factory = async_sessionmaker(engine, expire_on_commit=False)

    try:
        async with session_factory() as session:
            persisted = await apply_resume_content(
                session,
                resume_id=resume_id,
                user_id=user_id,
                latex_content=latex_content,
                expected_latex_sha256=hashlib.sha256(
                    expected_latex_content.encode("utf-8")
                ).hexdigest(),
            )
            if not persisted:
                await session.rollback()
                logger.error(
                    "Could not persist generated content: resume %s is missing or not owned by %s",
                    resume_id,
                    user_id,
                )
                return False
            await session.commit()
            return True
    except ResumePersistenceConflict:
        raise
    except Exception as exc:
        logger.error("Failed to persist generated content for resume %s", resume_id, extra={"error_type": type(exc).__name__})
        return False
    finally:
        if engine is not None:
            await engine.dispose()


def persist_resume_content(
    resume_id: str,
    user_id: str,
    latex_content: str,
    expected_latex_content: str,
) -> bool:
    """Synchronous worker bridge used before a generated variant is completed."""
    import asyncio

    if not isinstance(expected_latex_content, str):
        raise ValueError("expected_latex_content is required for generated persistence")
    return asyncio.run(
        _persist_resume_content(
            resume_id,
            user_id,
            latex_content,
            expected_latex_content=expected_latex_content,
        )
    )


def submit_auto_save_checkpoint(
    resume_id: str, user_id: str, latex_content: str
) -> None:
    """Queue an auto-save checkpoint, routing to Modal in production.

    The compile and orchestrator task bodies dispatch this as a sub-task. On
    Modal there is no Celery worker consuming the cleanup queue, so calling
    apply_async() unconditionally meant checkpointing was silently lost on every
    production compile — the feature looked healthy because the parent job
    succeeded. Failures stay non-fatal: a lost checkpoint must not fail a compile
    the user already paid for.
    """
    try:
        from ..services.entitlement_service import entitlement_service

        # This optional sub-task is a new admission, separate from fulfilling
        # the compile. Already-queued checkpoints still run to completion.
        if not entitlement_service.sync_has_feature("c22", "free", user_id=user_id):
            return
        if os.environ.get("DEPLOY_TARGET") == "modal":
            from ..core.modal_dispatch import spawn
            spawn("run_auto_save_task", {
                "resume_id": resume_id,
                "user_id": user_id,
                "latex_content": latex_content,
            })
            return
        record_auto_save_checkpoint.apply_async(
            args=[resume_id, user_id, latex_content],
            queue="cleanup",
        )
    except Exception as exc:
        logger.warning("Failed to enqueue auto-save for resume %s", resume_id, extra={"error_type": type(exc).__name__})
