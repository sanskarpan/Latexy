"""Create a synthetic local user and a fresh Dodo test-mode hosted checkout.

Secrets and session tokens are never written under audit/; only the synthetic
user id/email and the provider checkout URL are recorded for evidence.
"""
import asyncio
import json
import pathlib
import secrets
import sys
import time
import uuid

import asyncpg
import httpx

ROOT = pathlib.Path(__file__).resolve().parents[4]
OUT = pathlib.Path(__file__).resolve().parent
DB = "postgresql://latexy:latexy_password@127.0.0.1:5435/latexy_test"
API = "http://127.0.0.1:8030"


async def main() -> None:
    tag = sys.argv[1] if len(sys.argv) > 1 else "attempt"
    uid = str(uuid.uuid4())
    token = "qa2358_" + secrets.token_urlsafe(32)
    email = f"qa-2358-{tag}-{int(time.time())}@example.test"
    conn = await asyncpg.connect(DB)
    await conn.execute(
        """INSERT INTO users (id, email, name, subscription_plan, subscription_status,
                              email_verified, role, auth_provider, created_at, updated_at)
           VALUES ($1,$2,$3,'free','inactive',true,'user','email',now(),now())""",
        uid, email, "Quincy Adair Sandbox",
    )
    await conn.execute(
        """INSERT INTO session (id, "userId", "expiresAt", token, "createdAt", "updatedAt")
           VALUES ($1,$2,now()+interval '1 day',$3,now(),now())""",
        "sess_" + uuid.uuid4().hex, uid, token,
    )
    await conn.close()

    async with httpx.AsyncClient(timeout=60) as client:
        response = await client.post(
            f"{API}/subscription/create",
            headers={"Authorization": f"Bearer {token}"},
            json={
                "planId": "byok",
                "customerEmail": email,
                "customerName": "Quincy Adair Sandbox",
                "billingPeriod": "monthly",
            },
        )
    body = response.json()
    record = {
        "tag": tag,
        "user_id": uid,
        "email": email,
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "http_status": response.status_code,
        "checkout_session_id": body.get("checkoutSessionId"),
        "short_url": body.get("shortUrl"),
        "success": body.get("success"),
        "error": body.get("error"),
    }
    pathlib.Path(OUT / "synthetic-users.jsonl").open("a", encoding="utf-8").write(
        json.dumps(record) + "\n"
    )
    pathlib.Path(OUT / f"checkout-{tag}.json").write_text(json.dumps(record, indent=2))
    print(json.dumps(record, indent=2))


asyncio.run(main())
