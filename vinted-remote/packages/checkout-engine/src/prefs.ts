import type { Page } from "playwright-core";
import {
  ADDRESS_CITY_SELECTORS,
  ADDRESS_LINE_SELECTORS,
  ADDRESS_NAME_SELECTORS,
  ADDRESS_PHONE_SELECTORS,
  ADDRESS_POSTAL_SELECTORS,
  EDIT_ADDRESS_SELECTORS,
  HOME_DELIVERY_SELECTORS,
  PICKUP_DELIVERY_SELECTORS,
  PICKUP_SEARCH_SELECTORS,
} from "./selectors.js";
import { CheckoutError, type CheckoutPrefs } from "./types.js";

async function clickFirstVisible(page: Page, selectors: readonly string[], timeout = 2_500): Promise<boolean> {
  for (const selector of selectors) {
    try {
      const locator = page.locator(selector).first();
      if (await locator.isVisible({ timeout })) {
        await locator.click({ timeout: 3_000 });
        return true;
      }
    } catch {
      // A fallback selector may still match the current Vinted locale.
    }
  }
  return false;
}

async function fillFirst(page: Page, selectors: readonly string[], value: string | undefined): Promise<boolean> {
  if (!value?.trim()) return false;
  for (const selector of selectors) {
    try {
      const locator = page.locator(selector).first();
      if (await locator.isVisible({ timeout: 2_000 })) {
        await locator.fill(value.trim(), { timeout: 3_000 });
        return true;
      }
    } catch {
      // Try the next selector.
    }
  }
  return false;
}

function normalise(value: string | null | undefined): string {
  return (value ?? "").trim().toLocaleLowerCase().replace(/\s+/g, " ");
}

async function selectExactPickup(page: Page, id: string | undefined, label: string | undefined): Promise<boolean> {
  const wantedId = normalise(id);
  const wantedLabel = normalise(label);
  if (!wantedId && !wantedLabel) return false;

  const candidates = page.locator(
    "button, a, label, li, [role='option'], [role='radio'], [data-testid*='pickup'], [data-testid*='parcel-point'], [data-testid*='shipping-point']",
  );
  for (let index = 0; index < Math.min(await candidates.count(), 120); index += 1) {
    const candidate = candidates.nth(index);
    try {
      if (!(await candidate.isVisible({ timeout: 400 }))) continue;
      const attributes = await Promise.all(["data-testid", "id", "value", "aria-label"].map((name) => candidate.getAttribute(name)));
      const text = await candidate.innerText({ timeout: 800 });
      const haystack = normalise([...attributes, text].filter(Boolean).join(" "));
      const idMatches = !wantedId || new RegExp(`(^|[^a-z0-9])${wantedId.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}($|[^a-z0-9])`).test(haystack);
      const labelMatches = !wantedLabel || normalise(text) === wantedLabel || normalise(await candidate.getAttribute("aria-label")) === wantedLabel;
      if (idMatches && labelMatches) {
        await candidate.click({ timeout: 3_000 });
        return true;
      }
    } catch {
      // A stale candidate is not a match.
    }
  }
  return false;
}

export async function applyCheckoutPrefs(page: Page, prefs: CheckoutPrefs): Promise<string> {
  if (!prefs.deliveryMethod) {
    throw new CheckoutError("preference_mismatch", "Delivery method is required; checkout was not advanced.");
  }

  const deliverySelectors = prefs.deliveryMethod === "pickup" ? PICKUP_DELIVERY_SELECTORS : HOME_DELIVERY_SELECTORS;
  if (!(await clickFirstVisible(page, deliverySelectors))) {
    throw new CheckoutError("preference_mismatch", `Could not confirm ${prefs.deliveryMethod} delivery.`);
  }

  if (prefs.deliveryMethod === "pickup") {
    if (!prefs.pickupPointId && !prefs.pickupPointHint) {
      throw new CheckoutError("preference_mismatch", "A precise pickup point is required; nearest-point fallback is disabled.");
    }
    await fillFirst(page, PICKUP_SEARCH_SELECTORS, prefs.pickupPointHint ?? prefs.pickupPointId);
    if (!(await selectExactPickup(page, prefs.pickupPointId, prefs.pickupPointHint))) {
      throw new CheckoutError("preference_mismatch", "Saved pickup point was not found exactly; no alternative was selected.");
    }
    return "pickup point confirmed";
  }

  const addressValues: Array<[string | undefined, readonly string[]]> = [
    [prefs.recipientName, ADDRESS_NAME_SELECTORS], [prefs.addressLine, ADDRESS_LINE_SELECTORS],
    [prefs.postalCode, ADDRESS_POSTAL_SELECTORS], [prefs.city, ADDRESS_CITY_SELECTORS], [prefs.phone, ADDRESS_PHONE_SELECTORS],
  ];
  const suppliedAddress = addressValues.some(([value]) => Boolean(value?.trim()));
  if (suppliedAddress) {
    await clickFirstVisible(page, EDIT_ADDRESS_SELECTORS, 1_500);
    await Promise.all(addressValues.map(([value, selectors]) => fillFirst(page, selectors, value)));
    await clickFirstVisible(page, ["button:has-text('Save')", "button:has-text('Speichern')", "button:has-text('Enregistrer')", "button:has-text('Continue')", "button:has-text('Continuer')", "button:has-text('Weiter')", "[data-testid*='submit']"], 1_500);
  }

  if (prefs.paymentLast4?.trim()) {
    const last4 = prefs.paymentLast4.replace(/\D/g, "").slice(-4);
    if (last4.length !== 4) throw new CheckoutError("preference_mismatch", "paymentLast4 must contain four digits.");
    const card = page.getByText(new RegExp(`(?:\\*|•)*${last4}`)).first();
    if (!(await card.isVisible({ timeout: 3_000 }))) {
      throw new CheckoutError("preference_mismatch", `Card ending ${last4} was not found.`);
    }
    await card.click({ timeout: 3_000 });
  }
  return suppliedAddress ? "home delivery and supplied address confirmed" : "home delivery confirmed";
}
