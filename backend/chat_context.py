"""Translate browser picks and view strokes to raw harness context items."""
import asyncio

from pydantic import BaseModel, ConfigDict, Field, StrictInt
from revit_bridge.mentions import MAX_MENTIONS, mention_candidates, resolve_mentions
from revit_bridge.snapshot import RevitQueryExecutor
from revit_bridge.snapshot.query import RevitQueryError

from backend.api import bridge
from backend.api.errors import ApiError
from backend.config import get_settings
from backend.sketches import MAX_IMAGE_BYTES, checked_png

MAX_ELEMENT_IDS = 200


def images_may_leave_host() -> bool:
    return get_settings().capture_context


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


class ChatSketch(bridge.SketchStrokes):
    image: str | None = Field(default=None, max_length=4 * ((MAX_IMAGE_BYTES + 2) // 3))


async def selection_items(observed):
    client = await bridge.get_revit_client()
    owner = bridge.device_selection()
    generation = owner.generation
    current = await owner.verify(client, observed)
    if not owner.designer(current):
        return [], []
    executor = RevitQueryExecutor(client)
    if current.count > MAX_ELEMENT_IDS:
        # A bounded raw summary keeps an ordinary message usable with a large selection.
        return [], [{"type": "text", "text": f"Current selection: {current.count} elements. No IDs attached."}]
    ids = []
    for offset in range(0, current.count, MAX_MENTIONS):
        page = await mention_candidates(executor, "element", source="selection", offset=offset, limit=MAX_MENTIONS)
        if page.get("error"):
            raise ApiError(503, "selection_unavailable")
        for row in page["items"]:
            if row.get("document_id") != current.document_id:
                raise ApiError(409, "selection_changed")
            if not row.get("disabled"):
                ids.append(row["id"])
    latest = await owner.verify(client, current)
    if generation != owner.generation or not owner.designer(latest):
        raise ApiError(409, "selection_changed")
    return ids, []


async def pick_items(mentions):
    ids = []
    items = []
    if mentions:
        client = await bridge.get_revit_client()
        wanted = [{"kind": pick.kind, "id": pick.id} for pick in mentions]
        report = await resolve_mentions(RevitQueryExecutor(client), wanted)
        if report.get("not_found"):
            raise ApiError(422, "unknown_mention", "A picked item is unavailable in this document.")
        found = {(r["kind"], r["id"]): r for r in report["resolved"]}
        for pick in mentions:
            row = found.get((pick.kind, pick.id))
            if not row or (pick.document_id and row.get("document_id") != pick.document_id):
                raise ApiError(422, "unknown_mention", "Pick the item again in this document.")
            if pick.kind == "element":
                ids.append(pick.id)
            else:
                items.append(f"{pick.kind}: {row.get('label') or row.get('name') or pick.id}")
    return ids, items


async def context_items(request):
    context = []
    selection_omitted = False
    deadline = asyncio.get_running_loop().time() + 15
    try:
        async with asyncio.timeout_at(deadline):
            picked, items = await pick_items(request.mentions)
    except (OSError, RevitQueryError):
        raise ApiError(503, "selection_unavailable") from None
    selected = []
    if request.current_selection:
        try:
            async with asyncio.timeout_at(deadline):
                selected, context = await selection_items(request.current_selection)
        except ApiError as exc:
            if exc.status not in (503, 504):
                raise
            selection_omitted = True
        except (OSError, RevitQueryError):
            selection_omitted = True
    if selection_omitted:
        items.append("The current Revit selection could not be read and was omitted.")
    ids = list(dict.fromkeys([*selected, *picked]))
    if len(ids) > MAX_ELEMENT_IDS:
        raise ApiError(422, "too_many_elements", "Attach at most 200 distinct elements per turn.")
    if ids:
        context.append({"type": "elements", "ids": ids})
    if items:
        context.append({"type": "text", "text": "\n".join(items)})
    if sketch := request.sketch:
        capture, drawn = await bridge.resolved_sketch(sketch.capture_id, sketch.strokes, sketch.level)
        elevation = drawn["elevation_mm"]
        for line in drawn["lines"]:
            points = [[p["x"], p["y"], elevation] if elevation is not None else [p["x"], p["y"]]
                      for p in line["points"]]
            context.append({"type": "points", "unit": "mm", "view": drawn["view_name"], "points": points})
        if images_may_leave_host() and sketch.image is not None:
            try:
                data = checked_png(sketch.image, capture.width, capture.height)
            except ValueError as exc:
                raise ApiError(422, "invalid_args", str(exc)) from None
            context.append({"type": "image", "media_type": "image/png", "data": data})
    return context, selection_omitted
