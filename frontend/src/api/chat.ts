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

export interface ChatHistoryMessage {
  seq: number;
  role: "user" | "assistant";
  content: string;
  blocks: ResponseBlock[];
  next_prompts: string[];
  tools_used: string[];
  created_at: string | null;
}

export interface ChatThreadHistory {
  thread_id: string;
  title: string;
  created_at: string | null;
  last_active_at: string | null;
  message_count: number;
  messages: ChatHistoryMessage[];
}

export interface ChatThreadSummary {
  thread_id: string;
  title: string;
  last_active_at: string | null;
  message_count: number;
}

export class ThreadNotFoundError extends Error {
  constructor() {
    super("This chat couldn't be found. It may have expired after 7 days without activity.");
    this.name = "ThreadNotFoundError";
  }
}

// Idle deadline for the SSE stream. Any bytes from the server (heartbeat
// ping, sent every 10s) reset it, so slow-but-alive turns never abort.
// There is no total deadline: the server's own safety cap ends truly
// stuck turns with an error frame.
export const CHAT_IDLE_TIMEOUT_MS = 30_000;

export interface SendChatMessageOptions {
  idleTimeoutMs?: number;
}

export interface ChatStartedEvent {
  thread_id: string;
  workflow: string;
}

export interface ChatTokenEvent {
  text: string;
  /** Per-turn assistant message index; a new value replaces earlier streamed text. */
  msg: number;
}

export interface ChatStatusEvent {
  message: string;
  tools: string[];
}

export interface StreamChatMessageCallbacks {
  onStarted?: (event: ChatStartedEvent) => void;
  onToken?: (event: ChatTokenEvent) => void;
  onStatus?: (event: ChatStatusEvent) => void;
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

// User-safe error messages. Server-provided detail is never shown verbatim
// (except 422 validation feedback about the user's own input) so upstream
// internals can't leak into the UI. Detailed diagnostics stay in backend logs.
export const GENERIC_CHAT_ERROR =
  "Something went wrong while processing your request. Please try again.";
const SERVICE_UNAVAILABLE_ERROR =
  "Chat service is temporarily unavailable. Please try again later.";
const TIMEOUT_ERROR =
  "The request took too long to complete. Please try again or simplify your question.";
const INVALID_REQUEST_ERROR = "Please check your message and try again.";

function publicErrorMessage(status: unknown, code?: unknown): string {
  if (code === "provider_timeout" || code === "stream_timeout" || status === 504) {
    return TIMEOUT_ERROR;
  }
  if (code === "service_unavailable" || status === 503) {
    return SERVICE_UNAVAILABLE_ERROR;
  }
  if (status === 422) {
    return INVALID_REQUEST_ERROR;
  }
  return GENERIC_CHAT_ERROR;
}

async function readErrorMessage(response: Response): Promise<string> {
  // Only 422 validation errors echo server detail: they describe the user's
  // own input ("Message must not be empty.") and carry no upstream internals.
  if (response.status === 422) {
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
      // Ignore non-JSON error bodies and fall back below.
    }
    return INVALID_REQUEST_ERROR;
  }
  return publicErrorMessage(response.status);
}

function readStreamErrorMessage(data: unknown): string {
  if (typeof data === "object" && data !== null) {
    const record = data as { code?: unknown; status?: unknown };
    return publicErrorMessage(record.status, record.code);
  }
  return GENERIC_CHAT_ERROR;
}

function asStartedEvent(data: unknown): ChatStartedEvent | null {
  if (typeof data !== "object" || data === null) {
    return null;
  }
  const record = data as { thread_id?: unknown; workflow?: unknown };
  if (typeof record.thread_id !== "string" || typeof record.workflow !== "string") {
    return null;
  }
  return { thread_id: record.thread_id, workflow: record.workflow };
}

function asTokenEvent(data: unknown): ChatTokenEvent | null {
  if (typeof data !== "object" || data === null) {
    return null;
  }
  const record = data as { text?: unknown; msg?: unknown };
  if (typeof record.text !== "string" || typeof record.msg !== "number") {
    return null;
  }
  return { text: record.text, msg: record.msg };
}

function asStatusEvent(data: unknown): ChatStatusEvent | null {
  if (typeof data !== "object" || data === null) {
    return null;
  }
  const record = data as { message?: unknown; tools?: unknown };
  if (typeof record.message !== "string") {
    return null;
  }
  const tools = Array.isArray(record.tools)
    ? record.tools.filter((tool): tool is string => typeof tool === "string")
    : [];
  return { message: record.message, tools };
}

export async function streamChatMessage(
  payload: ChatRequestPayload,
  callbacks: StreamChatMessageCallbacks = {},
  signal?: AbortSignal,
  options?: SendChatMessageOptions,
): Promise<ChatResponse> {
  if (!API_BASE_URL) {
    // Build/deploy misconfiguration: keep the env var name out of the UI.
    throw new Error(SERVICE_UNAVAILABLE_ERROR, {
      cause: new Error("VITE_API_BASE_URL is not configured."),
    });
  }

  const idleTimeoutMs = options?.idleTimeoutMs ?? CHAT_IDLE_TIMEOUT_MS;

  let response: Response;
  try {
    response = await fetch(`${API_BASE_URL}/chat/stream`, {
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
  } catch (err: unknown) {
    if (err instanceof DOMException && err.name === "AbortError") {
      throw err;
    }
    throw new Error("Lost connection to the chat server.", { cause: err });
  }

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
        if (frame?.event === "started") {
          const started = asStartedEvent(frame.data);
          if (started) {
            callbacks.onStarted?.(started);
          }
        } else if (frame?.event === "token") {
          const token = asTokenEvent(frame.data);
          if (token) {
            callbacks.onToken?.(token);
          }
        } else if (frame?.event === "status") {
          const status = asStatusEvent(frame.data);
          if (status) {
            callbacks.onStatus?.(status);
          }
        }
        // ping frames carry liveness only; malformed progress frames are skipped.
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

export async function sendChatMessage(
  payload: ChatRequestPayload,
  signal?: AbortSignal,
  options?: SendChatMessageOptions,
): Promise<ChatResponse> {
  return streamChatMessage(payload, {}, signal, options);
}

function requireApiBaseUrl(): string {
  if (!API_BASE_URL) {
    // Build/deploy misconfiguration: keep the env var name out of the UI.
    throw new Error(SERVICE_UNAVAILABLE_ERROR, {
      cause: new Error("VITE_API_BASE_URL is not configured."),
    });
  }
  return API_BASE_URL;
}

export async function fetchThreadHistory(
  threadId: string,
  signal?: AbortSignal,
): Promise<ChatThreadHistory> {
  const baseUrl = requireApiBaseUrl();
  let response: Response;
  try {
    response = await fetch(`${baseUrl}/chat/${encodeURIComponent(threadId)}`, {
      method: "GET",
      headers: { Accept: "application/json" },
      signal,
    });
  } catch (err: unknown) {
    if (err instanceof DOMException && err.name === "AbortError") {
      throw err;
    }
    throw new Error("Lost connection to the chat server.", { cause: err });
  }
  if (response.status === 404) {
    throw new ThreadNotFoundError();
  }
  if (!response.ok) {
    throw new Error(await readErrorMessage(response));
  }
  return (await response.json()) as ChatThreadHistory;
}

export async function resolveThreads(
  threadIds: string[],
  signal?: AbortSignal,
): Promise<ChatThreadSummary[] | null> {
  if (threadIds.length === 0) {
    return [];
  }
  const baseUrl = requireApiBaseUrl();
  let response: Response;
  try {
    response = await fetch(`${baseUrl}/chat/threads/resolve`, {
      method: "POST",
      headers: {
        Accept: "application/json",
        "Content-Type": "application/json",
      },
      body: JSON.stringify({ thread_ids: threadIds }),
      signal,
    });
  } catch (err: unknown) {
    if (err instanceof DOMException && err.name === "AbortError") {
      throw err;
    }
    // Sidebar hydration is auxiliary: any transport failure keeps local titles.
    return null;
  }
  if (!response.ok) {
    // 503 means no database (keep local); other failures also keep local.
    return null;
  }
  const body = (await response.json()) as { threads?: ChatThreadSummary[] };
  return Array.isArray(body.threads) ? body.threads : [];
}
