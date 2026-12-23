"""Shared helpers for the pdf_tools skill: JSON output, path policy, deps, fonts.

Every public entry point of this skill goes through :func:`resolve_path` so file
access stays inside the Ouroboros working directories, and through :func:`emit`
so the agent always receives machine-readable output.
"""

from __future__ import annotations

import json
import os
import pathlib
import sys
import tempfile
import unicodedata
from typing import NamedTuple, NoReturn


def emit(payload: dict) -> None:
    """Print one JSON object on stdout (the skill's only output channel)."""
    # Other encodings, such as a Windows code page, lack some characters or garble them for a reader of UTF-8.
    utf8 = (sys.stdout.encoding or "").lower() in ("utf-8", "utf8")
    json.dump(payload, sys.stdout, ensure_ascii=not utf8, indent=2)
    sys.stdout.write("\n")


def fail(message: str, *, hint: str = "", status: str = "error", code: int = 2,
         **details) -> NoReturn:
    payload = {"status": status, "error": message, **details}
    if hint:
        payload["hint"] = hint
    emit(payload)
    raise SystemExit(code)


def skill_dir() -> pathlib.Path:
    return pathlib.Path(__file__).resolve().parent.parent


def state_dir() -> pathlib.Path:
    raw = os.environ.get("OUROBOROS_SKILL_STATE_DIR", "").strip()
    if raw:
        return pathlib.Path(raw).expanduser().resolve()
    return skill_dir() / "_state"


def data_root() -> pathlib.Path | None:
    """Derive the Ouroboros data root from the injected state dir.

    The host sets ``OUROBOROS_SKILL_STATE_DIR`` to ``<data>/state/skills/<name>``,
    so the data root is three levels up. Returns ``None`` when the layout does
    not match (then only the state dir and the temp dir are writable).
    """
    sd = state_dir()
    if sd.parent.name == "skills" and sd.parent.parent.name == "state":
        return sd.parent.parent.parent
    return None


def allowed_roots() -> list[pathlib.Path]:
    roots: list[pathlib.Path] = [state_dir()]
    root = data_root()
    if root is not None:
        roots += [
            root / "uploads",
            root / "task_results",
            root / "task_drives",
            # Both Deliverables layouts are real and intentional: cloud installs
            # keep it inside the data root (/data/Deliverables), desktop installs
            # keep it beside it (~/Ouroboros/Deliverables). Non-existent ones are
            # simply never matched.
            root / "Deliverables",
            root.parent / "Deliverables",
        ]
    roots.append(pathlib.Path(tempfile.gettempdir()).resolve())
    seen: list[pathlib.Path] = []
    for candidate in roots:
        try:
            resolved = candidate.resolve()
        except OSError:
            continue
        if resolved not in seen:
            seen.append(resolved)
    return seen


def _contained(path: pathlib.Path, root: pathlib.Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def resolve_path(raw: str, *, must_exist: bool) -> pathlib.Path:
    """Resolve *raw* for READING and refuse anything outside the allowed roots."""
    if not str(raw).strip():
        fail("empty path")
    path = pathlib.Path(str(raw)).expanduser()
    try:
        path = path.resolve()
    except OSError as exc:
        fail(f"cannot resolve path: {exc}")
    roots = allowed_roots()
    if not any(_contained(path, root) for root in roots):
        fail(
            f"path outside the allowed working directories: {path}",
            hint="allowed roots: " + ", ".join(str(r) for r in roots),
        )
    if must_exist and not path.is_file():
        fail(f"file not found: {path}")
    return path


def resolve_output_path(raw: str, suffix: str) -> pathlib.Path:
    """Resolve a WRITE destination, confined to ``<state>/outputs/``.

    A bare file name (or relative path) lands under ``<state>/outputs/``. The
    required ``suffix`` is applied BEFORE the containment check, and the final
    resolved path must stay strictly inside ``outputs/`` — so traversal
    (``--out ..``) and suffix tricks cannot land a sibling of the state
    directory. Anything else is refused with an explanation instead of
    silently writing into shared task directories.
    """
    text = str(raw).strip()
    if not text:
        fail("empty output path")
    candidate = pathlib.Path(text).expanduser()
    outputs = state_dir() / "outputs"
    if not candidate.is_absolute():
        candidate = outputs / candidate
    try:
        path = candidate.resolve()
    except OSError as exc:
        fail(f"cannot resolve output path: {exc}")
    if path.suffix.lower() != suffix:
        path = path.with_suffix(suffix)
    if path == outputs or not _contained(path, outputs):
        fail(
            f"output path outside the skill outputs directory: {path}",
            hint=(
                "pass a bare file name instead; the file is created under "
                f"{outputs} and the returned JSON carries its absolute path — "
                "deliver it to the user with send_file afterwards"
            ),
            status="output_outside_state_dir",
        )
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        fail(f"cannot create output directory: {exc}")
    return path


def add_isolated_site_packages() -> None:
    """Make this skill's reviewed isolated dependencies importable."""
    env_root = skill_dir() / ".ouroboros_env"
    if not env_root.is_dir():
        return
    patterns = (
        "python/lib/python*/site-packages",
        "python/Lib/site-packages",
        "lib/python*/site-packages",
    )
    for pattern in patterns:
        for candidate in sorted(env_root.glob(pattern)):
            entry = str(candidate)
            if candidate.is_dir() and entry not in sys.path:
                sys.path.insert(0, entry)


def require(module: str, package: str):
    add_isolated_site_packages()
    try:
        return __import__(module)
    except ImportError as exc:
        fail(
            f"dependency '{package}' is not installed for this skill ({exc})",
            hint="install the skill dependencies from the Skills panel, then retry",
            status="dependency_missing",
            code=3,
        )


_FONTS = skill_dir() / "assets" / "fonts"
BUNDLED_FONT = (_FONTS / "DejaVuSansCondensed.ttf", _FONTS / "DejaVuSansCondensed-Bold.ttf")

# System fonts, tried in this order for text the bundled font cannot draw, for example Chinese.
FONT_CANDIDATES = (
    ("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
     "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
    ("/usr/share/fonts/truetype/freefont/FreeSans.ttf",
     "/usr/share/fonts/truetype/freefont/FreeSansBold.ttf"),
    ("/usr/share/fonts/dejavu/DejaVuSans.ttf",
     "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf"),
    ("/Library/Fonts/Arial Unicode.ttf", ""),
    ("/System/Library/Fonts/Supplemental/Arial Unicode.ttf", ""),
    ("/System/Library/Fonts/Supplemental/Arial.ttf",
     "/System/Library/Fonts/Supplemental/Arial Bold.ttf"),
    ("C:/Windows/Fonts/arial.ttf", "C:/Windows/Fonts/arialbd.ttf"),
    ("C:/Windows/Fonts/segoeui.ttf", "C:/Windows/Fonts/seguisb.ttf"),
)

# Emoji that generated text is full of, and the plain sign to draw when the font has no such glyph.
LOOKALIKES = {"\u2705": "\u2714", "\u274c": "\u2718", "\u2b50": "\u2605", "\u2757": "!", "\u2753": "?"}


class Font(NamedTuple):
    """One typeface, checked against the text it has to draw."""

    source: str  # "explicit", "bundled" or "system"
    regular: pathlib.Path
    bold: pathlib.Path | None  # None: the regular face draws bold text too
    faces: dict  # reportlab fonts by weight, True for bold
    swaps: dict  # characters to draw as their look-alike
    missing: list  # characters it cannot draw


def _examine(source: str, regular: pathlib.Path, bold: pathlib.Path | None, needed: dict[bool, set[str]]) -> Font:
    """Load a typeface and look up every needed character in the face that will draw it."""
    from reportlab.pdfbase.ttfonts import TTFont

    if not regular.is_file():  # opening a named pipe or a device could wait forever
        raise ValueError(f"no regular file at {regular}")
    bold = bold if bold and os.path.isfile(bold) else None
    # Named after its file: reportlab keeps the first font registered under a name and ignores later ones.
    faces = {False: TTFont(str(regular), str(regular))}
    faces[True] = TTFont(str(bold), str(bold)) if bold else faces[False]
    swaps, missing = {}, []
    for char in sorted(needed[False] | needed[True]):
        maps = [faces[weight].face.charToGlyph for weight in faces if char in needed[weight]]
        drawable = [sign for sign in (char, LOOKALIKES.get(char, char))
                    if all(glyphs.get(ord(sign)) for glyphs in maps)]
        if not drawable:
            missing.append(char)
        elif drawable[0] != char:
            swaps[char] = drawable[0]
    return Font(source, regular, bold, faces, swaps, missing)


def choose_font(needed: dict[bool, set[str]], explicit: str = "") -> Font:
    """Pick the font for a document that needs these characters, by weight (True for bold).

    The user's own font is used or refused, never replaced. Otherwise the bundled font comes first, then the first
    system font that has everything. Without a glyph a character prints as a box or not at all while the PDF's text
    layer still looks complete, so what no font can draw is an honest refusal here.
    """
    explicit = explicit.strip()
    if explicit:
        candidates = [("explicit", pathlib.Path(explicit).expanduser().resolve(), None)]
    else:
        candidates = [("bundled", *BUNDLED_FONT)]
        candidates += [("system", pathlib.Path(regular), pathlib.Path(bold) if bold else None)
                       for regular, bold in FONT_CANDIDATES if os.path.isfile(regular)]
    fonts, problems = [], []
    for candidate in candidates:
        try:
            font = _examine(*candidate, needed)
        except Exception as exc:  # noqa: BLE001 — whatever is wrong with a font file, the next one may do
            problems.append(str(exc))
            continue
        if not font.missing:
            return font
        fonts.append(font)

    if not fonts:
        fail(
            f"cannot use the {candidates[0][0]} font: {problems[0]}",
            hint=("ask for a working font file, or leave --font out if the user accepts the bundled font, which has "
                  "Cyrillic" if explicit else
                  "reinstall or update pdf_tools, its own font is damaged; do not search for or install fonts"),
            status="font_missing", code=4,
        )
    closest = min(fonts, key=lambda font: len(font.missing))
    fail(
        f"{closest.regular.name} has no glyph for {len(closest.missing)} of the characters in this text"
        + ("" if explicit else ", and no other font here has them all"),
        hint="replace emoji and ornaments with words or plain signs, but never drop letters. For letters " + (
            "leave --font out to try the bundled font if the user accepts another one, or ask for a font that has them"
            if explicit else
            "ask the user for a font file that has them and pass it with --font; do not search for or install fonts"),
        status="missing_glyphs", code=4,
        missing=[f"{char if char.isprintable() else ''} U+{ord(char):04X} {unicodedata.name(char, '')}".strip()
                 for char in closest.missing[:50]],
    )
