"""Cancel synthetic provider subscriptions and remove every local artifact.

Only rows tied to synthetic qa-2358 users are touched. Provider cancellation is
restricted to payments whose metadata.latexy_user_id is one of those users.
"""
import asyncio
import json
import pathlib
import re

import asyncpg
import httpx

HERE = pathlib.Path(__file__).resolve().parent
DB = "postgresql://latexy:latexy_password@127.0.0.1:5435/latexy_test"
DODO = "https://test.dodopayments.com"


def load_key() -> str:
    for line in (HERE.parents[3] / "backend" / ".env").read_text(encoding="utf-8").splitlines():
        if line.startswith("DODO_TEST_API_KEY="):
            return line.split("=", 1)[1].strip()
    return ""


async def main() -> None:
    conn = await asyncpg.connect(DB)
    users = [dict(r) for r in await conn.fetch(
        "SELECT id,email FROM users WHERE email LIKE 'qa-2358-%' ORDER BY created_at")]
    uids = [str(u["id"]) for u in users]
    local_subs = [dict(r) for r in await conn.fetch(
        "SELECT id,provider_subscription_id,provider_checkout_session_id,status FROM subscriptions WHERE user_id::text = ANY($1::text[])", uids)]
    local_payments = [dict(r) for r in await conn.fetch(
        "SELECT id,provider_payment_id,status FROM payments WHERE user_id::text = ANY($1::text[])", uids)]
    local_sids = [s["provider_subscription_id"] for s in local_subs if s["provider_subscription_id"]]
    local_pids = [p["provider_payment_id"] for p in local_payments if p["provider_payment_id"]]

    # Add provider payment ids seen in the captured attempt logs.
    seen_pids = set(local_pids)
    for path in list(HERE.glob("*.log")) + list(HERE.glob("*.txt")):
        seen_pids.update(re.findall(r"pay_[A-Za-z0-9]{10,}", path.read_text(encoding="utf-8", errors="replace")))

    provider_sids = set(local_sids)
    provider_pids = set(local_pids)
    cancel_results = []
    async with httpx.AsyncClient(timeout=45) as client:
        auth = {"Authorization": f"Bearer {load_key()}"}
        for pid in sorted(seen_pids):
            resp = await client.get(f"{DODO}/payments/{pid}", headers=auth)
            if resp.status_code != 200:
                continue
            data = resp.json()
            metadata = data.get("metadata") or {}
            if str(metadata.get("latexy_user_id") or "") not in set(uids):
                continue
            provider_pids.add(pid)
            sid = data.get("subscription_id")
            if sid:
                provider_sids.add(sid)
        for sid in sorted(provider_sids):
            current = await client.get(f"{DODO}/subscriptions/{sid}", headers=auth)
            before = current.json().get("status") if current.status_code == 200 else None
            if before in {"cancelled", "expired"}:
                cancel_results.append({"subscription_id": sid, "before": before, "after": before, "http_status": current.status_code})
                continue
            patched = await client.patch(f"{DODO}/subscriptions/{sid}", headers=auth, json={"status": "cancelled"})
            after = None
            try:
                after = patched.json().get("status")
            except Exception:
                after = None
            cancel_results.append({"subscription_id": sid, "before": before, "after": after, "http_status": patched.status_code})

    # Remove local artifacts. Webhook inbox rows are keyed by provider resource.
    resource_ids = sorted(provider_pids | provider_sids)
    async with conn.transaction():
        deleted = {}
        deleted["billing_webhook_events"] = await conn.execute(
            "DELETE FROM billing_webhook_events WHERE event_resource_id = ANY($1::text[])", resource_ids)
        deleted["sessions"] = await conn.execute('DELETE FROM session WHERE "userId" = ANY($1::text[])', uids)
        deleted["subscription_history"] = await conn.execute(
            "DELETE FROM subscription_history WHERE user_id::text = ANY($1::text[])", uids)
        deleted["subscription_status_history"] = await conn.execute(
            "DELETE FROM subscription_status_history WHERE user_id::text = ANY($1::text[])", uids)
        deleted["trial_attributions"] = await conn.execute(
            "DELETE FROM trial_attributions WHERE user_id::text = ANY($1::text[])", uids)
        deleted["payments"] = await conn.execute(
            "DELETE FROM payments WHERE user_id::text = ANY($1::text[])", uids)
        deleted["subscriptions"] = await conn.execute(
            "DELETE FROM subscriptions WHERE user_id::text = ANY($1::text[])", uids)
        deleted["users"] = await conn.execute(
            "DELETE FROM users WHERE id::text = ANY($1::text[])", uids)

    checks = {}
    checks["users"] = await conn.fetchval("SELECT count(*) FROM users WHERE email LIKE 'qa-2358-%'")
    checks["subscriptions"] = await conn.fetchval(
        "SELECT count(*) FROM subscriptions WHERE user_id::text = ANY($1::text[])", uids)
    checks["payments"] = await conn.fetchval(
        "SELECT count(*) FROM payments WHERE user_id::text = ANY($1::text[])", uids)
    checks["sessions"] = await conn.fetchval(
        'SELECT count(*) FROM session WHERE "userId" = ANY($1::text[])', uids)
    checks["subscription_history"] = await conn.fetchval(
        "SELECT count(*) FROM subscription_history WHERE user_id::text = ANY($1::text[])", uids)
    checks["subscription_status_history"] = await conn.fetchval(
        "SELECT count(*) FROM subscription_status_history WHERE user_id::text = ANY($1::text[])", uids)
    checks["trial_attributions"] = await conn.fetchval(
        "SELECT count(*) FROM trial_attributions WHERE user_id::text = ANY($1::text[])", uids)
    checks["billing_webhook_events"] = await conn.fetchval(
        "SELECT count(*) FROM billing_webhook_events WHERE event_resource_id = ANY($1::text[])", resource_ids)
    await conn.close()

    report = {
        "synthetic_users": users,
        "provider_subscriptions": cancel_results,
        "provider_payment_ids": sorted(provider_pids),
        "deleted": deleted,
        "remaining": checks,
    }
    (HERE / "cleanup-report.json").write_text(json.dumps(report, indent=2, default=str))
    print(json.dumps(report, indent=2, default=str))


asyncio.run(main())

