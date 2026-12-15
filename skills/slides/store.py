"""SQLite store shared by the widget and agent tools.

Revisions are monotonic, including undo/redo. The editable timeline is a bounded
linear stack of snapshots, with a cursor and a redo suffix; the event log has
only small summaries. Active media, retained snapshot media and unattached
uploads have separate limits. Edits and their receipts commit together.
"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import sqlite3
import struct
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, Optional, Tuple

from . import document as dm

DocError = dm.DocError
HISTORY_ROWS = 200  # undo transitions, plus one base snapshot
HISTORY_EVENTS = 20
IMPORT_TTL_SEC = 24 * 3600
MEDIA_TTL_SEC = 24 * 3600
MAX_MEDIA_TOTAL = 32 * 1024 * 1024
MAX_RETAINED_MEDIA_TOTAL = 4 * MAX_MEDIA_TOTAL  # image bytes pinned by this deck's stack, including the current snapshot
_IMPORTED_COMMENT_BYTES = len(',"imported":true')  # room for the portable import's provenance field
_TIME = "%Y-%m-%dT%H:%M:%SZ"

SCHEMA = """
CREATE TABLE IF NOT EXISTS documents (id TEXT PRIMARY KEY, title TEXT NOT NULL, revision INTEGER NOT NULL,
    slides INTEGER NOT NULL, updated_at TEXT NOT NULL, stack_pos INTEGER NOT NULL,
    stack_floor INTEGER NOT NULL, stack_top INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS documents_order ON documents (updated_at DESC, id);
CREATE TABLE IF NOT EXISTS snapshots (document_id TEXT NOT NULL, pos INTEGER NOT NULL, revision INTEGER NOT NULL,
    content TEXT NOT NULL, PRIMARY KEY (document_id, pos));
CREATE TABLE IF NOT EXISTS history (document_id TEXT NOT NULL, revision INTEGER NOT NULL, kind TEXT NOT NULL,
    summary TEXT NOT NULL, at TEXT NOT NULL, PRIMARY KEY (document_id, revision));
CREATE TABLE IF NOT EXISTS requests (document_id TEXT NOT NULL, request_id TEXT NOT NULL, body_hash TEXT NOT NULL,
    result TEXT NOT NULL, PRIMARY KEY (document_id, request_id));
CREATE TABLE IF NOT EXISTS media (document_id TEXT NOT NULL, id TEXT NOT NULL, mime TEXT NOT NULL, width INTEGER NOT NULL,
    height INTEGER NOT NULL, size INTEGER NOT NULL, sha256 TEXT NOT NULL, bytes BLOB NOT NULL, pending_until TEXT,
    PRIMARY KEY (document_id, id));
CREATE TABLE IF NOT EXISTS snapshot_media (document_id TEXT NOT NULL, pos INTEGER NOT NULL, media_id TEXT NOT NULL,
    PRIMARY KEY (document_id, pos, media_id),
    FOREIGN KEY (document_id, pos) REFERENCES snapshots (document_id, pos) ON DELETE CASCADE);
CREATE INDEX IF NOT EXISTS media_snapshots ON snapshot_media (document_id, media_id);
CREATE TABLE IF NOT EXISTS imports (id TEXT PRIMARY KEY, expires_at TEXT NOT NULL, document_id TEXT,
    payload TEXT NOT NULL, images TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS imports_expiry ON imports (expires_at);
CREATE INDEX IF NOT EXISTS imports_document ON imports (document_id) WHERE document_id IS NOT NULL;
CREATE TABLE IF NOT EXISTS creates (request_id TEXT PRIMARY KEY, body_hash TEXT NOT NULL, result TEXT NOT NULL);
"""


def utcnow() -> str:
    return datetime.now(timezone.utc).strftime(_TIME)


def _expires(now: str, seconds: int) -> str:
    return (datetime.strptime(now, _TIME) + timedelta(seconds=seconds)).strftime(_TIME)


def dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def body_hash(body: Any) -> str:
    try:
        encoded = json.dumps(body, sort_keys=True, separators=(",", ":")).encode("ascii")
    except (TypeError, ValueError, RecursionError) as exc:
        raise DocError("invalid_input", "the arguments must be JSON values") from exc
    return hashlib.sha256(encoded).hexdigest()


def _request_id(value: Any) -> str:
    return dm._string(value, "request_id", 128)


def check_image(data: bytes) -> Tuple[str, int, int]:
    """(mime, displayed width, displayed height) of PNG/JPEG bytes."""
    from PIL import Image
    from .pptx_common import display_image_size

    if not isinstance(data, bytes):
        raise DocError("invalid_input", "image data must be bytes")
    if len(data) > dm.MAX_IMAGE_BYTES:
        raise DocError("too_large", "the image is over 8 MiB")
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        mime, format_ = "image/png", "PNG"
    elif data.startswith(b"\xff\xd8\xff"):
        mime, format_ = "image/jpeg", "JPEG"
    else:
        raise DocError("unsupported_format", "the bytes are not a PNG or JPEG file; use PNG or JPEG")
    try:
        with Image.open(io.BytesIO(data), formats=(format_,)) as image:
            width, height = image.size
            if Image.MAX_IMAGE_PIXELS is not None and width * height > Image.MAX_IMAGE_PIXELS:
                raise DocError("too_large", "the image has too many pixels to decode safely")
            image.load()
            width, height = display_image_size(image)
        if format_ == "PNG":  # load() alone may accept a truncated final chunk
            with Image.open(io.BytesIO(data), formats=(format_,)) as image:
                image.verify()
        return mime, width, height
    except Image.DecompressionBombError as exc:
        raise DocError("too_large", "the image has too many pixels to decode safely") from exc
    except (OSError, SyntaxError, ValueError, struct.error) as exc:
        raise DocError("invalid_image", f"the image bytes could not be read: {type(exc).__name__}") from exc


def _image_box(args: dict, width: int, height: int) -> dict:
    box = {"x": args.get("x", 0), "y": args.get("y", 0)}
    w, h = args.get("w"), args.get("h")
    for name, value in (("w", w), ("h", h)):
        if value is not None:
            dm._number(value, name, 1, 20000)
    if w is None and h is None:
        box.update(w=width, h=height)
    elif h is None:
        box.update(w=w, h=w * height / width)
    elif w is None:
        box.update(w=h * width / height, h=h)
    else:
        box.update(w=w, h=h)
    return box


def _check_media_limit(count: int, size: int, subject: str) -> None:
    if count > dm.MAX_MEDIA or size > MAX_MEDIA_TOTAL:
        raise DocError("too_large", f"{subject} may hold at most 200 images and 32 MiB of image data")


def _preview_data(payload: Dict[str, Any], *, encode: bool) -> Dict[str, Any]:
    """Store one base64 string per distinct image, restoring bytes to each placement on read."""
    try:
        indices: Dict[bytes, int] = {}
        total = 0
        images: list[bytes] = []
        if not encode:
            packed = payload["images"]
            if not isinstance(packed, list) or len(packed) > dm.MAX_MEDIA:
                raise ValueError
            images = [base64.b64decode(item, validate=True) for item in packed]
            if any(len(data) > dm.MAX_IMAGE_BYTES for data in images) or sum(map(len, images)) > MAX_MEDIA_TOTAL:
                raise DocError("too_large", "the preview exceeds the document's image limits")
        slides = []
        for slide in payload["slides"]:
            elements = []
            for raw in slide["elements"]:
                if raw["type"] == "image":
                    if encode:
                        data = raw["media"]
                        if not isinstance(data, bytes):
                            raise TypeError
                        if data not in indices:
                            total += len(data)
                            if len(images) >= dm.MAX_MEDIA or total > MAX_MEDIA_TOTAL or len(data) > dm.MAX_IMAGE_BYTES:
                                raise DocError("too_large", "the preview exceeds the document's image limits")
                            indices[data] = len(images)
                            images.append(data)
                        raw = {**raw, "media": indices[data]}
                    else:
                        ref = raw["media"]
                        if type(ref) is not int or not 0 <= ref < len(images):
                            raise ValueError
                        raw = {**raw, "media": images[ref]}
                elements.append(raw)
            slides.append({**slide, "elements": elements})
        value = {**payload, "slides": slides}
        if encode:
            value["images"] = [base64.b64encode(data).decode("ascii") for data in images]
        else:
            del value["images"]
        return value
    except (KeyError, TypeError, ValueError) as exc:
        raise DocError("pptx_failed", "the preview is not in the converter's Slides format") from exc


def _unpack_import(text: str, images: str) -> Dict[str, Any]:
    return _preview_data({**json.loads(text), "images": json.loads(images)}, encode=False)


class Store:
    def __init__(self, state_dir: Path) -> None:
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.state_dir / "slides.sqlite3"
        self._run(self._initialize)

    @staticmethod
    def _initialize(conn: sqlite3.Connection) -> None:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.path), timeout=10.0, isolation_level=None)
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        try:
            with closing(self._connect()) as conn:
                yield conn
        except sqlite3.Error as exc:
            kind = "store_busy" if "locked" in str(exc).lower() else "store_io"
            raise DocError(kind, f"slides storage: {exc}") from exc

    def _run(self, call: Callable[[sqlite3.Connection], Any]) -> Any:
        with self._connection() as conn:
            return call(conn)

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        with self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            with conn:
                yield conn

    @contextmanager
    def _read(self) -> Iterator[sqlite3.Connection]:
        with self._connection() as conn:
            conn.execute("BEGIN")
            with conn:
                yield conn

    def list_documents(self) -> Dict[str, Any]:
        rows = self._run(lambda conn: conn.execute(
            "SELECT id, title, revision, slides, updated_at FROM documents ORDER BY updated_at DESC, id").fetchall())
        return {"documents": [dict(zip(("id", "title", "revision", "slides", "updated_at"), row)) for row in rows]}

    @staticmethod
    def _load(conn: sqlite3.Connection, document_id: str) -> Dict[str, Any]:
        row = conn.execute("SELECT s.content, d.revision FROM documents d JOIN snapshots s "
                           "ON s.document_id=d.id AND s.pos=d.stack_pos WHERE d.id=?", (document_id,)).fetchone()
        if row is None:
            raise DocError("not_found", f"document {document_id} does not exist", document_id=document_id)
        return {**json.loads(row[0]), "revision": row[1]}

    def load(self, document_id: str) -> Dict[str, Any]:
        return self._run(lambda conn: self._load(conn, document_id))

    @staticmethod
    def _media_rows(conn: sqlite3.Connection, document_id: str) -> list:
        rows = conn.execute("SELECT id, mime, width, height, size FROM media WHERE document_id=? "
                            "AND (pending_until IS NULL OR pending_until>?) ORDER BY rowid", (document_id, utcnow()))
        return [dict(zip(("id", "mime", "width", "height", "size"), row)) for row in rows]

    def media_rows(self, document_id: str) -> list:
        with self._read() as conn:
            self._stack(conn, document_id)
            return self._media_rows(conn, document_id)

    def media_bytes(self, document_id: str, media_id: str) -> Tuple[str, bytes]:
        row = self._run(lambda conn: conn.execute(
            "SELECT mime, bytes FROM media WHERE document_id=? AND id=? AND (pending_until IS NULL OR pending_until>?)",
            (document_id, media_id, utcnow())).fetchone())
        if row is None:
            raise DocError("not_found", f"no stored image has the id {media_id}", media_id=media_id)
        return row[0], row[1]

    @staticmethod
    def _stack(conn: sqlite3.Connection, document_id: str) -> Tuple[int, int, int, int]:
        row = conn.execute("SELECT revision, stack_pos, stack_floor, stack_top FROM documents WHERE id=?", (document_id,)).fetchone()
        if row is None:
            raise DocError("not_found", f"document {document_id} does not exist", document_id=document_id)
        return row

    def revision(self, document_id: str) -> Dict[str, Any]:
        """A single metadata read; never loads a snapshot."""
        revision, pos, floor, top = self._run(lambda conn: self._stack(conn, document_id))
        return {"revision": revision, "can_undo": pos > floor, "can_redo": pos < top}

    def flags(self, document_id: str) -> Dict[str, Any]:
        flags = self.revision(document_id)
        del flags["revision"]
        return flags

    def document_snapshot(self, document_id: str) -> Dict[str, Any]:
        with self._read() as conn:
            _, pos, floor, top = self._stack(conn, document_id)
            return {"document": self._load(conn, document_id), "media": self._media_rows(conn, document_id),
                    "can_undo": pos > floor, "can_redo": pos < top}

    def deck_snapshot(self, document_id: str) -> Tuple[Dict[str, Any], Dict[str, Tuple[str, bytes]]]:
        """A document and its used image bytes from the same read transaction."""
        with self._read() as conn:
            doc = self._load(conn, document_id)
            rows = conn.execute("SELECT m.id, m.mime, m.bytes FROM documents d JOIN snapshot_media s "
                                "ON s.document_id=d.id AND s.pos=d.stack_pos JOIN media m "
                                "ON m.document_id=s.document_id AND m.id=s.media_id WHERE d.id=?", (document_id,))
            media = {key: (mime, data) for key, mime, data in rows}
            if media.keys() != dm.image_media_ids(doc):
                raise DocError("store_io", "the document refers to an image missing from storage")
            return doc, media

    @staticmethod
    def _history(conn: sqlite3.Connection, document_id: str) -> list:
        rows = conn.execute("SELECT revision, kind, at, summary FROM history WHERE document_id=? ORDER BY revision DESC",
                            (document_id,))
        return [{"revision": revision, "kind": kind, "at": at, "summary": json.loads(summary)}
                for revision, kind, at, summary in rows]

    @staticmethod
    def _event(conn: sqlite3.Connection, document_id: str, revision: int, kind: str, summary: dict, now: str) -> None:
        conn.execute("INSERT INTO history VALUES (?,?,?,?,?)", (document_id, revision, kind, dumps(summary), now))
        conn.execute("DELETE FROM history WHERE document_id=? AND revision<=?", (document_id, revision - HISTORY_EVENTS))

    @staticmethod
    def _snapshot(conn: sqlite3.Connection, doc: dict, pos: int) -> int:
        """Save a snapshot and return how many media rows became pinned."""
        refs = dm.image_media_ids(doc)
        _check_media_limit(len(refs), 0, "the current deck")
        text = dumps(doc)
        # A valid local deck must still fit after a portable copy marks every
        # comment as imported, even if all entries were already resolved.
        origin_reserve = _IMPORTED_COMMENT_BYTES * sum("imported" not in note for note in doc["comments"])
        if len(text.encode("utf-8")) + origin_reserve > dm.MAX_DOC_JSON:
            raise DocError("too_large", "the document exceeds 8 MiB of JSON including note provenance")
        document_id = doc["id"]
        conn.execute("INSERT INTO snapshots VALUES (?,?,?,?)", (document_id, pos, doc["revision"], text))
        if not refs:
            return 0
        conn.executemany("INSERT INTO snapshot_media VALUES (?,?,?)", ((document_id, pos, key) for key in refs))
        count, size = conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(m.size),0) FROM snapshot_media s JOIN media m "
            "ON m.document_id=s.document_id AND m.id=s.media_id WHERE s.document_id=? AND s.pos=?",
            (document_id, pos)).fetchone()
        if count != len(refs):
            raise DocError("store_io", "the document refers to an image missing from storage")
        _check_media_limit(count, size, "the current deck")
        return conn.execute("UPDATE media SET pending_until=NULL WHERE document_id=? AND pending_until IS NOT NULL AND id IN "
                            "(SELECT media_id FROM snapshot_media WHERE document_id=? AND pos=?)",
                            (document_id, document_id, pos)).rowcount

    @staticmethod
    def _replay(row: Any, digest: str) -> Optional[dict]:
        if row is None:
            return None
        if row[0] != digest:
            raise DocError("request_conflict", "this request_id was already used with other arguments")
        return json.loads(row[1])

    @staticmethod
    def _request(conn: sqlite3.Connection, document_id: str, request_id: str) -> Any:
        return conn.execute("SELECT body_hash, result FROM requests WHERE document_id=? AND request_id=?",
                            (document_id, request_id)).fetchone()

    @staticmethod
    def _expect(current: int, expected_revision: Any) -> None:
        if type(expected_revision) is not int or expected_revision < 1:
            raise DocError("invalid_input", "expected_revision must be the revision of the latest read", path="expected_revision")
        if expected_revision != current:
            raise DocError("stale_revision", f"the document is at revision {current}, not {expected_revision}", current_revision=current)

    @staticmethod
    def _media_ids(conn: sqlite3.Connection, document_id: str, now: str) -> set:
        return {key for (key,) in conn.execute("SELECT id FROM media WHERE document_id=? "
                                               "AND (pending_until IS NULL OR pending_until>?)", (document_id, now))}

    @staticmethod
    def _collect(conn: sqlite3.Connection, document_id: str, now: str) -> int:
        # Pending uploads have no refs yet. Both branches of a retained stack pin their images.
        return conn.execute("DELETE FROM media WHERE document_id=? AND (pending_until<=? OR "
                            "(pending_until IS NULL AND NOT EXISTS (SELECT 1 FROM snapshot_media s "
                            "WHERE s.document_id=media.document_id AND s.media_id=media.id)))", (document_id, now)).rowcount

    def collect(self, document_id: str) -> int:
        with self._write() as conn:
            self._stack(conn, document_id)
            return self._collect(conn, document_id, utcnow())

    def _trim_media_history(self, conn: sqlite3.Connection, document_id: str, pos: int, floor: int, now: str) -> int:
        """Discard the shortest oldest prefix that releases enough image bytes."""
        excess = conn.execute("SELECT COALESCE(SUM(size),0) FROM media WHERE document_id=? AND pending_until IS NULL",
                              (document_id,)).fetchone()[0] - MAX_RETAINED_MEDIA_TOTAL
        if excess <= 0:
            return floor
        # A blob is freed only after the last snapshot using it is gone.
        releases = conn.execute("SELECT MAX(s.pos), m.size FROM snapshot_media s JOIN media m "
                                "ON m.document_id=s.document_id AND m.id=s.media_id WHERE s.document_id=? "
                                "GROUP BY s.media_id ORDER BY MAX(s.pos)", (document_id,)).fetchall()
        for last, size in releases:
            if last >= pos:
                break
            excess -= size
            if excess <= 0:
                floor = last + 1
                conn.execute("DELETE FROM snapshots WHERE document_id=? AND pos<?", (document_id, floor))
                self._collect(conn, document_id, now)
                return floor
        raise DocError("store_io", "the retained image budget cannot be met without discarding the current deck")

    def _insert_new(self, conn: sqlite3.Connection, doc: dict, kind: str, now: str) -> None:
        doc = {**doc, "revision": 1}
        conn.execute("INSERT INTO documents VALUES (?,?,?,?,?,0,0,0)", (doc["id"], doc["title"], 1, len(doc["slides"]), now))
        self._snapshot(conn, doc, 0)
        self._event(conn, doc["id"], 1, kind, {}, now)

    @staticmethod
    def _insert_image(conn: sqlite3.Connection, document_id: str, media_id: str, data: bytes,
                      info: Tuple[str, int, int], pending_until: Optional[str]) -> dict:
        mime, width, height = info
        size, digest = len(data), hashlib.sha256(data).hexdigest()
        conn.execute("INSERT INTO media VALUES (?,?,?,?,?,?,?,?,?)",
                     (document_id, media_id, mime, width, height, size, digest, data, pending_until))
        return {"id": media_id, "mime": mime, "width": width, "height": height, "size": size, "sha256": digest}

    def create(self, title: Any, size: Any, slides: Any, request_id: Optional[str] = None, *, actor: str = "agent") -> Dict[str, Any]:
        if request_id is not None:
            _request_id(request_id)
        now = utcnow()
        doc = dm.create_document(title, size, slides, now, title_guarded=actor == "owner")
        result = {"document_id": doc["id"], "revision": 1,
                  "created": [{"op": index, "slide_id": slide["id"], "element_ids": [item["id"] for item in slide["elements"]]}
                              for index, slide in enumerate(doc["slides"])]}
        digest = body_hash([title, size, slides, actor]) if request_id is not None else None
        with self._write() as conn:
            if request_id is not None:
                earlier = conn.execute("SELECT body_hash, result FROM creates WHERE request_id=?", (request_id,)).fetchone()
                replay = self._replay(earlier, digest)
                if replay is not None:
                    return {**replay, "replayed": True}
            self._insert_new(conn, doc, "create", now)
            if request_id is not None:
                conn.execute("INSERT INTO creates VALUES (?,?,?)", (request_id, digest, dumps(result)))
        return {**result, "replayed": False}

    def _change(self, document_id: str, expected_revision: Any, request_id: str, digest: str,
                change: Callable[[sqlite3.Connection, dict, str], Tuple[dict, dict, dict]]) -> dict:
        _request_id(request_id)
        with self._write() as conn:
            current, pos, floor, top = self._stack(conn, document_id)
            replay = self._replay(self._request(conn, document_id, request_id), digest)
            if replay is not None:
                return {**replay, "replayed": True}
            self._expect(current, expected_revision)
            now = utcnow()
            doc, result, summary = change(conn, self._load(conn, document_id), now)
            pos += 1
            new_floor = max(floor, pos - HISTORY_ROWS)
            forked, pruned = pos <= top, new_floor > floor
            if forked or pruned:
                conn.execute("DELETE FROM snapshots WHERE document_id=? AND (pos>=? OR pos<?)", (document_id, pos, new_floor))
            doc["revision"] = current + 1
            pinned = self._snapshot(conn, doc, pos)
            if forked or pruned:
                self._collect(conn, document_id, now)
            if pinned:
                new_floor = self._trim_media_history(conn, document_id, pos, new_floor, now)
            conn.execute("UPDATE documents SET title=?, revision=?, slides=?, updated_at=?, stack_pos=?, stack_floor=?, stack_top=? WHERE id=?",
                         (doc["title"], doc["revision"], len(doc["slides"]), now, pos, new_floor, pos, document_id))
            self._event(conn, document_id, doc["revision"], "patch", summary, now)
            result["revision"] = doc["revision"]
            conn.execute("INSERT INTO requests VALUES (?,?,?,?)", (document_id, request_id, digest, dumps(result)))
            return {**result, "replayed": False}

    def patch(self, document_id: str, expected_revision: Any, ops: Any, request_id: str, actor: str) -> Dict[str, Any]:
        def change(conn: sqlite3.Connection, doc: dict, now: str) -> Tuple[dict, dict, dict]:
            done = dm.apply_ops(doc, ops, actor, now, self._media_ids(conn, document_id, now))
            return done["document"], {"applied": True, "changed": len(ops), "created": done["created"],
                                      "comment_ids": done["comment_ids"]}, done["summary"]
        return self._change(document_id, expected_revision, request_id,
                            body_hash(["patch", expected_revision, {"ops": ops, "actor": actor}]), change)

    def add_image(self, document_id: str, expected_revision: Any, slide_id: Any, request_id: str,
                  source: dict, read_bytes: Callable[[Any], bytes]) -> Dict[str, Any]:
        """Store and place an image in the same revision; replay from its original arguments."""
        _request_id(request_id)
        digest = body_hash(["image", expected_revision, slide_id, source])

        def replay_receipt() -> Optional[dict]:
            row = self._run(lambda conn: self._request(conn, document_id, request_id))
            return self._replay(row, digest)

        replay = replay_receipt()
        if replay is not None:
            return {**replay, "replayed": True}
        dm._id(slide_id, "slide_id", "s")
        # A fresh request reads and decodes outside SQLite's writer lock. The
        # transaction checks the receipt again before changing the deck.
        try:
            data = read_bytes(source.get("path"))
            info = check_image(data)
            _, width, height = info
            box = _image_box(source, width, height)
        except DocError:
            replay = replay_receipt()  # another writer may have won during the read
            if replay is not None:
                return {**replay, "replayed": True}
            raise

        def change(conn: sqlite3.Connection, doc: dict, now: str) -> Tuple[dict, dict, dict]:
            # The insert is never committed as a pending upload: _snapshot pins
            # it in this transaction, or the whole placement rolls back.
            media_id = dm.new_id("m")
            self._insert_image(conn, document_id, media_id, data, info, _expires(now, MEDIA_TTL_SEC))
            element = {"type": "image", "media_id": media_id, **box}
            done = dm.apply_ops(doc, [{"op": "add_element", "slide_id": slide_id, "element": element}], "agent", now,
                                dm.image_media_ids(doc) | {media_id})
            created = done["created"]
            return done["document"], {"applied": True, "changed": 1, "created": created, "media_id": media_id,
                                      "slide_id": slide_id, "element_id": created[0]["element_ids"][0],
                                      "width": width, "height": height}, done["summary"]
        return self._change(document_id, expected_revision, request_id, digest, change)

    def history(self, document_id: str, expected_revision: Any, action: str, request_id: str) -> Dict[str, Any]:
        _request_id(request_id)
        digest = body_hash(["history", expected_revision, action])
        with self._write() as conn:
            current, pos, floor, top = self._stack(conn, document_id)
            replay = self._replay(self._request(conn, document_id, request_id), digest)
            if replay is not None:
                return {**replay, "replayed": True}
            self._expect(current, expected_revision)
            if action == "undo":
                if pos == floor:
                    if floor:
                        raise DocError("history_exhausted", "that change is older than the kept undo history")
                    raise DocError("nothing_to_undo", "there is no earlier change to return to")
                pos -= 1
            elif action == "redo":
                if pos == top:
                    raise DocError("nothing_to_redo", "there is nothing to redo")
                pos += 1
            else:
                raise DocError("invalid_input", "action must be undo or redo", path="action")
            restored, text = conn.execute("SELECT revision, content FROM snapshots WHERE document_id=? AND pos=?",
                                          (document_id, pos)).fetchone()
            doc, now, revision = json.loads(text), utcnow(), current + 1
            conn.execute("UPDATE documents SET title=?, revision=?, slides=?, updated_at=?, stack_pos=? WHERE id=?",
                         (doc["title"], revision, len(doc["slides"]), now, pos, document_id))
            self._event(conn, document_id, revision, action, {"restore": restored}, now)
            result = {"history": self._history(conn, document_id), "restored": restored, "kind": action, "revision": revision}
            conn.execute("INSERT INTO requests VALUES (?,?,?,?)", (document_id, request_id, digest, dumps(result)))
            return {**result, "replayed": False}

    def add_media(self, document_id: str, data: bytes) -> Dict[str, Any]:
        """A widget image upload reserves bytes for a later patch; it changes no revision."""
        info = check_image(data)
        with self._write() as conn:
            self._stack(conn, document_id)
            now = utcnow()
            self._collect(conn, document_id, now)
            count, size = conn.execute("SELECT COUNT(*), COALESCE(SUM(size),0) FROM media "
                                       "WHERE document_id=? AND pending_until IS NOT NULL", (document_id,)).fetchone()
            _check_media_limit(count + 1, size + len(data), "pending uploads for the deck")
            return self._insert_image(conn, document_id, dm.new_id("m"), data, info, _expires(now, MEDIA_TTL_SEC))

    def delete(self, document_id: str, expected_revision: Any, request_id: Optional[str] = None) -> Dict[str, Any]:
        if request_id is not None:
            _request_id(request_id)
        digest = body_hash(["delete", expected_revision]) if request_id is not None else None
        result = {"deleted": True}
        with self._write() as conn:
            if request_id is not None:
                replay = self._replay(self._request(conn, document_id, request_id), digest)
                if replay is not None:
                    return replay
            current, *_ = self._stack(conn, document_id)
            self._expect(current, expected_revision)
            for table in ("snapshots", "history", "requests", "media", "imports", "documents"):
                key = "id" if table == "documents" else "document_id"
                conn.execute(f"DELETE FROM {table} WHERE {key}=?", (document_id,))
            if request_id is not None:
                conn.execute("INSERT INTO requests VALUES (?,?,?,?)", (document_id, request_id, digest, dumps(result)))
        return result

    def save_import(self, payload: Dict[str, Any]) -> str:
        import_id, now = dm.new_id("i"), utcnow()
        try:
            packed = _preview_data(payload, encode=True)
            images = dumps(packed.pop("images"))
            text = dumps(packed)
        except (TypeError, ValueError, RecursionError) as exc:
            raise DocError("pptx_failed", "the converter returned non-JSON preview fields") from exc
        with self._write() as conn:
            conn.execute("DELETE FROM imports WHERE expires_at<=?", (now,))
            conn.execute("INSERT INTO imports VALUES (?,?,?,?,?)",
                         (import_id, _expires(now, IMPORT_TTL_SEC), None, text, images))
        return import_id

    @staticmethod
    def _import(conn: sqlite3.Connection, import_id: str, now: str, *, view: str) -> tuple:
        fields = {
            "full": "payload, images",
            "outline": "payload, NULL",
            "pending": "CASE WHEN document_id IS NULL THEN payload END, CASE WHEN document_id IS NULL THEN images END",
            "receipt": "NULL, NULL",
        }[view]
        row = conn.execute(f"SELECT document_id, {fields} FROM imports WHERE id=? AND expires_at>?",
                           (import_id, now)).fetchone()
        if row is None:
            raise DocError("not_found", "that import does not exist or has expired", import_id=import_id)
        return row

    def load_import(self, import_id: str, *, include_images: bool = True) -> Dict[str, Any]:
        """For pagination, read only the payload with image references, not the encoded images."""
        view = "full" if include_images else "outline"
        _, text, images = self._run(lambda conn: self._import(conn, import_id, utcnow(), view=view))
        return _unpack_import(text, images) if include_images else json.loads(text)

    def _import_replay(self, conn: sqlite3.Connection, document_id: str) -> dict:
        self._stack(conn, document_id)
        return {"document_id": document_id, "revision": 1, "replayed": True}

    def apply_import(self, import_id: str, build: Callable[[Dict[str, Any]], Tuple[Dict[str, Any], Dict[str, bytes]]]) -> Dict[str, Any]:
        """Create a new deck from the preview once, even across concurrent applies."""
        with self._read() as conn:
            existing, text, images = self._import(conn, import_id, utcnow(), view="pending")
            if existing is not None:
                return self._import_replay(conn, existing)
        try:
            doc, media = build(_unpack_import(text, images))
            doc, checks = self._prepare_install(doc, media)
        except DocError:
            with self._read() as conn:
                existing, _, _ = self._import(conn, import_id, utcnow(), view="receipt")
                if existing is not None:
                    return self._import_replay(conn, existing)
            raise

        # Payload and images are immutable for this preview ID. Recheck the
        # live row without rereading either, then commit the deck and link together.
        with self._write() as conn:
            now = utcnow()
            existing, _, _ = self._import(conn, import_id, now, view="receipt")
            if existing is not None:
                return self._import_replay(conn, existing)
            doc_id = self._install(conn, doc, media, checks, now)
            conn.execute("UPDATE imports SET document_id=? WHERE id=?", (doc_id, import_id))
        return {"document_id": doc_id, "revision": 1, "replayed": False}

    @staticmethod
    def _prepare_install(doc: dict, media: Dict[str, bytes]) -> Tuple[dict, Dict[str, Tuple[str, int, int]]]:
        _check_media_limit(len(media), sum(map(len, media.values())), "the imported deck")
        doc = dm.normalize_document(doc, set(media))
        if media.keys() != dm.image_media_ids(doc):
            raise DocError("invalid_input", "the import must contain exactly the images used by the document", path="media")
        return doc, {key: check_image(data) for key, data in media.items()}

    def _install(self, conn: sqlite3.Connection, doc: dict, media: Dict[str, bytes],
                 checks: Dict[str, Tuple[str, int, int]], now: str) -> str:
        for key, data in media.items():
            self._insert_image(conn, doc["id"], key, data, checks[key], None)
        self._insert_new(conn, doc, "import", now)
        return doc["id"]

    def install(self, doc: Dict[str, Any], media: Dict[str, bytes]) -> Dict[str, Any]:
        """A new deck from a portable file, without a preview."""
        doc, checks = self._prepare_install(doc, media)
        with self._write() as conn:
            document_id = self._install(conn, doc, media, checks, utcnow())
        return {"document_id": document_id, "revision": 1}

    def portable(self, document_id: str) -> Dict[str, Any]:
        doc, blobs = self.deck_snapshot(document_id)
        media = {key: f"data:{mime};base64," + base64.b64encode(data).decode("ascii") for key, (mime, data) in blobs.items()}
        return {"format": "slides", "format_version": dm.FORMAT_VERSION, "document": doc, "media": media}


__all__ = ["MAX_MEDIA_TOTAL", "Store", "check_image", "dumps"]
