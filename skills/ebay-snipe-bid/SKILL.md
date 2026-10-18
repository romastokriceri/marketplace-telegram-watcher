# eBay Gixen max bid Telegram flow

## Scope

Restore the existing eBay auction max-bid form and connect its confirmation to
the Gixen adapter. Keep the parser, Vinted branch, and checkout code untouched.
Never place a live snipe or a real eBay bid without the user's separate “так”.
Never print or expose Gixen credentials.

## Phase 0: reconnaissance

Search Python sources for `snipe|sniper|bid|offset|fire`, filenames containing
`snipe`, Telegram callback/amount handlers, and SQLite `snipes` schema. Record
file, function, behavior, and current availability in
`reports/existing_snipe_forms.md`. Reuse the existing form when suitable;
avoid adding a duplicate.

## Phase 1: max-bid validation

Implement `parse_max_bid(text: str, limit: Decimal) -> Decimal`. Accept dot or
comma decimal separators and surrounding/internal whitespace; reject blank,
non-numeric, negative, zero, NaN, infinity, and values above the configured
`GIXEN_MAX_BID_LIMIT`. Return a Decimal quantized to cents. Add at least ten
focused cases in `tests/test_parse_max_bid.py`.

In `config.py`, define `DEFAULT_MAX_BID_LIMIT = Decimal("100")`. An absent or
blank `GIXEN_MAX_BID_LIMIT` selects that default and logs a startup warning;
malformed, non-finite, zero, or negative values fail startup.

## Phase 2: Telegram form

Show “🎯 Снайпити” only for eBay auctions when a valid `GIXEN_MODE` is
configured and `ENABLE_BUY_BUTTON=1`. Ask for the max bid with its configured
ceiling, allow up to three invalid attempts, then cancel. Confirm the lot title
and amount before any adapter call. “Так” calls `adapter.add(item_id, max_bid)`;
“Ні” cancels. `/snipes` offers max-bid edit and cancellation actions. Do not
invoke the legacy eBay PlaceOffer sniper from this flow.

## Phase 3: durable state

Use the existing SQLite snipes store where safe. Record pending before the
adapter call, then scheduled on success or error with error details on failure.
Prevent duplicate active rows for an item, and offer to edit the existing snipe.
Keep Gixen-managed rows distinguishable from legacy PlaceOffer rows so the
legacy scheduler cannot fire them.

## Phase 4: proof

After each phase, run relevant tests and write a short report of completed
work, changed files, and open questions. In `reports/proof.md`, record the
requested full pytest result, parser tests, disabled-button behavior and diff
stat, adapter not called for over-limit amounts, duplicate prevention, and a
credential scan. A live test is permitted only after the user separately says
“так”; if not authorized, mark it not run. Do not put secrets in evidence.

Final response: Ukrainian, at most 15 lines, first report which existing form
was reused/extended/created, then a pass/fail/evidence table, open questions,
and risks.
