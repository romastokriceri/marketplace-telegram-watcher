declare module "ws" {
  class WebSocket {
    constructor(address: string);
    once(event: "open", listener: () => void): this;
    once(event: "message", listener: (data: { toString(): string }) => void): this;
    once(event: "error", listener: (error: Error) => void): this;
    send(data: string): void;
    close(): void;
    terminate(): void;
  }

  export default WebSocket;
}
