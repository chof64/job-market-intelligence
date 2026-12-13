"""Deterministic parser splitting assistant output into Markdown, OpenUI, and next prompts."""

import json
import re
from dataclasses import dataclass

from schemas.chat import MarkdownBlock, OpenUIBlock, ResponseBlock

FALLBACK_REPLY = "I could not generate a response for that request. Please try again."

_OPEN_FENCE_RE = re.compile(r"^[ \t]{0,3}(`{3,}|~{3,})[ \t]*(.*)$")
_ROOT_STATEMENT_RE = re.compile(r"(?m)^\s*root\s*=")
_BARE_OPENUI_RE = re.compile(r"^\s*root\s*=\s*(?:Stack|Card)\s*\(")
_LIST_PREFIX_RE = re.compile(r"^(?:[-*•]+|\d+[.)])\s+")
_STRING_ASSIGN_RE = re.compile(r'^([A-Za-z_][A-Za-z0-9_]*)\s*=\s*("(?:\\.|[^"\\])*")\s*$')
_TEXT_COMPONENTS = frozenset(
    {
        "CardHeader",
        "InlineHeader",
        "TextContent",
        "MarkDownRenderer",
        "Callout",
        "StepsItem",
        "ListItem",
    }
)


@dataclass(frozen=True, slots=True)
class ParsedAssistantResponse:
    """Structured outcome of parsing raw LLM assistant output."""

    blocks: list[ResponseBlock]
    message: str
    next_prompts: list[str]


def _is_closing_fence(line: str, fence_char: str, min_len: int) -> bool:
    """Return True when line closes an active fenced block."""
    leading_spaces = len(line) - len(line.lstrip(" \t"))
    if leading_spaces > 3:
        return False
    stripped = line.strip(" \t")
    return len(stripped) >= min_len and set(stripped) == {fence_char}


def _match_open_fence(line: str) -> tuple[str, str, int] | None:
    """Parse a CommonMark opening fence into (lowercase_tag, fence_char, fence_len)."""
    match = _OPEN_FENCE_RE.match(line)
    if not match:
        return None
    fence = match.group(1)
    info = match.group(2).strip()
    fence_char = fence[0]
    # Per CommonMark, backtick code spans on a single line are not fenced blocks.
    if fence_char == "`" and "`" in info:
        return None
    tag = info.split(None, 1)[0].casefold() if info else ""
    return tag, fence_char, len(fence)


def _decode_string_literal(raw_literal: str) -> str | None:
    """Decode a double-quoted OpenUI string literal, returning None for non-strings."""
    stripped = raw_literal.strip()
    if len(stripped) < 2 or not (stripped.startswith('"') and stripped.endswith('"')):
        return None
    try:
        decoded = json.loads(stripped, strict=False)
    except json.JSONDecodeError:
        inner = stripped[1:-1]
        return (
            inner.replace('\\"', '"')
            .replace("\\n", "\n")
            .replace("\\t", "\t")
            .replace("\\'", "'")
            .replace("\\\\", "\\")
        )
    return decoded if isinstance(decoded, str) else None


def _scan_string_end(text: str, start: int) -> int:
    """Return the index immediately after a double-quoted string starting at `start`."""
    idx = start + 1
    length = len(text)
    while idx < length:
        ch = text[idx]
        if ch == "\\":
            idx += 2
            continue
        if ch == '"':
            return idx + 1
        idx += 1
    return length


def _split_call_args(arg_text: str) -> list[str]:
    """Split a top-level comma-separated OpenUI argument list respecting strings and nesting."""
    args: list[str] = []
    start = 0
    depth = 0
    idx = 0
    length = len(arg_text)

    while idx < length:
        ch = arg_text[idx]
        if ch == '"':
            idx = _scan_string_end(arg_text, idx)
            continue
        if ch in "([{":
            depth += 1
        elif ch in ")]}" and depth > 0:
            depth -= 1
        elif ch == "," and depth == 0:
            args.append(arg_text[start:idx].strip())
            start = idx + 1
        idx += 1

    tail = arg_text[start:].strip()
    if tail or args:
        args.append(tail)
    return args


def _resolve_string_arg(args: list[str], index: int, string_vars: dict[str, str]) -> str:
    """Resolve an argument at `index` from a string literal or top-level string variable."""
    if index >= len(args):
        return ""
    raw = args[index].strip()
    if not raw or raw == "null":
        return ""
    decoded = _decode_string_literal(raw)
    if decoded is not None:
        return decoded.strip()
    if raw in string_vars:
        return string_vars[raw].strip()
    return ""


def _format_component_text(name: str, args: list[str], string_vars: dict[str, str]) -> str:
    """Format a recognized OpenUI text/header component call as readable Markdown."""
    if name in ("CardHeader", "InlineHeader"):
        title = _resolve_string_arg(args, 0, string_vars)
        subtitle = _resolve_string_arg(args, 1, string_vars)
        if title and subtitle:
            return f"**{title}** — {subtitle}"
        return f"**{title}**" if title else subtitle

    if name in ("TextContent", "MarkDownRenderer"):
        return _resolve_string_arg(args, 0, string_vars)

    if name == "Callout":
        title = _resolve_string_arg(args, 1, string_vars)
        description = _resolve_string_arg(args, 2, string_vars)
        if title and description:
            return f"**{title}**: {description}"
        return f"**{title}**" if title else description

    if name in ("StepsItem", "ListItem"):
        title = _resolve_string_arg(args, 0, string_vars)
        details = _resolve_string_arg(args, 1, string_vars)
        if title and details:
            return f"- **{title}** — {details}"
        return f"- **{title}**" if title else ""

    return ""


def _extract_openui_fallback_text(code: str) -> str:
    """Extract ordered readable Markdown text from OpenUI text/header components."""
    string_vars: dict[str, str] = {}
    for line in code.splitlines():
        assign_match = _STRING_ASSIGN_RE.match(line.strip())
        if assign_match:
            decoded = _decode_string_literal(assign_match.group(2))
            if decoded is not None:
                string_vars[assign_match.group(1)] = decoded

    parts: list[str] = []
    idx = 0
    length = len(code)

    while idx < length:
        ch = code[idx]
        if ch == '"':
            idx = _scan_string_end(code, idx)
            continue

        if ch.isalpha() or ch == "_":
            prev_ch = code[idx - 1] if idx > 0 else ""
            name_start = idx
            while idx < length and (code[idx].isalnum() or code[idx] == "_"):
                idx += 1
            name = code[name_start:idx]

            if prev_ch not in (".", "@") and not prev_ch.isalnum() and prev_ch != "_":
                paren_idx = idx
                while paren_idx < length and code[paren_idx] in " \t":
                    paren_idx += 1
                if name in _TEXT_COMPONENTS and paren_idx < length and code[paren_idx] == "(":
                    cursor = paren_idx + 1
                    depth = 1
                    while cursor < length and depth > 0:
                        c = code[cursor]
                        if c == '"':
                            cursor = _scan_string_end(code, cursor)
                            continue
                        if c == "(":
                            depth += 1
                        elif c == ")":
                            depth -= 1
                        cursor += 1
                    if depth == 0:
                        args_slice = code[paren_idx + 1 : cursor - 1]
                        formatted = _format_component_text(
                            name, _split_call_args(args_slice), string_vars
                        )
                        if formatted:
                            parts.append(formatted)
                        idx = cursor
                        continue
            continue

        idx += 1

    return "\n\n".join(parts)


def _extract_next_prompts(body: str) -> list[str]:
    """Parse candidate next-prompt strings from a next_prompts fence body."""
    trimmed = body.strip()
    if not trimmed:
        return []

    try:
        loaded = json.loads(trimmed)
    except json.JSONDecodeError:
        loaded = None

    if isinstance(loaded, list):
        prompts: list[str] = []
        for item in loaded:
            if isinstance(item, str):
                cleaned = " ".join(item.split()).strip()
                if cleaned:
                    prompts.append(cleaned)
        return prompts

    prompts = []
    for raw_line in trimmed.splitlines():
        line = _LIST_PREFIX_RE.sub("", raw_line.strip()).strip()
        if len(line) >= 2 and line[0] == line[-1] and line[0] in ('"', "'"):
            line = line[1:-1].strip()
        cleaned = " ".join(line.split()).strip()
        if cleaned:
            prompts.append(cleaned)
    return prompts


def parse_assistant_response(raw_text: str) -> ParsedAssistantResponse:
    """Split raw model text into ordered Markdown/OpenUI blocks and next prompts."""
    normalized_text = raw_text.replace("\r\n", "\n").replace("\r", "\n")
    raw_blocks: list[ResponseBlock] = []
    markdown_lines: list[str] = []
    extracted_prompts: list[str] = []
    saw_openui_fence = False

    fence_kind: str | None = None
    fence_char = ""
    fence_len = 0
    fence_lines: list[str] = []

    def flush_markdown() -> None:
        if not markdown_lines:
            return
        content = "\n".join(markdown_lines).strip()
        markdown_lines.clear()
        if content:
            raw_blocks.append(MarkdownBlock(content=content))

    def finish_openui_fence() -> None:
        body = "\n".join(fence_lines).strip()
        fence_lines.clear()
        if not body:
            return
        if _ROOT_STATEMENT_RE.search(body):
            raw_blocks.append(OpenUIBlock(content=body))
        else:
            # Demote malformed OpenUI snippets without a root statement to plain text.
            markdown_lines.append(body)

    def finish_prompts_fence() -> None:
        body = "\n".join(fence_lines)
        fence_lines.clear()
        extracted_prompts.extend(_extract_next_prompts(body))

    for line in normalized_text.split("\n"):
        if fence_kind == "bare_openui":
            open_fence = _match_open_fence(line)
            if open_fence and open_fence[0] in ("next_prompts", "next-prompts"):
                finish_openui_fence()
                fence_kind = "next_prompts"
                fence_char = open_fence[1]
                fence_len = open_fence[2]
                fence_lines = []
            else:
                fence_lines.append(line)
            continue

        if fence_kind is not None:
            if _is_closing_fence(line, fence_char, fence_len):
                if fence_kind == "markdown_code":
                    markdown_lines.append(line)
                elif fence_kind == "openui":
                    finish_openui_fence()
                elif fence_kind == "next_prompts":
                    finish_prompts_fence()
                fence_kind = None
            else:
                if fence_kind == "markdown_code":
                    markdown_lines.append(line)
                else:
                    fence_lines.append(line)
            continue

        open_fence = _match_open_fence(line)
        if open_fence:
            tag, candidate_char, candidate_len = open_fence
            if tag in ("openui", "openui-lang"):
                flush_markdown()
                fence_kind = "openui"
                fence_char = candidate_char
                fence_len = candidate_len
                fence_lines = []
                saw_openui_fence = True
                continue
            if tag in ("next_prompts", "next-prompts"):
                flush_markdown()
                fence_kind = "next_prompts"
                fence_char = candidate_char
                fence_len = candidate_len
                fence_lines = []
                continue

            markdown_lines.append(line)
            fence_kind = "markdown_code"
            fence_char = candidate_char
            fence_len = candidate_len
            continue

        if not saw_openui_fence and _BARE_OPENUI_RE.match(line):
            flush_markdown()
            fence_kind = "bare_openui"
            fence_lines = [line]
            saw_openui_fence = True
            continue

        markdown_lines.append(line)

    if fence_kind in ("openui", "bare_openui"):
        finish_openui_fence()
    elif fence_kind == "next_prompts":
        finish_prompts_fence()
    flush_markdown()

    merged_blocks: list[ResponseBlock] = []
    for block in raw_blocks:
        stripped = block.content.strip()
        if not stripped:
            continue
        if (
            isinstance(block, MarkdownBlock)
            and merged_blocks
            and isinstance(merged_blocks[-1], MarkdownBlock)
        ):
            merged_blocks[-1] = MarkdownBlock(content=f"{merged_blocks[-1].content}\n\n{stripped}")
        elif isinstance(block, MarkdownBlock):
            merged_blocks.append(MarkdownBlock(content=stripped))
        else:
            merged_blocks.append(OpenUIBlock(content=stripped))

    if not merged_blocks:
        return ParsedAssistantResponse(
            blocks=[MarkdownBlock(content=FALLBACK_REPLY)],
            message=FALLBACK_REPLY,
            next_prompts=extracted_prompts,
        )

    markdown_parts = [block.content for block in merged_blocks if isinstance(block, MarkdownBlock)]
    if markdown_parts:
        message = "\n\n".join(markdown_parts)
    else:
        fallback_parts = [
            extracted
            for block in merged_blocks
            if isinstance(block, OpenUIBlock)
            and (extracted := _extract_openui_fallback_text(block.content))
        ]
        message = "\n\n".join(fallback_parts)

    return ParsedAssistantResponse(
        blocks=merged_blocks,
        message=message,
        next_prompts=extracted_prompts,
    )
