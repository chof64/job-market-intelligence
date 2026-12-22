import { describe, expect, test } from "bun:test";

import { isUuidV4, parseThreadRoute, threadPath } from "./threadRoute";

// crypto.randomUUID() always generates a v4 id.
const THREAD_ID = crypto.randomUUID();

describe("isUuidV4", () => {
  test("accepts canonical lowercase and uppercase v4 ids", () => {
    expect(isUuidV4(THREAD_ID)).toBe(true);
    expect(isUuidV4(THREAD_ID.toUpperCase())).toBe(true);
    expect(isUuidV4(`  ${THREAD_ID}  `)).toBe(true);
  });

  test("rejects non-uuid and non-v4 ids", () => {
    expect(isUuidV4("thread-1")).toBe(false);
    expect(isUuidV4("")).toBe(false);
    // Version 1 UUID.
    expect(isUuidV4("6ec0bd7f-11c0-11e1-8c00-010203040506")).toBe(false);
    // Truncated v4.
    expect(isUuidV4(THREAD_ID.slice(0, 35))).toBe(false);
  });
});

describe("threadPath", () => {
  test("builds the /chat/<id> path", () => {
    expect(threadPath(THREAD_ID)).toBe(`/chat/${THREAD_ID}`);
  });
});

describe("parseThreadRoute", () => {
  test("parses root as a new chat", () => {
    expect(parseThreadRoute("/")).toEqual({ kind: "new" });
    expect(parseThreadRoute("")).toEqual({ kind: "new" });
    expect(parseThreadRoute("/unknown")).toEqual({ kind: "new" });
  });

  test("parses /chat/<uuid> and lowercases the id", () => {
    expect(parseThreadRoute(`/chat/${THREAD_ID.toUpperCase()}`)).toEqual({
      kind: "thread",
      threadId: THREAD_ID,
    });
    expect(parseThreadRoute(`/chat/${THREAD_ID}/`)).toEqual({
      kind: "thread",
      threadId: THREAD_ID,
    });
  });

  test("marks non-uuid segments as invalid", () => {
    expect(parseThreadRoute("/chat/not-a-uuid")).toEqual({
      kind: "invalid",
      raw: "not-a-uuid",
    });
    expect(parseThreadRoute("/chat/a/b")).toEqual({ kind: "new" });
  });

  test("treats malformed escapes as invalid instead of throwing", () => {
    expect(parseThreadRoute("/chat/%")).toEqual({ kind: "invalid", raw: "%" });
    expect(parseThreadRoute("/chat/%E0%A4%A")).toEqual({
      kind: "invalid",
      raw: "%E0%A4%A",
    });
  });
});
