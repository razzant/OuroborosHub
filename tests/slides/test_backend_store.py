"""Slides storage contracts across reload, edits, branching and file interchange."""
from __future__ import annotations

import hashlib
import io
import json
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "skills"))

from slides import document as dm  # noqa: E402
from slides import files as fl  # noqa: E402
from slides import store as st  # noqa: E402


@pytest.fixture
def store(tmp_path: Path) -> st.Store:
    return st.Store(tmp_path / "state")


def image_bytes(format_="PNG", width=40, height=20):
    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", (width, height), "red").save(buffer, format_)
    return buffer.getvalue()


def text(body="Hello", **extra):
    return {"type": "text", "x": 10, "y": 10, "w": 400, "h": 100, "runs": [{"text": body}], **extra}


def image(media_id):
    return {"type": "image", "x": 0, "y": 0, "w": 40, "h": 20, "media_id": media_id}


def place(store, document_id, data, revision, slide_id, box, request_id):
    return store.add_image(document_id, revision, slide_id, request_id, box, lambda _: data)


def code(call):
    with pytest.raises(dm.DocError) as caught:
        call()
    return caught.value.code


def deck(store, title="Deck", slides=None, **kwargs):
    return store.create(title, None, [{"elements": [text()]}] if slides is None else slides, **kwargs)["document_id"]


def rename(title):
    return {"op": "set_document", "set": {"title": title}}


def test_created_deck_normalizes_and_request_replays_by_value(store):
    runs = [{"text": "not bold", "bold": False}, {"text": " bold again"}]
    shape = {"type": "shape", "shape": "ellipse", "x": 1, "y": 1, "w": 5, "h": 5}
    slides = [{"background": "#aabbcc", "elements": [text(style={"bold": True}, runs=runs), shape]}]
    made = store.create("Deck", None, slides, "start")
    doc = store.load(made["document_id"])
    slide, = doc["slides"]
    assert (doc["revision"], slide["background"], slide["elements"][1]["fill"]) == (1, "#AABBCC", None)
    assert [(run["text"], run.get("bold", True)) for run in slide["elements"][0]["runs"]] == [("not bold", False), (" bold again", True)]
    assert made["created"][0]["element_ids"] == [item["id"] for item in slide["elements"]]
    reversed_keys = [{**slides[0], "elements": [dict(reversed(list(item.items()))) for item in slides[0]["elements"]]}]
    assert store.create("Deck", None, reversed_keys, "start") == {**made, "replayed": True}
    assert code(lambda: store.create("Other", None, slides, "start")) == "request_conflict"
    assert len(store.list_documents()["documents"]) == 1


@pytest.mark.parametrize("slide,expected", [
    ({"id": "s_000000000001"}, "invalid_input"),
    ({"guard": ["*"]}, "invalid_input"),
    ({"extra": True}, "invalid_input"),
    ({"elements": [None]}, "invalid_input"),
    ({"elements": [text(id="e_000000000000")]}, "invalid_input"),
    ({"elements": [text(guard=["x"])]}, "invalid_input"),
    ({"elements": [text(style=[])]}, "invalid_input"),
    ({"elements": [text(style={"bold": None})]}, "invalid_input"),
    ({"elements": [text(x=10 ** 1000)]}, "invalid_input"),
    ({"elements": [text(colour="red")]}, "invalid_input"),
    ({"elements": [{"type": "text", "runs": [{"text": "a"}]}]}, "invalid_input"),
    ({"elements": [{key: value for key, value in image("m_000000000000").items() if key != "media_id"}]}, "invalid_input"),
    ({"elements": [image("m_00000000000x")]}, "invalid_input"),
    ({"elements": [image("m_000000000000")]}, "not_found"),
])
def test_create_rejects_malformed_objects_and_images_without_media(store, slide, expected):
    assert code(lambda: deck(store, slides=[slide])) == expected
    assert store.list_documents() == {"documents": []}


def test_patch_guards_deletion_and_rollback_and_owner_can_unlock(store):
    document_id = deck(store)
    slide = store.load(document_id)["slides"][0]
    where = {"slide_id": slide["id"], "element_id": slide["elements"][0]["id"]}
    edit = {"op": "update_element", **where, "set": {"x": 55}}
    store.patch(document_id, 1, [{**edit, "manual": True}], "owner", "owner")
    baseline = store.load(document_id)
    assert baseline["slides"][0]["elements"][0]["guard"] == ["x"]
    for op, path in [(edit, "x"), ({"op": "delete_element", **where}, "*"),
                     ({"op": "delete_slide", "slide_id": slide["id"]}, "*")]:
        with pytest.raises(dm.DocError) as caught:
            store.patch(document_id, 2, [rename("rolled back"), op], "same-intention", "agent")
        assert caught.value.code == "guarded_fields"
        assert caught.value.extra == {"index": 1, "conflicts": [{**where, "path": path}]}
        assert store.load(document_id) == baseline
    assert code(lambda: store.patch(document_id, 2, [{**edit, "manual": True}], "fake", "agent")) == "invalid_input"
    store.patch(document_id, 2, [{"op": "set_guard", **where, "remove": ["all"]}], "unlock", "owner")
    store.patch(document_id, 3, [{"op": "delete_element", **where}], "same-intention", "agent")
    assert store.load(document_id)["slides"][0]["elements"] == []
    store.history(document_id, 4, "undo", "restore")
    assert store.load(document_id)["slides"][0]["elements"][0]["x"] == 55


def test_owner_new_objects_are_locked_and_owner_can_delete_them(store):
    document_id = deck(store)
    added = store.patch(document_id, 1, [{"op": "add_slide", "elements": [text("Mine")], "manual": True}], "add", "owner")
    created = added["created"][0]
    slide = store.load(document_id)["slides"][1]
    assert (slide["guard"], slide["elements"][0]["guard"]) == (["*"], ["*"])
    delete = {"op": "delete_slide", "slide_id": created["slide_id"]}
    assert code(lambda: store.patch(document_id, 2, [delete], "agent", "agent")) == "guarded_fields"
    assert store.patch(document_id, 2, [delete], "owner", "owner")["revision"] == 3


def test_guarded_box_format_allows_text_rewrite_but_not_conflicting_run_overrides(store):
    document_id = deck(store, slides=[{"elements": [text(runs=[{"text": "Title", "italic": True}, {"text": " end"}])]}])
    slide, = store.load(document_id)["slides"]
    where = {"op": "update_element", "slide_id": slide["id"], "element_id": slide["elements"][0]["id"]}
    store.patch(document_id, 1, [{**where, "manual": True, "set": {"style": {"bold": True}}}], "format", "owner")
    protected = store.load(document_id)
    for overrides in ({"bold": False}, {"color": None}):
        with pytest.raises(dm.DocError) as caught:
            store.patch(document_id, 2, [{**where, "set": {"runs": [{"text": "Rewrite", **overrides}]}}], "rewrite", "agent")
        assert caught.value.code == "guarded_fields" and caught.value.extra["conflicts"][0]["path"] == "style"
        assert store.load(document_id) == protected

    mixed = [{"text": "Different", "italic": True}, {"text": " words", "bold": True}]
    store.patch(document_id, 2, [{**where, "set": {"runs": mixed}}], "rewrite", "agent")
    runs = [{"text": "A new title"}]
    store.patch(document_id, 3, [{**where, "set": {"runs": runs}}], "rewrite with inheritance", "agent")
    element = store.load(document_id)["slides"][0]["elements"][0]
    assert element["style"]["bold"] is True and element["runs"] == runs and element["guard"] == ["style"]


def test_guarded_empty_box_protects_the_style_of_the_next_insertion(store):
    document_id = deck(store)
    slide, = store.load(document_id)["slides"]
    where = {"op": "update_element", "slide_id": slide["id"], "element_id": slide["elements"][0]["id"]}

    def runs(revision, value, request):
        return store.patch(document_id, revision, [{**where, "set": {"runs": value}}], request, "agent")

    store.patch(document_id, 1, [{**where, "manual": True, "set": {"style": {"bold": True}}}], "format", "owner")
    protected = store.load(document_id)
    with pytest.raises(dm.DocError) as caught:
        runs(2, [{"text": "", "color": None}, {"text": ""}], "clear")
    assert caught.value.code == "guarded_fields" and caught.value.extra["conflicts"][0]["path"] == "style"
    assert store.load(document_id) == protected
    assert runs(2, [{"text": ""}, {"text": "", "color": None}], "clear")["revision"] == 3
    assert runs(3, [{"text": "Visible again"}], "type")["revision"] == 4

    # When the owner has set a first-run override on an empty box, keeping that
    # override, either while empty or while writing new text, is also allowed.
    with_italic = [{"text": "", "italic": True}, {"text": "", "size": 50}]
    store.patch(document_id, 4, [{**where, "set": {"runs": with_italic}}], "owner empty", "owner")
    assert runs(5, [{"text": "", "italic": True}], "keep empty")["revision"] == 6
    assert runs(6, [{"text": "Italic", "italic": True}], "keep display")["revision"] == 7


@pytest.mark.parametrize("layers", [False, True], ids=["slides", "layers"])
def test_manual_order_cannot_be_reversed_by_moving_a_neighbor(store, layers):
    setup = [{"elements": [text(s) for s in "ABCD"]}] if layers else [{}, {}, {}, {}]
    document_id = deck(store, slides=setup)
    slides = store.load(document_id)["slides"]
    a, b, c, d = [item["id"] for item in (slides[0]["elements"] if layers else slides)]
    scope = {"slide_id": slides[0]["id"]} if layers else {}
    suffix = "element" if layers else "slide"

    def move(item_id, index, **extra):
        dest = {"to_slide_id": slides[0]["id"]} if layers else {}
        return {"op": "move_" + suffix, **scope, **dest, suffix + "_id": item_id, "index": index, **extra}

    store.patch(document_id, 1, [move(b, 0, manual=True)], "manual", "owner")
    baseline = store.load(document_id)
    for op in (move(a, 0), move(b, 1)):
        with pytest.raises(dm.DocError) as caught:
            store.patch(document_id, 2, [op], "agent", "agent")
        assert caught.value.code == "guarded_fields"
        assert caught.value.extra["conflicts"] == [{"slide_id": scope.get("slide_id", b),
                                                     "element_id": b if layers else None, "path": "order"}]
        assert store.load(document_id) == baseline
    store.patch(document_id, 2, [move(d, 1)], "move without crossing", "agent")
    inserted = {"op": "add_" + suffix, **scope, "index": 0, **({"element": text("new")} if layers else {})}
    removed = {"op": "delete_" + suffix, **scope, suffix + "_id": c}
    store.patch(document_id, 3, [inserted, removed], "unrelated insertion and removal", "agent")
    current = store.load(document_id)["slides"]
    assert [item["id"] for item in (current[0]["elements"] if layers else current)][1:] == [b, d, a]


def test_manual_layer_order_survives_moves_out_and_back_in_one_agent_patch(store):
    document_id = deck(store, slides=[{"elements": [text(s) for s in "ABC"]}, {}])
    first, second = store.load(document_id)["slides"]
    a, b, c = [item["id"] for item in first["elements"]]

    def move(item, source, target, index, **extra):
        return {"op": "move_element", "element_id": item, "slide_id": source["id"],
                "to_slide_id": target["id"], "index": index, **extra}

    store.patch(document_id, 1, [move(b, first, first, 0, manual=True)], "manual", "owner")
    baseline = store.load(document_id)
    out = move(a, first, second, 0)
    remove = {"op": "delete_element", "slide_id": first["id"], "element_id": c}
    with pytest.raises(dm.DocError) as caught:
        store.patch(document_id, 2, [rename("rolled back"), out, move(a, second, first, 0), remove],
                    "trip", "agent")
    assert caught.value.code == "guarded_fields"
    assert caught.value.extra == {"index": 2, "conflicts": [
        {"slide_id": first["id"], "element_id": b, "path": "order"}]}
    assert store.load(document_id) == baseline

    insert = {"op": "add_element", "slide_id": first["id"], "element": text("New"), "index": 0}
    applied = store.patch(document_id, 2, [out, insert, remove, move(a, second, first, 2)], "trip", "agent")
    added, = applied["created"][0]["element_ids"]
    layers, empty = [slide["elements"] for slide in store.load(document_id)["slides"]]
    assert [item["id"] for item in layers] == [added, b, a] and not empty

    store.patch(document_id, 3, [out], "one-way trip", "agent")
    left, right = [slide["elements"] for slide in store.load(document_id)["slides"]]
    assert [item["id"] for item in left] == [added, b]
    assert [item["id"] for item in right] == [a]


def test_patch_rejects_bad_operation_at_its_index_without_writing(store):
    document_id = deck(store)
    doc = store.load(document_id)
    slide = doc["slides"][0]
    where = {"slide_id": slide["id"], "element_id": slide["elements"][0]["id"]}
    cases = [None, {"op": "unknown"}, {"op": "set_document", "set": None}, {"op": "delete_slide"},
             {"op": "set_document", "set": {"background": "#abcdef\n"}},
             {"op": "set_document", "set": {"title": "\ud800"}},
             {"op": "set_document", "set": {"\ud800": "bad key"}},
             {**rename("valid text"), "manual": None}, {**rename("valid text"), "extra": 1},
             {"op": "add_slide", "elements": [text(guard=["*"])]}, {"op": "add_slide", "elements": [92]},
             {"op": "update_element", **where, "set": []}, {"op": "update_element", **where, "set": {"id": "x"}},
             {"op": "move_element", **where, "to_slide_id": None},
             {"op": "set_guard", **where, "add": ["nonexistent"]}, {"op": "set_guard", "element_id": where["element_id"], "remove": ["all"]}]
    for op in cases:
        with pytest.raises(dm.DocError) as caught:
            store.patch(document_id, 1, [rename("first"), op], "bad", "owner")
        assert caught.value.code == "invalid_input" and caught.value.extra["index"] == 1
        assert caught.value.extra["path"] and store.load(document_id) == doc
    malformed = {"op": "update_element", **where, "set": None}
    assert code(lambda: store.patch(document_id, 1, [malformed], "bad", "agent")) == "invalid_input"
    assert store.flags(document_id) == {"can_undo": False, "can_redo": False}


def test_collection_limits_and_same_slide_move_at_capacity(store, monkeypatch):
    monkeypatch.setattr(dm, "MAX_SLIDES", 2)
    monkeypatch.setattr(dm, "MAX_ELEMENTS", 2)
    document_id = deck(store, slides=[{"elements": [text("one"), text("two")]}, {"elements": [text("three"), text("four")]}])
    a, b = store.load(document_id)["slides"]
    move = {"op": "move_element", "slide_id": a["id"], "element_id": a["elements"][0]["id"], "to_slide_id": b["id"]}
    for op in [{"op": "add_slide"}, {"op": "add_element", "slide_id": a["id"], "element": text()}, move]:
        assert code(lambda: store.patch(document_id, 1, [op], "overflow", "agent")) == "invalid_input"
    store.patch(document_id, 1, [{**move, "to_slide_id": a["id"]}], "move", "agent")
    assert store.load(document_id)["slides"][0]["elements"] == a["elements"][::-1]


def test_comment_follows_element_and_rejects_wrong_slide_references(store):
    document_id = deck(store, slides=[{"elements": [text("one")]}, {"elements": [text("two")]}])
    a, b = store.load(document_id)["slides"]
    element = a["elements"][0]["id"]
    add = {"op": "add_comment", "slide_id": a["id"], "element_id": element, "text": "Linked"}
    assert code(lambda: store.patch(document_id, 1, [{**add, "slide_id": b["id"]}], "bad", "owner")) == "not_found"
    made = store.patch(document_id, 1, [add, {"op": "add_comment", "slide_id": a["id"], "text": "Unlinked"}], "note", "owner")
    move = {"op": "move_element", "slide_id": a["id"], "element_id": element, "to_slide_id": b["id"]}
    store.patch(document_id, 2, [move], "move", "agent")
    doc = store.load(document_id)
    assert [(item["id"], item["slide_id"]) for item in doc["comments"]] == list(zip(made["comment_ids"], [b["id"], a["id"]]))
    doc["comments"][0]["slide_id"] = a["id"]
    assert code(lambda: dm.normalize_document(doc)) == "invalid_input"
    doc["comments"][0]["slide_id"] = b["id"]
    doc["slides"][0]["elements"].append(doc["slides"][1]["elements"][-1].copy())
    assert code(lambda: dm.normalize_document(doc)) == "invalid_input"
    store.patch(document_id, 3, [{"op": "resolve_comment", "comment_id": made["comment_ids"][0]},
                                  {"op": "delete_slide", "slide_id": a["id"]}], "clean", "owner")
    only, = store.load(document_id)["comments"]
    assert only["id"] == made["comment_ids"][0] and only["resolved_at"].endswith("Z")


def test_branch_undo_uses_positions_not_revision_numbers(store):
    a, b = deck(store, "A"), deck(store, "Neighbour")
    store.patch(a, 1, [rename("B")], "p1", "agent")
    store.patch(a, 2, [rename("C")], "p2", "agent")
    undone = store.history(a, 3, "undo", "u1")
    assert (undone["restored"], undone["revision"], store.load(a)["title"]) == (2, 4, "B")
    assert undone["history"][0]["revision"] == 4 and undone["history"][0]["kind"] == "undo"
    assert store.history(a, 3, "undo", "u1") == {**undone, "replayed": True}
    assert store.revision(a) == {"revision": 4, "can_undo": True, "can_redo": True}
    store.patch(a, 4, [rename("D")], "p3", "agent")
    store = st.Store(store.state_dir)  # persisted state, not an in-memory stack
    assert code(lambda: store.history(a, 5, "redo", "r1")) == "nothing_to_redo"
    assert store.history(a, 5, "undo", "u2")["restored"] == 2 and store.load(a)["title"] == "B"
    assert store.history(a, 6, "undo", "u3")["restored"] == 1 and store.load(a)["title"] == "A"
    assert code(lambda: store.history(a, 7, "undo", "u4")) == "nothing_to_undo"
    assert store.history(a, 7, "redo", "r1")["restored"] == 2
    assert store.history(a, 8, "redo", "r2")["restored"] == 5 and store.load(a)["title"] == "D"
    assert store.load(a)["revision"] == 9
    assert store.revision(b) == {"revision": 1, "can_undo": False, "can_redo": False}


def test_200_step_boundary_and_receipts_survive_undo_redo_and_fork(store, monkeypatch, request):
    # This test drives over 400 real transactions in its disposable database.
    # Keep WAL open across them so closing the last connection does not force
    # a checkpoint on every edit. Other tests keep ordinary durability settings.
    connect = store._connect
    keeper = connect()
    request.addfinalizer(keeper.close)

    def connection():
        conn = connect()
        conn.execute("PRAGMA synchronous=OFF")
        return conn

    monkeypatch.setattr(store, "_connect", connection)
    document_id = deck(store, "state 1", slides=[])
    first = store.patch(document_id, 1, [rename("state 2")], "p1", "agent")
    for step in range(2, 203):
        store.patch(document_id, step, [rename(f"state {step + 1}")], f"p{step}", "agent")
    revision = 203
    for _ in range(200):
        result = store.history(document_id, revision, "undo", f"u{revision}")
        revision = result["revision"]
    assert result["restored"] == 3 and store.load(document_id)["title"] == "state 3"
    assert len(result["history"]) == 20 and [r["revision"] for r in result["history"]] == list(range(revision, revision - 20, -1))
    assert code(lambda: store.history(document_id, revision, "undo", "too far")) == "history_exhausted"
    assert store.revision(document_id) == {"revision": revision, "can_undo": False, "can_redo": True}
    assert store.patch(document_id, 1, [rename("state 2")], "p1", "agent") == {**first, "replayed": True}
    store.history(document_id, revision, "redo", "redo")
    store.history(document_id, revision + 1, "undo", "undo again")
    fork = store.patch(document_id, revision + 2, [rename("fork at the oldest state")], "fork", "agent")["revision"]
    assert store.history(document_id, fork, "undo", "undo the fork")["restored"] == 3
    assert store.flags(document_id) == {"can_undo": False, "can_redo": True}
    assert code(lambda: store.history(document_id, fork + 1, "undo", "exhausted")) == "history_exhausted"
    assert store._run(lambda conn: conn.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0]) == 2


def test_stale_change_and_idempotent_delete(store):
    document_id = deck(store)
    assert code(lambda: store.history(document_id, 9, "undo", "u")) == "stale_revision"
    assert code(lambda: store.delete(document_id, 1.0)) == "invalid_input"
    assert store.delete(document_id, 1, "delete") == {"deleted": True}
    assert st.Store(store.state_dir).delete(document_id, 1, "delete") == {"deleted": True}
    assert code(lambda: store.delete(document_id, 9, "delete")) == "request_conflict"
    assert code(lambda: store.load(document_id)) == "not_found"


def test_upload_survives_collection_before_attach_and_cleans_only_unpinned(store, monkeypatch):
    monkeypatch.setattr(st, "utcnow", lambda: "2026-12-14T12:00:00Z")
    document_id = deck(store, slides=[{}])
    slide = store.load(document_id)["slides"][0]["id"]
    data = image_bytes()
    media = store.add_media(document_id, data)
    assert media == {"id": media["id"], "mime": "image/png", "width": 40, "height": 20, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
    # The widget upload commits in one connection. A different worker collects
    # before the widget sends its patch, not after it has placed the image.
    peer = st.Store(store.state_dir)
    assert peer.collect(document_id) == 0
    assert peer.revision(document_id)["revision"] == 1
    put = {"op": "add_element", "slide_id": slide, "element": image(media["id"])}
    store.patch(document_id, 1, [put], "place", "owner")
    unused = store.add_media(document_id, image_bytes(width=13))["id"]
    store.history(document_id, 2, "undo", "undo")
    monkeypatch.setattr(st, "utcnow", lambda: "2026-12-15T12:00:00Z")
    assert peer.collect(document_id) == 1
    assert code(lambda: peer.media_bytes(document_id, unused)) == "not_found"
    assert peer.media_bytes(document_id, media["id"]) == ("image/png", data)  # redo pins it
    with pytest.raises(dm.DocError) as caught:
        store.patch(document_id, 3, [{**put, "element": image(unused)}], "expired", "owner")
    assert caught.value.code == "not_found" and caught.value.extra["index"] == 0
    store.history(document_id, 3, "redo", "redo")
    assert media["id"] in store.deck_snapshot(document_id)[1]
    store.history(document_id, 4, "undo", "again")
    store.patch(document_id, 5, [rename("new branch")], "fork", "owner")
    assert code(lambda: peer.media_bytes(document_id, media["id"])) == "not_found"


def test_oversize_write_rolls_back_redo_branch_media_and_receipt(store, monkeypatch):
    document_id = deck(store, slides=[{}])
    slide = store.load(document_id)["slides"][0]["id"]
    box = {"x": 0, "y": 0, "w": 40, "h": 20}
    kept = place(store, document_id, image_bytes(), 1, slide, box, "original")["media_id"]
    store.history(document_id, 2, "undo", "undo")
    with monkeypatch.context() as limited:
        limited.setattr(dm, "MAX_DOC_JSON", 150)
        assert code(lambda: place(store, document_id, image_bytes(width=7), 3, slide, box, "new image")) == "too_large"
    assert store.revision(document_id) == {"revision": 3, "can_undo": False, "can_redo": True}
    assert [row["id"] for row in store.media_rows(document_id)] == [kept]
    assert store.history(document_id, 3, "redo", "redo")["restored"] == 2
    assert list(store.deck_snapshot(document_id)[1]) == [kept]
    assert place(store, document_id, image_bytes(width=7), 4, slide, box, "new image")["revision"] == 5


def test_image_cap_checks_and_atomic_failure(store, monkeypatch):
    document_id = deck(store, slides=[{}])
    slide = store.load(document_id)["slides"][0]["id"]
    data = image_bytes()
    replacement = image_bytes(width=17)
    box = {"x": 0, "y": 0, "w": 40, "h": 20}
    assert code(lambda: place(store, document_id, data, 1, slide, {**box, "w": 0}, "bad")) == "invalid_input"
    assert store.media_rows(document_id) == [] and store.revision(document_id)["revision"] == 1
    monkeypatch.setattr(st, "MAX_MEDIA_TOTAL", max(len(data), len(replacement)))
    made = place(store, document_id, data, 1, slide, box, "image")
    assert place(store, document_id, data, 1, slide, box, "image") == {**made, "replayed": True}
    assert code(lambda: place(store, document_id, replacement, 2, slide, box, "over")) == "too_large"
    pending = store.add_media(document_id, replacement)["id"]  # allowed while the active deck is full
    assert code(lambda: store.add_media(document_id, replacement)) == "too_large"
    state = store.document_snapshot(document_id)
    assert len(state["media"]) == 2 and state["document"]["revision"] == 2
    put = {"op": "add_element", "slide_id": slide, "element": image(pending)}
    assert code(lambda: store.patch(document_id, 2, [rename("not saved"), put], "replace", "owner")) == "too_large"
    assert store.document_snapshot(document_id) == state
    remove = {"op": "delete_element", "slide_id": slide, "element_id": made["element_id"]}
    store.patch(document_id, 2, [put, remove], "replace", "owner")  # the final state fits
    assert store.deck_snapshot(document_id)[1] == {pending: ("image/png", replacement)}
    store.history(document_id, 3, "undo", "undo replacement")
    assert store.deck_snapshot(document_id)[1] == {made["media_id"]: ("image/png", data)}
    monkeypatch.setattr(dm, "MAX_IMAGE_BYTES", len(data) - 1)
    assert code(lambda: store.add_media(document_id, data)) == "too_large"


def test_signature_gates_pillow_and_rejects_truncated_supported_image(monkeypatch):
    from PIL import Image

    png, jpeg, tiff = (image_bytes(kind) for kind in ("PNG", "JPEG", "TIFF"))
    opened = []
    real_open = Image.open

    def observed(*args, **kwargs):
        opened.append(kwargs.get("formats"))
        return real_open(*args, **kwargs)

    monkeypatch.setattr(Image, "open", observed)
    assert code(lambda: st.check_image(tiff)) == "unsupported_format"
    assert code(lambda: st.check_image(b"not an image")) == "unsupported_format"
    assert opened == []
    assert st.check_image(png) == ("image/png", 40, 20)
    assert st.check_image(jpeg) == ("image/jpeg", 40, 20)
    assert code(lambda: st.check_image(png[:-20])) == "invalid_image"
    assert code(lambda: st.check_image(jpeg[:-15])) == "invalid_image"
    assert set(opened) == {("PNG",), ("JPEG",)}


def test_deleted_media_does_not_charge_active_ids_and_old_ids_still_obey_limit(store, monkeypatch):
    monkeypatch.setattr(dm, "MAX_MEDIA", 2)
    document_id = deck(store, slides=[{}])
    slide = store.load(document_id)["slides"][0]["id"]
    a, b, c = (image_bytes(width=w) for w in (7, 8, 9))
    first = place(store, document_id, a, 1, slide, {}, "A")
    store.patch(document_id, 2, [{"op": "delete_element", "slide_id": slide, "element_id": first["element_id"]}], "delete A", "owner")
    second = place(store, document_id, b, 3, slide, {}, "B")
    third = place(store, document_id, c, 4, slide, {}, "C")
    state, blobs = store.deck_snapshot(document_id)
    assert blobs == {second["media_id"]: ("image/png", b), third["media_id"]: ("image/png", c)}

    put = {"op": "add_element", "slide_id": slide, "element": image(first["media_id"])}
    assert code(lambda: store.patch(document_id, 5, [rename("not saved"), put], "reuse", "agent")) == "too_large"
    assert store.deck_snapshot(document_id) == (state, blobs)
    put["element"] = image(second["media_id"])
    store.patch(document_id, 5, [put], "reuse", "agent")  # a second placement of the same id still counts once
    assert store.deck_snapshot(document_id)[1] == blobs
    for revision in range(6, 10):  # undo still advances the revision counter
        store.history(document_id, revision, "undo", f"undo {revision}")
    assert store.deck_snapshot(document_id)[1] == {first["media_id"]: ("image/png", a)}


def test_media_history_trims_only_oldest_steps_and_keeps_pending_across_fork(store, monkeypatch):
    document_id = deck(store, slides=[{}])
    slide = store.load(document_id)["slides"][0]["id"]
    a, b, c, d = (image_bytes(width=w) for w in (7, 8, 9, 10))
    # Each pair fits; all three committed images cannot fit in history.
    cap = 2 * max(map(len, (a, b, c, d)))
    assert len(a) + len(b) + len(c) > cap
    monkeypatch.setattr(st, "MAX_RETAINED_MEDIA_TOTAL", cap)
    monkeypatch.setattr(dm, "MAX_MEDIA", 2)
    first = place(store, document_id, a, 1, slide, {}, "A")
    spare = store.add_media(document_id, d)["id"]
    second = store.add_media(document_id, b)["id"]
    assert code(lambda: store.add_media(document_id, c)) == "too_large"  # two independent pending ids

    def replace(media_id):
        return {"op": "update_element", "slide_id": slide, "element_id": first["element_id"], "set": {"media_id": media_id}}

    store.patch(document_id, 2, [rename("same image")], "name A", "agent")
    store.patch(document_id, 3, [replace(second)], "B", "owner")
    assert store.media_bytes(document_id, first["media_id"]) == ("image/png", a)
    third = store.add_media(document_id, c)["id"]
    store.patch(document_id, 4, [replace(third)], "C", "owner")

    def lost_source(_):
        pytest.fail("a replay must not read an old source file")

    assert store.add_image(document_id, 1, slide, "A", {}, lost_source) == {**first, "replayed": True}
    assert code(lambda: store.media_bytes(document_id, first["media_id"])) == "not_found"

    store = st.Store(store.state_dir)
    state = store.history(document_id, 5, "undo", "back to B")
    assert state["restored"] == 4 and store.deck_snapshot(document_id)[1] == {second: ("image/png", b)}
    assert code(lambda: store.history(document_id, 6, "undo", "too far")) == "history_exhausted"
    assert store.history(document_id, 6, "redo", "back to C")["restored"] == 5
    assert store.deck_snapshot(document_id)[1] == {third: ("image/png", c)}
    store.history(document_id, 7, "undo", "back again")
    store.patch(document_id, 8, [replace(third), rename("reuse from redo")], "fork from B", "owner")
    assert not store.flags(document_id)["can_redo"]
    assert store.deck_snapshot(document_id)[1] == {third: ("image/png", c)}
    assert store.media_bytes(document_id, spare) == ("image/png", d)  # still pending, not part of either branch
    store.patch(document_id, 9, [replace(spare)], "D", "owner")
    assert store.deck_snapshot(document_id)[1] == {spare: ("image/png", d)}
    assert code(lambda: store.media_bytes(document_id, second)) == "not_found"


def test_atomic_image_placement_needs_no_pending_slot_even_for_identical_bytes(store, monkeypatch):
    monkeypatch.setattr(dm, "MAX_MEDIA", 1)
    document_id = deck(store, slides=[{}])
    slide = store.load(document_id)["slides"][0]["id"]
    data = image_bytes()
    pending = store.add_media(document_id, data)["id"]
    assert code(lambda: store.add_media(document_id, data)) == "too_large"
    placed = place(store, document_id, data, 1, slide, {}, "place")
    placed_id = placed["media_id"]
    assert placed_id != pending and store.deck_snapshot(document_id)[1] == {placed_id: ("image/png", data)}
    assert code(lambda: store.add_media(document_id, data)) == "too_large"
    store.history(document_id, 2, "undo", "undo")
    store.patch(document_id, 3, [{"op": "add_element", "slide_id": slide, "element": image(pending)}], "fork", "owner")
    assert store.deck_snapshot(document_id)[1] == {pending: ("image/png", data)}
    assert code(lambda: store.media_bytes(document_id, placed_id)) == "not_found"


def test_office_line_breaks_round_trip_and_other_invalid_xml_is_refused_on_edit(store):
    raw = "One < 2\v\tпауза\u0085\r🙂\r\nDone"
    document_id = deck(store, slides=[{"elements": [text(runs=[{"text": raw, "italic": True}])]}])
    doc = store.load(document_id)
    slide, = doc["slides"]
    original, = slide["elements"]
    expected = raw.replace("\v", "\n")
    assert original["runs"] == [{"text": expected, "italic": True}]
    copied = store.install(*fl.parse_bundle(st.dumps(store.portable(document_id)).encode("utf-8")))
    assert store.load(copied["document_id"])["slides"][0]["elements"][0]["runs"] == original["runs"]
    imported = fl.import_pptx(fl.pptx_bytes(doc, lambda _: None))
    runs = imported["slides"][0]["elements"][0]["runs"]
    assert "".join(run["text"] for run in runs) == expected.replace("\r\n", "\n").replace("\r", "\n")

    where = {"op": "update_element", "slide_id": slide["id"], "element_id": original["id"]}
    for invalid in ("\x00", "\x0c", "\x1f", "\ufffe", "\uffff"):
        ops = [rename("not saved"), {**where, "set": {"runs": [{"text": "x" + invalid}]}}]
        with pytest.raises(dm.DocError) as caught:
            store.patch(document_id, 1, ops, "retry", "owner")
        assert caught.value.code == "invalid_input" and caught.value.extra["index"] == 1
        assert caught.value.extra["path"].endswith("runs[0].text")
        assert store.load(document_id) == doc
    for op in (rename("Title\x00"), {**where, "set": {"style": {"font": "Arial\x00"}}},
               {**where, "set": {"runs": [{"text": "X", "font": "Arial\x00"}]}}):
        assert code(lambda: store.patch(document_id, 1, [op], "retry", "owner")) == "invalid_input"
        assert store.load(document_id) == doc
    store.patch(document_id, 1, [{**where, "set": {"runs": [{"text": raw}]}}], "retry", "owner")
    assert store.load(document_id)["slides"][0]["elements"][0]["runs"] == [{"text": expected}]


def test_portable_round_trip_revisions_ids_comments_and_images(store):
    document_id = deck(store, slides=[{}])
    slide = store.load(document_id)["slides"][0]["id"]
    data = image_bytes()
    placed = place(store, document_id, data, 1, slide, {"x": 0, "y": 0, "w": 40, "h": 20}, "image")
    store.add_media(document_id, image_bytes(width=9))
    where = {"slide_id": slide, "element_id": placed["element_id"]}
    note = store.patch(document_id, 2, [{"op": "update_element", **where, "set": {"x": 7}, "manual": True},
                                        {"op": "add_comment", **where, "text": "Image note"}], "manual", "owner")
    original = st.dumps(store.portable(document_id)).encode("utf-8")
    assert set(json.loads(original)["media"]) == {placed["media_id"]}
    fresh, media = fl.parse_bundle(original)
    loaded = store.install(fresh, media)
    loaded_id = loaded["document_id"]
    assert loaded_id != document_id and loaded["revision"] == 1
    view = st.Store(store.state_dir).document_snapshot(loaded_id)
    doc = view["document"]
    assert doc["revision"] == 1 and view["can_undo"] is view["can_redo"] is False
    assert store.revision(loaded_id)["revision"] == 1
    s, = doc["slides"]
    e, = s["elements"]
    c, = doc["comments"]
    assert (s["id"] != slide, e["id"] != placed["element_id"], e["media_id"] != placed["media_id"], c["id"] != note["comment_ids"][0]) == (True,) * 4
    assert (e["x"], e["guard"], c["slide_id"], c["element_id"], c["text"]) == (7, ["x"], s["id"], e["id"], "Image note")
    assert c["author"] == "owner" and c["imported"] is True
    assert "imported" not in store.load(document_id)["comments"][0]
    assert store.media_bytes(loaded_id, e["media_id"]) == ("image/png", data)
    assert code(lambda: store.media_bytes(document_id, e["media_id"])) == "not_found"
    store.patch(loaded_id, 1, [rename("from rev 1")], "edit-new-copy", "owner")
    assert store.load(loaded_id)["revision"] == 2 and store.load(document_id)["revision"] == 3


def test_portable_near_json_limit_reserves_origin_for_all_local_notes(store, monkeypatch):
    document_id = deck(store, slides=[{}])
    slide = store.load(document_id)["slides"][0]["id"]
    note = {"op": "add_comment", "slide_id": slide, "text": "Résumé"}
    first, = store.patch(document_id, 1, [note], "mine", "owner")["comment_ids"]
    store.patch(document_id, 2, [{"op": "resolve_comment", "comment_id": first}, note], "another", "agent")
    original_size = len(st.dumps(store.load(document_id)).encode("utf-8"))
    # At a small byte-exact stand-in for 8 MiB, the copy will mark both notes,
    # including the resolved one. One byte beyond the remaining space is refused.
    cap = original_size + 2 * len(',"imported":true') + 1
    monkeypatch.setattr(dm, "MAX_DOC_JSON", cap)
    store.patch(document_id, 3, [rename("Deck!")], "fits", "owner")
    result = store.install(*fl.parse_bundle(st.dumps(store.portable(document_id)).encode("utf-8")))
    copied = store.load(result["document_id"])
    assert len(st.dumps(copied).encode("utf-8")) == cap
    assert [(c["author"], c["imported"], c["resolved_at"] is not None) for c in copied["comments"]] == [
        ("owner", True, True), ("agent", True, False)]
    assert code(lambda: store.patch(document_id, 4, [rename("Deck!!")], "overflow", "owner")) == "too_large"
    assert store.load(document_id)["title"] == "Deck!"
    store.patch(result["document_id"], 1, [rename("Copy!")], "same size", "owner")


def test_pptx_preview_keeps_bytes_across_reopen_and_expires_without_next_upload(store, monkeypatch):
    monkeypatch.setattr(st, "utcnow", lambda: "2026-12-14T12:00:00Z")
    # The §7 shape includes actual converter image bytes, not a transcribed data URL.
    data = image_bytes()
    raw = image("unused")
    del raw["media_id"]
    payload = {"size": {"w": 1920, "h": 1080}, "slides": [{"background": None, "elements": [
        text("On the slide"), {**raw, "media": data, "mime": "image/png", "fit": "cover", "rotation": 0},
    ]}], "warnings": [{"code": "unsupported_font", "message": "fallback", "slide_index": 0}]}
    preview = store.save_import(payload)
    never_applied = store.save_import(payload)
    store = st.Store(store.state_dir)
    assert store.load_import(preview) == payload

    def builder(parsed):
        assert parsed == payload
        return fl.deck_from_import(parsed, "Imported")

    result = store.apply_import(preview, builder)
    assert result["revision"] == 1 and not result["replayed"]
    doc, assets = store.deck_snapshot(result["document_id"])
    assert doc["title"] == "Imported" and list(assets.values()) == [("image/png", data)]
    assert store.apply_import(preview, lambda _: pytest.fail("repeat must not build")) == {**result, "replayed": True}
    monkeypatch.setattr(st, "utcnow", lambda: "2026-12-15T12:00:00Z")
    assert code(lambda: store.load_import(preview)) == "not_found"
    assert code(lambda: store.apply_import(never_applied, lambda _: pytest.fail("expired preview must not build"))) == "not_found"
    assert len(store.list_documents()["documents"]) == 1


def test_deleting_imported_deck_removes_only_its_applied_preview(store):
    payload = {"slides": [{"elements": [text("Preview text")]}], "warnings": []}
    linked, independent = store.save_import(payload), store.save_import(payload)
    result = store.apply_import(linked, lambda data: fl.deck_from_import(data, "Imported"))
    assert code(lambda: store.delete(result["document_id"], 2, "delete")) == "stale_revision"
    assert store.load_import(linked) == payload
    assert store.delete(result["document_id"], 1, "delete") == {"deleted": True}
    assert code(lambda: store.load_import(linked)) == "not_found"
    assert code(lambda: store.apply_import(linked, lambda _: pytest.fail("deleted preview must not build"))) == "not_found"
    assert store.load_import(independent) == payload
    assert store.apply_import(independent, lambda data: fl.deck_from_import(data, None))["revision"] == 1


@pytest.mark.parametrize("portable", [False, True], ids=["pptx", "portable"])
def test_import_decodes_images_before_acquiring_the_writer_lock(store, monkeypatch, portable):
    data = image_bytes()
    item = {**image("unused"), "media": data}
    del item["media_id"]
    payload = {"slides": [{"elements": [item]}], "warnings": []}
    check_image = st.check_image
    decoded = []

    def check_outside_write(blob):
        conn = sqlite3.connect(store.path, timeout=0)
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.rollback()
        finally:
            conn.close()
        decoded.append(blob)
        return check_image(blob)

    monkeypatch.setattr(st, "check_image", check_outside_write)
    if portable:
        result = store.install(*fl.deck_from_import(payload, "Portable"))
    else:
        preview = store.save_import(payload)
        result = store.apply_import(preview, lambda value: fl.deck_from_import(value, "PPTX"))
        assert store.apply_import(preview, lambda _: pytest.fail("replay built another copy")) == {**result, "replayed": True}
    assert decoded == [data]
    assert list(store.deck_snapshot(result["document_id"])[1].values()) == [("image/png", data)]


@pytest.mark.parametrize("interruption", ["winner", "winner_then_rejected_title", "winner_deleted", "expired"])
def test_pptx_apply_rechecks_preview_after_preparing_a_copy(store, monkeypatch, interruption):
    monkeypatch.setattr(st, "utcnow", lambda: "2026-12-14T12:00:00Z")
    preview = store.save_import({"slides": [{"elements": [text()]}], "warnings": []})
    original_connect = store._connect

    def connect():
        conn = original_connect()
        conn.execute("PRAGMA busy_timeout=0")
        return conn

    monkeypatch.setattr(store, "_connect", connect)
    winner = None

    def build(payload):
        nonlocal winner
        if interruption == "expired":
            monkeypatch.setattr(st, "utcnow", lambda: "2026-12-15T12:00:00Z")
        else:
            winner = store.apply_import(preview, lambda value: fl.deck_from_import(value, "Winner"))
            if interruption == "winner_deleted":
                store.delete(winner["document_id"], 1)
        title = "" if interruption == "winner_then_rejected_title" else "Loser"
        return fl.deck_from_import(payload, title)

    if interruption in ("expired", "winner_deleted"):
        assert code(lambda: store.apply_import(preview, build)) == "not_found"
        assert store.list_documents()["documents"] == []
    else:
        assert store.apply_import(preview, build) == {**winner, "replayed": True}
        assert [doc["title"] for doc in store.list_documents()["documents"]] == ["Winner"]


def test_pptx_apply_preserves_preview_after_failed_import(store, monkeypatch):
    data = image_bytes()
    item = {**image("unused"), "media": data}
    del item["media_id"]
    payload = {"slides": [{"elements": [item]}], "warnings": []}
    preview = store.save_import(payload)

    def fail_after_image_insert(*_):
        raise dm.DocError("too_large", "simulate a snapshot rejected after inserting media")

    def build(value):
        return fl.deck_from_import(value, "Retry")

    with monkeypatch.context() as m:
        m.setattr(store, "_insert_new", fail_after_image_insert)
        assert code(lambda: store.apply_import(preview, build)) == "too_large"
    assert store.load_import(preview) == payload
    assert store.list_documents()["documents"] == []
    assert store._run(lambda conn: conn.execute("SELECT COUNT(*) FROM media").fetchone()) == (0,)
    result = store.apply_import(preview, build)
    assert not result["replayed"]
    assert list(store.deck_snapshot(result["document_id"])[1].values()) == [("image/png", data)]
