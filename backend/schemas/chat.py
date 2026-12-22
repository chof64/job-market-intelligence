"""Pydantic schemas for the jobs-scoped general chat workflow and API."""

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, Field, field_validator


def normalize_thread_id_value(value: str | UUID | None) -> str | None:
    """Trim a thread id, convert blanks to None, and enforce canonical UUIDv4 form."""
    if value is None:
        return None
    if isinstance(value, UUID):
        parsed = value
    else:
        stripped = value.strip()
        if not stripped:
            return None
        try:
            # Parse without version coercion, then check version below.
            parsed = UUID(stripped)
        except (ValueError, AttributeError, TypeError) as exc:
            raise ValueError("thread_id must be a UUID v4.") from exc
    if parsed.version != 4:
        raise ValueError("thread_id must be a UUID v4.")
    return str(parsed)


class ChatRequest(BaseModel):
    """Incoming chat message payload."""

    message: str = Field(max_length=8000)
    thread_id: str | None = Field(default=None, max_length=128)

    @field_validator("message")
    @classmethod
    def validate_message_not_blank(cls, value: str) -> str:
        """Strip whitespace and reject blank messages."""
        stripped = value.strip()
        if not stripped:
            raise ValueError("Message must not be empty.")
        return stripped

    @field_validator("thread_id")
    @classmethod
    def normalize_thread_id(cls, value: str | None) -> str | None:
        """Trim thread_id, convert blank strings to None, and enforce UUIDv4."""
        return normalize_thread_id_value(value)


class MarkdownBlock(BaseModel):
    """Formatted Markdown narrative segment."""

    type: Literal["markdown"] = "markdown"
    content: str


class OpenUIBlock(BaseModel):
    """OpenUI Lang visual component block rendered with @openuidev/react-lang."""

    type: Literal["openui"] = "openui"
    content: str


ResponseBlock = Annotated[MarkdownBlock | OpenUIBlock, Field(discriminator="type")]


class ChatResponse(BaseModel):
    """Completed chat turn response returned by POST /chat."""

    thread_id: str
    workflow: Literal["general"] = "general"
    status: Literal["completed"] = "completed"
    message: str
    blocks: list[ResponseBlock] = Field(default_factory=list)
    next_prompts: list[str] = Field(default_factory=list)
    tools_used: list[str] = Field(default_factory=list)


class ChatHistoryMessage(BaseModel):
    """One persisted turn within a thread, ordered by seq."""

    seq: int
    role: Literal["user", "assistant"]
    content: str
    blocks: list[ResponseBlock] = Field(default_factory=list)
    next_prompts: list[str] = Field(default_factory=list)
    tools_used: list[str] = Field(default_factory=list)
    created_at: datetime | None = None


class ChatThreadHistory(BaseModel):
    """Full persisted history for one thread, returned by GET /chat/{thread_id}."""

    thread_id: str
    title: str
    created_at: datetime | None = None
    last_active_at: datetime | None = None
    message_count: int = 0
    messages: list[ChatHistoryMessage] = Field(default_factory=list)


class ChatThreadSummary(BaseModel):
    """Lightweight thread metadata for sidebar hydration."""

    thread_id: str
    title: str
    last_active_at: datetime | None = None
    message_count: int = 0


class ResolveThreadsRequest(BaseModel):
    """Batch lookup of known thread ids for sidebar hydration (unlisted: no global list)."""

    thread_ids: list[str] = Field(max_length=50)

    @field_validator("thread_ids")
    @classmethod
    def normalize_thread_ids(cls, value: list[str]) -> list[str]:
        """Keep valid UUIDv4 ids, drop blanks/invalid/duplicates, preserving order."""
        seen: set[str] = set()
        normalized: list[str] = []
        for item in value:
            try:
                canonical = normalize_thread_id_value(item)
            except ValueError:
                continue
            if canonical is None or canonical in seen:
                continue
            seen.add(canonical)
            normalized.append(canonical)
        return normalized


class ResolveThreadsResponse(BaseModel):
    """Summaries for the requested threads that still exist (expired/missing omitted)."""

    threads: list[ChatThreadSummary] = Field(default_factory=list)
