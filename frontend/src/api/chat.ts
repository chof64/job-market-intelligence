import { API_BASE_URL } from "@/api/health";

export interface ChatStatusResponse {
  llm_configured: boolean;
  model: string;
  base_url_host: string;
  workflow: string;
  tools: string[];
}

export interface UIStatItem {
  label: string;
  value: string;
}

export interface UIBlock {
  type: "stat_grid";
  title?: string | null;
  items: UIStatItem[];
}

export interface ChatResponse {
  thread_id: string;
  workflow: string;
  status: string;
  message: string;
  ui_blocks: UIBlock[];
  next_prompts: string[];
  tools_used: string[];
}

export interface ChatRequestPayload {
  message: string;
  thread_id?: string | null;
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

export async function fetchChatStatus(signal?: AbortSignal): Promise<ChatStatusResponse> {
  if (!API_BASE_URL) {
    throw new Error("VITE_API_BASE_URL is not configured.");
  }

  const timeoutSignal = AbortSignal.timeout(5_000);
  const combinedSignal = signal ? AbortSignal.any([signal, timeoutSignal]) : timeoutSignal;

  const response = await fetch(`${API_BASE_URL}/chat/status`, {
    headers: { Accept: "application/json" },
    signal: combinedSignal,
  });

  if (!response.ok) {
    throw new Error(await readErrorMessage(response));
  }

  return (await response.json()) as ChatStatusResponse;
}

export async function sendChatMessage(
  payload: ChatRequestPayload,
  signal?: AbortSignal,
): Promise<ChatResponse> {
  if (!API_BASE_URL) {
    throw new Error("VITE_API_BASE_URL is not configured.");
  }

  const timeoutSignal = AbortSignal.timeout(60_000);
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
