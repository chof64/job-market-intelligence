"""Pydantic schemas for the jobs-scoped general chat workflow and API."""

from typing import Annotated, Literal

from pydantic import BaseModel, Field, field_validator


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
        """Trim thread_id and convert blank strings to None."""
        if value is None:
            return None
        stripped = value.strip()
        return stripped or None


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
