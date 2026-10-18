import type { BrowserContext, Page } from "playwright-core";

export type VintedDomain = "de" | "fr" | "uk" | "us" | "es" | "it" | "pl";

export interface BrowserManager {
  getContext(profileKey: string): Promise<BrowserContext>;
  close(): Promise<void>;
}

export interface CheckoutPrefs {
  deliveryMethod?: "home" | "pickup";
  recipientName?: string;
  addressLine?: string;
  postalCode?: string;
  city?: string;
  phone?: string;
  paymentLast4?: string;
  pickupPointId?: string;
  pickupPointHint?: string;
}

export type CheckoutErrorCode =
  | "datadome_challenge"
  | "login_required"
  | "item_unavailable"
  | "selector_changed"
  | "timeout"
  | "invalid_item_url"
  | "checkout_not_found"
  | "checkout_already_confirmed"
  | "preference_mismatch";

export class CheckoutError extends Error {
  public readonly code: CheckoutErrorCode;

  public constructor(code: CheckoutErrorCode, message: string) {
    super(message);
    this.name = "CheckoutError";
    this.code = code;
  }
}

export interface EngineConfig {
  navigationTimeoutMs: number;
  stepTimeoutMs: number;
  popupTimeoutMs: number;
}

export const defaultEngineConfig: EngineConfig = {
  navigationTimeoutMs: 45_000,
  stepTimeoutMs: 25_000,
  popupTimeoutMs: 1_500,
};

export interface PrepareResult {
  ok: true;
  checkoutId: string;
  domain: VintedDomain;
  checkoutUrl: string;
  paySelector: string;
  screenshotBase64: string;
  message: string;
}

export interface PrepareFailure {
  ok: false;
  error: { code: CheckoutErrorCode; message: string };
  screenshotBase64?: string;
}

export interface ConfirmResult {
  ok: true;
  checkoutId: string;
  message: string;
}

export interface ConfirmFailure {
  ok: false;
  error: { code: CheckoutErrorCode; message: string };
}

export interface ParkedCheckout {
  id: string;
  page: Page;
  domain: VintedDomain;
  paySelector: string;
  paymentClicked: boolean;
}
