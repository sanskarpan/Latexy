"""Trusted formats must be exact, immutable, optional and cache-distinct."""
import hashlib
import json
import re
import shutil

import pytest

from app.services.render_engine import trusted_profiles as profiles
from app.services.render_engine.managed_preamble import MANAGED_ENGLISH_FORMAT_ID, MANAGED_ENGLISH_PREAMBLE
from app.services.resume_builder_service import resume_builder_service
from scripts.benchmark_trusted_format import FIXTURE


def test_preamble_extraction_preserves_builder_source():
    source = resume_builder_service.render(FIXTURE, "professional").latex_content
    previous_source = source.replace(r"\usepackage[hidelinks,bookmarks=false]{hyperref}", r"\usepackage[hidelinks]{hyperref}")
    # The intentional preamble option keeps every source line/body unchanged.
    # Snapshot updated for the #2334 safe contact-link rendering; the body and
    # preamble options remain identical apart from the hyperref option.
    assert hashlib.sha256(previous_source.encode()).hexdigest() == "a0b8a9daa18f12ddf4c77e3b4c2b7a2f78e63725edf6d05f31691542f0e09d5b"
    assert source.startswith(MANAGED_ENGLISH_PREAMBLE + r"\begin{document}")


@pytest.mark.parametrize("category", ["ats_safe", "minimal", "software_engineering", "executive", "graduate"])
def test_owned_builder_has_no_outline_commands(category):
    source = resume_builder_service.render(FIXTURE, category).latex_content
    assert source.count(r"\usepackage[hidelinks,bookmarks=false]{hyperref}") == 1
    assert not re.search(r"\\(?:section|subsection)\{|\\(?:addcontentsline|pdfbookmark|label)\b", source)


@pytest.mark.parametrize("compiler", ["lualatex", "pdflatex"])
def test_real_owned_builder_converges_once_with_links_and_synctex(tmp_path, compiler):
    if not shutil.which(compiler) or not all(shutil.which(name) for name in ("pdftotext", "pdftoppm", "pdfinfo", "synctex")):
        pytest.skip("Real TeX/Poppler/SyncTeX tools unavailable")
    from scripts.benchmark_managed_bookmarks import EXPECTED_URLS, render

    source = resume_builder_service.render(FIXTURE, "ats_safe").latex_content
    source = source.replace(r"\end{document}", r"\par\href{mailto:avery@example.test}{Email probe} "
                            r"\href{https://example.test/profile}{Website probe}" + "\n" + r"\end{document}")
    result = render(tmp_path / "owned", source, compiler)
    assert result["passes"] == 1
    assert result["rerun_messages_by_pass"] == [[]]
    assert result["annotation_urls"] == EXPECTED_URLS
    assert result["synctex_source_records"] > 0
    assert not (tmp_path / "owned/resume.out").exists()


@pytest.fixture
def trusted_profile(tmp_path, monkeypatch):
    fmt = tmp_path / (MANAGED_ENGLISH_FORMAT_ID + ".fmt")
    fmt.write_bytes(b"owned-format" * 200)
    binary = tmp_path / "pdflatex"
    binary.write_bytes(b"owned-compiler")
    binary.chmod(0o555)
    metadata = tmp_path / "formats.json"
    profile = {"profile_id": MANAGED_ENGLISH_FORMAT_ID, "compiler": "pdflatex", "format_path": str(fmt),
        "format_size": fmt.stat().st_size, "format_sha256": hashlib.sha256(fmt.read_bytes()).hexdigest(),
        "preamble_sha256": hashlib.sha256(MANAGED_ENGLISH_PREAMBLE.encode()).hexdigest(),
        "compiler_binary_sha256": hashlib.sha256(binary.read_bytes()).hexdigest(), "compiler_version": "owned-version",
        "dependencies_sha256": "a" * 64}
    def save():
        material = {key: value for key, value in profile.items() if key != "identity_sha256"}
        profile["identity_sha256"] = hashlib.sha256(json.dumps(material, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        metadata.write_text(json.dumps({"schema_version": 1, "profiles": [profile]}))
        profiles._verified.cache_clear()
    save()
    monkeypatch.setattr(profiles, "MANIFEST_PATH", metadata)
    monkeypatch.setattr(profiles, "FORMAT_PATH", fmt)
    monkeypatch.setattr(profiles.shutil, "which", lambda name: str(binary) if name == "pdflatex" else None)
    # Fixtures are user-owned in nonroot test containers. The real image smoke
    # checks root-owned readonly assets; these tests isolate identity handling.
    monkeypatch.setattr(profiles, "_immutable", lambda path, maximum: path.read_bytes())
    original_stat = profiles.Path.stat
    def root_stat(path, *args, **kwargs):
        result = original_stat(path, *args, **kwargs)
        if path == binary:
            import os
            values = list(result)
            values[4] = 0
            return os.stat_result(values)
        return result
    monkeypatch.setattr(profiles.Path, "stat", root_stat)
    yield profile, save, fmt, binary
    profiles._verified.cache_clear()


def test_exact_profile_and_ordinary_fallbacks(trusted_profile, monkeypatch):
    source = MANAGED_ENGLISH_PREAMBLE + r"\begin{document}Hello\end{document}"
    assert profiles.trusted_format_flags(source, "pdflatex") == ["-fmt=" + MANAGED_ENGLISH_FORMAT_ID]
    assert profiles.trusted_format_identity(source, "pdflatex")["identity_sha256"] == trusted_profile[0]["identity_sha256"]
    for compiler in ("xelatex", "lualatex"):
        assert profiles.trusted_format_identity(source, compiler) is None
    assert profiles.trusted_format_identity(source.replace("11pt", "10pt"), "pdflatex") is None
    assert profiles.trusted_format_identity("%&userformat\n" + source, "pdflatex") is None
    monkeypatch.setattr(profiles.shutil, "which", lambda name: "/usr/bin/docker" if name == "docker" else str(trusted_profile[3]))
    assert profiles.trusted_format_identity(source, "pdflatex") is None


def test_previous_owned_format_never_handles_new_preamble(trusted_profile):
    profile, save, _, _ = trusted_profile
    profile["profile_id"] = "latexy-managed-english-v1"
    previous_preamble = MANAGED_ENGLISH_PREAMBLE.replace(
        r"\usepackage[hidelinks,bookmarks=false]{hyperref}", r"\usepackage[hidelinks]{hyperref}")
    profile["preamble_sha256"] = hashlib.sha256(previous_preamble.encode()).hexdigest()
    save()
    source = MANAGED_ENGLISH_PREAMBLE + r"\begin{document}Hello\end{document}"
    assert profiles.trusted_format_identity(source, "pdflatex") is None
    assert profiles.trusted_format_flags(source, "pdflatex") == []


@pytest.mark.parametrize("field,value", [
    ("format_sha256", "f" * 64), ("compiler_binary_sha256", "f" * 64),
    ("preamble_sha256", "f" * 64), ("format_size", True), ("format_size", 100_000_000),
    ("profile_id", "untrusted-user-format"), ("extra", "unexpected"),
])
def test_profile_mismatch_falls_back(trusted_profile, field, value):
    profile, save, _, _ = trusted_profile
    profile[field] = value
    save()
    source = MANAGED_ENGLISH_PREAMBLE + r"\begin{document}Hello\end{document}"
    assert profiles.trusted_format_flags(source, "pdflatex") == []


def test_profile_identity_changes_exact_cache_key(monkeypatch):
    from app.services.render_engine.backend import RendererBackend
    from app.workers.latex_worker import compile_cache_key

    # Cache identity depends on the selected server-owned renderer. Do not let
    # host Docker discovery choose an unpinned (and correctly non-cacheable)
    # descriptor for this unit test.
    monkeypatch.setenv("LATEXY_RENDER_BACKEND", "native")
    from app.services.render_engine import backend as render_backend

    monkeypatch.setattr(
        render_backend,
        "resolve_backend",
        lambda compiler: RendererBackend("native", "test-native-renderer", None, cacheable=True),
    )
    source = MANAGED_ENGLISH_PREAMBLE + r"\begin{document}Hello\end{document}"
    monkeypatch.setattr(profiles, "trusted_format_identity", lambda source, compiler: {"identity_sha256": "a" * 64})
    first = compile_cache_key(source, "pdflatex", {}, "user:test")
    monkeypatch.setattr(profiles, "trusted_format_identity", lambda source, compiler: {"identity_sha256": "b" * 64})
    assert compile_cache_key(source, "pdflatex", {}, "user:test") != first
    monkeypatch.setattr(profiles, "trusted_format_identity", lambda source, compiler: None)
    assert compile_cache_key(source, "pdflatex", {}, "user:test") != first
    previous = source.replace(r"\usepackage[hidelinks,bookmarks=false]{hyperref}", r"\usepackage[hidelinks]{hyperref}")
    for compiler in ("pdflatex", "lualatex"):
        assert compile_cache_key(source, compiler, {}, "user:test") != compile_cache_key(previous, compiler, {}, "user:test")


def test_replaced_asset_invalidates_memoized_verification(trusted_profile):
    _, _, fmt, _ = trusted_profile
    source = MANAGED_ENGLISH_PREAMBLE + r"\begin{document}Hello\end{document}"
    assert profiles.trusted_format_flags(source, "pdflatex")
    # Keep the same size and manifest: cache invalidation must observe the
    # actual immutable asset replacement rather than metadata changes alone.
    old = fmt.read_bytes()
    fmt.write_bytes(b"X" + old[1:])
    assert profiles.trusted_format_flags(source, "pdflatex") == []
