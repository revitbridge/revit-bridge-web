"""Browser transport for an embedded revit_harness Service."""
from contextlib import aclosing
import logging
import re
from typing import Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from revit_bridge.mentions import MAX_MENTIONS
from revit_harness.embed import ApiError as HarnessError
from revit_harness.embed import DesignerAnswers, LLMError, has_credential

from backend import models_file
from backend.api import bridge
from backend.api.errors import ApiError, responses
from backend.chat_context import ChatMention, ChatSketch, context_items
from backend.chat_service import ModelRequest, model_request
from backend.config import get_settings
from backend.language import prefers_chinese
from backend.log_store import get_client_ip, log_and_stream
from backend.model_endpoint import HEADER_BASE_URL, HEADER_KEY, HEADER_MODEL
from backend.ratelimit import chat_limiter, client_key
from backend.selection import SelectionState
from backend.sse import SSE_DONE, format_sse, format_sse_event

logger = logging.getLogger(__name__)
TURN_FAILED = "The turn could not be completed."


class ChatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    message: str = Field(min_length=1, max_length=8000)
    session_id: str | None = Field(default=None, min_length=1, max_length=100)
    answers: DesignerAnswers | None = None
    mentions: list[ChatMention] = Field(default_factory=list, max_length=MAX_MENTIONS)
    sketch: ChatSketch | None = None
    current_selection: SelectionState | None = None


class Approval(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision: Literal["approve", "decline"]
    card_id: str = Field(min_length=1, description="The card_id from the displayed spec event.")


async def bind_request(request: Request, x_run_label: str | None = Header(None)):
    if not chat_limiter.allow(client_key(request), get_settings().chat_rate_limit):
        raise HTTPException(429, "Too many requests")
    await bridge.set_device_context(request)
    if get_settings().cloud and not bridge.request_device():
        raise ApiError(403, "device_required", "Select a paired device for chat.")
    headers = {h: request.headers[h] for h in (HEADER_BASE_URL, HEADER_KEY, HEADER_MODEL, "accept-language")
               if h in request.headers}
    key = headers.get(HEADER_KEY, "")
    if any(has_credential(headers.get(name, ""), key) for name in (HEADER_MODEL, HEADER_BASE_URL)):
        raise ApiError(400, "invalid_args", "Model names and endpoints must not contain the API key.")
    if x_run_label is not None and (not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", x_run_label)
                                    or x_run_label in (".", "..") or has_credential(x_run_label, key)):
        raise ApiError(422, "invalid_args", "Invalid run label.")
    token = model_request.set(ModelRequest(headers, x_run_label))
    try:
        yield
    finally:
        model_request.reset(token)


router = APIRouter(prefix="/api", tags=["chat"], dependencies=[Depends(bind_request)])
EVENTS = {"stage", "tool", "usage", "spec", "questions", "execution", "context", "look"}


class ChatStream(StreamingResponse):
    media_type = "text/event-stream"

    async def __call__(self, scope, receive, send):
        async with aclosing(self.body_iterator):
            await super().__call__(scope, receive, send)


async def scope_lease(request: Request):
    pool = request.app.state.chat_scopes
    scope = pool.acquire(bridge.request_device(), existing="session_id" in request.path_params)
    device = bridge.device_selection()
    device.streams += 1
    try:
        yield scope.service
    finally:
        device.streams -= 1
        device.last_read = 0
        pool.release(scope)


async def planner():
    request = model_request.get()
    try:
        target = await models_file.resolve("planner", request.headers)
    except LLMError as exc:
        raise HTTPException(exc.status, str(exc)) from None
    if not target.llm.configured:
        raise HTTPException(400, "No model configured for the planner. Configure a model in Settings.")
    request.planner = target


def error_payload(detail, *codes):
    payload = {"detail": detail if isinstance(detail, str) and detail and detail not in codes else TURN_FAILED}
    for code in codes:
        if isinstance(code, str) and re.fullmatch(r"[a-z0-9_]{1,64}", code):
            payload["code"] = code
            break
    return payload


async def wire(frames, *, selection_omitted=False, card_pending=None):
    failure = {}
    async with aclosing(frames):
        try:
            async for frame in frames:
                name, data = frame["event"], frame["data"]
                if name == "token":
                    yield format_sse(data)
                elif name == "error":
                    # The short code may only arrive on the terminal frame.
                    failure = error_payload(data.get("detail"), data.get("code"), data.get("error"))
                elif name in EVENTS:
                    if name == "context" and selection_omitted:
                        data = {**data, "selection_omitted": True}
                        selection_omitted = False
                    yield format_sse_event(name, data)
                elif name == "turn_completed" and (failure or data.get("state") == "error" or data.get("refusal")):
                    failure = error_payload(failure.get("detail"), failure.get("code"),
                                            data.get("code"), data.get("refusal"))
        except HarnessError as exc:
            failure = error_payload(TURN_FAILED, exc.payload.get("code"), exc.payload.get("error"))
        except Exception as exc:
            # Keep the failing stack, without logging exception text that may contain input or credentials.
            logger.exception("Unexpected chat stream failure",
                             exc_info=(RuntimeError, RuntimeError(TURN_FAILED), exc.__traceback__))
            failure = {"detail": TURN_FAILED}
    if selection_omitted:
        # A planner failure can end the stream before the harness acknowledges context.
        yield format_sse_event("context", {"selection_omitted": True})
    if failure:
        if failure.get("code") == "card_changed" and card_pending is not None:
            failure["pending"] = card_pending()
        yield format_sse_event("error", failure)
    yield SSE_DONE


def response(request, sid, frames, message, *, selection_omitted=False, card_pending=None):
    model = model_request.get()
    key = model.headers.get(HEADER_KEY, "")
    agent = request.headers.get("user-agent", "")

    async def stream():
        async with aclosing(wire(frames, selection_omitted=selection_omitted, card_pending=card_pending)) as events:
            logged = log_and_stream(events, module="chat", session_id=sid, client_ip=get_client_ip(request),
                                    user_agent="[redacted]" if has_credential(agent, key) else agent,
                                    user_input=message if not has_credential(message, key) else "[redacted]",
                                    model=model.planner.model if model.planner else None)
            async with aclosing(logged):
                async for chunk in logged:
                    yield chunk
    return ChatStream(stream(), headers={"X-Session-Id": sid, "Cache-Control": "no-cache"})


# The successful response streams SSE. Errors raised before streaming use HTTP JSON.
CHAT_RESPONSES = responses(400, 403, 404, 409, 422, 429, 503)
CHAT_RESPONSES[200] = {"content": {ChatStream.media_type: {"schema": {"type": "string"}}}}
CHAT_RESPONSES[404]["description"] = "Unknown or expired thread (unknown_session)"
CHAT_RESPONSES[503]["description"] = "Revit unavailable or host busy (revit_unreachable, chat_busy)"


@router.post("/chat", response_class=Response, responses={
    **CHAT_RESPONSES,
    503: {**CHAT_RESPONSES[503], "description": "Revit unavailable or host busy (revit_unreachable, chat_busy, sessions_full)"},
})
async def chat(req: ChatRequest, request: Request, service=Depends(scope_lease)):
    """Start or continue a thread on the selected device.

    The spec event includes card_id and, for selection-target cards, selection_count.
    For a view activation, spec.action contains kind "open_view" and the view name.
    With capture disabled, the host omits sketch images and the harness disables image
    attachments (images_disabled) and the look tool.
    """
    if not req.message.strip() or (req.answers and (not req.session_id or req.current_selection or req.sketch)):
        raise ApiError(422, "invalid_args")
    if req.session_id and not service.has_thread(req.session_id):
        raise ApiError(404, "unknown_session")
    await planner()
    context, selection_omitted = await context_items(req)
    language = request.headers.get("accept-language")
    sid = req.session_id or (await service.thread_start(
        language=("zh" if prefers_chinese(language) else "en") if language else None,
    ))["thread_id"]
    frames = service.turn_start(sid, req.message, answers=req.answers, context=context)
    return response(request, sid, frames, req.message, selection_omitted=selection_omitted)


@router.post("/chat/{session_id}/approval", response_class=Response, responses={
    **CHAT_RESPONSES,
    422: {**CHAT_RESPONSES[422], "description": "Invalid approval body (invalid_args) or no pending card (not_ready)"},
})
async def approval(session_id: str, body: Approval, request: Request, service=Depends(scope_lease)):
    """Approve or decline the displayed card. A missing card_id returns HTTP 422.

    The card_changed SSE error includes pending: true for a stale card_id, or false
    when a pack default changed and the harness cleared the card. A changed target
    selection clears the card with selection_changed. These refusals precede execution.
    """
    if not service.has_thread(session_id):
        raise ApiError(404, "unknown_session")
    if not service.has_pending_card(session_id):
        raise ApiError(422, "not_ready", "There is no ready card.")
    frames = service.approval_respond(session_id, body.decision, expected=body.card_id)
    return response(request, session_id, frames, body.decision,
                    card_pending=lambda: service.awaiting_designer(session_id))
