import websocket from "@fastify/websocket";
import Fastify, { type FastifyInstance } from "fastify";
import { z } from "zod";

const EchoMessage = z.object({
  type: z.literal("echo"),
  message: z.string().min(1).max(1_000),
});

export async function createApp(): Promise<FastifyInstance> {
  const app = Fastify({ logger: true });

  await app.register(websocket);

  app.get("/health", async () => ({ ok: true, service: "vinted-remote-spike" }));

  app.get("/ws", { websocket: true }, (socket) => {
    socket.on("message", (raw: { toString(): string }) => {
      const decoded = EchoMessage.safeParse(JSON.parse(raw.toString()));
      if (!decoded.success) {
        socket.send(JSON.stringify({ type: "error", code: "invalid_message" }));
        return;
      }
      socket.send(JSON.stringify({ type: "echo", message: decoded.data.message }));
    });
  });

  return app;
}
