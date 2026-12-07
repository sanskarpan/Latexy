# OAuth integration production E2E — 2026-12-08

Production backend `3196d150`, owner account `sanskarpan`. A disposable resume
(`67ec31a7-180a-46f7-b439-90fdb0d21b90`) was created for the sync/export tests
and deleted afterwards. No provider token or session token is stored here.

## GitHub sync

- Enable: HTTP 200, disposable private repo `latexy-e2e-sync-20261208`.
- First push: HTTP 200, commit `20a5e992`.
- Second push after a resume edit: HTTP 200, commit `215aade4`.
- Remote mutation through the GitHub API: the next push returned HTTP 409.
- Pull after the conflict: HTTP 200 with the remote content; the local resume
  was updated to match.
- Push after pull: HTTP 200, commit `a9bf8b2f`.
- Disable: HTTP 200; `github_sync_enabled` returned to false.

## Dropbox sync

- Enable: HTTP 200, initial upload to `/Latexy/<resume>.tex`.
- Push: HTTP 200 with `file_path`.
- Pull: HTTP 200 and returned the pushed content even after a local-only edit.
- Disable: HTTP 200. The disposable Dropbox file was deleted afterwards.

## Google Drive export

- A compile linked through `metadata.resume_id` produced a completed,
  accepted PDF.
- First export: HTTP 200, `action: created`.
- Second export: HTTP 200, `action: updated` (`retry_behavior:
  same_file_for_resume`).
- The exported Drive file was deleted afterwards.

## Mendeley import

- A disposable journal reference was added through the Mendeley API.
- `POST /mendeley/import` returned HTTP 200 with `entries_count: 1` and a
  non-empty BibTeX body.
- The reference was deleted afterwards.

## GitHub project import

- `POST /github/import-projects` returned HTTP 200 and a job id on two runs.
- The first run failed with a transient GitHub GraphQL 502.
- The retry completed with six ranked projects, but every
  `suggested_bullets` list was empty: the summary LLM call still sent
  `max_tokens` to the GPT-6 model and fell back to metadata.
- PR #2473 routes that call through `completion_parameter_kwargs`; re-run the
  import after its deploy and require non-empty summaries before moving the two
  import rows to tested.

## Still blocked

- Zotero consent: the new account's 2FA email code never arrived; connect,
  complete, collections (only reachable while connected), import and disconnect
  remain blocked.
- All five disconnect rows still need the settings UI fix in PR #2473 deployed
  and a real revocation/reconnect pass.
- The disposable GitHub repo could not be deleted with the available CLI
  scopes (`delete_repo` is absent); it contains one `.tex` file and should be
  removed when a browser session with repository settings is available.
