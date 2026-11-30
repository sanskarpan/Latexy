"""Verify the abandoned UPI checkout stayed checkout_pending with no entitlement."""
import asyncio
import json
import pathlib
import secrets
import uuid

import asyncpg
import httpx

HERE = pathlib.Path(__file__).resolve().parent
DB = "postgresql://latexy:latexy_password@127.0.0.1:5435/latexy_test"
API = "http://127.0.0.1:8030"
DODO = "https://test.dodopayments.com"


def load_key() -> str:
    for line in (HERE.parents[3] / "backend" / ".env").read_text(encoding="utf-8").splitlines():
        if line.startswith("DODO_TEST_API_KEY="):
            return line.split("=", 1)[1].strip()
    return ""


async def main() -> None:
    checkout = json.loads((HERE / "checkout-upi-probe.json").read_text())
    uid = checkout["user_id"]
    conn = await asyncpg.connect(DB)
    token = "qa2358_verify_" + secrets.token_urlsafe(24)
    await conn.execute(
        """INSERT INTO session (id, "userId", "expiresAt", token, "createdAt", "updatedAt")
           VALUES ($1,$2,now()+interval '1 hour',$3,now(),now())""",
        "sess_" + uuid.uuid4().hex, uid, token,
    )
    user = dict(await conn.fetchrow(
        "SELECT id,email,name,subscription_plan,subscription_status FROM users WHERE id=$1", uid))
    sub = dict(await conn.fetchrow(
        "SELECT id,plan_id,status,provider_checkout_session_id,current_period_end FROM subscriptions WHERE user_id=$1 ORDER BY created_at DESC LIMIT 1", uid))
    payments = [dict(r) for r in await conn.fetch(
        "SELECT provider_payment_id,amount,currency,status FROM payments WHERE user_id=$1", uid)]
    await conn.close()

    async with httpx.AsyncClient(timeout=45) as client:
        auth = {"Authorization": f"Bearer {token}"}
        current = (await client.get(f"{API}/subscription/current", headers=auth)).json()
        entitlements = (await client.get(f"{API}/config/entitlements", headers=auth)).json()
        dodo_auth = {"Authorization": f"Bearer {load_key()}"}
        pay_id = "pay_0Nt3vHDBMzeQOj3i7Oc7H"
        payment = (await client.get(f"{DODO}/payments/{pay_id}", headers=dodo_auth)).json()
        provider_sub = (await client.get(f"{DODO}/subscriptions/{payment.get('subscription_id')}", headers=dodo_auth)).json()

    result = {
        "user": user,
        "local_subscription": {k: (str(v) if v is not None else None) for k, v in sub.items()},
        "local_payments": [{k: (str(v) if v is not None else None) for k, v in p.items()} for p in payments],
        "backend_subscription_current": current,
        "backend_entitlements_plan": entitlements.get("plan"),
        "backend_entitlements_features": entitlements.get("features") or entitlements.get("entitlements"),
        "provider_payment": {k: payment.get(k) for k in (
            "payment_id", "status", "error_code", "error_message", "total_amount", "currency", "created_at")},
        "provider_subscription": {k: provider_sub.get(k) for k in (
            "subscription_id", "status", "created_at")},
    }
    (HERE / "verification-abandon.json").write_text(json.dumps(result, indent=2, default=str))
    print(json.dumps(result, indent=2, default=str)[:8000])


asyncio.run(main())
