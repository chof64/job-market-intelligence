const UUID_V4_RE =
  /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i;

export function isUuidV4(value: string): boolean {
  return UUID_V4_RE.test(value.trim());
}

export function threadPath(threadId: string): string {
  return `/chat/${threadId}`;
}

export type ThreadRoute =
  | { kind: "new" }
  | { kind: "thread"; threadId: string }
  | { kind: "invalid"; raw: string };

export function parseThreadRoute(pathname: string): ThreadRoute {
  if (pathname === "/" || pathname === "") {
    return { kind: "new" };
  }
  const match = /^\/chat\/([^/]+)\/?$/.exec(pathname);
  if (!match) {
    return { kind: "new" };
  }
  let raw: string;
  try {
    raw = decodeURIComponent(match[1]);
  } catch {
    // Malformed escapes ("/chat/%") are invalid links, not crashes.
    return { kind: "invalid", raw: match[1] };
  }
  if (!isUuidV4(raw)) {
    return { kind: "invalid", raw };
  }
  return { kind: "thread", threadId: raw.toLowerCase() };
}
