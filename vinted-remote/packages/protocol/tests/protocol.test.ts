import { describe, expect, it } from "vitest";
import {
  ClientMessageSchema,
  InternalCreateCommandSchema,
  parseClientMessage,
} from "../src/index.js";

const commandId = "7a1b84a6-5587-4738-a8dd-9ca10f6c90bc";

describe("remote checkout protocol", () => {
  it("accepts authenticated client metadata", () => {
    expect(ClientMessageSchema.parse({
      messageType: "auth",
      token: "a".repeat(32),
      version: "0.1.0",
      country: "DE",
      machineId: "machine-123",
      hostname: "buyer-mac",
      os: "darwin",
    }).messageType).toBe("auth");
  });

  it("requires a failure code for a failed command", () => {
    expect(() => ClientMessageSchema.parse({
      messageType: "result",
      commandId,
      ok: false,
      message: "Checkout failed",
    })).toThrow();
  });

  it("validates a prepare command and rejects non-HTTPS items", () => {
    const good = InternalCreateCommandSchema.parse({
      chatId: 123,
      type: "prepare_checkout",
      commandId,
      payload: { itemUrl: "https://www.vinted.de/items/123-example", domain: "de" },
    });
    expect(good.type).toBe("prepare_checkout");
    expect(() => InternalCreateCommandSchema.parse({
      chatId: 123,
      type: "prepare_checkout",
      payload: { itemUrl: "http://www.vinted.de/items/123-example", domain: "de" },
    })).toThrow();
  });

  it("does not throw on malformed wire data", () => {
    expect(parseClientMessage("not-json")).toBeUndefined();
  });
});
