# PDF accessibility and veraPDF runbook (#2149)

PDF accessibility/tagging status is diagnostic compile metadata, not a PDF/UA
compliance claim. Every successful compile path stores a bounded report in
`compilations.pdf_accessibility` (migration `0115_pdf_accessibility_status`).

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
   `verapdf --format text --flavour ua1 <document.pdf>` with a dedicated
   bounded deadline (20 seconds by default, separate from Poppler's 6-second
   review deadline). The child is launched in its own process group and the
   whole group is killed on timeout or output-limit overflow so a surviving
   JVM cannot hold stdout open.
4. The validator version is read from `verapdf --version` (or a version string
   present in a machine-readable/validation report). If no version can be
   observed, `validator_version` stays `null` rather than being guessed.
   Timeouts are recorded as `failure_reason="verapdf_timeout"`; other execution
   failures as `verapdf_unavailable`.

## Admin analytics

The admin endpoint `GET /admin/analytics/pdf-accessibility` reads only
aggregate metadata from `compilations` and `compilations.pdf_accessibility`.
Retention, definitions, language normalization and suppression rules are
documented in [`../ANALYTICS_SOURCE_TRUTH.md`](../ANALYTICS_SOURCE_TRUTH.md).
Older compilations created before migration 0115 appear as missing/unknown
`tagged`/`pdfua_status` rather than disappearing.
