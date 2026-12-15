"""slides files and paging: where an agent may read a file, portable files, PPTX glue, read pages."""
from __future__ import annotations

import base64
import hashlib
import json
import os
import posixpath
import re
import stat
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from . import document as dm
from . import store as st

DocError = dm.DocError
dumps = st.dumps
# Producer page size, in serialized characters, like the host's ordinary
# tool readers. The host measures delivery separately against the live window.
PAGE_CHARS = 15_000
BUNDLE_KEYS = ("format", "format_version", "document", "media")
MAX_PPTX_BYTES = 32 * 1024 * 1024
MAX_BUNDLE_BYTES = 64 * 1024 * 1024


# --------------------------------------------------------------------------- task files

def task_folders(ctx: Any, state_dir: Path) -> List[Tuple[str, Path]]:
    """Folders this task's agent may read: its selected workspace (or room folder), artifact store, drive and the skill's outputs."""
    folders: List[Tuple[str, Path]] = []
    if ctx is not None:
        try:
            workspace, admitted = getattr(ctx, "workspace_root", None), getattr(ctx, "is_workspace_mode", None)
            if workspace and callable(admitted) and admitted():
                folders.append(("the task's workspace folder", Path(str(workspace)).expanduser().resolve()))
            else:
                metadata = getattr(ctx, "task_metadata", None)
                room = metadata.get("_project_room_dir") if isinstance(metadata, dict) and not metadata.get("_project_room_note") else None
                if room:
                    folders.append(("the conversation's room folder", Path(str(room)).expanduser().resolve()))
            drive, task_id = getattr(ctx, "drive_root", None), getattr(ctx, "task_id", None)
            if drive and task_id:
                base = Path(str(drive)).resolve()
                folders.append(("the task's artifact store", base / "task_results" / "artifacts" / str(task_id)))
                folders.append(("the task's drive", base / "task_drives" / str(task_id)))
        except (OSError, RuntimeError, ValueError):
            pass
    folders.append(("this skill's outputs folder", Path(state_dir).resolve() / "outputs"))
    return folders


def _executor_mappings(ctx: Any) -> List[Tuple[str, Path]]:
    """Backend-to-host path mappings, using the same longest-prefix rule as office_reader."""
    accessor = getattr(ctx, "workspace_executor_ref", None)
    try:
        raw = accessor() if callable(accessor) else None
    except Exception:
        raw = None
    if not isinstance(raw, dict) or not raw:
        raw = getattr(ctx, "executor_ref", None)
    if not isinstance(raw, dict) or not raw:
        metadata = getattr(ctx, "task_metadata", None)
        raw = metadata.get("executor_ref") if isinstance(metadata, dict) else None
    if not isinstance(raw, dict):
        return []
    listed = raw.get("path_mappings", raw.get("mappings"))
    pairs = [(raw.get("workspace_backend_path"), raw.get("workspace_host_path"))] + [
        (item.get("backend_path"), item.get("host_path")) for item in (listed if isinstance(listed, list) else [])
        if isinstance(item, dict)]
    mappings = []
    for backend, host in pairs:
        prefix = str(backend or "").replace("\\", "/").strip().rstrip("/")
        if not prefix.startswith("/") or not str(host or "").strip() or {".", ".."} & set(prefix.split("/")):
            continue
        try:
            mappings.append((posixpath.normpath(prefix), Path(str(host).strip()).expanduser().resolve()))
        except (OSError, RuntimeError, ValueError):
            continue
    return sorted(mappings, key=lambda pair: len(pair[0]), reverse=True)


def _mapped_host_path(raw: str, mappings: List[Tuple[str, Path]]) -> Optional[Path]:
    text = raw.replace("\\", "/").rstrip("/")
    for prefix, host in mappings:
        if text == prefix or text.startswith(prefix + "/"):
            parts = [part for part in text[len(prefix):].split("/") if part and part != "."]
            return None if ".." in parts else host.joinpath(*parts)
    return None


def _protected(ctx: Any, target: Path, folders: List[Tuple[str, Path]]) -> Optional[str]:
    """The id of an artifact the task policy protects from reading, under either path spelling."""
    if ctx is None:
        return None
    metadata = getattr(ctx, "task_metadata", None)
    contract = metadata.get("task_contract") if isinstance(metadata, dict) else None
    if not isinstance(contract, dict) or not contract:
        contract = getattr(ctx, "task_contract", None)
    policy = contract.get("resource_policy") if isinstance(contract, dict) else None
    records = policy.get("protected_artifacts") if isinstance(policy, dict) else None
    base = _selected_folder(folders) or getattr(ctx, "repo_dir", None)
    mappings = None
    for record in records if isinstance(records, list) else []:
        if not isinstance(record, dict):
            continue
        allow, deny = _names(record.get("allow")), _names(record.get("deny"))
        withheld = ("read_bytes" not in allow if allow else "read_bytes" in deny if deny
                    else (record.get("role") or "black_box_reference") == "black_box_reference")
        if not withheld:
            continue
        for raw in _names(record.get("paths")):
            candidates = []
            try:
                protected = Path(raw).expanduser()
                if protected.is_absolute() or base:
                    candidates.append((protected if protected.is_absolute() else Path(base) / protected).resolve())
            except (OSError, RuntimeError, ValueError):
                pass
            if raw.startswith("/"):
                mappings = _executor_mappings(ctx) if mappings is None else mappings
                try:
                    mapped = _mapped_host_path(raw, mappings)
                    if mapped is not None:
                        candidates.append(mapped.resolve())
                except (OSError, RuntimeError, ValueError):
                    pass
            for protected in candidates:
                if _matches_protected_path(target, protected):
                    return str(record.get("id") or protected.name or "protected artifact")
    return None


def _file_stat(path: Path) -> Optional[os.stat_result]:
    try:
        return path.stat()
    except (OSError, ValueError):
        return None


def _matches_protected_path(target: Path, protected: Path) -> bool:
    if target.parts == protected.parts:
        return True
    source = _file_stat(protected)
    if source is None:
        return target == protected

    # Resolved spellings need not agree for aliases. Conversely, an equal
    # Path on Windows can name a different object in a case-sensitive folder.
    paths = (target, *target.parents) if stat.S_ISDIR(source.st_mode) else (target,)
    for path in paths:
        if path.parts == protected.parts:
            return True
        current = _file_stat(path) if source.st_ino else None
        if current is not None and current.st_ino:
            if os.path.samestat(source, current):
                return True
        elif path == protected:
            return True
    return False


def _names(value: Any) -> List[str]:
    return [item.strip() for item in ([value] if isinstance(value, str) else value if isinstance(value, list) else [])
            if isinstance(item, str) and item.strip()]


def _selected_folder(folders: List[Tuple[str, Path]]) -> Optional[Path]:
    name, folder = folders[0]
    return folder if name in ("the task's workspace folder", "the conversation's room folder") else None


def _inside(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def resolve_path(ctx: Any, state_dir: Path, raw: Any) -> Path:
    """A file of this task named by ``raw`` (absolute, or relative to its selected folder)."""
    text = raw if isinstance(raw, str) else ""
    if not text.strip() or "\0" in text:
        raise DocError("invalid_input", "path must name a file", path="path")
    folders = task_folders(ctx, state_dir)
    try:
        candidate = Path(text).expanduser()
        if not candidate.is_absolute():
            folder = _selected_folder(folders)
            if folder is None:
                raise DocError("invalid_input", "a relative path is read from the task's selected folder and this task has none; pass an absolute path",
                               path="path")
            candidate = folder / candidate
        resolved = candidate.resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        raise DocError("not_found", f"cannot resolve the path: {exc}")
    if not any(_inside(resolved, folder) for _, folder in folders):
        raise DocError("outside_allowed_roots", "the file is outside the folders this task may read",
                       allowed_roots=[name for name, _ in folders])
    protected = _protected(ctx, resolved, folders)
    if protected:
        raise DocError("task_policy_blocked", f"this task's resource policy protects {protected!r}; its bytes may not be read in this task")
    if not resolved.is_file():
        raise DocError("not_found", "the requested file does not exist or is not a regular file", path="path")
    return resolved


def read_input(ctx: Any, state_dir: Path, raw: Any, limit: int) -> bytes:
    path = resolve_path(ctx, state_dir, raw)
    try:
        with path.open("rb") as handle:
            data = handle.read(limit + 1)
    except (OSError, ValueError):
        raise DocError("file_unreadable", "the requested file could not be read", path="path")
    if len(data) > limit:
        raise DocError("too_large", f"the file is over {limit // (1024 * 1024)} MiB", path="path")
    return data


def output_name(title: str, suffix: str, filename: Any = None) -> str:
    if filename is not None and (not isinstance(filename, str) or not filename.strip()
                                 or filename.strip() in (".", "..") or any(ch in filename for ch in "/\\:\0")):
        raise DocError("invalid_input", "filename must be a bare name, not a path", path="filename")
    name = (title if filename is None else filename).strip()
    if name.lower().endswith(suffix):
        name = name[:-len(suffix)]
    stem = re.sub(r"[^\w() -]", "_", name)
    stem = re.sub(r"_+", "_", stem).strip(" ._-")[:80]
    # DOS device names are reserved on Windows even when followed by a suffix.
    if re.fullmatch(r"(?i:CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])", stem):
        stem = "slides-" + stem
    return (stem or "slides") + suffix


def write_output(state_dir: Path, filename: str, data: bytes) -> Path:
    state = state_dir.resolve()
    outputs = state / "outputs"
    target = outputs / filename
    try:
        outputs.mkdir(exist_ok=True)
        if outputs.resolve() != outputs:
            raise DocError("file_unwritable", "the Slides outputs folder cannot be used")
        handle = target.open("xb")
    except FileExistsError:
        raise DocError("already_exists", "that file already exists; choose another name", path="filename")
    except OSError:
        raise DocError("file_unwritable", "the export file could not be created")
    try:
        with handle:
            handle.write(data)
    except OSError:
        try:
            target.unlink()
        except OSError:
            raise DocError("file_unwritable", "the export failed and its incomplete file could not be removed", path=str(target))
        raise DocError("file_unwritable", "the export file could not be written")
    return target


# --------------------------------------------------------------------------- portable files

def parse_bundle(data: bytes) -> Tuple[Dict[str, Any], Dict[str, bytes]]:
    """A new document and its images from a portable Slides file, with new ids."""
    try:
        obj = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise DocError("invalid_input", "the file is not JSON: it is not a portable Slides file")
    if (not isinstance(obj, dict) or set(obj) != set(BUNDLE_KEYS) or obj["format"] != "slides"
            or type(obj["format_version"]) is not int or obj["format_version"] != 1):
        raise DocError("invalid_input", "the file is not a portable Slides file of version 1")
    if not isinstance(obj["media"], dict):
        raise DocError("invalid_input", "media must be an object", path="media")
    media: Dict[str, bytes] = {}
    for media_id, url in obj["media"].items():
        try:
            if not isinstance(url, str):
                raise ValueError("not a data URL string")
            head, encoded = url.split(",", 1)
            if head not in ("data:image/png;base64", "data:image/jpeg;base64"):
                raise ValueError("not an image data URL")
            media[media_id] = base64.b64decode(encoded, validate=True)
        except ValueError:
            raise DocError("invalid_input", "media must be a PNG or JPEG base64 data URL", path="media")
    doc = dm.normalize_document(obj["document"], set(media))
    mapping = {media_id: dm.new_id("m") for media_id in media}
    copy = dm.reidentify(doc, mapping)
    for comment in copy["comments"]:
        comment["imported"] = True
    return copy, {mapping[old]: data for old, data in media.items()}


def deck_from_import(payload: Dict[str, Any], title: Any) -> Tuple[Dict[str, Any], Dict[str, bytes]]:
    """A new document from a converter result; placements can share one image."""
    if not isinstance(payload, dict) or not isinstance(payload.get("slides"), list):
        raise DocError("pptx_failed", "the converter returned no slides")
    media: Dict[str, bytes] = {}
    media_ids: Dict[bytes, str] = {}
    slides = []
    for slide in payload["slides"]:
        elements = []
        for raw in slide.get("elements", []):
            item = dict(raw)
            data = item.pop("media", None)
            item.pop("mime", None)
            if data is not None:
                if not isinstance(data, bytes):
                    raise DocError("pptx_failed", "the converter returned image data that is not bytes")
                if data not in media_ids:
                    media_id = dm.new_id("m")
                    media_ids[data] = media_id
                    media[media_id] = data
                item["media_id"] = media_ids[data]
            elements.append(item)
        slides.append({"background": slide.get("background"), "elements": elements})
    name = (payload.get("title") or "Imported deck") if title is None else title
    return dm.create_document(name, payload.get("size"), slides, st.utcnow(), set(media)), media


def pptx_bytes(document: Dict[str, Any], media_bytes: Any) -> bytes:
    mod = _pptx()
    bare = {key: value for key, value in document.items() if key != "comments"}
    bare["comments"] = []
    try:
        return mod.export_pptx(bare, media_bytes)
    except ValueError as exc:
        raise DocError("pptx_failed", f"the deck could not be written as PPTX: {str(exc)[:300]}")
    except Exception as exc:  # a converter defect is a failure, never a partial file
        raise DocError("pptx_failed", f"{type(exc).__name__}: {str(exc)[:200]}")


def import_pptx(data: bytes) -> Dict[str, Any]:
    mod = _pptx()
    try:
        payload = mod.import_pptx(data)
        if not isinstance(payload, dict) or not isinstance(payload.get("warnings"), list):
            raise ValueError("import_pptx returned no warnings list")
        return payload
    except ValueError as exc:
        raise DocError("pptx_failed", f"the file could not be read as PPTX: {str(exc)[:300]}")
    except Exception as exc:
        raise DocError("pptx_failed", f"{type(exc).__name__}: {str(exc)[:200]}")


def _pptx() -> Any:
    try:
        from . import pptx_io
    except ImportError as exc:
        raise DocError("pptx_unavailable", f"the PPTX converter (pptx_io.py) cannot be loaded: {type(exc).__name__}: {str(exc)[:200]}")
    return pptx_io


# --------------------------------------------------------------------------- read pages

def _bad_cursor() -> DocError:
    return DocError("invalid_input", "use next_cursor from a previous page of this read", path="cursor")


def _position(cursor: Any, scope: str, version: str, pattern: str, start: str, **current: Any) -> str:
    if cursor is None:
        return start
    if not isinstance(cursor, str) or len(cursor) > 128:
        raise _bad_cursor()
    parts = cursor.split(":")
    if len(parts) != 3 or parts[0] != scope or not re.fullmatch(pattern, parts[2]):
        raise _bad_cursor()
    if parts[1] != version:
        raise DocError("stale_cursor", "the source changed; restart the read without a cursor", path="cursor", **current)
    return parts[2]


def _page(base: dict, prefix: str, body: dict, next_position: Optional[str]) -> dict:
    return {**base, **body, "complete": next_position is None,
            **({"next_cursor": prefix + next_position} if next_position is not None else {})}


def _fits(page: dict) -> bool:
    return len(dumps({"ok": True, **page})) <= PAGE_CHARS


def _row_page(base: dict, prefix: str, key: str, rows: list, start: int, phase: str,
              following: Optional[str] = None) -> dict:
    if start >= len(rows) and start != 0:
        raise _bad_cursor()
    result = _page(base, prefix, {key: []}, following)
    for end in range(start + 1, len(rows) + 1):
        next_position = f"{phase}{end}" if end < len(rows) else following
        trial = _page(base, prefix, {key: rows[start:end]}, next_position)
        # An unusually large single record is returned whole, not skipped.
        if end > start + 1 and not _fits(trial):
            break
        result = trial
    return result


def list_page(documents: list, cursor: Any) -> dict:
    version = hashlib.sha256(dumps(documents).encode("utf-8")).hexdigest()
    index = int(_position(cursor, "list", version, r"[0-9]+", "0"))
    return _row_page({}, f"list:{version}:", "documents", documents, index, "")


def preview_outline(payload: dict) -> list:
    rows = []
    for index, slide in enumerate(payload["slides"]):
        text = " ".join("".join(run["text"] for run in item["runs"])
                        for item in slide["elements"] if item["type"] == "text")
        rows.append({"index": index, "texts": [text[:160]] if text else [],
                     **({"excerpt": True} if len(text) > 160 else {})})
    return rows


def preview_page(import_id: str, payload: dict, cursor: Any) -> dict:
    base, prefix = {"import_id": import_id}, f"{import_id}:1:"
    warnings = payload["warnings"]
    slides = preview_outline(payload) if cursor is None else None
    if slides is not None:
        whole = _page(base, prefix, {"warnings": warnings, "slides": slides}, None)
        if _fits(whole):
            return whole
    position = _position(cursor, import_id, "1", r"[ws][0-9]+", "w0" if warnings else "s0")
    index = int(position[1:])
    if position[0] == "w":
        return _row_page(base, prefix, "warnings", warnings, index, "w", "s0" if payload["slides"] else None)
    if slides is None:
        slides = preview_outline(payload)
    return _row_page(base, prefix, "slides", slides, index, "s")


def read_page(document: Dict[str, Any], cursor: Any, flags: Dict[str, Any]) -> Dict[str, Any]:
    """Page over one deck revision. Repeated slide/element ids mark continued content."""
    slides, comments = document["slides"], document["comments"]
    base = {"document": {key: document[key] for key in ("id", "title", "revision", "size", "background", "guard")}, **flags}
    prefix = f"{document['id']}:{document['revision']}:"
    position = _position(cursor, document["id"], str(document["revision"]), r"s[0-9]+\.[0-9]+\.[0-9]+|c[0-9]+",
                         "s0.0.0" if slides else "c0", current_revision=document["revision"])
    if position[0] == "c":
        return _row_page(base, prefix, "comments", comments, int(position[1:]), "c")
    si, ei, ri = map(int, position[1:].split("."))
    if si >= len(slides) or ei >= max(1, len(slides[si]["elements"])):
        raise _bad_cursor()
    out: list = []
    while si < len(slides):
        slide = slides[si]
        elements = slide["elements"]
        element = elements[ei] if elements else None
        header = {key: slide[key] for key in ("id", "background", "guard")}
        same_slide = bool(out and out[-1]["id"] == slide["id"])
        previous = out[-1]["elements"] if same_slide else []
        next_position = (f"s{si}.{ei + 1}.0" if ei + 1 < len(elements) else f"s{si + 1}.0.0"
                         if si + 1 < len(slides) else "c0" if comments else None)
        trial = (out[:-1] if same_slide else out) + [{**header, "elements": previous + ([element] if element else [])}]
        if not ri and _fits(_page(base, prefix, {"slides": trial}, next_position)):
            out = trial
            if ei + 1 < len(elements):
                ei += 1
            else:
                si, ei = si + 1, 0
            continue
        if out:
            return _page(base, prefix, {"slides": out}, f"s{si}.{ei}.0")
        if element and element["type"] == "text":
            return _text_page(base, prefix, header, element, (si, ei, ri), next_position)
        if ri:
            raise _bad_cursor()
        return _page(base, prefix, {"slides": trial}, next_position)
    return _page(base, prefix, {"slides": out}, "c0" if comments else None)


def _text_page(base: dict, prefix: str, header: dict, element: dict, start: Tuple[int, int, int],
               following: Optional[str]) -> dict:
    si, ei, ri = start
    runs = element["runs"]
    if ri >= len(runs):
        raise _bad_cursor()
    result: dict = {}
    for end in range(ri + 1, len(runs) + 1):
        fragment = {**element, "runs": runs[ri:end]}
        body = {"slides": [{**header, "elements": [fragment]}]}
        if ri or end < len(runs):
            body["continued"] = True
        trial = _page(base, prefix, body, f"s{si}.{ei}.{end}" if end < len(runs) else following)
        if end > ri + 1 and not _fits(trial):
            break
        result = trial
    return result
