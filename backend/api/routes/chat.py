"""Chat endpoints wiring FastAPI to the general LangGraph workflow."""

import logging
from typing import Any

from fastapi import APIRouter, HTTPException, Request

from api.config import Settings
from providers.llm import LLMConfigurationError
from schemas.chat import ChatRequest, ChatResponse, ChatStatusResponse
from tools import GENERAL_TOOLS
from workflows.general import build_general_graph
from workflows.router import run_chat_turn

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/chat", tags=["chat"])


def _sanitize_error_detail(exc: Exception, api_key: str) -> str:
    """Format an upstream exception message without exposing credentials."""
    raw = " ".join(str(exc).split()).strip()
    secret = api_key.strip()
    if secret and secret in raw:
        raw = raw.replace(secret, "[REDACTED]")
    if len(raw) > 240:
        raw = f"{raw[:237]}..."
    if raw:
        return f"LLM provider error ({type(exc).__name__}): {raw}"
    return f"LLM provider error ({type(exc).__name__})"


def _get_or_create_graph(request: Request) -> Any:
    """Return the cached compiled workflow graph, building it lazily on first use."""
    graph = getattr(request.app.state, "general_graph", None)
    if graph is not None:
        return graph

    settings: Settings = request.app.state.settings
    llm = request.app.state.llm_factory(settings)
    graph = build_general_graph(llm, checkpointer=request.app.state.checkpointer)
    request.app.state.general_graph = graph
    return graph


@router.get("/status", response_model=ChatStatusResponse)
def chat_status(request: Request) -> ChatStatusResponse:
    """Return non-secret readiness metadata for the general chat agent."""
    settings: Settings = request.app.state.settings
    return ChatStatusResponse(
        llm_configured=settings.llm_configured,
        model=settings.llm_model,
        base_url_host=settings.llm_base_url_host,
        workflow="general",
        tools=[tool.name for tool in GENERAL_TOOLS],
    )


@router.post("", response_model=ChatResponse)
async def chat_turn(payload: ChatRequest, request: Request) -> ChatResponse:
    """Run one conversational turn through the general workflow."""
    settings: Settings = request.app.state.settings
    try:
        graph = _get_or_create_graph(request)
    except LLMConfigurationError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    try:
        return await run_chat_turn(
            graph,
            message=payload.message,
            thread_id=payload.thread_id,
        )
    except LLMConfigurationError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Chat turn failed for workflow=general")
        raise HTTPException(
            status_code=502,
            detail=_sanitize_error_detail(exc, settings.llm_api_key),
        ) from exc
