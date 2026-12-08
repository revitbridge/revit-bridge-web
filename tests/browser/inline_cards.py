"""Run with python tests/browser/inline_cards.py after npm run build.

Uses Playwright Chromium in an isolated context. All HTTP requests are served
by the fixture, including the built frontend. No running host or model needed.
"""
import json
from pathlib import Path
from urllib.parse import urlparse

from playwright.sync_api import expect, sync_playwright


DIST = Path(__file__).resolve().parents[2] / "frontend" / "dist"
READY = {"ready": True, "questions": [], "conflicts": [], "interpretations_required": []}
OPTIONS = [{"label": "L1", "value": 1}, {"label": "L2", "value": 2}]
FORM = {"ask_id": "ask", "questions": [
    {"id": "base", "text": "Base level?", "options": OPTIONS},
    {"id": "levels", "text": "Other levels?", "options": OPTIONS, "multiple": True, "allow_other": True},
]}


def event(name, payload):
    return f"event: {name}\ndata: {json.dumps(payload)}\n\n"


def card(name):
    spec = {"task": name, "action": {"kind": "run_tool", "tool": "create_wall"}, "parameters": [
        {"name": "type_name", "value": "Basic Wall", "source": "designer", "evidence": "Basic Wall"}],
        "interpretations": [], "snapshot_fingerprint": "sample"}
    return event("spec", {"spec": spec, "card": name, "errors": [], "reconcile": READY})


def check(page):
    decisions, messages, errors = [], [], []
    reject_first_answer = True
    page.on("pageerror", lambda error: errors.append(str(error)))

    def route_request(route):
        nonlocal reject_first_answer
        path = urlparse(route.request.url).path
        if path == "/config.json":
            route.fulfill(json={"features": {"mode": "local", "serverModel": True}})
        elif path == "/api/chat":
            body = route.request.post_data_json
            if body.get("answers") and reject_first_answer:
                reject_first_answer = False
                route.fulfill(status=400, json={"detail": "Select the device and try again"})
                return
            messages.append(body)
            message = body.get("message")
            if message in ("Ask", "Ask again"):
                reply = event("questions", FORM)
            elif message == "Evening":
                reply = 'data: "Understood."\n\n'
            elif message == "Revise":
                reply = card("Revised wall")
            elif message == "Agree":
                reply = 'data: "Please confirm the card."\n\n'
            else:
                reply = card("Original wall")
            route.fulfill(content_type="text/event-stream", headers={"X-Session-Id": "browser-test"},
                          body=reply + "event: done\ndata: [DONE]\n\n")
        elif path == "/api/chat/browser-test/approval":
            decision = route.request.post_data_json
            decisions.append(decision)
            reply = event("execution", {"success": True, "tool": "create_wall", "evidence_id": "example"})
            route.fulfill(content_type="text/event-stream", headers={"X-Session-Id": "browser-test"},
                          body=reply + 'data: "Done."\n\nevent: done\ndata: [DONE]\n\n')
        elif path.endswith("/snapshot"):
            route.fulfill(status=503, json={"error": "revit_unreachable"})
        elif path.endswith(("/tools", "/host-functions")):
            route.fulfill(json=[])
        elif path.startswith("/api/"):
            route.fulfill(json={})
        else:
            file = DIST / (path.lstrip("/") or "index.html")
            if file.is_file() and DIST in file.resolve().parents:
                route.fulfill(path=file)
            else:
                route.abort()

    page.route("**/*", route_request)
    page.add_init_script("localStorage.setItem('rb_language', 'en')")
    page.goto("https://inline.test/")

    def say(text):
        box = page.get_by_role("combobox", name="Message")
        box.fill(text)
        box.press("Enter")

    say("Ask")
    form = page.locator(".chat-bubble.assistant form").last
    submit = form.get_by_role("button", name="Continue")
    expect(submit).to_be_disabled()
    form.get_by_role("radio", name="L1").focus()
    page.keyboard.press("Space")
    expect(submit).to_be_disabled()
    form.get_by_role("checkbox", name="L2").check()
    form.get_by_role("checkbox", name="Other").check()
    expect(submit).to_be_disabled()
    form.get_by_role("textbox").fill("Mezzanine")
    submit.focus()
    page.keyboard.press("Enter")
    expect(page.get_by_text("Select the device and try again", exact=False)).to_be_visible()
    expect(submit).to_be_enabled()
    submit.click()
    active = page.locator('.spec-card').last
    expect(active).to_contain_text("Original wall")
    assert messages[-1]["answers"] == {"ask_id": "ask", "items": [
        {"id": "base", **OPTIONS[0]}, {"id": "levels", **OPTIONS[1]},
        {"id": "levels", "label": "Mezzanine", "value": "Mezzanine"}]}
    assert "1. Base level?" in messages[-1]["message"]
    say("Revise")
    expect(active).to_contain_text("Revised wall")
    expect(page.get_by_role("button", name="Confirm", exact=True)).to_have_count(1)
    say("Agree")
    expect(page.get_by_text("Please confirm the card.", exact=True)).to_be_visible()
    assert not decisions
    active.get_by_role("button", name="Confirm", exact=True).click()
    expect(page.get_by_text("Done.", exact=True)).to_be_visible()
    expect(page.get_by_text("example", exact=True)).to_be_visible()
    assert decisions == [{"decision": "approve"}]
    say("Ask again")
    expect(form.get_by_role("button", name="Continue")).to_be_visible()
    say("Evening")
    expect(form.locator("..")).to_contain_text("Answered in chat")
    assert "answers" not in messages[-1]
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    for node in page.locator(".chat-scroll, .spec-card, .inline-form").all():
        assert node.evaluate("el => el.scrollWidth <= el.clientWidth + 1"), node.get_attribute("class")
    assert not errors, errors


if __name__ == "__main__":
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        for width in (360, 1100):
            context = browser.new_context(locale="en-US", viewport={"width": width, "height": 800})
            check(context.new_page())
            context.close()
            print(f"Inline forms, card replacement, approval and keyboard checks passed at {width}px.")
        browser.close()
