# Checkout engine notes

Source snapshots: [`reference/python/`](../reference/python/). This document
records the behavior before the TypeScript port; it is not a new Vinted flow.

## Sequence: Buy -> preferences -> park

1. Validate that `itemUrl` is HTTPS, belongs to a supported Vinted country,
   and matches the requested account/profile region. Never silently substitute
   another region.
2. Reuse the persistent browser profile for `{chatId}_{domain}`. The browser
   is headed and belongs to the buyer's computer; credentials are entered by
   the buyer and never leave that profile.
3. Open the item page. Classify a hard DataDome/Cloudflare interstitial before
   looking for UI selectors. A 401 means login is required; a 404 or an
   unavailable/sold screen means the item is unavailable.
4. Close cookie/country gates where visible. These gates are not checkout
   state and must not be mistaken for Buy/Pay failures.
5. Click the first visible Buy selector. Vinted can either navigate the current
   tab or open a popup; continue in whichever page was opened.
6. Click only non-payment Continue/Confirm steps, then wait for a visible Pay
   selector. `prepareCheckout` never clicks Pay.
7. Apply saved checkout preferences: select home/pickup, fill address only
   when provided, select a pickup only on an exact saved ID/label match, and
   select a card only by its saved last four digits. A missing or ambiguous
   delivery choice fails closed; it never chooses a nearest pickup point.
8. Capture a compressed diagnostic screenshot, retain the open page locally,
   and return a `checkoutId`. The user reviews price and delivery in their
   headed Chrome window.
9. `confirmPayment` is a separate explicit command. It can click Pay once;
   any 3DS/bank challenge is completed manually by the buyer in Chrome.
10. `cancelCheckout` closes the parked page and forgets its ID. It cannot undo
    an already-clicked Pay action.

## Port boundaries

- No Telegram, SQLite, server calls, proxy selection, or storage-state export
  belongs in this package.
- The engine reports typed `datadome_challenge`, `login_required`,
  `item_unavailable`, `selector_changed`, and `timeout` failures.
- Screenshot output is diagnostic only. It must not contain cookies or be
  written into the server database.

## Python parity map

| Python source | TypeScript port |
| --- | --- |
| `vinted_actor._domain_from_item_url` | `src/engine.ts:domainFromItemUrl` |
| `vinted_actor._click_buy_and_follow_popup` | `src/engine.ts:clickBuyAndFollowPopup` |
| `vinted_actor._wait_first_visible` | `src/engine.ts:waitFirstVisible` |
| `vinted_actor._prepare_checkout_persistent` | `src/engine.ts:prepareCheckout` |
| `vinted_actor.confirm_checkout_payment` | `src/engine.ts:confirmPayment` |
| `vinted_actor.cancel_checkout` | `src/engine.ts:cancelCheckout` |
| `vinted_checkout_apply.apply_checkout_prefs` | `src/prefs.ts:applyCheckoutPrefs` |
| `vinted_antibot.html_looks_like_hard_challenge` | `src/antibotDiag.ts:looksLikeHardChallenge` |
