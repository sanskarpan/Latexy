"""Privacy primitives shared by email delivery and ledger services.

Only a one-way, normalized digest of a recipient mailbox leaves this module.
Neither the raw address nor any provider payload is persisted by the email
health or outbound ledger paths.
"""

from __future__ import annotations

import hashlib
from typing import Optional


def recipient_digest(email: str | None) -> Optional[str]:
    """Return a one-way, normalized recipient digest; never the address."""
    address = (email or "").strip().lower()
    if not address or "@" not in address or len(address) > 320:
        return None
    return hashlib.sha256(address.encode("utf-8")).hexdigest()
