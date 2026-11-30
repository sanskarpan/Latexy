"""Verify the successful sandbox checkout locally and at the provider.

Prints only non-secret provider status fields. Never writes the API key or
session token to disk.
"""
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


def load_env() -> dict[str, str]:
    values = {}
    for path in (HERE.parents[3] / "backend" / ".env",):
        if path.exists():
            for line in path.read_text(encoding="utf-8").splitlines():
                if "=" in line and not line.lstrip().startswith("#"):
                    k, v = line.split("=", 1)
                    values[k.strip()] = v.strip()
    return values


async def main() -> None:
    checkout = json.loads((HERE / "checkout-success-run.json").read_text())
    uid = checkout["user_id"]
    conn = await asyncpg.connect(DB)
    token = "qa2358_verify_" + secrets.token_urlsafe(24)
    await conn.execute(
        """INSERT INTO session (id, "userId", "expiresAt", token, "createdAt", "updatedAt")
           VALUES ($1,$2,now()+interval '1 hour',$3,now(),now())""",
        "sess_" + uuid.uuid4().hex, uid, token,
    )
    user = dict(await conn.fetchrow(
        "SELECT id,email,name,subscription_plan,subscription_status,subscription_id FROM users WHERE id=$1", uid))
    sub = dict(await conn.fetchrow(
        "SELECT * FROM subscriptions WHERE user_id=$1 ORDER BY created_at DESC LIMIT 1", uid))
    pay = dict(await conn.fetchrow(
        "SELECT * FROM payments WHERE user_id=$1 ORDER BY created_at DESC LIMIT 1", uid))
    events = [dict(r) for r in await conn.fetch(
        """SELECT event_id,event_type,status,attempts,last_error,event_resource_id,received_at,processed_at
           FROM billing_webhook_events
           WHERE event_resource_id = ANY($1::text[]) ORDER BY received_at""",
        [pay["provider_payment_id"], sub["provider_subscription_id"]],
    )]
    await conn.close()

    async with httpx.AsyncClient(timeout=45) as client:
        auth = {"Authorization": f"Bearer {token}"}
        current = (await client.get(f"{API}/subscription/current", headers=auth)).json()
        entitlements = (await client.get(f"{API}/config/entitlements", headers=auth)).json()

        key = load_env().get("DODO_TEST_API_KEY", "")
        dodo_auth = {"Authorization": f"Bearer {key}"}
        provider_payment = (await client.get(f"{DODO}/payments/{pay['provider_payment_id']}", headers=dodo_auth))
        provider_sub = (await client.get(f"{DODO}/subscriptions/{sub['provider_subscription_id']}", headers=dodo_auth))
        provider_checkout = (await client.get(f"{DODO}/checkouts/{sub['provider_checkout_session_id']}", headers=dodo_auth))

    def pick(resp, keys):
        try:
            data = resp.json()
        except Exception:
            return {"http_status": resp.status_code, "body": resp.text[:400]}
        out = {"http_status": resp.status_code}
        for k in keys:
            if k in data:
                out[k] = data[k]
        return out

    result = {
        "user": {k: user[k] for k in ("id", "email", "name", "subscription_plan", "subscription_status")},
        "local_subscription": {k: sub[k] for k in (
            "id", "plan_id", "status", "provider_subscription_id", "provider_checkout_session_id",
            "quoted_amount", "current_period_start", "current_period_end")},
        "local_payment": {k: pay[k] for k in (
            "id", "provider_payment_id", "amount", "currency", "status", "livemode", "created_at")},
        "webhook_events": [{k: (str(v) if v is not None else None) for k, v in e.items()} for e in events],
        "backend_subscription_current": current,
        "backend_entitlements": entitlements,
        "provider_payment": pick(provider_payment, ["payment_id", "status", "error_code", "error_message", "card_last_four", "card_issuing_country", "three_ds_status", "total_amount", "currency", "created_at"]),
        "provider_subscription": pick(provider_sub, ["subscription_id", "status", "product_id", "customer", "current_period_start", "current_period_end", "created_at"]),
        "provider_checkout": pick(provider_checkout, ["session_id", "status", "payment_id", "subscription_id", "total_amount", "currency"]),
    }
    (HERE / "verification-success.json").write_text(json.dumps(result, indent=2, default=str))
    print(json.dumps(result, indent=2, default=str)[:12000])


asyncio.run(main())
