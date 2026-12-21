# Lucky Stars — security audit report

Date: 2026-12-21  
Reviewed base: `main` at `03d34283574ba6455a9bb6e35d16e3b69bf66b8f`  
Remediation branch: `audit/security-hardening-2026-12-21`

## Scope

Static review of all tracked project files in the reviewed tree:

- `main.py` — FastAPI API, Telegram bot handlers, payments, games, admin actions.
- `database.py` — PostgreSQL schema, transactions, inventory, referrals, payments, game sessions.
- `index.html` — Mini App client and API calls.
- `nft_mtproto.py` — optional Telegram MTProto NFT receiver.
- `requirements.txt` — Python dependencies.
- `.github/workflows/nft-stock-tests.yml` — CI workflow.
- `tests/test_nft_stock.py` — existing integration tests.

No production environment variables, secrets, live database, Telegram account, wallet, or Render service were accessed. No destructive or live payment tests were performed. Findings below are from source review unless explicitly stated otherwise.

## Findings

### Medium — Telegram initData replay window and timestamp validation
Before remediation, signed Telegram initData was accepted for up to 48 hours and timestamps too far in the future were not rejected. If a valid initData value were exposed, the long window increased replay risk. The unsigned API override also depended only on an environment flag.

**Remediation in branch:** reject duplicate parameters, require a well-formed auth_date, reject timestamps more than 60 seconds in the future, use a configurable default 24-hour validity window, and allow unsigned requests only when `APP_ENV` is explicitly local/development/test.

**Production check still required:** ensure Render does not set `APP_ENV` to a development/test value and does not enable `ALLOW_UNSIGNED_API`.

### High — Telegram Stars ledger and balance were not atomic
The payment charge was inserted and committed before the user balance and deposit bonus were updated in separate transactions. A database failure between these operations could permanently mark a paid charge as processed without crediting the user.

**Remediation in branch:** one transaction now records the unique charge, credits the balance, updates deposit totals/log, and applies the bonus. Duplicate charge IDs remain idempotent. Pre-checkout also validates the XTR amount against the invoice payload.

### High — Gift sale could mark a gift sold without crediting the user
The gift status transition and balance credit used separate database transactions. A failure between them could lose the sale proceeds.

**Remediation in branch:** gift status and sale proceeds are now updated in one transaction.

### Medium — Shop ticket deduction and order creation were not atomic
Tickets were deducted before the shop order row was inserted. A database failure could leave the player charged without a corresponding order.

**Remediation in branch:** ticket deduction and order creation now share one transaction.

### Medium — Concurrent game starts could create duplicate active sessions
The active-session check and session insert were not serialized across workers. Concurrent requests could both pass the check and debit the balance.

**Remediation in branch:** a PostgreSQL transaction-scoped advisory lock serializes session creation per user/game. A regression test covers concurrent starts.

### Medium — GRAM payment matching had an amount-only fallback
Incoming transfers could be matched to a pending intent by exact amount even when the unique comment did not match. Amounts are not reliable payment identifiers.

**Remediation in branch:** matching now requires the unique comment and the exact expected amount. The transaction hash remains unique in the database.

### Medium — Telegram webhook processing swallowed exceptions
The webhook caught all update-processing errors and returned HTTP 200. Telegram therefore had no signal to retry transient failures, including failures while processing a payment update.

**Remediation in branch:** unexpected processing failures now return HTTP 500, allowing Telegram's retry mechanism to operate. Payment idempotency is retained.

### Low/Medium — Public GRAM rate diagnostics caused external probes
The diagnostic endpoint was unauthenticated and could trigger multiple upstream rate-provider requests.

**Remediation in branch:** the endpoint now requires signed Telegram initData from an administrator.

### Product logic mismatch — Premium could qualify a referral by itself
The existing referral approval condition allowed Premium alone to satisfy the profile check. That does not match the project's stated referral rule that Premium should not be a qualification criterion.

**Remediation in branch:** Premium remains available as profile metadata but no longer independently qualifies a referral. Existing activity-day and profile/gift checks remain.

## Additional risks not changed automatically

1. **Money precision:** the users' balance column is declared as PostgreSQL `REAL`. This is floating-point storage and is not ideal for a monetary ledger. A safe conversion to `NUMERIC` needs a reviewed migration and reconciliation plan; it was not changed automatically.
2. **Crash game state is process-local:** the shared round and bets are held in Python memory. This assumes one application worker/instance. Multiple workers or horizontal scaling can produce divergent round state. A shared Redis/PostgreSQL round coordinator is needed before scaling.
3. **Visit-task proof:** visit tasks are validated by a server-side start timestamp and wait duration, not proof that the external destination was actually visited. This is a limited reward-abuse surface, especially if accounts can be automated.
4. **Dependency reproducibility:** `requirements.txt` does not pin most package versions. Pinning should be done against the versions validated in the deployment environment, not guessed.
5. **Production configuration and secrets:** repository review cannot establish the actual Render environment values or whether secrets were ever committed in earlier Git history. Check secret names/configuration in Render without sharing secret values.

## Existing positive controls

- Most user-specific API routes call Telegram initData authentication and compare the signed Telegram user ID to the requested user ID.
- Admin bot commands and callbacks generally check the configured admin ID list.
- Webhook requests check Telegram's secret-token header.
- SQL data values are parameterized; dynamic SQL table names are restricted to an internal allowlist.
- NFT stock reservation uses a transaction-level advisory lock and row locking; the existing tests cover concurrent NFT reservation and duplicate deposit assets.
- Gift actions use conditional state transitions to prevent ordinary double processing.

## Validation status

Regression tests were added for initData signature/time checks, Stars payment idempotency, gift-sale atomicity, shop order atomicity, and concurrent game starts. GitHub Actions is configured to run the full test suite for the audit branch.

The test run must finish successfully before these changes are considered validated. Static review is not a substitute for staging tests of Telegram webhook delivery, Stars invoices, TON/GRAM transfers, NFT MTProto delivery, and the full Mini App flow.

## Deployment safety

All remediation changes are on `audit/security-hardening-2026-12-21` and in a draft pull request only. Nothing has been merged into `main`, and no Render configuration or service was changed.
