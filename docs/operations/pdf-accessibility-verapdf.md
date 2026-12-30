# PDF accessibility and veraPDF runbook (#2149)

PDF accessibility/tagging status is diagnostic compile metadata, not a PDF/UA
compliance claim. Every successful compile path stores a bounded report in
`compilations.pdf_accessibility` (migration `0115_pdf_accessibility_status`).

## Opt-in tagged PDF pilot (PDF/UA-2, #1288)

Tagged PDF output is a config-gated, opt-in **pilot** and is disabled by
default:

```bash
PDF_ACCESSIBILITY_TAGGED_PDF_ENABLED=false
```

When enabled, a per-resume `tagged_pdf=true` setting asks the compile path to
prepend one fixed line before `\documentclass`:

```latex
\DocumentMetadata{lang=en-US,pdfstandard=ua-2,tagging=on}
```

The pilot is intentionally narrow and fails closed to an ordinary untagged
compile:

- **Compiler:** LuaLaTeX only. pdfLaTeX and XeLaTeX fall back with
  `tagging_fallback_reason="unsupported_compiler"`.
- **Guards:** preview and draft-mode compiles, auto-fit jobs, documents that
  already contain `\DocumentMetadata` or use `tagpdf`, and non-English
  babel/polyglossia documents fall back rather than modifying the source.
- **Preflight:** tagged candidates are compiled in an isolated probe directory
  (no published artifact, cache entry, log or event) before the real compile.
  If preflight fails or the compiled PDF does not prove `tagged=yes` and
  `structure_tree=present`, the report is `tagging_status="fallback"` with an
  allowlisted reason (`preflight_failed` / `untagged_output`).
- **Toolchain prerequisite:** TeX Live **2025 or newer** with the LaTeX kernel
  `\DocumentMetadata`/tagpdf support is required in the compile image. Current
  Docker/Modal image pins are **not** upgraded by this pilot; an operator must
  roll out a TeX Live 2025+ image before enabling the flag. This remains an
  operator rollout blocker.
- **No ATS or compliance claim:** tagged output is accessibility-oriented only.
  It is not an ATS optimization, does not improve ATS parsing, and is not a
  guarantee of PDF/UA compliance.
- **Capability + analytics:** `GET /health` reports `tagged_pdf_available`
  from the rollout flag; admin analytics expose aggregate
  `tagging_status` counts and allowlisted `tagging_fallback_reasons` without
  adding document content or weakening suppression/privacy rules.

## Runtime inspection requirements

- **Structural inspection:** `pdfminer.six` (pinned in
  `backend/requirements.txt`) parses the latest PDF revision, including xref
  streams, compressed object streams and incremental updates, in a short-lived
  child process (`python -I` standalone subprocess, no shell) with a hard
  wall-clock deadline, bounded stdin/stdout pipe messages, a minimal sanitized
  environment and, on POSIX, CPU/address-space `setrlimit` caps. The child is
  killed and reaped (including its process group) on timeout, crash or output
  overflow, and returns `unknown` for
  unparseable, damaged, encrypted or resource-limited PDFs. Damaged-xref
  fallback scanning is bounded inside the same child, rejects compressed object
  streams without a trustworthy xref, and uses the latest trailer so an
  incremental update cannot report a stale catalog. Missing tools are not
  required for `tagged`, `structure_tree` or `language`.
- **Layout quality review (semantic compiles):** Poppler utilities
  `pdftotext`, `pdffonts` and `pdfinfo` must be on `PATH` in the worker/API
  image (`poppler-utils` is installed by `backend/Dockerfile` and
  `backend/Dockerfile.prod`). Without them the semantic quality report is
  `unavailable`.
- **PDF/UA validator (optional):** veraPDF is not bundled in the default
  image. Without a `verapdf` executable on `PATH`, compilations report
  `validator="none"`, `pdfua_status="not_validated"` and a nullable
  `validator_version`; this is honest absence, never a pass.

## Enabling veraPDF in production

1. Install a Java runtime (veraPDF 1.26.x requires Java 8+) and veraPDF so the
   `verapdf` executable is on the backend/worker `PATH`.
2. Verify the executable and version:

   ```bash
   verapdf --version
   # e.g. veraPDF 1.26.2
   ```

3. Restart backend and worker containers. The inspection runs
   `verapdf --format text --flavour <flavour> <document.pdf>` with a dedicated
   bounded deadline (20 seconds by default, separate from Poppler's 6-second
   review deadline). Ordinary untagged reports use `--flavour ua1`; reports from
   the tagged PDF/UA-2 pilot request `--flavour ua2`. The persisted report records
   `validator_flavour` (`ua1`/`ua2`) only when veraPDF produced evidence. PDF/UA-2
   validation (`ua2`) requires **veraPDF 1.28 or newer** (use **>= 1.30** for
   current UA-2 support); older releases such as the 1.26 line only support
   UA-1 and must not be treated as UA-2 evidence. The child is launched in its
   own process group and the whole group is killed on timeout or output-limit
   overflow so a surviving JVM cannot hold stdout open.
4. The validator version is read from `verapdf --version` (or a version string
   present in a machine-readable/validation report). If no version can be
   observed, `validator_version` stays `null` rather than being guessed.
   Timeouts are recorded as `failure_reason="verapdf_timeout"`; other execution
   failures as `verapdf_unavailable`. veraPDF is **not** installed by this pilot
   and remains an operator rollout blocker for validator evidence.

## Admin analytics

The admin endpoint `GET /admin/analytics/pdf-accessibility` reads only
aggregate metadata from `compilations` and `compilations.pdf_accessibility`
(including allowlisted `tagging_status`, `tagging_fallback_reason` and
`validator_flavour` fields from the tagged PDF pilot).
Retention, definitions, language normalization and suppression rules are
documented in [`../ANALYTICS_SOURCE_TRUTH.md`](../ANALYTICS_SOURCE_TRUTH.md).
Older compilations created before migration 0115 appear as missing/unknown
`tagged`/`pdfua_status` rather than disappearing.
