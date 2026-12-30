"""Regenerate docs/API_SURFACE.md from the runtime route table.

Usage (from backend/):
    python scripts/generate_api_surface.py
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = BACKEND_DIR.parent
sys.path.insert(0, str(BACKEND_DIR))

os.environ.setdefault("SKIP_ENV_VALIDATION", "true")
os.environ.setdefault("ENVIRONMENT", "test")


def main() -> int:
    from app.core.api_surface import render_markdown
    from app.main import app

    app.openapi()  # Force lazy included routers to resolve.
    target = REPO_ROOT / "docs" / "API_SURFACE.md"
    # Always write LF line endings so regeneration on Windows stays byte-stable.
    target.write_text(render_markdown(app), encoding="utf-8", newline="\n")
    print(f"Wrote {target}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
