import { z } from "zod";

export const CHECKOUT_COMMAND_TYPES = ["prepare_checkout", "confirm_payment", "cancel"] as const;
export const CheckoutCommandTypeSchema = z.enum(CHECKOUT_COMMAND_TYPES);
export type CheckoutCommandType = z.infer<typeof CheckoutCommandTypeSchema>;

export const CheckoutFailureCodeSchema = z.enum([
  "datadome_challenge",
  "login_required",
  "item_unavailable",
  "selector_changed",
  "timeout",
  "invalid_item_url",
  "checkout_not_found",
  "checkout_already_confirmed",
  "preference_mismatch",
  "client_offline",
  "cancelled",
  "browser_error",
]);
export type CheckoutFailureCode = z.infer<typeof CheckoutFailureCodeSchema>;

const CommandIdSchema = z.string().uuid();
const ItemUrlSchema = z.string().url().refine((value) => value.startsWith("https://"), {
  message: "itemUrl must use HTTPS",
});

export const PrepareCheckoutPayloadSchema = z.object({
  itemUrl: ItemUrlSchema,
  domain: z.enum(["de", "fr", "uk", "us", "es", "it", "pl"]),
  checkoutPrefs: z.object({
    deliveryMethod: z.enum(["home", "pickup"]).optional(),
    pickupPointId: z.string().max(200).optional(),
    pickupPointHint: z.string().max(500).optional(),
  }).strict().optional(),
}).strict();

export const ConfirmPaymentPayloadSchema = z.object({
  checkoutId: z.string().min(8).max(200),
}).strict();

export const CancelPayloadSchema = z.object({
  checkoutId: z.string().min(8).max(200).optional(),
}).strict();

export const CommandPayloadSchema = z.discriminatedUnion("type", [
  z.object({ type: z.literal("prepare_checkout"), payload: PrepareCheckoutPayloadSchema }).strict(),
  z.object({ type: z.literal("confirm_payment"), payload: ConfirmPaymentPayloadSchema }).strict(),
  z.object({ type: z.literal("cancel"), payload: CancelPayloadSchema }).strict(),
]);

const ServerCommandFields = {
  messageType: z.literal("command"),
  commandId: CommandIdSchema,
} as const;

export const ServerCommandSchema = z.discriminatedUnion("type", [
  z.object({ ...ServerCommandFields, type: z.literal("prepare_checkout"), payload: PrepareCheckoutPayloadSchema }).strict(),
  z.object({ ...ServerCommandFields, type: z.literal("confirm_payment"), payload: ConfirmPaymentPayloadSchema }).strict(),
  z.object({ ...ServerCommandFields, type: z.literal("cancel"), payload: CancelPayloadSchema }).strict(),
]);
export type ServerCommand = z.infer<typeof ServerCommandSchema>;

export const ClientAuthSchema = z.object({
  messageType: z.literal("auth"),
  token: z.string().min(32).max(512),
  version: z.string().min(1).max(100),
  country: z.string().regex(/^[A-Z]{2}$/),
  machineId: z.string().min(8).max(200),
  hostname: z.string().min(1).max(255),
  os: z.string().min(1).max(100),
}).strict();

export const ClientHeartbeatSchema = z.object({
  messageType: z.literal("heartbeat"),
  at: z.string().datetime(),
}).strict();

export const ClientAckSchema = z.object({
  messageType: z.literal("ack"),
  commandId: CommandIdSchema,
}).strict();

export const ClientProgressSchema = z.object({
  messageType: z.literal("progress"),
  commandId: CommandIdSchema,
  stage: z.enum(["opening_browser", "opening_item", "selecting_buy", "checking_preferences", "checkout_ready"]),
  message: z.string().min(1).max(500),
}).strict();

export const ClientResultSchema = z.object({
  messageType: z.literal("result"),
  commandId: CommandIdSchema,
  ok: z.boolean(),
  checkoutId: z.string().min(8).max(200).optional(),
  error: z.object({
    code: CheckoutFailureCodeSchema,
    message: z.string().min(1).max(1_000),
  }).strict().optional(),
  message: z.string().min(1).max(1_000),
}).strict().superRefine((value, ctx) => {
  if (!value.ok && !value.error) {
    ctx.addIssue({ code: z.ZodIssueCode.custom, message: "failed result requires error" });
  }
});

// ``ClientResultSchema`` has a cross-field refinement, which Zod 3 represents
// as an effect. A regular union preserves that validation; discriminatedUnion
// accepts only plain object schemas.
export const ClientMessageSchema = z.union([
  ClientAuthSchema,
  ClientHeartbeatSchema,
  ClientAckSchema,
  ClientProgressSchema,
  ClientResultSchema,
]);
export type ClientMessage = z.infer<typeof ClientMessageSchema>;

const InternalCommandFields = {
  chatId: z.number().int().positive(),
  commandId: CommandIdSchema.optional(),
} as const;

export const InternalCreateCommandSchema = z.discriminatedUnion("type", [
  z.object({ ...InternalCommandFields, type: z.literal("prepare_checkout"), payload: PrepareCheckoutPayloadSchema }).strict(),
  z.object({ ...InternalCommandFields, type: z.literal("confirm_payment"), payload: ConfirmPaymentPayloadSchema }).strict(),
  z.object({ ...InternalCommandFields, type: z.literal("cancel"), payload: CancelPayloadSchema }).strict(),
]);
export type InternalCreateCommand = z.infer<typeof InternalCreateCommandSchema>;

export function parseClientMessage(raw: string): ClientMessage | undefined {
  try {
    return ClientMessageSchema.parse(JSON.parse(raw));
  } catch {
    return undefined;
  }
}
