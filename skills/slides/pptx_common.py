"""Low-level pieces shared by the Slides PPTX converter.

Safe reading of a ZIP package and its XML (no DTD, no entities, bounded
size and depth), PNG/JPEG orientation handling, and XML escaping
for the parts the converter writes. Nothing here touches the disk.
"""
from __future__ import annotations

import io
import posixpath
import struct
import zipfile
import xml.parsers.expat as expat
from typing import TYPE_CHECKING, Dict, List, Optional, Tuple
from xml.sax.saxutils import escape as _escape, quoteattr

from .document import MAX_IMAGE_BYTES

if TYPE_CHECKING:
    from PIL.Image import Image

EMU_PER_PX = 6350
MAX_FILE_BYTES = 32 * 1024 * 1024
MAX_PARTS = 3000
MAX_PART_BYTES = 16 * 1024 * 1024
MAX_TOTAL_UNCOMPRESSED = 200 * 1024 * 1024
MAX_XML_BYTES = 8 * 1024 * 1024
MAX_XML_DEPTH = 64

NS_A = "http://schemas.openxmlformats.org/drawingml/2006/main"
NS_P = "http://schemas.openxmlformats.org/presentationml/2006/main"
NS_R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
NS_REL = "http://schemas.openxmlformats.org/package/2006/relationships"
NS_CT = "http://schemas.openxmlformats.org/package/2006/content-types"
NS_DC = "http://purl.org/dc/elements/1.1/"
NS_CP = "http://schemas.openxmlformats.org/package/2006/metadata/core-properties"
NS_DCTERMS = "http://purl.org/dc/terms/"
NS_XSI = "http://www.w3.org/2001/XMLSchema-instance"

REL_OFFICE_DOCUMENT = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument"
REL_SLIDE = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide"
REL_SLIDE_LAYOUT = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/slideLayout"
REL_SLIDE_MASTER = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/slideMaster"
REL_THEME = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/theme"
REL_IMAGE = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/image"
REL_CORE = "http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties"
REL_APP = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/extended-properties"

CT_PRES = "application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml"
CT_SLIDE = "application/vnd.openxmlformats-officedocument.presentationml.slide+xml"
CT_SLIDE_MASTER = "application/vnd.openxmlformats-officedocument.presentationml.slideMaster+xml"
CT_SLIDE_LAYOUT = "application/vnd.openxmlformats-officedocument.presentationml.slideLayout+xml"
CT_THEME = "application/vnd.openxmlformats-officedocument.theme+xml"
CT_CORE = "application/vnd.openxmlformats-package.core-properties+xml"
CT_APP = "application/vnd.openxmlformats-officedocument.extended-properties+xml"


class Node:
    """One XML element with its text, tail and ordered children."""

    __slots__ = ("tag", "attrib", "text", "tail", "children")

    def __init__(self, tag: str, attrib: Dict[str, str]) -> None:
        self.tag, self.attrib, self.text, self.tail, self.children = tag, attrib, "", "", []


class _Refused(Exception):
    pass


def _refuse(*_args: object) -> None:
    raise _Refused()


def parse_xml(data: Optional[bytes]) -> Optional[Node]:
    """Parse one XML part, or return ``None`` for an empty part. ``ValueError`` names what is refused."""
    if data is None:
        return None
    if len(data) > MAX_XML_BYTES:
        raise ValueError(f"an XML part is larger than {MAX_XML_BYTES} bytes")
    if not data.strip():
        return None
    root: List[Optional[Node]] = [None]
    stack: List[Node] = []

    def start(tag: str, attrib: Dict[str, str]) -> None:
        if len(stack) >= MAX_XML_DEPTH:
            _refuse()
        node = Node(tag, attrib)
        if stack:
            stack[-1].children.append(node)
        else:
            root[0] = node
        stack.append(node)

    def end(_tag: str) -> None:
        stack.pop()

    def chars(text: str) -> None:
        if not stack:
            return
        node = stack[-1]
        if node.children:
            last = node.children[-1]
            last.tail = (last.tail or "") + text
        else:
            node.text = (node.text or "") + text

    parser = expat.ParserCreate(namespace_separator="|")
    parser.StartElementHandler, parser.EndElementHandler, parser.CharacterDataHandler = start, end, chars
    parser.StartDoctypeDeclHandler = _refuse
    parser.EntityDeclHandler = _refuse
    parser.ExternalEntityRefHandler = lambda *a: 0
    try:
        parser.Parse(data, True)
    except _Refused:
        raise ValueError("XML declares a DTD or an entity; the file is refused") from None
    except expat.ExpatError as error:
        raise ValueError(f"an XML part is not well-formed ({error})") from None
    if root[0] is None:
        return None
    return root[0]


def qname(node: Node) -> Tuple[Optional[str], str]:
    """``(namespace, local name)``; expat writes them as ``uri|local``."""
    tag = node.tag
    if "|" in tag:
        uri, _, local = tag.partition("|")
        return uri, local
    return None, tag


def is_tag(node: Node, uri: Optional[str], name: str) -> bool:
    return qname(node) == (uri, name)


def find(node: Optional[Node], uri: str, name: str) -> Optional[Node]:
    """The first direct child in a namespace, or ``None``."""
    if node is None:
        return None
    for child in node.children:
        if is_tag(child, uri, name):
            return child
    return None


def find_all(node: Optional[Node], uri: str, name: str) -> List[Node]:
    if node is None:
        return []
    return [child for child in node.children if is_tag(child, uri, name)]


def local_find(node: Optional[Node], name: str) -> Optional[Node]:
    """The first direct child with a local name in any namespace (themes and masters use one)."""
    if node is None:
        return None
    for child in node.children:
        if qname(child)[1] == name:
            return child
    return None


def local_find_all(node: Optional[Node], name: str) -> List[Node]:
    if node is None:
        return []
    return [child for child in node.children if qname(child)[1] == name]


def find_deep(node: Optional[Node], uri: str, name: str) -> Optional[Node]:
    """The first descendant in a namespace, at any depth."""
    pending = [node] if node is not None else []
    while pending:
        current = pending.pop(0)
        for child in current.children:
            if is_tag(child, uri, name):
                return child
            pending.append(child)
    return None


def x(value: str) -> str:
    """Escape text for XML content or an attribute value."""
    return _escape(value, {'"': "&quot;"})


def attr(value: object) -> str:
    return quoteattr(str(value))


def _exif_orientation(image: Image) -> int:
    from PIL.Image import Exif

    raw = image.info.get("exif")
    if not raw:
        return 1
    # Use the embedded EXIF block, not Pillow's fallback to XMP orientation.
    exif = Exif()
    try:
        exif.load(raw)
        value = exif.get(274, 1)
    except (OSError, SyntaxError, ValueError, struct.error):
        return 1  # A broken optional tag does not make the image unreadable.
    return value if type(value) is int and 2 <= value <= 8 else 1


def _display_size(size: Tuple[int, int], orientation: int) -> Tuple[int, int]:
    w, h = size
    return (h, w) if orientation >= 5 else (w, h)


def display_image_size(image: Image) -> Tuple[int, int]:
    """Displayed size of a validated Pillow PNG or JPEG, after loading its pixels."""
    return _display_size(image.size, _exif_orientation(image))


def read_picture(data: bytes, *, bake_orientation: bool = False) -> Optional[Tuple[bytes, str, int, int]]:
    """PNG/JPEG bytes, MIME and displayed dimensions, or None for an unsupported signature.

    Callers bound the input size. Bake EXIF into the exported copy so crop and
    fit work in viewers that do not use EXIF. Import retains the input bytes.
    """
    from PIL import Image

    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        mime, format_ = "image/png", "PNG"
    elif data.startswith(b"\xff\xd8\xff"):
        mime, format_ = "image/jpeg", "JPEG"
    else:
        return None
    try:
        with Image.open(io.BytesIO(data), formats=(format_,)) as image:
            w, h = image.size
            if max(w, h) > 1 << 16 or (Image.MAX_IMAGE_PIXELS is not None and w * h > Image.MAX_IMAGE_PIXELS):
                raise ValueError("the picture has too many pixels to decode safely")
            if format_ == "PNG" and "exif" not in image.info and b"eXIf" in data:
                # Pillow must load pixels to see a PNG eXIf chunk after IDAT.
                image.load()
            orientation = _exif_orientation(image)
            w, h = _display_size(image.size, orientation)
            if not bake_orientation or orientation == 1:
                return data, mime, w, h
            if getattr(image, "is_animated", False):
                raise ValueError("an animated PNG with EXIF orientation cannot be written to PowerPoint")
            methods = (Image.Transpose.FLIP_LEFT_RIGHT, Image.Transpose.ROTATE_180, Image.Transpose.FLIP_TOP_BOTTOM,
                       Image.Transpose.TRANSPOSE, Image.Transpose.ROTATE_270, Image.Transpose.TRANSVERSE,
                       Image.Transpose.ROTATE_90)
            options: Dict[str, object] = {"icc_profile": image.info.get("icc_profile"), "exif": b""}
            with image.transpose(methods[orientation - 2]) as upright:
                # A full-resolution JPEG at quality 95 can exceed its input size.
                # Try at most twice more rather than resizing the picture.
                for quality in (95, 85, 75) if format_ == "JPEG" else (None,):
                    if quality is not None:
                        options["quality"] = quality
                    with io.BytesIO() as buffer:
                        upright.save(buffer, format_, **options)
                        if buffer.tell() <= MAX_IMAGE_BYTES:
                            return buffer.getvalue(), mime, w, h
            raise ValueError("correcting EXIF orientation exceeds 8 MiB; use a smaller image or download a Slides file")
    except Image.DecompressionBombError as error:
        raise ValueError("the picture has too many pixels to decode safely") from error
    except (OSError, SyntaxError, struct.error) as error:
        raise ValueError(f"the picture bytes could not be read: {type(error).__name__}") from error


def resolve_part(base: str, target: str) -> str:
    """The package name a relationship target names, from the part that points at it."""
    if "\\" in target:
        raise ValueError("a relationship target has a backslash")
    name = target[1:] if target.startswith("/") else posixpath.normpath(posixpath.join(posixpath.dirname(base), target))
    if name.startswith("..") or name.startswith("/"):
        raise ValueError("a relationship target leaves the package")
    return name


class Package:
    """A ZIP package read from memory with a bound on parts, sizes and work."""

    def __init__(self, data: bytes) -> None:
        if not isinstance(data, (bytes, bytearray)):
            raise ValueError("a PowerPoint file must be bytes")
        if not data:
            raise ValueError("the file is empty")
        if len(data) > MAX_FILE_BYTES:
            raise ValueError(f"the file is larger than {MAX_FILE_BYTES} bytes")
        try:
            self._zip = zipfile.ZipFile(io.BytesIO(bytes(data)))
        except (zipfile.BadZipFile, OSError, EOFError, ValueError) as error:
            raise ValueError(f"not a PowerPoint file (unreadable ZIP: {error})") from None
        infos = self._zip.infolist()
        if len(infos) > MAX_PARTS:
            raise ValueError(f"the package holds more than {MAX_PARTS} parts")
        if sum(info.file_size for info in infos) > MAX_TOTAL_UNCOMPRESSED:
            raise ValueError(f"the package expands to more than {MAX_TOTAL_UNCOMPRESSED // (1024 * 1024)} MiB")
        self._names: Dict[str, zipfile.ZipInfo] = {}
        for info in infos:
            self._names.setdefault(info.filename.lower(), info)
        self._read = 0

    def info(self, name: str) -> Optional[zipfile.ZipInfo]:
        return self._names.get(name.lower())

    def read(self, name: str) -> bytes:
        info = self._names.get(name.lower())
        if info is None:
            raise ValueError(f"the package has no part {name}")
        if info.flag_bits & 1:
            raise ValueError(f"the part {name} is encrypted")
        if info.file_size > MAX_PART_BYTES:
            raise ValueError(f"the part {name} is larger than {MAX_PART_BYTES} bytes")
        self._read += info.file_size
        if self._read > MAX_TOTAL_UNCOMPRESSED:
            raise ValueError("the package holds more expanded data than the limit allows")
        try:
            return self._zip.read(info)
        except (zipfile.BadZipFile, OSError, EOFError, RuntimeError, ValueError) as error:
            raise ValueError(f"the part {name} cannot be read ({error})") from None
