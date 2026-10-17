import { describe, expect, it } from "vitest";
import { connectionKind } from "./browser.js";

describe("connectionKind", () => {
  it("flags a known hosting ASN", () => {
    expect(connectionKind("AS24940 Hetzner Online GmbH")).toBe("hosting_or_unknown");
  });

  it("keeps an ISP response distinct from known hosting providers", () => {
    expect(connectionKind("AS12389 Rostelecom")).toBe("isp");
  });
});
