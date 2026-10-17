import { app, Menu, nativeImage, Tray } from "electron";
import { openIpInfoInSystemChrome, connectionKind } from "./browser.js";

type TrayState = "online" | "connecting" | "offline";

let tray: Tray | undefined;
let state: TrayState = "offline";

function iconFor(current: TrayState) {
  const color = current === "online" ? "#22c55e" : current === "connecting" ? "#f59e0b" : "#ef4444";
  return nativeImage.createFromDataURL(
    `data:image/svg+xml;base64,${Buffer.from(
      `<svg xmlns="http://www.w3.org/2000/svg" width="16" height="16"><circle cx="8" cy="8" r="6" fill="${color}"/></svg>`,
    ).toString("base64")}`,
  );
}

function refreshMenu(detail = "Not connected") {
  tray?.setImage(iconFor(state));
  tray?.setToolTip(`Vinted Remote: ${state}`);
  tray?.setContextMenu(
    Menu.buildFromTemplate([
      { label: `Status: ${state}`, enabled: false },
      { label: detail, enabled: false },
      { type: "separator" },
      {
        label: "Check local IP in Chrome",
        click: async () => {
          state = "connecting";
          refreshMenu("Opening system Chrome…");
          try {
            const result = await openIpInfoInSystemChrome();
            const kind = connectionKind(result.org);
            state = kind === "isp" ? "online" : "offline";
            refreshMenu(`${result.org} (${kind})`);
          } catch (error) {
            state = "offline";
            refreshMenu(error instanceof Error ? error.message : "Browser check failed");
          }
        },
      },
      { type: "separator" },
      { label: "Quit", click: () => app.quit() },
    ]),
  );
}

app.whenReady().then(() => {
  tray = new Tray(iconFor(state));
  refreshMenu();
});
