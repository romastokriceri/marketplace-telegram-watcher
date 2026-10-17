# Vinted Remote Checkout

Stage 0 establishes the infrastructure spikes for browser checkout on a buyer's residential connection. It does not touch the Python bot or automate Vinted payment.

## Local setup

```powershell
cd vinted-remote
pnpm install
pnpm test
pnpm typecheck
pnpm lint
```

## Spike 1: WebSocket through a tunnel

Terminal 1:

```powershell
pnpm dev:server
```

Terminal 2, local proof:

```powershell
pnpm probe:ws ws://127.0.0.1:8000/ws
```

For a public tunnel, install `cloudflared` on the machine that runs the server and use:

```powershell
cloudflared tunnel --url http://127.0.0.1:8000
pnpm probe:ws wss://[tunnel-host]/ws
```

The probe opens, closes, and opens a second WebSocket. Both must echo their unique message; that is the reconnect proof. Authentication is intentionally absent in Stage 0 and will be added in Stage 1.5.

## Spike 2: Electron tray and a headed system Chrome

On macOS, with Google Chrome installed:

```bash
pnpm dev:client
```

Use **Check local IP in Chrome** in the tray menu. It opens a headed system Chrome through `playwright-core`, visits `https://ipinfo.io/json`, and puts the returned organisation in the tray menu. `isp` is only a heuristic; `hosting_or_unknown` is a stop signal for checkout and needs a human assessment.

The equivalent one-off command is:

```bash
pnpm --filter @vinted-remote/client check:browser
```

## Stage 0 result and limitations

- Server: Fastify `/health` and a schema-checked WebSocket echo endpoint.
- Client: tray-only Electron process with `online`, `connecting`, and `offline` states.
- Browser: headed, persistent checkout work is deliberately not implemented yet.
- Local proof, 2026-10-17: `/health` returned `200`; two separate WebSocket echo connections passed, proving reconnect behavior.
- Not verified here: `cloudflared` was not detected in this Windows workspace, so a real `wss://` tunnel and macOS Chrome run remain manual validation steps. Electron/esbuild platform binaries could not complete their download in this environment, therefore Vitest and the tray-app were not run here.

## Next stage

Stage 1 copies the four Python checkout reference files into `reference/python/`, documents the existing Buy -> prefs -> park sequence, then ports it into `packages/checkout-engine`. No Python integration happens before that package has unit and manual integration coverage.
