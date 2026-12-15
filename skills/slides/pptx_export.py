"""Writing a Slides document as an ordinary PowerPoint file (FORMAT.md §7).

The file is a minimal standard package: one blank layout and master, one theme
and one slide part per slide. Text is written as real runs, pictures as separate
PNG or JPEG parts, and shapes as the three preset geometries. Comments and
notes are omitted by design. An element or image the writer cannot include
causes a ``ValueError`` instead of a partial export.
"""
from __future__ import annotations

import io
import posixpath
import re
import zipfile
from typing import Any, Callable, Dict, List, NoReturn, Optional, Tuple

from . import pptx_common as C
from . import pptx_theme
from .document import MAX_ELEMENTS, MAX_IMAGE_BYTES, MAX_RUNS, MAX_SLIDES, MAX_TEXT, XML_INVALID

A_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"
P_NS = "http://schemas.openxmlformats.org/presentationml/2006/main"
R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
EMU = C.EMU_PER_PX
HEX = re.compile(r"^#[0-9A-Fa-f]{6}$")
GENERIC_FONTS = {"serif": "Times New Roman", "sans-serif": "Arial", "monospace": "Courier New",
                 "cursive": "Comic Sans MS", "fantasy": "Impact"}
ALIGN = {"left": "l", "center": "ctr", "right": "r"}
ANCHOR = {"top": "t", "middle": "ctr", "bottom": "b"}
HEAD = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
DECLS = f'xmlns:a="{A_NS}" xmlns:r="{R_NS}" xmlns:p="{P_NS}"'


def _fail(message: str) -> NoReturn:
    raise ValueError(f"the deck cannot be written to PowerPoint: {message}")


def _number(value: Any, what: str, low: float, high: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value or value in (float("inf"), float("-inf")):
        _fail(f"{what} is not a finite number")
    number = float(value)
    if not low <= number <= high:
        _fail(f"{what} is outside {low} to {high}")
    return number


def _color(value: Any, what: str) -> Optional[str]:
    if value is None:
        return None
    if not isinstance(value, str) or not HEX.fullmatch(value):
        _fail(f"{what} is not \"#RRGGBB\" or null")
    return value.upper()


def _text(value: Any, what: str) -> str:
    if not isinstance(value, str):
        _fail(f"{what} is not text")
    if XML_INVALID.search(value):
        _fail(f"{what} holds a character that XML cannot carry")
    return value


def _emu(px: float) -> int:
    return int(round(px * EMU))


def _hundredths(px: float) -> int:
    """A font size in px as hundredths of a point; 1 px is 0.5 pt."""
    return int(round(px * 50))


def _latin(font: Any) -> str:
    """The first named family of a CSS family list, in the spelling PowerPoint shows."""
    for family in _text(font, "font").split(","):
        family = family.strip().strip("\"'")
        if family and family.lower() not in ("inherit", "initial", "unset"):
            return GENERIC_FONTS.get(family.lower(), family)
    return "Arial"


def _fill(color: str) -> str:
    return f'<a:solidFill><a:srgbClr val="{color[1:]}"/></a:solidFill>'


def _run_properties(tag: str, style: dict, base: dict, what: str) -> str:
    size = _number(style.get("size", base.get("size", 32)), f"{what} size", 4, 400)
    color = _color(style.get("color", base.get("color", "#111111")), f"{what} colour")
    font = C.attr(_latin(style.get("font", base.get("font", "Arial"))))
    props = f' sz="{_hundredths(size)}"'
    for key, mark, on, off in (("bold", "b", "1", "0"), ("italic", "i", "1", "0"),
                              ("underline", "u", "sng", "none")):
        if style.get(key, base.get(key, False)):
            props += f' {mark}="{on}"'
        elif base.get(key):
            props += f' {mark}="{off}"'
    fill = _fill(color) if color is not None else "<a:noFill/>"
    return (f'<a:{tag}{props} dirty="0">{fill}<a:latin typeface={font}/>'
            f'<a:ea typeface={font}/><a:cs typeface={font}/></a:{tag}>')


def _xfrm(x: float, y: float, w: float, h: float, rotation: int) -> str:
    turn = f' rot="{rotation}"' if rotation else ""
    return (f'<a:xfrm{turn}><a:off x="{_emu(x)}" y="{_emu(y)}"/>'
            f'<a:ext cx="{_emu(w)}" cy="{_emu(h)}"/></a:xfrm>')


EMPTY_TREE = ('<p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr>'
              '<p:grpSpPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="0" cy="0"/>'
              '<a:chOff x="0" y="0"/><a:chExt cx="0" cy="0"/></a:xfrm></p:grpSpPr>')


class Writer:
    """Builds the package parts of one document."""

    def __init__(self, document: dict, media_bytes: Callable[[str], Optional[bytes]]) -> None:
        if not isinstance(document, dict):
            _fail("the document is not an object")
        self.title = document["title"] if isinstance(document.get("title"), str) else "Slides"
        size = document.get("size") if isinstance(document.get("size"), dict) else {}
        self.width = int(_number(size.get("w", 1920), "size.w", 320, 7680))
        self.height = int(_number(size.get("h", 1080), "size.h", 320, 7680))
        slides = document.get("slides", [])
        if not isinstance(slides, list) or len(slides) > MAX_SLIDES:
            _fail(f"the document needs a list of at most {MAX_SLIDES} slides")
        if not slides:
            _fail("the document has no slide; a PowerPoint file needs at least one")
        self.slides: List[Dict[str, Any]] = []
        for index, slide in enumerate(slides):
            elements = slide.get("elements", []) if isinstance(slide, dict) else None
            if elements is None or not isinstance(elements, list) or len(elements) > MAX_ELEMENTS:
                _fail(f"slide {index + 1} needs a list of at most {MAX_ELEMENTS} elements")
            self.slides.append({"background": _color(slide.get("background"), f"slide {index + 1} background"),
                                "elements": elements})
        self.background = _color(document.get("background"), "the document background") or "#FFFFFF"
        self.media_bytes = media_bytes
        self.parts: List[Tuple[str, bytes]] = []
        self.media: Dict[str, Tuple[str, int, int]] = {}  # media id to part name and displayed size
        self.count = 0

    def box(self, element: dict, what: str) -> Tuple[float, float, float, float, int]:
        x = _number(element.get("x"), f"{what} x", -100000, 100000)
        y = _number(element.get("y"), f"{what} y", -100000, 100000)
        w = _number(element.get("w"), f"{what} width", 1, 20000)
        h = _number(element.get("h"), f"{what} height", 1, 20000)
        rotation = int(round(_number(element.get("rotation", 0), f"{what} rotation", -3600, 3600) * 60000))
        return x, y, w, h, rotation

    def element(self, element: Any, what: str, rels: List[Tuple[str, str, str]]) -> str:
        if not isinstance(element, dict) or element.get("type") not in ("text", "image", "shape"):
            _fail(f"{what} is not a text, image or shape element")
        self.count += 1
        box = self.box(element, what)
        if element["type"] == "image":
            return self.image(element, what, box, rels)
        xfrm = _xfrm(*box)
        if element["type"] == "text":
            inside = '<a:prstGeom prst="rect"><a:avLst/></a:prstGeom><a:noFill/><a:ln><a:noFill/></a:ln>'
            body, box_kind = self.text(element, what), '<p:cNvSpPr txBox="1"/>'
        else:
            inside, body, box_kind = self.shape(element, what), "", "<p:cNvSpPr/>"
        return (f'<p:sp><p:nvSpPr><p:cNvPr id="{self.count + 1}" name="{what}"/>{box_kind}<p:nvPr/></p:nvSpPr>'
                f'<p:spPr>{xfrm}{inside}</p:spPr>{body}</p:sp>')

    def text(self, element: dict, what: str) -> str:
        style, runs = element.get("style"), element.get("runs")
        if not isinstance(style, dict) or not isinstance(runs, list) or not 1 <= len(runs) <= MAX_RUNS:
            _fail(f"{what} needs a style and 1–{MAX_RUNS} runs")
        align = ALIGN.get(style.get("align", "left"), "l")
        anchor = ANCHOR.get(style.get("valign", "top"), "t")
        pieces: List[str] = []
        length = 0
        trailing_cr: Optional[int] = None
        defaults = _run_properties("defRPr", style, {}, what)
        for run in runs:
            if not isinstance(run, dict) or not isinstance(run.get("text"), str):
                _fail(f"{what} has a run without text")
            length += len(run["text"])
            if length > MAX_TEXT:
                _fail(f"{what} has more than {MAX_TEXT} text characters")
            props = _run_properties("rPr", run, style, what)
            value = _text(run["text"], f"{what} run")
            if not value:
                pieces.append(f"<a:r>{props}<a:t></a:t></a:r>")
                continue
            # An adjacent LF supplies the break's style even when there are
            # empty runs between it and the preceding CR.
            if trailing_cr is not None and value.startswith("\n"):
                pieces.pop(trailing_cr)
            for number, piece in enumerate(value.replace("\r\n", "\n").replace("\r", "\n").split("\n")):
                if number:
                    pieces.append(f"<a:br>{props}</a:br>")
                if piece:
                    pieces.append(f"<a:r>{props}<a:t>{C.x(piece)}</a:t></a:r>")
            trailing_cr = len(pieces) - 1 if value.endswith("\r") else None
        body = (f'<a:bodyPr vert="horz" wrap="square" lIns="0" tIns="0" rIns="0" bIns="0" anchor="{anchor}" rtlCol="0">'
                '<a:noAutofit/></a:bodyPr>')
        return f'<p:txBody>{body}<a:lstStyle/><a:p><a:pPr algn="{align}">{defaults}</a:pPr>{"".join(pieces)}</a:p></p:txBody>'


    def shape(self, element: dict, what: str) -> str:
        shape = element.get("shape")
        if shape not in ("rect", "ellipse", "triangle"):
            _fail(f"{what} is not a rect, ellipse or triangle shape")
        fill = _color(element.get("fill"), f"{what} fill")
        stroke = _color(element.get("stroke"), f"{what} stroke")
        width = _number(element.get("stroke_width", 0), f"{what} stroke width", 0, 100)
        line = ("<a:ln><a:noFill/></a:ln>" if stroke is None or not _emu(width)
                else f'<a:ln w="{_emu(width)}" algn="in">{_fill(stroke)}<a:round/></a:ln>')
        return f'<a:prstGeom prst="{shape}"><a:avLst/></a:prstGeom>{_fill(fill) if fill else "<a:noFill/>"}{line}'

    def picture_part(self, media_id: str, what: str) -> Tuple[str, int, int]:
        if media_id in self.media:
            return self.media[media_id]
        data = self.media_bytes(media_id)
        if not isinstance(data, (bytes, bytearray)) or not data:
            _fail(f"{what} names the image {media_id}, which has no stored bytes")
        if len(data) > MAX_IMAGE_BYTES:
            _fail(f"the image {media_id} is larger than 8 MiB")
        try:
            info = C.read_picture(bytes(data), bake_orientation=True)
        except ValueError as error:
            _fail(f"the image {media_id} could not be prepared ({error})")
        if info is None:
            _fail(f"the image {media_id} is not a PNG or JPEG file")
        data, mime, width, height = info
        extension = "png" if mime == "image/png" else "jpg"
        part = f"ppt/media/image{len(self.media) + 1}.{extension}"
        self.media[media_id] = (part, width, height)
        self.parts.append((part, data))
        return self.media[media_id]

    def image(self, element: dict, what: str, geometry: Tuple[float, float, float, float, int],
              rels: List[Tuple[str, str, str]]) -> str:
        media_id = element.get("media_id")
        if not isinstance(media_id, str):
            _fail(f"{what} has no media id")
        fit = element.get("fit", "cover")
        if fit not in ("cover", "contain", "fill"):
            _fail(f"{what} has fit {fit!r}; it must be cover, contain or fill")
        part, width, height = self.picture_part(media_id, what)
        x, y, w, h, rotation = geometry
        ratio = width / height
        box = w / h
        stretch, crop = "<a:stretch><a:fillRect/></a:stretch>", ""
        if ratio != box:
            if fit == "cover":
                sides = ("l", "r") if ratio > box else ("t", "b")
                cut = round((1 - (box / ratio if ratio > box else ratio / box)) / 2 * 100000)
                crop = '<a:srcRect %s="%d" %s="%d"/>' % (sides[0], cut, sides[1], cut)
            if fit == "contain":
                fw, fh = (w, w / ratio) if ratio > box else (h * ratio, h)
                x, y, w, h = x + (w - fw) / 2, y + (h - fh) / 2, fw, fh
        if not _emu(w) or not _emu(h):
            _fail(f"{what} is too thin to write at its contained size")
        xfrm = _xfrm(x, y, w, h, rotation)
        rel_id = f"rId{len(rels) + 1}"
        rels.append((rel_id, C.REL_IMAGE, "../media/" + posixpath.basename(part)))
        return (f'<p:pic><p:nvPicPr><p:cNvPr id="{self.count + 1}" name="{what}"/>'
                '<p:cNvPicPr/><p:nvPr/></p:nvPicPr>'
                f'<p:blipFill><a:blip r:embed="{rel_id}"/>{crop}{stretch}</p:blipFill>'
                f'<p:spPr>{xfrm}<a:prstGeom prst="rect"><a:avLst/></a:prstGeom></p:spPr></p:pic>')

    def slide(self, number: int, slide: Dict[str, Any]) -> None:
        rels: List[Tuple[str, str, str]] = []
        body = "".join(self.element(element, f"Shape {self.count + 2}", rels) for element in slide["elements"])
        background = ""
        if slide["background"] is not None:
            background = f"<p:bg><p:bgPr>{_fill(slide['background'])}<a:effectLst/></p:bgPr></p:bg>"
        self.parts.append((f"ppt/slides/slide{number}.xml", (
            HEAD + f"<p:sld {DECLS}><p:cSld>{background}<p:spTree>{EMPTY_TREE}" + body
            + "</p:spTree></p:cSld><p:clrMapOvr><a:masterClrMapping/></p:clrMapOvr></p:sld>").encode()))
        rels.append((f"rId{len(rels) + 1}", C.REL_SLIDE_LAYOUT, "../slideLayouts/slideLayout1.xml"))
        self.parts.append((f"ppt/slides/_rels/slide{number}.xml.rels", self.rels(rels)))

    @staticmethod
    def rels(items: List[Tuple[str, str, str]]) -> bytes:
        body = "".join(f'<Relationship Id="{C.x(a)}" Type="{C.x(b)}" Target="{C.x(c)}"/>' for a, b, c in items)
        return (HEAD + f'<Relationships xmlns="{C.NS_REL}">{body}</Relationships>').encode()


    # -- package

    def build(self) -> bytes:
        for number, slide in enumerate(self.slides, 1):
            self.slide(number, slide)
        count = len(self.slides)
        ids = "".join('<p:sldId id="%d" r:id="rId%d"/>' % (255 + number, number + 1) for number in range(1, count + 1))
        slides = [(f"rId{number + 1}", C.REL_SLIDE, f"slides/slide{number}.xml") for number in range(1, count + 1)]
        self.parts += [
            ("_rels/.rels", self.rels([("rId1", C.REL_CORE, "docProps/core.xml"), ("rId2", C.REL_APP, "docProps/app.xml"),
                                       ("rId3", C.REL_OFFICE_DOCUMENT, "ppt/presentation.xml")])),
            ("docProps/core.xml", (HEAD + '<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" '
                                      'xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:dcterms="http://purl.org/dc/terms/" '
                                      'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">'
                                      f'<dc:title>{C.x(_text(self.title, "the deck title"))}</dc:title><dc:creator>Ouroboros</dc:creator>'
                                      '</cp:coreProperties>').encode()),
            ("docProps/app.xml", (HEAD + '<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties">'
                                      f'<Application>Ouroboros</Application><Slides>{count}</Slides></Properties>').encode()),
            ("ppt/presentation.xml", (HEAD + f"<p:presentation {DECLS}>"
                                      '<p:sldMasterIdLst><p:sldMasterId id="2147483648" r:id="rId1"/></p:sldMasterIdLst>'
                                      f"<p:sldIdLst>{ids}</p:sldIdLst>"
                                      f'<p:sldSz cx="{_emu(self.width)}" cy="{_emu(self.height)}"/>'
                                      '<p:notesSz cx="6858000" cy="9144000"/></p:presentation>').encode()),
            ("ppt/_rels/presentation.xml.rels", self.rels([("rId1", C.REL_SLIDE_MASTER, "slideMasters/slideMaster1.xml")] + slides)),
            ("ppt/slideMasters/slideMaster1.xml", (HEAD + f"<p:sldMaster {DECLS}><p:cSld>"
                                      f"<p:bg><p:bgPr>{_fill(self.background)}<a:effectLst/></p:bgPr></p:bg>"
                                      f"<p:spTree>{EMPTY_TREE}</p:spTree></p:cSld>"
                                      '<p:clrMap bg1="lt1" tx1="dk1" bg2="lt2" tx2="dk2" accent1="accent1" accent2="accent2" '
                                      'accent3="accent3" accent4="accent4" accent5="accent5" accent6="accent6" hlink="hlink" folHlink="folHlink"/>'
                                      '<p:sldLayoutIdLst><p:sldLayoutId id="2147483649" r:id="rId1"/></p:sldLayoutIdLst>'
                                      + "<p:txStyles>" + "".join(f"<p:{name}>{LEVELS}</p:{name}>" for name in ("titleStyle", "bodyStyle", "otherStyle"))
                                      + "</p:txStyles></p:sldMaster>").encode()),
            ("ppt/slideMasters/_rels/slideMaster1.xml.rels", self.rels([
                ("rId1", C.REL_SLIDE_LAYOUT, "../slideLayouts/slideLayout1.xml"), ("rId2", C.REL_THEME, "../theme/theme1.xml")])),
            ("ppt/slideLayouts/slideLayout1.xml", (HEAD + f'<p:sldLayout {DECLS} type="blank">'
                                      f'<p:cSld name="Blank"><p:spTree>{EMPTY_TREE}</p:spTree></p:cSld>'
                                      '<p:clrMapOvr><a:masterClrMapping/></p:clrMapOvr></p:sldLayout>').encode()),
            ("ppt/slideLayouts/_rels/slideLayout1.xml.rels", self.rels([("rId1", C.REL_SLIDE_MASTER, "../slideMasters/slideMaster1.xml")])),
            ("ppt/theme/theme1.xml", (HEAD + pptx_theme.THEME.format(DECLS_A=f'xmlns:a="{A_NS}"')).encode()),
        ]
        overrides = "".join(
            f'<Override PartName="/{name}" ContentType="{C.CT_SLIDE}"/>' for name, _ in self.parts if name.startswith("ppt/slides/slide"))
        types = (HEAD + f'<Types xmlns="{C.NS_CT}"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                 '<Default Extension="png" ContentType="image/png"/><Default Extension="jpg" ContentType="image/jpeg"/>'
                 f'<Override PartName="/docProps/core.xml" ContentType="{C.CT_CORE}"/>'
                 f'<Override PartName="/docProps/app.xml" ContentType="{C.CT_APP}"/>'
                 f'<Override PartName="/ppt/presentation.xml" ContentType="{C.CT_PRES}"/>'
                 f'<Override PartName="/ppt/slideMasters/slideMaster1.xml" ContentType="{C.CT_SLIDE_MASTER}"/>'
                 f'<Override PartName="/ppt/slideLayouts/slideLayout1.xml" ContentType="{C.CT_SLIDE_LAYOUT}"/>'
                 f'<Override PartName="/ppt/theme/theme1.xml" ContentType="{C.CT_THEME}"/>{overrides}</Types>').encode()
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            for name, data in [("[Content_Types].xml", types)] + self.parts:
                archive.writestr(zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0)), data, compress_type=zipfile.ZIP_DEFLATED)
        return buffer.getvalue()


LEVELS = "".join(
    f'<a:lvl{number}pPr marL="0" algn="l" defTabSz="914400" rtl="0"><a:defRPr sz="1800" kern="1200">'
    '<a:solidFill><a:schemeClr val="tx1"/></a:solidFill><a:latin typeface="+mn-lt"/><a:ea typeface="+mn-ea"/>'
    f'<a:cs typeface="+mn-cs"/></a:defRPr></a:lvl{number}pPr>' for number in range(1, 10))


def export_pptx(document: dict, media_bytes: Callable[[str], Optional[bytes]]) -> bytes:
    """Write a Slides document as a PowerPoint file (FORMAT.md §7).

    ``media_bytes(media_id)`` returns the stored bytes of an image or ``None``. Comments,
    notes and the discussion about the deck are left out by design. If an element or image
    cannot be written, the call raises ``ValueError`` and no file is produced.
    """
    if not callable(media_bytes):
        raise ValueError("media_bytes must be a function that returns the bytes of a media id")
    return Writer(document, media_bytes).build()
