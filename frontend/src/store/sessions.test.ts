import { afterEach, beforeEach, describe, expect, test } from "bun:test";

import {
  applyResolvedSessions,
  deriveSessionTitle,
  loadSessions,
  MAX_SESSIONS,
  removeSession,
  saveSession,
  touchSession,
} from "./sessions";

// crypto.randomUUID() always generates v4 ids.
const THREAD_A = crypto.randomUUID();
const THREAD_B = crypto.randomUUID();

function installMemoryStorage() {
  const store = new Map<string, string>();
  const storage = {
    getItem: (key: string) => (store.has(key) ? store.get(key)! : null),
    setItem: (key: string, value: string) => {
      store.set(key, value);
    },
    removeItem: (key: string) => {
      store.delete(key);
    },
    clear: () => store.clear(),
    get length() {
      return store.size;
    },
    key: (index: number) => [...store.keys()][index] ?? null,
  };
  Object.defineProperty(globalThis, "localStorage", {
    value: storage,
    writable: true,
    configurable: true,
  });
  return store;
}

let store: Map<string, string>;
beforeEach(() => {
  store = installMemoryStorage();
});
afterEach(() => {
  store.clear();
});

describe("deriveSessionTitle", () => {
  test("uses the first line and truncates long messages", () => {
    expect(deriveSessionTitle("  Hello world  ")).toBe("Hello world");
    expect(deriveSessionTitle("First\nSecond")).toBe("First");
    expect(deriveSessionTitle("   ")).toBe("New chat");
    const long = deriveSessionTitle("x".repeat(200));
    expect(long.length).toBe(80);
    expect(long.endsWith("…")).toBe(true);
  });
});

describe("saveSession / loadSessions", () => {
  test("upserts and sorts newest first", () => {
    saveSession(THREAD_A, "First");
    saveSession(THREAD_B, "Second");

    const sessions = loadSessions();
    expect(sessions.map((session) => session.thread_id)).toEqual([THREAD_B, THREAD_A]);
    expect(sessions[0].title).toBe("Second");
  });

  test("re-saving bumps the entry to the top with a new title", () => {
    saveSession(THREAD_A, "First");
    saveSession(THREAD_B, "Second");
    saveSession(THREAD_A, "First (updated)");

    const sessions = loadSessions();
    expect(sessions.map((session) => session.thread_id)).toEqual([THREAD_A, THREAD_B]);
    expect(sessions[0].title).toBe("First (updated)");
  });

  test("ignores invalid ids and caps the list", () => {
    saveSession("not-a-uuid", "Bad");
    expect(loadSessions()).toEqual([]);

    for (let i = 0; i < MAX_SESSIONS + 10; i++) {
      const id = `123e4567-e89b-42d3-a456-${String(i).padStart(12, "0")}`;
      saveSession(id, `Chat ${i}`);
    }
    expect(loadSessions()).toHaveLength(MAX_SESSIONS);
  });

  test("drops corrupt and invalid entries on load", () => {
    store.set(
      "jmi:sessions:v1",
      JSON.stringify([
        { thread_id: THREAD_A, title: "Good", last_visited_at: new Date().toISOString() },
        { thread_id: "bad", title: "Bad", last_visited_at: new Date().toISOString() },
        { thread_id: THREAD_A, title: "Dup", last_visited_at: new Date().toISOString() },
        "junk",
      ]),
    );

    const sessions = loadSessions();
    expect(sessions.map((session) => session.title)).toEqual(["Good"]);
  });

  test("returns empty on corrupt JSON", () => {
    store.set("jmi:sessions:v1", "{not json");
    expect(loadSessions()).toEqual([]);
  });
});

describe("touchSession / removeSession", () => {
  test("touch bumps recency without changing the title", () => {
    saveSession(THREAD_A, "First");
    saveSession(THREAD_B, "Second");
    touchSession(THREAD_A);

    const sessions = loadSessions();
    expect(sessions.map((session) => session.thread_id)).toEqual([THREAD_A, THREAD_B]);
    expect(sessions[0].title).toBe("First");
  });

  test("touch and remove ignore unknown ids", () => {
    saveSession(THREAD_A, "First");
    expect(touchSession(THREAD_B).map((s) => s.thread_id)).toEqual([THREAD_A]);
    expect(removeSession(THREAD_B).map((s) => s.thread_id)).toEqual([THREAD_A]);
  });

  test("remove drops the entry", () => {
    saveSession(THREAD_A, "First");
    saveSession(THREAD_B, "Second");
    expect(removeSession(THREAD_A).map((s) => s.thread_id)).toEqual([THREAD_B]);
    expect(loadSessions().map((s) => s.thread_id)).toEqual([THREAD_B]);
  });
});

describe("applyResolvedSessions", () => {
  test("updates titles and prunes requested-but-missing ids", () => {
    saveSession(THREAD_A, "Local A");
    saveSession(THREAD_B, "Local B");

    const next = applyResolvedSessions(
      [THREAD_A, THREAD_B],
      [
        {
          thread_id: THREAD_A,
          title: "Server A",
          last_active_at: new Date().toISOString(),
          message_count: 4,
        },
      ],
    );

    expect(next.map((session) => session.thread_id)).toEqual([THREAD_A]);
    expect(next[0].title).toBe("Server A");
    expect(loadSessions().map((session) => session.thread_id)).toEqual([THREAD_A]);
  });

  test("keeps entries added after the request was sent", () => {
    saveSession(THREAD_A, "Local A");

    const next = applyResolvedSessions([THREAD_A], []);
    expect(next.map((session) => session.thread_id)).toEqual([]);

    saveSession(THREAD_B, "Local B");
    const kept = applyResolvedSessions([THREAD_A], []);
    expect(kept.map((session) => session.thread_id)).toEqual([THREAD_B]);
  });
});
