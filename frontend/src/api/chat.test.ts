import { afterEach, describe, expect, test } from "bun:test";

process.env.VITE_API_BASE_URL = "https://api.example.test";

const { CHAT_IDLE_TIMEOUT_MS, sendChatMessage } = await import("./chat");

const originalFetch = globalThis.fetch;
afterEach(() => {
  globalThis.fetch = originalFetch;
});

const encoder = new TextEncoder();

function frame(event: string, data: unknown): string {
  return `event: ${event}\ndata: ${JSON.stringify(data)}\n\n`;
}

function streamOf(chunks: string[]): ReadableStream<Uint8Array> {
  return new ReadableStream<Uint8Array>({
    start(controller) {
      for (const chunk of chunks) {
        controller.enqueue(encoder.encode(chunk));
      }
      controller.close();
    },
  });
}

function mockFetch(response: Response, onUrl?: (url: string) => void) {
  globalThis.fetch = (async (input: string | URL | Request) => {
    onUrl?.(String(input));
    return response;
  }) as typeof fetch;
}

const completePayload = {
  thread_id: "thread-1",
  workflow: "general",
  status: "completed",
  message: "Hello there",
  blocks: [{ type: "markdown", content: "Hello there" }],
  next_prompts: ["Follow up"],
  tools_used: [],
};

describe("sendChatMessage", () => {
  test("posts to /chat/stream and resolves on the complete frame", async () => {
    let lastUrl = "";
    mockFetch(
      new Response(
        streamOf([
          frame("started", { thread_id: "thread-1", workflow: "general" }),
          frame("ping", {}),
          // Split the terminal frame across chunks to cover incremental parsing.
          frame("complete", completePayload).slice(0, 41),
          frame("complete", completePayload).slice(41),
        ]),
        { status: 200, headers: { "Content-Type": "text/event-stream" } },
      ),
      (url) => {
        lastUrl = url;
      },
    );

    const response = await sendChatMessage({ message: "Hi", thread_id: null });

    expect(lastUrl).toBe("https://api.example.test/chat/stream");
    expect(response).toEqual(completePayload);
  });

  test("throws the server detail on an error frame", async () => {
    mockFetch(
      new Response(streamOf([frame("started", {}), frame("error", { status: 502, detail: "boom" })]), {
        status: 200,
      }),
    );

    const error = await sendChatMessage({ message: "Hi" }).catch((err: unknown) => err);
    expect(error).toBeInstanceOf(Error);
    expect((error as Error).message).toBe("boom");
  });

  test("falls back to status text when the error frame has no detail", async () => {
    mockFetch(new Response(streamOf([frame("error", { status: 503 })]), { status: 200 }));

    const error = await sendChatMessage({ message: "Hi" }).catch((err: unknown) => err);
    expect((error as Error).message).toBe("Request failed with status 503");
  });

  test("throws the JSON detail on a non-OK response", async () => {
    mockFetch(new Response(JSON.stringify({ detail: "bad request" }), { status: 422 }));

    const error = await sendChatMessage({ message: "Hi" }).catch((err: unknown) => err);
    expect((error as Error).message).toBe("bad request");
  });

  test("throws when the stream ends without a terminal frame", async () => {
    mockFetch(new Response(streamOf([frame("started", {})]), { status: 200 }));

    const error = await sendChatMessage({ message: "Hi" }).catch((err: unknown) => err);
    expect((error as Error).message).toBe("Chat stream ended unexpectedly.");
  });

  test("aborts with a stall error when no bytes arrive in time", async () => {
    mockFetch(
      new Response(
        new ReadableStream<Uint8Array>({
          start() {
            // Never enqueues: the idle timer must fire.
          },
        }),
        { status: 200 },
      ),
    );

    const error = await sendChatMessage({ message: "Hi" }, undefined, { idleTimeoutMs: 20 }).catch(
      (err: unknown) => err,
    );
    expect((error as Error).message).toContain("stalled");
  });

  test("resets the idle timer on every chunk", async () => {
    mockFetch(
      new Response(
        new ReadableStream<Uint8Array>({
          async start(controller) {
            for (let i = 0; i < 4; i++) {
              controller.enqueue(encoder.encode(frame("ping", {})));
              await new Promise((resolve) => setTimeout(resolve, 15));
            }
            controller.enqueue(encoder.encode(frame("complete", completePayload)));
            controller.close();
          },
        }),
        { status: 200 },
      ),
    );

    // Total elapsed (~60ms) exceeds the idle budget, but gaps stay under it.
    const response = await sendChatMessage({ message: "Hi" }, undefined, { idleTimeoutMs: 40 });
    expect(response).toEqual(completePayload);
  });

  test("wraps transport failures in a friendly error", async () => {
    mockFetch(
      new Response(
        new ReadableStream<Uint8Array>({
          start(controller) {
            controller.error(new TypeError("Failed to fetch"));
          },
        }),
        { status: 200 },
      ),
    );

    const error = await sendChatMessage({ message: "Hi" }).catch((err: unknown) => err);
    expect(error).toBeInstanceOf(Error);
    expect((error as Error).message).toBe("Lost connection to the chat server.");
    expect((error as Error).cause).toBeInstanceOf(TypeError);
  });

  test("surfaces caller aborts as AbortError", async () => {
    mockFetch(
      new Response(
        new ReadableStream<Uint8Array>({
          start() {
            // Never enqueues: the caller abort must end the read.
          },
        }),
        { status: 200 },
      ),
    );
    const controller = new AbortController();
    setTimeout(() => controller.abort(), 10);

    const error = await sendChatMessage({ message: "Hi" }, controller.signal, {
      idleTimeoutMs: 5_000,
    }).catch((err: unknown) => err);
    expect(error).toBeInstanceOf(DOMException);
    expect((error as DOMException).name).toBe("AbortError");
  });
});

describe("CHAT_IDLE_TIMEOUT_MS", () => {
  test("leaves headroom for several 10s server heartbeats", () => {
    expect(CHAT_IDLE_TIMEOUT_MS).toBe(30_000);
  });
});
