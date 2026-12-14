import { afterEach, describe, expect, test } from "bun:test";

process.env.VITE_API_BASE_URL = "https://api.example.test";

const { CHAT_IDLE_TIMEOUT_MS, GENERIC_CHAT_ERROR, sendChatMessage, streamChatMessage } =
  await import("./chat");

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

  test("maps error frames to a generic message without echoing server detail", async () => {
    mockFetch(
      new Response(
        streamOf([
          frame("started", {}),
          frame("error", {
            status: 502,
            code: "upstream_error",
            detail: "LLM provider error (RuntimeError): connection string postgres://...",
          }),
        ]),
        { status: 200 },
      ),
    );

    const error = await sendChatMessage({ message: "Hi" }).catch((err: unknown) => err);
    expect(error).toBeInstanceOf(Error);
    expect((error as Error).message).toBe(GENERIC_CHAT_ERROR);
    expect((error as Error).message).not.toContain("postgres://");
  });

  test("maps error frames to friendly messages by status code", async () => {
    mockFetch(new Response(streamOf([frame("error", { status: 503 })]), { status: 200 }));
    const unavailable = await sendChatMessage({ message: "Hi" }).catch((err: unknown) => err);
    expect((unavailable as Error).message).toBe(
      "Chat service is temporarily unavailable. Please try again later.",
    );

    mockFetch(
      new Response(streamOf([frame("error", { status: 504, code: "stream_timeout" })]), {
        status: 200,
      }),
    );
    const timedOut = await sendChatMessage({ message: "Hi" }).catch((err: unknown) => err);
    expect((timedOut as Error).message).toBe(
      "The request took too long to complete. Please try again or simplify your question.",
    );
  });

  test("maps error frames by code even without a status", async () => {
    mockFetch(
      new Response(streamOf([frame("error", { code: "provider_timeout" })]), { status: 200 }),
    );

    const error = await sendChatMessage({ message: "Hi" }).catch((err: unknown) => err);
    expect((error as Error).message).toBe(
      "The request took too long to complete. Please try again or simplify your question.",
    );
  });

  test("echoes validation detail on 422 responses", async () => {
    mockFetch(new Response(JSON.stringify({ detail: "bad request" }), { status: 422 }));

    const error = await sendChatMessage({ message: "Hi" }).catch((err: unknown) => err);
    expect((error as Error).message).toBe("bad request");
  });

  test("ignores server detail on non-OK, non-422 responses", async () => {
    mockFetch(
      new Response(JSON.stringify({ detail: "LLM provider error (RuntimeError): boom" }), {
        status: 502,
      }),
    );

    const error = await sendChatMessage({ message: "Hi" }).catch((err: unknown) => err);
    expect((error as Error).message).toBe(GENERIC_CHAT_ERROR);
    expect((error as Error).message).not.toContain("boom");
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

  test("wraps fetch rejections in a friendly error", async () => {
    globalThis.fetch = (async () => {
      throw new TypeError("Failed to fetch");
    }) as typeof fetch;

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

describe("streamChatMessage", () => {
  test("emits started, token, and status callbacks before resolving complete", async () => {
    mockFetch(
      new Response(
        streamOf([
          frame("started", { thread_id: "thread-1", workflow: "general" }),
          frame("token", { text: "Hello ", msg: 0 }),
          frame("status", { message: "Using convert_salary_period…", tools: ["convert_salary_period"] }),
          frame("token", { text: "there", msg: 0 }),
          frame("complete", completePayload),
        ]),
        { status: 200, headers: { "Content-Type": "text/event-stream" } },
      ),
    );

    const seen: string[] = [];
    const response = await streamChatMessage(
      { message: "Hi", thread_id: null },
      {
        onStarted: (event) => seen.push(`started:${event.thread_id}:${event.workflow}`),
        onToken: (event) => seen.push(`token:${event.msg}:${event.text}`),
        onStatus: (event) => seen.push(`status:${event.message}:${event.tools.join(",")}`),
      },
    );

    expect(seen).toEqual([
      "started:thread-1:general",
      "token:0:Hello ",
      "status:Using convert_salary_period…:convert_salary_period",
      "token:0:there",
    ]);
    expect(response).toEqual(completePayload);
  });

  test("forwards later message indexes so new messages replace earlier text", async () => {
    mockFetch(
      new Response(
        streamOf([
          frame("token", { text: "Let me check.", msg: 0 }),
          frame("token", { text: "Checked.", msg: 1 }),
          frame("complete", completePayload),
        ]),
        { status: 200 },
      ),
    );

    const tokens: Array<{ text: string; msg: number }> = [];
    await streamChatMessage({ message: "Hi" }, { onToken: (event) => tokens.push(event) });

    expect(tokens).toEqual([
      { text: "Let me check.", msg: 0 },
      { text: "Checked.", msg: 1 },
    ]);
  });

  test("skips malformed progress frames without ending the stream", async () => {
    mockFetch(
      new Response(
        streamOf([
          frame("token", { text: 42, msg: 0 }),
          frame("status", { tools: [] }),
          frame("token", { text: "ok", msg: 0 }),
          frame("complete", completePayload),
        ]),
        { status: 200 },
      ),
    );

    const tokens: string[] = [];
    const statuses: string[] = [];
    const response = await streamChatMessage(
      { message: "Hi" },
      {
        onToken: (event) => tokens.push(event.text),
        onStatus: (event) => statuses.push(event.message),
      },
    );

    expect(tokens).toEqual(["ok"]);
    expect(statuses).toEqual([]);
    expect(response).toEqual(completePayload);
  });

  test("still surfaces error frames that arrive after tokens", async () => {
    mockFetch(
      new Response(
        streamOf([
          frame("token", { text: "partial", msg: 0 }),
          frame("error", { status: 502, detail: "boom" }),
        ]),
        { status: 200 },
      ),
    );

    const tokens: string[] = [];
    const error = await streamChatMessage(
      { message: "Hi" },
      { onToken: (event) => tokens.push(event.text) },
    ).catch((err: unknown) => err);

    expect(tokens).toEqual(["partial"]);
    expect((error as Error).message).toBe(GENERIC_CHAT_ERROR);
  });
});

describe("CHAT_IDLE_TIMEOUT_MS", () => {
  test("leaves headroom for several 10s server heartbeats", () => {
    expect(CHAT_IDLE_TIMEOUT_MS).toBe(30_000);
  });
});
