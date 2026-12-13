"""Deterministic parser splitting assistant output into Markdown, OpenUI, and next prompts."""

import json
import re
from dataclasses import dataclass

from schemas.chat import MarkdownBlock, OpenUIBlock, ResponseBlock

FALLBACK_REPLY = "I could not generate a response for that request. Please try again."

_OPEN_FENCE_RE = re.compile(r"^[ \t]{0,3}(`{3,}|~{3,})[ \t]*(.*)$")
_ROOT_STATEMENT_RE = re.compile(r"(?m)^\s*root\s*=")
_BARE_OPENUI_RE = re.compile(r"^\s*root\s*=\s*(?:Stack|Card)\s*\(")
_OPENUI_CODE_LINE_RE = re.compile(r"^\s*[A-Za-z_][A-Za-z0-9_]*\s*=")
_LIST_PREFIX_RE = re.compile(r"^(?:[-*•]+|\d+[.)])\s+")
_TEXT_CALL_RE = re.compile(
    r"(?<![.\w@])(CardHeader|InlineHeader|TextContent|MarkDownRenderer|Callout|StepsItem|ListItem)\s*\("
)
_ESCAPE_MAP = {"n": "\n", "t": "\t", "r": "\r", '"': '"', "'": "'", "\\": "\\"}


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


def _decode_string_literal(raw_literal: str) -> str:
    """Decode a double-quoted OpenUI string literal."""
    stripped = raw_literal.strip()
    if len(stripped) < 2 or not (stripped.startswith('"') and stripped.endswith('"')):
        return ""
    try:
        decoded = json.loads(stripped, strict=False)
        return decoded.strip() if isinstance(decoded, str) else ""
    except json.JSONDecodeError:
        return re.sub(
            r"\\(.)", lambda m: _ESCAPE_MAP.get(m.group(1), m.group(1)), stripped[1:-1]
        ).strip()


def _scan_string_end(text: str, start: int) -> int:
    """Return the index immediately after a double-quoted string on a single line."""
    idx = start + 1
    length = len(text)
    while idx < length:
        if text[idx] == "\\":
            idx += 2
            continue
        if text[idx] == '"':
            return idx + 1
        idx += 1
    return length


def _parse_call_args(line: str, open_paren: int) -> tuple[list[str], int] | None:
    """Extract top-level string positional args inside `(...)` on a single line."""
    args: list[str] = []
    start = open_paren + 1
    depth = 1
    idx = start
    length = len(line)

    while idx < length and depth > 0:
        ch = line[idx]
        if ch == '"':
            idx = _scan_string_end(line, idx)
            continue
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
            if depth == 0:
                args.append(_decode_string_literal(line[start:idx]))
                return args, idx + 1
        elif ch == "," and depth == 1:
            args.append(_decode_string_literal(line[start:idx]))
            start = idx + 1
        idx += 1

    return None


def _format_component_text(name: str, args: list[str]) -> str:
    """Format a recognized OpenUI text/header component call as readable Markdown."""
    arg0 = args[0] if len(args) > 0 else ""
    arg1 = args[1] if len(args) > 1 else ""
    arg2 = args[2] if len(args) > 2 else ""

    if name in ("CardHeader", "InlineHeader"):
        return f"**{arg0}** — {arg1}" if arg0 and arg1 else (f"**{arg0}**" if arg0 else arg1)
    if name in ("TextContent", "MarkDownRenderer"):
        return arg0
    if name == "Callout":
        return f"**{arg1}**: {arg2}" if arg1 and arg2 else (f"**{arg1}**" if arg1 else arg2)
    if name in ("StepsItem", "ListItem"):
        return f"- **{arg0}** — {arg1}" if arg0 and arg1 else (f"- **{arg0}**" if arg0 else "")
    return ""


def _extract_openui_fallback_text(code: str) -> str:
    """Extract ordered readable Markdown text from OpenUI text/header components."""
    parts: list[str] = []
    for line in code.splitlines():
        idx = 0
        length = len(line)
        while idx < length:
            if line[idx] == '"':
                idx = _scan_string_end(line, idx)
                continue
            match = _TEXT_CALL_RE.match(line, idx)
            if match:
                parsed = _parse_call_args(line, match.end() - 1)
                if parsed is None:
                    break
                args, next_idx = parsed
                formatted = _format_component_text(match.group(1), args)
                if formatted:
                    parts.append(formatted)
                idx = next_idx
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


def _ends_bare_openui(line: str, captured: list[str]) -> bool:
    """Return True when a bare OpenUI program ends before trailing prose."""
    if not line.strip():
        return False
    if not captured or captured[-1].strip():
        # Require a blank separator so multi-line statements without blanks
        # are never split mid-program.
        return False
    return _OPENUI_CODE_LINE_RE.match(line) is None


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
                continue
            if open_fence or _ends_bare_openui(line, fence_lines):
                # Trailing prose or a fenced block ends bare capture; fall through
                # so this line is reprocessed by the normal fence/markdown logic.
                finish_openui_fence()
                fence_kind = None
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
