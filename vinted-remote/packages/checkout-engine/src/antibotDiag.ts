const AUTH_OR_CATALOG_MARKERS = [
  "data-testid=\"auth-select-type", "auth-select-type--login-email",
  "data-testid=\"auth--email\"", "data-testid=\"header--login-button\"",
  "name=\"username\"", "name=\"email\"", "type=\"email\"",
  "autocomplete=\"username\"", "autocomplete=\"email\"", "product-item-id-",
  "data-testid=\"item-buy-button\"",
];
const HARD_CHALLENGE_NEEDLES = [
  "geo.captcha", "cf-challenge", "challenge-platform", "cf-browser-verification",
  "please verify you are a human", "unusual traffic", "verify you are human",
  "attention required", "captcha-delivery.com", "dd.prod.captcha-delivery",
  "just a moment", "checking your browser", "access denied",
];

export function looksLikeHardChallenge(html: string): boolean {
  const lower = html.toLowerCase();
  if (!lower || AUTH_OR_CATALOG_MARKERS.some((marker) => lower.includes(marker))) return false;
  if (HARD_CHALLENGE_NEEDLES.some((needle) => lower.includes(needle))) return true;
  return lower.length < 8_000 && lower.includes("datadome") && lower.includes("captcha");
}
