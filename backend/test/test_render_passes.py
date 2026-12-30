"""Real sandbox-policy TeX convergence and bounded auxiliary snapshots."""
import os
import shutil
import subprocess
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import MagicMock

import pytest
import redis
from pdfminer.high_level import extract_text

from app.services.latex_service import LATEX_SANDBOX_FLAGS, engine_env, find_recorder_read_escape
from app.services.render_engine import auxiliary as auxiliary_module
from app.services.render_engine.artifacts import canonical_json, sha256
from app.services.render_engine.auxiliary import AuxiliaryWorkspace
from app.services.render_engine.passes import RenderPassError, converge
from app.utils.bounded_io import BoundedTranscript
from app.workers.job_lifecycle import (
    begin_dispatch,
    claim_worker,
    clear_current_owner,
    lifecycle_key,
    mark_dispatch_accepted,
    request_cancel,
    set_current_capability,
)


def test_auxiliary_snapshot_never_restores_executable_macros():
    raw = (b"\\newlabel{safe}{{1.2}{3}}\n\\newlabel{bad}{{\\directlua{evil}}{3}}\n"
           b"\\input{/secret}\n\\@writefile{toc}{arbitrary}\n")
    assert AuxiliaryWorkspace.sanitize(raw) == b"\\relax\n\\newlabel{safe}{{1.2}{3}}\n"
    assert AuxiliaryWorkspace.sanitize(b"x" * 40000) == b"\\relax\n"


def test_auxiliary_busy_lease_uses_fresh_workspace(tmp_path):
    redis = MagicMock()
    redis.set.return_value = False
    workspace = AuxiliaryWorkspace(redis, tmp_path, {"document_id": "resume", "owner_scope": "user:one",
        "render_source": r"preamble\begin{document}body", "compiler": "pdflatex", "engine_fingerprint": "test", "settings": {}}, 60)
    assert workspace.loaded is False
    assert workspace.lease is None
    redis.get.assert_not_called()


def _auxiliary_key(request):
    material = {
        "document_id": request["document_id"],
        "owner": request["owner_scope"],
        "preamble": request["render_source"].split(r"\begin{document}", 1)[0],
        "compiler": request["compiler"],
        "engine": request["engine_fingerprint"],
        "settings": request["settings"],
    }
    return "latexy:auxiliary:" + sha256(canonical_json(material))


def _redis_text(value):
    return value.decode("utf-8") if isinstance(value, bytes) else value


def _write_aux_label(job_dir, label):
    line = r"\newlabel{" + label + "}{{1}{1}}"
    (job_dir / "resume.aux").write_text(line + "\n", encoding="utf-8")
    return (r"\relax" + "\n" + line + "\n").encode("utf-8")


@pytest.fixture
def auxiliary_redis():
    client = redis.Redis.from_url(
        os.environ.get("TEST_REDIS_URL", "redis://localhost:6380/15"),
        socket_connect_timeout=2,
        socket_timeout=2,
    )
    client.ping()
    yield client
    client.close()


@pytest.fixture
def owned_auxiliary_jobs(auxiliary_redis, tmp_path):
    jobs = []
    cleanup_keys = []

    def create(*, owner="worker-a", document_id=None, body="Example",
               preamble=r"\documentclass{article}", compiler="pdflatex",
               engine_fingerprint="engine-v1", settings=None):
        document_id = document_id or f"resume-{uuid.uuid4().hex}"
        job_id = f"test-aux-{uuid.uuid4().hex}"
        assert begin_dispatch(auxiliary_redis, job_id)
        assert mark_dispatch_accepted(auxiliary_redis, job_id)
        assert claim_worker(auxiliary_redis, job_id, owner)
        epoch = int(auxiliary_redis.hget(lifecycle_key(job_id), "epoch"))
        set_current_capability(job_id, owner, epoch)
        job_dir = tmp_path / job_id
        job_dir.mkdir()
        request = {
            "document_id": document_id,
            "owner_scope": "user:test-owner",
            "render_source": preamble + r"\begin{document}" + body + r"\end{document}",
            "compiler": compiler,
            "engine_fingerprint": engine_fingerprint,
            "settings": settings or {},
        }
        key = _auxiliary_key(request)
        jobs.append(job_id)
        cleanup_keys.extend((key, key + ":lease"))
        return job_id, owner, epoch, job_dir, request

    yield create

    for job_id in jobs:
        clear_current_owner(job_id)
    keys = [lifecycle_key(job_id) for job_id in jobs] + cleanup_keys
    for job_id in jobs:
        keys.extend(auxiliary_redis.scan_iter(match=f"latexy:job:{job_id}:*"))
    if keys:
        auxiliary_redis.delete(*keys)


@pytest.mark.parametrize("mutation", ["replaced", "lost"])
def test_auxiliary_replaced_or_lost_lease_cannot_save_or_release(
    auxiliary_redis, owned_auxiliary_jobs, mutation,
):
    job_id, owner, epoch, job_dir, request = owned_auxiliary_jobs()
    _write_aux_label(job_dir, "rev:old")
    workspace = AuxiliaryWorkspace(auxiliary_redis, job_dir, request, 60)
    assert workspace.key == _auxiliary_key(request)
    assert workspace.lease is not None
    lease_key = workspace.lease.key
    if mutation == "replaced":
        auxiliary_redis.set(lease_key, "replacement-token", ex=60)
    else:
        auxiliary_redis.delete(lease_key)

    workspace.save()
    assert auxiliary_redis.get(workspace.key) is None

    workspace.close()
    assert _redis_text(auxiliary_redis.get(lease_key)) == (
        "replacement-token" if mutation == "replaced" else None
    )


@pytest.mark.parametrize("mutation", ["replaced", "lost"])
def test_auxiliary_lease_change_during_save_is_fenced(
    monkeypatch, auxiliary_redis, owned_auxiliary_jobs, mutation,
):
    job_id, owner, epoch, job_dir, request = owned_auxiliary_jobs()
    _write_aux_label(job_dir, "rev:old")
    workspace = AuxiliaryWorkspace(auxiliary_redis, job_dir, request, 60)
    assert workspace.lease is not None
    lease_key = workspace.lease.key
    real_read = auxiliary_module.read_file_bounded
    observed = []

    def mutate_during_read(path, limit):
        observed.append(path)
        if mutation == "replaced":
            auxiliary_redis.set(lease_key, "replacement-token", ex=60)
        else:
            auxiliary_redis.delete(lease_key)
        return real_read(path, limit)

    monkeypatch.setattr(auxiliary_module, "read_file_bounded", mutate_during_read)
    workspace.save()
    assert observed
    assert auxiliary_redis.get(workspace.key) is None
    assert _redis_text(auxiliary_redis.get(lease_key)) == (
        "replacement-token" if mutation == "replaced" else None
    )


def test_auxiliary_cancellation_during_save_cannot_persist_snapshot(
    monkeypatch, auxiliary_redis, owned_auxiliary_jobs,
):
    job_id, owner, epoch, job_dir, request = owned_auxiliary_jobs()
    _write_aux_label(job_dir, "rev:cancelled")
    workspace = AuxiliaryWorkspace(auxiliary_redis, job_dir, request, 60)
    assert workspace.lease is not None
    real_read = auxiliary_module.read_file_bounded
    observed = []

    def cancel_during_read(path, limit):
        observed.append(path)
        assert request_cancel(auxiliary_redis, job_id) == 2
        return real_read(path, limit)

    monkeypatch.setattr(auxiliary_module, "read_file_bounded", cancel_during_read)
    workspace.save()
    assert observed
    assert _redis_text(auxiliary_redis.hget(lifecycle_key(job_id), "cancel_requested")) == "1"
    assert auxiliary_redis.get(workspace.key) is None
    workspace.close()
    assert auxiliary_redis.get(workspace.lease.key) is None


def test_concurrent_same_document_revisions_serialize_auxiliary_state(
    auxiliary_redis, owned_auxiliary_jobs,
):
    document_id = "resume-" + uuid.uuid4().hex
    revisions = []
    for label in ("rev:one", "rev:two"):
        job_id, owner, epoch, job_dir, request = owned_auxiliary_jobs(
            owner=f"worker-{label}", document_id=document_id, body=f"Body for {label}",
        )
        expected_snapshot = _write_aux_label(job_dir, label)
        revisions.append((job_id, owner, epoch, job_dir, request, label, expected_snapshot))
    expected_key = _auxiliary_key(revisions[0][4])
    assert _auxiliary_key(revisions[1][4]) == expected_key
    barrier = threading.Barrier(2)

    def run_revision(job_id, owner, epoch, job_dir, request, label, expected_snapshot):
        set_current_capability(job_id, owner, epoch)
        try:
            workspace = AuxiliaryWorkspace(auxiliary_redis, job_dir, request, 60)
            barrier.wait(timeout=5)
            workspace.save()
            result = {
                "label": label,
                "acquired": workspace.key is not None,
                "key": workspace.key,
                "loaded": workspace.loaded,
                "snapshot": expected_snapshot,
            }
            workspace.close()
            return result
        finally:
            clear_current_owner(job_id)

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(run_revision, *revision) for revision in revisions]
        results = [future.result(timeout=10) for future in futures]

    winners = [result for result in results if result["acquired"]]
    losers = [result for result in results if not result["acquired"]]
    assert len(winners) == len(losers) == 1
    assert winners[0]["key"] == expected_key
    assert winners[0]["loaded"] is False
    assert losers[0]["loaded"] is False
    assert auxiliary_redis.get(expected_key) == winners[0]["snapshot"]

    follow_job, owner, epoch, follow_dir, follow_request = owned_auxiliary_jobs(
        owner="worker-follow", document_id=document_id, body="Body for revision three",
    )
    follow = AuxiliaryWorkspace(auxiliary_redis, follow_dir, follow_request, 60)
    try:
        assert follow.key == expected_key
        assert follow.loaded is True
        assert (follow_dir / "resume.aux").read_bytes() == winners[0]["snapshot"]
    finally:
        follow.close()


@pytest.mark.skipif(not shutil.which("pdflatex"), reason="real TeX engine unavailable")
@pytest.mark.parametrize("bibliography", [False, True])
def test_real_tex_reference_and_classic_bibliography_converge(tmp_path, bibliography):
    source = (r"\documentclass{article}\begin{document}Reference: \ref{sec:one}."
              r"\section{Section}\label{sec:one}")
    if bibliography:
        source += r" Citation: \cite{sample}.\bibliographystyle{plain}\bibliography{references}"
        (tmp_path / "references.bib").write_text('@article{sample,title={Verified Title},author={Example, Ada},journal={Journal},year={2025}}', encoding="utf-8")
    source += r"\end{document}"
    (tmp_path / "resume.tex").write_text(source, encoding="utf-8")
    cmd = ["pdflatex", *LATEX_SANDBOX_FLAGS, "-interaction=nonstopmode", "-halt-on-error", "-jobname", "resume", "resume.tex"]
    started = time.time()
    first = subprocess.run(cmd, cwd=tmp_path, env=engine_env(tmp_path), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=15)
    assert first.returncode == 0, first.stdout[-4000:]
    assert find_recorder_read_escape(tmp_path / "resume.fls", str(tmp_path), require_recorder=True) is None
    transcript = BoundedTranscript()
    for line in first.stdout.decode(errors="replace").splitlines():
        transcript.append(line)
    events = []
    pages = converge(job_id="internal-test", job_dir=tmp_path, command=cmd, cwd=str(tmp_path),
        workspace=str(tmp_path), compiler="pdflatex", timeout=15, started_at=started,
        transcript=transcript, is_cancelled=lambda: False,
        publisher=lambda job, kind, payload: events.append(payload), container_name=None)
    assert pages == 1
    extracted = extract_text(str(tmp_path / "resume.pdf"))
    assert "Reference: 1." in extracted
    if bibliography:
        assert "Verified Title" in extracted or "Verified title" in extracted
        assert "[1]" in extracted


def test_biber_is_explicit_unsupported_adapter(tmp_path):
    (tmp_path / "resume.bcf").write_text("untrusted datasources", encoding="utf-8")
    with pytest.raises(RenderPassError, match="Biber"):
        converge(job_id="job", job_dir=tmp_path, command=["pdflatex"], cwd=str(tmp_path),
            workspace=str(tmp_path), compiler="pdflatex", timeout=10, started_at=time.time(),
            transcript=BoundedTranscript(), is_cancelled=lambda: False, publisher=MagicMock(), container_name=None)
