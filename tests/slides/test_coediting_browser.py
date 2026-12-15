"""Coediting races on the pinned widget bridge and the real Slides store.

Hold the browser's actual requests to control order. No sleep, fake revision,
or wall-clock assumption decides when to type the second edit.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
import re
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from test_editor_browser import (
    ROUTE, editor_page, launch_editor_browser, slide_text,
    slide_upload_receipts as slide_upload_receipts,
    slides_host as slides_host, update,
)


@pytest.fixture(scope="module", params=["chromium", "webkit"])
def coediting_browser(request, tmp_path_factory):
    if not os.environ.get("OUROBOROS_THEME_CORE_ROOT"):
        pytest.skip("set OUROBOROS_THEME_CORE_ROOT to exercise the pinned ESM widget bridge")
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        browser = launch_editor_browser(pw, request.param, tmp_path_factory.mktemp("slides-browser"))
        try:
            yield browser
        finally:
            browser.close()


@contextmanager
def open_editor(browser, url, **context_options):
    page = editor_page(browser, url, **context_options)
    page_errors = []
    page.on("pageerror", lambda error: page_errors.append(str(error)))
    try:
        page.goto(url)
        page.wait_for_function("typeof window.disposeSlides === 'function'")
        yield page, page.frame_locator("#mount iframe")
        page.evaluate("window.disposeSlides()")
        assert not page_errors, page_errors
    finally:
        page.context.close()


def create_deck(tool, title, *elements):
    result = tool("create", title=title, slides=[{"elements": list(slide)} for slide in elements])
    assert result["ok"], result
    return result["document_id"], result["created"]


def document(page, url, deck_id):
    response = page.request.get(f"{url}{ROUTE}document", params={"document_id": deck_id})
    result = response.json()
    assert response.ok and result["ok"], result
    return result["document"]


def object_on_stage(frame, element_id):
    return frame.locator(f'[data-surface="stage"] [data-element-id="{element_id}"]')


def post_observations(page, url):
    writes = []
    page.on("request", lambda request: writes.append((urlsplit(request.url).path, request.post_data_buffer))
            if request.method == "POST" and request.url.startswith(url + ROUTE) else None)
    return writes


def patch_writes(writes):
    return [json.loads(body) for route, body in writes if route == ROUTE + "patch"]


def edit_at(box, start, end=None):
    box.focus()
    box.evaluate("(el, range) => el.setSelectionRange(...range)", [start, start if end is None else end])


def file_menu(frame):
    frame.get_by_text("File", exact=True).click()


def hold_once(page, target):
    routes = []

    def hold(route):
        routes.append(route)

    page.route(target, hold, times=1)
    return routes


def lose_post_reply(page, target):
    committed = []

    def deliver_and_disconnect(route):
        # Send this exact POST to the real handler. Lose only its browser reply.
        try:
            response = route.fetch(max_redirects=0)
            committed.append((response.status, response.json()))
        finally:
            route.abort()

    page.route(target, deliver_and_disconnect, times=1)
    return committed


def test_create_from_empty_library_retries_identical_request(slides_host, coediting_browser):
    from playwright.sync_api import expect

    url, _ = slides_host
    title = "Harbor at first light"
    create_url = f"{url}{ROUTE}create"
    with open_editor(coediting_browser, url) as (page, frame):
        expect(frame.get_by_role("heading", name="Make a deck together", exact=True)).to_be_visible()
        assert page.request.get(f"{url}{ROUTE}session").json()["documents"] == []
        writes = post_observations(page, url)
        committed = lose_post_reply(page, create_url)
        frame.get_by_role("button", name="New presentation", exact=True).click()
        dialog = frame.get_by_role("dialog", name="New presentation", exact=True)
        field = dialog.get_by_label("Title", exact=True)
        field.fill(title)
        create = dialog.get_by_role("button", name="Create presentation", exact=True)
        create.click()
        expect(dialog).to_contain_text("Creation was not confirmed")
        expect(field).to_have_value(title)
        assert field.evaluate("el => el.readOnly")
        [(status, first)] = committed
        assert status == 200 and first["ok"] and not first["replayed"] and first["revision"] == 1, first
        deck = first["document_id"]
        [first_slide] = document(page, url, deck)["slides"]

        with page.expect_response(create_url) as retry:
            create.click()
        repeat = retry.value.json()
        assert retry.value.ok and repeat["replayed"] and repeat["document_id"] == deck, repeat
        assert repeat["revision"] == 1 and repeat["created"] == first["created"], repeat
        assert len(writes) == 2 and writes[0] == writes[1], writes
        request = json.loads(writes[0][1])
        assert request["request_id"] and request["title"] == title
        [only_deck] = page.request.get(f"{url}{ROUTE}session").json()["documents"]
        assert only_deck["id"] == deck
        expect(dialog).to_be_hidden()
        expect(frame.get_by_role("heading", name=title, exact=True)).to_be_visible()
        expect(frame.locator("button[data-slide-id]")).to_have_count(1)
        expect(frame.locator("button[data-slide-id]")).to_have_attribute("data-slide-id", first_slide["id"])
        with page.expect_response(f"{url}{ROUTE}patch") as edited:
            frame.get_by_role("button", name="Shape", exact=True).click()
        assert edited.value.ok and edited.value.json()["revision"] == 2, edited.value.text()
        expect(frame.locator(".sl-save-state")).to_have_text("Saved")
        current = document(page, url, deck)
        assert [slide["id"] for slide in current["slides"]] == [first_slide["id"]]
        [shape] = current["slides"][0]["elements"]
        expect(object_on_stage(frame, shape["id"])).to_be_visible()
        frame.get_by_role("button", name="All presentations").click()
        expect(frame.locator(".sl-deck-row")).to_have_count(1)
        expect(frame.get_by_role("button", name=f"Open {title}", exact=True)).to_be_visible()


def test_bundle_import_does_not_leave_the_old_deck_editable_during_open(slides_host, coediting_browser):
    from playwright.sync_api import expect

    url, tool = slides_host
    a, _ = create_deck(tool, "Deck A", [slide_text("Only in A")])
    b, [slide] = create_deck(tool, "Deck B", [slide_text("Only in B")])
    with open_editor(coediting_browser, url) as (page, frame):
        def open_library_deck(title):
            frame.get_by_role("button", name=f"Open {title}", exact=True).click()
            expect(frame.get_by_role("heading", name=title, exact=True)).to_be_visible()

        open_library_deck("Deck B")
        agent = tool("patch", document_id=b, expected_revision=1, request_id="agent-note",
                     ops=[{"op": "add_comment", "slide_id": slide["slide_id"], "text": "Source agent note"}])
        assert agent["ok"], agent
        owner = page.request.post(f"{url}{ROUTE}patch", data={
            "document_id": b, "expected_revision": 2, "request_id": "owner-note",
            "ops": [{"op": "add_comment", "manual": True, "slide_id": slide["slide_id"], "text": "Source owner note"}],
        })
        assert owner.ok and owner.json()["revision"] == 3, owner.text()
        file_menu(frame)
        frame.get_by_role("button", name="Download Slides file…", exact=True).click()
        with page.expect_download() as portable:
            frame.get_by_role("dialog").get_by_role("button", name="Download Slides file", exact=True).click()
        bundle = portable.value.path().read_bytes()
        frame.get_by_role("button", name="All presentations").click()
        open_library_deck("Deck A")
        before = {deck: document(page, url, deck) for deck in (a, b)}
        writes = post_observations(page, url)
        upload = f"{url}{ROUTE}upload?purpose=bundle"

        def new_deck_read(url):
            parts = urlsplit(url)
            return (parts.path == ROUTE + "document" and
                    any(deck not in before for deck in parse_qs(parts.query).get("document_id", [])))

        held_reads = hold_once(page, new_deck_read)
        file_menu(frame)
        with page.expect_file_chooser() as chosen:
            frame.get_by_role("button", name="Import file…", exact=True).click()
        # A delayed file selection can arrive with a confirmation for the old
        # deck still open. It must not follow the user into the new copy.
        file_menu(frame)
        frame.get_by_role("button", name="Delete presentation…", exact=True).click()
        old_confirmation = frame.get_by_role("dialog", name="Delete this presentation?", exact=True)
        expect(old_confirmation).to_contain_text("Deck A")
        with page.expect_response(upload) as applied, page.expect_request(lambda request: new_deck_read(request.url)):
            chosen.value.set_files({"name": "deck-b.slides.json", "mimeType": "application/json", "buffer": bundle})
        created = applied.value.json()
        copy = created["document_id"]
        assert applied.value.ok and created["revision"] == 1 and copy not in before, created

        # Never use force-click: a hidden or disabled old control is a valid
        # protection. The later assertion witnesses that a usable deck opens.
        expect(old_confirmation).to_be_hidden()
        menu = frame.get_by_text("File", exact=True)
        if menu.is_visible():
            file_menu(frame)
        for name in ("Delete presentation…", "Shape", "All presentations"):
            control = frame.get_by_role("button", name=name, exact=True)
            assert not control.is_visible() or control.is_disabled(), f"{name} actionable while another deck is opening"
        assert [route for route, _ in writes] == [ROUTE + "upload"], writes
        [readback] = held_reads
        readback.continue_()
        expect(frame.get_by_role("heading", name="Deck B", exact=True)).to_be_visible()
        expect(frame.locator('[data-surface="stage"] .sl-text-runs')).to_have_text("Only in B")
        expect(frame.locator("details.sl-file[open]")).to_have_count(0)
        expect(frame.get_by_role("button", name="Undo", exact=True)).to_be_disabled()
        frame.get_by_role("tab", name="Notes (2)", exact=True).click()
        expect(frame.get_by_role("article").filter(has_text="Source owner note")).to_contain_text("Imported owner")
        expect(frame.get_by_role("article").filter(has_text="Source agent note")).to_contain_text("Imported agent")
        copied = document(page, url, copy)
        assert copied["revision"] == 1 and copied["slides"][0]["id"] != slide["slide_id"]
        assert {note["author"]: note["text"] for note in copied["comments"]} == {
            "owner": "Source owner note", "agent": "Source agent note",
        }
        assert all(note["imported"] and note["slide_id"] == copied["slides"][0]["id"] for note in copied["comments"])
        assert {note["id"] for note in copied["comments"]}.isdisjoint(note["id"] for note in before[b]["comments"])
        assert {deck: document(page, url, deck) for deck in before} == before


@pytest.mark.parametrize("failure", ["busy", "deleted-after-a", "deleted-with-b"])
def test_write_readback_distinguishes_saved_queued_and_deleted(slides_host, coediting_browser, failure):
    from playwright.sync_api import expect

    url, tool = slides_host
    deck, [slide] = create_deck(tool, "Save readback", [slide_text("Harbor")])
    with open_editor(coediting_browser, url) as (page, frame):
        obj = object_on_stage(frame, slide["element_ids"][0])
        obj.dblclick()
        text = frame.get_by_label("Slide text", exact=True)
        expect(text).to_have_value("Harbor")
        saved = frame.locator(".sl-save-state")
        doc_url = f"{url}{ROUTE}document?document_id={deck}"
        patch_url = f"{url}{ROUTE}patch"
        writes = post_observations(page, url)
        held_reads = hold_once(page, doc_url)
        edit_at(text, len("Harbor"))
        with page.expect_response(patch_url) as first, page.expect_request(doc_url):
            page.keyboard.insert_text(" at sunrise")
        assert first.value.ok and first.value.json()["revision"] == 2
        assert document(page, url, deck)["slides"][0]["elements"][0]["runs"] == [{"text": "Harbor at sunrise"}]
        queued = failure != "deleted-after-a"
        if queued:
            page.keyboard.insert_text(" on Tuesday")
            expect(text).to_have_value("Harbor at sunrise on Tuesday")
        [readback] = held_reads
        if failure.startswith("deleted"):
            deleted = page.request.post(f"{url}{ROUTE}delete", data={
                "document_id": deck, "expected_revision": 2, "request_id": "delete-in-another-window",
            })
            assert deleted.ok and deleted.json()["deleted"], deleted.text()
            with page.expect_response(doc_url) as missing:
                readback.continue_()
            assert missing.value.status == 404 and missing.value.json()["code"] == "not_found"
            expect(saved).to_have_text("Unsaved" if queued else "Unavailable")
            expect(frame.get_by_text("This presentation is no longer available.", exact=True)).to_be_visible()
            if queued:
                frame.get_by_role("button", name="Review changes", exact=True).click()
                review = frame.get_by_role("dialog", name="Review changes", exact=True)
                draft = review.get_by_label("Your unsaved changes", exact=True)
                expect(draft).to_have_value("Edit text\nText: Harbor at sunrise on Tuesday")
                assert draft.evaluate("el => el.readOnly")
                expect(review.get_by_role("button", name="Apply my edits", exact=True)).to_have_count(0)
                review.get_by_role("button", name="Back to presentations", exact=True).click()
            else:
                frame.get_by_role("button", name="Back to presentations", exact=True).click()
            expect(frame.get_by_role("heading", name="Presentations", exact=True)).to_be_visible()
            expect(frame.get_by_role("button", name="Open Save readback", exact=True)).to_have_count(0)
            assert [write[0] for write in writes] == [ROUTE + "patch"], writes
            return
        readback.fulfill(status=503, json={"ok": False, "code": "store_busy", "message": "Fixture read not available"})
        expect(saved).to_have_text("Unsaved")
        expect(text).to_have_value("Harbor at sunrise on Tuesday")
        assert len(patch_writes(writes)) == 1
        with page.expect_response(patch_url) as second:
            frame.get_by_role("button", name="Retry save", exact=True).click()
        assert second.value.ok and second.value.json()["revision"] == 3
        expect(saved).to_have_text("Saved")
        a, b = patch_writes(writes)
        assert [a["expected_revision"], b["expected_revision"]] == [1, 2]
        assert a["request_id"] != b["request_id"]
        assert [w["ops"][0]["set"]["runs"] for w in (a, b)] == [
            [{"text": "Harbor at sunrise"}], [{"text": "Harbor at sunrise on Tuesday"}],
        ]
        stored = document(page, url, deck)
        assert stored["revision"] == 3
        assert stored["slides"][0]["elements"][0]["runs"] == b["ops"][0]["set"]["runs"]


@pytest.mark.parametrize("held_method", ["GET", "POST"])
def test_dispose_flushes_behind_confirmed_write_only(slides_host, coediting_browser, held_method):
    from playwright.sync_api import expect

    url, tool = slides_host
    deck, [slide] = create_deck(tool, "Save on close", [slide_text("Harbor")])
    with open_editor(coediting_browser, url) as (page, frame):
        object_on_stage(frame, slide["element_ids"][0]).dblclick()
        text = frame.get_by_label("Slide text", exact=True)
        edit_at(text, len("Harbor"))
        patch_url = f"{url}{ROUTE}patch"
        read_url = f"{url}{ROUTE}document?document_id={deck}"
        held_url = read_url if held_method == "GET" else patch_url
        writes = post_observations(page, url)
        held = hold_once(page, held_url)
        if held_method == "GET":
            with page.expect_response(patch_url) as first, page.expect_request(held_url):
                page.keyboard.insert_text(" at sunrise")
            assert first.value.json()["revision"] == 2
        else:
            with page.expect_request(held_url):
                page.keyboard.insert_text(" at sunrise")
        page.keyboard.insert_text(" on Tuesday")
        expect(text).to_have_value("Harbor at sunrise on Tuesday")
        assert len(held) == 1 and held[0].request.method == held_method
        assert len(patch_writes(writes)) == 1, writes

        page.evaluate("window.disposeSlides()")  # The held request never gets a response.
        expect(page.locator("#mount iframe")).to_have_count(0)
        held[0].abort()  # Release Playwright's interception without sending the held request.
        stored = document(page, url, deck)
        patches = patch_writes(writes)
        if held_method == "GET":
            assert stored["revision"] == 3 and len(patches) == 2, (stored, writes)
            assert [patch["expected_revision"] for patch in patches] == [1, 2]
            assert patches[0]["request_id"] != patches[1]["request_id"]
            expected = "Harbor at sunrise on Tuesday"
        else:
            assert stored["revision"] == 1 and len(patches) == 1, (stored, writes)
            expected = "Harbor"
        assert stored["slides"][0]["elements"][0]["runs"] == [{"text": expected}]


def test_retry_after_real_commit_reuses_exactly_the_lost_note_request(slides_host, coediting_browser):
    from playwright.sync_api import expect

    url, tool = slides_host
    deck, [slide] = create_deck(tool, "Lost note reply", [slide_text("Harbor")])
    with open_editor(coediting_browser, url) as (page, frame):
        object_on_stage(frame, slide["element_ids"][0]).click()
        frame.get_by_role("tab", name="Notes", exact=True).click()
        draft = frame.get_by_label("Note", exact=True)
        draft.fill("Leave room for a caption")
        patch_url = f"{url}{ROUTE}patch"
        writes = post_observations(page, url)
        committed = lose_post_reply(page, patch_url)
        frame.get_by_role("button", name="Post note", exact=True).click()
        retry = frame.get_by_role("button", name="Retry save", exact=True)
        expect(retry).to_be_visible()
        expect(draft).to_have_value("Leave room for a caption")
        [(status, first)] = committed
        assert status == 200 and first["ok"] and first["revision"] == 2 and not first["replayed"], first
        before_retry = document(page, url, deck)
        assert [row["id"] for row in before_retry["comments"]] == first["comment_ids"]
        with page.expect_response(patch_url) as replay:
            retry.click()
        repeat = replay.value.json()
        assert replay.value.ok and repeat["replayed"] and repeat["revision"] == 2, repeat
        assert repeat["comment_ids"] == first["comment_ids"]
        assert len(writes) == 2 and writes[0] == writes[1]
        initial, retried = patch_writes(writes)
        assert initial["request_id"] and initial["request_id"] == retried["request_id"]
        expect(frame.locator(".sl-save-state")).to_have_text("Saved")
        expect(frame.get_by_role("article").get_by_text("Leave room for a caption", exact=True)).to_have_count(1)
        expect(draft).to_have_value("")
        assert document(page, url, deck) == before_retry


@pytest.mark.parametrize("finish", ["blur", "escape"])
def test_dirty_size_does_not_format_a_concurrently_replaced_caption(slides_host, coediting_browser, tmp_path, finish):
    from playwright.sync_api import expect

    url, tool = slides_host
    caption = {**slide_text("The harbor wakes"), "y": 420}
    deck, [slide] = create_deck(tool, "Field notes", [slide_text("Survey"), caption])
    heading_id, caption_id = slide["element_ids"]
    with open_editor(coediting_browser, url) as (page, frame):
        text = frame.get_by_label("Slide text", exact=True)
        saved = frame.locator(".sl-save-state")
        doc_url = f"{url}{ROUTE}document?document_id={deck}"
        patch_url = f"{url}{ROUTE}patch"
        writes = post_observations(page, url)
        object_on_stage(frame, heading_id).dblclick()
        edit_at(text, len("Survey"))
        held = hold_once(page, doc_url)
        with page.expect_response(patch_url) as wrote_heading, page.expect_request(doc_url):
            page.keyboard.insert_text(" at dawn")
        assert wrote_heading.value.ok and wrote_heading.value.json()["revision"] == 2

        # The heading is saved but the editor has no readback yet. Type a number
        # for one word in another text box, keeping the number uncommitted.
        object_on_stage(frame, caption_id).dblclick()
        frame.get_by_text("Font & alignment", exact=True).click()
        expect(text).to_have_value("The harbor wakes")
        edit_at(text, 4, 10)
        size = frame.get_by_label("Size", exact=True)
        size.fill("86")
        expect(size).to_be_focused()
        expect(size).to_have_value("86")
        assert text.evaluate("el => el.value.slice(el.selectionStart, el.selectionEnd)") == "harbor"
        expect(saved).to_have_text("Saving…")
        assert len(patch_writes(writes)) == 1

        replacement = [{"text": "New coastal caption", "italic": True}]
        changed = tool("patch", document_id=deck, expected_revision=2, request_id="agent-replaces-caption",
                       ops=[update(slide["slide_id"], caption_id, runs=replacement)])
        assert changed["ok"] and changed["revision"] == 3, changed
        current = document(page, url, deck)
        [readback] = held
        with page.expect_response(doc_url) as reply:
            readback.continue_()
        assert reply.value.ok and reply.value.json()["document"] == current
        expect(saved).to_have_text("Editing…")
        expect(size).to_be_focused()
        expect(size).to_have_value("86")
        if finish == "blur":
            size.press("Tab")
            try:
                expect(saved).to_have_text("Unsaved")
            except AssertionError as error:
                pytest.fail(f"{error}\nWrites: {patch_writes(writes)}\n"
                            f"Stored caption: {document(page, url, deck)['slides'][0]['elements'][1]}")
            frame.get_by_role("button", name="Review changes", exact=True).click()
            dialog = frame.get_by_role("dialog", name="Review changes", exact=True)
            summary = dialog.get_by_label("Your unsaved changes", exact=True)
            expect(summary).to_have_value(re.compile(r"\b86\b"))
            expect(summary).to_have_value(re.compile(r"\bharbor\b", re.IGNORECASE))
            expect(dialog.get_by_label("Current formatting", exact=True)).to_have_value(
                re.compile(r"^Text: New coastal caption\n"))
            expect(dialog.get_by_label("Your formatting", exact=True)).to_have_value(
                re.compile(r"^Text: The harbor wakes\n"))
            expect(dialog.get_by_role("button", name="Apply my edits", exact=True)).to_have_count(0)
            page.screenshot(path=str(tmp_path / "slides-r2-size-conflict.png"))
            dialog.get_by_role("button", name="Open current version", exact=True).click()
        else:
            size.press("Escape")
        expect(saved).to_have_text("Saved")
        expect(object_on_stage(frame, heading_id)).to_have_text("Survey at dawn")
        expect(object_on_stage(frame, caption_id)).to_have_text("New coastal caption")
        assert document(page, url, deck) == current
        assert len(patch_writes(writes)) == 1


@pytest.mark.parametrize("old_override", [False, True], ids=["new-override", "old-and-new-overrides"])
def test_apply_whole_box_bold_preserves_replacement_words_and_other_styles(
    slides_host, coediting_browser, tmp_path, old_override,
):
    from playwright.sync_api import expect

    url, tool = slides_host
    heading = slide_text("Harbor")
    if old_override:
        heading["runs"][0]["bold"] = False
    deck, [slide] = create_deck(tool, "Whole box formatting", [heading])
    slide_id, [obj_id] = slide["slide_id"], slide["element_ids"]
    new_runs = [{"text": "Tide at ", "bold": False, "color": "#234567"},
                {"text": "noon", "italic": False, "size": 49, "underline": True}]
    with open_editor(coediting_browser, url) as (page, frame):
        obj = object_on_stage(frame, obj_id)
        obj.dblclick()
        edit_at(frame.get_by_label("Slide text", exact=True), len("Harbor"))
        replies = []

        def replace_heading_first(route):
            try:
                replies.append(tool("patch", document_id=deck, expected_revision=1, request_id="agent-new-words",
                                    ops=[update(slide_id, obj_id, runs=new_runs,
                                                style={"size": 73, "align": "center", "italic": True})]))
            finally:
                route.continue_()

        patch_url = f"{url}{ROUTE}patch"
        page.route(patch_url, replace_heading_first, times=1)
        writes = post_observations(page, url)
        with page.expect_response(patch_url) as refused:
            frame.get_by_role("button", name="Bold", exact=True).click()
        [agent] = replies
        assert agent["ok"] and agent["revision"] == 2, agent
        assert refused.value.json()["code"] == "stale_revision"
        current = document(page, url, deck)["slides"][0]["elements"][0]
        assert current["runs"] == new_runs
        frame.get_by_role("button", name="Review changes", exact=True).click()
        dialog = frame.get_by_role("dialog", name="Review changes", exact=True)
        for label in ("Current formatting", "Your formatting"):
            expect(dialog.get_by_label(label, exact=True)).to_have_value(re.compile(r"^Text: Tide at noon\n"))
        apply = dialog.get_by_role("button", name="Apply my edits", exact=True)
        expect(apply).to_be_enabled()
        assert len(patch_writes(writes)) == 1
        page.screenshot(path=str(tmp_path / "slides-r2-whole-box-conflict.png"))
        with page.expect_response(patch_url) as accepted:
            apply.click()
        assert accepted.value.ok and accepted.value.json()["revision"] == 3, accepted.value.text()
        expect(frame.locator(".sl-save-state")).to_have_text("Saved")
        final = document(page, url, deck)["slides"][0]["elements"][0]
        assert final["style"] == {**current["style"], "bold": True}
        assert final["runs"] == [{key: value for key, value in run.items() if key != "bold"} for run in new_runs]
        spans = obj.locator(".sl-text-runs span")
        expect(spans).to_have_text(["Tide at", "noon"])
        for index in range(2):
            expect(spans.nth(index)).to_have_css("font-weight", "700")
        first, rebased = patch_writes(writes)
        assert [first["expected_revision"], rebased["expected_revision"]] == [1, 2]
        assert first["request_id"] != rebased["request_id"]


@pytest.mark.parametrize("split_line_break", [False, True], ids=["crlf", "split-crlf"])
def test_textarea_lf_coordinates_preserve_style_and_text(slides_host, coediting_browser, split_line_break):
    from playwright.sync_api import expect

    url, tool = slides_host
    runs = ([{"text": "A\r"}, {"text": "\n", "color": "#123456"}] if split_line_break else [{"text": "A\r\n"}])
    elem = {**slide_text(""), "runs": [*runs, {"text": "B", "bold": True}]}
    deck, [slide] = create_deck(tool, "Mixed text", [elem])
    with open_editor(coediting_browser, url) as (page, frame):
        object_on_stage(frame, slide["element_ids"][0]).dblclick()
        box = frame.get_by_label("Slide text", exact=True)
        expect(box).to_have_value("A\nB")
        patch_url = f"{url}{ROUTE}patch"
        edit_at(box, 2, 3)
        with page.expect_response(patch_url) as format_write:
            frame.get_by_role("button", name="Italic", exact=True).click()
        assert format_write.value.ok
        expect(frame.locator(".sl-save-state")).to_have_text("Saved")
        formatted = document(page, url, deck)["slides"][0]["elements"][0]["runs"]
        assert formatted[-1] == {"text": "B", "bold": True, "italic": True}, formatted
        assert "".join(run["text"] for run in formatted[:-1]).replace("\r\n", "\n") == "A\n", formatted
        assert not any(run.get("italic") or run.get("bold") for run in formatted[:-1]), formatted
        edit_at(box, 3)
        with page.expect_response(patch_url) as append_write:
            page.keyboard.insert_text("!")
        assert append_write.value.ok
        expect(box).to_have_value("A\nB!")
        expect(frame.locator(".sl-save-state")).to_have_text("Saved")
        result = document(page, url, deck)
        final = result["slides"][0]["elements"][0]["runs"]
        assert result["revision"] == 3
        assert "".join(run["text"] for run in final).replace("\r\n", "\n") == "A\nB!", final
        assert final[-1] == {"text": "B!", "bold": True, "italic": True}, final


def visible_line_gap(obj):
    return obj.locator(".sl-text-runs").evaluate("""lines => {
        const tops = [...lines.children].flatMap(span => {
            const node = span.firstChild;
            if (!node) return [];
            return [...node.data.matchAll(/[AB]/g)].map(match => {
                const range = document.createRange();
                range.setStart(node, match.index);
                range.setEnd(node, match.index + 1);
                return range.getBoundingClientRect().top;
            });
        });
        const object = lines.closest('.sl-object');
        const scale = object.getBoundingClientRect().width / object.offsetWidth;
        return (tops[1] - tops[0]) / (parseFloat(getComputedStyle(lines).lineHeight) * scale);
    }""")


@pytest.mark.parametrize("case", ["insert", "join", "split", "repeated-cr"])
def test_r4_adjacent_line_breaks_keep_their_count_and_styles(slides_host, coediting_browser, tmp_path, case):
    from playwright.sync_api import expect

    url, tool = slides_host
    prefix = {"text": "A\r", "bold": True}
    suffix = {"text": "B", "italic": True}
    middle = {"text": "\n", "color": "#234567"}
    if case == "join":
        runs = [prefix, {"text": "X", "underline": True}, middle, suffix]
        before, after = "A\nX\nB", [{**prefix, "text": "A\n"}, middle, suffix]
    elif case == "split":
        runs = [prefix, middle, suffix]
        before, after = "A\nB", [prefix, {**middle, "text": "\n\n"}, suffix]
    elif case == "repeated-cr":
        runs = [prefix, {"text": "\r", "color": "#234567"}, suffix]
        before, after = "A\n\nB", [{**prefix, "text": "A\n"}, {**middle, "text": "\n\n"}, suffix]
    else:
        runs = [prefix, suffix]
        before, after = "A\nB", [{**prefix, "text": "A\n\n"}, suffix]
    deck, [slide] = create_deck(tool, "Harbor field observations", [{**slide_text(""), "h": 340, "runs": runs}])
    with open_editor(coediting_browser, url) as (page, frame):
        obj = object_on_stage(frame, slide["element_ids"][0])
        obj.dblclick()
        box = frame.get_by_label("Slide text", exact=True)
        expect(box).to_have_value(before)
        assert visible_line_gap(obj) == pytest.approx(before.count("\n"), abs=.15)
        if case == "split":
            spans = obj.locator(".sl-text-runs span")
            assert spans.all_text_contents() == ["A", "\n", "B"]
            expect(spans.nth(1)).to_have_css("color", "rgb(35, 69, 103)")
        start = before.index("B") if case != "join" else 2
        edit_at(box, start, 3 if case == "join" else start)
        with page.expect_response(f"{url}{ROUTE}patch") as saved:
            page.keyboard.press("Backspace" if case == "join" else "Enter")
        assert saved.value.ok and saved.value.json()["revision"] == 2
        expect(frame.locator(".sl-save-state")).to_have_text("Saved")
        final = document(page, url, deck)["slides"][0]["elements"][0]["runs"]
        assert final == after, final
        breaks = 3 if case == "repeated-cr" else 2
        expect(box).to_have_value("A" + "\n" * breaks + "B")
        assert visible_line_gap(obj) == pytest.approx(breaks, abs=.15)
        if case in {"insert", "repeated-cr"}:
            page.screenshot(path=str(tmp_path / f"slides-r5-line-breaks-{case}.png"))


def test_unposted_note_follows_the_object_but_is_recoverable_after_deletion(slides_host, coediting_browser):
    from playwright.sync_api import expect

    url, tool = slides_host
    deck, [first, second] = create_deck(tool, "Moving notes", [slide_text("Same text")], [slide_text("Same text")])
    obj, decoy = first["element_ids"][0], second["element_ids"][0]
    original = "Unposted text for the original object."
    with open_editor(coediting_browser, url) as (page, frame):
        writes = post_observations(page, url)
        object_on_stage(frame, obj).click()
        frame.get_by_role("tab", name="Notes", exact=True).click()
        draft = frame.get_by_label("Note", exact=True)
        draft.fill(original)
        draft.press("Tab")
        moved = tool("patch", document_id=deck, expected_revision=1, request_id="move-element", ops=[{
            "op": "move_element", "slide_id": first["slide_id"], "element_id": obj, "to_slide_id": second["slide_id"],
        }])
        assert moved["ok"], moved
        expect(object_on_stage(frame, obj)).to_be_visible(timeout=10_000)
        objects = frame.get_by_label("Select an object or slide")
        expect(objects).to_have_value(obj, timeout=10_000)
        expect(objects.locator(f'option[value="{decoy}"]')).to_have_count(1, timeout=10_000)
        expect(draft).to_have_value(original)
        objects.select_option(decoy)
        expect(draft).to_have_value("")
        objects.select_option(obj)
        expect(draft).to_have_value(original)
        draft.focus()
        expect(draft).to_be_focused()
        deleted = tool("patch", document_id=deck, expected_revision=2, request_id="delete-element", ops=[{
            "op": "delete_element", "slide_id": second["slide_id"], "element_id": obj,
        }])
        assert deleted["ok"], deleted
        expect(object_on_stage(frame, obj)).to_have_count(0, timeout=10_000)
        expect(draft).to_have_value("")
        page.keyboard.insert_text("No longer aimed at the original object.")
        expect(draft).not_to_be_focused()
        expect(draft).to_have_value("")
        objects.select_option(decoy)
        expect(draft).to_have_value("")
        frame.get_by_role("button", name="Recover note draft", exact=True).click()
        recovery = frame.get_by_role("dialog")
        expect(recovery.get_by_label("Unposted note", exact=True)).to_have_value(original)
        assert not writes, writes
        assert document(page, url, deck)["comments"] == []


@pytest.mark.parametrize("gesture", ["keyboard", "mouse", "moved"])
def test_r4_note_post_stays_on_its_original_target(slides_host, coediting_browser, tmp_path, gesture):
    from playwright.sync_api import expect

    url, tool = slides_host
    deck, [first, second] = create_deck(tool, "Harbor survey notes", [slide_text("Tidal marker")], [])
    first_id, second_id = first["slide_id"], second["slide_id"]
    [item] = first["element_ids"]
    patch_url = f"{url}{ROUTE}patch"
    with open_editor(coediting_browser, url) as (page, frame):
        obj = object_on_stage(frame, item)
        frame.get_by_role("tab", name="Notes", exact=True).click()
        draft = frame.get_by_label("Note", exact=True)
        post = frame.get_by_role("button", name="Post note", exact=True)
        draft.fill("Slide draft: add the date to the map.")
        obj.click()
        draft.fill("Object draft: label the tidal marker.")
        draft.press("Tab")
        # The default macOS WebKit profile tabs to text fields only. Move to
        # the button directly there; the held key itself is still native input.
        if coediting_browser.browser_type.name == "webkit":
            post.focus()
        expect(post).to_be_focused()
        original_post = post.element_handle()
        writes = post_observations(page, url)

        def aim_at_post():
            post.scroll_into_view_if_needed()
            rect = post.bounding_box()
            page.mouse.move(rect["x"] + rect["width"] / 2, rect["y"] + rect["height"] / 2)

        if gesture == "mouse":
            aim_at_post()
            page.mouse.down()
        else:
            page.keyboard.down("Space")
        op = {"slide_id": first_id, "element_id": item}
        if gesture == "moved":
            moved = tool("patch", document_id=deck, expected_revision=1, request_id="peer-moves-target",
                         ops=[{**op, "op": "move_element", "to_slide_id": second_id}])
            assert moved["ok"], moved
            expect(frame.locator(f'button[data-slide-id="{second_id}"]')).to_have_attribute("aria-current", "true")
            expect(draft).to_have_value("Object draft: label the tidal marker.")
            expect(post).to_be_focused()
            with page.expect_response(patch_url) as posted:
                page.keyboard.up("Space")
            assert posted.value.ok and posted.value.json()["revision"] == 3
            target, text = (second_id, item), "Object draft: label the tidal marker."
        else:
            gone = tool("patch", document_id=deck, expected_revision=1, request_id="peer-deletes-target",
                        ops=[{**op, "op": "delete_element"}])
            assert gone["ok"], gone
            expect(obj).to_have_count(0)
            if gesture == "mouse":
                aim_at_post()
                page.mouse.up()
            else:
                page.keyboard.up("Space")
            expect(draft).to_have_value("Slide draft: add the date to the map.")
            assert not original_post.evaluate("el => el.isConnected"), "The old Post button was retargeted"
            assert not writes, patch_writes(writes)
            if gesture == "keyboard":
                expect(post).not_to_be_focused()
                page.screenshot(path=str(tmp_path / "slides-r4-note-focus.png"))
            recovery = frame.get_by_role("button", name="Recover note draft", exact=True)
            recovery.click()
            dialog = frame.get_by_role("dialog", name="Recover note drafts", exact=True)
            expect(dialog.get_by_label("Unposted note", exact=True)).to_have_value("Object draft: label the tidal marker.")
            page.screenshot(path=str(tmp_path / f"slides-r4-note-{gesture}.png"))
            dialog.get_by_role("button", name="Done", exact=True).click()
            with page.expect_response(patch_url) as posted:
                post.click()
            assert posted.value.ok and posted.value.json()["revision"] == 3
            target, text = (first_id, None), "Slide draft: add the date to the map."
        expect(frame.locator(".sl-save-state")).to_have_text("Saved")
        [owner_write] = patch_writes(writes)
        assert owner_write["expected_revision"] == 2
        [note] = document(page, url, deck)["comments"]
        assert (note["slide_id"], note.get("element_id")) == target and note["text"] == text, note


@pytest.mark.parametrize("where", ["editor", "library"])
def test_deleted_deck_recovers_unposted_note_without_retargeting(slides_host, coediting_browser, tmp_path, where):
    from playwright.sync_api import expect

    url, tool = slides_host
    deck, [slide] = create_deck(tool, "Old field notes", [slide_text("Original target")])
    survivor, [other_slide] = create_deck(tool, "Next field notes", [slide_text("Another target")])
    message = "Keep the sampling table next to this caption."
    doc_poll = f"{url}{ROUTE}revision?document_id={deck}"
    session = f"{url}{ROUTE}session"
    with open_editor(coediting_browser, url) as (page, frame):
        library = frame.get_by_role("heading", name="Presentations", exact=True)
        open_old = frame.get_by_role("button", name="Open Old field notes", exact=True)
        open_old.click()
        object_on_stage(frame, slide["element_ids"][0]).click()
        frame.get_by_role("tab", name="Notes", exact=True).click()
        draft = frame.get_by_label("Note", exact=True)
        draft.fill(message)
        draft.press("Tab")
        expect(draft).to_have_value(message)
        writes = post_observations(page, url)
        polls = []
        page.on("request", lambda request: polls.append(request.url) if request.url == doc_poll else None)

        def remove_from_other_card():
            reply = page.request.post(f"{url}{ROUTE}delete", data={
                "document_id": deck, "expected_revision": 1, "request_id": "other-card-deletes-deck",
            })
            assert reply.ok and reply.json()["deleted"], reply.text()

        if where == "editor":
            with page.expect_response(lambda reply: reply.url == doc_poll and reply.status == 404) as confirmed:
                remove_from_other_card()
            assert confirmed.value.json()["code"] == "not_found"
            expect(frame.get_by_text("This presentation is no longer available.", exact=True)).to_be_visible()
        else:
            frame.get_by_role("button", name="All presentations").click()
            expect(open_old).to_be_visible()
            remove_from_other_card()
            with page.expect_response(session) as listing:
                frame.get_by_role("button", name="Refresh", exact=True).click()
            assert [row["id"] for row in listing.value.json()["documents"]] == [survivor]

        expect(library).to_be_visible()
        expect(open_old).to_have_count(0)
        expect(frame.get_by_role("button", name="Shape", exact=True)).to_be_hidden()
        count_at_recovery = len(polls)
        frame.get_by_role("button", name="Recover note draft", exact=True).click()
        recovery = frame.get_by_role("dialog", name="Recover note drafts", exact=True)
        expect(recovery).to_contain_text("Old field notes")
        recovered = recovery.get_by_label("Unposted note", exact=True)
        expect(recovered).to_have_value(message)
        assert recovered.evaluate("el => el.readOnly")
        if where == "library":
            page.screenshot(path=str(tmp_path / "slides-r2-recovered-note.png"))
        recovery.get_by_role("button", name="Done", exact=True).click()

        other_poll = f"{url}{ROUTE}revision?document_id={survivor}"
        with page.expect_response(other_poll) as alive:
            frame.get_by_role("button", name="Open Next field notes", exact=True).click()
            object_on_stage(frame, other_slide["element_ids"][0]).click()
            frame.get_by_role("tab", name="Notes", exact=True).click()
            expect(draft).to_have_value("")
        assert alive.value.ok and alive.value.json()["revision"] == 1
        assert len(polls) == count_at_recovery, polls
        assert not writes, writes
        assert document(page, url, survivor)["comments"] == []


def test_delete_shortcut_targets_the_focused_object_not_the_selection(slides_host, coediting_browser):
    from playwright.sync_api import expect

    url, tool = slides_host
    deck, [slide] = create_deck(tool, "Keyboard targets", [slide_text("Keep this caption"),
                                                           {**slide_text("Delete this caption"), "y": 440}])
    a, b = slide["element_ids"]
    with open_editor(coediting_browser, url) as (page, frame):
        keep, delete = object_on_stage(frame, a), object_on_stage(frame, b)
        keep.click()
        expect(keep).to_have_attribute("aria-pressed", "true")
        expect(keep).to_be_focused()
        page.keyboard.press("Tab")
        expect(delete).to_be_focused()
        expect(keep).to_have_attribute("aria-pressed", "true")
        page.keyboard.press("Delete")
        dialog = frame.get_by_role("dialog", name="Delete text?", exact=True)
        prompt = dialog.inner_text()
        with page.expect_response(f"{url}{ROUTE}patch") as write:
            dialog.get_by_role("button", name="Delete object", exact=True).click()
        assert write.value.ok and write.value.json()["revision"] == 2, write.value.text()
        expect(frame.locator(".sl-save-state")).to_have_text("Saved")
        elements = document(page, url, deck)["slides"][0]["elements"]
        assert [element["id"] for element in elements] == [a], (prompt, elements)
        assert "Delete this caption" in prompt, prompt
        expect(keep).to_have_text("Keep this caption")
        expect(delete).to_have_count(0)


def test_reload_images_repaints_visible_image_and_text_miniatures(slides_host, coediting_browser, tmp_path):
    from PIL import Image
    from playwright.sync_api import expect

    url, tool = slides_host
    deck, [first, second] = create_deck(tool, "Picture survey", [slide_text("Harbor")], [slide_text("Field notes")])
    create_deck(tool, "Decoy", [])  # Open the document only after arranging the first image-load failure.
    Image.new("RGB", (48, 36), "#DFC288").save(tmp_path / "harbor.png")
    image = tool("image", ctx=SimpleNamespace(workspace_root=tmp_path, is_workspace_mode=lambda: True), path="harbor.png",
                 document_id=deck, expected_revision=1, slide_id=first["slide_id"], request_id="photo-in-rail",
                 x=1250, y=400, w=540, h=405)
    assert image["ok"], image
    with open_editor(coediting_browser, url) as (page, frame):
        def matches_image(link):
            parts = urlsplit(link)
            return parts.path == ROUTE + "media" and parse_qs(parts.query).get("document_id") == [deck]

        page.route(matches_image, lambda route: route.fulfill(status=503, body="Fixture image read unavailable"), times=1)
        frame.get_by_role("button", name="Open Picture survey", exact=True).click()
        first_thumb, second_thumb = (frame.locator(f'button[data-slide-id="{slide["slide_id"]}"]')
                                     for slide in (first, second))
        stage_image = object_on_stage(frame, image["element_id"]).locator("img")
        text_thumb = second_thumb.locator(".sl-thumb-box .sl-text-runs")
        reload_images = frame.get_by_role("button", name="Reload images", exact=True)
        expect(reload_images).to_be_visible()
        expect(first_thumb.get_by_text("Image unavailable", exact=True)).to_be_visible()
        expect(text_thumb).to_have_text("Field notes")
        writes = post_observations(page, url)
        with page.expect_response(lambda response: matches_image(response.url)) as reloaded:
            reload_images.click()
        assert reloaded.value.ok and reloaded.value.headers["content-type"] == "image/png"
        expect(stage_image).to_have_js_property("naturalWidth", 48)
        expect(first_thumb.locator("img")).to_have_js_property("naturalWidth", 48)
        expect(text_thumb).to_have_text("Field notes")
        expect(reload_images).to_be_hidden()
        page.screenshot(path=str(tmp_path / "slides-r2-reloaded-thumbnails.png"))
        assert not writes and document(page, url, deck)["revision"] == 2


def test_explicit_unlock_of_duplicate_objects_preserves_slide_and_source_guards(slides_host, coediting_browser):
    from playwright.sync_api import expect

    url, tool = slides_host
    deck, [slide] = create_deck(tool, "Copy to revise", [slide_text("Title"),
                                                        {**slide_text("Caption"), "y": 420}])
    source_id = slide["slide_id"]
    patch_url = f"{url}{ROUTE}patch"
    with open_editor(coediting_browser, url) as (page, frame):
        guard = {"op": "set_guard", "slide_id": source_id, "element_id": slide["element_ids"][0], "add": ["runs"]}
        protected = page.request.post(patch_url, data={
            "document_id": deck, "expected_revision": 1, "request_id": "guard-source-title", "ops": [guard],
        })
        assert protected.ok and protected.json()["revision"] == 2, protected.text()
        [source] = document(page, url, deck)["slides"]
        original = frame.locator(f'button[data-slide-id="{source_id}"]')
        original.click()
        # Both controls and retained bytes must see the guard before duplicating.
        objects = frame.get_by_label("Select an object or slide")
        objects.select_option(slide["element_ids"][0])
        expect(frame.get_by_role("button", name="Unlock for agent", exact=True)).to_be_visible()
        with page.expect_response(patch_url) as copied:
            frame.get_by_role("button", name="Duplicate slide", exact=True).click()
        reply = copied.value.json()
        assert copied.value.ok and reply["revision"] == 3, reply
        [new] = reply["created"]
        new_id = new["slide_id"]
        copy = frame.locator(f'button[data-slide-id="{new_id}"]')
        expect(copy).to_have_attribute("aria-current", "true")
        confirm = frame.get_by_role("button", name="Unlock objects on this slide…", exact=True)
        expect(confirm).to_be_visible()
        [source_after, duplicate] = document(page, url, deck)["slides"]
        assert source_after == source and duplicate["guard"] == ["*"]
        assert all(obj["guard"] == ["*"] for obj in duplicate["elements"])
        blocked = tool("patch", document_id=deck, expected_revision=3, request_id="agent-before-unlock",
                       ops=[update(new_id, new["element_ids"][0], runs=[{"text": "Agent revision"}])])
        assert blocked["error"]["code"] == "guarded_fields", blocked
        confirm.click()
        dialog = frame.get_by_role("dialog", name="Unlock objects on this slide?", exact=True)
        with page.expect_response(patch_url) as unlocked:
            dialog.get_by_role("button", name="Unlock objects", exact=True).click()
        assert unlocked.value.ok and unlocked.value.json()["revision"] == 4, unlocked.value.text()
        expect(confirm).to_be_hidden()
        [source_after, duplicate_after] = document(page, url, deck)["slides"]
        assert source_after == source
        assert duplicate_after == {**duplicate, "elements": [{**obj, "guard": []} for obj in duplicate["elements"]]}
        changed = tool("patch", document_id=deck, expected_revision=4, request_id="agent-after-unlock",
                       ops=[update(new_id, new["element_ids"][0], runs=[{"text": "Agent revision"}])])
        assert changed["ok"] and changed["revision"] == 5, changed
        expect(object_on_stage(frame, new["element_ids"][0])).to_have_text("Agent revision", timeout=10_000)


def test_held_unlock_does_not_release_fallback_slide_guard(slides_host, coediting_browser, tmp_path):
    from playwright.sync_api import expect

    url, tool = slides_host
    deck, [_] = create_deck(tool, "Protected copy", [slide_text("Original title")])
    patch_url = f"{url}{ROUTE}patch"
    with open_editor(coediting_browser, url) as (page, frame):
        with page.expect_response(patch_url) as copied:
            frame.get_by_role("button", name="Duplicate slide", exact=True).click()
        [copy] = copied.value.json()["created"]
        copy_id, [obj_id] = copy["slide_id"], copy["element_ids"]
        item = object_on_stage(frame, obj_id)
        item.click()
        unlock = frame.get_by_role("button", name="Unlock for agent", exact=True)
        expect(unlock).to_have_accessible_description("Everything on this selection is protected from the agent.")
        writes = post_observations(page, url)
        unlock.focus()
        expect(unlock).to_be_focused()
        page.keyboard.down("Space")
        # The owner route models a save from another view without moving the
        # browser's physical keyboard focus away from the held button.
        deleted = page.request.post(patch_url, data={
            "document_id": deck, "expected_revision": 2, "request_id": "delete-from-another-view",
            "ops": [{"op": "delete_element", "slide_id": copy_id, "element_id": obj_id, "manual": True}],
        })
        assert deleted.ok and deleted.json()["revision"] == 3, deleted.text()
        expect(item).to_have_count(0, timeout=8_000)
        expect(unlock).to_have_accessible_description("The slide itself is protected from the agent.")
        page.keyboard.up("Space")
        page.screenshot(path=str(tmp_path / "slides-r5-unlock-after-deletion.png"))
        untouched = document(page, url, deck)
        assert not patch_writes(writes) and untouched["revision"] == 3, (patch_writes(writes), untouched)
        assert untouched["slides"][1]["guard"] == ["*"]

        unlock.focus()
        with page.expect_response(patch_url) as released:
            page.keyboard.press("Space")
        assert released.value.ok and released.value.json()["revision"] == 4
        [write] = patch_writes(writes)
        assert write["ops"] == [{"op": "set_guard", "slide_id": copy_id, "remove": ["all"], "manual": True}]
        assert document(page, url, deck)["slides"][1]["guard"] == []


@pytest.mark.parametrize("choice", ["open", "apply"])
def test_style_only_conflict_exposes_both_choices_without_writing(slides_host, coediting_browser, tmp_path, choice):
    from playwright.sync_api import expect

    url, tool = slides_host
    deck, [slide] = create_deck(tool, "Format review", [slide_text("Harbor")])
    slide_id, [elem_id] = slide["slide_id"], slide["element_ids"]
    with open_editor(coediting_browser, url) as (page, frame):
        object_on_stage(frame, elem_id).dblclick()
        text = frame.get_by_label("Slide text", exact=True)
        expect(text).to_have_value("Harbor")
        edit_at(text, 1, 3)
        replies = []

        def other_format(route):
            try:
                replies.append(tool("patch", document_id=deck, expected_revision=1, request_id="agent-italic",
                                    ops=[update(slide_id, elem_id, runs=[{"text": "Harbor", "italic": True}])]))
            finally:
                route.continue_()

        patch_url = f"{url}{ROUTE}patch"
        page.route(patch_url, other_format, times=1)
        writes = post_observations(page, url)
        with page.expect_response(patch_url) as refused:
            frame.get_by_role("button", name="Bold", exact=True).click()
        [agent] = replies
        assert agent["ok"] and agent["revision"] == 2, agent
        assert refused.value.json()["code"] == "stale_revision"
        frame.get_by_role("button", name="Review changes", exact=True).click()
        dialog = frame.get_by_role("dialog", name="Review changes", exact=True)
        expect(dialog.get_by_label("Current formatting", exact=True)).to_have_value(
            re.compile(r"^Text: Harbor\n[\s\S]*italic: on"))
        expect(dialog.get_by_label("Your formatting", exact=True)).to_have_value(
            re.compile(r"^Text: Harbor\n[\s\S]*bold: on"))
        assert len(patch_writes(writes)) == 1
        expect(dialog.get_by_role("button", name="Apply my edits", exact=True)).to_be_enabled()
        if choice == "open":
            dialog.get_by_role("button", name="Open current version", exact=True).click()
            expect(frame.locator(".sl-save-state")).to_have_text("Saved")
            expect(object_on_stage(frame, elem_id).locator(".sl-text-runs span")).to_have_css("font-style", "italic")
            assert len(patch_writes(writes)) == 1, writes
            doc = document(page, url, deck)
            assert doc["revision"] == 2 and doc["slides"][0]["elements"][0]["runs"] == [{"text": "Harbor", "italic": True}]
            return

        page.screenshot(path=str(tmp_path / "slides-format-reapply.png"))
        with page.expect_response(patch_url) as applied:
            dialog.get_by_role("button", name="Apply my edits", exact=True).click()
        assert applied.value.ok and applied.value.json()["revision"] == 3
        expect(frame.locator(".sl-save-state")).to_have_text("Saved")
        doc = document(page, url, deck)
        runs = [{"text": "H", "italic": True}, {"text": "ar", "italic": True, "bold": True}, {"text": "bor", "italic": True}]
        assert doc["revision"] == 3 and doc["slides"][0]["elements"][0]["runs"] == runs
        a, b = patch_writes(writes)
        assert a["request_id"] != b["request_id"] and b["expected_revision"] == 2
        assert b["ops"] == [{**update(slide_id, elem_id, runs=runs), "manual": True}]
        spans = object_on_stage(frame, elem_id).locator(".sl-text-runs span")
        expect(spans).to_have_text(["H", "ar", "bor"])
        for index, weight in enumerate(("400", "700", "400")):
            expect(spans.nth(index)).to_have_css("font-style", "italic")
            expect(spans.nth(index)).to_have_css("font-weight", weight)


def test_r4_queued_text_replays_over_current_character_styles(slides_host, coediting_browser, tmp_path):
    from playwright.sync_api import expect

    url, tool = slides_host
    deck, [slide] = create_deck(tool, "Harbor at first light", [slide_text("Harbor"), {**slide_text("Water level"), "y": 420}])
    slide_id, (item, other) = slide["slide_id"], slide["element_ids"]
    patch_url = f"{url}{ROUTE}patch"
    with open_editor(coediting_browser, url) as (page, frame):
        obj = object_on_stage(frame, item)
        obj.dblclick()
        text = frame.get_by_label("Slide text", exact=True)
        edit_at(text, 1, 3)
        writes = post_observations(page, url)
        held = hold_once(page, patch_url)
        with page.expect_request(patch_url):
            frame.get_by_role("button", name="Bold", exact=True).click()
        edit_at(text, 6)
        page.keyboard.insert_text("!")
        # Both edits are behind the pending Bold POST, and coalesce into one write.
        edit_at(text, 0)
        page.keyboard.insert_text("[")
        expect(text).to_have_value("[Harbor!")
        peer = tool("patch", document_id=deck, expected_revision=1, request_id="peer-italic-and-move",
                    ops=[update(slide_id, item, runs=[{"text": "Harbor", "italic": True}]),
                         update(slide_id, other, x=55)])
        assert peer["ok"] and peer["revision"] == 2, peer
        with page.expect_response(patch_url) as stale:
            held[0].continue_()
        assert stale.value.json()["code"] == "stale_revision"
        frame.get_by_role("button", name="Review changes", exact=True).click()
        dialog = frame.get_by_role("dialog", name="Review changes", exact=True)
        expect(dialog.get_by_label("Your unsaved changes", exact=True)).to_have_value(re.compile(r"\[Harbor!"))
        page.screenshot(path=str(tmp_path / "slides-r4-format-and-typing.png"))
        preview = dialog.get_by_label("Your formatting", exact=True).input_value()
        assert "Text: [Harbor!" in preview, preview
        for line, (excerpt, styles) in zip(preview.splitlines()[-3:], (
            ("[H", {"italic": "on"}), ("ar", {"italic": "on", "bold": "on"}), ("bor!", {"italic": "on"}),
        ), strict=True):
            assert excerpt in line, preview
            flags = re.findall(r"\b(?:italic|bold|on|off)\b", line)
            assert dict(zip(flags[::2], flags[1::2], strict=True)) == styles, preview
        assert len(patch_writes(writes)) == 1
        dialog.get_by_role("button", name="Apply my edits", exact=True).click()
        expect(frame.locator(".sl-save-state")).to_have_text("Saved")
        latest = document(page, url, deck)
        changed, untouched = latest["slides"][0]["elements"]
        final = [{"text": "[H", "italic": True}, {"text": "ar", "bold": True, "italic": True},
                 {"text": "bor!", "italic": True}]
        assert latest["revision"] == 4 and changed["runs"] == final and untouched["x"] == 55, latest
        assert patch_writes(writes)[-1]["ops"] == [{**update(slide_id, item, runs=final), "manual": True}]
        expect(text).to_have_value("[Harbor!")
        spans = obj.locator(".sl-text-runs span")
        for index, weight in enumerate(("400", "700", "400")):
            expect(spans.nth(index)).to_have_css("font-style", "italic")
            expect(spans.nth(index)).to_have_css("font-weight", weight)


@pytest.mark.parametrize("gesture", ["short", "long", "unchanged", "cancel", "keyboard", "touch"])
def test_bold_activation_preserves_the_intended_text_range(slides_host, coediting_browser, tmp_path, gesture):
    from playwright.sync_api import expect

    url, tool = slides_host
    original = "The harbor wakes"
    changed = {"short": "New", "long": "The sunrise warms the harbor"}.get(gesture)
    deck, [slide] = create_deck(tool, "Harbor at dawn", [slide_text(original)])
    slide_id, [item] = slide["slide_id"], slide["element_ids"]
    patch_url = f"{url}{ROUTE}patch"
    with open_editor(coediting_browser, url, has_touch=gesture == "touch") as (page, frame):
        obj = object_on_stage(frame, item)
        obj.dblclick()
        text = frame.get_by_label("Slide text", exact=True)
        edit_at(text, 4, 10)
        bold = frame.get_by_role("button", name="Bold", exact=True)
        expect(bold).to_have_attribute("aria-pressed", "false")
        writes = post_observations(page, url)
        if gesture not in {"keyboard", "touch"}:
            bold.scroll_into_view_if_needed()
            bounds = bold.bounding_box()
            page.mouse.move(bounds["x"] + bounds["width"] / 2, bounds["y"] + bounds["height"] / 2)
            page.mouse.down()
        if changed:
            result = tool("patch", document_id=deck, expected_revision=1, request_id="replace-during-press",
                          ops=[update(slide_id, item, runs=[{"text": changed}])])
            assert result["ok"] and result["revision"] == 2
            # The real poll must finish BEFORE releasing the mouse.
            expect(text).to_have_value(changed, timeout=8_000)
            expect(obj).to_have_text(changed)
            assert text.evaluate("el => el.selectionStart === el.selectionEnd")
            page.mouse.up()
            expect(frame.get_by_text("The text changed. Select it again to format it.", exact=True)).to_be_visible(timeout=2_000)
            assert not writes
            final = document(page, url, deck)
            assert final["revision"] == 2 and final["slides"][0]["elements"][0]["runs"] == [{"text": changed}]
            if gesture == "long":
                page.screenshot(path=str(tmp_path / "slides-format-changed-during-press.png"))
                bold.click()
                word = "harbor"
            else:
                bold.focus()
                page.keyboard.press("Space")
                word = "ew"
            expect(frame.get_by_text("The text changed. Select it again to format it.", exact=True)).to_be_visible()
            start = changed.index(word)
            edit_at(text, start, start + len(word))
            with page.expect_response(patch_url) as applied:
                bold.click()
            assert applied.value.ok and applied.value.json()["revision"] == 3
            assert len(patch_writes(writes)) == 1
            final = document(page, url, deck)["slides"][0]["elements"][0]
            assert final["runs"] == [{"text": changed[:start]}, {"text": word, "bold": True}]
            assert final["style"]["bold"] is False
            return
        if gesture == "cancel":
            page.mouse.move(1, 1)
            page.mouse.up()
            assert not writes and document(page, url, deck)["revision"] == 1
            edit_at(text, 4, 10)
        with page.expect_response(patch_url) as applied:
            if gesture == "keyboard":
                bold.focus()
                expect(bold).to_be_focused()
                page.keyboard.press("Space")
            elif gesture == "cancel":
                bold.click()
            elif gesture == "touch":
                bold.tap()
            else:
                page.mouse.up()
        assert applied.value.ok and applied.value.json()["revision"] == 2
        expect(frame.locator(".sl-save-state")).to_have_text("Saved")
        assert len(patch_writes(writes)) == 1
        assert document(page, url, deck)["slides"][0]["elements"][0]["runs"] == [
            {"text": "The "}, {"text": "harbor", "bold": True}, {"text": " wakes"},
        ]


@pytest.mark.parametrize("survives", [True, False], ids=["same-slide", "deleted-slide"])
def test_stale_image_placement_reuses_the_upload_only_on_the_original_slide(
    slides_host, coediting_browser, slide_upload_receipts, tmp_path, survives,
):
    from PIL import Image
    from playwright.sync_api import expect

    url, tool = slides_host
    deck, [target, other] = create_deck(tool, "Survey photos", [slide_text("Harbor")], [slide_text("Another site")])
    slide_id = target["slide_id"]
    path = tmp_path / "survey.png"
    Image.new("RGB", (48, 36), "#E6B747").save(path)
    with open_editor(coediting_browser, url) as (page, frame):
        expect(frame.get_by_role("heading", name="Survey photos", exact=True)).to_be_visible()
        writes = post_observations(page, url)
        patch_url = f"{url}{ROUTE}patch"
        replies = []

        def modify_after_upload(route):
            op = {"op": "update_slide", "slide_id": slide_id, "set": {"background": "#B0E0EB"}} if survives else {
                "op": "delete_slide", "slide_id": slide_id,
            }
            try:
                replies.append(tool("patch", document_id=deck, expected_revision=1, request_id="agent-edits-slide", ops=[op]))
            finally:
                route.continue_()

        page.route(patch_url, modify_after_upload, times=1)
        with page.expect_file_chooser() as chooser:
            frame.get_by_role("button", name="Image", exact=True).click()
        with page.expect_response(patch_url) as stale:
            chooser.value.set_files(path)
        [(status, body)] = slide_upload_receipts
        upload = json.loads(body)
        assert status == 200 and upload["ok"], upload
        assert upload["media"]["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
        media_id = upload["media"]["id"]
        [agent] = replies
        assert agent["ok"] and agent["revision"] == 2 and stale.value.json()["code"] == "stale_revision"
        frame.get_by_role("button", name="Review changes", exact=True).click()
        dialog = frame.get_by_role("dialog", name="Review changes", exact=True)
        apply = dialog.get_by_role("button", name="Apply my edits", exact=True)
        [first] = patch_writes(writes)
        assert first["ops"][0]["element"]["media_id"] == media_id
        assert first["ops"][0]["slide_id"] == slide_id
        if survives:
            expect(apply).to_be_enabled(timeout=2_000)
            expect(dialog.get_by_label("Current presentation", exact=True)).to_have_value("This upload has not been placed on slide 1.")
            expect(dialog.get_by_label("Your unsaved changes", exact=True)).to_have_value("Add image to slide 1")
            page.screenshot(path=str(tmp_path / "slides-image-reapply.png"))
            with page.expect_response(patch_url) as placed:
                apply.click()
            assert placed.value.ok and placed.value.json()["revision"] == 3
            image_id = placed.value.json()["created"][0]["element_ids"][0]
            expect(object_on_stage(frame, image_id).locator("img")).to_have_js_property("naturalWidth", 48)
            _, reapplied = patch_writes(writes)
            assert reapplied["ops"] == first["ops"] and reapplied["expected_revision"] == 2
            assert reapplied["request_id"] != first["request_id"]
        else:
            expect(apply).to_have_count(0)
            dialog.get_by_role("button", name="Open current version", exact=True).click()
            expect(frame.locator(".sl-save-state")).to_have_text("Saved")
            assert patch_writes(writes) == [first]
        final = document(page, url, deck)
        assert final["revision"] == (3 if survives else 2)
        assert final["slides"][-1]["id"] == other["slide_id"]
        assert [el["type"] for el in final["slides"][-1]["elements"]] == ["text"]
        if survives:
            current = final["slides"][0]
            assert current["id"] == slide_id and current["background"] == "#B0E0EB"
            assert [el["media_id"] for el in current["elements"] if el["type"] == "image"] == [media_id]
        assert sum(route == ROUTE + "upload" for route, _ in writes) == 1


def test_reachable_touch_corners_of_a_small_object_resize_differently(slides_host, coediting_browser):
    from playwright.sync_api import expect

    url, tool = slides_host
    shape = {"type": "shape", "shape": "rect", "x": 850, "y": 480, "w": 90, "h": 85, "fill": "#347F68"}
    deck, slides = create_deck(tool, "Small objects", [shape], [shape])
    with open_editor(coediting_browser, url, viewport={"width": 375, "height": 825}, has_touch=True) as (page, frame):
        patch_url = f"{url}{ROUTE}patch"
        stage = frame.locator('[data-surface="stage"]')
        for index, (corner, delta) in enumerate((("nw", -14), ("se", 14))):
            slide_id, [elem_id] = slides[index]["slide_id"], slides[index]["element_ids"]
            frame.locator(f'button[data-slide-id="{slide_id}"]').click()
            obj = object_on_stage(frame, elem_id)
            obj.tap()
            expect(obj).to_have_attribute("aria-pressed", "true")
            handle = stage.locator(f'[data-resize="{corner}"]')
            handle.scroll_into_view_if_needed()
            # The native tap supplies the trusted touch hit and active pointer.
            # Playwright exposes no cross-engine touch drag; extend that active
            # pointer with a synthetic move before the browser sends pointerup.
            points = handle.evaluate("""(el, delta) => {
                const rect = el.getBoundingClientRect();
                const x = rect.x + rect.width / 2, y = rect.y + rect.height / 2;
                const overlap = [...el.parentElement.children].filter(handle => {
                    const b = handle.getBoundingClientRect();
                    return b.left < x && x < b.right && b.top < y && y < b.bottom;
                }).length;
                document.addEventListener('pointerdown', event => {
                    if (!event.isTrusted || event.pointerType !== 'touch') return;
                    const canvas = el.closest('[data-surface="stage"]');
                    canvas.setAttribute('data-test-touch', 'trusted');
                    canvas.dispatchEvent(new PointerEvent('pointermove', {
                        bubbles: true, pointerId: event.pointerId, pointerType: 'touch', isPrimary: true,
                        buttons: 1, clientX: event.clientX + delta, clientY: event.clientY + delta,
                    }));
                }, { once: true });
                return { overlap };
            }""", delta)
            assert points["overlap"] >= 2, f"{corner} was not challenged by overlapping touch targets: {points}"
            bounds = handle.bounding_box()
            assert bounds is not None
            with page.expect_response(patch_url) as resized:
                page.touchscreen.tap(bounds["x"] + bounds["width"] / 2, bounds["y"] + bounds["height"] / 2)
            expect(stage).to_have_attribute("data-test-touch", "trusted")
            assert resized.value.ok and resized.value.json()["revision"] == index + 2, resized.value.text()
            expect(frame.locator(".sl-save-state")).to_have_text("Saved")
            stored = document(page, url, deck)["slides"][index]["elements"][0]
            assert stored["w"] > shape["w"] and stored["h"] > shape["h"], (corner, stored)
            if corner == "nw":
                assert stored["x"] < shape["x"] and stored["y"] < shape["y"], stored
                assert stored["x"] + stored["w"] == pytest.approx(shape["x"] + shape["w"], abs=.01)
                assert stored["y"] + stored["h"] == pytest.approx(shape["y"] + shape["h"], abs=.01)
            else:
                assert (stored["x"], stored["y"]) == (shape["x"], shape["y"]), stored


@pytest.mark.parametrize("surface", ["object", "handle"])
def test_native_touch_keeps_dragging_after_capture_transfer(slides_host, coediting_browser, tmp_path, surface):
    from playwright.sync_api import expect

    if coediting_browser.browser_type.name != "chromium":
        pytest.skip("native touch drags use Chromium's CDP input API")
    url, tool = slides_host
    shape = {"type": "shape", "shape": "rect", "x": 500, "y": 260, "w": 620, "h": 350, "fill": "#347F68"}
    deck, [slide] = create_deck(tool, "Touch placement", [shape])
    with open_editor(coediting_browser, url, viewport={"width": 375, "height": 825}, has_touch=True) as (page, frame):
        obj = object_on_stage(frame, slide["element_ids"][0])
        obj.tap()
        expect(obj).to_have_attribute("aria-pressed", "true")
        stage = frame.locator('[data-surface="stage"]')
        target = obj if surface == "object" else stage.locator('[data-resize="se"]')
        target.scroll_into_view_if_needed()
        bounds, plane = target.bounding_box(), stage.locator(".sl-plane").bounding_box()
        logical_size = document(page, url, deck)["size"]
        scale_x, scale_y = plane["width"] / logical_size["w"], plane["height"] / logical_size["h"]
        x, y = (round(bounds[axis] + bounds[dim] / 2) for axis, dim in (("x", "width"), ("y", "height")))
        stage.evaluate("""stage => {
            stage.touchEvents = [];
            for (const type of ['pointerdown', 'pointermove', 'lostpointercapture', 'pointerup', 'pointercancel']) {
                stage.addEventListener(type, event => {
                    if (event.isTrusted && event.pointerType === 'touch') {
                        stage.touchEvents.push([type, event.target === stage ? 'stage' : 'child']);
                    }
                });
            }
        }""")
        session = page.context.new_cdp_session(page)

        def touch(kind, dx=0, dy=0):
            session.send("Input.dispatchTouchEvent", {"type": kind,
                         "touchPoints": [{"x": x + dx, "y": y + dy}] if kind in {"touchStart", "touchMove"} else []})

        def drag_finger(end):
            touch("touchStart")
            for dx, dy in ((12, 10), (23, 17), (34, 24)):
                touch("touchMove", dx, dy)
            touch(end)

        writes = post_observations(page, url)
        drag_finger("touchCancel")
        trace = stage.evaluate("el => el.touchEvents.splice(0)")
        assert any(event == "pointercancel" for event, _ in trace), trace
        assert not patch_writes(writes) and document(page, url, deck)["revision"] == 1
        drag_finger("touchEnd")
        trace = stage.evaluate("el => el.touchEvents")
        assert trace.count(["pointermove", "child"]) + trace.count(["pointermove", "stage"]) >= 3, trace
        assert ["lostpointercapture", "child"] in trace, trace
        page.screenshot(path=str(tmp_path / f"slides-r5-touch-{surface}.png"))
        assert len(patch_writes(writes)) == 1, trace
        assert ["pointerup", "stage"] in trace, trace
        expect(frame.locator(".sl-save-state")).to_have_text("Saved")
        final = document(page, url, deck)
        assert final["revision"] == 2, final
        [stored] = final["slides"][0]["elements"]
        moving = ("x", "y") if surface == "object" else ("w", "h")
        for key, delta in zip(moving, (34 / scale_x, 24 / scale_y), strict=True):
            assert stored[key] == pytest.approx(shape[key] + delta, abs=.03), (trace, stored)
        for key in {"x", "y", "w", "h"} - set(moving):
            assert stored[key] == pytest.approx(shape[key], abs=.03), stored


def test_outline_that_fills_the_shape_remains_visible(slides_host, coediting_browser, tmp_path):
    from io import BytesIO

    from PIL import Image

    url, tool = slides_host
    symbols = ("rect", "ellipse", "triangle")
    shapes = [{"type": "shape", "shape": symbol, "x": 360, "y": 215 + index * 180, "w": 860, "h": 10,
               "fill": "#EECC11", "stroke": "#163F85", "stroke_width": 10} for index, symbol in enumerate(symbols)]
    _, [slide] = create_deck(tool, "Thin outlined marks", shapes)
    with open_editor(coediting_browser, url, device_scale_factor=2) as (page, frame):
        stage = frame.locator('[data-surface="stage"]')
        boxes = [object_on_stage(frame, id_).bounding_box() for id_ in slide["element_ids"]]
        crop = stage.bounding_box()
        shot = stage.screenshot(path=str(tmp_path / "slides-r5-solid-outlines.png"))
        pixels = Image.open(BytesIO(shot)).convert("RGB")
        for symbol, box in zip(symbols, boxes, strict=True):
            x = round((box["x"] + box["width"] * .5 - crop["x"]) * 2)
            y = round((box["y"] + box["height"] * .6 - crop["y"]) * 2)
            assert pixels.getpixel((x, y)) == (22, 63, 133), (symbol, box, pixels.getpixel((x, y)))
