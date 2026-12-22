import type { ChatThreadSummary } from "@/api/chat";
import { isUuidV4 } from "@/lib/threadRoute";

export interface ChatSession {
  thread_id: string;
  title: string;
  last_visited_at: string;
}

const STORAGE_KEY = "jmi:sessions:v1";
export const MAX_SESSIONS = 50;
const TITLE_MAX_LENGTH = 80;

function getStorage(): Storage | null {
  try {
    return globalThis.localStorage ?? null;
  } catch {
    return null;
  }
}

function isValidSession(value: unknown): value is ChatSession {
  if (typeof value !== "object" || value === null) {
    return false;
  }
  const record = value as Record<string, unknown>;
  return (
    typeof record.thread_id === "string" &&
    isUuidV4(record.thread_id) &&
    typeof record.title === "string" &&
    record.title.trim().length > 0 &&
    typeof record.last_visited_at === "string" &&
    !Number.isNaN(Date.parse(record.last_visited_at))
  );
}

export function deriveSessionTitle(firstMessage: string): string {
  const firstLine = firstMessage.trim().split("\n")[0]?.trim() || "New chat";
  if (firstLine.length <= TITLE_MAX_LENGTH) {
    return firstLine;
  }
  return `${firstLine.slice(0, TITLE_MAX_LENGTH - 1).trimEnd()}…`;
}

export function loadSessions(): ChatSession[] {
  const storage = getStorage();
  if (!storage) {
    return [];
  }
  let raw: string | null = null;
  try {
    raw = storage.getItem(STORAGE_KEY);
  } catch {
    return [];
  }
  if (!raw) {
    return [];
  }
  try {
    const parsed: unknown = JSON.parse(raw);
    if (!Array.isArray(parsed)) {
      return [];
    }
    const seen = new Set<string>();
    const sessions = parsed.filter((item): item is ChatSession => {
      if (!isValidSession(item)) {
        return false;
      }
      const id = item.thread_id.toLowerCase();
      if (seen.has(id)) {
        return false;
      }
      seen.add(id);
      return true;
    });
    sessions.sort((a, b) => Date.parse(b.last_visited_at) - Date.parse(a.last_visited_at));
    return sessions.slice(0, MAX_SESSIONS);
  } catch {
    return [];
  }
}

function persistSessions(sessions: ChatSession[]): ChatSession[] {
  const trimmed = sessions.slice(0, MAX_SESSIONS);
  const storage = getStorage();
  if (storage) {
    try {
      storage.setItem(STORAGE_KEY, JSON.stringify(trimmed));
    } catch {
      // Quota or access errors keep the in-memory list only.
    }
  }
  return trimmed;
}

export function saveSession(threadId: string, title: string): ChatSession[] {
  const id = threadId.toLowerCase();
  if (!isUuidV4(id)) {
    return loadSessions();
  }
  const now = new Date().toISOString();
  const next = loadSessions().filter((session) => session.thread_id.toLowerCase() !== id);
  next.unshift({ thread_id: id, title: title.trim() || "New chat", last_visited_at: now });
  return persistSessions(next);
}

export function touchSession(threadId: string): ChatSession[] {
  const id = threadId.toLowerCase();
  const sessions = loadSessions();
  const existing = sessions.find((session) => session.thread_id.toLowerCase() === id);
  if (!existing) {
    return sessions;
  }
  return saveSession(id, existing.title);
}

export function removeSession(threadId: string): ChatSession[] {
  const id = threadId.toLowerCase();
  const next = loadSessions().filter((session) => session.thread_id.toLowerCase() !== id);
  return persistSessions(next);
}

export function applyResolvedSessions(
  requestedIds: string[],
  summaries: ChatThreadSummary[],
): ChatSession[] {
  const byId = new Map(summaries.map((summary) => [summary.thread_id.toLowerCase(), summary]));
  const requested = new Set(requestedIds.map((id) => id.toLowerCase()));
  const next: ChatSession[] = [];
  for (const session of loadSessions()) {
    const id = session.thread_id.toLowerCase();
    const summary = byId.get(id);
    if (summary) {
      next.push({ ...session, title: summary.title });
    } else if (!requested.has(id)) {
      // Added locally after the resolve request was sent; keep it.
      next.push(session);
    }
    // Requested but missing server-side (expired/deleted): prune it.
  }
  next.sort((a, b) => Date.parse(b.last_visited_at) - Date.parse(a.last_visited_at));
  return persistSessions(next);
}
