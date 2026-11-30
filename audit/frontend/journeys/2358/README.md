# Issue #2358 — hosted Dodo sandbox checkout, end-to-end

**Date:** 2026-11-30
**Mode:** Dodo **test** only (`test.checkout.dodopayments.com`, Cashfree `payments-test.cashfree.com`). No live charge.
**Outcome:** **PASS.** The Indian sandbox Visa `4576 2389 1277 1450` completed a ₹199 BYOK subscription in the hosted checkout, the signed webhook activated the plan, and the abandon path stayed unentitled.

## Why the prior attempt hit `CARD_DECLINED`

The provider limitation in the previous comment is **not reproduced**. The same test card and the same Cashfree CARD simulator succeed when the cardholder name is alphabetic.

Dodo's current hosted checkout (v2 SDK iframe) validates the prefilled full name:

- Name `QA 2358 Sandbox` → `#dodo-full-name` gets `aria-invalid="true"`, Pay Now stays disabled (`DodoPayButton--incomplete`).
- Name `Quincy Adair Sandbox` → `aria-invalid="false"`, Pay Now enables immediately.
- The prior manual attempt used `Interaction13 Checkout`, which also contains digits.

No Latexy code defect was found in the checkout path. The blocker was the synthetic/test cardholder name containing digits, not a Dodo/Cashfree sandbox card limitation.

## Successful card run

Synthetic identity: `qa-2358-success-run-1796032939@example.test` / `Quincy Adair Sandbox`.

| Item | Value |
| --- | --- |
| Checkout session | `cks_0Nt3uRLnkpaJ7r1GpDJ7k` |
| Provider payment | `pay_0Nt3uXc2YFpuQm5YuCRE4` |
| Provider status | `succeeded` |
| Amount | `19900` INR |
| Card | Visa `1450`, issuing country `IN` |
| 3DS | `null` (Cashfree simulator success) |
| Provider subscription | `sub_0Nt3ua9lMajPFAlPswHzB`, `active` |
| Local user | `byok` / `active` |
| Local subscription | `byok` / `active`, 2026-11-30 → 2026-12-30 |
| Local payment | `paid`, 19900 INR |
| Entitlement | BYOK features: unlimited compilations/optimizations/AI assists, API access, 365-day retention |

Webhook relay (`scripts/dodo-sandbox-relay.py`) delivered four signed events to the local backend; all processed on the first attempt:

- `payment.succeeded` (`msg_3Mp24JkSJZoD3KTVrSmVImKyGCa`)
- `subscription.renewed`
- `subscription.active`
- `subscription.updated`

Return flow: Dodo redirected to `/status/w3jI0ryG/succeeded`, then to the configured app return URL `http://localhost:5180/billing?checkout=return`. The isolated backend worktree had no frontend server on 5180, so the final browser frame is `ERR_CONNECTION_REFUSED`; plan activation is independently proven by the webhook and the backend `/subscription/current` and `/config/entitlements` responses.

## UPI variant and abandon path

UPI is offered on the same INR checkout and also reaches a Cashfree simulator (`.../simulator/UPI/...`). It was deliberately left unpaid to exercise the abandon path.

| Item | Value |
| --- | --- |
| Checkout session | `cks_0Nt3uyoEqt3geuRyuK6KR` |
| Provider payment | `pay_0Nt3vHDBMzeQOj3i7Oc7H` (no success response sent) |
| Provider subscription | `sub_0Nt3vJ20GvrfSM0av91t7`, `pending` |
| Local user | `free` / `checkout_pending` |
| Local subscription | `byok` / `checkout_pending` |
| Local payments | none |
| Entitlement | Free plan only (10 compilations/day, 3 optimizations/month, 25 AI assists/month) |

## Cleanup

All synthetic identities were created in the local `latexy_test` database. Provider test subscriptions were cancelled before local deletion.

| Cleanup item | Count |
| --- | --- |
| Synthetic users deleted | 6 |
| Local subscriptions deleted | 5 |
| Local payments deleted | 1 |
| Sessions deleted | 8 |
| `subscription_history` rows deleted | 12 |
| Webhook inbox rows deleted | 16 |
| Provider test subscriptions cancelled | 4 (3 pending, 1 already cancelled) |
| Remaining users / subscriptions / payments / sessions / history / inbox rows | **0 / 0 / 0 / 0 / 0 / 0** |

Dodo retried some webhook deliveries after the first cleanup sweep; a second sweep removed the redelivered inbox rows and the remaining history rows. Final verification is in `cleanup-final.txt`.

## Evidence

- `success-run-trace.txt` — full browser/network trace for the successful card payment.
- `success-run-03-card-filled.png` — card form with the test card filled and Pay Now enabled.
- `success-run-04-cashfree-simulator.png` — Cashfree CARD simulator.
- `success-run-05-final.png` — final frame (`localhost:5180` not running in this backend-only worktree).
- `result-success-run.json` — payment IDs, navigation chain, redacted return parameters.
- `verification-success.json` — provider payment/subscription, local rows, webhook events, backend current-plan and entitlement snapshots.
- `upi-run-trace.txt`, `upi-run-before-pay.png`, `upi-run-after-pay.png` — UPI variant and abandoned simulator.
- `verification-abandon.json` — `checkout_pending` with no entitlement.
- `cleanup-report.json`, `cleanup-final.txt`, `cleanup-verify.sql` — deletion counts and zero-leftover proof.
- `attempt_full.cjs`, `attempt_upi.cjs`, `create_checkout.py`, `verify_success.py`, `verify_abandon.py`, `cleanup.py` — reproducible harness used for this run.

## Remaining caveat

Test identities must use an alphabetic cardholder name for the hosted v2 checkout. A real user whose profile name contains digits may need to edit the name field at Dodo checkout before Pay Now enables; that is a separate product follow-up, not a sandbox limitation. The local frontend billing page itself was not rendered in this backend-only run.
