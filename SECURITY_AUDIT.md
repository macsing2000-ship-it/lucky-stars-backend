# Lucky Stars — security audit report

Date: 2026-12-22  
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

### High — GRAM payment credit and deposit bonus were separate
A GRAM transaction was marked complete and its base RUB amount credited before the deposit totals, log, and bonus were written in a second transaction. A crash between those operations could leave the payment completed without its full deposit accounting or bonus.

**Remediation in branch:** GRAM intent completion, balance credit, first-deposit flag, total deposits, deposit log, and bonus are now committed together. Duplicate transaction hashes / repeated processing do not credit twice. A regression test verifies atomicity and idempotency.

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

### Product logic mismatch — referral reward messages did not match qualification rules
The referral creation and referral-screen messages claimed that the inviter received a ticket immediately, while the actual implementation delayed the reward until activity and profile checks passed. This could mislead users about when rewards are granted.

**Remediation in branch:** messages now correctly explain that the inviter's ticket is granted only after the invited user's activity/profile check. Premium remains available as profile metadata but does not independently qualify a referral. Existing activity-day and profile/gift checks remain.

### Medium — referral rejection was not persisted
The referral review function returned a rejection result without changing the pending status. A rejected referral could therefore be checked and approved later, contrary to a final rejection decision. Approval also needed to roll back if the inviter row was missing.

**Remediation in branch:** rejection now transitions `pending -> rejected`; approval and inviter ticket credit are committed atomically, and the approval is rolled back if the inviter cannot be credited. Added regression tests cover one-time approval, final rejection, and missing-inviter rollback.

### High — Crash gift stake and settlement were not atomic
Crash gift bets changed a gift from `owned` to `staked` separately from creating the game session. On win/loss/refund, the game session and gift status were also updated in separate transactions. A crash between these writes could strand a gift in `staked` or leave a completed session with a mismatched gift state.

**Remediation in branch:** gift staking and session creation now share a transaction; game completion and gift transition (`staked -> wagered/owned`) are atomic. Startup recovery returns orphaned staked gifts that have no active session. Regression tests cover duplicate starts, win/loss settlement, refund, and orphan recovery.

### Medium — admin balance/ticket adjustments accepted unsafe values
Admin adjustment paths could accept negative values in the wrong operation: a negative `/take` amount could increase a user's balance, and a negative ticket count could reduce tickets without a dedicated debit check. Non-finite numeric values were also not consistently rejected before reaching PostgreSQL.

**Remediation in branch:** balance credit/set operations reject negative and non-finite values; admin debits use the conditional atomic spend function so the balance cannot become negative; ticket grants require a positive integer. Added regression coverage for invalid balance/ticket mutation values.

### Medium — Monetary columns used floating-point storage
The users' balance, referral earnings, game costs, and promo-code RUB amounts used PostgreSQL `REAL`, which stores binary floating-point values and is unsuitable for exact currency arithmetic.

**Remediation in branch:** these columns now use fixed-precision `NUMERIC` with two decimal places. An idempotent schema migration converts existing `REAL` values by rounding to kopecks. A schema test verifies the resulting types.

## Additional risks not changed automatically

1. **Crash game state is process-local:** the shared round, timer, and live bets remain in Python memory. The current design assumes one application worker/instance. Multiple workers or horizontal scaling can produce divergent rounds and cashout state. A shared PostgreSQL/Redis round coordinator is required before scaling.
2. **Visit-task proof:** visit tasks are validated by a server-side start timestamp and wait duration, not proof that the external destination was actually visited. This is a limited reward-abuse surface, especially if accounts can be automated.
3. **Dependency reproducibility:** `requirements.txt` does not pin most package versions. Pinning should be done against the exact versions validated for the production deployment, not guessed. The CI currently installs the latest compatible versions at run time.
4. **Production configuration and secrets:** repository review cannot establish the actual Render environment values or whether secrets were ever committed in earlier Git history. Check secret names/configuration in Render without sharing secret values. The tracked-file scan found no obvious hard-coded bot token, private key, or production database URL; Git history and external deployment settings were not audited.

## Existing positive controls

- Most user-specific API routes call Telegram initData authentication and compare the signed Telegram user ID to the requested user ID.
- Admin bot commands and callbacks generally check the configured admin ID list.
- Webhook requests check Telegram's secret-token header.
- SQL data values are parameterized; dynamic SQL table names are restricted to an internal allowlist.
- NFT stock reservation uses a transaction-level advisory lock and row locking; the existing tests cover concurrent NFT reservation and duplicate deposit assets.
- Gift actions use conditional state transitions to prevent ordinary double processing.

## Validation status

Regression tests cover initData signature/time checks, Stars and GRAM payment idempotency, gift-sale atomicity, shop order creation/cancellation, concurrent game starts, task rewards, payout cancellation, Crash gift start/settlement/recovery, fixed-precision money columns, concurrent daily-case/daily-bonus claims, referral approval/rejection idempotency, and invalid balance/ticket mutation values. The suite now contains 34 test functions (3 auth tests and 31 PostgreSQL tests); five PostgreSQL tests were added after the last confirmed CI run and still require a successful CI execution. GitHub Actions runs the full PostgreSQL-backed test suite on the audit branch and includes a `pip-audit` dependency scan. The dependency scan completed with **no known vulnerabilities found** for the versions resolved by CI; because most direct requirements remain unpinned, this is not a guarantee about a different production environment or a future resolution.

The last confirmed workflow run before the five new regression tests completed successfully: Python compilation, dependency audit, MTProto type checks, FastAPI/PostgreSQL import, and all 29 then-existing tests passed. The dependency audit reported no known vulnerabilities in the versions resolved by that run. The newer referral/daily-case test additions have not yet been confirmed by CI. Static/CI validation is not a substitute for staging tests of Telegram webhook delivery, Stars invoices, TON/GRAM transfers, NFT MTProto delivery, and the full Mini App flow.

## Deployment safety

All remediation changes are on `audit/security-hardening-2026-12-21` and in a draft pull request only. Nothing has been merged into `main`, and no Render configuration or service was changed.
