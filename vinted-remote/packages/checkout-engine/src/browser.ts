import { chromium, type BrowserContext } from "playwright-core";
import type { BrowserManager } from "./types.js";

export interface PersistentBrowserManagerOptions {
  profilesDir: string;
  channel?: "chrome";
  headless?: boolean;
}

export class PersistentBrowserManager implements BrowserManager {
  private readonly contexts = new Map<string, BrowserContext>();

  public constructor(private readonly options: PersistentBrowserManagerOptions) {}

  public async getContext(profileKey: string): Promise<BrowserContext> {
    const current = this.contexts.get(profileKey);
    if (current && !current.pages().every((page) => page.isClosed())) return current;

    const context = await chromium.launchPersistentContext(`${this.options.profilesDir}/${profileKey}`, {
      channel: this.options.channel ?? "chrome",
      headless: this.options.headless ?? false,
      viewport: { width: 1440, height: 1000 },
    });
    this.contexts.set(profileKey, context);
    return context;
  }

  public async close(): Promise<void> {
    await Promise.all([...this.contexts.values()].map((context) => context.close()));
    this.contexts.clear();
  }
}
