"""Inventory and stage named Hermes skill files; read change evidence as data."""
from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import shutil
import stat
import tarfile
import unicodedata
import zipfile
import zlib
from contextlib import closing, contextmanager
from pathlib import Path


MIB = 1024 ** 2
ARCHIVE_LIMIT, FILE_LIMIT, SELECTION_LIMIT = 64 * MIB, 8 * MIB, 24 * MIB
ENTRY_LIMIT, PAGE = 5000, 24
SUPPORT_DIRS = {"scripts", "templates", "references", "assets"}
RESOURCES = SUPPORT_DIRS | {"examples"}
GENERATED = {"__pycache__", "node_modules", "site-packages", "venv", "__macosx"}
BACKUP_MARKERS = {".env", "auth.json", "vault.key", "vault.json.enc", "gateway-connections.json",
                  "gateway-connection-tokens.json"}
# Match Hub release_digest.SENSITIVE_NAMES without importing build-time code.
CREDENTIAL_NAMES = BACKUP_MARKERS | {
    ".env.local", ".env.production", ".env.staging", ".env.development", ".env.dev", ".env.test",
    "credentials.json", "service-account.json", "secrets.yaml", "secrets.json", "secrets.toml",
    "secrets.ini", "aws-credentials.json", "gcp-service-account.json", "id_rsa", "id_ed25519",
    "id_ecdsa", "id_dsa", ".git-credentials", ".netrc", ".npmrc", ".pypirc",
}
WINDOWS_DEVICES = {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"} | {
    f"{prefix}{digit}" for prefix in ("COM", "LPT") for digit in "123456789¹²³"
}
LEDGER = ".curator_ledger.jsonl"
CHANGE_FILES = {"baseline_skill.md", "evolved_skill.md", "evolved_candidate.md", "metrics.json", "skill.diff"}
SHARE = "name a copied skill folder, a skills-only ZIP, or a reviewed Hermes profile export"


def _parts(name):
    parts = name.split("/")
    if len(name) > 1024 or any(
        p in {"", ".", ".."} or p.endswith((".", " "))
        or p.partition(".")[0].rstrip(" ").upper() in WINDOWS_DEVICES
        or any(c in '<>:"\\|?*' or not c.isprintable() for c in p) for p in parts
    ):
        raise ValueError("source holds a path that is not a plain, portable relative name")
    return tuple(parts)


def _link(info):
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _stat(path):
    if ".." in path.parts or any(_link(p.lstat()) for p in (*reversed(path.parents), path)):
        raise ValueError("name the original path directly; linked paths are not read")
    return path.lstat()


def _open_local(path):
    before = _stat(path)
    if not stat.S_ISREG(before.st_mode):
        raise ValueError("only a regular source file can be opened")
    no_link = getattr(os, "O_NOFOLLOW", 0)
    flags = os.O_RDONLY | no_link | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    if no_link and os.open in os.supports_dir_fd:
        # Anchor each directory before descending: even a replaced link is not
        # passed through to a file open on platforms with directory descriptors.
        dir_flags = os.O_RDONLY | os.O_DIRECTORY | no_link
        fd = os.open(path.anchor, dir_flags)
        try:
            for component in path.parts[1:-1]:
                child = os.open(component, dir_flags, dir_fd=fd)
                os.close(fd)
                fd = child
            stream = os.fdopen(os.open(path.name, flags, dir_fd=fd), "rb")
        finally:
            os.close(fd)
    else:
        stream = os.fdopen(os.open(path, flags), "rb")
    if not os.path.samestat(before, os.fstat(stream.fileno())):
        stream.close()
        raise ValueError("source file changed while opening it; inspect again")
    return stream


def _portable_key(path):
    return unicodedata.normalize("NFC", path).casefold()


def _check_spelling(parts, prefixes):
    for i in range(1, len(parts) + 1):
        name = "/".join(parts[:i])
        if prefixes.setdefault(_portable_key(name), name) != name:
            raise ValueError("case/Unicode-equivalent paths would collide")


def _read(entry, name):
    if entry is None:
        raise ValueError(f"{name}: link, special file, or unsupported ZIP member; no data read")
    size, open_file = entry
    if size > FILE_LIMIT:
        raise ValueError(f"{name}: over the {FILE_LIMIT // MIB} MiB file limit; choose a smaller source")
    with closing(open_file()) as stream:
        data = stream.read(FILE_LIMIT + 1)
    if len(data) != size:
        raise ValueError(f"{name}: file size changed or stream is incomplete; inspect again")
    return data


def _local_member(path):
    info = path.lstat()
    return (info.st_size, lambda: _open_local(path)) if stat.S_ISREG(info.st_mode) and not _link(info) else None


def _hex_name(name, length):
    return len(name) == length and all(c in "0123456789abcdef" for c in name)


def _original_name(name):
    # The host can prefix an attachment with its ID or hide a leading dot
    # from the artifact path with an underscore.
    token, sep, rest = name.partition("_")
    base = rest if sep and _hex_name(token, 32) else name
    return base[1:] if base.startswith("_.") else base


def _hidden(parts):
    return any(name.startswith(".") or name.lower() in CREDENTIAL_NAMES | GENERATED
               or name.lower().endswith((".env", ".pyc", ".pyo"))
               for name in map(_original_name, parts))


def _skills_prefix(roots, is_dir, has_file):
    """For loose collections, recognise just the conventional skills wrapper."""
    if has_file("SKILL.md"):
        return ""
    visible = [name for name in roots if not _hidden((name,))]
    if len(visible) == 1:
        top = visible[0]
        nested = f"{top}/skills"
        if is_dir(nested) and not has_file(f"{top}/SKILL.md"):
            return nested + "/"
    return "skills/" if is_dir("skills") else ""


def _folder_names(path):
    names = []
    with os.scandir(path) as directory:
        for item in directory:
            if len(names) == ENTRY_LIMIT:
                raise ValueError(f"folder exceeds {ENTRY_LIMIT} entries; name a smaller folder")
            names.append(item.name)
    return names


def _index_folder(path):
    roots = _folder_names(path)
    if any(_original_name(name).lower() in BACKUP_MARKERS for name in roots):
        raise ValueError(f"folder looks like a full or credential-bearing backup; {SHARE}")

    def is_dir(name):
        try:
            return stat.S_ISDIR(_stat(path / name).st_mode)
        except (FileNotFoundError, NotADirectoryError):
            return False

    prefix = _skills_prefix(roots, is_dir, lambda name: os.path.lexists(path / name))
    root = path / prefix
    if prefix and root.parent != path and any(os.path.lexists(root.parent / name) for name in BACKUP_MARKERS):
        raise ValueError(f"folder looks like a full or credential-bearing backup; {SHARE}")
    entries = {}
    count = 0

    def unreadable(exc):
        raise exc

    for folder, dirs, files in os.walk(root, onerror=unreadable, followlinks=False):
        directory = Path(folder)
        _stat(directory)
        count += len(dirs) + len(files)
        if count > ENTRY_LIMIT:
            raise ValueError(f"folder exceeds {ENTRY_LIMIT} entries; name a smaller skill folder")
        for name in dirs[:]:
            child = directory / name
            if _hidden((name,)) or _link(child.lstat()):
                dirs.remove(name)
                entries[child.relative_to(path).as_posix()] = None
        for name in files:
            child = directory / name
            entries[child.relative_to(path).as_posix()] = _local_member(child) if not _hidden((name,)) else None
    return prefix, entries


def _zip_members(archive):
    for item in archive.infolist():
        mode = stat.S_IFMT(item.external_attr >> 16)
        plain = (mode in {0, stat.S_IFREG} and not item.flag_bits & 1
                 and item.compress_type in {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED})
        yield item.orig_filename, item.is_dir() and mode in {0, stat.S_IFDIR}, (
            (item.file_size, lambda item=item: archive.open(item)) if plain else None)


def _tar_members(archive):
    for item in archive:
        # Only regular members, never a TAR link, special file or sparse file.
        plain = item.type in (tarfile.REGTYPE, tarfile.AREGTYPE) and not item.issparse()
        yield item.name, item.isdir(), (
            (item.size, lambda item=item: archive.extractfile(item)) if plain else None)


def _index_archive(members, profile):
    seen, entries, roots, shallow_dirs = {}, {}, set(), set()
    for name, is_dir, entry in members:
        name = name.removesuffix("/") if is_dir else name
        parts = _parts(name)
        roots.add(parts[0])
        if len(seen) >= ENTRY_LIMIT:
            raise ValueError(f"archive exceeds {ENTRY_LIMIT} entries; {SHARE}")
        marker = _original_name(parts[-1]).lower() in BACKUP_MARKERS
        if (marker and (len(parts) <= 2 or parts[-3:-2] == ("profiles",))) or parts[0] == "_external":
            raise ValueError(f"archive looks like a full or credential-bearing backup; {SHARE}")
        key = _portable_key(name)
        if key in seen:
            raise ValueError("archive has duplicate or case/Unicode-equivalent member names")
        seen[key] = is_dir
        for i in (1, 2):
            if len(parts) > i or (len(parts) == i and is_dir):
                shallow_dirs.add("/".join(parts[:i]))
        if not is_dir:
            entries[name] = entry
    if profile:
        top = next(iter(roots)) if len(roots) == 1 else None
        if top not in shallow_dirs:
            raise ValueError("profile export must have one top-level folder")
        prefix = f"{top}/skills/"
    else:
        prefix = _skills_prefix(roots, shallow_dirs.__contains__, entries.__contains__)
    for name in entries:
        parts = _parts(name)
        if any(seen.get(_portable_key("/".join(parts[:i]))) is False for i in range(1, len(parts))):
            raise ValueError("archive uses the same path as a file and a folder")
    return prefix, entries


@contextmanager
def _source(name, *, evidence=False, member=None, list_evidence=False):
    path = Path(name).absolute()
    info = _stat(path)
    if stat.S_ISDIR(info.st_mode):
        if not evidence:
            yield ("folder", *_index_folder(path))
        elif list_evidence:
            yield "folder", "", _folder_evidence(path)
        elif member is not None:
            child = path.joinpath(*_parts(member))
            _stat(child)
            yield "folder", "", {member: _local_member(child)}
        else:
            raise ValueError("pass an exact --member within this folder or use --list")
        return
    lower = path.name.lower()
    profile = lower.endswith((".tar.gz", ".tgz"))
    if profile or lower.endswith(".zip"):
        if info.st_size > ARCHIVE_LIMIT:
            raise ValueError(f"archive exceeds {ARCHIVE_LIMIT // MIB} MiB; {SHARE}")
        with _open_local(path) as stream:
            if profile:
                # Cap actual gzip output, including TAR metadata and skipped data.
                # It stays in memory; no archive path is extracted to disk.
                with gzip.GzipFile(fileobj=stream) as gz:
                    blob = gz.read(ARCHIVE_LIMIT + 1)
                if len(blob) > ARCHIVE_LIMIT:
                    raise ValueError(f"uncompressed TAR exceeds {ARCHIVE_LIMIT // MIB} MiB; {SHARE}")
                with tarfile.open(fileobj=io.BytesIO(blob), mode="r:") as archive:
                    yield ("profile-export", *_index_archive(_tar_members(archive), profile=True))
            else:
                with zipfile.ZipFile(stream) as archive:
                    yield ("zip", *_index_archive(_zip_members(archive), profile=False))
    elif list_evidence:
        raise ValueError("--list needs a copied folder, ZIP or profile export")
    elif evidence and member is None:
        yield "file", "", {path.name: _local_member(path)}
    elif lower.endswith(".md") and not evidence:
        # The host may prepend an attachment ID. A single named manifest adds
        # no authority to read its siblings, even if it's still called SKILL.md.
        yield "manifest", "", {"SKILL.md": _local_member(path)}
    elif lower.endswith(".json") and not evidence:
        raise ValueError("JSON is not a skill payload; use hermes-evidence for a skills snapshot or share the actual files")
    else:
        raise ValueError(f"expected a skill directory, Markdown manifest, ZIP or profile export; {SHARE}")


def _locator(parts):
    return "/".join(parts) or "."


def _skill_index(entries, prefix):
    """Index selectable manifests separately from all skill boundaries."""
    skills, roots = {}, set()
    for name in sorted(entries, key=lambda n: (n.count("/"), n)):
        if not name.startswith(prefix) or name.split("/")[-1] != "SKILL.md":
            continue
        loc = name[len(prefix):].removesuffix("SKILL.md").rstrip("/")
        parts = _parts(loc) if loc else ()
        # In Hermes only these four subdirectories of an actual skill root
        # are reserved for resources. A category named scripts, or a nested
        # skill under examples/, can still have its own manifest.
        if _hidden(parts) or any(part in SUPPORT_DIRS and _locator(parts[:i]) in roots
                                 for i, part in enumerate(parts)):
            continue
        # An unsupported manifest still separates its files from a parent pick.
        loc = loc or "."
        roots.add(loc)
        if entries[name] is not None:
            skills[loc] = name
    return dict(sorted(skills.items())), roots


def _payload(parts):
    basename = parts[-1].upper()
    return (not _hidden(parts) and (parts == ("SKILL.md",)
            or (len(parts) > 1 and parts[0] in RESOURCES)
            or (len(parts) == 1 and basename.split(".", 1)[0]
                in {"LICENSE", "LICENCE", "COPYING", "NOTICE", "ATTRIBUTION", "README"})))


def _collect(entries, skills, roots, loc, room):
    if loc not in skills:
        raise ValueError(f"no such skill locator {loc!r}; use hermes-inspect to list exact paths")
    root = skills[loc].removesuffix("SKILL.md")
    loc_prefix = "" if loc == "." else loc + "/"
    files, data, prefixes = [], {}, {}
    skipped = 0
    for member in sorted(entries):
        if not member.startswith(root):
            continue
        relative = member[len(root):]
        parts = _parts(relative)
        if (not _payload(parts) or entries[member] is None
                or any(loc_prefix + _locator(parts[:i]) in roots for i in range(1, len(parts)))):
            skipped += 1
            continue
        _check_spelling(parts, prefixes)
        if entries[member][0] > room:
            raise ValueError(f"skill selection exceeds {SELECTION_LIMIT // MIB} MiB; choose fewer or smaller skills")
        blob = _read(entries[member], member)
        files.append({"path": relative, "source_member": member, "bytes": len(blob),
                      "sha256": hashlib.sha256(blob).hexdigest()})
        data[relative] = blob
        room -= len(blob)
    digest = hashlib.sha256(json.dumps([[f["path"], f["bytes"], f["sha256"]] for f in files],
                                      separators=(",", ":")).encode()).hexdigest()
    return {"locator": loc, "sha256": digest, "files": files, "skipped_entries": skipped}, data, room


def _page(items, offset):
    rows = items[offset:offset + PAGE]
    end = offset + len(rows)
    return {"items": rows, "total": len(items), "next_offset": end if end < len(items) else None}


def _inspect(args):
    with _source(args.source) as (kind, prefix, entries):
        skills, roots = _skill_index(entries, prefix)
        if not skills:
            raise ValueError(f"no regular SKILL.md found in {prefix or '.'}; choose a copied skill folder or file")
        result = {"source_kind": kind, "skills_root": prefix or "."}
        if args.skill is None:
            return {**result, "skills": _page([{"locator": loc, "manifest": path}
                                                for loc, path in skills.items()], args.offset)}
        skill, _, _ = _collect(entries, skills, roots, args.skill, SELECTION_LIMIT)
        skill["files"] = _page(skill["files"], args.offset)
        return {**result, "skill": skill}


def _stage(args, target, write_output):
    picks = dict(args.skill)
    if len(picks) != len(args.skill):
        raise ValueError("name each skill only once")
    if any(os.path.lexists(p / name) for p in target.parents for name in ("SKILL.md", "skill.json")):
        raise ValueError("stage outside skill payloads, in a fresh directory under the task folder")
    staged, rows, room, names = {}, [], SELECTION_LIMIT, {}
    # An ancestor and a child still stage as separate physical packages.
    paths = (loc.split("/") for loc in picks if loc != ".")
    overlap = any(_locator(parts[:i]) in picks for parts in paths for i in range(len(parts)))
    with _source(args.source) as (kind, prefix, entries):
        if kind == "folder" and any(p.samefile(args.source) for p in target.parents):
            raise ValueError("stage outside the source folder")
        skills, roots = _skill_index(entries, prefix)
        for i, (loc, expected) in enumerate(picks.items(), 1):
            summary, data, room = _collect(entries, skills, roots, loc, room)
            if summary["sha256"] != expected:
                raise ValueError(f"{loc!r} changed since inspection or has the wrong SHA-256; inspect and choose again")
            folder = f"skills/{i}" if overlap else ("skills" if loc == "." else f"skills/{loc}")
            for name, blob in data.items():
                relative = f"{folder}/{name}"
                _check_spelling(relative.split("/"), names)
                staged[relative] = blob
            rows.append({**summary, "folder": folder})
    receipt = {"source": Path(args.source).name, "source_kind": kind, "skills": rows}
    # Reserve the name exclusively. Record completeness last, after every copied
    # file. An interrupted folder without selection.json is not a finished pick.
    target.mkdir(mode=0o700)
    try:
        for relative, blob in staged.items():
            file = target.joinpath(*relative.split("/"))
            file.parent.mkdir(parents=True, exist_ok=True)
            with file.open("xb") as stream:
                stream.write(blob)
        write_output(target / "selection.json", (json.dumps(receipt, ensure_ascii=False, indent=2) + "\n").encode())
    except Exception:
        shutil.rmtree(target)
        raise
    return {"folder": str(target), "receipt": str(target / "selection.json"),
            "skills": [{"locator": row["locator"], "folder": row["folder"], "sha256": row["sha256"],
                        "files": len(row["files"]), "skipped_entries": row["skipped_entries"]} for row in rows]}


def _evidence_shape(parts, *, detached=False, listing=False):
    leaf = _original_name(parts[-1])
    stored_blob = parts[-3:-1] == (".curator_backups", "blobs") and _hex_name(leaf, 64)
    directories = parts[:-3] if stored_blob else parts[:-1]
    if _hidden(directories) or (leaf != LEDGER and _hidden((leaf,))):
        return None
    if leaf == LEDGER:
        return "recorded_mutations"
    if _hex_name(leaf, 64) and (stored_blob or not listing):
        return "historical_blob"
    if leaf.lower().endswith((".patch", ".diff")) or leaf in CHANGE_FILES:
        return "change_artifact"
    if leaf.lower().endswith(".json"):
        if parts[-3:-1] == ("pending", "skills"):
            return "pending_proposal"
        if detached:
            return "pending_or_snapshot"
    return None


def _named_directory(root, parts):
    for part in parts:
        root = root / part
        try:
            info = root.lstat()
        except FileNotFoundError:
            return None
        if not stat.S_ISDIR(info.st_mode) or _link(info):
            return None
    return root


def _folder_evidence(path):
    # No recursive search of an unpacked profile. Other selected locations
    # (e.g. a copied workspace diff) are still reachable by exact --member.
    locations = (((), (LEDGER, *CHANGE_FILES)), (("skills",), (LEDGER,)),
                 (("pending", "skills"), None), ((".curator_backups", "blobs"), None))
    entries, count = {}, 0
    for parts, known_names in locations:
        directory = _named_directory(path, parts)
        if directory is None:
            continue
        names = _folder_names(directory) if known_names is None else known_names
        count += len(names)
        if count > ENTRY_LIMIT:
            raise ValueError(f"evidence list exceeds {ENTRY_LIMIT} entries; choose an exact --member")
        for name in names:
            member = "/".join((*parts, name))
            if _evidence_shape((*parts, name), listing=True) is None:
                continue
            _parts(member)
            try:
                entries[member] = _local_member(directory / name)
            except FileNotFoundError:
                continue
    return entries


def _evidence(args):
    if args.list_members:
        with _source(args.source, evidence=True, list_evidence=True) as (kind, _, entries):
            names = sorted(name for name, entry in entries.items()
                           if entry is not None and _evidence_shape(_parts(name), listing=True))
            return {"source_kind": kind, "members": _page(names, args.offset)}

    name = args.member if args.member is not None else Path(args.source).name
    parts = _parts(name)
    label = _evidence_shape(parts, detached=args.member is None)
    if label is None:
        raise ValueError("choose an exact ledger, pending record, diff, GEPA artifact, blob or snapshot; "
                         "credential, runtime and other hidden files are not read")
    with _source(args.source, member=args.member, evidence=True) as (_, _, entries):
        if name not in entries:
            raise ValueError("named evidence member was not found; no other file was read for its content")
        blob = _read(entries[name], name)
    sha = hashlib.sha256(blob).hexdigest()
    if label == "historical_blob" and sha != _original_name(parts[-1]):
        raise ValueError("the named blob bytes do not match the hash in its filename")
    text = blob.decode("utf-8")
    if label in {"pending_proposal", "pending_or_snapshot"}:
        doc = json.loads(text.removeprefix("\ufeff"))
        if isinstance(doc, dict) and doc.get("subsystem") == "skills" and isinstance(doc.get("payload"), dict):
            label = "pending_proposal"
        elif (label == "pending_or_snapshot" and isinstance(doc, dict)
              and isinstance(doc.get("skills"), list) and "hermes_version" in doc):
            label = "skills_snapshot_no_payload"
        else:
            raise ValueError("JSON is not a recognized Hermes pending skill record or skills snapshot")
    end = min(len(text), args.offset + args.length)
    if args.offset > len(text):
        raise ValueError(f"offset is past the evidence's {len(text)} characters")
    return {"name": name, "kind": label, "sha256": sha, "bytes": len(blob), "complete_chars": len(text),
            "offset": args.offset, "text": text[args.offset:end], "next_offset": end if end < len(text) else None}


def run(args, output_target, write_output):
    if getattr(args, "offset", 0) < 0 or not 1 <= getattr(args, "length", 1) <= 12000:
        raise ValueError("offset must be nonnegative and evidence length 1–12000 characters")
    try:
        if args.command == "hermes-stage":
            result = _stage(args, output_target(args.directory), write_output)
        else:
            result = (_inspect if args.command == "hermes-inspect" else _evidence)(args)
        return {"command": args.command, "ok": True, **result}
    except (tarfile.TarError, zipfile.BadZipFile, zlib.error, EOFError, RuntimeError) as exc:
        raise ValueError(f"unreadable source: {exc}") from None
