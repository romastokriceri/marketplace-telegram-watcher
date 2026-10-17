import { chromium } from "playwright-core";

export interface IpInfoResult {
  ip: string;
  org: string;
}

const HOSTING_ORG = /amazon|aws|azure|google cloud|digitalocean|hetzner|ovh|vultr|linode|hosting/i;

export function connectionKind(org: string): "isp" | "hosting_or_unknown" {
  return HOSTING_ORG.test(org) ? "hosting_or_unknown" : "isp";
}

export async function openIpInfoInSystemChrome(): Promise<IpInfoResult> {
  const browser = await chromium.launch({ channel: "chrome", headless: false });
  const page = await browser.newPage();
  await page.goto("https://ipinfo.io/json", { waitUntil: "domcontentloaded", timeout: 30_000 });
  const payload = await page.locator("body").textContent();
  if (!payload) {
    await browser.close();
    throw new Error("ipinfo returned an empty response");
  }

  const parsed = JSON.parse(payload) as Partial<IpInfoResult>;
  if (!parsed.ip || !parsed.org) {
    await browser.close();
    throw new Error("ipinfo response has no ip or org field");
  }

  return { ip: parsed.ip, org: parsed.org };
}
