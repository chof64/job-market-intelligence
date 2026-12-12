"""Pydantic schemas for the v0.1 general chat workflow and API."""

from typing import Literal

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


class UIStatItem(BaseModel):
    """Single key-value metric item rendered inside a stat_grid UI block."""

    label: str
    value: str


class UIBlock(BaseModel):
    """Structured UI hint rendered alongside an assistant chat reply."""

    type: Literal["stat_grid"] = "stat_grid"
    title: str | None = None
    items: list[UIStatItem] = Field(default_factory=list)


class GeneralTurnMetadata(BaseModel):
    """Structured metadata extracted at the end of a general chat turn."""

    ui_blocks: list[UIBlock] = Field(default_factory=list)
    next_prompts: list[str] = Field(default_factory=list)


class ChatResponse(BaseModel):
    """Completed chat turn response returned by POST /chat."""

    thread_id: str
    workflow: Literal["general"] = "general"
    status: Literal["completed"] = "completed"
    message: str
    ui_blocks: list[UIBlock] = Field(default_factory=list)
    next_prompts: list[str] = Field(default_factory=list)
    tools_used: list[str] = Field(default_factory=list)


class ChatStatusResponse(BaseModel):
    """Non-secret readiness status for the general chat agent."""

    llm_configured: bool
    model: str
    base_url_host: str
    workflow: Literal["general"] = "general"
    tools: list[str] = Field(default_factory=list)
