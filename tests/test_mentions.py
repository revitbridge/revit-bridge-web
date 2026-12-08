"""The designer's picks (@level, @type, @link): GET /mentions, the chat's ``mentions`` and
their event, the picks a session keeps, and the ``unknown_mention`` check of a spec on the
model's ``propose_spec`` and on the HTTP spec routes. Every listing, check and block text is
the package's; these tests pin what the host does with them."""
from __future__ import annotations

import json
import threading
from types import SimpleNamespace

import pytest
from revit_bridge.mentions import mention_block
from revit_bridge.spec.models import TaskSpec

from tests.chat_helpers import HEADERS, events, model
from tests.fake_model import text_turn, tool_turn
from tests.fake_revit import FakeRevit, model_handler
from tests.test_api_v1 import B, WALL, spec_for
from tests.test_deploy_mode import LOCAL
from tests.test_devices import addin_reply, connect, serve

# The open model behind the fake add-in. The levels are the snapshot's (tests/fake_revit.py),
# so a spec bound to a picked level reconciles.
LEVEL_ROWS = [{"Id": 1, "Name": "L1", "ElevationMm": 0.0}, {"Id": 2, "Name": "L2", "ElevationMm": 3500.0}]
TYPE_ROWS = [
    {"FamilyTypeId": 401, "UniqueId": "u-401", "FamilyName": "Basic Wall", "TypeName": "Generic - 200mm",
     "Category": "Walls", "BuiltInCategory": "OST_Walls"},
    {"FamilyTypeId": 402, "UniqueId": "u-402", "FamilyName": "Basic Wall", "TypeName": "Exterior - Brick",
     "Category": "Walls", "BuiltInCategory": "OST_Walls"},
    {"FamilyTypeId": 451, "UniqueId": "u-451", "FamilyName": "Concrete-Rectangular-Column",
     "TypeName": "300 x 450mm", "Category": "Structural Columns", "BuiltInCategory": "OST_StructuralColumns"},
]
LINK_ROWS = [
    {"Id": 501, "Name": "Structure.rvt : 1 : location <Not Shared>", "TypeId": 500, "TypeName": "Structure.rvt",
     "Loaded": True, "DocumentTitle": "Structure", "Origin": {"X": 0.0, "Y": 0.0, "Z": 0.0}, "Rotated": False},
    {"Id": 502, "Name": "MEP.rvt : 1 : location <Not Shared>", "TypeId": 503, "TypeName": "MEP.rvt",
     "Loaded": False, "DocumentTitle": None, "Origin": None, "Rotated": False},
]
CATEGORY_ROWS = [{"Category": "OST_StructuralColumns", "DisplayName": "Structural Columns", "Count": 1},
                 {"Category": "OST_Walls", "DisplayName": "Walls", "Count": 2}]

L2 = {"kind": "level", "id": 2, "name": "L2", "label": "L2", "detail": "3500 mm", "elevation_mm": 3500.0}
GENERIC = {"kind": "type", "id": 401, "name": "Generic - 200mm", "label": "Basic Wall: Generic - 200mm",
           "detail": "Walls", "category": "OST_Walls", "family": "Basic Wall"}


def picker_handler(state: dict):
    """The add-in of a 0.9-era model: it offers list_model_items (levels, links, types,
    type_categories, by category and by ids) and answers the rest as tests/fake_revit.py does."""
    base = model_handler()

    def handler(request: dict) -> dict:
        method, rid, params = request.get("method"), request.get("id"), request.get("params") or {}
        if method == "get_bridge_capabilities":
            return FakeRevit.ok(rid, {"protocol": "1.0", "methods": [
                "list_model_items", "get_available_family_types", "send_code_to_revit"]})
        if method == "list_model_items":
            state["calls"].append(params)
            rows = {"levels": state["levels"], "links": LINK_ROWS, "types": TYPE_ROWS,
                    "type_categories": CATEGORY_ROWS}[params["kind"]]
            if params.get("category"):
                rows = [r for r in rows if r.get("BuiltInCategory") == params["category"]]
            if "ids" in params:
                rows = [r for r in rows if r.get("Id", r.get("FamilyTypeId")) in params["ids"]]
            return FakeRevit.ok(rid, {"Success": True, "Kind": params["kind"], "Items": rows, "Total": len(rows),
                                      "Truncated": False, "Warnings": [], "Error": None})
        code = params.get("code", "") if method == "send_code_to_revit" else ""
        if "new UIDocument(document).Selection.GetElementIds()" in code and "ids.Count <=" in code:
            ids = [str(row["id"]) for row in state.get("selection", [])]
            return FakeRevit.code_result(rid, {"document_id": state.get("document_id", "fake-document"),
                                               "count": len(ids), "ids": ids})
        if "return new { view, total, members, page }" in code or "int memberBudget = 100;" in code:
            rows = state.get("selection", [])
            ids = [row["id"] for row in rows]
            snap = {"view": "fake-view", "members": ids, "total": len(ids),
                    "page": [ids[i] for i in params["parameters"] if i < len(ids)]}
            return FakeRevit.code_result(rid, {**snap, "items": rows, "warnings": []})
        if "new FilteredElementCollector(document).WhereElementIsNotElementType()" in code:
            return FakeRevit.code_result(rid, {"items": state.get("model", []), "warnings": [], "complete": True,
                                               "document_id": state.get("document_id", "fake-document")})
        if "MeshTriangle" in code:
            if state.get("preview_error"):
                return FakeRevit.code_result(rid, None, success=False, error=state["preview_error"])
            found = [shape for number, shape in state.get("preview", {}).items() if f"new ElementId({number})" in code]
            return FakeRevit.code_result(rid, found[0] if found else {"found": False})
        if "bool names = true, details = true;" in code:
            rows = [r for r in state.get("elements", []) if f"new ElementId({r['id']})" in code]
            return FakeRevit.code_result(rid, {"view": "fake-view", "items": rows, "warnings": [],
                                               "document_id": state.get("document_id", "fake-document")})
        if "OfClass(typeof(Level))" in code and "return levels;" in code and "CategoryNames" not in code:
            return FakeRevit.code_result(rid, state["levels"])
        return base(request)
    return handler


@pytest.fixture
def picker(env):
    """The fake add-in above, reachable over TCP; ``state["levels"]`` can be changed."""
    state: dict = {"levels": [dict(row) for row in LEVEL_ROWS], "calls": []}
    with FakeRevit(picker_handler(state)) as fake:
        env.setenv("REVIT_BRIDGE_PORT", str(fake.port))
        state["fake"] = fake
        yield state


def pick(kind: str, item_id, label: str | None = None) -> dict:
    out = {"kind": kind, "id": item_id}
    if label is not None:
        out["label"] = label
    return out


def test_levels_are_listed_as_the_package_lists_them(picker, client):
    resp = client.get(f"{B}/mentions", params={"kind": "level"})
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"kind": "level", "total": 2, "truncated": False, "facets": [], "category_matched": [], "offset": 0, "items": [
        {"kind": "level", "id": 1, "name": "L1", "label": "L1", "detail": "0 mm"},
        {"kind": "level", "id": 2, "name": "L2", "label": "L2", "detail": "3500 mm"}]}
    # q filters (case-insensitive), limit cuts and says so.
    assert [i["id"] for i in client.get(f"{B}/mentions", params={"kind": "level", "q": "l2"}).json()["items"]] == [2]
    cut = client.get(f"{B}/mentions", params={"kind": "level", "limit": 1}).json()
    assert [i["id"] for i in cut["items"]] == [1] and cut["total"] == 2 and cut["truncated"] is True


def test_nothing_selected_searches_the_whole_model(picker, client):
    rows = [{"id": 910, "name": "Concrete 200mm", "family": "Basic Wall", "category": "OST_Walls", "shown": "Walls"},
            {"id": 911, "name": "Single-Flush", "family": "Door", "category": "OST_Doors", "shown": "Doors"}]
    picker.update(model=rows, elements=[dict(row, level="L1", length=None) for row in rows])
    page = client.get(f"{B}/mentions", params={"kind": "element"}).json()
    assert page["source"] == "model" and [i["id"] for i in page["items"]] == [910, 911] and page["total"] == 2
    assert page["items"][0]["document_id"] == "fake-document" and page["truncated"] is False
    doors = client.get(f"{B}/mentions", params={"kind": "element", "q": "door"}).json()
    assert doors["source"] == "model" and [i["id"] for i in doors["items"]] == [911]
    # A selection is offered instead of the model, also when no selected element matches.
    picker.update(selection=[dict(rows[0], level="L1", length=None)])
    selected = client.get(f"{B}/mentions", params={"kind": "element", "q": "door"}).json()
    assert selected["source"] == "selection" and selected["selected"] == 1 and selected["items"] == []
    forced = client.get(f"{B}/mentions", params={"kind": "element", "q": "door", "source": "model"}).json()
    assert forced["source"] == "model" and [i["id"] for i in forced["items"]] == [911]


def test_the_preview_is_the_package_reply(picker, client):
    shape = {"found": True, "name": "Concrete 200mm", "family": "Basic Wall", "category": "OST_Walls",
             "shown": "Walls", "size": [4000, 200, 3000], "vertices": [0, 0, 0, 4000, 0, 0, 4000, 200, 3000],
             "triangles": [0, 1, 2], "partial": False, "document_id": "fake-document"}
    picker.update(preview={910: shape})
    reply = client.get(f"{B}/mentions/preview", params={"id": 910})
    assert reply.status_code == 200, reply.text
    assert reply.json() == {"kind": "element", "id": 910, "document_id": "fake-document", "name": "Concrete 200mm",
                            "family": "Basic Wall", "category": "OST_Walls", "category_label": "Walls",
                            "shape": "mesh", "size_mm": [4000, 200, 3000], "vertices": shape["vertices"],
                            "triangles": [0, 1, 2], "partial": False, "approximate": True}
    missing = client.get(f"{B}/mentions/preview", params={"id": 999})
    assert missing.status_code == 404 and missing.json()["error"] == "not_found"
    for bad in ({}, {"id": 0}, {"id": "abc"}):
        assert client.get(f"{B}/mentions/preview", params=bad).status_code == 422
    picker.update(preview_error="Revit is busy")
    busy = client.get(f"{B}/mentions/preview", params={"id": 910})
    assert busy.status_code == 200 and busy.json() == {"error": "revit_error", "kind": "element", "id": 910,
                                                       "message": "Revit is busy"}


def test_the_preview_without_revit_is_503(client):
    reply = client.get(f"{B}/mentions/preview", params={"id": 910})
    assert reply.status_code == 503 and reply.json()["error"] == "revit_unreachable"


def test_types_come_by_category_and_the_categories_first(picker, client):
    categories = client.get(f"{B}/mentions", params={"kind": "type"}).json()
    assert categories["kind"] == "type" and categories["total"] == 2
    assert [(i["kind"], i["id"], i["label"]) for i in categories["items"]] == [
        ("category", "OST_StructuralColumns", "Structural Columns"), ("category", "OST_Walls", "Walls")]
    walls = client.get(f"{B}/mentions", params={"kind": "type", "category": "OST_Walls"}).json()
    assert walls["items"] == [
        GENERIC,
        {"kind": "type", "id": 402, "name": "Exterior - Brick", "label": "Basic Wall: Exterior - Brick",
         "detail": "Walls", "category": "OST_Walls", "family": "Basic Wall"}]
    brick = client.get(f"{B}/mentions", params={"kind": "type", "category": "OST_Walls", "q": "brick"}).json()
    assert [i["id"] for i in brick["items"]] == [402]
    assert {"kind": "types", "category": "OST_Walls"} in picker["calls"]


def test_a_link_that_is_not_loaded_is_listed_but_not_selectable(picker, client):
    links = client.get(f"{B}/mentions", params={"kind": "link"}).json()
    loaded, unloaded = links["items"]
    assert loaded == {"kind": "link", "id": 501, "name": LINK_ROWS[0]["Name"], "label": "Structure.rvt",
                      "detail": "Structure"}
    assert unloaded["id"] == 502 and unloaded["disabled"] is True and unloaded["reason"] == "not_loaded"


@pytest.mark.parametrize("params, error", [
    ({"kind": "view"}, "unknown_kind"),
    ({"kind": "type", "category": "Walls"}, "invalid_args"),
    ({"kind": "type", "category": "OST_Walls; drop"}, "invalid_args"),
    ({"kind": "level", "category": "OST_Walls"}, "invalid_args"),
    ({}, "invalid_args"),                               # kind is required
    ({"kind": "level", "limit": "lots"}, "invalid_args"),
])
def test_a_kind_or_category_the_package_refuses_is_422(picker, client, params, error):
    resp = client.get(f"{B}/mentions", params=params)
    assert resp.status_code == 422 and resp.json()["error"] == error, resp.text
    if error == "unknown_kind":
        assert resp.json()["kinds"] == ["level", "type", "link", "element"]


def test_no_revit_is_503(client):
    resp = client.get(f"{B}/mentions", params={"kind": "level"})
    assert resp.status_code == 503
    assert resp.json()["error"] == "revit_unreachable" and resp.json()["kind"] == "level"


def test_the_route_is_in_the_contract(client):
    operation = client.get("/openapi.json").json()["paths"][f"{B}/mentions"]["get"]
    assert {"403", "422", "500", "503"} <= set(operation["responses"])
    assert [p["name"] for p in operation["parameters"]] == ["kind", "category", "q", "limit", "offset", "source"]


def test_a_cloud_host_applies_the_device_rules(client, device):
    """The same as /query: a wrong device key is 403, a device without its add-in 503, and a
    connected device answers the listing over its socket."""
    headers, device_id, token = device
    wrong = client.get(f"{B}/mentions", params={"kind": "level"},
                       headers={"X-Device-Id": device_id, "X-Device-Key": "wrong"})
    assert wrong.status_code == 403 and wrong.json()["error"] == "invalid_device_key"
    absent = client.get(f"{B}/mentions", params={"kind": "level"}, headers=headers)
    assert absent.status_code == 503 and absent.json()["error"] == "revit_unreachable"

    outcome: dict = {}
    with connect(client, device_id, token) as ws:
        thread = threading.Thread(target=lambda: outcome.update(
            resp=client.get(f"{B}/mentions", params={"kind": "level"}, headers=headers)))
        thread.start()
        seen = serve(ws, 1, lambda r: addin_reply(r, LEVEL_ROWS))
        thread.join(timeout=10)
    assert seen[0]["method"] == "send_code_to_revit" and "return levels;" in seen[0]["params"]["code"]
    assert outcome["resp"].status_code == 200 and [i["name"] for i in outcome["resp"].json()["items"]] == ["L1", "L2"]


def test_a_local_host_serves_the_listing(local_env, make_client, picker):
    with make_client(**LOCAL) as client:
        resp = client.get(f"{B}/mentions", params={"kind": "level"})
    assert resp.status_code == 200 and resp.json()["total"] == 2


# -- the chat's mentions ------------------------------------------------------------------

def test_picks_and_current_selection_become_raw_context(local_env, make_client, picker, model):
    from tests.test_chat import start
    from tests.test_deploy_mode import LOCAL
    from tests.test_selection_capture import select_one
    select_one(picker)
    local_env.setenv("ALLOW_BROWSER_KEYS", "on")
    with make_client(**LOCAL) as client:
        state = client.get(B + "/selection-state").json()
        picks = [{"kind": "element", "id": 93, "document_id": "fake-document"}, pick("level", LEVEL_ROWS[0]["Id"])]
        for body in ({"mentions": picks}, {"current_selection": state}):
            model.turns.append(text_turn("Checked"))
            _, frames = start(client, "Inspect these", **body)
            assert events(frames, "context")
            messages = str(model.requests[-1]["messages"])
            assert "harness element read" in messages and "93" in messages
        count = len(model.requests)
        refused = client.post("/api/chat", headers=HEADERS, json={"message": "Inspect", "mentions": [pick("element", 99999)]})
        assert refused.status_code == 422 and len(model.requests) == count
