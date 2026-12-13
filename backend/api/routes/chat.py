"""Chat endpoints wiring FastAPI to the general LangGraph workflow."""

import asyncio
import logging
from typing import Any

from fastapi import APIRouter, HTTPException, Request

from api.config import Settings
from providers.llm import LLMConfigurationError
from schemas.chat import ChatRequest, ChatResponse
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


async def _wait_for_disconnect(request: Request) -> None:
    """Return once the client goes away (aborted request or new chat)."""
    while not await request.is_disconnected():
        await asyncio.sleep(0.2)


@router.post("", response_model=ChatResponse)
async def chat_turn(payload: ChatRequest, request: Request) -> ChatResponse:
    """Run one conversational turn through the general workflow."""
    settings: Settings = request.app.state.settings
    try:
        graph = _get_or_create_graph(request)
        turn_task = asyncio.ensure_future(
            run_chat_turn(
                graph,
                message=payload.message,
                thread_id=payload.thread_id,
                turn_timeout_seconds=settings.chat_turn_timeout_seconds,
            )
        )
        watch_task = asyncio.ensure_future(_wait_for_disconnect(request))
        done, _pending = await asyncio.wait(
            {turn_task, watch_task}, return_when=asyncio.FIRST_COMPLETED
        )
        if watch_task in done:
            # Nobody is reading anymore: cancel the turn instead of spending
            # the rest of the turn budget on LLM calls.
            turn_task.cancel()
            try:
                await turn_task
            except asyncio.CancelledError:
                logger.debug("Chat turn cancelled after client disconnect")
            raise HTTPException(status_code=499, detail="Client disconnected")
        watch_task.cancel()
        try:
            await watch_task
        except asyncio.CancelledError:
            logger.debug("Disconnect watcher stopped after turn completed")
        return turn_task.result()
    except asyncio.CancelledError:
        turn_task.cancel()
        watch_task.cancel()
        raise
    except HTTPException:
        raise
    except LLMConfigurationError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except TimeoutError as exc:
        logger.warning("Chat turn exceeded %.1fs budget", settings.chat_turn_timeout_seconds)
        raise HTTPException(
            status_code=504,
            detail=(
                f"Chat turn timed out after {settings.chat_turn_timeout_seconds:g}s. "
                "Please try a simpler question or retry."
            ),
        ) from exc
    except Exception as exc:
        logger.exception("Chat turn failed for workflow=general")
        raise HTTPException(
            status_code=502,
            detail=_sanitize_error_detail(exc, settings.llm_api_key),
        ) from exc
