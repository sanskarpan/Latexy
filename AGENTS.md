# Agent Instructions

## Tests

Before creating, modifying, reviewing, or deleting any test, read and follow [TESTS.md](TESTS.md).

In particular:

- Test observable behaviour, system invariants, or explicit contracts by exercising the real application code. Do not assert source-code contents, internal implementation details, markup, CSS classes, literal user-facing copy, configuration literals, or duplicated reference data.
- Preserve meaningful regression protection when refactoring existing tests. Do not delete or weaken a test merely because it fails; first understand whether it protects real behaviour.
- Use the project's existing frameworks and directories (pytest under `backend/test`, Vitest under `frontend/src/__tests__` and package workspaces, Playwright under `frontend/e2e`, and dependency-free `node --test` / shell checks where appropriate).
- Run the relevant tests after changing them, and expand the scope when shared behaviour may be affected.
