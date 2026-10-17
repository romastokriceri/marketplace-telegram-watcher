import WebSocket from "ws";

const endpoint = process.argv[2] ?? process.env.REMOTE_WS_URL ?? "ws://127.0.0.1:8000/ws";
const attempts = 2;
const timeoutMs = 10_000;

function connectOnce(attempt: number): Promise<void> {
  return new Promise((resolve, reject) => {
    const socket = new WebSocket(endpoint);
    const timeout = setTimeout(() => {
      socket.terminate();
      reject(new Error(`attempt ${attempt}: timed out after ${timeoutMs}ms`));
    }, timeoutMs);

    socket.once("open", () => {
      socket.send(JSON.stringify({ type: "echo", message: `probe-${attempt}` }));
    });
    socket.once("message", (raw) => {
      clearTimeout(timeout);
      const message = JSON.parse(raw.toString()) as { type?: string; message?: string };
      if (message.type !== "echo" || message.message !== `probe-${attempt}`) {
        reject(new Error(`attempt ${attempt}: unexpected echo ${raw.toString()}`));
        socket.close();
        return;
      }
      console.log(`PASS attempt ${attempt}: echo received from ${endpoint}`);
      socket.close();
      resolve();
    });
    socket.once("error", (error) => {
      clearTimeout(timeout);
      reject(new Error(`attempt ${attempt}: ${error.message}`));
    });
  });
}

for (let attempt = 1; attempt <= attempts; attempt += 1) {
  await connectOnce(attempt);
}

console.log("PASS reconnect: two independent WebSocket connections succeeded");
