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

/** Rewrite a single-argument `root = Stack([...])` to `root = Card([...])` for openuiChatLibrary. */
export function normalizeOpenUICode(code: string): string {
  return code.replace(ROOT_STACK_SINGLE_ARG_RE, "$1Card$2");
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
