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

// Client-side request deadline. Must exceed the backend's total turn budget
// (chat_turn_timeout_seconds, 55s) so slow turns surface the server's error
// instead of a client-side timeout while the server keeps spending.
const CHAT_TIMEOUT_MS = 60_000;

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

export async function sendChatMessage(
  payload: ChatRequestPayload,
  signal?: AbortSignal,
): Promise<ChatResponse> {
  if (!API_BASE_URL) {
    throw new Error("VITE_API_BASE_URL is not configured.");
  }

  const timeoutSignal = AbortSignal.timeout(CHAT_TIMEOUT_MS);
  const combinedSignal = signal ? AbortSignal.any([signal, timeoutSignal]) : timeoutSignal;

  const response = await fetch(`${API_BASE_URL}/chat`, {
    method: "POST",
    headers: {
      Accept: "application/json",
      "Content-Type": "application/json",
    },
    body: JSON.stringify({
      message: payload.message,
      thread_id: payload.thread_id ?? null,
    }),
    signal: combinedSignal,
  });

  if (!response.ok) {
    throw new Error(await readErrorMessage(response));
  }

  return (await response.json()) as ChatResponse;
}
