"""Chat endpoints wiring FastAPI to the general LangGraph workflow."""

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from typing import Any
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse

from api.config import Settings
from db.chat import (
    derive_thread_title,
    get_thread_history,
    reserve_chat_thread,
    resolve_threads,
    save_chat_turn,
)
from providers.llm import LLMConfigurationError, LLMStreamTimeoutError
from schemas.chat import (
    ChatRequest,
    ChatResponse,
    ChatThreadHistory,
    ResolveThreadsRequest,
    ResolveThreadsResponse,
)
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
PUBLIC_THREAD_NOT_FOUND = "This chat thread was not found. It may have expired."


def _get_pool(request: Request) -> Any | None:
    """Return the Postgres pool, or None when no database is configured."""
    db = getattr(request.app.state, "db", None)
    return getattr(db, "pool", None) if db is not None else None


async def _persist_chat_turn(
    request: Request,
    *,
    user_message: str,
    thread_id: str,
    assistant_message: str,
    blocks: list[dict[str, Any]],
    next_prompts: list[str],
    tools_used: list[str],
) -> None:
    """Best-effort persistence of one completed turn; never fails the turn."""
    pool = _get_pool(request)
    if pool is None:
        return
    settings: Settings = request.app.state.settings
    try:
        await save_chat_turn(
            pool,
            thread_id=thread_id,
            user_message=user_message,
            assistant_message=assistant_message,
            retention_days=settings.session_retention_days,
            checkpointer=getattr(request.app.state, "checkpointer", None),
            blocks=blocks,
            next_prompts=next_prompts,
            tools_used=tools_used,
        )
    except Exception:
        logger.warning("Failed to persist chat turn for thread %s", thread_id, exc_info=True)


async def _reserve_chat_thread(request: Request, *, thread_id: str, message: str) -> None:
    """Best-effort thread reservation at turn start; never fails the turn."""
    pool = _get_pool(request)
    if pool is None:
        return
    try:
        await reserve_chat_thread(pool, thread_id, derive_thread_title(message))
    except Exception:
        logger.warning("Failed to reserve chat thread %s", thread_id, exc_info=True)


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
        compaction_enabled=settings.compaction_enabled,
        compaction_trigger_tokens=settings.compaction_trigger_tokens,
        compaction_keep_last_turns=settings.compaction_keep_last_turns,
        compaction_summary_max_tokens=settings.compaction_summary_max_tokens,
        compaction_max_messages=settings.compaction_max_messages,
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
        # Resolve the id up front so the thread row exists before any
        # checkpoint is written, even when this turn never completes.
        thread_id = payload.thread_id or str(uuid4())
        await _reserve_chat_thread(request, thread_id=thread_id, message=payload.message)
        turn_task = asyncio.ensure_future(
            run_chat_turn(
                graph,
                message=payload.message,
                thread_id=thread_id,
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
        result = turn_task.result()
        await _persist_chat_turn(
            request,
            user_message=payload.message,
            thread_id=result.thread_id,
            assistant_message=result.message,
            blocks=[block.model_dump() for block in result.blocks],
            next_prompts=list(result.next_prompts),
            tools_used=list(result.tools_used),
        )
        return result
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

    # Resolve the id up front so the thread row exists before any checkpoint
    # is written, even when this turn never completes.
    thread_id = payload.thread_id or str(uuid4())
    await _reserve_chat_thread(request, thread_id=thread_id, message=payload.message)

    async def _event_stream() -> AsyncIterator[str]:
        try:
            async for name, data in run_chat_stream(
                graph,
                message=payload.message,
                thread_id=thread_id,
                stream_timeout_seconds=settings.chat_stream_timeout_seconds,
                heartbeat_seconds=settings.chat_stream_heartbeat_seconds,
            ):
                if await request.is_disconnected():
                    logger.debug("Chat stream cancelled after client disconnect")
                    return
                if name == "complete" and isinstance(data, dict):
                    # Persist only the terminal payload so aborted streams
                    # never leave a half assistant turn in history.
                    await _persist_chat_turn(
                        request,
                        user_message=payload.message,
                        thread_id=str(data.get("thread_id", "")),
                        assistant_message=str(data.get("message", "")),
                        blocks=[
                            block for block in data.get("blocks", []) if isinstance(block, dict)
                        ],
                        next_prompts=[
                            prompt
                            for prompt in data.get("next_prompts", [])
                            if isinstance(prompt, str)
                        ],
                        tools_used=[
                            tool for tool in data.get("tools_used", []) if isinstance(tool, str)
                        ],
                    )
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


@router.get("/{thread_id}", response_model=ChatThreadHistory)
async def get_chat_thread(thread_id: UUID, request: Request) -> ChatThreadHistory:
    """Fetch one unlisted thread with its persisted history.

    Any fetch counts as interaction and bumps last_active_at. Missing,
    expired, or not-yet-persisted threads return 404.
    """
    pool = _get_pool(request)
    if pool is None:
        raise HTTPException(status_code=404, detail=PUBLIC_THREAD_NOT_FOUND)
    settings: Settings = request.app.state.settings
    try:
        history = await get_thread_history(
            pool,
            str(thread_id),
            retention_days=settings.session_retention_days,
            checkpointer=getattr(request.app.state, "checkpointer", None),
        )
    except Exception:
        logger.exception("Chat thread fetch failed for workflow=general")
        raise HTTPException(status_code=502, detail=PUBLIC_UPSTREAM_ERROR) from None
    if history is None:
        raise HTTPException(status_code=404, detail=PUBLIC_THREAD_NOT_FOUND)
    return history


@router.post("/threads/resolve", response_model=ResolveThreadsResponse)
async def resolve_chat_threads(
    payload: ResolveThreadsRequest, request: Request
) -> ResolveThreadsResponse:
    """Resolve caller-known thread ids to sidebar summaries (no global list).

    Omits missing and expired threads so the client can prune them. Returns
    503 without a database so clients keep local titles instead of pruning.
    """
    pool = _get_pool(request)
    if pool is None:
        raise HTTPException(status_code=503, detail=PUBLIC_SERVICE_UNAVAILABLE)
    settings: Settings = request.app.state.settings
    try:
        threads = await resolve_threads(
            pool,
            payload.thread_ids,
            retention_days=settings.session_retention_days,
        )
    except Exception:
        logger.exception("Chat thread resolve failed for workflow=general")
        raise HTTPException(status_code=502, detail=PUBLIC_UPSTREAM_ERROR) from None
    return ResolveThreadsResponse(threads=threads)
