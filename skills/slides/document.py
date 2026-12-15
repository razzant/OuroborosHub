"""slides document model: validation, operations and hand-edit guards.

Pure functions over plain dicts. The store owns revisions, ids of documents
and persistence; this module only says what a valid document is and what one
patch does to it. Every function returns canonical JSON (fixed key order,
defaults filled in, Office line breaks in text runs mapped to LF) or raises
``DocError``.
"""
from __future__ import annotations

import copy
import math
import re
import secrets
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

FORMAT_VERSION = 1
MAX_SLIDES = 200
MAX_ELEMENTS = 200
MAX_MEDIA = 200
MAX_RUNS = 200
MAX_TEXT = 2000  # one text element always fits one agent page (see files.read_page)
MAX_TITLE = 200
MAX_COMMENT = 2000
MAX_UNRESOLVED = 500
MAX_OPS = 200
MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_DOC_JSON = 8 * 1024 * 1024

_ID = re.compile(r"[a-z]_[0-9a-f]{12}")
_HEX = re.compile(r"#[0-9a-fA-F]{6}")
XML_INVALID = re.compile("[\x00-\x08\x0B\x0C\x0E-\x1F\uD800-\uDFFF\uFFFE\uFFFF]")

SHARED_FIELDS = ("x", "y", "w", "h", "rotation")
TEXT_FIELDS = ("style", "runs")
IMAGE_FIELDS = ("media_id", "fit")
SHAPE_FIELDS = ("shape", "fill", "stroke", "stroke_width")
STYLE_KEYS = ("font", "size", "color", "bold", "italic", "underline", "align", "valign")
RUN_KEYS = ("text", "bold", "italic", "underline", "color", "size", "font")
OWN_FIELDS = {"text": TEXT_FIELDS, "image": IMAGE_FIELDS, "shape": SHAPE_FIELDS}
DOC_SET_KEYS = ("title", "background", "size")
SLIDE_SET_KEYS = ("background",)

OP_ADD_SLIDE, OP_UPDATE_SLIDE, OP_DELETE_SLIDE, OP_MOVE_SLIDE = "add_slide", "update_slide", "delete_slide", "move_slide"
OP_ADD_ELEMENT, OP_UPDATE_ELEMENT, OP_DELETE_ELEMENT, OP_MOVE_ELEMENT = "add_element", "update_element", "delete_element", "move_element"
OP_SET_DOCUMENT, OP_ADD_COMMENT, OP_RESOLVE_COMMENT, OP_DELETE_COMMENT, OP_SET_GUARD = (
    "set_document", "add_comment", "resolve_comment", "delete_comment", "set_guard")
OP_NAMES = (OP_ADD_SLIDE, OP_UPDATE_SLIDE, OP_DELETE_SLIDE, OP_MOVE_SLIDE, OP_ADD_ELEMENT, OP_UPDATE_ELEMENT,
            OP_DELETE_ELEMENT, OP_MOVE_ELEMENT, OP_SET_DOCUMENT, OP_ADD_COMMENT, OP_RESOLVE_COMMENT,
            OP_DELETE_COMMENT, OP_SET_GUARD)
OP_FIELDS = {
    OP_ADD_SLIDE: ("index", "background", "elements"), OP_UPDATE_SLIDE: ("slide_id", "set"), OP_DELETE_SLIDE: ("slide_id",),
    OP_MOVE_SLIDE: ("slide_id", "index"), OP_ADD_ELEMENT: ("slide_id", "element", "index"),
    OP_UPDATE_ELEMENT: ("slide_id", "element_id", "set"), OP_DELETE_ELEMENT: ("slide_id", "element_id"),
    OP_MOVE_ELEMENT: ("slide_id", "element_id", "to_slide_id", "index"), OP_SET_DOCUMENT: ("set",),
    OP_ADD_COMMENT: ("slide_id", "element_id", "text"), OP_RESOLVE_COMMENT: ("comment_id",),
    OP_DELETE_COMMENT: ("comment_id",), OP_SET_GUARD: ("slide_id", "element_id", "add", "remove"),
}
OP_REQUIRED = {OP_UPDATE_SLIDE: ("slide_id", "set"), OP_DELETE_SLIDE: ("slide_id",), OP_MOVE_SLIDE: ("slide_id", "index"),
                OP_ADD_ELEMENT: ("slide_id", "element"), OP_UPDATE_ELEMENT: ("slide_id", "element_id", "set"),
                OP_DELETE_ELEMENT: ("slide_id", "element_id"), OP_MOVE_ELEMENT: ("slide_id", "element_id", "to_slide_id"),
                OP_SET_DOCUMENT: ("set",), OP_ADD_COMMENT: ("slide_id", "text"), OP_RESOLVE_COMMENT: ("comment_id",),
                OP_DELETE_COMMENT: ("comment_id",)}


class DocError(Exception):
    """A refusal with a stable code; ``extra`` travels to the caller."""

    def __init__(self, code: str, message: str, **extra: Any) -> None:
        super().__init__(message)
        self.code, self.message, self.extra = code, message, extra

    def as_dict(self) -> Dict[str, Any]:
        return {"code": self.code, "message": self.message, **self.extra}


def new_id(letter: str) -> str:
    return f"{letter}_{secrets.token_hex(6)}"


def _bad(path: str, message: str) -> None:
    raise DocError("invalid_input", f"{path}: {message}", path=path)


def _object(value: Any, path: str, allowed: Tuple[str, ...], required: Tuple[str, ...] = ()) -> Dict[str, Any]:
    if not isinstance(value, dict) or any(not isinstance(key, str) for key in value):
        _bad(path, "must be an object with string keys")
    unknown = sorted(set(value) - set(allowed))
    if unknown:
        field = _string(unknown[0], path, 200, 0)
        _bad(f"{path}.{field}", f"unknown field {field!r}")
    missing = [key for key in required if key not in value]
    if missing:
        _bad(path, f"missing fields {missing}")
    return value


def _number(value: Any, path: str, low: float, high: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or (isinstance(value, float) and not math.isfinite(value)):
        _bad(path, "must be a finite number")
    if not low <= value <= high:
        _bad(path, f"must be between {low} and {high}")
    return float(value)


def _integer(value: Any, path: str, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        _bad(path, f"must be an integer between {low} and {high}")
    return value


def _string(value: Any, path: str, high: int, low: int = 1) -> str:
    if not isinstance(value, str):
        _bad(path, "must be a string")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        _bad(path, "must be valid Unicode")
    if not low <= len(value) <= high:
        _bad(path, f"must be {low} to {high} characters")
    return value


def _xml_string(value: Any, path: str, high: int, *, run: bool = False) -> str:
    text = _string(value, path, high, 0 if run else 1)
    if run:
        text = text.replace("\v", "\n")  # Office clipboard line break
    if XML_INVALID.search(text):
        _bad(path, "contains a character that PowerPoint XML cannot carry")
    return text


def _color(value: Any, path: str) -> Optional[str]:
    if value is None:
        return None
    if not isinstance(value, str) or not _HEX.fullmatch(value):
        _bad(path, 'must be "#RRGGBB" or null')
    return value.upper()


def _enum(value: Any, path: str, choices: Tuple[str, ...]) -> str:
    if value not in choices:
        _bad(path, f"must be one of {list(choices)}")
    return value


def _boolean(value: Any, path: str) -> bool:
    if not isinstance(value, bool):
        _bad(path, "must be true or false")
    return value


def _id(value: Any, path: str, letter: str) -> str:
    if not isinstance(value, str) or not value.startswith(letter + "_") or not _ID.fullmatch(value):
        _bad(path, f"must be a {letter}_ id")
    return value


def _guard_list(value: Any, path: str, fields: Tuple[str, ...]) -> List[str]:
    if not isinstance(value, list) or any(item not in fields for item in value):
        _bad(path, f"must be a list of guard fields from {list(fields)}")
    return sorted(set(value))


def _style(raw: Any, path: str) -> Dict[str, Any]:
    value = _object(raw, path, STYLE_KEYS)
    size = _number(value.get("size", 32), path + ".size", 4, 400)
    return {
        "font": _xml_string(value.get("font", "Arial"), path + ".font", 120),
        "size": int(size) if size.is_integer() else size,
        "color": _color(value.get("color", "#111111"), path + ".color"),
        "bold": _boolean(value.get("bold", False), path + ".bold"),
        "italic": _boolean(value.get("italic", False), path + ".italic"),
        "underline": _boolean(value.get("underline", False), path + ".underline"),
        "align": _enum(value.get("align", "left"), path + ".align", ("left", "center", "right")),
        "valign": _enum(value.get("valign", "top"), path + ".valign", ("top", "middle", "bottom")),
    }


def _runs(raw: Any, path: str) -> List[Dict[str, Any]]:
    if raw is None:
        _bad(path, "is required")
    if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_RUNS:
        _bad(path, f"must be a list of 1 to {MAX_RUNS} runs")
    runs, length = [], 0
    for index, item in enumerate(raw):
        where = f"{path}[{index}]"
        value = _object(item, where, RUN_KEYS, ("text",))
        text = _xml_string(value["text"], where + ".text", MAX_TEXT, run=True)
        length += len(text)
        run: Dict[str, Any] = {"text": text}
        for key in ("bold", "italic", "underline"):
            if key in value:
                run[key] = _boolean(value[key], where + "." + key)
        for key in ("color", "size", "font"):
            if key in value:
                run[key] = (_color(value[key], where + "." + key) if key == "color"
                            else _number(value[key], where + "." + key, 4, 400) if key == "size"
                            else _xml_string(value[key], where + "." + key, 120))
        runs.append(run)
    if length > MAX_TEXT:
        _bad(path, f"the run text must be at most {MAX_TEXT} characters in all")
    return runs


def normalize_element(raw: Any, path: str = "element", media_ids: Optional[set] = None) -> Dict[str, Any]:
    """An element with a server id. A supplied media set also checks membership."""
    if not isinstance(raw, dict) or "type" not in raw:
        _bad(path, "must be an object with a type")
    kind = _enum(raw["type"], path + ".type", tuple(OWN_FIELDS))
    required = {"text": "runs", "image": "media_id", "shape": "shape"}[kind]
    value = _object(raw, path, ("id", "type", "guard") + SHARED_FIELDS + OWN_FIELDS[kind],
                    ("id", "type", "x", "y", "w", "h", required))
    element: Dict[str, Any] = {
        "id": _id(value["id"], path + ".id", "e"),
        "type": kind,
        "x": _number(value["x"], path + ".x", -100000, 100000),
        "y": _number(value["y"], path + ".y", -100000, 100000),
        "w": _number(value["w"], path + ".w", 1, 20000),
        "h": _number(value["h"], path + ".h", 1, 20000),
        "rotation": _number(value.get("rotation", 0), path + ".rotation", -3600, 3600),
    }
    if kind == "text":
        element["style"] = _style(value.get("style", {}), path + ".style")
        element["runs"] = _runs(value.get("runs"), path + ".runs")
    elif kind == "image":
        media_id = value["media_id"]
        _id(media_id, path + ".media_id", "m")
        if media_ids is not None and media_id not in media_ids:
            raise DocError("not_found", f"{path}.media_id: this document holds no media {media_id}", path=path + ".media_id")
        element["media_id"] = media_id
        element["fit"] = _enum(value.get("fit", "cover"), path + ".fit", ("cover", "contain", "fill"))
    else:
        element["shape"] = _enum(value["shape"], path + ".shape", ("rect", "ellipse", "triangle"))
        element["fill"] = _color(value.get("fill"), path + ".fill")
        element["stroke"] = _color(value.get("stroke"), path + ".stroke")
        element["stroke_width"] = _number(value.get("stroke_width", 0), path + ".stroke_width", 0, 100)
    element["guard"] = _guard_list(value.get("guard", []), path + ".guard", ("*", "order") + SHARED_FIELDS + OWN_FIELDS[kind])
    return element


def _new_element(raw: Any, path: str, media_ids: set, manual: bool) -> Dict[str, Any]:
    value = _object(raw, path, ("type",) + SHARED_FIELDS + sum(OWN_FIELDS.values(), ()), ("type",))
    return normalize_element({**value, "id": new_id("e"), "guard": ["*"] if manual else []}, path, media_ids)


def _element_list(elements: Any, path: str) -> list:
    if not isinstance(elements, list) or len(elements) > MAX_ELEMENTS:
        _bad(path, f"must be a list of at most {MAX_ELEMENTS} elements")
    return elements


def _new_slide(raw: Any, path: str, media_ids: set, manual: bool = False) -> Dict[str, Any]:
    value = _object(raw, path, ("background", "elements"))
    elements = _element_list(value.get("elements", []), path + ".elements")
    return {"id": new_id("s"), "background": _color(value.get("background"), path + ".background"),
            "guard": ["*"] if manual else [], "elements": [
                _new_element(item, f"{path}.elements[{index}]", media_ids, manual) for index, item in enumerate(elements)]}


def normalize_slide(raw: Any, path: str = "slide", media_ids: Optional[set] = None) -> Dict[str, Any]:
    value = _object(raw, path, ("id", "background", "guard", "elements"), ("id", "background", "guard", "elements"))
    elements = _element_list(value["elements"], path + ".elements")
    return {
        "id": _id(value["id"], path + ".id", "s"),
        "background": _color(value["background"], path + ".background"),
        "guard": _guard_list(value["guard"], path + ".guard", ("*", "order") + SLIDE_SET_KEYS),
        "elements": [normalize_element(item, f"{path}.elements[{index}]", media_ids)
                     for index, item in enumerate(elements)],
    }


def normalize_document(raw: Any, media_ids: Optional[set] = None) -> Dict[str, Any]:
    """A whole document as stored; ``revision`` is an integer from the store."""
    value = _object(raw, "document", ("id", "title", "revision", "size", "background", "guard", "slides", "comments"),
                    ("id", "title", "revision", "size", "background", "guard", "slides", "comments"))
    size = _object(value["size"], "document.size", ("w", "h"), ("w", "h"))
    slides, comments = value["slides"], value["comments"]
    if not isinstance(slides, list) or len(slides) > MAX_SLIDES or not isinstance(comments, list):
        _bad("document.slides", f"must be a list of at most {MAX_SLIDES} slides (document.comments must be a list)")
    document = {
        "id": _id(value["id"], "document.id", "d"),
        "title": _xml_string(value["title"], "document.title", MAX_TITLE),
        "revision": _integer(value["revision"], "document.revision", 1, 2 ** 53 - 1),
        "size": {"w": _integer(size["w"], "document.size.w", 320, 7680), "h": _integer(size["h"], "document.size.h", 320, 7680)},
        "background": _color(value["background"], "document.background"),
        "guard": _guard_list(value["guard"], "document.guard", DOC_SET_KEYS),
        "slides": [normalize_slide(slide, f"document.slides[{index}]", media_ids) for index, slide in enumerate(slides)],
        "comments": [normalize_comment(comment, f"document.comments[{index}]") for index, comment in enumerate(comments)],
    }
    _check_references(document)
    return document


def normalize_comment(raw: Any, path: str) -> Dict[str, Any]:
    fields = ("id", "slide_id", "element_id", "author", "text", "created_at", "resolved_at")
    value = _object(raw, path, fields + ("imported",), fields)
    return {
        "id": _id(value["id"], path + ".id", "c"),
        "slide_id": _id(value["slide_id"], path + ".slide_id", "s"),
        "element_id": None if value["element_id"] is None else _id(value["element_id"], path + ".element_id", "e"),
        "author": _enum(value["author"], path + ".author", ("agent", "owner")),
        "text": _string(value["text"], path + ".text", MAX_COMMENT),
        "created_at": _timestamp(value["created_at"], path + ".created_at"),
        "resolved_at": None if value["resolved_at"] is None else _timestamp(value["resolved_at"], path + ".resolved_at"),
        **({"imported": True} if _boolean(value.get("imported", False), path + ".imported") else {}),
    }


def _timestamp(raw: Any, path: str) -> str:
    value = _string(raw, path, 40)
    try:
        if "T" not in value or not value.endswith("Z"):
            raise ValueError
        datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError:
        _bad(path, "must be an ISO-8601 UTC timestamp ending in Z")
    return value


def _check_references(document: Dict[str, Any]) -> None:
    slide_ids, element_ids, comment_ids = set(), {}, set()
    for slide in document["slides"]:
        if slide["id"] in slide_ids:
            _bad("document.slides", "slide ids must be unique")
        slide_ids.add(slide["id"])
        for element in slide["elements"]:
            if element["id"] in element_ids:
                _bad("document.slides", "element ids must be unique in the whole deck")
            element_ids[element["id"]] = slide["id"]
    unresolved = 0
    for index, comment in enumerate(document["comments"]):
        path = f"document.comments[{index}]"
        if comment["id"] in comment_ids:
            _bad(path + ".id", "comment ids must be unique")
        comment_ids.add(comment["id"])
        if comment["slide_id"] not in slide_ids:
            _bad(path + ".slide_id", "comment names a slide outside the deck")
        if comment["element_id"] is not None and element_ids.get(comment["element_id"]) != comment["slide_id"]:
            _bad(path + ".element_id", "comment must name an element of its slide")
        unresolved += comment["resolved_at"] is None
    if unresolved > MAX_UNRESOLVED:
        _bad("document.comments", f"at most {MAX_UNRESOLVED} comments may be unresolved")


def create_document(title: Any, size: Optional[Dict[str, Any]], slides: Any, now: str,
                     media_ids: Optional[set] = None, *, title_guarded: bool = False) -> Dict[str, Any]:
    title = _xml_string(title, "title", MAX_TITLE)
    if slides is None:
        slides = []
    if not isinstance(slides, list) or len(slides) > MAX_SLIDES:
        _bad("slides", f"must be a list of at most {MAX_SLIDES} slides")
    allowed_media = media_ids if media_ids is not None else set()
    built = [_new_slide(slide, f"slides[{index}]", allowed_media) for index, slide in enumerate(slides)]
    size_raw = {"w": 1920, "h": 1080} if size is None else size
    size = _object(size_raw, "size", ("w", "h"), ("w", "h"))
    doc = {
        "id": new_id("d"),
        "title": title,
        "revision": 1,
        "size": {"w": _integer(size["w"], "size.w", 320, 7680), "h": _integer(size["h"], "size.h", 320, 7680)},
        "background": "#FFFFFF",
        "guard": ["title"] if title_guarded else [],
        "slides": built,
        "comments": [],
    }
    _check_references(doc)
    return doc


def image_media_ids(document: Dict[str, Any]) -> set:
    return {element["media_id"] for slide in document["slides"] for element in slide["elements"] if element["type"] == "image"}


# --------------------------------------------------------------------------- operations

def _slide(document: Dict[str, Any], slide_id: Any, path: str = "slide_id") -> Tuple[int, Dict[str, Any]]:
    _id(slide_id, path, "s")
    for index, slide in enumerate(document["slides"]):
        if slide["id"] == slide_id:
            return index, slide
    raise DocError("not_found", f"slide {slide_id} is not in this document", slide_id=slide_id)


def _element(slide: Dict[str, Any], element_id: Any) -> Tuple[int, Dict[str, Any]]:
    _id(element_id, "element_id", "e")
    for index, element in enumerate(slide["elements"]):
        if element["id"] == element_id:
            return index, element
    raise DocError("not_found", f"element {element_id} is not in this slide", element_id=element_id)


def _comment(document: Dict[str, Any], comment_id: Any) -> Dict[str, Any]:
    _id(comment_id, "comment_id", "c")
    for comment in document["comments"]:
        if comment["id"] == comment_id:
            return comment
    raise DocError("not_found", f"comment {comment_id} is not in this document", comment_id=comment_id)


def _index(op: Dict[str, Any], high: int, path: str = "index") -> int:
    return _integer(op["index"], path, 0, high) if "index" in op else high


def _guard(obj: Dict[str, Any], *fields: str) -> None:
    obj["guard"] = sorted(set(obj["guard"]) | set(fields))


def _crossed(items: list, before: int, after: int) -> list:
    """Peers whose relative order flips when one item moves to its final index."""
    return items[before + 1:after + 1] if before < after else items[after:before]


def _run_style_conflicts(element: dict, runs: list) -> bool:
    def spans(items: list, key: str, base: Any) -> list:
        values = []
        for item in items:
            value = item.get(key, base)
            if item["text"] and (not values or values[-1] != value):
                values.append(value)
        # With no characters, the editor takes the next insertion's style
        # from the first run. Subsequent empty runs have no effect.
        return values or [items[0].get(key, base)]

    # Text can change length or split a run without changing its effective style.
    # Inheriting the protected base is fine; introducing a different override is not.
    for key in RUN_KEYS[1:]:
        base = element["style"][key]
        proposed = spans(runs, key, base)
        if any(value != base for value in proposed) and proposed != spans(element["runs"], key, base):
            return True
    return False


def _conflicts(document: Dict[str, Any], op: Dict[str, Any], name: str, where: str) -> List[Dict[str, Any]]:
    """Guarded fields an agent operation would touch, as ``{slide_id, element_id, path}``."""
    found: List[Dict[str, Any]] = []

    def hit(slide_id: Any, element_id: Any, path: str, guard: List[str]) -> None:
        if "*" in guard or path in guard or (path == "*" and guard):
            found.append({"slide_id": slide_id, "element_id": element_id, "path": path})

    if name == OP_UPDATE_SLIDE:
        _, slide = _slide(document, op["slide_id"])
        for key in _object(op["set"], where + ".set", SLIDE_SET_KEYS, SLIDE_SET_KEYS):
            hit(slide["id"], None, key, slide["guard"])
    elif name == OP_DELETE_SLIDE:
        _, slide = _slide(document, op["slide_id"])
        if slide["guard"]:
            found.append({"slide_id": slide["id"], "element_id": None, "path": "*"})
        for element in slide["elements"]:
            if element["guard"]:
                found.append({"slide_id": slide["id"], "element_id": element["id"], "path": "*"})
    elif name == OP_MOVE_SLIDE:
        index, slide = _slide(document, op["slide_id"])
        hit(slide["id"], None, "order", slide["guard"])
        for other in _crossed(document["slides"], index, _index(op, len(document["slides"]) - 1)):
            hit(other["id"], None, "order", other["guard"])
    elif name in (OP_UPDATE_ELEMENT, OP_DELETE_ELEMENT, OP_MOVE_ELEMENT):
        _, slide = _slide(document, op["slide_id"])
        index, element = _element(slide, op["element_id"])
        if name == OP_UPDATE_ELEMENT:
            fields = _object(op["set"], where + ".set", SHARED_FIELDS + OWN_FIELDS[element["type"]])
            for key in fields:
                hit(slide["id"], element["id"], key, element["guard"])
            if not found and "style" in element["guard"] and "runs" in fields:
                if _run_style_conflicts(element, _runs(fields["runs"], where + ".set.runs")):
                    hit(slide["id"], element["id"], "style", element["guard"])
        else:
            hit(slide["id"], element["id"], "*" if name == OP_DELETE_ELEMENT else "order", element["guard"])
            if name == OP_MOVE_ELEMENT and op["to_slide_id"] == slide["id"]:
                for other in _crossed(slide["elements"], index, _index(op, len(slide["elements"]) - 1)):
                    hit(slide["id"], other["id"], "order", other["guard"])
    elif name == OP_SET_DOCUMENT:
        for key in _object(op["set"], where + ".set", DOC_SET_KEYS):
            hit(None, None, key, document["guard"])
    return found


def _check_returned_layer_order(before: dict, after: dict, moves: Dict[str, Tuple[str, int]]) -> None:
    """Catch crossings via another slide that a single-operation check cannot see."""
    original_slides = {slide["id"]: slide["elements"] for slide in before["slides"]}
    final_slides = {slide["id"]: slide["elements"] for slide in after["slides"]}
    for element_id, (slide_id, position) in sorted(moves.items(), key=lambda entry: entry[1][1]):
        original = original_slides.get(slide_id, ())
        old_indices = {item["id"]: i for i, item in enumerate(original)}
        if element_id not in old_indices:
            continue  # New to this slide: no original order to preserve.
        new_indices = {item["id"]: i for i, item in enumerate(final_slides.get(slide_id, ()))}
        if element_id not in new_indices:
            continue  # The element did not survive the patch on this slide.
        old, new = old_indices[element_id], new_indices[element_id]
        conflicts = []
        for index, peer in enumerate(original):
            peer_new = new_indices.get(peer["id"])
            if (peer_new is not None and (index < old) != (peer_new < new)
                    and ("order" in peer["guard"] or "*" in peer["guard"])):
                conflicts.append({"slide_id": slide_id, "element_id": peer["id"], "path": "order"})
        if conflicts:
            raise DocError("guarded_fields", f"operation {position} (move_element) returns a layer across an owner-locked peer",
                           conflicts=conflicts, index=position)


def apply_ops(document: Dict[str, Any], ops: Any, actor: str, now: str, media_ids: Optional[set] = None) -> Dict[str, Any]:
    """Apply a patch to a copy of ``document``.

    ``actor`` is "owner" (the widget session) or "agent". An agent operation that
    touches a guarded field raises ``guarded_fields`` and nothing is applied;
    the owner releases a guard in the widget with ``set_guard``. The owner's own
    operations are never blocked. Returns the new document (revision unchanged),
    what was created and the operation counts. ``revision`` is set by the store.
    """
    if not isinstance(ops, list) or not 1 <= len(ops) <= MAX_OPS:
        _bad("ops", f"must be a list of 1 to {MAX_OPS} operations")
    if actor not in ("owner", "agent"):
        _bad("actor", "must be owner or agent")
    doc = copy.deepcopy(document)
    allowed_media = media_ids if media_ids is not None else image_media_ids(document)
    created: List[Dict[str, Any]] = []
    comment_ids: List[str] = []
    counts: Dict[str, int] = {}
    cross_slide_moves: Dict[str, Tuple[str, int]] = {}
    for position, op in enumerate(ops):
        where = f"ops[{position}]"
        try:
            if not isinstance(op, dict) or op.get("op") not in OP_NAMES:
                _bad(where + ".op", f"must be one of {list(OP_NAMES)}")
            name = op["op"]
            _object(op, where, ("op", "manual") + OP_FIELDS[name], OP_REQUIRED.get(name, ()))
            if name == OP_SET_GUARD and actor != "owner":
                _bad(where, "set_guard is for the widget only")
            manual = _boolean(op.get("manual", False), where + ".manual")
            if manual and actor != "owner":
                _bad(where + ".manual", "only the owner's editor may mark a change as manual")
            found = _conflicts(doc, op, name, where) if actor == "agent" else []
            if found:
                raise DocError("guarded_fields", f"operation {position} ({name}) changes a field the owner edited by hand",
                                conflicts=found, index=position)
            created_before = len(created)
            _apply(doc, op, name, where, now, manual, actor, allowed_media, created, comment_ids)
            if actor == "agent" and name == OP_MOVE_ELEMENT and op["slide_id"] != op["to_slide_id"]:
                cross_slide_moves[op["element_id"]] = (op["to_slide_id"], position)
            if len(created) > created_before:
                created[-1]["op"] = position
            counts[name] = counts.get(name, 0) + 1
        except DocError as exc:
            exc.extra["index"] = position
            raise
    if cross_slide_moves:
        _check_returned_layer_order(document, doc, cross_slide_moves)
    _check_references(doc)
    return {"document": doc, "created": created, "comment_ids": comment_ids, "summary": counts}


def _apply(doc: Dict[str, Any], op: Dict[str, Any], name: str, where: str, now: str, manual: bool, actor: str,
           media_ids: set, created: List[Dict[str, Any]], comment_ids: List[str]) -> None:
    if name == OP_ADD_SLIDE:
        if len(doc["slides"]) >= MAX_SLIDES:
            _bad(where, f"a deck holds at most {MAX_SLIDES} slides")
        slide = _new_slide({key: op[key] for key in ("background", "elements") if key in op}, where, media_ids, manual)
        doc["slides"].insert(_index(op, len(doc["slides"])), slide)
        created.append({"slide_id": slide["id"], "element_ids": [element["id"] for element in slide["elements"]]})
    elif name == OP_UPDATE_SLIDE:
        _, slide = _slide(doc, op["slide_id"])
        set_ = _object(op["set"], where + ".set", SLIDE_SET_KEYS, ("background",))
        slide["background"] = _color(set_["background"], where + ".set.background")
        if manual:
            _guard(slide, *set_)
    elif name == OP_DELETE_SLIDE:
        index, slide = _slide(doc, op["slide_id"])
        del doc["slides"][index]
        doc["comments"] = [c for c in doc["comments"] if c["slide_id"] != slide["id"]]
    elif name == OP_MOVE_SLIDE:
        index, _ = _slide(doc, op["slide_id"])
        slide = doc["slides"].pop(index)
        doc["slides"].insert(_index(op, len(doc["slides"])), slide)
        if manual:
            _guard(slide, "order")
    elif name == OP_ADD_ELEMENT:
        _, slide = _slide(doc, op["slide_id"])
        if len(slide["elements"]) >= MAX_ELEMENTS:
            _bad(where, f"a slide holds at most {MAX_ELEMENTS} elements")
        element = _new_element(op["element"], where + ".element", media_ids, manual)
        slide["elements"].insert(_index(op, len(slide["elements"])), element)
        created.append({"slide_id": slide["id"], "element_ids": [element["id"]]})
    elif name == OP_UPDATE_ELEMENT:
        _, slide = _slide(doc, op["slide_id"])
        _, element = _element(slide, op["element_id"])
        set_ = _object(op["set"], where + ".set", SHARED_FIELDS + OWN_FIELDS[element["type"]])
        if not set_:
            _bad(where + ".set", "is empty")
        fresh = normalize_element({**element, **set_, "guard": element["guard"]}, where, media_ids)
        if manual:
            fresh["guard"] = sorted(set(fresh["guard"]) | set(set_))
        slide["elements"][slide["elements"].index(element)] = fresh
    elif name == OP_DELETE_ELEMENT:
        _, slide = _slide(doc, op["slide_id"])
        index, element = _element(slide, op["element_id"])
        del slide["elements"][index]
        doc["comments"] = [c for c in doc["comments"] if c["element_id"] != element["id"]]
    elif name == OP_MOVE_ELEMENT:
        _, slide = _slide(doc, op["slide_id"])
        index, element = _element(slide, op["element_id"])
        _, target = _slide(doc, op["to_slide_id"], "to_slide_id")
        if target is not slide and len(target["elements"]) >= MAX_ELEMENTS:
            _bad(where, f"a slide holds at most {MAX_ELEMENTS} elements")
        del slide["elements"][index]
        target["elements"].insert(_index(op, len(target["elements"])), element)
        if target is not slide:
            for comment in doc["comments"]:
                if comment["element_id"] == element["id"]:
                    comment["slide_id"] = target["id"]
        if manual:
            _guard(element, "order")
    elif name == OP_SET_DOCUMENT:
        set_ = _object(op["set"], where + ".set", DOC_SET_KEYS)
        if not set_:
            _bad(where + ".set", "is empty")
        if "title" in set_:
            doc["title"] = _xml_string(set_["title"], where + ".set.title", MAX_TITLE)
        if "background" in set_:
            doc["background"] = _color(set_["background"], where + ".set.background")
        if "size" in set_:
            size = _object(set_["size"], where + ".set.size", ("w", "h"), ("w", "h"))
            doc["size"] = {"w": _integer(size["w"], where + ".set.size.w", 320, 7680),
                           "h": _integer(size["h"], where + ".set.size.h", 320, 7680)}
        if manual:
            _guard(doc, *set_)
    elif name == OP_ADD_COMMENT:
        _, slide = _slide(doc, op["slide_id"])
        if op.get("element_id") is not None:
            _element(slide, op["element_id"])
        unresolved = sum(c["resolved_at"] is None for c in doc["comments"])
        if unresolved >= MAX_UNRESOLVED:
            _bad(where, f"at most {MAX_UNRESOLVED} comments may be unresolved")
        comment = normalize_comment({"id": new_id("c"), "slide_id": slide["id"], "element_id": op.get("element_id"),
                                     "author": actor, "text": op.get("text"), "created_at": now, "resolved_at": None},
                                    where + ".comment")
        doc["comments"].append(comment)
        comment_ids.append(comment["id"])
    elif name in (OP_RESOLVE_COMMENT, OP_DELETE_COMMENT):
        comment = _comment(doc, op["comment_id"])
        if name == OP_DELETE_COMMENT:
            doc["comments"].remove(comment)
        else:
            comment["resolved_at"] = now
    else:  # OP_SET_GUARD
        if "slide_id" in op:
            _, slide = _slide(doc, op["slide_id"])
            target: Dict[str, Any] = slide if op.get("element_id") is None else _element(slide, op["element_id"])[1]
            fields = ("*", "order") + (SLIDE_SET_KEYS if target is slide else SHARED_FIELDS + OWN_FIELDS[target["type"]])
        else:
            if "element_id" in op:
                _bad(where + ".element_id", "element_id requires slide_id")
            target = doc  # the document's own title, background and size
            fields = DOC_SET_KEYS
        add = _guard_list(op.get("add", []), where + ".add", fields)
        remove = _guard_list(op.get("remove", []), where + ".remove", fields + ("all",))
        if "all" in remove and remove != ["all"]:
            _bad(where + ".remove", "all must be the only field")
        current = [] if remove == ["all"] else target["guard"]
        target["guard"] = sorted((set(current) | set(add)) - set(remove))


def reidentify(document: Dict[str, Any], media_map: Dict[str, str]) -> Dict[str, Any]:
    """A copy of a stored document with every id new; ``media_map`` maps old media ids to new ones."""
    doc = copy.deepcopy(document)
    doc["id"] = new_id("d")
    doc["revision"] = 1
    slide_ids, element_ids = {}, {}
    for slide in doc["slides"]:
        slide_ids[slide["id"]] = slide["id"] = new_id("s")
        for element in slide["elements"]:
            element_ids[element["id"]] = element["id"] = new_id("e")
            if element["type"] == "image":
                element["media_id"] = media_map[element["media_id"]]
    for comment in doc["comments"]:
        comment["id"] = new_id("c")
        comment["slide_id"] = slide_ids[comment["slide_id"]]
        if comment["element_id"] is not None:
            comment["element_id"] = element_ids[comment["element_id"]]
    return doc


__all__ = ["DocError", "FORMAT_VERSION", "MAX_DOC_JSON", "MAX_IMAGE_BYTES", "MAX_OPS", "OP_NAMES", "apply_ops", "create_document",
           "image_media_ids", "new_id", "normalize_document", "normalize_element", "normalize_slide", "reidentify"]
