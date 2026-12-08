"""Browser transport for an embedded revit_harness Service."""
from contextlib import aclosing
import re
from typing import Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from revit_bridge.mentions import MAX_MENTIONS
from revit_harness.errors import ApiError as HarnessError
from revit_harness.llm import LLMError, has_credential
from revit_harness.questions import DesignerAnswers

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


async def bind_request(request: Request, x_run_label: str | None = Header(None)):
    if not chat_limiter.allow(client_key(request), get_settings().chat_rate_limit):
        raise HTTPException(429, "Too many requests")
    await bridge.set_device_context(request)
    if get_settings().cloud and not bridge.request_device():
        raise ApiError(403, "device_required", "Select a paired device for chat.")
    headers = {h: request.headers[h] for h in (HEADER_BASE_URL, HEADER_KEY, HEADER_MODEL) if h in request.headers}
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
EVENTS = {"stage", "tool", "usage", "spec", "questions", "execution", "error", "context", "look"}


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


def check_thread(service, sid):
    try:
        service.turn_count(sid)
    except HarnessError as exc:
        raise ApiError(exc.status, **exc.payload) from None


async def planner():
    request = model_request.get()
    try:
        target = await models_file.resolve("planner", request.headers)
    except LLMError as exc:
        raise HTTPException(exc.status, str(exc)) from None
    if not target.llm.configured:
        raise HTTPException(400, "No model configured for the planner. Configure a model in Settings.")
    request.planner = target


async def wire(frames):
    failed = False
    async with aclosing(frames):
        try:
            async for frame in frames:
                name, data = frame["event"], frame["data"]
                if name == "token":
                    yield format_sse(data)
                elif name in EVENTS:
                    failed |= name == "error"
                    yield format_sse_event(name, data)
                elif name == "turn_completed" and not failed and (data.get("state") == "error" or data.get("refusal")):
                    # A service refusal can arrive without an engine event. Its snapshot stays private.
                    yield format_sse_event("error", {"detail": "The turn could not be completed."})
        except HarnessError as exc:
            yield format_sse_event("error", {"detail": exc.payload["error"]})
        except Exception:
            yield format_sse_event("error", {"detail": "The turn could not be completed."})
    yield SSE_DONE


def response(request, sid, frames, message):
    model = model_request.get()
    key = model.headers.get(HEADER_KEY, "")
    async def stream():
        async with aclosing(wire(frames)) as events:
            logged = log_and_stream(events, module="chat", session_id=sid, client_ip=get_client_ip(request),
                                    user_input=message if not has_credential(message, key) else "[redacted]",
                                    model=model.planner.model if model.planner else None)
            async with aclosing(logged):
                async for chunk in logged:
                    yield chunk
    return ChatStream(stream(), headers={"X-Session-Id": sid, "Cache-Control": "no-cache"})


@router.post("/chat", response_class=ChatStream, responses=responses(400, 403, 404, 409, 422, 429, 503))
async def chat(req: ChatRequest, request: Request, service=Depends(scope_lease)):
    """Start or continue a thread on the selected device."""
    if not req.message.strip() or (req.answers and (not req.session_id or req.current_selection or req.sketch)):
        raise ApiError(422, "invalid_args")
    if req.session_id:
        check_thread(service, req.session_id)
    await planner()
    context = await context_items(req)
    language = request.headers.get("accept-language")
    sid = req.session_id or (await service.thread_start(
        language=("zh" if prefers_chinese(language) else "en") if language else None,
    ))["thread_id"]
    frames = service.turn_start(sid, req.message, answers=req.answers, context=context)
    return response(request, sid, frames, req.message)


@router.post("/chat/{session_id}/approval", response_class=ChatStream, responses=responses(400, 403, 404, 409, 422, 429, 503))
async def approval(session_id: str, body: Approval, request: Request, service=Depends(scope_lease)):
    """Decide the current card and stream its execution and report."""
    check_thread(service, session_id)
    if not service.has_pending_card(session_id):
        raise ApiError(422, "not_ready", "There is no ready card.")
    return response(request, session_id, service.approval_respond(session_id, body.decision), body.decision)
