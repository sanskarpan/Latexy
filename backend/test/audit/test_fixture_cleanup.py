"""Cleanup proof for the reusable #2359 fixture factory.

Creates one complete isolated graph, records the row counts, deletes it with the
factory's ``finally``-style cleanup, and asserts every tracked table is back to
zero.  The JSON artifact is the cleanup proof referenced by
``audit/inventory/fixture-coverage-2359.md``.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path

import pytest

from .fixture_factory import AuditFixtureFactory

ROOT = Path(__file__).resolve().parents[3]
PROOF_PATH = ROOT / "audit" / "inventory" / "cleanup-2359.json"

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_HTTP_DISPOSITION_AUDIT") != "1",
    reason="set RUN_HTTP_DISPOSITION_AUDIT=1 to run the local #2359 sweep",
)


async def _count(factory: AuditFixtureFactory, table: str, where: str, params: dict) -> int:
    return await factory.count_rows(table, where, params)


async def test_fixture_factory_cleanup_is_zero(db_session_factory):
    factory = AuditFixtureFactory(db_session_factory)
    try:
        await factory.setup()
        prefix = f"%{factory.prefix}%"
        checks = {
            "users": ("users", "email LIKE :p"),
            "resumes": ("resumes", "title LIKE :p"),
            "compilations": ("compilations", "job_id LIKE :p"),
            "job_finalizations": ("job_finalizations", "job_id LIKE :p"),
            "resume_templates": ("resume_templates", "name LIKE :p"),
            "snippets": ("snippets", "title LIKE :p"),
            "feature_cohorts": ("feature_cohorts", "key LIKE :p"),
            "admin_experiments": ("admin_experiments", "experiment_key LIKE 'audit2359_experiment_%'"),
            "admin_saved_views": ("admin_saved_views", "name LIKE 'audit2359%'"),
            "admin_segments": ("admin_segments", "name LIKE 'audit2359%'"),
            "admin_alerts": ("admin_alerts", "title LIKE :p"),
            "admin_incidents": ("admin_incidents", "title LIKE :p"),
            "abuse_review_items": ("abuse_review_items", "subject_key LIKE :p"),
            "device_trials": ("device_trials", "device_fingerprint LIKE :p"),
        }
        created = {}
        for label, (table, where) in checks.items():
            created[label] = await _count(factory, table, where, {"p": prefix})
        assert created["users"] == 10, created
        assert created["resumes"] >= 6, created
        assert created["job_finalizations"] >= 2, created
        leftovers = await factory.cleanup()
        if any(value != 0 for value in leftovers.values()):
            raise AssertionError(f"cleanup left rows behind: {leftovers}")
        after = {}
        for label, (table, where) in checks.items():
            after[label] = await _count(factory, table, where, {"p": prefix})
        PROOF_PATH.write_text(
            json.dumps(
                {
                    "generated_at": datetime.now(timezone.utc).isoformat(),
                    "run_id": factory.run_id,
                    "prefix": factory.prefix,
                    "created_rows": created,
                    "leftovers": leftovers,
                    "after_cleanup": after,
                    "fixture_ids": len(factory.ids),
                    "sessions": len(factory.tokens),
                },
                indent=2,
                sort_keys=True,
            ),
            encoding="utf-8",
        )
        assert all(value == 0 for value in after.values()), after
    finally:
        # The explicit cleanup above is the assertion; this fallback only runs
        # if setup or a count raised.
        if factory._setup_done:  # noqa: SLF001 - audit-local proof helper
            await factory.cleanup()
