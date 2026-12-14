export const API_BASE_URL = (import.meta.env.VITE_API_BASE_URL ?? "").trim().replace(/\/$/, "");

export type ResponseBlock =
  | { type: "markdown"; content: string }
  | { type: "openui"; content: string };

export interface ChatResponse {
  thread_id: string;
  workflow: string;
  status: string;
  message: string;
  blocks: ResponseBlock[];
  next_prompts: string[];
  tools_used: string[];
}

export interface ChatRequestPayload {
  message: string;
  thread_id?: string | null;
}

// Idle deadline for the SSE stream. Any bytes from the server (heartbeat
// ping, sent every 10s) reset it, so slow-but-alive turns never abort.
// There is no total deadline: the server's own safety cap ends truly
// stuck turns with an error frame.
export const CHAT_IDLE_TIMEOUT_MS = 30_000;

export interface SendChatMessageOptions {
  idleTimeoutMs?: number;
}

interface SseFrame {
  event: string;
  data: unknown;
}

function parseSseFrame(frame: string): SseFrame | null {
  let event = "message";
  const dataLines: string[] = [];
  for (const rawLine of frame.split("\n")) {
    const line = rawLine.endsWith("\r") ? rawLine.slice(0, -1) : rawLine;
    if (line.startsWith(":")) {
      continue;
    }
    if (line.startsWith("event:")) {
      event = line.slice(6).trim() || "message";
    } else if (line.startsWith("data:")) {
      dataLines.push(line.slice(5).trimStart());
    }
  }
  if (dataLines.length === 0) {
    return null;
  }
  try {
    return { event, data: JSON.parse(dataLines.join("\n")) as unknown };
  } catch {
    return null;
  }
}

async function readErrorMessage(response: Response): Promise<string> {
  try {
    const body = (await response.json()) as {
      detail?: string | Array<{ msg?: string }>;
    };
    if (typeof body.detail === "string" && body.detail.trim()) {
      return body.detail.trim();
    }
    if (Array.isArray(body.detail)) {
      const messages = body.detail
        .map((item) => item?.msg?.trim())
        .filter((msg): msg is string => Boolean(msg));
      if (messages.length > 0) {
        return messages.join("; ");
      }
    }
  } catch {
    // Ignore non-JSON error bodies and fall back to status text.
  }
  return `Request failed with status ${response.status}`;
}

function readStreamErrorMessage(data: unknown): string {
  if (typeof data === "object" && data !== null) {
    const record = data as { detail?: unknown; status?: unknown };
    if (typeof record.detail === "string" && record.detail.trim()) {
      return record.detail.trim();
    }
    if (typeof record.status === "number") {
      return `Request failed with status ${record.status}`;
    }
  }
  return "Chat stream ended with an error.";
}

export async function sendChatMessage(
  payload: ChatRequestPayload,
  signal?: AbortSignal,
  options?: SendChatMessageOptions,
): Promise<ChatResponse> {
  if (!API_BASE_URL) {
    throw new Error("VITE_API_BASE_URL is not configured.");
  }

  const idleTimeoutMs = options?.idleTimeoutMs ?? CHAT_IDLE_TIMEOUT_MS;

  const response = await fetch(`${API_BASE_URL}/chat/stream`, {
    method: "POST",
    headers: {
      Accept: "text/event-stream",
      "Content-Type": "application/json",
    },
    body: JSON.stringify({
      message: payload.message,
      thread_id: payload.thread_id ?? null,
    }),
    signal,
  });

  if (!response.ok) {
    throw new Error(await readErrorMessage(response));
  }
  if (!response.body) {
    throw new Error("Chat stream ended unexpectedly.");
  }

  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  let idleExpired = false;
  let idleTimer: ReturnType<typeof setTimeout> | undefined;
  const onAbort = () => {
    void reader.cancel();
  };
  signal?.addEventListener("abort", onAbort);

  const resetIdleTimer = () => {
    if (idleTimer !== undefined) {
      clearTimeout(idleTimer);
    }
    idleTimer = setTimeout(() => {
      idleExpired = true;
      void reader.cancel();
    }, idleTimeoutMs);
  };

  try {
    resetIdleTimer();
    for (;;) {
      // Idle expiry and caller aborts resolve the read as done; only a
      // transport failure rejects here.
      const { done, value } = await reader.read().catch((err: unknown) => {
        throw new Error("Lost connection to the chat server.", { cause: err });
      });
      if (done) {
        break;
      }
      // Any bytes prove liveness, even before a full frame parses.
      resetIdleTimer();
      buffer += decoder.decode(value, { stream: true });

      let boundary = buffer.indexOf("\n\n");
      while (boundary !== -1) {
        const frame = parseSseFrame(buffer.slice(0, boundary));
        buffer = buffer.slice(boundary + 2);
        if (frame?.event === "complete") {
          return frame.data as ChatResponse;
        }
        if (frame?.event === "error") {
          throw new Error(readStreamErrorMessage(frame.data));
        }
        // started/ping frames carry liveness only.
        boundary = buffer.indexOf("\n\n");
      }
    }
  } finally {
    if (idleTimer !== undefined) {
      clearTimeout(idleTimer);
    }
    signal?.removeEventListener("abort", onAbort);
    reader.releaseLock();
  }

  if (idleExpired) {
    throw new Error(
      `Chat request stalled: no response from the server for ${Math.round(idleTimeoutMs / 1000)}s.`,
    );
  }
  if (signal?.aborted) {
    throw new DOMException("The chat request was aborted.", "AbortError");
  }
  throw new Error("Chat stream ended unexpectedly.");
}
