import { createParser, type ActionEvent } from "@openuidev/react-lang";
import { createTheme, openuiChatLibrary } from "@openuidev/react-ui";

const sharedTypography = {
  fontBody: "'Geist Variable', sans-serif",
  fontHeading: "'Geist Variable', sans-serif",
  fontLabel: "'Geist Variable', sans-serif",
  fontNumbers: "'Geist Variable', sans-serif",
  textBodyDefault: "400 15px/1.6 'Geist Variable', sans-serif",
  textBodyDefaultHeavy: "600 15px/1.6 'Geist Variable', sans-serif",
};

export const openuiLightTheme = createTheme({
  ...sharedTypography,
  background: "oklch(1 0 0)",
  textNeutralPrimary: "oklch(0.145 0 0)",
  textNeutralSecondary: "oklch(0.556 0 0)",
});

export const openuiDarkTheme = createTheme({
  ...sharedTypography,
  background: "oklch(0.145 0 0)",
  textNeutralPrimary: "oklch(0.985 0 0)",
  textNeutralSecondary: "oklch(0.708 0 0)",
});

const openuiParser = createParser(openuiChatLibrary.toJSONSchema(), openuiChatLibrary.root);

const ROOT_STACK_SINGLE_ARG_RE = /^(\s*root\s*=\s*)Stack(\s*\(\s*\[[^\]]*\]\s*\))/m;
const SELECTED_ITEM_SUFFIX_RE = /(?:^|\n)Selected item:\s*(\{[\s\S]*\})\s*$/;
const NEXT_PROMPTS_FENCE_RE = /^[ \t]{0,3}(`{3,}|~{3,})[ \t]*next[-_]prompts(?:\s|$)/im;
const OPENUI_FENCE_RE = /^[ \t]{0,3}(`{3,}|~{3,})[ \t]*openui(?:-lang)?(?:\s|$)/im;
const CLOSING_FENCE_RE = /^[ \t]{0,3}(`{3,}|~{3,})[ \t]*$/;
const BARE_OPENUI_ROOT_RE = /^\s*root\s*=\s*(?:Card|Stack)\s*\(/m;
const STREAM_HOLD_COMPONENT_RE =
  /\b(Tabs|SectionBlock|Accordion|SnippetCardBlock|OverviewCardBlock|ContextCardBlock|Table|EntityList|Form|BarChart|HorizontalBarChart|LineChart|AreaChart|PieChart|SingleStackedBarChart)\s*\(/;
const DOUBLE_QUOTED_STRING_RE = /"(?:[^"\\\n]|\\.)*"/g;
const TRAILING_OPEN_QUOTE_RE = /"[^"\n]*$/;
// Strict prefixes of `root = Card` / `root = Stack`: the stream is becoming
// OpenUI but the Renderer has nothing to parse yet.
const OPENUI_PENDING_PREFIX_RE = /^r(o(o(t(\s*(=(\s*[A-Za-z]*)?)?)?)?)?)?$/;

/** Rewrite a single-argument `root = Stack([...])` to `root = Card([...])` for openuiChatLibrary. */
export function normalizeOpenUICode(code: string): string {
  return code.replace(ROOT_STACK_SINGLE_ARG_RE, "$1Card$2");
}

/**
 * Cut a raw assistant stream at the start of its trailing next-prompts fence.
 * The fence would break progressive OpenUI parsing, so the streaming view
 * never sees it; the completed turn renders prompts as chips instead.
 */
export function stripNextPromptsFence(raw: string): string {
  const match = NEXT_PROMPTS_FENCE_RE.exec(raw);
  if (match?.index === undefined) {
    return raw;
  }
  return raw.slice(0, match.index).trimEnd();
}

/**
 * Extract renderable OpenUI code from a partially streamed assistant reply.
 * Returns the program body for bare `root = ...` output or fenced OpenUI
 * (up to its closing fence when the stream already passed it), or null when
 * the stream holds prose that should render as Markdown instead.
 */
export function extractStreamableOpenUI(raw: string): string | null {
  const text = stripNextPromptsFence(raw);
  const fence = OPENUI_FENCE_RE.exec(text);
  if (fence?.index !== undefined) {
    // The opening match may already include its line break via \s.
    const afterFence = fence.index + fence[0].length;
    let bodyText: string;
    if (fence[0].endsWith("\n")) {
      bodyText = text.slice(afterFence);
    } else {
      const newlineAt = text.indexOf("\n", afterFence);
      bodyText = newlineAt === -1 ? "" : text.slice(newlineAt + 1);
    }
    const lines = bodyText ? bodyText.split("\n") : [];
    // Keep lines up to the first closing fence; later prose belongs to other
    // blocks that the completed turn renders separately.
    const firstClosing = lines.findIndex((line) => CLOSING_FENCE_RE.test(line));
    const body = (firstClosing === -1 ? lines : lines.slice(0, firstClosing))
      .join("\n")
      .trimEnd();
    return body;
  }
  if (BARE_OPENUI_ROOT_RE.test(text)) {
    return text.trimEnd();
  }
  if (OPENUI_PENDING_PREFIX_RE.test(text.trimStart())) {
    return "";
  }
  return null;
}

/** True when the streaming view renders nothing yet for this raw text. */
export function isStreamViewEmpty(raw: string): boolean {
  const openuiCode = extractStreamableOpenUI(raw);
  if (openuiCode !== null) {
    return openuiCode.trim() === "";
  }
  return stripNextPromptsFence(raw).trim() === "";
}

/**
 * True when partially streamed OpenUI code contains structural components
 * (tabs, grids, tables, charts, forms) that reshape on every partial parse.
 * The streaming view holds these as a skeleton until the turn completes;
 * simple prose programs still render progressively.
 */
export function shouldHoldStreamingRender(code: string): boolean {
  // Strip complete string literals so prose mentioning e.g. "Tabs(" never holds.
  // Also strip a trailing unclosed quote: mid-stream the closing quote has not
  // arrived yet, so without this the partial prose would hold by mistake.
  const withoutStrings = code
    .replace(DOUBLE_QUOTED_STRING_RE, '""')
    .replace(TRAILING_OPEN_QUOTE_RE, '""');
  return STREAM_HOLD_COMPONENT_RE.test(withoutStrings);
}

/** Validate that OpenUI code parses into a usable tree without unrecoverable syntax errors. */
export function canRenderOpenUI(code: string): boolean {
  try {
    const parsed = openuiParser.parse(normalizeOpenUICode(code));
    if (parsed.root == null) {
      return false;
    }

    const children = parsed.root.props?.children;
    if (!Array.isArray(children) || children.length === 0) {
      return false;
    }

    if (parsed.meta.incomplete && parsed.meta.errors.length > 0) {
      return false;
    }

    if (parsed.meta.unresolved.length > 0) {
      const excessArgStatements = new Set(
        parsed.meta.errors
          .filter((err) => err.code === "excess-args" && err.statementId)
          .map((err) => err.statementId),
      );
      const allRootChildrenCorrupted = children.every((child) => {
        if (!isPlainRecord(child)) {
          return false;
        }
        const statementId = typeof child.statementId === "string" ? child.statementId : "root";
        return excessArgStatements.has(statementId);
      });
      if (allRootChildrenCorrupted) {
        return false;
      }
    }

    return true;
  } catch {
    return false;
  }
}

function isPlainRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value) && !(value instanceof Date);
}

function firstNonEmptyString(...values: unknown[]): string | null {
  for (const value of values) {
    if (typeof value === "string") {
      const trimmed = value.trim();
      if (trimmed) {
        return trimmed;
      }
    }
  }
  return null;
}

function formatScalarValue(value: unknown): string | null {
  if (typeof value === "string") {
    const trimmed = value.trim();
    return trimmed || null;
  }
  if (typeof value === "number") {
    return Number.isFinite(value) ? String(value) : null;
  }
  if (typeof value === "boolean") {
    return String(value);
  }
  if (value instanceof Date) {
    if (Number.isNaN(value.getTime())) {
      return null;
    }
    const year = value.getFullYear();
    const month = String(value.getMonth() + 1).padStart(2, "0");
    const day = String(value.getDate()).padStart(2, "0");
    return `${year}-${month}-${day}`;
  }
  return null;
}

function formatFieldValue(rawValue: unknown): string | null {
  const scalar = formatScalarValue(rawValue);
  if (scalar !== null) {
    return scalar;
  }

  if (Array.isArray(rawValue)) {
    const items = rawValue
      .map((item) => formatScalarValue(item))
      .filter((item): item is string => item !== null);
    return items.length > 0 ? items.join(", ") : null;
  }

  if (isPlainRecord(rawValue)) {
    if ("from" in rawValue || "to" in rawValue) {
      const from = formatScalarValue(rawValue.from);
      const to = formatScalarValue(rawValue.to);
      if (from && to) {
        return `${from} to ${to}`;
      }
      return from ?? to ?? null;
    }

    const entries = Object.entries(rawValue);
    if (entries.length > 0 && entries.every(([, val]) => typeof val === "boolean")) {
      const checked = entries.filter(([, val]) => val === true).map(([key]) => key);
      return checked.length > 0 ? checked.join(", ") : null;
    }

    const serialized = JSON.stringify(rawValue);
    return serialized && serialized !== "{}" ? serialized : null;
  }

  return null;
}

function formatSelectedItemObject(item: Record<string, unknown>): string | null {
  const label = firstNonEmptyString(
    item.itemTitle,
    item.itemHeaderTitle,
    item.itemBody,
    item.itemTag,
    item.itemId,
  );
  const detail = firstNonEmptyString(
    item.itemValue,
    item.itemMetricValue,
    item.itemFooterPrice,
    item.itemSubtitle,
    item.itemHeaderSubtitle,
  );

  if (label && detail) {
    return `${label} (${detail})`;
  }
  if (label || detail) {
    return label ?? detail;
  }

  const pairs = Object.entries(item)
    .map(([key, val]) => {
      const formatted = formatScalarValue(val);
      return formatted ? `${key}: ${formatted}` : null;
    })
    .filter((entry): entry is string => entry !== null);
  return pairs.length > 0 ? pairs.join(", ") : null;
}

function formatActionContext(rawContext: unknown, baseMessage: string): string | null {
  if (rawContext == null) {
    return null;
  }

  if (typeof rawContext === "string") {
    const trimmed = rawContext.trim();
    if (!trimmed) {
      return null;
    }

    const match = SELECTED_ITEM_SUFFIX_RE.exec(trimmed);
    if (match) {
      const prefix = trimmed.slice(0, match.index).trim();
      const jsonText = match[1];
      const parts: string[] = [];
      if (prefix && !baseMessage.includes(prefix)) {
        parts.push(prefix);
      }
      try {
        const parsed: unknown = JSON.parse(jsonText);
        if (isPlainRecord(parsed)) {
          const summary = formatSelectedItemObject(parsed);
          if (summary) {
            parts.push(summary);
          }
        }
      } catch {
        parts.push(jsonText);
      }
      return parts.length > 0 ? parts.join(" — ") : null;
    }

    return baseMessage.includes(trimmed) ? null : trimmed;
  }

  if (isPlainRecord(rawContext)) {
    return formatSelectedItemObject(rawContext);
  }

  return formatFieldValue(rawContext);
}

/** Convert an OpenUI continue_conversation ActionEvent (plus form/card state) into a chat prompt. */
export function formatOpenUIActionPrompt(event: ActionEvent): string | null {
  if (event.type !== "continue_conversation") {
    return null;
  }

  const base = event.humanFriendlyMessage?.trim() ?? "";
  const contextSummary = formatActionContext(event.params?.context, base);
  const headline =
    base && contextSummary ? `${base}: ${contextSummary}` : base || contextSummary || "";

  const formLines: string[] = [];
  if (event.formName && event.formState) {
    const formEntry = event.formState[event.formName];
    if (isPlainRecord(formEntry)) {
      for (const [key, entry] of Object.entries(formEntry)) {
        const rawValue = isPlainRecord(entry) && "value" in entry ? entry.value : entry;
        const formatted = formatFieldValue(rawValue);
        if (formatted !== null) {
          const label = key.replace(/[-_]+/g, " ").trim() || key;
          formLines.push(`- ${label}: ${formatted}`);
        }
      }
    }
  }

  if (headline && formLines.length > 0) {
    return `${headline}\n\n${formLines.join("\n")}`;
  }
  if (headline) {
    return headline;
  }
  if (formLines.length > 0) {
    return formLines.join("\n");
  }
  return null;
}

export { openuiChatLibrary };
