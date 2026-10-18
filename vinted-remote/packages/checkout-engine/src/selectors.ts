export const BUY_BUTTON_SELECTORS = [
  "[data-testid='item-buy-button']", "[data-testid='buy-now-button']",
  "[data-testid='item-sidebar-buy-button']", "button[data-testid*='buy']",
  "a[data-testid*='buy']", "button:has-text('Buy now')", "button:has-text('Buy')",
  "button:has-text('Kaufen')", "button:has-text('Jetzt kaufen')",
  "button:has-text('Acheter')", "button:has-text('Acheter maintenant')",
  "button:has-text('Comprar')", "button:has-text('Comprar ahora')",
  "button:has-text('Acquista')", "button:has-text('Acquista ora')",
  "button:has-text('Kup teraz')", "button:has-text('Купить')",
] as const;

export const PAY_SCREEN_SELECTORS = [
  "[data-testid='checkout-submit']", "[data-testid='pay-button']",
  "[data-testid='checkout-pay-button']", "button[data-testid*='pay']",
  "button:has-text('Pay')", "button:has-text('Pay now')", "button:has-text('Zahlen')",
  "button:has-text('Payer')", "button:has-text('Zapłać')", "button:has-text('Оплатить')",
] as const;

export const HOME_DELIVERY_SELECTORS = [
  "[data-testid*='home-delivery']", "[data-testid*='shipping-home']",
  "button:has-text('Home delivery')", "label:has-text('Home delivery')",
  "button:has-text('Livraison à domicile')", "label:has-text('Livraison à domicile')",
  "button:has-text('Lieferung nach Hause')", "label:has-text('Lieferung nach Hause')",
] as const;

export const PICKUP_DELIVERY_SELECTORS = [
  "[data-testid*='pickup']", "[data-testid*='parcel-point']", "[data-testid*='point-relais']",
  "button:has-text('Pickup point')", "label:has-text('Pickup point')",
  "button:has-text('Point Relais')", "label:has-text('Point Relais')",
  "button:has-text('Abholpunkt')", "label:has-text('Abholpunkt')",
] as const;

export const EDIT_ADDRESS_SELECTORS = [
  "[data-testid*='edit-address']", "[data-testid*='change-address']",
  "button:has-text('Change')", "button:has-text('Edit')", "button:has-text('Modifier')",
  "button:has-text('Ändern')", "a:has-text('Change address')", "a:has-text('Edit address')",
] as const;

export const ADDRESS_NAME_SELECTORS = ["input[name*='name' i]", "input[autocomplete='name']", "input[data-testid*='name']", "input[placeholder*='Name' i]"] as const;
export const ADDRESS_LINE_SELECTORS = ["input[name*='address' i]", "input[autocomplete='street-address']", "input[data-testid*='address']", "input[placeholder*='Address' i]", "input[placeholder*='Street' i]"] as const;
export const ADDRESS_POSTAL_SELECTORS = ["input[name*='postal' i]", "input[name*='zip' i]", "input[autocomplete='postal-code']", "input[data-testid*='postal']", "input[placeholder*='Postal' i]", "input[placeholder*='PLZ' i]"] as const;
export const ADDRESS_CITY_SELECTORS = ["input[name*='city' i]", "input[autocomplete='address-level2']", "input[data-testid*='city']", "input[placeholder*='City' i]", "input[placeholder*='Ville' i]"] as const;
export const ADDRESS_PHONE_SELECTORS = ["input[name*='phone' i]", "input[type='tel']", "input[autocomplete='tel']", "input[data-testid*='phone']"] as const;
export const PICKUP_SEARCH_SELECTORS = ["input[placeholder*='Search' i]", "input[data-testid*='search']", "input[data-testid*='pickup']", "input[type='search']"] as const;
