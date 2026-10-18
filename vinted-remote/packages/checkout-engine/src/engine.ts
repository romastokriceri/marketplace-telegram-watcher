import { randomUUID } from "node:crypto";
import type { Page, Response } from "playwright-core";
import { looksLikeHardChallenge } from "./antibotDiag.js";
import { applyCheckoutPrefs } from "./prefs.js";
import { BUY_BUTTON_SELECTORS, PAY_SCREEN_SELECTORS } from "./selectors.js";
import {
  CheckoutError,
  defaultEngineConfig,
  type BrowserManager,
  type CheckoutPrefs,
  type ConfirmFailure,
  type ConfirmResult,
  type EngineConfig,
  type ParkedCheckout,
  type PrepareFailure,
  type PrepareResult,
  type VintedDomain,
} from "./types.js";

const DOMAIN_HOSTS: Record<VintedDomain, string> = {
  de: "vinted.de", fr: "vinted.fr", uk: "vinted.co.uk", us: "vinted.com", es: "vinted.es", it: "vinted.it", pl: "vinted.pl",
};
const parkedCheckouts = new Map<string, ParkedCheckout>();

export const PARITY_STEPS = ["validate_url", "open_page", "classify_entry", "dismiss_gates", "click_buy", "continue_checkout", "wait_pay", "apply_prefs", "park"] as const;

export function domainFromItemUrl(itemUrl: string): VintedDomain | undefined {
  try {
    const url = new URL(itemUrl);
    if (url.protocol !== "https:") return undefined;
    return (Object.entries(DOMAIN_HOSTS).find(([, host]) => url.hostname === host || url.hostname.endsWith(`.${host}`))?.[0] as VintedDomain | undefined);
  } catch {
    return undefined;
  }
}

async function screenshotBase64(page: Page): Promise<string> {
  try { return (await page.screenshot({ type: "jpeg", quality: 50 })).toString("base64"); } catch { return ""; }
}

async function firstVisible(page: Page, selectors: readonly string[], timeoutMs: number): Promise<string | undefined> {
  const perSelector = Math.max(1_000, Math.floor(timeoutMs / selectors.length));
  for (const selector of selectors) {
    try {
      const locator = page.locator(selector).first();
      await locator.waitFor({ state: "visible", timeout: perSelector });
      return selector;
    } catch { /* try next */ }
  }
  return undefined;
}

export async function clickBuyAndFollowPopup(page: Page, timeoutMs: number): Promise<{ page: Page; selector?: string }> {
  for (const selector of BUY_BUTTON_SELECTORS) {
    try {
      const locator = page.locator(selector).first();
      await locator.waitFor({ state: "visible", timeout: timeoutMs });
      const popup = page.waitForEvent("popup", { timeout: 1_500 }).catch(() => undefined);
      await locator.click({ timeout: timeoutMs });
      const popupPage = await popup;
      if (popupPage) {
        await popupPage.waitForLoadState("domcontentloaded", { timeout: 10_000 }).catch(() => undefined);
        return { page: popupPage, selector };
      }
      return { page, selector };
    } catch { /* selector did not work */ }
  }
  return { page };
}

async function dismissGates(page: Page): Promise<void> {
  for (const selector of ["button:has-text('Accept all')", "button:has-text('Alle zulassen')", "button:has-text('Tout accepter')", "[id*='onetrust-accept']"]) {
    try {
      const button = page.locator(selector).first();
      if (await button.isVisible({ timeout: 1_000 })) await button.click({ timeout: 2_000 });
    } catch { /* gate is absent */ }
  }
}

async function clickIntermediateSteps(page: Page): Promise<void> {
  for (const selector of ["button:has-text('Continue')", "button:has-text('Weiter')", "button:has-text('Continuer')", "button:has-text('Confirm')", "button:has-text('Bestätigen')"]) {
    try {
      const button = page.locator(selector).first();
      if (await button.isVisible({ timeout: 1_000 })) {
        const text = await button.innerText();
        if (!/(pay|zahl|payer|оплат)/i.test(text)) await button.click({ timeout: 3_000 });
      }
    } catch { /* step is absent */ }
  }
}

async function classifyEntry(page: Page, response: Response | null): Promise<void> {
  const html = await page.content().catch(() => "");
  if (looksLikeHardChallenge(html) || response?.status() === 403) {
    throw new CheckoutError("datadome_challenge", "Vinted showed an anti-bot challenge. Checkout was not advanced.");
  }
  if (response?.status() === 401) throw new CheckoutError("login_required", "Vinted login is required for this browser profile.");
  if (response?.status() === 404 || /item unavailable|sold|not found/i.test(html)) {
    throw new CheckoutError("item_unavailable", "This Vinted item is unavailable.");
  }
}

function failure(error: unknown, screenshot?: string): PrepareFailure {
  if (error instanceof CheckoutError) return { ok: false, error: { code: error.code, message: error.message }, screenshotBase64: screenshot || undefined };
  if (error instanceof Error && /timeout/i.test(error.message)) return { ok: false, error: { code: "timeout", message: "Checkout timed out before reaching payment." }, screenshotBase64: screenshot || undefined };
  return { ok: false, error: { code: "selector_changed", message: "Checkout UI did not match the supported flow." }, screenshotBase64: screenshot || undefined };
}

export async function prepareCheckout(
  bm: BrowserManager,
  opts: { itemUrl: string; prefs: CheckoutPrefs; chatId: number; onProgress?: (msg: string) => Promise<void>; config?: Partial<EngineConfig> },
): Promise<PrepareResult | PrepareFailure> {
  const domain = domainFromItemUrl(opts.itemUrl);
  if (!domain) return failure(new CheckoutError("invalid_item_url", "itemUrl must be a supported HTTPS Vinted item URL."));
  const config = { ...defaultEngineConfig, ...opts.config };
  let page: Page | undefined;
  try {
    await opts.onProgress?.("Opening your local Vinted browser profile…");
    const context = await bm.getContext(`${opts.chatId}_${domain}`);
    page = await context.newPage();
    page.setDefaultTimeout(config.stepTimeoutMs);
    const response = await page.goto(opts.itemUrl, { waitUntil: "domcontentloaded", timeout: config.navigationTimeoutMs });
    await classifyEntry(page, response);
    await dismissGates(page);
    await opts.onProgress?.("Selecting Buy…");
    const buy = await clickBuyAndFollowPopup(page, config.stepTimeoutMs);
    page = buy.page;
    if (!buy.selector) throw new CheckoutError("selector_changed", "Buy button was not found. The item may be unavailable or Vinted changed its UI.");
    await clickIntermediateSteps(page);
    await opts.onProgress?.("Checking delivery and payment preferences…");
    const paySelector = await firstVisible(page, PAY_SCREEN_SELECTORS, config.stepTimeoutMs);
    if (!paySelector) throw new CheckoutError("selector_changed", "Pay screen was not found after Buy.");
    const prefNote = await applyCheckoutPrefs(page, opts.prefs);
    const checkoutId = randomUUID();
    parkedCheckouts.set(checkoutId, { id: checkoutId, page, domain, paySelector, paymentClicked: false });
    const screenshot = await screenshotBase64(page);
    await opts.onProgress?.("Checkout is ready in your local Chrome window.");
    return { ok: true, checkoutId, domain, checkoutUrl: page.url(), paySelector, screenshotBase64: screenshot, message: `Checkout parked; ${prefNote}. Review it in Chrome before confirming payment.` };
  } catch (error) {
    return failure(error, page ? await screenshotBase64(page) : undefined);
  }
}

export async function confirmPayment(
  _bm: BrowserManager,
  opts: { checkoutId: string; onProgress?: (msg: string) => Promise<void> },
): Promise<ConfirmResult | ConfirmFailure> {
  const pending = parkedCheckouts.get(opts.checkoutId);
  if (!pending || pending.page.isClosed()) return { ok: false, error: { code: "checkout_not_found", message: "Checkout is closed or expired; prepare it again." } };
  if (pending.paymentClicked) return { ok: false, error: { code: "checkout_already_confirmed", message: "Pay was already clicked for this checkout." } };
  try {
    const html = await pending.page.content();
    if (looksLikeHardChallenge(html)) throw new CheckoutError("datadome_challenge", "A challenge appeared before Pay. Payment was not clicked.");
    const selector = await firstVisible(pending.page, [pending.paySelector, ...PAY_SCREEN_SELECTORS], defaultEngineConfig.stepTimeoutMs);
    if (!selector) throw new CheckoutError("selector_changed", "Pay button is no longer visible.");
    await opts.onProgress?.("Clicking Pay in your local browser…");
    await pending.page.locator(selector).first().click({ timeout: defaultEngineConfig.stepTimeoutMs });
    pending.paymentClicked = true;
    return { ok: true, checkoutId: opts.checkoutId, message: "Pay was clicked. Complete any 3DS or bank confirmation manually in Chrome." };
  } catch (error) {
    const result = failure(error);
    return { ok: false, error: result.error };
  }
}

export async function cancelCheckout(_bm: BrowserManager, checkoutId: string): Promise<void> {
  const pending = parkedCheckouts.get(checkoutId);
  parkedCheckouts.delete(checkoutId);
  if (pending && !pending.page.isClosed()) await pending.page.close();
}
