# Gixen eBay Sniping

Use this playbook to implement and operate Gixen-managed eBay snipes in
`marketplace-telegram-watcher`.

## Entry gate

Before changing runtime code, check that `.env` exists and defines:

- `GIXEN_MODE` as `api` or `web`;
- `GIXEN_USERNAME` and `GIXEN_PASSWORD`;
- `GIXEN_MAX_BID_LIMIT` as a positive amount, or blank/unset to use
  `DEFAULT_MAX_BID_LIMIT = Decimal("100")` and log a startup warning.

Never print secret values while checking. If `.env` or Gixen mode/credentials
are missing, stop before live account operations and report which setting
names are missing. A malformed, non-finite, zero, or negative bid limit is a
startup error. `.env` must remain ignored by git. Never copy credentials into
source, reports, logs, tests, or Telegram messages.

## Phase 0: choose the transport

If mode is `api`, verify access using the official Gixen API documentation and
the configured API key, if one is required. Record the outcome in
`reports/gixen_mode.md`. On HTTP 401 or 403, select `web` mode. Do not claim API
access without a successful authenticated check. For `web`, use the unofficial
`gixenpy` client and record that dependency and its risk. Do not attempt a live
account operation as a connectivity check.

## Phase 1: adapter

Implement `snipe/gixen_adapter.py` with a transport-independent interface:

- `add(item_id: str, max_bid: Decimal, offset: int | None = None) -> SnipeResult`
- `edit(item_id: str, max_bid: Decimal) -> SnipeResult`
- `remove(item_id: str) -> SnipeResult`
- `list_active() -> list[SnipeInfo]`

Validate numeric-only item IDs before network access. Validate bids against
`0.01` and `GIXEN_MAX_BID_LIMIT`. Results expose `ok`, `gixen_status`, and
`error_code`; recognized error codes are `AuthFailed`, `ItemEnded`,
`AlreadyExists`, `Network`, and `Parse`. Handle expected errors specifically;
do not swallow arbitrary exceptions. In web mode, log in once per process,
check the session before each operation, and re-login when expired. In API
mode, use `httpx`, a 15-second timeout, and retry only network failures. Never
log credentials, cookies, or full HTML. Logs may include status and item ID.

Add `tests/test_gixen_adapter.py` with fake network responses and validation
tests for item IDs and bids.

## Phase 2: Telegram integration

Add the “🎯 Снайпити” action only to eBay lot cards and only when
`GIXEN_MODE` is valid and configured. Ask the user for `max_bid` and require a
valid explicit amount before calling `add`. On success, save a `scheduled`
snipe and reply `Снайп поставлено: {item}, max {bid} €`. `/snipes` lists active
snipes and provides “Змінити ставку” and “Скасувати” actions. Cancellation
calls `remove` and marks the row `cancelled`. With no Gixen mode configured,
preserve existing bot behavior and show no snipe button.

## Phase 3: durable state and sync

Store snipes in SQLite with fields `id`, unique `item_id`, `chat_id`, `max_bid`,
`status`, `gixen_status`, `error_code`, `created_at`, and `updated_at`. Allowed
local statuses: `scheduled`, `won`, `lost`, `ended`, `cancelled`, and `error`.
Every 10 minutes, synchronize local scheduled snipes with `list_active()`.
Mark a scheduled snipe missing from Gixen as `ended` and warn in logs. Restore
the list from SQLite on startup and synchronize it after restart.

## Phase 4: proof and report

Create `reports/proof.md` and record evidence for each requested proof point:

1. `pytest -q` result.
2. Behavior without `GIXEN_MODE`, plus `git diff --stat`; implementation scope
   must not change the parser or Vinted branch.
3. Secret scan using `git grep -iE "password|cookie|api_key"` (inspect matches
   without exposing real values) and confirmation `.env` is ignored.
4. Evidence that invalid item IDs and over-limit bids are rejected before any
   Gixen request.
5. Live test only after the user separately says “так”: add a suitable auction
   ending in a few days for `0.01 €`, confirm it appears in `list_active()`,
   remove it, and record both call results without secrets.
6. Restart persistence: `/snipes` shows the same list after restart.
7. Wrong-password handling: `add` yields `AuthFailed`, the bot stays up, and
   gives a clear user-facing message. Do not disclose the password.

After each phase, run the relevant tests and write a short phase note with
completed work, changed files, and open questions. The user explicitly
requires a green test suite and reports after each phase. Never run the live
account test without a separate user “так”.

## Scope and final response

Do not change the parser or Vinted branch. Never infer a user's maximum bid.
The final report is in Ukrainian, no more than 15 lines, and starts with the
selected adapter mode and reason. Include a pass/fail/evidence table for every
proof point, and mention Gixen changes, its Terms of Service, and the
unofficial-client dependency risk where applicable.
