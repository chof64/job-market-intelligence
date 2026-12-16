"""Chat endpoints wiring FastAPI to the general LangGraph workflow."""

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse

from api.config import Settings
from providers.llm import LLMConfigurationError, LLMStreamTimeoutError
from schemas.chat import ChatRequest, ChatResponse
from tools import get_general_tools
from workflows.general import build_general_graph
from workflows.router import run_chat_stream, run_chat_turn

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/chat", tags=["chat"])


# Public error contract: clients receive only a generic, user-safe message
# plus a stable machine-readable code. Full exception details (type,
# message, traceback) stay in server logs, where the future logging service
# can collect them. Never put str(exc) in a response.
PUBLIC_SERVICE_UNAVAILABLE = "Chat service is temporarily unavailable. Please try again later."
PUBLIC_TIMEOUT = (
    "The request took too long to complete. Please try again or simplify your question."
)
PUBLIC_UPSTREAM_ERROR = "Something went wrong while processing your request. Please try again."


def _get_or_create_graph(request: Request) -> Any:
    """Return the cached compiled workflow graph, building it lazily on first use."""
    graph = getattr(request.app.state, "general_graph", None)
    if graph is not None:
        return graph

    settings: Settings = request.app.state.settings
    db = getattr(request.app.state, "db", None)
    pool = getattr(db, "pool", None) if db is not None else None
    llm = request.app.state.llm_factory(settings)
    graph = build_general_graph(
        llm,
        tools=get_general_tools(settings, pool=pool),
        checkpointer=request.app.state.checkpointer,
        ttft_timeout_seconds=settings.llm_ttft_timeout_seconds,
        stream_idle_timeout_seconds=settings.llm_stream_idle_timeout_seconds,
    )
    request.app.state.general_graph = graph
    return graph


async def _wait_for_disconnect(request: Request) -> None:
    """Return once the client goes away (aborted request or new chat)."""
    while not await request.is_disconnected():
        await asyncio.sleep(0.2)


def _error_frame(status: int, code: str, detail: str) -> str:
    """Format a terminal SSE error event with a generic public message."""
    return (
        f"event: error\ndata: {json.dumps({'status': status, 'code': code, 'detail': detail})}\n\n"
    )


@router.post("", response_model=ChatResponse)
async def chat_turn(payload: ChatRequest, request: Request) -> ChatResponse:
    """Run one conversational turn through the general workflow."""
    try:
        graph = _get_or_create_graph(request)
        turn_task = asyncio.ensure_future(
            run_chat_turn(
                graph,
                message=payload.message,
                thread_id=payload.thread_id,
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
        # Config detail (env var names, file paths) stays server-side.
        logger.error("Chat turn unavailable: LLM not configured: %s", exc)
        raise HTTPException(status_code=503, detail=PUBLIC_SERVICE_UNAVAILABLE) from exc
    except LLMStreamTimeoutError as exc:
        logger.warning("Chat turn hit provider streaming budget: %s", exc)
        raise HTTPException(status_code=504, detail=PUBLIC_TIMEOUT) from exc
    except Exception:
        # Full traceback goes to server logs only; the client gets a generic message.
        logger.exception("Chat turn failed for workflow=general")
        raise HTTPException(status_code=502, detail=PUBLIC_UPSTREAM_ERROR) from None


@router.post("/stream")
async def chat_stream(payload: ChatRequest, request: Request) -> StreamingResponse:
    """Stream one conversational turn as server-sent events with heartbeats.

    Emits a started frame, token deltas and tool status frames as the turn
    runs, ping frames during quiet stretches, then a terminal complete frame
    (or error frame). Clients use an idle timeout instead of a total
    deadline: any frame proves the turn is still alive.
    """
    settings: Settings = request.app.state.settings
    try:
        graph = _get_or_create_graph(request)
    except LLMConfigurationError as exc:
        logger.error("Chat stream unavailable: LLM not configured: %s", exc)
        raise HTTPException(status_code=503, detail=PUBLIC_SERVICE_UNAVAILABLE) from exc
    except Exception:
        logger.exception("Chat stream failed before streaming for workflow=general")
        raise HTTPException(status_code=502, detail=PUBLIC_UPSTREAM_ERROR) from None

    async def _event_stream() -> AsyncIterator[str]:
        try:
            async for name, data in run_chat_stream(
                graph,
                message=payload.message,
                thread_id=payload.thread_id,
                stream_timeout_seconds=settings.chat_stream_timeout_seconds,
                heartbeat_seconds=settings.chat_stream_heartbeat_seconds,
            ):
                if await request.is_disconnected():
                    logger.debug("Chat stream cancelled after client disconnect")
                    return
                yield f"event: {name}\ndata: {json.dumps(data)}\n\n"
        except LLMStreamTimeoutError as exc:
            # Before TimeoutError: provider slowness reports its own budget,
            # not the stream safety cap. Budgets stay in logs only.
            logger.warning("Chat stream hit provider streaming budget: %s", exc)
            yield _error_frame(504, "provider_timeout", PUBLIC_TIMEOUT)
        except TimeoutError:
            logger.warning(
                "Chat stream exceeded %.1fs budget", settings.chat_stream_timeout_seconds
            )
            yield _error_frame(504, "stream_timeout", PUBLIC_TIMEOUT)
        except Exception:
            logger.exception("Chat stream failed for workflow=general")
            yield _error_frame(502, "upstream_error", PUBLIC_UPSTREAM_ERROR)

    return StreamingResponse(
        _event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
