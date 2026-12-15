"""The model-facing page stream and widget-facing requests over a real Slides store."""
from __future__ import annotations

import asyncio
import importlib.util
import io
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlencode
from zipfile import ZipFile

import pytest
import yaml
from PIL import Image
from starlette.requests import Request

PAYLOAD = Path(__file__).resolve().parents[2] / "skills" / "slides"
SPEC = importlib.util.spec_from_file_location("slides_api_test_plugin", PAYLOAD / "plugin.py",
                                             submodule_search_locations=[str(PAYLOAD)])
plugin = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = plugin
SPEC.loader.exec_module(plugin)


@pytest.fixture
def api(tmp_path, monkeypatch):
    store = plugin.st.Store(tmp_path / "state")
    monkeypatch.setattr(plugin, "_STORE", store)
    return store


def text(value="A slide", **extra):
    return {"type": "text", "x": 3, "y": 5, "w": 300, "h": 90, "runs": [{"text": value}], **extra}


def png(color="red"):
    buffer = io.BytesIO()
    Image.new("RGB", (4, 3), color).save(buffer, "PNG")
    return buffer.getvalue()


def tool(name, **args):
    return json.loads(next(fn for short, fn, *_ in plugin.TOOLS if short == "slides_" + name)(**args))


def route(name, *, query=None, body=None, chunks=None):
    method, handler = next((methods[0], fn) for path, fn, methods in plugin.ROUTES if path == name)
    data = chunks if chunks is not None else [b"" if body is None else json.dumps(body).encode()]
    messages = iter({"type": "http.request", "body": chunk, "more_body": i + 1 < len(data)}
                    for i, chunk in enumerate(data))

    async def receive():
        return next(messages)

    return asyncio.run(handler(Request({"type": "http", "method": method,
                                       "query_string": urlencode(query or {}).encode()}, receive)))


def pages(name, **args):
    cursor = None
    seen = set()
    for _ in range(100):
        raw = next(fn for short, fn, *_ in plugin.TOOLS if short == "slides_" + name)(**args, **({} if cursor is None else {"cursor": cursor}))
        page = json.loads(raw)
        assert page["ok"] is True, page
        assert len(raw) <= plugin.fl.PAGE_CHARS
        yield page
        if page["complete"]:
            assert "next_cursor" not in page
            return
        cursor = page["next_cursor"]
        assert cursor not in seen
        seen.add(cursor)
    pytest.fail("pagination did not finish")


def test_read_reassembles_all_slides_runs_and_comments_at_one_revision(api):
    heavy = text(rotation=7, style={"font": "Georgia", "size": 22}, runs=[
        {"text": f"{i:03d}\n🙂", "bold": True, "font": "漢" * 108} for i in range(200)
    ])
    solo = tool("create", title="Only one large box", slides=[{"elements": [heavy]}])
    solo_pages = list(pages("read", document_id=solo["document_id"]))
    assert len(solo_pages) > 1 and len(solo_pages[-1]["slides"][0]["elements"]) == 1

    created = tool("create", title="Exact read", slides=[{}, {"elements": [heavy, text("after")]}, {},
                                                         {"elements": [text("final")]}])
    document_id = created["document_id"]
    slide_id = created["created"][1]["slide_id"]
    ops = [{"op": "add_comment", "slide_id": slide_id, "text": f"Comment {i}: " + "\n🙂" * 800} for i in range(14)]
    changed = tool("patch", document_id=document_id, expected_revision=1, request_id="notes", ops=ops)
    assert changed["revision"] == 2
    source = api.load(document_id)
    slides, fragments, comments = {}, {}, []
    continued = 0
    for page in pages("read", document_id=document_id):
        assert page["document"]["revision"] == 2 and page["can_undo"]
        continued += bool(page.get("continued"))
        for slide in page.get("slides", []):
            gathered = slides.setdefault(slide["id"], {**slide, "elements": []})
            for element in slide["elements"]:
                key = (slide["id"], element["id"])
                if key not in fragments:
                    fragments[key] = {**element, "runs": []}
                    gathered["elements"].append(fragments[key])
                assert {k: v for k, v in element.items() if k != "runs"} == {
                    k: v for k, v in fragments[key].items() if k != "runs"
                }
                fragments[key]["runs"].extend(element["runs"])
        comments.extend(page.get("comments", []))
    assert continued > 1
    assert list(slides.values()) == source["slides"]
    assert comments == source["comments"]


def test_cursor_cannot_mix_decks_revisions_or_invalid_positions(api):
    slides = [{"elements": [text("🍉" * 1999) for _ in range(11)]}]
    one = tool("create", title="One", slides=slides)["document_id"]
    two = tool("create", title="Two", slides=slides)["document_id"]
    cursor = tool("read", document_id=one)["next_cursor"]
    for invalid in (True, "", cursor.rsplit(":", 1)[0] + ":s0.99.0", cursor.rsplit(":", 1)[0] + ":s0.0.99"):
        assert tool("read", document_id=one, cursor=invalid)["error"]["code"] == "invalid_input"
    assert tool("read", document_id=two, cursor=cursor)["error"]["code"] == "invalid_input"
    assert tool("patch", document_id=one, expected_revision=1, request_id="rename",
                ops=[{"op": "set_document", "set": {"title": "Updated"}}])["ok"]
    latest = tool("read", document_id=one, cursor=cursor)["error"]
    assert (latest["code"], latest["current_revision"]) == ("stale_cursor", 2)


def test_list_pages_and_large_write_receipt_have_no_omissions(api):
    for i in range(80):
        api.create(f"{i:02d}" + "Ж" * 190, None, None)
    result = list(pages("list"))
    assert len(result) > 1
    assert [doc for page in result for doc in page["documents"]] == api.list_documents()["documents"]
    for attempt in range(2):
        answer = tool("create", title="Many", request_id="many", slides=[{"elements": [text(), text()]}] * 200)
        assert len(answer["created"]) == 200 and len({i for row in answer["created"] for i in row["element_ids"]}) == 400
        assert answer["replayed"] == bool(attempt)
        assert "created_omitted" not in answer
    assert tool("list", cursor=result[0]["next_cursor"])["error"]["code"] == "stale_cursor"


def test_pptx_preview_pages_keep_warnings_without_decoding_pictures_again(api, monkeypatch):
    slides = [{"background": None, "elements": []} for _ in range(42)]
    red, blue = png(), png("blue")
    picture = {"type": "image", "x": 0, "y": 0, "w": 4, "h": 3, "media": red, "mime": "image/png"}
    slides[0]["elements"] = [picture]
    slides[-1]["elements"] = [text("late text " * 18), dict(picture, x=13), dict(picture, media=blue)]
    warnings = [{"code": "fixture_loss", "message": f"Loss {i}: " + "é" * 300, "slide_index": 41} for i in range(110)]
    calls, checked, decoded = [], [], []

    def convert(data):
        calls.append(data)
        return {"size": {"w": 1920, "h": 1080}, "slides": slides, "warnings": warnings}

    check_image, b64decode = plugin.st.check_image, plugin.st.base64.b64decode

    def check(data):
        checked.append(data)
        return check_image(data)

    def decode(*args, **kwargs):
        decoded.append(b64decode(*args, **kwargs))
        return decoded[-1]

    monkeypatch.setattr(plugin.fl, "import_pptx", convert)
    monkeypatch.setattr(plugin.st, "check_image", check)
    monkeypatch.setattr(plugin.st.base64, "b64decode", decode)
    output = api.state_dir / "outputs"
    output.mkdir()
    source = output / "source.pptx"
    source.write_bytes(b"PK\x03\x04 fixture")
    first = tool("import", action="preview", path=str(source))
    assert not first["complete"] and not api.list_documents()["documents"]
    assert checked == [red, blue] and not decoded
    preview = list(pages("import", action="preview", import_id=first["import_id"]))
    assert preview[0] == first
    assert [row for page in preview for row in page.get("warnings", [])] == warnings
    assert [row["index"] for page in preview for row in page.get("slides", [])] == list(range(42))
    assert preview[-1]["slides"][-1]["excerpt"]
    assert calls == [source.read_bytes()]
    assert not decoded and checked == [red, blue]
    with monkeypatch.context() as patch:
        patch.setattr(plugin.fl, "preview_outline", lambda _: pytest.fail("a warning page does not need the outline"))
        assert tool("import", action="preview", import_id=first["import_id"], cursor=first["next_cursor"]) == preview[1]

    widget_preview = route("upload", query={"purpose": "pptx"}, chunks=[source.read_bytes()])
    assert widget_preview.status_code == 200
    seen = json.loads(widget_preview.body)
    assert seen["warnings"] == warnings and len(seen["slides"]) == 42
    assert seen["slides"] == [row for page in preview for row in page.get("slides", [])]
    assert checked == [red, blue] * 2 and not decoded
    assert not api.list_documents()["documents"]
    imported = [tool("import", action="apply", import_id=first["import_id"], title="New copy"),
                json.loads(route("import", body={"import_id": seen["import_id"]}).body)]
    for done in imported:
        assert done["ok"] and not done["replayed"] and done["revision"] == 1
        deck = api.load(done["document_id"])
        red_id, blue_id = (item["media_id"] for item in deck["slides"][-1]["elements"][1:])
        assert deck["slides"][0]["elements"][0]["media_id"] == red_id and len(api.media_rows(deck["id"])) == 2
        assert api.media_bytes(deck["id"], red_id) == ("image/png", red)
        assert api.media_bytes(deck["id"], blue_id) == ("image/png", blue)
    assert imported[0]["document_id"] != imported[1]["document_id"]
    assert decoded == [red, blue] * 2 and checked == [red, blue] * 4
    assert json.loads(route("import", body={"import_id": first["import_id"]}).body) == {**imported[0], "replayed": True}
    assert decoded == [red, blue] * 2 and checked == [red, blue] * 4


def test_agent_files_stay_in_task_and_exports_never_overwrite(api, tmp_path):
    workspace = tmp_path / "work"
    workspace.mkdir()
    (workspace / "picture.png").write_bytes(png())
    (workspace / "hidden.png").write_bytes(png())
    outside = tmp_path / "outside.png"
    outside.write_bytes(png())
    (workspace / "link.png").symlink_to(outside)
    ctx = SimpleNamespace(workspace_root=workspace, is_workspace_mode=lambda: True,
                          task_metadata={"task_contract": {"resource_policy": {"protected_artifacts": [
                              {"id": "fixture", "paths": ["hidden.png"]}
                          ]}}})
    created = tool("create", title="Deck", slides=[{}])
    deck_id, slide = created["document_id"], created["created"][0]["slide_id"]
    args = {"ctx": ctx, "document_id": deck_id, "slide_id": slide, "expected_revision": 1, "request_id": "image"}
    for path, code in [("hidden.png", "task_policy_blocked"), ("link.png", "outside_allowed_roots")]:
        assert tool("image", path=path, **args)["error"]["code"] == code
    assert tool("image", path="picture.png", w="10", **args)["error"]["path"] == "w"
    placed = tool("image", path="picture.png", w=20, **args)
    assert (placed["revision"], placed["width"], placed["height"]) == (2, 4, 3)
    assert tool("patch", document_id=deck_id, expected_revision=2, request_id="discussion",
                ops=[{"op": "add_comment", "slide_id": slide, "text": "Internal comment"}])["ok"]
    args = {"document_id": deck_id, "format": "pptx", "filename": "deck.PPTX"}
    first = tool("export", **args)
    path = Path(first["path"])
    assert path.name == "deck.pptx"
    before = path.read_bytes()
    with ZipFile(io.BytesIO(before)) as archive:
        assert "ppt/slides/slide1.xml" in archive.namelist()
        assert all(b"Internal comment" not in archive.read(name) for name in archive.namelist())
    assert tool("export", **args)["error"]["code"] == "already_exists" and path.read_bytes() == before
    assert tool("export", **{**args, "filename": "../elsewhere.pptx"})["error"]["code"] == "invalid_input"
    bundle = route("export", query={"document_id": deck_id, "format": "bundle"})
    assert json.loads(bundle.body)["document"]["comments"][0]["text"] == "Internal comment"
    copy = json.loads(route("upload", query={"purpose": "bundle"}, chunks=[bundle.body]).body)
    assert copy["ok"] and copy["document_id"] != deck_id and copy["revision"] == 1
    original, copied = (list(pages("read", document_id=key))[-1]["comments"][0]
                        for key in (deck_id, copy["document_id"]))
    assert original["author"] == copied["author"] == "agent" and original["id"] != copied["id"]
    assert "imported" not in original and copied["imported"] is True


def test_agent_image_and_pptx_respect_longest_executor_policy_mapping(api, tmp_path, monkeypatch):
    workspace = tmp_path / "room"
    protected = workspace / "narrow" / "protected"
    protected.mkdir(parents=True)
    broad_neighbour = workspace / "remapped" / "protected"
    broad_neighbour.mkdir(parents=True)
    for folder in (protected, broad_neighbour):
        (folder / "picture.png").write_bytes(png())
        (folder / "deck.pptx").write_bytes(b"synthetic deck")
    ctx = SimpleNamespace(workspace_root=workspace, is_workspace_mode=lambda: True,
                          workspace_executor_ref=lambda: {"workspace_backend_path": "/task", "workspace_host_path": workspace,
                              "path_mappings": [{"backend_path": "/task/remapped", "host_path": workspace / "narrow"}]},
                          task_metadata={"task_contract": {"resource_policy": {"protected_artifacts": [
                              {"id": "synthetic hold", "paths": "/task/remapped/protected", "allow": ["hash"]}
                          ]}}})
    converted = []

    def convert(data):
        converted.append(data)
        return {"size": {"w": 1920, "h": 1080}, "slides": [], "warnings": []}

    monkeypatch.setattr(plugin.fl, "import_pptx", convert)
    created = tool("create", title="Policy", slides=[{}])
    args = {"ctx": ctx, "document_id": created["document_id"], "slide_id": created["created"][0]["slide_id"],
            "expected_revision": 1, "request_id": "image"}
    assert tool("image", path="narrow/protected/picture.png", **args)["error"]["code"] == "task_policy_blocked"
    assert tool("import", ctx=ctx, path=str(protected / "deck.pptx"), action="preview")["error"]["code"] == "task_policy_blocked"
    assert api.revision(created["document_id"])["revision"] == 1 and not converted
    assert tool("image", path="remapped/protected/picture.png", **args)["revision"] == 2
    assert tool("import", ctx=ctx, path="remapped/protected/deck.pptx", action="preview")["ok"]
    assert converted == [b"synthetic deck"]


@pytest.mark.parametrize(("spelling", "variant"), [("Reference", "reference"), ("Café", "Cafe\u0301")],
                         ids=["case", "unicode"])
def test_agent_policy_uses_native_file_and_directory_identity(api, tmp_path, monkeypatch, spelling, variant):
    workspace = tmp_path / "work"
    folder = workspace / spelling / "nested"
    folder.mkdir(parents=True)
    (folder / "deck.pptx").write_bytes(b"protected fixture")
    image = workspace / f"{spelling}.png"
    image.write_bytes(png())
    other_image = workspace / f"{variant}.png"
    other_folder = workspace / variant / "nested"
    same_image = other_image.exists()
    same_folder = other_folder.exists()
    if not same_image:
        other_image.write_bytes(png())
    if not same_folder:
        other_folder.mkdir(parents=True)
        (other_folder / "deck.pptx").write_bytes(b"distinct neighbour")
    ctx = SimpleNamespace(workspace_root=workspace, is_workspace_mode=lambda: True,
                          task_contract={"resource_policy": {"protected_artifacts": [
                              {"id": "image fixture", "paths": image.name},
                              {"id": "directory fixture", "paths": str(folder.parent)},
                          ]}})
    converted = []

    def convert(data):
        converted.append(data)
        return {"size": {"w": 1920, "h": 1080}, "slides": [], "warnings": []}

    monkeypatch.setattr(plugin.fl, "import_pptx", convert)
    created = tool("create", title="Filesystem policy", slides=[{}])
    args = {"ctx": ctx, "document_id": created["document_id"], "slide_id": created["created"][0]["slide_id"],
            "expected_revision": 1, "request_id": "image"}
    image_result = tool("image", path=other_image.name, **args)
    preview = tool("import", action="preview", ctx=ctx, path=str(other_folder / "deck.pptx"))
    for result, alias in [(image_result, same_image), (preview, same_folder)]:
        if alias:
            assert result["error"]["code"] == "task_policy_blocked"
        else:
            assert result["ok"]
    assert api.revision(created["document_id"])["revision"] == (1 if same_image else 2)
    assert converted == ([] if same_folder else [b"distinct neighbour"])


def test_agent_image_policy_follows_hardlink_identity(api, tmp_path):
    workspace = tmp_path / "work"
    workspace.mkdir()
    image = workspace / "fixture.png"
    image.write_bytes(png())
    alias = workspace / "linked.png"
    try:
        alias.hardlink_to(image)
    except OSError as exc:
        pytest.skip(f"hard links unavailable on this test filesystem: {exc}")
    ctx = SimpleNamespace(workspace_root=workspace, is_workspace_mode=lambda: True,
                          task_contract={"resource_policy": {"protected_artifacts": [{"paths": image.name}]}})
    created = tool("create", title="File identity", slides=[{}])
    result = tool("image", ctx=ctx, document_id=created["document_id"], slide_id=created["created"][0]["slide_id"],
                  expected_revision=1, request_id="image", path=alias.name)
    assert result["error"]["code"] == "task_policy_blocked"
    assert api.revision(created["document_id"])["revision"] == 1


def test_image_replay_uses_original_arguments_and_receipt_without_reading_source(api, monkeypatch):
    created = tool("create", title="Replay", slides=[{}])
    deck_id = created["document_id"]
    output = api.state_dir / "outputs"
    output.mkdir()
    source = output / "image.jpg"
    buffer = io.BytesIO()
    orientation = Image.Exif()
    orientation[274] = 6
    Image.new("RGB", (24, 12), "red").save(buffer, "JPEG", exif=orientation)
    original = buffer.getvalue()
    source.write_bytes(original)
    args = {"document_id": deck_id, "slide_id": created["created"][0]["slide_id"],
            "expected_revision": 1, "request_id": "image", "path": str(source), "w": 60}
    made = tool("image", **args)
    assert (made["revision"], made["width"], made["height"]) == (2, 12, 24)
    assert api.media_bytes(deck_id, made["media_id"]) == ("image/jpeg", original)
    element, = api.load(deck_id)["slides"][0]["elements"]
    assert (element["w"], element["h"]) == (60, 120)
    monkeypatch.setattr(plugin.fl, "read_input", lambda *_: pytest.fail("replay must not read the source"))
    source.write_bytes(png())
    assert tool("image", **args) == {**made, "replayed": True}
    source.unlink()
    assert tool("image", **args) == {**made, "replayed": True}
    for changed in ({"path": str(source) + "2"}, {"x": 0}, {"expected_revision": 2}, {"slide_id": "invalid"}):
        assert tool("image", **{**args, **changed})["error"]["code"] == "request_conflict"
    assert api.revision(deck_id)["revision"] == 2 and len(api.media_rows(deck_id)) == 1


def test_image_rechecks_receipt_after_peer_commits_during_file_read(api, monkeypatch):
    created = tool("create", title="Peer", slides=[{}])
    deck_id = created["document_id"]
    slide = created["created"][0]["slide_id"]
    peer = plugin.st.Store(api.state_dir)
    receipt = []

    def read(*_):
        receipt.append(peer.add_image(deck_id, 1, slide, "parallel", {"path": "fixture.png"}, lambda _: png()))
        return png()

    monkeypatch.setattr(plugin.fl, "read_input", read)
    answer = tool("image", document_id=deck_id, slide_id=slide, expected_revision=1, request_id="parallel", path="fixture.png")
    assert answer == {**receipt[0], "ok": True, "replayed": True}
    assert api.revision(deck_id)["revision"] == 2 and len(api.media_rows(deck_id)) == 1


def test_owner_create_locks_title_and_request_id_is_bound_to_origin(api):
    args = {"title": "My title", "request_id": "owner create"}
    created = json.loads(route("create", body=args).body)
    deck_id = created["document_id"]
    assert json.loads(route("create", body=args).body) == {**created, "replayed": True}
    assert tool("create", **args)["error"]["code"] == "request_conflict"
    assert tool("create", title="Fake owner", actor="owner")["error"]["code"] == "invalid_input"
    assert tool("read", document_id=deck_id)["document"]["guard"] == ["title"]
    rename = {"document_id": deck_id, "expected_revision": 1, "request_id": "rename", "ops": [
        {"op": "set_document", "set": {"title": "New title"}}]}
    assert tool("patch", **rename)["error"]["code"] == "guarded_fields"
    unlock = {**rename, "request_id": "unlock", "ops": [{"op": "set_guard", "remove": ["title"]}]}
    assert json.loads(route("patch", body=unlock).body)["ok"]
    assert tool("patch", **{**rename, "expected_revision": 2})["revision"] == 3
    agent_id = tool("create", title="Agent title")["document_id"]
    assert tool("patch", **{**rename, "document_id": agent_id})["revision"] == 2


def test_widget_route_contract_uses_typed_errors_and_atomic_store(api, monkeypatch):
    deck = json.loads(route("create", body={"title": "Widget", "slides": [{}]}).body)
    deck_id, slide_id = deck["document_id"], deck["created"][0]["slide_id"]
    q = {"document_id": deck_id}
    assert json.loads(route("session").body)["documents"][0]["id"] == deck_id
    assert json.loads(route("revision", query=q).body) == {"ok": True, "revision": 1, "can_undo": False, "can_redo": False}
    assert json.loads(route("document", query=q).body)["document"]["slides"][0]["id"] == slide_id
    uploaded = json.loads(route("upload", query={**q, "purpose": "image"}, chunks=[png()[:6], png()[6:]]).body)
    media_id = uploaded["media"]["id"]
    assert route("media", query={**q, "media_id": media_id}).body == png()
    assert route("media", query={"document_id": "d_" + "0" * 12, "media_id": media_id}).status_code == 404
    patch = {**q, "expected_revision": 1, "request_id": "add", "ops": [
        {"op": "add_element", "slide_id": slide_id, "manual": True, "element": text()}
    ]}
    assert json.loads(route("patch", body=patch).body)["revision"] == 2
    history = {**q, "expected_revision": 2, "request_id": "undo", "action": "undo"}
    assert json.loads(route("history", body=history).body)["kind"] == "undo"
    delete = {**q, "expected_revision": 3, "request_id": "delete"}
    for _ in range(2):
        assert json.loads(route("delete", body=delete).body) == {"ok": True, "deleted": True}
    monkeypatch.setitem(plugin.UPLOAD_LIMITS, "image", 5)
    for response, status, code in [
        (route("export", query={"document_id": "wrong", "format": "pptx"}), 400, "invalid_input"),
        (route("export", query={**q, "format": "pptx"}), 404, "not_found"),
        (route("media", query=q), 400, "invalid_input"),
        (route("media", query={"media_id": media_id}), 400, "invalid_input"),
        (route("patch", chunks=[b"{"]), 400, "invalid_input"),
        (route("upload", query={**q, "purpose": "image"}, chunks=[b"1234", b"56"]), 400, "too_large"),
    ]:
        error = json.loads(response.body)
        assert (response.status_code, error["ok"], error["code"]) == (status, False, code)
        assert error["message"]


def test_registration_and_reader_are_discoverable(tmp_path):
    manifest_text = (PAYLOAD / "SKILL.md").read_text(encoding="utf-8")
    manifest = yaml.safe_load(manifest_text.split("---", 2)[1])
    api = SimpleNamespace(tools={}, routes={}, tabs=[], get_state_dir=lambda: tmp_path / "registered",
                          log=lambda *_: None, on_unload=lambda _: None)
    api.register_tool = lambda name, handler, **kwargs: api.tools.update({name: kwargs})
    api.register_route = lambda name, handler, **kwargs: api.routes.update({name: kwargs["methods"]})
    api.register_ui_tab = lambda tab, title, **kwargs: api.tabs.append((tab, title, kwargs["render"]))
    previous = plugin._STORE
    try:
        plugin.register(api)
        assert set(api.tools) == {"slides_" + name for name in ("list", "create", "read", "patch", "image", "import", "export")}
        assert set(api.routes) == {"session", "revision", "document", "create", "patch", "history", "delete", "upload", "import", "export", "media"}
        assert api.tabs == [("slides", "Slides", manifest["ui_tab"]["render"])]
        for name, meta in api.tools.items():
            assert f"`ext_8_r_slides_{name}`" in manifest_text
            assert meta["schema"]["additionalProperties"] is False and meta["description"]
        assert "cursor" in api.tools["slides_list"]["schema"]["properties"]
        assert "FORMAT.md" in manifest_text
    finally:
        plugin._STORE = previous
