"""``POST /api/chat`` - the host loop: the designer's own model, with tools.

Each turn streams one conversation step over SSE. The model may call the
package's read-only tools (snapshot, query, packs, missing_params,
reconcile) and ``propose_spec`` (see ``backend.api.model_tools``); the host
runs each call, feeds the result back as a ``tool`` message and streams the
next completion, until the model answers in text. Confirmation and
execution never happen here: the page confirms (``POST /spec/confirm``)
and runs with the token it holds, then reports the result back through
this route (``execution`` instead of ``message``) so the model can report
faithfully what the validator found.

Wire format: SSE frames ``data: "<json string token>"`` for the reply text,
``event: spec`` ``data: {spec, card, errors, reconcile}`` when the model
proposed a spec, ``event: execution`` ``data: <ExecutionResult JSON>`` when
the page reported an execution (first frame of that turn), ``event: error``
for a model failure, and a final ``event: done`` / ``[DONE]``; the response
header ``X-Session-Id`` names the server-side session.

An optional scout reads the open model for facts requested by the analyst before the planner starts.
An optional looker describes visible pictures for a planner without vision. Capture delivery
events (capture_context, then image_notice when applicable) normally open the stream. When a
looker is eligible pending routing, they follow its stage end. If routing or an earlier failure
skips that stage, delivery is reported before the next stage starts or the done or error frame.
An optional reviewer checks ready planner cards before delivery or automatic execution.
Its stage nests within the planner's. Immediately before a released card, ``event: review``
carries ``{verdict: "pass", note}`` for a non-empty note, or ``{verdict: "revise", note,
sent_back: false}`` when the card is released. The first revise withholds the card and
emits ``{verdict: "revise", note, sent_back: true}`` if another planner tool round and call are available.

A multi-step task emits ``event: plan`` when the planner calls ``set_plan`` and when a
step changes state. The snapshot carries ``{plan_id, steps: [{id, title, status,
evidence_id?}]}``. A completed step may be followed by a new planner stage and
the next card in this same stream. Each card still requires a separate confirmation.

The designer's picks: a message may carry ``mentions`` (``[{kind, id, label?}]``,
at most 20; ``@level``, ``@type``, ``@link``, ``@element`` as ``GET /api/v1/bridge/mentions``
listed them). Before the model is called the host checks them against the open
model with the package's ``resolve_mentions`` and sends ``event: mentions``
``{resolved, not_found, invalid, unresolved, warnings?}`` as the turn's first
frame (see ``check_mentions``). The verified ones are appended to the
designer's message as the package's ``mention_block`` (the "Designer's
selections" the system prompt's rule speaks of) and kept with the session under
the device scope of the request: a spec may bind them in this turn or any later
one on that device, and nothing else (``backend.mention_check``); a pick a later
turn finds gone leaves the session. A pick that is not found or not valid is not
sent; with no Revit to ask, or no answer within ``MENTION_CHECK_TIMEOUT`` seconds,
every pick is ``unresolved``, no block is added and the turn runs as without
picks. A message without picks sends no such event.

What the host did is visible in three more events (they add to the stream and
change nothing else in it):

- ``event: stage`` ``{role, model, status}``: ``start`` before a role's first model
  call (after the ``execution`` echo and the ``mentions`` report), ``end`` after its
  last one (before ``error`` or ``done``); one pair per role segment of the turn. The
  turn's first one also has ``mode``, the chat mode the turn runs in.
- ``event: tool`` ``{id, role, name, args, status, ms?, size?, preview?, error?}``:
  ``running`` when a tool call starts, then ``ok`` or ``error`` with the same
  ``id`` when it ends (``error`` when the handler raised - ``error`` is then the
  exception's type name only - or its result carries an ``error``); ``args`` as the
  model gave them, or ``{_truncated, _chars, _head}`` when their JSON text is longer
  than ``TOOL_ARGS_LIMIT``; ``size`` the result's length in characters, ``preview``
  its first ``TOOL_PREVIEW`` characters. ``bridge: false`` runs no tools and sends
  none. ``stage`` ``end`` is sent on every way the turn ends that can still send.
- ``event: usage`` ``{role, model, round, input, output, cache_read, cache_write,
  ms}`` after every model call (``round`` counts the calls of the turn from 1);
  a number the provider did not report is ``null``. The same row goes to the
  ``llm_calls`` table with the request's ``X-Run-Label``.

The chat's mode names a harness profile. Absent or ``auto`` uses
``WebSettings.chat_mode_default``. The profile's base determines routing: ``single`` is the one loop below,
``roles`` the planner and the supervisor, ``roles_analyst`` the analyst too. A local
host honours a request's mode; a cloud host only with the right ``X-Admin-Token``
(else the default runs); without the bridge the request runs as ``single``. The mode
run is a field of the turn's first ``stage`` event (``{role, model, status, mode}``)
and of every ``llm_calls`` row.

The roles (``backend.roles`` has the table, the hand-offs and the parsing). In mode
``roles_analyst`` a message with the bridge goes to the **analyst** first: no tools, one JSON
routing ``{route, tool?, facts_needed, note}`` from the tool list, the digest of the
open model (the package's ``snapshot_digest``, taken by the host and kept with the
session until the page reports an execution), the open task and the message. Route
``chat`` or ``none``: the host streams ``note`` as the reply and the turn ends. Route
``query`` or ``tool``: the **planner** runs the loop with that route's tools, the
session's conversation and the message followed by the routing. An execution report
goes to the **supervisor** (``query`` only): the confirmed spec, the result's summary
and the validator's checks in, one JSON verdict ``{verdict, report, fix?, question?}``
out; the host streams ``report`` (and ``question``), holds the verdict to the
package's (``roles.enforce``) and, on ``retry``, runs the planner again with ``fix``
(at most ``roles.MAX_RETRIES`` times per task). In mode ``roles`` a message goes straight
to the planner with route ``tool``. A role's output that is not its JSON gets one repair
call, then the host's fallback. Mode ``single`` instead runs the one loop of the planner as
before the split, request for request and frame for frame (the first ``stage`` event has
the ``mode`` field).

Each role's model is ``backend.models_file.resolve(role, headers)``: ``LLM_*`` and the
``X-LLM-*`` headers as before, or, with a models file, the role's entry there (the
headers replace the planner's entry, and every role that shares it) with the entry's
provider options (the responses api, the output limit's name, the reasoning effort, the
read timeout: ``backend.llm``). What a provider returns with a tool call to have it back
(a thought signature, encrypted reasoning) is kept with the session
(``Session.provider_memory``). A reply that used up its output limit on thinking, with
no text and no tool call, ends the turn - for every role, with no repair call and no
fallback - with ``event: error`` whose detail is ``Turn.limit_notice``: the role and its
model, the limit as it was sent, what of the task is still there (the last card this turn
sent, the reported run - and, for the supervisor, that the planner has not been told of
the run) and how to raise it (``limit_advice``: an entry's ``max_tokens``, or the host's
default - ``LLM_MAX_TOKENS``, else ``backend.llm.DEFAULT_MAX_TOKENS`` - which is all a
browser-chosen model gets). Events
and ``llm_calls`` carry the role and the model the call actually went to; ``round``
counts the model calls of the turn across its roles.

Within one session each prompt is the one its first turn was sent with
(``Session.system_prompt``, ``Session.role_prompt``) and the tool definitions of a
role and route are a constant: the prefix a provider caches stays byte for byte the
same from call to call.

The system prompt of the one loop is the package's host instructions for a host
whose model writes no code, with the rule for the designer's selections
(``host_instructions(code=False, mentions=True)``), plus the host's ``WORKBENCH_LINE``.
The roles use the package's role texts directly. The planner adds ``WORKBENCH_LINE``
and the analyst adds ``roles.ANALYST_WORKBENCH_LINE``.
Skills are not part of any prompt (the Skills page still lists and edits them), and
there is no ``get_guidance``.

A tool result stays in the session up to ``TOOL_RESULT_KEEP`` characters after
the turn that produced it (head plus a one-line note).

``bridge: false`` is the comparison mode of the task page: one fixed base
prompt, no tools, no skills, no execution feedback, no roles - what a model would do
without the bridge.

A round that offers no tools (``bridge: false``, or the last round of a turn)
runs none: ``tool_calls`` the model returns anyway are logged and dropped, and
the round ends with the model's text, or an empty assistant message.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections import Counter
from collections.abc import AsyncGenerator, Callable, Mapping
from contextlib import aclosing
from dataclasses import dataclass
from typing import Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, StrictInt, field_validator

from revit_bridge import host_instructions, list_host_functions
from revit_bridge import sketch as package_sketch
from revit_bridge.mentions import MAX_MENTIONS, mention_block, mention_candidates, resolve_mentions
from revit_bridge.snapshot import RevitQueryExecutor, snapshot_digest
from revit_bridge.snapshot.query import RevitQueryError

from backend import roles, selection as selection_state
from backend.api.auto_run import AutoRun
from backend.api.bridge import (
    SketchStrokeList, current_scope, device_selection, get_revit_client, list_packs, resolved_sketch,
    set_device_context, snapshot_now,
)
from backend.sketches import MAX_IMAGE_BYTES as MAX_SKETCH_IMAGE_BYTES, checked_png
from backend.api.errors import ApiError, responses
from backend.language import prefers_chinese
from backend.api.model_tools import (
    PROPOSE_SPEC, TOOL_DEFINITIONS, WORKBENCH_LINK, ToolOutcome, call_tool, parse_arguments, proposal_checkpoint,
    workflow_card,
)
from backend.api.direct_reads import selection_record
from backend.selection import SELECTION_WRITERS
from backend.workflow_run import catalogue as workflow_catalogue
from backend.config import ROLES_ANALYST as MODE_ROLES_ANALYST, SINGLE as MODE_SINGLE, get_settings
from backend.config_file import SHOWN_ENTRY_MAX
from backend.captures import Capture
from backend.harness.handoffs import has_host_marker, quote_marked_json
from backend.harness.profiles import BUILTINS, REQUEST_MODES, HarnessProfile
from backend.harness.spec import REGISTRY, WORKBENCH_LINE, RoleSpec
from backend import llm as llm_client
from backend.llm import (
    SSE_DONE, CallStats, LLMError, OutputLimitError, assistant_message, format_sse, format_sse_event,
    stream_completion, tool_message,
)
from backend.log_store import get_client_ip, get_log_store, log_and_stream
from backend.mention_check import mention_evidence
from backend.models_file import NO_MODEL_FROM_FILE, ModelTarget, get_models, resolve as resolve_model, resolve_entry
from backend.ratelimit import chat_limiter, client_key
from backend.session import Session, get_session_store
from backend.questions import DesignerAnswers, DesignerForm, Identifier

router = APIRouter(prefix="/api", tags=["chat"])
_log = logging.getLogger("backend.chat")

HISTORY_WINDOW = 40          # messages sent to the model, cut at a user turn
MAX_TOOL_ROUNDS = REGISTRY[roles.PLANNER].max_rounds
TOOL_RESULT_KEEP = 8192      # characters of a tool result kept in the session after its turn
ELISION_NOTE = "[tool result elided after {kept} characters; the model saw all {total} in the turn that produced it]"
# An execution report (an ExecutionResult the page got from /run or /execute), as JSON
# text, enters the session and every later prompt. Up to EXECUTION_KEEP characters go in
# as they are; a longer report keeps its verdict fields whole and its ``result`` (a pack
# listing hundreds of elements runs past 100 KB) is cut to its head with
# EXECUTION_ELISION_NOTE, in the style of a capped tool result. Only a report beyond
# MAX_EXECUTION_CHARS - no legitimate result, protection against abuse - is refused (422).
EXECUTION_KEEP = 16_384
MAX_EXECUTION_CHARS = 4_194_304
EXECUTION_ELISION_NOTE = ("[execution result elided after {kept} characters; the page received all "
                          "{total} and the evidence ledger keeps the record]")

# The user message that carries an execution result back to the model (spec 10.8).
EXECUTION_PREFIX = "Execution result from the host (the designer did not write this):"

# The package's text for a host whose model writes no code (no execute_code, snippet
# contract or blocked_code; "Write code" is on its never-list), with the rule for the
# "Designer's selections" block: a session's prompt is fixed at its first turn and picks
# may come on any later one, so the rule is always in it.
INSTRUCTIONS = {"code": False, "mentions": True}

# bridge: false - the comparison baseline: no bridge instructions, no tools, no skills.
BASE_PROMPT = (
    "You are an assistant to an architect who works in Autodesk Revit. Answer their "
    "questions and requests as helpfully as you can, in their language."
)

# The role of the one loop (LLM_SINGLE_MODEL=1, and bridge: false): the planner's.
ROLE = roles.PLANNER
# The roles' texts: the package's, for a host whose model writes no code.
ROLE_INSTRUCTIONS = {"code": False}
# Seconds the analyst's digest may take to read (a snapshot); past that it is "not available".
DIGEST_TIMEOUT = 15.0
NO_MODEL = ("No model configured: configure a model in Settings "
            "or set LLM_BASE_URL / LLM_MODEL / LLM_API_KEY on the server.")
TOOL_PREVIEW = 2000          # characters of a tool result in its closing ``tool`` event
TOOL_ERROR_TEXT = 500        # characters of the error text in a closing ``tool`` event
# Arguments whose JSON text is longer than TOOL_ARGS_LIMIT go out in both tool events as
# {"_truncated": true, "_chars": <length>, "_head": <first TOOL_ARGS_HEAD characters>}.
TOOL_ARGS_LIMIT = 8000
TOOL_ARGS_HEAD = 2000


def shown_arguments(raw: str, args: dict | None) -> dict:
    """A tool call's arguments as its ``tool`` events carry them: the object the model gave
    (``{"_raw": <text>}`` when that was not a JSON object), or, when its JSON text runs past
    ``TOOL_ARGS_LIMIT`` characters, the truncation marker with the length and the head."""
    shown = args if args is not None else {"_raw": raw}
    text = json.dumps(shown, ensure_ascii=False)
    if len(text) > TOOL_ARGS_LIMIT:
        return {"_truncated": True, "_chars": len(text), "_head": text[:TOOL_ARGS_HEAD]}
    return shown

# X-Run-Label: names a run of the token bench in llm_calls.
_RUN_LABEL = re.compile(r"[A-Za-z0-9_.-]{1,64}")
RUN_LABEL_DOC = ("Optional name of a measured run (the token bench): stored with every model call of "
                 "this turn in llm_calls, read back with GET /api/usage/runs. 1-64 characters of "
                 "A-Z a-z 0-9 _ . - (not . or ..); anything else is 422 invalid_args.")


def check_run_label(value: str | None) -> str | None:
    """``X-Run-Label`` as sent: absent is None; 1-64 of ``A-Z a-z 0-9 _ . -``, not ``.`` or
    ``..``, else 422 ``invalid_args``."""
    if value is None:
        return None
    if not _RUN_LABEL.fullmatch(value) or value in (".", ".."):
        raise ApiError(422, "invalid_args",
                       "X-Run-Label must be 1-64 characters of A-Z, a-z, 0-9, '_', '.', '-' (not '.' or '..')")
    return value


def tool_error_text(result) -> str | None:
    """The error a tool result reports (``{error, message?}``), as one line; None when it
    reports none."""
    if not isinstance(result, dict) or not result.get("error"):
        return None
    error = result["error"]
    text = error if isinstance(error, str) else json.dumps(error, ensure_ascii=False)
    message = result.get("message")
    if isinstance(message, str) and message:
        text = f"{text}: {message}"
    return text[:TOOL_ERROR_TEXT]


class ChatMention(BaseModel):
    """A model item the designer picked in the message (``@level``, ``@type``, ``@link``, ``@element``), as
    ``GET /api/v1/bridge/mentions`` listed it. Only ``kind`` and ``id`` are checked and used:
    the model gets the item as the package reads it from Revit now, never the page's
    ``label``."""
    model_config = ConfigDict(extra="forbid")

    kind: str = Field(max_length=32, description="level, type, link or element")
    id: StrictInt = Field(description="the item's element id")
    document_id: str | None = Field(default=None, max_length=200, description="Document identity recorded by the element picker")
    label: str | None = Field(default=None, max_length=500, description="what the page showed; not sent to the model")


class ChatSketch(BaseModel):
    """Lines the designer drew on a view capture from ``POST /api/v1/bridge/sketch/capture``. The
    host converts the strokes to model coordinates with the frame it kept for that capture and
    appends them to the message as text; ``image`` (the capture with the lines drawn on it, a PNG
    of the capture's size) can go to a vision-enabled planner or the profile's looker."""
    model_config = ConfigDict(extra="forbid")

    capture_id: str = Field(min_length=8, max_length=64, pattern=r"^[0-9a-f]+$")
    strokes: SketchStrokeList
    level: str | None = Field(default=None, max_length=200)
    image: str | None = Field(default=None, max_length=4 * ((MAX_SKETCH_IMAGE_BYTES + 2) // 3),
                              description="base64 PNG: the capture with the designer's lines on it")


class ChatRequest(BaseModel):
    sketch: ChatSketch | None = Field(default=None, description="Lines the designer drew on a view capture, with a designer-typed bridge message.")
    current_selection: selection_state.SelectionState | None = Field(default=None, description="Selection observed with a designer-typed bridge message. The host verifies IDs or attaches a stamped reference above the combined 20-pick limit.")
    selection_answer: str | None = Field(default=None, max_length=100, description="ask_id answered by document-scoped element mentions")
    hidden_captures: list[Identifier] | None = Field(default=None, max_length=32, description="Exclude these session captures from planner context")
    run: Literal["confirm", "auto"] = "confirm"
    answers: DesignerAnswers | None = None
    message: str | None = Field(default=None, max_length=8000)
    execution: dict | None = None      # an ExecutionResult the page got from /run or /execute
    session_id: str | None = None
    bridge: bool = True
    mentions: list[ChatMention] | None = Field(
        default=None, max_length=MAX_MENTIONS,
        description="The designer's picks in this message (with message and the bridge only), checked "
                    "against the open model before the model is called: the event mentions reports "
                    "each, and the verified ones reach the model as the package's selections block.")
    mode: str | None = Field(
        default=None, max_length=32,
        description="A built-in or configured harness profile name. Unknown names return 422. "
                    "Auto (auto, absent or null) runs /config.json features.chatModeDefault. A local host "
                    "honours a profile choice. A cloud host requires the admin token to override its default. "
                    "Without the bridge the request runs as single. The first stage event names the profile.")

    @field_validator("mode")
    @classmethod
    def known_mode(cls, value: str | None) -> str | None:
        if value is not None and value not in REQUEST_MODES and value not in get_settings().harness.profiles:
            raise ValueError("unknown chat mode")
        return value


# -- per-IP rate limit (protects a shared server-side key) ---------------------

def rate_limit(request: Request) -> None:
    if not chat_limiter.allow(client_key(request), get_settings().chat_rate_limit):
        raise HTTPException(429, "Too many requests")


def build_system_prompt(bridge: bool = True) -> str:
    """The package's host instructions without code and with the selections rule, then
    ``WORKBENCH_LINE``; the base prompt without the bridge. No skills, no lessons."""
    if not bridge:
        return BASE_PROMPT
    return host_instructions(**INSTRUCTIONS).rstrip("\n") + "\n" + WORKBENCH_LINE


def build_role_prompt(role: str) -> str:
    """The package text with the chat role's host lines, including any paragraph break."""
    spec = REGISTRY.get(role)
    if spec is None or spec.package_role is None:
        return host_instructions(role=role, **ROLE_INSTRUCTIONS)
    text = host_instructions(role=spec.package_role, **ROLE_INSTRUCTIONS)
    return "\n".join((text.rstrip("\n"), *spec.host_lines)) if spec.host_lines else text


async def model_digest(session: Session, scope: str) -> str:
    """The analyst's digest of the open model of the device ``scope``: the package's
    ``snapshot_digest`` of a snapshot the host takes (no model call). Kept with the session per
    scope and read again only after the page has reported an execution (which drops it) - a new
    task on the page is a new session; changes made in Revit outside the chat reach the analyst
    only then (the planner reads the model itself). When the model cannot be read (no add-in,
    no answer within ``DIGEST_TIMEOUT`` seconds) the analyst is told so, and the host does not
    try again for ``roles.DIGEST_RETRY_SECONDS``."""
    if scope in session.digests:
        return session.digests[scope]
    failed = session.digest_failures.get(scope)
    if failed is not None and time.monotonic() - failed[0] < roles.DIGEST_RETRY_SECONDS:
        return failed[1]

    async def read():
        return await snapshot_now(await get_revit_client())

    try:
        snapshot = await asyncio.wait_for(read(), DIGEST_TIMEOUT)
    except Exception as exc:  # noqa: BLE001 - the analyst still routes, without the digest
        if isinstance(exc, TimeoutError):                  # before OSError: TimeoutError is one
            why = "timeout"
        elif isinstance(exc, ApiError):
            why = str(exc.payload.get("error") or "revit_unreachable")
        elif isinstance(exc, OSError):
            why = "revit_unreachable"
        else:
            _log.error("reading the digest failed", exc_info=True)
            why = "snapshot_failed"
        text = f"not available ({why})"
        session.digest_failures[scope] = (time.monotonic(), text)
        return text
    session.digest_failures.pop(scope, None)
    session.digests[scope] = snapshot_digest(snapshot, roles.DIGEST_MAX_CHARS)
    return session.digests[scope]


def execution_message(execution: dict, keep: int = EXECUTION_KEEP) -> str:
    """The fixed first line, then the ExecutionResult JSON as the page received it - at
    most ``keep`` characters of it. Past that the ``result`` field becomes its head plus
    ``EXECUTION_ELISION_NOTE`` (a string), so success, error, validation, evidence_id
    and warnings reach the model whole and the text is still JSON; only a report whose
    other fields alone are too long is cut as text."""
    text = json.dumps(execution, ensure_ascii=False)
    if len(text) > keep and "result" in execution:
        result = json.dumps(execution["result"], ensure_ascii=False)
        room = max(0, keep - (len(text) - len(result)) - len(EXECUTION_ELISION_NOTE) - 16)
        for _ in range(8):           # escaping the head as a JSON string makes it longer
            note = EXECUTION_ELISION_NOTE.format(kept=room, total=len(result))
            text = json.dumps({**execution, "result": f"{result[:room]} {note}"}, ensure_ascii=False)
            if len(text) <= keep or room == 0:
                break
            room = max(0, room - (len(text) - keep))
    if len(text) > keep:
        note = EXECUTION_ELISION_NOTE.format(kept=keep, total=len(text))
        text = f"{text[:keep]}\n{note}"
    return f"{EXECUTION_PREFIX}\n{text}"


# The selections block goes to the model in English: the system prompt is the package's English
# text, and its rule names the block by its English title ("Designer's selections").
MENTION_BLOCK_LANGUAGE = "en"


def unresolved(wanted: list[dict], reason: str) -> dict:
    """The ``mentions`` event when the model could not be asked: every pick, with why."""
    return {"resolved": [], "not_found": [], "invalid": [],
            "unresolved": [{"kind": m["kind"], "id": m["id"], "reason": reason} for m in wanted]}


# Seconds the picks of one message may take to check; past that the turn runs without them.
MENTION_CHECK_TIMEOUT = 15.0


async def check_mentions(mentions: list[ChatMention]) -> dict:
    """The designer's picks against the open model (the package's ``resolve_mentions``), as the
    ``mentions`` event carries them: ``{resolved, not_found, invalid, unresolved, warnings?}``.
    ``resolved``: the package's items; ``not_found``: no such item now, or a link that cannot be
    read (``{kind, id, reason}``, the package's reason); ``invalid``: not a kind and element id
    the package takes; ``unresolved``: the model could not be asked - no add-in
    (``revit_unreachable``), no answer within ``MENTION_CHECK_TIMEOUT`` seconds (``timeout``),
    an add-in that could not say (``revit_error``: never read as "not found"), or a failure
    here (``resolve_failed``)."""
    wanted = [{"kind": m.kind, "id": m.id} for m in mentions]

    async def resolve() -> dict:
        return await resolve_mentions(RevitQueryExecutor(await get_revit_client()), wanted)

    try:
        found = await asyncio.wait_for(resolve(), MENTION_CHECK_TIMEOUT)
    except TimeoutError:                          # before OSError: TimeoutError is one
        return unresolved(wanted, "timeout")
    except ApiError as exc:                       # 503: no add-in (or no device) to ask
        return unresolved(wanted, str(exc.payload.get("error") or "revit_unreachable"))
    except OSError:                               # the connection failed while asking
        return unresolved(wanted, "revit_unreachable")
    except RevitQueryError as exc:
        _log.warning("picks not checked: the add-in could not say (%s)", exc)
        return unresolved(wanted, "revit_error")
    except Exception:  # noqa: BLE001 - the turn still runs, without the picks
        _log.error("checking picks failed", exc_info=True)
        return unresolved(wanted, "resolve_failed")
    report = {"resolved": found["resolved"],
              "not_found": [e for e in found["not_found"] if e.get("reason") != "invalid"],
              "invalid": [e for e in found["not_found"] if e.get("reason") == "invalid"],
              "unresolved": []}
    documents: dict[int, set[str]] = {}
    for pick in mentions:
        if pick.kind == "element" and pick.document_id is not None:
            documents.setdefault(pick.id, set()).add(pick.document_id)
    matched = []
    for item in report["resolved"]:
        expected = documents.get(item["id"]) if item["kind"] == "element" else None
        if expected and expected != {item.get("document_id")}:
            report["not_found"].append({"kind": "element", "id": item["id"], "reason": "document_changed"})
        else:
            matched.append(item)
    report["resolved"] = matched
    if found.get("warnings"):
        report["warnings"] = list(found["warnings"])
    return report


async def selection_page(executor, count):
    """A reference needs only the category index. Read details only for a small ID attachment."""
    large = count > MAX_MENTIONS
    page = await mention_candidates(executor, "element", source="selection",
                                    offset=count if large else 0, limit=1 if large else MAX_MENTIONS)
    if large or page.get("error") != "revit_error" or count < 2:
        return page
    # The package can discard a whole detail page when just one row is unreadable.
    # Bisect that bounded page and keep verified siblings under one deadline.
    rows = []
    pending = [(0, count // 2), (count // 2, count - count // 2)]
    try:
        async with asyncio.timeout(MENTION_CHECK_TIMEOUT):
            while pending:
                offset, size = pending.pop()
                part = await mention_candidates(executor, "element", source="selection", offset=offset, limit=size)
                if not part.get("error"):
                    rows.extend(part["items"])
                elif size > 1:
                    half = size // 2
                    pending.extend([(offset, half), (offset + half, size - half)])
    except TimeoutError:
        pass
    return {**page, "items": rows}


async def verified_selection_picks(explicit, observed):
    client = await get_revit_client()
    owner = device_selection()
    generation = owner.generation
    observed = await owner.verify(client, observed)
    if not owner.designer(observed):
        return (await check_mentions(explicit) if explicit else None), set(), None

    large = observed.count > MAX_MENTIONS
    page = await selection_page(RevitQueryExecutor(client), observed.count)
    rows = page.get("items", [])
    if any(row.get("document_id") and row["document_id"] != observed.document_id for row in rows):
        owner.last_read = 0.0
        raise ApiError(409, "selection_changed")
    eligible = {row["id"] for row in rows if row.get("document_id") == observed.document_id and not row.get("disabled")}
    explicit_ids = {m.id for m in explicit if m.kind == "element" and m.document_id in (None, observed.document_id)}
    automatic = [ChatMention(kind="element", id=i, document_id=observed.document_id) for i in sorted(eligible)
                 if i not in explicit_ids]
    reference = None
    if large or len(explicit) + len(automatic) > MAX_MENTIONS:
        categories = {f["category"]: f["count"] for f in page.get("facets", [])[:MAX_MENTIONS]}
        partial = bool(page.get("facets_partial")) or sum(categories.values()) != observed.count
        reference = selection_state.SelectionReference(**observed.model_dump(), categories=categories, categories_partial=partial)
        automatic = []
    picks = await check_mentions(explicit + automatic) if explicit or automatic else unresolved([], "")
    latest = await owner.verify(client, observed)
    if owner.generation != generation or not owner.designer(latest):
        # An assistant acquired the selection while the details were being read.
        return (await check_mentions(explicit) if explicit else None), set(), None
    if reference:
        picks["current_selection"] = reference.model_dump(exclude_defaults=True)
    else:
        selected = [row for row in picks["resolved"] if row["kind"] == "element" and row["id"] in eligible]
        omitted = Counter(row.get("reason") or "disabled" for row in rows if row.get("disabled"))
        for group in ("not_found", "invalid", "unresolved"):
            omitted.update(row.get("reason") or group for row in picks[group]
                           if row["kind"] == "element" and row["id"] in eligible)
        missing = observed.count - len(selected) - sum(omitted.values())
        if missing > 0:
            omitted[page.get("error") or "unresolved"] += missing
        picks["current_selection"] = {"count": len(selected), "document_id": observed.document_id,
                                      "categories": dict(Counter(row.get("category") or "(unknown)" for row in selected))}
        if omitted:
            picks["current_selection"]["omitted"] = dict(omitted)
    return picks, {m.id for m in automatic}, reference


async def message_picks(explicit: list[ChatMention], observed: selection_state.SelectionState | None):
    """Verify the browser observation around all model reads, before recording any provenance."""
    if not observed or not observed.count:
        return (await check_mentions(explicit) if explicit else None), set(), None
    try:
        return await verified_selection_picks(explicit, observed)
    except ApiError as exc:
        if exc.status not in (503, 504):
            raise
        reason = exc.payload["error"]
    except (OSError, RevitQueryError):
        reason = "selection_unavailable"
    picks = await check_mentions(explicit) if explicit else unresolved([], "")
    picks["current_selection"] = {"count": 0, "document_id": observed.document_id, "omitted": {reason: observed.count}}
    return picks, set(), None


def kept_tool_message(message: dict, keep: int = TOOL_RESULT_KEEP) -> dict:
    """The tool message as the session stores it: a snapshot or an element listing can
    run to hundreds of KB, and every later turn would carry it again. The turn that
    produced it still sends it in full; later turns see the head and a note."""
    content = message.get("content") or ""
    if len(content) <= keep:
        return message
    note = ELISION_NOTE.format(kept=keep, total=len(content))
    return {**message, "content": f"{content[:keep]}\n{note}"}


# -- one request: its model calls, events and llm_calls rows ---------------------------------

@dataclass
class LoopResult:
    """The last round's text and, for a JSON chat role, its parsed hand-off."""
    text: str = ""
    parsed: roles.Routing | roles.Facts | roles.Verdict | roles.Review | None = None


def limit_advice(target: ModelTarget) -> str:
    """How the output limit of ``target``'s calls can be raised - what is true for where the call
    went: an entry's own ``max_tokens``; an entry without one, or no models file, takes the host's
    default (``LLM_MAX_TOKENS``, else ``backend.llm.DEFAULT_MAX_TOKENS``); a model the browser's
    settings chose gets no entry option, only the host's default."""
    settings = get_settings()
    default = settings.llm_max_tokens or llm_client.DEFAULT_MAX_TOKENS
    if target.browser_model:
        return (f"This model was chosen by the browser's model settings, so the host's default output limit "
                f"({default}) applies to it, and only the host can raise it: with LLM_MAX_TOKENS, or with "
                f"max_tokens in an entry of the host's models file for this model, used without the browser's "
                f"model settings.")
    if target.entry is not None and target.entry_max_tokens:
        return "To raise it, set a larger max_tokens in this model's entry in the host's models file."
    if target.entry is not None:
        return (f"To raise it, set max_tokens in this model's entry in the host's models file (it sets none, so "
                f"the host's default, {default}, applies), or LLM_MAX_TOKENS on the host for every entry "
                f"without one.")
    return (f"To raise it, set LLM_MAX_TOKENS on the host (the default now is {default}), or give this model an "
            f"entry with max_tokens in the host's models file.")


class TurnLimitError(LLMError):
    """A budget or output limit with its designer-facing notice."""


class TurnBudgetError(TurnLimitError):
    """The turn stopped before dispatching another model call."""


def capture_parts(item: Capture) -> list[dict]:
    parts = [{"type": "text", "text": "Session capture " + roles.FROM_HOST + ": " + quote_marked_json(item.summary)}]
    if item.png:
        parts.append({"type": "image_url", "image_url": {"url": "data:image/png;base64," + item.png}})
    return parts


class Turn:
    """One ``/api/chat`` request: the session, its turn number, the run label, the chat mode it
    runs in, and the model calls made so far (``round`` numbers them across the roles of the
    turn, from 1). Every ``stage``, ``tool`` and ``usage`` event and every ``llm_calls`` row
    names the role and the model of the call; the turn's first ``stage`` event and every row
    name the mode too."""

    def __init__(self, session: Session, turn: int, run_label: str | None, bridge: bool,
                 profile: HarnessProfile = BUILTINS[MODE_SINGLE],
                 execution: dict | None = None, *, headers: Mapping[str, str] | None = None, designer_text: str = ""):
        self.session = session
        self.turn = turn
        self.run_label = run_label
        self.bridge = bridge
        self.profile = profile
        self.mode = profile.name
        self.started = time.monotonic()
        self.warned_roles: set[str] = set()
        self.headers = headers if headers is not None else {}
        self.designer_text = designer_text
        self.review_sent_back = False
        self.card_withheld = False
        self.warned_missing_reviewer = False
        self.routing = roles.FALLBACK_ROUTING
        self.mode_sent = False
        self.execution = execution                      # the run this turn reports, if it reports one
        self.reported_auto_receipt = False
        # The last spec card this turn sent the page: "ready" (accepted: it can be confirmed),
        # "not_ready" (errors, or reconcile not ready), None (no spec event in this turn).
        self.card: str | None = None
        self.auto: AutoRun | None = None
        self.question_tools = False
        self.capture_context = []
        self.capture_entries: list[Capture] = []
        self.image_notice: str | None = None
        self.calls_log = get_log_store()
        self.round = 0
        self.open_stages: list[tuple[str, str]] = []
        self.ran: dict[str, str] = {}                   # role -> model, in the order the roles ran

    def limit_notice(self, role: str, target: ModelTarget, exc: OutputLimitError) -> str:
        """The ``error`` event's text when ``role``'s reply used up its output limit: who and which
        model, the limit as it was sent, what of the task is still there (``limit_state``) and how
        the limit can be raised (``limit_advice``). The turn ends there: no repair call, no
        fallback."""
        if self.session.chinese:
            label = {roles.PLANNER: "规划员", roles.ANALYST: "分析员", roles.SUPERVISOR: "监督员",
                     roles.REVIEWER: "审稿员", roles.SCOUT: "侦察员", roles.LOOKER: "看图员"}.get(role, role)
            state = self.limit_state(role)
            return (f"{label}（{target.model}）已用完输出额度（{exc.param} {exc.limit}）。{state} "
                    "可调高模型配置的 max_tokens 或宿主的 LLM_MAX_TOKENS 后重试。")
        head = (f"Output limit used up: the {role} ({target.model}) spent its whole output limit ({exc.param} "
                f"{exc.limit}) before it wrote a reply or called a tool - most likely on thinking, which "
                f"counts toward the limit.")
        return f"{head} {self.limit_state(role)} {limit_advice(target)}"

    def limit_state(self, role: str) -> str:
        """What the designer still has after a used-up limit, read from what this turn did: the last
        card it sent (ready to confirm or not), the run it reports; the page keeps both as they are."""
        if self.card_withheld:
            return ("规划员已提议任务卡，但审阅未完成，因此未显示该卡。" if self.session.chinese else
                    "The planner proposed a card, but its review did not finish, so the card was not shown.")
        plan = self.session.plan
        if self.bridge and self.execution is not None and (
            self.session.pending_auto_receipt
            or (plan and plan.current and plan.auto_receipt_pending and plan.receipt is not None)
        ):
            evidence = self.execution.get("evidence_id")
            has_evidence = isinstance(evidence, str) and bool(evidence)
            if self.session.chinese:
                where = f"（证据 {evidence}）" if has_evidence else ""
                return (f"宿主已自行执行此步骤。页面按原样保留了执行结果{where}。执行报告尚未生成。"
                        "你发送下一条消息时，宿主会补上报告。该消息只用于触发报告。请等报告出现后再发送新的请求。")
            where = f" (evidence {evidence})" if has_evidence else ""
            return (f"The host ran this step itself. The page keeps the result{where} as it received it. "
                    "The report is missing. Your next message will only trigger the host's report. "
                    "Send your next request after the report appears.")
        if self.session.chinese:
            if self.execution is not None:
                return "页面保留了执行结果，可以在下一条消息中说明执行情况。"
            if self.card == "ready":
                return "本轮任务卡已保留，仍可确认并执行。"
            if self.card:
                return "本轮任务卡已保留，仍需处理待解决的问题。"
            return "本轮未生成任务卡。"
        cards = {"ready": "The spec card proposed in this turn is kept: it can still be confirmed and run; only "
                          "the text after it is missing.",
                 "not_ready": "The last spec card proposed in this turn cannot be confirmed as it stands (it has "
                              "errors, or its reconcile is not ready)."}
        card = cards.get(self.card or "", "")
        if self.execution is not None:
            evidence = self.execution.get("evidence_id")
            where = f" (evidence {evidence})" if isinstance(evidence, str) and evidence else ""
            run = f"The run you reported and its result{where} stay as the page received them."
            if role == roles.SUPERVISOR:
                # execution_roles: the confirmed spec is used up, no verdict is pending and the run
                # is not in the planner's history - nothing of it reaches the planner.
                return (f"{run} The supervisor's report on it is missing, and the planner has not been told "
                        f"of this run: say what it did in your next message.")
            if roles.SUPERVISOR in self.ran:
                # The supervisor sent the task back (its report is above) and the planner ran again.
                # Inline, the card was already run. A replay can have a new planner card.
                if self.reported_auto_receipt and (self.auto or self.card is None):
                    return f"The supervisor's report is above, and the page keeps the execution result{where}."
                new = {"ready": "the planner's new card is kept: it can still be confirmed and run.",
                       "not_ready": "the planner proposed a new card, but it cannot be confirmed as it stands (it "
                                    "has errors, or its reconcile is not ready)."}
                return f"{run} The supervisor's report is above; {new.get(self.card or '', 'the planner proposed no new card.')}"
            return f"{run} Only the report on it is missing.{' ' + card if card else ''}"
        if card:
            return card
        earlier = " Cards and results from earlier turns stay as they were." if self.session.spec else ""
        if role == roles.ANALYST:
            return (f"Your message was not passed on to the planner and nothing was proposed; send it again "
                    f"once the limit is raised.{earlier}")
        return f"No spec card was proposed in this turn.{earlier}"

    def reached_budget(self) -> tuple[str, int] | None:
        budget = self.profile.budget
        if budget.model_calls is not None and self.round >= budget.model_calls:
            return "model_calls", budget.model_calls
        if budget.seconds is not None and time.monotonic() - self.started >= budget.seconds:
            return "seconds", budget.seconds
        return None

    def check_budget(self, role: str) -> None:
        reached = self.reached_budget()
        if reached is None:
            return
        item, value = reached
        notice = (f"本轮已达到预算上限（{item} = {value}）。" if self.session.chinese
                  else f"Turn budget reached ({item} = {value}).")
        gap = "" if self.session.chinese else " "
        raise TurnBudgetError(f"{notice}{gap}{self.limit_state(role)}")

    async def escalation_target(self, role: str, normal: ModelTarget) -> ModelTarget:
        entry = self.profile.escalate.get(role)
        if entry is None:
            return normal
        try:
            target = await resolve_entry(entry)
        except LLMError:
            if role in (roles.REVIEWER, roles.SCOUT):
                raise
            target = None
        if target and target.llm.configured:
            return target
        if role not in self.warned_roles:
            label = entry if len(entry) <= SHOWN_ENTRY_MAX else "<entry not shown>"
            _log.warning("Harness profile %s: %s escalation entry %s unavailable; using the role's normal model",
                         self.mode, role, label)
            self.warned_roles.add(role)
        return normal

    def stage(self, role: str, model: str, status: str) -> str:
        if status == "start":
            self.open_stages.append((role, model))
            self.ran.pop(role, None)
            self.ran[role] = model
        else:
            self.open_stages.pop()
        payload = {"role": role, "model": model, "status": status}
        if not self.mode_sent:
            # The turn's first event with run metadata carries the mode it runs in.
            payload["mode"] = self.mode
            self.mode_sent = True
        return format_sse_event("stage", payload)

    def models_ran(self) -> str | None:
        """The interaction log's model of a turn with the roles: each role that ran and its
        model (``analyst m1, planner m2``); None when none ran."""
        return ", ".join(f"{role} {model}" for role, model in self.ran.items()) or None

    def close(self) -> list[str]:
        """``stage end`` of the stage still open, if any: every way the turn ends sends it."""
        return [self.stage(role, model, "end") for role, model in reversed(self.open_stages.copy())]

    def tool_event(self, role: str, event_id: str, name: str, args: dict, status: str, **extra) -> str:
        return format_sse_event("tool", {"id": event_id, "role": role, "name": name, "args": args,
                                         "status": status, **extra})

    async def usage(self, role: str, model: str, round_no: int, stats: CallStats, started: float) -> str:
        """The ``usage`` event of one model call; its ``llm_calls`` row is written first."""
        ms = int((time.monotonic() - started) * 1000)
        counts = stats.usage.as_dict()
        plan = self.session.plan if self.bridge else None
        step = plan.current if plan else None
        await asyncio.to_thread(self.calls_log.record_call, session_id=self.session.session_id, turn=self.turn,
                                round=round_no, role=role, model=model, usage=counts, ms=ms,
                                run_label=self.run_label, mode=self.mode,
                                plan_id=plan.id if step else None, step_id=step.id if step else None)
        return format_sse_event("usage", {"role": role, "model": model, "round": round_no, **counts, "ms": ms})

    def missing_tool(self):
        zh = self.session.chinese
        return format_sse_event("missing_tool", {
            "request": self.session.request_text or self.session.designer_message,
            "question": "没有现成的工具能完成这件事，要现在添加吗？" if zh else "No existing tool can do this. Add one now?",
            "choices": {"authoring": "去工具编写页" if zh else "Open tool authoring",
                        "remote_mcp": "用远程 MCP 让外部代理试写" if zh else "Draft with an external agent via Remote MCP",
                        "dismiss": "不添加" if zh else "Not now"},
        })

    def add_designer_message(self, text: str):
        message = {"role": "user", "content": text}
        self.session.add(message)

    def model_context(self, role: str, messages: list[dict], *, vision: bool) -> list[dict]:
        """Apply the host context to a copy. Session history contains only text."""
        context = list(messages)
        if role in (roles.REVIEWER, roles.SCOUT, roles.LOOKER):
            return context
        plan = self.session.plan if self.bridge else None
        if plan and plan.current:
            index = next(i for i in range(len(context) - 1, -1, -1) if context[i]["role"] == "user")
            data = json.dumps(plan.context(), ensure_ascii=False)
            if has_host_marker(data):
                data = quote_marked_json(plan.context())
            instruction = ("Judge only the current step. If it completes the final unfinished step, "
                           "summarize every step in the final report." if role == roles.SUPERVISOR else
                           "Use the original request, verified form answers and previous results throughout the plan.")
            context[index] = {**context[index], "content": context[index]["content"] +
                              f"\n\nPlan {roles.FROM_HOST}: {instruction}\n{data}"}
        if self.auto and role in (roles.PLANNER, roles.SUPERVISOR, ROLE):
            context[0] = dict(context[0])
            context[0]["content"] += ("\nThe host automatically runs eligible ready cards. Do not ask for a click "
                                      "unless the host requires manual confirmation. Ask whenever information is missing.")
            if role != roles.SUPERVISOR:
                context[0]["content"] += (
                    " For a value from a read in this message or a completed step in this plan, cite "
                    "result:<evidence_id>#<path> (e.g. result:ev_123#Items.0.Mid.X). Use the exact leaf "
                    "value and source tool. Designer and answer need the designer's words or form answer.")
        if vision and role == roles.PLANNER and self.capture_context:
            # Context frames are ephemeral. Anchor each at the first planner turn
            # that saw it, so later messages append to the same prefix.
            positions = {id(message): i for i, message in enumerate(messages)}
            frames = {}
            for item, parts in self.capture_context:
                index = positions.get(id(item.anchor), len(messages) - 1)
                item.anchor = messages[index]
                frames.setdefault(index, []).append({"role": "user", "content": parts})
            expanded = []
            for index, message in enumerate(context):
                expanded.append(message)
                expanded.extend(frames.get(index, ()))
            context = expanded
        return context

    async def execute_auto_card(self, event):
        if await self.auto.request.is_disconnected():
            return
        checked = asyncio.get_running_loop().create_future() if event.get("selection_reference") else None
        worker = self.auto.start(event["spec"], checked)
        if checked is not None:
            reason = await asyncio.shield(checked)
            if reason:
                yield format_sse_event("spec", {**event, "run": "confirm", "run_reason": reason})
                return
            yield format_sse_event("spec", event)
        if self.run_label is None:
            self.run_label = f"auto-{self.session.session_id}-{self.turn}"
        await asyncio.to_thread(self.calls_log.mark_auto, self.session.session_id, self.turn, self.run_label)
        self.auto.receipt = await asyncio.shield(worker)
        yield format_sse_event("execution", self.auto.receipt)

    async def check_auto_card(self, outcome, repropose):
        reason, detail = self.auto.inspect(outcome.spec_event)
        if reason == "apply_approval":
            outcome = await repropose(detail)
            if outcome.spec_event is None:
                return outcome
            reason, detail = self.auto.inspect(outcome.spec_event)
        outcome.spec_event["run"] = "confirm" if reason else "auto"
        if reason:
            outcome.spec_event["run_reason"] = reason
        if reason == "unconfirmed_interpretation" and detail:
            outcome.questions_event = detail
        return outcome

    def show_form(self, form, *, workflow_plan=None):
        self.session.pending_form = {**form, "workflow_plan_id": workflow_plan.id} if workflow_plan else form
        self.session.form_routing = roles.FALLBACK_ROUTING
        return format_sse_event("questions", form)

    def next_step_question(self, question, *, chinese, allow_skip, workflow_plan=None):
        options = [{"value": "revise", "label": "调整任务要求" if chinese else "Revise the task"},
                   {"value": "stop", "label": "结束此任务" if chinese else "End this task"}]
        if allow_skip:
            options.insert(0, {"value": "continue", "label": "跳过这一步并继续" if chinese else "Skip this step and continue"})
        elif workflow_plan and workflow_plan.current:
            options.insert(0, {"value": "next", "label": "继续工作流" if chinese else "Continue the workflow"})
        self.session.form_stop_reply = "此任务已结束。" if chinese else "This task has ended."
        form = DesignerForm(questions=[{"id": "next_step", "text": question[:500],
                                       "allow_other": True, "options": options}])
        return self.show_form(form.event(), workflow_plan=workflow_plan)

    async def workflow_step(self):
        session = self.session
        pending = session.pending_workflow
        try:
            if pending:
                pending.fresh(check_bindings=True)
                if pending.chat_input:
                    yield format_sse("请填写 " + pending.chat_input if session.chinese else "Enter " + pending.chat_input)
                    return
                form = pending.next_form(session.chinese, automatic=self.auto is not None)
                if form:
                    yield self.show_form(form)
                    return
                try:
                    session.plan = pending.plan(session)
                except ApiError as exc:
                    # A typed answer of the wrong scalar type can be corrected on the form.
                    form = pending.next_form(session.chinese, automatic=self.auto is not None)
                    if not form:
                        raise
                    yield format_sse(str(exc))
                    yield self.show_form(form)
                    return
                session.pending_workflow = None
                yield format_sse_event("plan", session.plan.event())
            outcome = await workflow_card(session)
            if self.auto and outcome.spec_event:
                outcome = await self.check_auto_card(outcome, lambda items: workflow_card(session, items))
            event = outcome.spec_event
            if event is None:
                yield format_sse(json.dumps(outcome.result, ensure_ascii=False))
                return
            self.card = "ready" if outcome.result["accepted"] else "not_ready"
            yield format_sse_event("plan", outcome.plan_event)
            if event.get("run") != "auto" or not event.get("selection_reference"):
                yield format_sse_event("spec", event)
            if outcome.questions_event:
                yield self.show_form(outcome.questions_event, workflow_plan=session.plan)
            if event.get("run") == "auto":
                async for frame in self.execute_auto_card(event):
                    yield frame
        except (ApiError, ValueError) as exc:
            yield format_sse(str(exc))
            if session.pending_workflow:
                session.pending_workflow = None
            elif session.plan and session.plan.current:
                session.plan.current.status = "failed"
                session.spec = session.plan.proposed = None
                session.auto_pause_reason = "previous_failure"
                yield format_sse_event("plan", session.plan.event())
                prompt = "接下来要怎么做？" if session.chinese else "How would you like to proceed?"
                yield self.next_step_question(prompt, chinese=session.chinese, allow_skip=True, workflow_plan=session.plan)

    def capture_events(self, *, described: bool = False):
        """Report delivery once, including when the analyst or a limit ends the turn early."""
        entries, self.capture_entries = self.capture_entries, []
        if entries:
            notice = None if described else self.image_notice
            picture_state = "described" if described else "used"
            states = {item.id: ("hidden" if item.hidden else notice or (picture_state if item.png else "summary"))
                      for item in entries}
            yield format_sse_event("capture_context", {"states": states})
            if notice:
                yield format_sse_event("image_notice", {"reason": notice})

    async def looker(self, target: ModelTarget, out: LoopResult):
        parts = [{"type": "text", "text": roles.looker_text(self.designer_text)}]
        for item in self.capture_entries:
            if not item.hidden and item.png:
                parts.extend(capture_parts(item))
        messages = [{"role": "system", "content": self.session.role_prompt(roles.LOOKER, build_role_prompt)},
                    {"role": "user", "content": parts}]
        yield self.stage(roles.LOOKER, target.model, "start")
        try:
            async for frame in self.run_role(REGISTRY[roles.LOOKER], target, messages, out):
                yield frame
            if not out.text.strip():
                _log.warning("Harness profile %s: looker returned an empty description", self.mode)
        except (TurnLimitError, OutputLimitError):
            raise
        except LLMError as exc:
            _log.warning("Harness profile %s: looker unavailable (%s)", self.mode, type(exc).__name__)
        yield self.stage(roles.LOOKER, target.model, "end")

    async def scout(self, needs: list[str], digest: str, out: LoopResult):
        stage_model = None
        try:
            target = await resolve_model(roles.SCOUT, self.headers)
            if not target.llm.configured:
                _log.warning("Harness profile %s: scout has no configured model; skipping scout", self.mode)
                return
            messages = [{"role": "system", "content": self.session.role_prompt(roles.SCOUT, build_role_prompt)},
                        {"role": "user", "content": roles.scout_message(needs, digest, self.designer_text)}]
            stage_model = target.model
            yield self.stage(roles.SCOUT, stage_model, "start")
            async for frame in self.run_role(REGISTRY[roles.SCOUT], target, messages, out, needs=needs):
                yield frame
        except (TurnLimitError, OutputLimitError):
            raise
        except LLMError as exc:
            _log.warning("Harness profile %s: scout unavailable (%s)", self.mode, type(exc).__name__)
        if stage_model is not None:
            yield self.stage(roles.SCOUT, stage_model, "end")

    async def review_card(self, outcome: ToolOutcome, out: LoopResult):
        stage_model = None
        try:
            target = await resolve_model(roles.REVIEWER, self.headers)
            if not target.llm.configured:
                if not self.warned_missing_reviewer:
                    _log.warning("Harness profile %s: reviewer has no configured model; skipping review", self.mode)
                    self.warned_missing_reviewer = True
                return
            plan = self.session.plan
            brief = self.session.request_text if self.session.role_task else ""
            if plan and plan.current:
                brief = plan.original_request
            messages = [{"role": "system", "content": self.session.role_prompt(roles.REVIEWER, build_role_prompt)},
                        {"role": "user", "content": roles.reviewer_message(
                            self.designer_text, outcome.spec_event["spec"], outcome.result["reconcile"],
                            designer_request=brief)}]
            stage_model = target.model
            yield self.stage(roles.REVIEWER, stage_model, "start")
            async for frame in self.run_role(REGISTRY[roles.REVIEWER], target, messages, out):
                yield frame
        except (TurnLimitError, OutputLimitError):
            raise
        except LLMError as exc:
            _log.warning("Harness profile %s: reviewer unavailable (%s)", self.mode, type(exc).__name__)
        if out.parsed is None:
            out.parsed = roles.Review(roles.REVIEW_PASS, "")
        if stage_model is not None:
            yield self.stage(roles.REVIEWER, stage_model, "end")

    async def loop(self, role: str, target: ModelTarget, messages: list[dict], tools: list[dict] | None, *,
                   max_rounds: int, stream: bool, keep: Callable[[dict], None] | None,
                   offered: tuple[str, ...] | None, out: LoopResult) -> AsyncGenerator[str, None]:
        """A role's model calls until it answers in text: each call streamed (its text to the page
        only when ``stream``), each tool call run and fed back, at most ``max_rounds`` rounds with
        tools and one more without. ``keep`` stores what the session keeps (the assistant turns
        and the capped tool results); ``offered`` is the role's tool subset - a call of any other
        tool is answered ``tool_not_offered`` and never run (None: the one loop, every tool).
        The last round's text ends in ``out``. ``LLMError`` and a raising tool end the turn."""
        normal_target = next_target = target

        def record_tool(reply):
            if keep is not None:
                keep(kept_tool_message(reply))
            messages.append(reply)

        def close_remaining(remaining):
            for pending in remaining:
                record_tool(tool_message(pending, {"error": "card_pending"}))

        initial_length = len(messages)
        # Keep planner capture frames byte-identical across tool rounds, including
        # when set_plan changes the host context. Its result carries the new plan.
        prefix = self.model_context(role, messages, vision=target.vision) if self.capture_context and role == roles.PLANNER else None
        for round_no in range(max_rounds + 1):
            target, next_target = next_target, normal_target
            llm = target.llm
            # The last round goes out without tools so the model has to answer in text.
            round_tools = tools if round_no < max_rounds else None
            parts: list[str] = []
            calls = None
            stats = CallStats()
            started = time.monotonic()
            if prefix is not None and target.vision == normal_target.vision:
                context = prefix + messages[initial_length:]
            else:
                context = self.model_context(role, messages, vision=target.vision)
            memory = None if role in (roles.REVIEWER, roles.SCOUT, roles.LOOKER) else self.session.provider_memory
            self.check_budget(role)
            self.round += 1
            this_round = self.round
            try:
                async for item in stream_completion(llm, context, tools=round_tools, stats=stats,
                                                    memory=memory, **target.options):
                    if isinstance(item, str):
                        parts.append(item)
                        if stream:
                            yield format_sse(item)
                    else:
                        calls = item
            except LLMError as exc:
                if stats.accepted:          # the endpoint took the call: it may have cost tokens
                    yield await self.usage(role, llm.model, this_round, stats, started)
                if isinstance(exc, OutputLimitError):
                    # The turn ends with the designer's notice: no repair call, no fallback.
                    raise TurnLimitError(self.limit_notice(role, target, exc), status=exc.status) from None
                raise
            yield await self.usage(role, llm.model, this_round, stats, started)
            content = "".join(parts)
            out.text = content
            if role == roles.LOOKER:
                return  # Only the text is used, including if the provider volunteered a tool call.
            if calls and round_tools is None:
                # Nothing was offered, so nothing runs: the round ends with the text.
                _log.warning("not run: %d tool call(s) (%s) from a round without tools "
                             "(bridge=%s, session %s)", len(calls), ", ".join(c.name for c in calls),
                             self.bridge, self.session.session_id)
                if keep is not None:
                    keep({"role": "assistant", "content": content})
                break
            if not calls:
                if self.bridge and role == roles.PLANNER and WORKBENCH_LINK in content:
                    yield self.missing_tool()
                if content and keep is not None:
                    keep(assistant_message(content))
                    if self.bridge and role == roles.PLANNER and not (self.session.plan and self.session.plan.current):
                        # A text clarification can precede the plan, including one grounded in
                        # reconcile.questions. Preserve the brief until its designer answers.
                        open_task = self.profile.base != MODE_SINGLE and self.routing.route == roles.TOOL
                        if self.card != "ready" and (open_task or self.question_tools or "?" in content or "？" in content):
                            self.session.clarification = content
                break
            assistant = assistant_message(content, calls)
            if keep is not None:
                keep(assistant)
            messages.append(assistant)
            questions = None
            stop_reply = None
            for index, call in enumerate(calls, start=1):
                before_proposal = None
                event_id = f"{self.turn}.{this_round}.{index}"     # unique in the session
                args = parse_arguments(call.arguments)
                shown_args = shown_arguments(call.arguments, args)
                yield self.tool_event(role, event_id, call.name, shown_args, "running")
                tool_started = time.monotonic()
                try:
                    if questions is not None:
                        outcome = ToolOutcome({"error": "awaiting_designer"})
                    elif offered is not None and call.name not in offered and (role == roles.SCOUT or args is not None):
                        # The scout refuses by name even with malformed arguments. Existing roles
                        # report invalid_args first for compatibility with their recorded streams.
                        outcome = ToolOutcome({"error": "tool_not_offered", "tool": call.name,
                                               "message": f"the {role} has only: {', '.join(offered)}"})
                    elif args is None:
                        outcome = ToolOutcome({"error": "invalid_args",
                                               "message": "arguments must be a JSON object"})
                    else:
                        if (call.name == PROPOSE_SPEC and role == roles.PLANNER and roles.REVIEWER in self.profile.roles
                                and not (self.session.plan and self.session.plan.current and self.session.plan.workflow)):
                            before_proposal = proposal_checkpoint(self.session)
                        outcome = await call_tool(call.name, args, self.session)
                    auto_card = bool(self.auto and outcome.spec_event is not None)
                    if auto_card:
                        def repropose(items):
                            return call_tool(call.name, {**args, "spec": {**args["spec"], "interpretations": items}},
                                             self.session)
                        outcome = await self.check_auto_card(outcome, repropose)
                    accepted = isinstance(outcome.result, dict) and outcome.result.get("accepted") is True
                    release = None
                    if before_proposal and outcome.spec_event is not None and accepted:
                        # Keep the displayed card current while the tool trace and review
                        # stream, including a budget stop or disconnected client.
                        release = proposal_checkpoint(self.session)
                        before_proposal()
                    reply = tool_message(call, outcome.result)
                    if call.name == "list_tools" and has_host_marker(reply["content"]):
                        reply["content"] = quote_marked_json(outcome.result)
                except Exception as exc:
                    # The turn fails as before; the row still closes. The browser gets the
                    # exception's type only - its text (paths, internals) goes to the log.
                    _log.error("tool %s raised in session %s", call.name, self.session.session_id,
                               exc_info=True)
                    yield self.tool_event(role, event_id, call.name, shown_args, "error",
                                          ms=int((time.monotonic() - tool_started) * 1000),
                                          error=type(exc).__name__)
                    raise
                result_text = reply["content"]
                if call.name == "reconcile" and isinstance(outcome.result, dict) and outcome.result.get("questions"):
                    self.question_tools = True
                if call.name == "missing_params" and isinstance(outcome.result, list) and outcome.result:
                    self.question_tools = True
                error = tool_error_text(outcome.result)
                closing = {"ms": int((time.monotonic() - tool_started) * 1000), "size": len(result_text),
                           "preview": result_text[:TOOL_PREVIEW]}
                if outcome.read_tool is not None:
                    closing["read"] = {"name": outcome.read_tool, "result": outcome.result}
                if error is not None:
                    closing["error"] = error
                tool_end = self.tool_event(role, event_id, call.name, shown_args, "error" if error else "ok", **closing)
                review = None
                if release:
                    plan = self.session.plan
                    step = plan.current if plan else None
                    reviewed = LoopResult()
                    self.card_withheld = True
                    try:
                        yield tool_end
                        async for frame in self.review_card(outcome, reviewed):
                            yield frame
                        if step and (plan.current is not step or plan.confirmed or plan.reporting):
                            raise LLMError("审阅任务卡期间，计划步骤已更改。" if self.session.chinese else
                                           "The plan step changed while its card was being reviewed.")
                    except BaseException:
                        record_tool(tool_message(call, {
                            "accepted": False, "error": "card_withheld",
                            "message": "This card was not shown to the designer: its review did not finish. "
                                       "Propose it again if it is still wanted.",
                        }))
                        close_remaining(calls[index:])
                        raise
                    self.card_withheld = False
                    review = reviewed.parsed
                    if (review and review.verdict == roles.REVIEW_REVISE and not self.review_sent_back
                            and round_no + 1 < max_rounds and self.reached_budget() is None):
                        self.review_sent_back = True
                        record_tool(reply)
                        close_remaining(calls[index:])
                        note = json.dumps(roles.review_note(review), ensure_ascii=False)
                        retry = {"role": "user", "content": f"{roles.REVIEW_PREFIX} {note}"}
                        if keep is not None:
                            keep(retry)
                        messages.append(retry)
                        yield format_sse_event("review", {"verdict": review.verdict, "note": review.note[:roles.TEXT_MAX],
                                                          "sent_back": True})
                        next_target = await self.escalation_target(role, normal_target)
                        auto_card = False
                        break
                    release()
                else:
                    yield tool_end
                if outcome.image_event:
                    reason = "context_disabled" if not get_settings().capture_context else "vision_unavailable" if not target.vision else None
                    yield format_sse_event("view_image", {**outcome.image_event, "context_reason": reason})
                if outcome.plan_event is not None:
                    yield format_sse_event("plan", outcome.plan_event)
                if review and (review.note or review.verdict == roles.REVIEW_REVISE):
                    event = {"verdict": review.verdict, "note": review.note[:roles.TEXT_MAX]}
                    if review.verdict == roles.REVIEW_REVISE:
                        event["sent_back"] = False
                    yield format_sse_event("review", event)
                if outcome.spec_event is not None:
                    # The page shows this card instead of any earlier one: the turn's card is the last.
                    # A refusal that sends no card (no spec event) leaves it as it was.
                    self.card = "ready" if accepted else "not_ready"
                    if outcome.spec_event.get("run") != "auto" or not outcome.spec_event.get("selection_reference"):
                        yield format_sse_event("spec", outcome.spec_event)
                # The session keeps at most the head; this turn sees all of it.
                record_tool(reply)
                if outcome.questions_event is not None:
                    questions = outcome.questions_event
                    stop_reply = outcome.stop_reply
                workflow_call = call.name == "use_workflow" and (offered is None or call.name in offered)
                revised_workflow = (call.name == "set_plan" and outcome.plan_event and self.session.plan.workflow)
                if auto_card or workflow_call or revised_workflow:
                    # Close every call ID in this assistant message before handing off.
                    close_remaining(calls[index:])
                    if outcome.spec_event and outcome.spec_event.get("run") == "auto":
                        async for frame in self.execute_auto_card(outcome.spec_event):
                            yield frame
                    if workflow_call and not questions:
                        if self.session.pending_workflow:
                            async for frame in self.workflow_step():
                                yield frame
                        else:
                            yield format_sse(outcome.result.get("message") or str(outcome.result))
                        return
                    if revised_workflow:
                        if self.session.plan.current:
                            async for frame in self.workflow_step():
                                yield frame
                        return
                    break
            if questions is not None:
                self.session.pending_form = questions
                self.session.form_routing = self.routing
                self.session.form_stop_reply = stop_reply
                if "selection" in questions:
                    self.session.pending_form = {**questions, "scope": current_scope()}
                    yield format_sse_event("ask_selection", questions)
                else:
                    yield format_sse_event("questions", questions)
                return
            if auto_card:
                return

    async def run_role(self, spec: RoleSpec, target: ModelTarget, messages: list[dict], out: LoopResult, *,
                       route: str = roles.TOOL, **parse_context) -> AsyncGenerator[str, None]:
        """Run one chat role with its tool subset. A malformed JSON hand-off gets one repair."""
        offered = spec.tools[route] if isinstance(spec.tools, Mapping) else spec.tools
        tools = roles.definitions(offered, TOOL_DEFINITIONS) if offered else None
        keep = self.session.add if spec.keeps_history else None
        rounds = self.loop(spec.name, target, messages, tools, max_rounds=spec.max_rounds,
                           stream=spec.stream, keep=keep, offered=offered or None, out=out)
        async with aclosing(rounds):
            async for frame in rounds:
                yield frame
        if spec.output == "text":
            return
        assert spec.parse is not None
        try:
            out.parsed = spec.parse(out.text, **parse_context)
            return
        except roles.RoleOutputError as exc:
            _log.info("%s reply not readable (%s): one repair call (session %s)", spec.name, exc,
                      self.session.session_id)
        messages.append({"role": "assistant", "content": out.text})
        messages.append({"role": "user", "content": roles.REPAIR_INSTRUCTION})
        target = await self.escalation_target(spec.name, target)
        async for frame in self.loop(spec.name, target, messages, None, max_rounds=0, stream=spec.stream,
                                     keep=None, offered=offered or None, out=out):
            yield frame
        try:
            out.parsed = spec.parse(out.text, **parse_context)
        except roles.RoleOutputError as exc:
            _log.warning("%s reply not readable after the repair (%s): the host falls back (session %s)",
                         spec.name, exc, self.session.session_id)
            out.parsed = None

    async def planner(self, target: ModelTarget, route: str, out: LoopResult) -> AsyncGenerator[str, None]:
        """The planner's segment: the session's conversation (the caller added its user message)
        under the planner's prompt, with the route's tools - or all planner tools on every route with
        ``ROLES_PLANNER_TOOLS=all``, every one of them offered and run."""
        session = self.session
        messages = [{"role": "system", "content": session.role_prompt(roles.PLANNER, build_role_prompt)}]
        messages.extend(session.window(HISTORY_WINDOW))
        if get_settings().roles_planner_tools == "all":
            route = roles.TOOL                    # the tool route offers the full planner tool list
        yield self.stage(roles.PLANNER, target.model, "start")
        async with aclosing(self.run_role(REGISTRY[roles.PLANNER], target, messages, out, route=route)) as frames:
            async for frame in frames:
                yield frame
        yield self.stage(roles.PLANNER, target.model, "end")


async def message_roles(run: Turn, targets: dict[str, ModelTarget], text: str, scope: str,
                        *, form_routing: roles.Routing | None = None) -> AsyncGenerator[str, None]:
    """A message with the roles: in mode ``roles_analyst`` the analyst routes it (``scope``: the
    device the request drives, whose digest it reads); chat and none end with its note, query and
    tool go on to the planner, the routing after the message. In mode ``roles`` the message goes
    straight to the planner with route tool."""
    session = run.session
    candidates = []
    scout = None
    if form_routing is not None:
        routing = form_routing
    elif run.profile.base == MODE_ROLES_ANALYST:
        analyst = targets[roles.ANALYST]
        yield run.stage(roles.ANALYST, analyst.model, "start")
        packs = await asyncio.to_thread(list_packs)
        packs.extend(list_host_functions())
        candidates = await asyncio.to_thread(workflow_catalogue)
        packs.extend(candidates)
        names = [p["name"] for p in packs if isinstance(p, dict) and isinstance(p.get("name"), str)]
        digest = await model_digest(session, scope)
        messages = [{"role": "system", "content": session.role_prompt(roles.ANALYST, build_role_prompt)},
                    {"role": "user", "content": roles.analyst_message(roles.tool_lines(packs), digest,
                                                                       session.role_task, text)}]
        out = LoopResult()
        async for frame in run.run_role(REGISTRY[roles.ANALYST], analyst, messages, out, tool_names=names):
            yield frame
        routing = out.parsed or roles.FALLBACK_ROUTING
        yield run.stage(roles.ANALYST, analyst.model, "end")
        if routing.route in roles.ANSWERED_BY_ANALYST:
            yield format_sse(roles.analyst_reply(routing))
            if routing.route == roles.NONE:
                yield run.missing_tool()
            return
        if (roles.SCOUT in run.profile.roles and out.parsed is not None and routing.facts_needed
                and not (session.plan and session.plan.current and session.plan.workflow)):
            result = LoopResult()
            async for frame in run.scout(routing.facts_needed, digest, result):
                yield frame
            if result.parsed is not None:
                scout = roles.scout_line(result.parsed)
    else:
        routing = roles.FALLBACK_ROUTING
    run.routing = routing
    # Only a tool routing opens or continues the open task (roles.next_task).
    task = roles.next_task(session.role_task, routing) if routing.route == roles.TOOL else None
    if task is not None:
        session.role_task = task
    looker = None
    if roles.LOOKER in targets:
        result = LoopResult()
        async for frame in run.looker(targets[roles.LOOKER], result):
            yield frame
        looker = roles.looker_line(result.text)
        for frame in run.capture_events(described=looker is not None):
            yield frame
    message = roles.planner_message(text, routing, session.pending_verdict, scout=scout, looker=looker)
    selected = next((w for w in candidates if w["name"] == routing.tool), None)
    if selected:
        message += f"\n\nSaved workflow candidate for use_workflow {roles.FROM_HOST}: " + roles.clip(quote_marked_json(selected), 4000)
    run.add_designer_message(message)
    session.pending_verdict = None
    out = LoopResult()
    async with aclosing(run.planner(targets[roles.PLANNER], routing.route, out)) as frames:
        async for frame in frames:
            yield frame
    if task is not None:
        task.last = out.text


async def execution_roles(run: Turn, targets: dict[str, ModelTarget], execution: dict,
                          scope: str, *, chinese: bool) -> AsyncGenerator[str, None]:
    """An execution report with the roles: the supervisor's verdict, held to the package's
    (``roles.enforce`` reads the raw result; the supervisor and the session get capped
    copies); retry runs the planner again with the supervisor's fix."""
    session = run.session
    # The open model may have changed: the analyst reads this device's model again.
    session.digests.pop(scope, None)
    session.digest_failures.pop(scope, None)
    task = session.role_task or roles.RoleTask(route=roles.TOOL)
    session.role_task = task
    plan = session.plan
    step = plan.current if plan else None
    if step:
        if execution.get("success") is not True or roles.validator_failed(execution) or roles.is_refused(execution):
            session.auto_pause_reason = "previous_failure"
        task.retries = step.retries
        step.evidence_id = execution.get("evidence_id")
        step.result = roles.step_result(execution)
        step.recorded_result = execution.get("result")
        if plan.workflow and step.tool in SELECTION_WRITERS and execution.get("success") and session.confirmed_spec:
            from revit_bridge.spec.models import TaskSpec
            params = TaskSpec.model_validate(session.confirmed_spec).execution_projection()["params"]
            session.assistant_selections[scope] = selection_record(step.tool, params, step.recorded_result)
    supervisor = targets[roles.SUPERVISOR]
    # The spec the page confirmed with this session, once: a report without one (the page did
    # not say, or the bench's fixed result) shows the last proposal as proposed, never confirmed.
    confirmed = session.confirmed_spec is not None
    spec = session.confirmed_spec if confirmed else session.spec
    if not step and session.pending_auto_receipt is None:
        session.confirmed_spec = None
    yield run.stage(roles.SUPERVISOR, supervisor.model, "start")
    messages = [{"role": "system", "content": session.role_prompt(roles.SUPERVISOR, build_role_prompt)},
                {"role": "user", "content": roles.supervisor_message(spec, execution, task.retries,
                                                                     confirmed=confirmed)}]
    out = LoopResult()
    async for frame in run.run_role(REGISTRY[roles.SUPERVISOR], supervisor, messages, out):
        yield frame
    verdict = roles.enforce(out.parsed or roles.fallback_verdict(execution, chinese=chinese),
                            execution, task.retries, chinese=chinese)
    if step:
        if isinstance(step.evidence_id, str):
            session.reported_evidence.add(step.evidence_id)
        plan.confirmed = False
        plan.reporting = False
        plan.proposed = None
        plan.token_digest = None
        plan.receipt = None
        plan.auto_receipt_pending = False
        session.confirmed_spec = None
        session.spec = None
        failed = execution.get("success") is not True or roles.validator_failed(execution) or roles.is_refused(execution)
        if plan.workflow and not failed:
            step.status = "done"
        else:
            step.status = {roles.DONE: "done", roles.RETRY: "pending", roles.ASK: "failed" if failed else "pending"}[verdict.verdict]
    if verdict.forced:
        _log.info("the supervisor's verdict became %s (%s) in session %s", verdict.verdict, verdict.forced,
                  session.session_id)
    yield run.stage(roles.SUPERVISOR, supervisor.model, "end")
    if step:
        yield format_sse_event("plan", plan.event())
    reply = verdict.reply()
    report = format_sse(reply + "\n\n" if verdict.verdict == roles.RETRY else verdict.report)
    run.reported_auto_receipt = not step and session.pending_auto_receipt is not None
    if run.reported_auto_receipt:
        # Consume at the report yield: a disconnected stream may never resume after it.
        evidence = execution.get("evidence_id")
        if isinstance(evidence, str):
            session.reported_evidence.add(evidence)
        session.pending_auto_receipt = None
        session.confirmed_spec = None
    next_step = plan.current if step and verdict.verdict == roles.DONE else None
    if verdict.verdict == roles.RETRY:
        task.retries += 1
        if step:
            step.retries = task.retries
        task.route = roles.TOOL
        session.pending_verdict = None
        session.add({"role": "user", "content": roles.retry_message(verdict, task.retries)})
    else:
        session.pending_verdict = verdict.note()
        if verdict.verdict == roles.DONE:
            session.role_task = None
            if next_step:
                session.pending_verdict = None
                session.role_task = task = roles.RoleTask(route=roles.TOOL)
                session.add_message("user", f"Continue the plan with step {next_step.id} {roles.FROM_HOST}.")
        else:
            task.last = reply
    yield report
    if verdict.verdict == roles.ASK:
        question = verdict.question or ("接下来要怎么做？" if chinese else "How would you like to proceed?")
        completed = step and plan.workflow and step.status == "done"
        yield run.next_step_question(question, chinese=chinese, allow_skip=bool(step and not completed),
                                     workflow_plan=plan if step and plan.workflow else None)
        return
    if verdict.verdict == roles.DONE and not next_step:
        return
    out = LoopResult()
    if step and plan.workflow:
        continuation = run.workflow_step()
    else:
        planner = targets[roles.PLANNER]
        if verdict.verdict == roles.RETRY:
            planner = await run.escalation_target(roles.PLANNER, planner)
        continuation = run.planner(planner, roles.TOOL, out)
    async with aclosing(continuation):
        async for frame in continuation:
            yield frame
    task.last = f"{reply}\n\n{out.text}".strip() if verdict.verdict == roles.RETRY else out.text


def selection_block(items: list[dict]) -> str:
    """Keep marked model names as JSON string literals, including normalized lookalikes."""
    def escape_marked(match: re.Match) -> str:
        literal = match.group()
        name = json.loads(literal)
        if not has_host_marker(name):
            return literal
        return quote_marked_json(name).replace("h", r"\u0068").replace("H", r"\u0048")

    return re.sub(r'"(?:\\.|[^"\\])*"', escape_marked, mention_block(items, MENTION_BLOCK_LANGUAGE))


def sketch_block(drawn: dict) -> str:
    """The package's text for the designer's sketch, a view or level name that carries a host
    marker kept as a JSON string literal, as in ``selection_block``."""
    def escape_marked(match: re.Match) -> str:
        literal = match.group()
        try:
            name = json.loads(literal)
        except ValueError:
            name = None                 # not a JSON literal (a stray backslash in a name)
        if isinstance(name, str) and not has_host_marker(name):
            return literal
        return quote_marked_json(name if isinstance(name, str) else literal[1:-1]).replace(
            "h", r"\u0068").replace("H", r"\u0048")

    # The package writes names between plain double quotes. A backslash in one would make the
    # quoted spans below ambiguous, and no view or level is found by it: it goes.
    safe = dict(drawn, view_name=str(drawn.get("view_name") or "").replace("\\", "/"),
                level=str(drawn.get("level") or "").replace("\\", "/") or None)
    return re.sub(r'"(?:\\.|[^"\\])*"', escape_marked, package_sketch.sketch_block(safe))


def no_model(target: ModelTarget, role: str) -> HTTPException:
    """400 for a role without a model. Without a models file every role is ``LLM_*`` and the
    browser's settings; with one, the browser's settings replace the planner's entry only, so a
    role on another entry needs the key variable its entry names, set on the server."""
    if target.entry is None:
        return HTTPException(400, NO_MODEL)
    models = get_models()
    if role == roles.PLANNER or (models is not None and models.roles.get(role) == models.roles.get(roles.PLANNER)):
        return HTTPException(400, NO_MODEL_FROM_FILE)
    return HTTPException(400, f"No model configured for the {role}: set, on the server, the environment variable "
                              f"the host's models file names for the {role}'s entry (api_key_env). The browser's "
                              f"model settings replace the planner's entry only.")


@router.delete("/chat/{session_id}/captures", responses=responses(403, 422))
async def clear_captures(session_id: Identifier, request: Request):
    """Release this device's session captures when the designer starts a new conversation."""
    await set_device_context(request)
    session = get_session_store().get(session_id)
    if session:
        session.captures.clear_scope(current_scope())
    return {"cleared": True}


@router.post("/chat", dependencies=[Depends(rate_limit)], response_class=StreamingResponse,
             responses={200: {"content": {"text/event-stream": {}},
                              "description": "SSE conversation. The questions event carries ask_id and "
                                             "1-4 questions with id, text, options, allow_other and multiple. "
                                             "A workflow Run form includes workflow_preview with summary and ordered steps (title, tool). "
                                             "Reply with a message and optional answers. The plan event carries "
                                             "plan_id and steps with id, title, status and optional evidence_id. "
                                             "A saved workflow adds its name as plan.workflow. The host builds its next spec from recorded results. "
                                             "A spec using an assistant-set selection includes assistant_selection with tool, count and a bounded list of ids. "
                                             "A card targeting a large current selection includes selection_reference with its count, categories, stamp and document_id. "
                                             "The mentions event reports omitted automatic picks by reason in current_selection.omitted. "
                                             "ask_selection starts a selection watch in the active page. Reply with selection_answer and mentions. "
                                             "view_image carries the capture_id, PNG, view name and dimensions. capture_context reports per-image delivery, including described when the looker supplied text for the planner. image_notice explains disabled image input. "
                                             "missing_tool offers local navigation choices. "
                                             "A new planner stage can propose the next step in the same stream."}})
async def chat(req: ChatRequest, request: Request,
               x_run_label: str | None = Header(None, description=RUN_LABEL_DOC)):
    if (req.message is None) == (req.execution is None):
        raise ApiError(422, "invalid_args", "send exactly one of message and execution")
    if req.message is not None and not req.message.strip():
        raise ApiError(422, "invalid_args", "message is empty")
    if req.answers and not (req.bridge and req.message and req.session_id):
        raise ApiError(422, "invalid_answers", "answers require a bridge message and its session")
    if req.selection_answer and not (req.bridge and req.message and req.session_id):
        raise ApiError(422, "invalid_args", "Selection answers require a bridge message and its session.")
    if req.execution is not None and not req.bridge:
        raise ApiError(422, "invalid_args", "execution feedback has no meaning without the bridge")
    if req.current_selection and not (req.bridge and req.message and not req.selection_answer and not req.answers):
        raise ApiError(422, "invalid_args", "Current selection requires a designer-typed bridge message.")
    if req.mentions and req.execution is not None:
        raise ApiError(422, "invalid_args", "mentions go with a message, not with an execution report")
    if req.mentions and not req.bridge:
        raise ApiError(422, "invalid_args", "mentions have no meaning without the bridge")
    if req.sketch and not (req.bridge and req.message and not req.answers and not req.selection_answer):
        raise ApiError(422, "invalid_args", "A sketch goes with a designer-typed bridge message.")
    if req.execution is not None:
        size = len(json.dumps(req.execution, ensure_ascii=False))
        if size > MAX_EXECUTION_CHARS:
            raise ApiError(422, "invalid_args",
                           f"execution is too large: {size} characters as JSON, at most {MAX_EXECUTION_CHARS}")
    run_label = check_run_label(x_run_label)
    if req.bridge:
        # The model's tools reach Revit through the selected device: the same header
        # checks as the bridge routes (403 on a wrong or revoked device key).
        await set_device_context(request)

    # The mode: the request's when this caller may pick it (a cloud host: an admin), else the
    # host's default; without the bridge the one loop.
    settings = get_settings()
    admin = settings.admin_token_ok(request.headers.get("x-admin-token"))
    name = settings.resolve_chat_mode(req.mode, admin) if req.bridge else MODE_SINGLE
    profile = settings.harness.profile(name)
    with_roles = profile.base != MODE_SINGLE
    targets = {}
    session = get_session_store().get_or_create(req.session_id)
    original_turn = session.turns
    if req.bridge and (session.bridge_turn.locked() or session.auto_worker is not None):
        raise ApiError(409, "turn_in_progress", "Another turn is still running in this session.")
    plan = session.plan if req.bridge else None
    step = plan.current if plan else None
    if step and plan.scope != current_scope():
        raise ApiError(422, "invalid_step", "This plan belongs to another device.")
    if step and plan.reporting:
        raise ApiError(409, "step_in_progress", "The current execution report is already being reviewed.")
    resume_message = None
    single_receipt = session.pending_auto_receipt if req.bridge else None
    if single_receipt:
        scope, receipt = single_receipt
        if scope != current_scope():
            raise ApiError(422, "invalid_step", "The pending execution belongs to another device.")
        req.execution = receipt
        req.message = None
        req.answers = None
        req.selection_answer = None
        req.mentions = []
        req.run = "confirm"
    elif step and plan.auto_receipt_pending and plan.receipt is not None and req.message and not (req.answers or req.selection_answer):
        # A stopped stream may never have delivered the receipt. A new user turn resumes
        # supervision of the completed operation, with any subsequent card left for review.
        resume_message = req.message
        req.execution = plan.receipt
        req.message = None
        req.run = "confirm"
    pending = session.pending_form
    workflow = session.pending_workflow if req.bridge else None
    if workflow and workflow.scope != current_scope():
        raise ApiError(422, "invalid_step", "This workflow belongs to another device.")
    selection = (pending or {}).get("selection")
    if req.selection_answer and (not selection or req.selection_answer != pending["ask_id"]
                                or pending["scope"] != current_scope() or not req.mentions
                                or any(m.kind != "element" or not m.document_id for m in req.mentions)):
        raise ApiError(422, "invalid_answers", "Select elements for the open question on its device.")
    verified = req.answers.verified_items(pending) if req.answers and not selection else None
    if req.answers and verified is None:
        raise ApiError(422, "invalid_answers", "answers must match this session's open form")
    form_routing = session.form_routing if verified or req.selection_answer else None
    stop_reply = (session.form_stop_reply if verified and verified[0]["value"] == "stop"
                  and not verified[0].get("other") else None)
    workflow_form = bool(pending and plan and pending.get("workflow_plan_id") == plan.id)
    decision = (verified[0]["value"] if verified and (session.form_stop_reply or workflow_form)
                and not verified[0].get("other") else None)
    revise_workflow = workflow_form and decision == "revise"
    if workflow_form and plan.scope != current_scope():
        raise ApiError(422, "invalid_step", "This workflow belongs to another device.")
    if not stop_reply:
        try:
            target = await resolve_model(ROLE, request.headers)
        except LLMError as exc:
            raise HTTPException(exc.status, str(exc)) from None
        llm = target.llm
        if not llm.configured:
            raise no_model(target, ROLE)
        targets[ROLE] = target
    sketch_text = ""
    sketch_picture = None
    if req.sketch and req.message and not single_receipt and resume_message is None:
        # Resolve the original pixels and projection level again with the host's capture frame.
        capture, drawn = await resolved_sketch(req.sketch.capture_id, req.sketch.strokes, req.sketch.level)
        sketch_text = sketch_block(drawn)
        if req.sketch.image is not None:
            try:
                png = checked_png(req.sketch.image, capture.width, capture.height)
            except ValueError as exc:
                raise ApiError(422, "invalid_args", str(exc)) from None
            sketch_picture = {"png_base64": png, "width": capture.width, "height": capture.height,
                              "view_name": capture.view_name + " - designer's sketch"}
    context_entries = session.captures.for_scope(current_scope()) if req.bridge and not stop_reply else []
    hidden = set(req.hidden_captures) if req.hidden_captures is not None else {item.id for item in context_entries if item.hidden}
    # A new sketch picture is visible for routing even while the turn can still be refused.
    has_visible_capture = sketch_picture is not None or any(item.id not in hidden for item in context_entries)
    if has_visible_capture and req.message and settings.capture_context and target.vision:
        form_routing = roles.FALLBACK_ROUTING
    if with_roles and not stop_reply:
        # The role that opens this turn: the analyst (a message, in mode roles_analyst) or the
        # supervisor (a report); the planner may follow either.
        first = (roles.SUPERVISOR if req.execution is not None
                 else roles.ANALYST if profile.base == MODE_ROLES_ANALYST and form_routing is None else None)
        if first is not None:
            try:
                targets[first] = await resolve_model(first, request.headers)
            except LLMError as exc:
                raise HTTPException(exc.status, str(exc)) from None
            if not targets[first].llm.configured:
                raise no_model(targets[first], first)
    elif not with_roles and (step or single_receipt) and req.execution is not None:
        # Single-model mode uses the same target to review this step, then to plan the next.
        targets[roles.SUPERVISOR] = target

    text = req.message if req.message is not None else execution_message(req.execution)
    if req.message and has_host_marker(text):
        text = "Designer wrote: " + quote_marked_json(text)
    if verified:
        block = {"ask_id": pending["ask_id"], "items": verified}
        serialized = json.dumps(block, ensure_ascii=False)
        if has_host_marker(serialized):
            serialized = quote_marked_json(block)
        text += f"\n\n{roles.ANSWERS_PREFIX} {serialized}"
    observed = req.current_selection if req.message else None
    picks, implicit_ids, reference = await message_picks(req.mentions or [], observed)
    if picks is not None:
        if reference:
            text += f"\n\nCurrent selection reference {roles.FROM_HOST}: " + quote_marked_json(reference.model_dump(exclude_defaults=True))
            text += "\nFor a tool that acts on the current selection, leave element parameters empty."
        elif selected := picks.get("current_selection"):
            text += f"\n\nCurrent selection {roles.FROM_HOST}: " + quote_marked_json(selected)
        if req.selection_answer:
            items = picks["resolved"]
            if (len(items) != len(req.mentions) or (selection["mode"] == "single" and len(items) != 1)
                    or any(selection.get("category") and item.get("category") != selection["category"] for item in items)):
                raise ApiError(422, "invalid_answers", "The selection changed or no longer matches the question.")
            verified = [{"id": "selection", "value": item["id"], "document_id": item["document_id"],
                         "evidence": mention_evidence("element", item["id"])} for item in items]
            text += f"\n\n{roles.ANSWERS_PREFIX} " + quote_marked_json({"ask_id": pending["ask_id"], "items": verified})
        block = selection_block(picks["resolved"])
        if not reference and any(item["kind"] == "element" for item in picks["resolved"]):
            block += ("\nFor element_ids use a comma-separated string of selected element IDs and evidence "
                      "mention:element#<id>[,<id>...] with the same IDs.")
        if block:
            text = f"{text}\n\n{block}"
    designer_text = text if req.message is not None else ""
    if sketch_text:
        text = f"{text}\n\n{sketch_text}"
    # A device read can yield. Consume the form only after preflight succeeds
    # and only if another request has not already answered that form.
    if req.bridge and req.message and session.pending_form is not pending:
        raise ApiError(422, "invalid_answers", "the form was already answered or replaced")
    if req.bridge and session.pending_workflow is not workflow:
        raise ApiError(409, "plan_changed", "The workflow changed while checking this request.")
    if req.bridge and (session.plan is not plan or (step and plan.current is not step)):
        raise ApiError(409, "plan_changed", "The plan changed while checking this request.")
    if req.bridge and (session.pending_auto_receipt is not single_receipt or session.auto_worker is not None):
        raise ApiError(409, "turn_in_progress", "The execution changed while checking this request.")
    if req.execution is not None:
        evidence = req.execution.get("evidence_id")
        if isinstance(evidence, str) and evidence in session.reported_evidence:
            raise ApiError(422, "invalid_step", "This execution report has already been used.")
        if step:
            if (session.plan is not plan or plan.current is not step or not plan.confirmed or plan.reporting
                    or plan.running or not plan.matches_report(req.execution)):
                raise ApiError(422, "invalid_step", "The report does not match this step's confirmed execution.")
            req.execution = plan.receipt
            text = execution_message(req.execution)
        if evidence:
            session.evidence_id = str(evidence)
    if req.bridge and (session.turns != original_turn or not session.bridge_turn.acquire(blocking=False)):
        raise ApiError(409, "turn_in_progress", "Another turn is still running in this session.")
    if sketch_picture is not None:
        session.captures.add(current_scope(), sketch_picture)
        # Adding can evict an older capture. Use the store's retained entries for this turn.
        context_entries = session.captures.for_scope(current_scope())
    visible_entries = [item for item in context_entries if item.id not in hidden]
    device = device_selection() if req.bridge else None
    if picks is not None:
        turn_number = original_turn + 1
        scope = current_scope()
        if "current_selection" in picks:
            session.selection_messages[scope] = (turn_number, reference)
        session.remember_picks(scope, picks["resolved"], automatic_ids=implicit_ids, turn=turn_number)
        session.forget_picks(scope, picks["not_found"])
    for item in context_entries:
        item.hidden = item.id in hidden
        if item.hidden:
            item.anchor = None
    if device:
        device.streams += 1
        device.last_read = 0.
    if step and req.execution is not None:
        plan.reporting = True
        if resume_message:
            plan.answers.append({"question": "After reconnecting", "answer": resume_message})
    changed_plan = None
    if req.bridge:
        session.designer_message = req.message if req.message and not verified else ""
    if req.bridge and req.message:
        if reference or (picks and any(item["kind"] == "element" for item in picks["resolved"])):
            session.assistant_selections.pop(current_scope(), None)
        session.direct_reads = 0
        session.read_results.clear()
        session.auto_count = 0
        if not step and not workflow and pending is None and session.clarification is None:
            session.auto_pause_reason = None
            session.assistant_selections.clear()
            session.request_text = req.message
            session.request_answers = []
            session.pending_interpretations.clear()
            session.proposed_in_request = False
        elif not step and pending is None and session.clarification:
            session.request_answers.append({"question": session.clarification, "answer": req.message})
        session.clarification = None
        if pending and (verified or req.message):
            answer = {"ask_id": pending["ask_id"], "questions": [selection["prompt"]] if selection else [q["text"] for q in pending["questions"]],
                      "answers": verified if verified else req.message}
            (plan.answers if step or revise_workflow else session.request_answers).append(answer)
        if revise_workflow:
            plan.stop()
            changed_plan = plan.event()
            session.auto_pause_reason = "workflow_changed"
            session.proposed_in_request = False
            session.spec = None
            text += (f"\n\nThe designer requested a revision. Workflow {plan.workflow.name} has ended {roles.FROM_HOST}. "
                     "Use its completed results when revising the task.\n" + quote_marked_json(plan.context()))
        elif step and decision in ("revise", "continue"):
            step.status = "skipped" if decision == "continue" else "pending"
            changed_plan = plan.event()
            if not plan.current:
                stop_reply = "计划已结束。" if prefers_chinese(request.headers.get("accept-language", "")) else "The plan has ended."
    if req.bridge:
        session.pending_form = None
        session.chinese = prefers_chinese(request.headers.get("accept-language", ""))
        session.language = ("zh" if session.chinese else "en") if request.headers.get("accept-language") else None
        session.form_routing = None
        session.form_stop_reply = None
    turn = session.next_turn()
    run = Turn(session, turn, run_label, req.bridge, profile, execution=req.execution,
               headers=request.headers, designer_text=designer_text)
    run.capture_entries = context_entries
    if visible_entries:
        run.image_notice = "context_disabled" if not settings.capture_context else "vision_unavailable" if not target.vision else None
        if not run.image_notice:
            run.capture_context = [(item, capture_parts(item)) for item in visible_entries]
    approved = None
    if session.auto_assumptions and verified and pending and pending["ask_id"] == session.auto_assumptions[0]:
        if verified[0].get("value") == "accept" and not verified[0].get("other"):
            approved = session.auto_assumptions[1]
    if req.bridge:
        session.auto_assumptions = None
    if req.bridge and req.run == "auto" and settings.auto_run and (admin or not settings.cloud):
        run.auto = AutoRun(session, request, settings, prefers_chinese(request.headers.get("accept-language", "")),
                           None if verified else req.message, approved)

    resume_workflow = bool(step and plan.workflow and req.message and (approved or decision in ("next", "continue")))
    if workflow and req.message:
        if workflow.chat_input or (pending and workflow.form_id == pending["ask_id"] and verified):
            resume_workflow = workflow.answer(verified, req.message)
            if not resume_workflow:
                session.pending_workflow = None
                stop_reply = "工作流已取消。" if session.chinese else "Workflow cancelled."
        else:
            # An unrelated message replaces an unanswered invocation/input form.
            session.pending_workflow = None
            session.request_text, session.request_answers = req.message, []

    if stop_reply:
        log_model = None
        session.role_task = None
        session.pending_verdict = None
        session.spec = None
        session.confirmed_spec = None
        session.clarification = None
        session.request_text = ""
        session.request_answers = []
        if step:
            plan.stop()
            changed_plan = plan.event()
        session.add({"role": "user", "content": text})
        session.add({"role": "assistant", "content": stop_reply})

        async def generate() -> AsyncGenerator[str, None]:
            if changed_plan:
                yield format_sse_event("plan", changed_plan)
            if picks is not None:
                yield format_sse_event("mentions", picks)
            yield format_sse(stop_reply)
            yield SSE_DONE
    elif resume_workflow:
        log_model = None
        session.add_message("user", text)
        async def generate() -> AsyncGenerator[str, None]:
            if changed_plan:
                yield format_sse_event("plan", changed_plan)
            async for frame in run.workflow_step():
                yield frame
            yield SSE_DONE
    elif with_roles or ((step or single_receipt) and req.execution is not None):
        log_model = lambda: run.models_ran() or llm.model
        scope = current_scope()                   # the device this request drives
        async def generate() -> AsyncGenerator[str, None]:
            if changed_plan:
                yield format_sse_event("plan", changed_plan)
            if req.execution is not None:
                yield format_sse_event("execution", req.execution)
            if picks is not None:
                yield format_sse_event("mentions", picks)
            segments = (message_roles(run, targets, text, scope, form_routing=form_routing) if req.execution is None
                        else execution_roles(run, targets, req.execution, scope,
                                             chinese=prefers_chinese(request.headers.get("accept-language", ""))))
            try:
                # Finish a withheld proposal's tool history before releasing the session lock.
                async with aclosing(segments):
                    async for frame in segments:
                        yield frame
            except LLMError as exc:
                for frame in run.close():
                    yield frame
                for frame in run.capture_events():
                    yield frame
                yield format_sse_event("error", {"detail": str(exc)})
                return
            except Exception:
                # The turn breaks off as the one loop's does, the open stage closed first.
                for frame in run.close():
                    yield frame
                for frame in run.capture_events():
                    yield frame
                raise
            for frame in run.capture_events():
                yield frame
            yield SSE_DONE
    else:
        log_model = llm.model
        run.add_designer_message(text)
        tools = TOOL_DEFINITIONS if req.bridge else None
        # The first turn's prompt for the whole session: the cached prefix stays the same.
        messages = [{"role": "system", "content": session.system_prompt(req.bridge, build_system_prompt)}]
        messages.extend(session.window(HISTORY_WINDOW))

        async def generate() -> AsyncGenerator[str, None]:
            if changed_plan:
                yield format_sse_event("plan", changed_plan)
            if req.execution is not None:
                yield format_sse_event("execution", req.execution)
            if picks is not None:
                yield format_sse_event("mentions", picks)
            yield run.stage(ROLE, llm.model, "start")
            try:
                async for frame in run.loop(ROLE, target, messages, tools, max_rounds=MAX_TOOL_ROUNDS, stream=True,
                                            keep=session.add, offered=None, out=LoopResult()):
                    yield frame
            except LLMError as exc:
                yield run.stage(ROLE, llm.model, "end")
                yield format_sse_event("error", {"detail": str(exc)})
                return
            except Exception:
                # Anything else ends the turn as before (the response breaks off), but the stage
                # is closed first. A generator closed by a client that went away (GeneratorExit,
                # cancellation) can send nothing more: the page marks what stayed open.
                yield run.stage(ROLE, llm.model, "end")
                raise
            yield run.stage(ROLE, llm.model, "end")
            yield SSE_DONE

    async def with_auto_reports():
        if (roles.LOOKER in profile.roles and req.message and not stop_reply and not resume_workflow
                and not (step and plan.workflow) and run.image_notice == "vision_unavailable"
                and any(item.png for item in visible_entries)):
            try:
                looker = await resolve_model(roles.LOOKER, request.headers)
                if looker.llm.configured and looker.vision:
                    targets[roles.LOOKER] = looker
            except LLMError as exc:
                _log.warning("Harness profile %s: looker unavailable (%s)", run.mode, type(exc).__name__)
        if roles.LOOKER not in targets:
            for frame in run.capture_events():
                yield frame
        async with aclosing(generate()) as frames:
            async for frame in frames:
                if frame != SSE_DONE or not run.auto or run.auto.receipt is None:
                    yield frame
                    continue
                while run.auto.receipt is not None:
                    if await request.is_disconnected():
                        return
                    receipt, run.auto.receipt = run.auto.receipt, None
                    if receipt.get("success") is not True:
                        run.auto.paused = True
                    if roles.SUPERVISOR not in targets:
                        targets[roles.SUPERVISOR] = (await resolve_model(roles.SUPERVISOR, request.headers)
                                                     if with_roles else targets[ROLE])
                    targets.setdefault(roles.PLANNER, targets[ROLE])
                    run.execution = receipt
                    try:
                        async with aclosing(execution_roles(run, targets, receipt, current_scope(), chinese=run.auto.chinese)) as report:
                            async for part in report:
                                yield part
                    except TurnBudgetError as exc:
                        for part in run.close():
                            yield part
                        yield format_sse_event("error", {"detail": str(exc)})
                        return
                yield SSE_DONE

    async def session_stream():
        try:
            async with aclosing(with_auto_reports()) as events:
                logged = log_and_stream(events, module="chat", session_id=session.session_id,
                                        client_ip=get_client_ip(request), user_agent=request.headers.get("user-agent", ""),
                                        user_input=text, model=log_model)
                async with aclosing(logged):
                    async for event in logged:
                        yield event
        finally:
            run.capture_context.clear()
            if step and req.execution is not None:
                plan.reporting = False
            if req.bridge:
                device.streams -= 1
                device.last_read = 0.
                session.bridge_turn.release()

    return StreamingResponse(
        session_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Session-Id": session.session_id},
    )
