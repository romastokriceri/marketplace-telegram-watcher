---
name: vinted-checkout
description: Run the local Mac Playwright checkout flow for Vinted only when local checkout configuration is present and the DataDome probe has passed.
---

# Vinted local checkout

## Purpose

Prepare a Vinted checkout on the buyer's Mac residential connection and stop before Pay unless the buyer explicitly confirms it.

## When to use this

Use for a Vinted purchase only when `CHECKOUT_MODE=local_playwright`, the Mac agent URL, and its secret are configured on the machine sending the command.

## When not to use this

Do not use for catalog parsing, eBay, automated payment, 3DS completion, or any run where the DataDome probe reported `BLOCKED`.

## Inputs

- `.env`: `CHECKOUT_MODE=local_playwright`, `MAC_CHECKOUT_URL`, and `MAC_AGENT_SECRET`.
- A test Vinted item URL for the initial probe; it must never be a real purchase without explicit approval.
- `tools/datadome_probe.py` and `reference/vinted_actor.py` when those phases are implemented.

## Steps

1. Confirm the three required `.env` values exist and that checkout mode is `local_playwright`.
2. Run the headed, no-proxy DataDome probe on the buyer's Mac and write `OK` or `BLOCKED` to `reports/probe.md`.
3. Stop immediately on `BLOCKED`; do not retry automatically or add fingerprint/TLS workarounds.
4. Only after `OK`, implement or run the local checkout engine: item -> Buy -> delivery/payment preferences -> parked payment page.
5. Send an explicit confirmation request before clicking Pay. The buyer completes 3DS in their own browser.
6. Record verifiable evidence in `reports/proof.md` before reporting a phase complete.

## Decisions

- Missing config: stop; do not guess a Mac URL or secret.
- DataDome challenge: stop and report; do not rotate proxies or bypass browser protections.
- Unknown delivery/pickup: fail closed; never choose a nearest pickup point.
- Checkout error: return a typed, safe error; never include cookies, passwords, agent secrets, or full page HTML.

## Autonomy

Do alone: validation, unit tests, local code changes, and the no-purchase probe after a test URL is provided.

Ask first: any test that might create a real purchase, any Pay click, changing a user's saved delivery/payment data, or calling an external Gixen/Vinted service with a real account.

Never do: automatic Pay, automatic 3DS, credential logging, cookie export, TLS/JA3/fingerprint evasion, or changing the catalog parser for checkout work.

## Definition of done

- Required configuration exists on the relevant machine.
- DataDome result is recorded.
- Unit tests and type/static checks pass for the changed code.
- A checkout reaches the payment page without clicking Pay.
- Proof states every unverified item explicitly.

## Edge cases

- Mac agent offline: report it; leave no queued purchase.
- Login expired: report `LoginRequired` and ask the buyer to sign in locally.
- Item sold/404: report `ItemUnavailable` and stop.
- DataDome: report `DatadomeChallenge` and stop.
- Selector mismatch or timeout: save a safe screenshot locally and report the typed error.

## Bad result

A bad result claims a checkout was prepared after redirecting only to the item page, clicks Pay automatically, silently selects a different pickup point, or hides an unverified Mac/DataDome failure.
