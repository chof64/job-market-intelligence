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

        match = _OPEN_FENCE_RE.match(line)
        if match:
            fence = match.group(1)
            info = match.group(2).strip()
            candidate_char = fence[0]
            # Per CommonMark, backtick code spans on a single line are not fenced blocks.
            if not (candidate_char == "`" and "`" in info):
                tag = info.split(None, 1)[0].casefold() if info else ""
                if tag in ("openui", "openui-lang"):
                    flush_markdown()
                    fence_kind = "openui"
                    fence_char = candidate_char
                    fence_len = len(fence)
                    fence_lines = []
                    saw_openui_fence = True
                    continue
                if tag in ("next_prompts", "next-prompts"):
                    flush_markdown()
                    fence_kind = "next_prompts"
                    fence_char = candidate_char
                    fence_len = len(fence)
                    fence_lines = []
                    continue

                markdown_lines.append(line)
                fence_kind = "markdown_code"
                fence_char = candidate_char
                fence_len = len(fence)
                continue

        markdown_lines.append(line)

    if fence_kind == "openui":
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

    if (
        not saw_openui_fence
        and len(merged_blocks) == 1
        and isinstance(merged_blocks[0], MarkdownBlock)
        and _BARE_OPENUI_RE.match(merged_blocks[0].content)
    ):
        merged_blocks = [OpenUIBlock(content=merged_blocks[0].content)]

    if not merged_blocks:
        return ParsedAssistantResponse(
            blocks=[MarkdownBlock(content=FALLBACK_REPLY)],
            message=FALLBACK_REPLY,
            next_prompts=extracted_prompts,
        )

    markdown_parts = [block.content for block in merged_blocks if isinstance(block, MarkdownBlock)]
    message = "\n\n".join(markdown_parts) if markdown_parts else merged_blocks[0].content

    return ParsedAssistantResponse(
        blocks=merged_blocks,
        message=message,
        next_prompts=extracted_prompts,
    )
