import { createApp } from "./app.js";

const host = process.env.REMOTE_HOST ?? "127.0.0.1";
const port = Number(process.env.REMOTE_PORT ?? "8000");

if (!Number.isInteger(port) || port < 1 || port > 65_535) {
  throw new Error("REMOTE_PORT must be a valid TCP port");
}

const app = await createApp();

try {
  await app.listen({ host, port });
} catch (error) {
  app.log.error(error);
  process.exitCode = 1;
}
