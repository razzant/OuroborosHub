"""Reading a PowerPoint file into the Slides document model (FORMAT.md §7).

The reader works on a copy in memory and keeps to editable text, PNG and JPEG
pictures, the three simple shapes, solid fills and solid backgrounds. It reports
detected losses per slide, within the warning budget. A file without slides,
or one that breaks the package limits, is refused with ``ValueError``.
"""
from __future__ import annotations

import colorsys
import math
import posixpath
import re
from typing import Any, Dict, List, Optional, Tuple

from . import pptx_common as C
from .document import MAX_ELEMENTS, MAX_IMAGE_BYTES, MAX_MEDIA, MAX_RUNS, MAX_SLIDES, MAX_TEXT

A, P, R = C.NS_A, C.NS_P, C.NS_R

MAX_MEDIA_TOTAL_BYTES = 32 * 1024 * 1024
MAX_WARNINGS = 500
MAX_GROUP_DEPTH = 16
DEFAULT_SIZE = 32

PRESET_SHAPES = {"rect": "rect", "ellipse": "ellipse", "triangle": "triangle"}
PLACEHOLDER_STYLE = {"title": "title", "ctrTitle": "title", "body": "body", "obj": "body", "subTitle": "body"}
SCHEME_ALIAS = {"bg1": "lt1", "tx1": "dk1", "bg2": "lt2", "tx2": "dk2"}
HEX = re.compile(r"^[0-9A-Fa-f]{6}$")
PRESET_COLORS = {
    "black": "000000", "white": "FFFFFF", "red": "FF0000", "lime": "00FF00", "blue": "0000FF",
    "yellow": "FFFF00", "cyan": "00FFFF", "magenta": "FF00FF", "aqua": "00FFFF", "fuchsia": "FF00FF",
    "green": "008000", "gray": "808080", "grey": "808080", "maroon": "800000", "olive": "808000",
    "purple": "800080", "silver": "C0C0C0", "teal": "008080", "orange": "FFA500", "navy": "000080",
    "brown": "A52A2A", "darkblue": "00008B", "darkgreen": "006400", "darkred": "8B0000",
    "darkgray": "A9A9A9", "darkgrey": "A9A9A9", "lightgray": "D3D3D3", "lightgrey": "D3D3D3",
    "gold": "FFD700", "indigo": "4B0082", "ivory": "FFFFF0", "khaki": "F0E68C", "pink": "FFC0CB",
    "salmon": "FA8072", "tan": "D2B48C", "violet": "EE82EE",
}


def _int(value: str) -> int:
    return int(_num(value))


def _num(value: str) -> float:
    try:
        number = float(value)
    except ValueError:
        raise ValueError("a PowerPoint number is invalid") from None
    if not math.isfinite(number):
        raise ValueError("a PowerPoint number is not finite")
    return number


def _rotation(xfrm: Optional[C.Node]) -> float:
    """A shape's turn in degrees; PowerPoint counts clockwise in 60000ths of a degree, as CSS does."""
    return _num(xfrm.attrib.get("rot", "0")) / 60000 if xfrm is not None else 0.0


def _is_hidden(nonvisual: Optional[C.Node]) -> bool:
    prop = C.find(nonvisual, P, "cNvPr")
    return prop is not None and prop.attrib.get("hidden", "").strip() in ("1", "true")


def modulate(hex_color: str, mods: List[C.Node]) -> str:
    """Apply the shade, tint, luminance and saturation changes a theme colour carries."""
    r, g, b = (int(hex_color[i:i + 2], 16) / 255 for i in (1, 3, 5))
    for mod in mods:
        name = C.qname(mod)[1]
        value = _num(mod.attrib.get("val", "0")) / 100000
        if name == "shade":
            r, g, b = r * value, g * value, b * value
        elif name == "tint":
            # DrawingML tint is the fraction of the input colour, with white making up the rest.
            r, g, b = (1 - (1 - channel) * value for channel in (r, g, b))
        elif name in ("lumMod", "lumOff", "satMod"):
            hue, light, sat = colorsys.rgb_to_hls(r, g, b)
            light = light * value if name == "lumMod" else light + value if name == "lumOff" else light
            sat = sat * value if name == "satMod" else sat
            r, g, b = colorsys.hls_to_rgb(hue, max(0, min(1, light)), max(0, min(1, sat)))
    return "#%02X%02X%02X" % tuple(round(max(0.0, min(1.0, channel)) * 255) for channel in (r, g, b))


class Reader:
    """One import: the package, what was read from it and the warnings so far."""

    def __init__(self, data: bytes) -> None:
        self.pkg = C.Package(data)
        self._xml: Dict[str, C.Node] = {}
        self._rels: Dict[str, Dict[str, Tuple[str, str, str]]] = {}
        self._media: Dict[str, Optional[Tuple[bytes, str, int, int]]] = {}
        self._masters: Dict[str, Dict[str, Any]] = {}
        self._layouts: Dict[str, Dict[str, Any]] = {}
        self._hidden_slides: List[int] = []
        self._priority_notes: List[Tuple[int, str, str]] = []
        self._notes: List[Tuple[int, str, str]] = []
        self._counts: Dict[Tuple[int, str], int] = {}
        self._images: Dict[bytes, Tuple[bytes, str, int, int]] = {}
        self._media_errors: Dict[str, Tuple[str, str]] = {}
        self.media_bytes = 0
        self.default_text_style: Optional[C.Node] = None

    # -- warnings

    def warn(self, slide: int, code: str, message: str, *, priority: bool = False) -> None:
        key = (slide, code)
        if key in self._counts:
            self._counts[key] += 1
            return
        if not priority and len(self._notes) >= MAX_WARNINGS:
            limit = (0, "warning_limit_reached")
            if limit in self._counts:
                self._counts[limit] += 1
            else:
                self._notes.append((0, "warning_limit_reached",
                                    "Some detected import changes are not listed because the preview reached its warning limit."))
                self._counts[limit] = 1
            return
        (self._priority_notes if priority else self._notes).append((slide, code, message))
        self._counts[key] = 1

    def warnings(self) -> List[Dict[str, Any]]:
        # Put possible reveals first. Hidden slides and dropped picture effects
        # each use at most one notice per slide, outside ordinary formatting losses.
        hidden = [{"code": "hidden_slide_imported", "slide_index": index,
                   "message": "A slide hidden in the file is imported as a normal visible slide."}
                  for index in self._hidden_slides]
        return hidden + [{"code": code,
                          "message": message if self._counts[(slide, code)] == 1 else f"{message} ({self._counts[(slide, code)]} times)",
                          "slide_index": slide}
                         for slide, code, message in self._priority_notes + self._notes]

    # -- parts and relationships

    def xml(self, part: str) -> C.Node:
        if part not in self._xml:
            try:
                root = C.parse_xml(self.pkg.read(part))
            except ValueError as error:
                raise ValueError(f"{part}: {error}") from None
            if root is None:
                raise ValueError(f"the part {part} is empty")
            self._xml[part] = root
        return self._xml[part]

    def rels(self, part: str) -> Dict[str, Tuple[str, str, str]]:
        """Relationship id to (type, target part, target mode) of one part; ``part`` is ``""`` for the package."""
        if part not in self._rels:
            name = "_rels/.rels" if not part else posixpath.join(
                posixpath.dirname(part), "_rels", posixpath.basename(part) + ".rels")
            found: Dict[str, Tuple[str, str, str]] = {}
            if self.pkg.info(name) is not None:
                for rel in C.find_all(C.parse_xml(self.pkg.read(name)), C.NS_REL, "Relationship"):
                    rel_id, target = rel.attrib.get("Id"), rel.attrib.get("Target")
                    if not rel_id or not target or rel_id in found:
                        raise ValueError(f"{name} has a missing or duplicate relationship identifier, or an empty target")
                    mode = rel.attrib.get("TargetMode", "")
                    if mode != "External":
                        target = C.resolve_part(part, target)
                    found[rel_id] = (rel.attrib.get("Type", ""), target, mode)
            self._rels[part] = found
        return self._rels[part]

    def targets(self, part: str, kind: str) -> List[str]:
        return [target for typ, target, mode in self.rels(part).values() if typ == kind and mode != "External"]

    # -- theme, master and layout

    def theme(self, part: str) -> Optional[C.Node]:
        themes = self.targets(part, C.REL_THEME)
        return C.find(self.xml(themes[0]), A, "themeElements") if themes else None

    def theme_colors(self, theme: Optional[C.Node]) -> Dict[str, str]:
        colors: Dict[str, str] = {}
        scheme = C.find(theme, A, "clrScheme")
        for child in (scheme.children if scheme is not None else []):
            rgb = C.find(child, A, "srgbClr")
            system = C.find(child, A, "sysClr")
            value = rgb.attrib.get("val", "") if rgb is not None else system.attrib.get("lastClr", "") if system is not None else ""
            if HEX.fullmatch(value):
                colors[C.qname(child)[1]] = "#" + value.upper()
        return colors

    def theme_fonts(self, theme: Optional[C.Node]) -> Dict[str, str]:
        fonts = {"major": "Arial", "minor": "Arial"}
        scheme = C.find(theme, A, "fontScheme")
        for key in fonts:
            latin = C.find(C.local_find(scheme, key + "Font"), A, "latin")
            if latin is not None and latin.attrib.get("typeface"):
                fonts[key] = latin.attrib["typeface"]
        return fonts

    @staticmethod
    def _placeholders(csld: C.Node, attr: str, default: str) -> Dict[str, C.Node]:
        """Index layout shapes by placeholder index and master shapes by type."""
        found = {}
        for shape in C.find_all(C.find(csld, P, "spTree"), P, "sp"):
            ph = C.find(C.find(C.find(shape, P, "nvSpPr"), P, "nvPr"), P, "ph")
            if ph is not None:
                found.setdefault(ph.attrib.get(attr, default), shape)
        return found

    def bare(self) -> Dict[str, Any]:
        """The stand-in a slide uses when its chain names no master: Office defaults."""
        return {"colors": {}, "fonts": {"major": "Arial", "minor": "Arial"}, "styles": None,
                "csld": None, "format": None, "color_map": {}, "placeholders": {}}

    def master(self, part: str) -> Dict[str, Any]:
        if part not in self._masters:
            root = self.xml(part)
            csld = C.find(root, P, "cSld")
            if C.qname(root) != (P, "sldMaster") or csld is None:
                raise ValueError(f"{part} is not a slide master")
            theme = self.theme(part)
            clr_map = C.find(root, P, "clrMap")
            self._masters[part] = {
                "colors": self.theme_colors(theme), "fonts": self.theme_fonts(theme),
                "styles": C.find(root, P, "txStyles"), "format": C.find(theme, A, "fmtScheme"),
                "color_map": clr_map.attrib if clr_map is not None else {},
                "placeholders": self._placeholders(csld, "type", "obj"),
                "csld": csld}
        return self._masters[part]

    def layout(self, part: str) -> Dict[str, Any]:
        if part not in self._layouts:
            root = self.xml(part)
            csld = C.find(root, P, "cSld")
            masters = self.targets(part, C.REL_SLIDE_MASTER)
            if C.qname(root) != (P, "sldLayout") or csld is None:
                raise ValueError(f"{part} is not a slide layout")
            self._layouts[part] = {"placeholders": self._placeholders(csld, "idx", "0"),
                                   "csld": csld, "override": C.find(root, P, "clrMapOvr"),
                                   "master": self.master(masters[0]) if masters else self.bare()}
        return self._layouts[part]

    # -- colours, backgrounds and fills

    def color(self, holder: Optional[C.Node], slide: int, colors: Dict[str, str], placeholder: Optional[str] = None) -> Optional[str]:
        """The one colour inside a holder (a ``solidFill``, a line or a style reference)."""
        if holder is None or not holder.children:
            return None
        child = holder.children[0]
        name = C.qname(child)[1]
        if name in ("srgbClr", "sysClr"):
            value = child.attrib.get("val" if name == "srgbClr" else "lastClr", "")
            base = "#" + value.upper() if HEX.fullmatch(value) else None
        elif name == "schemeClr":
            key = child.attrib.get("val", "")
            base = placeholder if key == "phClr" else colors.get(key)
        else:
            base = "#" + PRESET_COLORS[child.attrib["val"].lower()] if name == "prstClr" and child.attrib.get("val", "").lower() in PRESET_COLORS else None
        if base is None:
            self.warn(slide, "color_unresolved", "A colour could not be read and shows as the default colour.")
        mods = child.children
        if any(C.qname(mod)[1] not in {"shade", "tint", "lumMod", "lumOff", "satMod"}
               and not (C.qname(mod)[1] == "alpha" and mod.attrib.get("val") == "100000") for mod in mods):
            self.warn(slide, "color_effects_dropped", "Some colour effects, such as transparency, are not imported.")
        return modulate(base, mods) if base and mods else base

    def background(self, bg: C.Node, master: dict, colors: Dict[str, str], slide: int) -> Optional[str]:
        bg_pr = C.find(bg, P, "bgPr")
        fill = None
        if bg_pr is not None:
            fill = self.color(C.find(bg_pr, A, "solidFill"), slide, colors)
        else:
            ref = C.find(bg, P, "bgRef")
            if ref is not None and (idx := _int(ref.attrib.get("idx", "0"))) not in (0, 1000):
                styles = C.find(master["format"], A, "bgFillStyleLst" if idx > 1000 else "fillStyleLst")
                offset = idx - (1001 if idx > 1000 else 1)
                if styles is not None and 0 <= offset < len(styles.children):
                    entry = styles.children[offset]
                    if C.is_tag(entry, A, "solidFill"):
                        ph = self.color(ref, slide, colors)
                        fill = self.color(entry, slide, colors, ph)
        if fill is None:
            self.warn(slide, "background_fill_dropped", "A background without a readable solid fill shows as white.")
        return fill

    def fill(self, sp_pr: Optional[C.Node], node: C.Node, slide: int, colors: Dict[str, str], what: str) -> Optional[str]:
        """A shape's fill: its own solid colour, else the flat colour of its theme style."""
        for child in (sp_pr.children if sp_pr is not None else []):
            if C.qname(child)[0] != A:
                continue
            name = C.qname(child)[1]
            if name == "noFill":
                return None
            if name == "solidFill":
                return self.color(child, slide, colors)
            if name == "gradFill":
                self.warn(slide, "gradient_fill_dropped", f"A gradient fill shows with no fill ({what}).")
                return None
            if name == "blipFill":
                self.warn(slide, "picture_fill_dropped", f"A picture fill shows with no fill ({what}).")
                return None
            if name in ("pattFill", "grpFill"):
                self.warn(slide, "pattern_fill_dropped", f"A pattern or group fill shows with no fill ({what}).")
                return None
        style = C.find(node, P, "style")
        ref = C.find(style, A, "fillRef")
        if ref is not None and _int(ref.attrib.get("idx", "0")) >= 1:
            self.warn(slide, "theme_style_flat", "A shape styled by the theme shows the plain theme colour of that style.")
            return self.color(ref, slide, colors)
        return None

    def line(self, sp_pr: Optional[C.Node], node: C.Node, slide: int, colors: Dict[str, str]) -> Tuple[Optional[str], float]:
        """``(stroke colour, stroke width in px)`` of a shape."""
        ln = C.find(sp_pr, A, "ln")
        if ln is not None:
            if C.find(ln, A, "noFill") is not None:
                return None, 0.0
            width = _num(ln.attrib.get("w", "12700")) / C.EMU_PER_PX
            solid = C.find(ln, A, "solidFill")
            dash = C.find(ln, A, "prstDash")
            if (dash is not None and dash.attrib.get("val") != "solid") or any(
                C.find(ln, A, name) is not None for name in ("custDash", "gradFill", "pattFill", "headEnd", "tailEnd")
            ) or not 0 <= width <= 100:
                self.warn(slide, "stroke_simplified", "Some outline styles cannot be imported as a plain solid outline.")
            if solid is not None:
                return self.color(solid, slide, colors), max(0, min(width, 100))
        style = C.find(node, P, "style")
        ref = C.find(style, A, "lnRef")
        if ref is not None and _int(ref.attrib.get("idx", "0")) >= 1:
            self.warn(slide, "theme_style_flat", "A shape styled by the theme shows the plain theme colour of that style.")
            return self.color(ref, slide, colors), 1.0
        return None, 0.0

    def inherited_box(self, ph: Optional[C.Node], layout: Dict[str, Any]) -> Optional[Tuple[int, int, int, int]]:
        """Where a placeholder without a box of its own sits, from its layout or master."""
        shape, master, _ = self._placeholder_sources(ph, layout)
        # If the layout has no match, a type stated directly on the slide is
        # still usable. Do not guess a type from a coincident master index.
        if ph is None or (shape is None and not ph.attrib.get("type")):
            return None
        for item in (shape, master):
            xfrm = C.find(C.find(item, P, "spPr"), A, "xfrm")
            off, ext = C.find(xfrm, A, "off"), C.find(xfrm, A, "ext")
            if off is not None and ext is not None:
                return (_int(off.attrib.get("x", "0")), _int(off.attrib.get("y", "0")),
                        _int(ext.attrib.get("cx", "0")), _int(ext.attrib.get("cy", "0")))
        return None

    # -- pictures

    def media(self, part: str, slide: int) -> Optional[Tuple[bytes, str, int, int]]:
        """The bytes and size of a picture part; ``None`` when it cannot be used, with a warning."""
        if part not in self._media:
            info = None
            error = None
            try:
                data = self.pkg.read(part)
                if data in self._images:
                    info = self._images[data]
                elif len(data) > MAX_IMAGE_BYTES:
                    error = ("image_skipped_limit", "A picture larger than 8 MiB was not imported.")
                elif len(self._images) >= MAX_MEDIA or self.media_bytes + len(data) > MAX_MEDIA_TOTAL_BYTES:
                    error = ("image_skipped_limit", "A picture was not imported: the deck's limit of 32 MiB in 200 pictures is reached.")
                else:
                    info = C.read_picture(data)
                    if info is None:
                        error = ("image_unsupported_format", "A picture that is not a readable PNG or JPEG was not imported.")
                    else:
                        self.media_bytes += len(data)
                        self._images[data] = info
            except ValueError as exc:
                error = ("image_unreadable", f"A picture could not be read from the file ({exc}).")
            self._media[part] = info
            if error is not None:
                self._media_errors[part] = error
        if part in self._media_errors:
            self.warn(slide, *self._media_errors[part])
        return self._media[part]

    def picture(self, node: C.Node, slide: int, slide_part: str, x: float, y: float, w: float, h: float,
                rotation: float, out: List[Dict[str, Any]]) -> None:
        blip_fill = C.find(node, P, "blipFill")
        blip = C.find(blip_fill, A, "blip")
        rel_id = blip.attrib.get(R + "|embed") if blip is not None else None
        if rel_id is None:
            code = "linked_image_skipped" if blip is not None and blip.attrib.get(R + "|link") else "image_without_data_skipped"
            self.warn(slide, code, "A linked picture, or one without image data in the file, was not imported.")
            return
        rel = self.rels(slide_part).get(rel_id)
        if rel is None or rel[0] != C.REL_IMAGE or rel[2] == "External":
            self.warn(slide, "image_without_data_skipped", "A picture without an embedded image part was not imported.")
            return
        media = self.media(rel[1], slide)
        if media is None:
            return
        # DrawingML blip children are image effects, apart from the extension
        # list (which commonly records image metadata, such as local DPI).
        if blip is not None and any(not C.is_tag(child, A, "extLst") for child in blip.children):
            self.warn(slide, "picture_effects_dropped",
                      "Picture effects such as transparency are not imported. Previously transparent areas may become visible.",
                      priority=True)
        sp_pr = C.find(node, P, "spPr")
        geometry = C.find(sp_pr, A, "prstGeom")
        if C.find(sp_pr, A, "custGeom") is not None or (geometry is not None and geometry.attrib.get("prst", "rect") != "rect"):
            self.warn(slide, "picture_mask_dropped",
                      "A picture clipped to a shape is imported in a rectangular frame. Parts outside the original shape may become visible.")
        if C.find(blip_fill, A, "tile") is not None:
            self.warn(slide, "tiled_picture_stretched", "A picture repeated as tiles is imported stretched once.")
        crop = C.find(blip_fill, A, "srcRect")
        sides = [_num(crop.attrib.get(side, "0")) / 100000 for side in ("l", "t", "r", "b")] if crop is not None else [0.0] * 4
        ratio = media[2] / media[3]
        box_ratio = w / h
        cut = ((1 - box_ratio / ratio) / 2, 0) if ratio > box_ratio else (0, (1 - ratio / box_ratio) / 2)
        cropped = any(sides)
        if cropped and any(abs(actual - expected) > 0.00002 for actual, expected in zip(sides, cut * 2)):
            self.warn(slide, "image_crop_approximated",
                      "A cropped picture keeps its frame and shows its centre, not the exact crop, of the picture.")
        stretch_rect = C.find(C.find(blip_fill, A, "stretch"), A, "fillRect")
        if stretch_rect is not None and any(_num(value) for value in stretch_rect.attrib.values()):
            self.warn(slide, "picture_inset_dropped", "A picture with inset edges is imported to its full box.")
        out.append({"type": "image", "x": x, "y": y, "w": w, "h": h,
                    "rotation": rotation, "media": media[0], "mime": media[1],
                    "fit": "cover" if cropped else "fill"})

    # -- text

    @staticmethod
    def _placeholder_sources(ph: Optional[C.Node], layout: dict) -> Tuple[Optional[C.Node], Optional[C.Node], str]:
        """Resolve a slide placeholder by layout index, then by master type (never master index)."""
        if ph is None:
            return None, None, "other"
        shape = layout["placeholders"].get(ph.attrib.get("idx", "0"))
        layout_ph = C.find(C.find(C.find(shape, P, "nvSpPr"), P, "nvPr"), P, "ph")
        kind = layout_ph.attrib.get("type", "obj") if layout_ph is not None else ph.attrib.get("type", "obj")
        master_kind = PLACEHOLDER_STYLE.get(kind, kind)
        master_shape = layout["master"]["placeholders"].get(master_kind)
        return shape, master_shape, PLACEHOLDER_STYLE.get(kind, "other")

    def run_style(self, holders: list, slide: int, layout: dict, kind: str) -> dict:
        """Resolve property-by-property; an explicit false beats any inherited true."""
        fonts = layout["master"]["fonts"]
        style: Dict[str, Any] = {"bold": False, "italic": False, "underline": False, "size": DEFAULT_SIZE,
                                 "color": "#111111", "font": fonts["major" if kind == "title" else "minor"]}
        for holder in reversed(holders):
            if holder is None:
                continue
            self.run_flags(holder, slide)
            attrs = holder.attrib
            for key, attr in (("bold", "b"), ("italic", "i"), ("underline", "u")):
                if attr in attrs:
                    style[key] = attrs[attr] != "none" if attr == "u" else attrs[attr] in ("1", "true")
            if "sz" in attrs:
                size = _num(attrs["sz"]) / 50
                if not 4 <= size <= 400:
                    self.warn(slide, "font_size_limited", "A font size beyond the editor's range is limited to 4–400 px.")
                style["size"] = min(400, max(4, size))
            fill = C.find(holder, A, "solidFill")
            if fill is not None:
                style["color"] = self.color(fill, slide, layout["colors"]) or "#111111"
            if C.find(holder, A, "noFill") is not None:
                style["color"] = None
            elif any(C.find(holder, A, name) is not None for name in ("gradFill", "blipFill", "pattFill", "grpFill")):
                self.warn(slide, "text_fill_dropped", "Only solid text fills are imported.")
            latin = C.find(holder, A, "latin")
            name = latin.attrib.get("typeface", "") if latin is not None else ""
            if name:
                if name.startswith(("+mj-", "+mn-")):
                    name = fonts["major" if name.startswith("+mj-") else "minor"]
                if len(name) > 120:
                    self.warn(slide, "unsupported_font", "A font name longer than 120 characters is replaced by Arial.")
                    name = "Arial"
                style["font"] = name
        return style

    def text(self, tx_body: C.Node, x: float, y: float, w: float, h: float, rotation: float, ph: Optional[C.Node],
             slide: int, layout: Dict[str, Any], out: List[Dict[str, Any]]) -> None:
        master = layout["master"]
        kind = PLACEHOLDER_STYLE.get(ph.attrib.get("type", ""), "other") if ph is not None else "other"
        master_style = C.find(master["styles"], P, kind + "Style")
        body_pr = C.find(tx_body, A, "bodyPr")
        layout_shape, master_shape, inherited_kind = self._placeholder_sources(ph, layout)
        layout_tx, master_tx = C.find(layout_shape, P, "txBody"), C.find(master_shape, P, "txBody")
        inherited_lists = [C.find(body, A, "lstStyle") for body in (layout_tx, master_tx)]
        inherited_master_style = C.find(master["styles"], P, inherited_kind + "Style")
        anchor = next((pr.attrib["anchor"] for part in (tx_body, layout_tx, master_tx)
                       if (pr := C.find(part, A, "bodyPr")) is not None and "anchor" in pr.attrib), None)
        if (body_pr is None or "anchor" not in body_pr.attrib) and anchor in ("ctr", "b", "just", "dist"):
            self.warn(slide, "placeholder_vertical_alignment_dropped",
                      "A text placeholder uses top alignment instead of the vertical alignment from its layout or master.")
        if body_pr is not None and body_pr.attrib.get("vert", "horz") != "horz":
            self.warn(slide, "vertical_text_ignored", "Vertical text is imported as horizontal text.")
        valign = {"ctr": "middle", "b": "bottom"}.get(body_pr.attrib.get("anchor", "") if body_pr is not None else "", "top")
        if C.find(body_pr, A, "normAutofit") is not None or C.find(body_pr, A, "spAutoFit") is not None:
            self.warn(slide, "autofit_ignored", "Automatic resizing is not kept; the written text sizes and box are used.")
        if body_pr is not None and any(_num(body_pr.attrib.get(key, "0")) for key in ("lIns", "tIns", "rIns", "bIns")):
            self.warn(slide, "text_insets_dropped", "Explicit text margins inside a box are not imported.")
        lst = C.find(tx_body, A, "lstStyle")
        segments: List[Tuple[str, Dict[str, Any]]] = []
        aligns: List[str] = []
        first_default = None
        placeholder_formatting_dropped = False
        align_values = {"l": "left", "ctr": "center", "r": "right"}
        for index, paragraph in enumerate(C.find_all(tx_body, A, "p")):
            p_pr = C.find(paragraph, A, "pPr")
            level = _int(p_pr.attrib.get("lvl", "0")) if p_pr is not None else 0
            level_tag = f"lvl{level + 1}pPr"
            levels = [p_pr, C.find(lst, A, level_tag), C.find(lst, A, "defPPr"),
                      C.find(master_style, A, level_tag), C.find(master_style, A, "defPPr"),
                      C.find(self.default_text_style, A, level_tag), C.find(self.default_text_style, A, "defPPr")]
            holders = [C.find(level_pr, A, "defRPr") for level_pr in levels]
            if index:
                segments.append(("\n", {}))
            if index == 0 and holders[0] is not None:
                first_default = self.run_style(holders, slide, layout, kind)
            inherited_levels = [C.find(source, A, name) for source in inherited_lists for name in (level_tag, "defPPr")]
            master_levels = [C.find(inherited_master_style, A, name) for name in (level_tag, "defPPr")]
            # Check the applicable paragraph settings without using the extra
            # inheritance to change the converter's output.
            self.paragraph_flags([*levels[:3], *inherited_levels, *master_levels, *levels[5:]], slide)
            ignored_levels = inherited_levels + (master_levels if inherited_master_style is not master_style else [])
            placeholder_formatting_dropped |= any(level is not None and (
                "algn" in level.attrib or ((default := C.find(level, A, "defRPr")) is not None and (default.attrib or default.children))
            ) for level in ignored_levels)
            value = next((item.attrib["algn"] for item in levels if item is not None and "algn" in item.attrib), None)
            if value is not None and value not in align_values:
                self.warn(slide, "justified_text_as_left", "Justified or distributed text is imported left-aligned.")
            aligns.append(align_values.get(value, "left"))
            for child in paragraph.children:
                r_pr = C.find(child, A, "rPr")
                name = C.qname(child)[1]
                if name == "br":
                    style = self.run_style([r_pr, *holders], slide, layout, kind) if r_pr is not None else {}
                    segments.append(("\n", style))
                    continue
                if name not in ("r", "fld"):
                    continue
                if name == "fld":
                    self.warn(slide, "field_as_text", "A slide number, date or other field is imported as fixed text.")
                style = self.run_style([r_pr, *holders], slide, layout, kind)
                text = "".join(node.text or "" for node in C.find_all(child, A, "t"))
                segments.append((text, style))
        if not segments:
            return
        if placeholder_formatting_dropped:
            self.warn(slide, "placeholder_formatting_dropped",
                      "Text style or alignment may differ: some text settings from the layout or master placeholder are not carried over.")
        if len(set(aligns)) > 1:
            self.warn(slide, "mixed_alignment_flattened", "Paragraphs with different alignments use the first paragraph's alignment.")
        first = first_default or next((fmt for _, fmt in segments if fmt), None) or self.run_style([], slide, layout, kind)
        # An unformatted paragraph or soft break uses the formatting of the text that follows it.
        following = next((fmt for _, fmt in reversed(segments) if fmt), first)
        for index in range(len(segments) - 1, -1, -1):
            text, fmt = segments[index]
            following = fmt or following
            segments[index] = text, following
        if sum(len(text) for text, _ in segments) > MAX_TEXT:
            raise ValueError(f"slide {slide + 1} has a text box longer than {MAX_TEXT} characters")
        runs = self.runs(segments, first)
        if len(runs) > MAX_RUNS:
            raise ValueError(f"slide {slide + 1} has a text box with more than {MAX_RUNS} styled runs")
        out.append({"type": "text", "x": x, "y": y, "w": w, "h": h, "rotation": rotation,
                    "style": {**first, "align": aligns[0], "valign": valign}, "runs": runs})

    @staticmethod
    def runs(chunk: List[Tuple[str, Dict[str, Any]]], style: Dict[str, Any]) -> List[Dict[str, Any]]:
        runs: List[Dict[str, Any]] = []
        previous: Optional[Dict[str, Any]] = None
        for text, fmt in chunk:
            if fmt and runs and fmt == previous:
                runs[-1]["text"] += text
                continue
            previous = fmt or None
            run: Dict[str, Any] = {"text": text}
            if fmt:
                for key in ("bold", "italic", "underline"):
                    if fmt[key] != style[key]:
                        run[key] = fmt[key]
                for key in ("color", "size", "font"):
                    if fmt[key] != style[key]:
                        run[key] = fmt[key]
            runs.append(run)
        return runs

    def paragraph_flags(self, levels: List[Optional[C.Node]], slide: int) -> None:
        present = [level for level in levels if level is not None]
        bullet = next((C.qname(child)[1] for level in present for child in level.children
                       if C.qname(child)[0] == A and C.qname(child)[1] in {"buChar", "buAutoNum", "buBlip", "buNone"}), None)
        if bullet not in (None, "buNone"):
            self.warn(slide, "bullets_dropped", "Bullets and numbering are not kept; the text is imported as it reads.")
        indents = [next((level.attrib[attr] for level in present if attr in level.attrib), "0")
                   for attr in ("marL", "marR", "indent")]
        spacing = (next((node for level in present if (node := C.find(level, A, name)) is not None), None)
                   for name in ("spcBef", "spcAft", "lnSpc", "tabLst"))
        if any(value not in ("", "0", "0.0") for value in indents) or any(
            node is not None and any(child.attrib.get("val") not in ("0", "0.0") for child in node.children)
            for node in spacing
        ):
            self.warn(slide, "paragraph_spacing_dropped", "Paragraph indents, spacing and tab stops are not kept.")

    def run_flags(self, r_pr: Optional[C.Node], slide: int) -> None:
        if r_pr is None:
            return
        names = {C.qname(child)[1] for child in r_pr.children}
        if names & {"highlight", "uFillTx", "ln", "outerShdw", "glow", "reflection", "softEdge", "hlinkClick"}:
            code = "hyperlink_dropped" if "hlinkClick" in names else "text_effects_dropped"
            message = "A hyperlink is imported as plain text." if code == "hyperlink_dropped" else "Highlights, outlines and shadows on text are not kept."
            self.warn(slide, code, message)
        if r_pr.attrib.get("baseline", "0") not in (None, "", "0", "0.0"):
            self.warn(slide, "baseline_ignored", "Superscript and subscript text is imported on the normal line.")

    # -- slides and their objects

    def slide(self, index: int, part: str) -> Tuple[Optional[str], List[Dict[str, Any]]]:
        """``(effective background or None, elements)`` of one slide part."""
        root = self.xml(part)
        if C.qname(root) != (P, "sld"):
            raise ValueError(f"slide {index + 1} is not a slide part")
        if root.attrib.get("show") in ("0", "false"):
            self._hidden_slides.append(index)
        if C.find(root, P, "timing") is not None or C.find(root, P, "transition") is not None:
            self.warn(index, "timing_dropped", "Slide transitions, playback and animations are not imported.")
        rels = self.rels(part)
        if any("notesSlide" in typ for typ, _, _ in rels.values()):
            self.warn(index, "notes_dropped", "Speaker notes are not imported.")
        if any(typ.rsplit("/", 1)[-1].lower().endswith("comment") or typ.lower().endswith("/comments")
               for typ, _, _ in rels.values()):
            self.warn(index, "comments_dropped", "Comments made in PowerPoint are not imported.")
        csld = C.find(root, P, "cSld")
        tree = C.find(csld, P, "spTree")
        if tree is None:
            raise ValueError(f"slide {index + 1} has no shape tree ({part})")
        layouts = self.targets(part, C.REL_SLIDE_LAYOUT)
        layout = dict(self.layout(layouts[0])) if layouts else {
            "csld": None, "master": self.bare(), "placeholders": {}}
        master = layout["master"]
        theme_colors = master["colors"]
        mapping = {**SCHEME_ALIAS, **master["color_map"]}
        override = C.find(root, P, "clrMapOvr") or layout.get("override")
        override_map = C.find(override, A, "overrideClrMapping")
        if override_map is not None:
            mapping.update(override_map.attrib)
        layout["colors"] = {**theme_colors, **{key: theme_colors[value] for key, value in mapping.items() if value in theme_colors}}
        bg = next((bg for layer in (csld, layout["csld"], master["csld"]) if (bg := C.find(layer, P, "bg")) is not None), None)
        background = self.background(bg, master, layout["colors"], index) if bg is not None else layout["colors"].get("bg1")
        for layer in (layout["csld"], master["csld"]):
            inherited = C.find(layer, P, "spTree")
            if root.attrib.get("showMasterSp") not in ("0", "false") and inherited is not None and any(
                C.qname(node)[1] not in {"nvGrpSpPr", "grpSpPr", "extLst"} and C.find_deep(node, P, "ph") is None
                for node in inherited.children
            ):
                self.warn(index, "master_objects_skipped", "Objects inherited from the layout or master are not imported.")
                break
        elements: List[Dict[str, Any]] = []
        for node in tree.children:
            self.walk(node, 1.0, 1.0, 0.0, 0.0, index, part, layout, elements, 0)
        if len(elements) > MAX_ELEMENTS:
            self.warn(index, "element_limit_skipped", f"{len(elements) - MAX_ELEMENTS} objects beyond the {MAX_ELEMENTS} a slide may hold were not imported.")
            elements = elements[:MAX_ELEMENTS]
        return (None if background == "#FFFFFF" else background), elements

    def walk(self, node: C.Node, sx: float, sy: float, ox: float, oy: float, slide: int, slide_part: str,
             layout: Dict[str, Any], out: List[Dict[str, Any]], depth: int) -> None:
        uri, name = C.qname(node)
        if uri != P:
            self.warn(slide, "unsupported_object_skipped", "An object the deck cannot hold was not imported.")
            return
        if name == "sp":
            self.shape(node, False, sx, sy, ox, oy, slide, slide_part, layout, out)
        elif name == "pic":
            self.shape(node, True, sx, sy, ox, oy, slide, slide_part, layout, out)
        elif name == "grpSp":
            self.group(node, sx, sy, ox, oy, slide, slide_part, layout, out, depth)
        elif name == "cxnSp":
            self.warn(slide, "connector_skipped", "A line or connector was not imported.")
        elif name == "graphicFrame":
            graphic_data = C.find(C.find(node, A, "graphic"), A, "graphicData")
            if C.find(graphic_data, A, "tbl") is not None:
                self.warn(slide, "table_skipped", "A table was not imported: the deck has no tables.")
            elif graphic_data is not None and (
                C.local_find(graphic_data, "chart") is not None or graphic_data.attrib.get("uri", "").endswith("/chartEx")
            ):
                self.warn(slide, "chart_skipped", "A chart was not imported: the deck has no charts.")
            else:
                self.warn(slide, "smartart_or_embedded_skipped", "A diagram, SmartArt or embedded object was not imported.")
        elif name in ("nvGrpSpPr", "grpSpPr", "extLst"):
            return
        else:
            self.warn(slide, "unsupported_object_skipped", "An object the deck cannot hold was not imported.")

    def group(self, node: C.Node, sx: float, sy: float, ox: float, oy: float, slide: int, slide_part: str,
              layout: Dict[str, Any], out: List[Dict[str, Any]], depth: int) -> None:
        if _is_hidden(C.find(node, P, "nvGrpSpPr")):
            self.warn(slide, "hidden_group_skipped", "A group hidden in the file and all its contents were not imported.")
            return
        xfrm = C.find(C.find(node, P, "grpSpPr"), A, "xfrm")
        off, ext = C.find(xfrm, A, "off"), C.find(xfrm, A, "ext")
        ch_off, ch_ext = C.find(xfrm, A, "chOff"), C.find(xfrm, A, "chExt")
        if None in (off, ext, ch_off, ch_ext) or not _int(ch_ext.attrib.get("cx", "0")) or not _int(ch_ext.attrib.get("cy", "0")):
            self.warn(slide, "group_skipped", "A group without a usable position or size was not imported.")
            return
        if depth >= MAX_GROUP_DEPTH:
            self.warn(slide, "group_depth_skipped", "A group nested deeper than 16 groups was not imported.")
            return
        self.warn(slide, "group_flattened", "Objects of a group are imported as separate objects; the group itself is not kept.")
        if _num(xfrm.attrib.get("rot", "0")):
            self.warn(slide, "group_rotation_dropped", "A rotated group is imported without the rotation.")
        nsx, nsy = sx * _int(ext.attrib["cx"]) / _int(ch_ext.attrib["cx"]), sy * _int(ext.attrib["cy"]) / _int(ch_ext.attrib["cy"])
        nox = ox + (_int(off.attrib["x"]) * sx - _int(ch_off.attrib["x"]) * nsx) / C.EMU_PER_PX
        noy = oy + (_int(off.attrib["y"]) * sy - _int(ch_off.attrib["y"]) * nsy) / C.EMU_PER_PX
        for child in node.children:
            self.walk(child, nsx, nsy, nox, noy, slide, slide_part, layout, out, depth + 1)

    def shape(self, node: C.Node, picture: bool, sx: float, sy: float, ox: float, oy: float, slide: int, slide_part: str,
              layout: Dict[str, Any], out: List[Dict[str, Any]]) -> None:
        nv = C.find(node, P, "nvPicPr" if picture else "nvSpPr")
        if _is_hidden(nv):
            self.warn(slide, "hidden_element_skipped", "An object hidden in the file was not imported.")
            return
        sp_pr = C.find(node, P, "spPr")
        xfrm = C.find(sp_pr, A, "xfrm")
        off, ext = C.find(xfrm, A, "off"), C.find(xfrm, A, "ext")
        inherited = None
        if off is None and ext is None:
            box = self.inherited_box(C.find(C.find(nv, P, "nvPr"), P, "ph"), layout)
            if box is None:
                self.warn(slide, "positionless_element_skipped", "An object without a position in the file, its layout or its master was not imported.")
                return
            origin, inherited = (box[0], box[1]), (box[2], box[3])
        else:
            if off is None or ext is None:
                self.warn(slide, "positionless_element_skipped", "An object without a position in the file was not imported.")
                return
            origin = (_int(off.attrib.get("x", "0")), _int(off.attrib.get("y", "0")))
        size = (inherited[0] / C.EMU_PER_PX * sx, inherited[1] / C.EMU_PER_PX * sy) if inherited else (
            _int(ext.attrib.get("cx", "0")) / C.EMU_PER_PX * sx, _int(ext.attrib.get("cy", "0")) / C.EMU_PER_PX * sy)
        if min(size) < 1:
            self.warn(slide, "tiny_element_skipped", "An object thinner than one pixel was not imported.")
            return
        x, y = ox + origin[0] / C.EMU_PER_PX * sx, oy + origin[1] / C.EMU_PER_PX * sy
        rotation = _rotation(xfrm)
        if not (abs(x) <= 100000 and abs(y) <= 100000 and max(size) <= 20000 and abs(rotation) <= 3600):
            raise ValueError(f"slide {slide + 1} has an object beyond the editor's position, size or rotation limits")
        if xfrm is not None and any(xfrm.attrib.get(key) in ("1", "true") for key in ("flipH", "flipV")):
            self.warn(slide, "flip_ignored", "A flipped object is imported unflipped.")
        if picture:
            nv_pr = C.find(nv, P, "nvPr")
            if any(C.find(nv_pr, A, name) is not None for name in ("audioFile", "videoFile", "quickTimeFile")):
                self.warn(slide, "media_as_still", "Audio and video are not imported; only the preview image may be kept.")
            self.picture(node, slide, slide_part, x, y, size[0], size[1], rotation, out)
            return
        geometry = C.find(sp_pr, A, "prstGeom")
        preset = geometry.attrib.get("prst", "rect") if geometry is not None else "rect"
        if C.find(sp_pr, A, "custGeom") is not None:
            preset, shape = "rect", "rect"
            self.warn(slide, "custom_geometry_as_rect", "A freeform shape is imported as a rectangle.")
        else:
            shape = PRESET_SHAPES.get(preset)
            if shape is None:
                shape = "rect"
                if preset in ("line", "straightConnector1"):
                    self.warn(slide, "connector_skipped", "A line shape was not imported.")
                    return
                self.warn(slide, "shape_geometry_simplified", "A rounded, star, arrow or other special shape is imported as a rectangle.")
        colors = layout["colors"]
        if C.find(sp_pr, A, "effectLst") is not None and C.find(sp_pr, A, "effectLst").children:
            self.warn(slide, "shape_effects_dropped", "Shadows, glows and 3D effects on a shape are not kept.")
        fill = self.fill(sp_pr, node, slide, colors, "the shape")
        stroke, width = self.line(sp_pr, node, slide, colors)
        box_props = C.find(nv, P, "cNvSpPr")
        text_box = (box_props is not None and box_props.attrib.get("txBox") == "1") or C.find(C.find(nv, P, "nvPr"), P, "ph") is not None
        if not (text_box and preset == "rect" and fill is None and stroke is None):
            out.append({"type": "shape", "x": x, "y": y, "w": size[0], "h": size[1],
                    "rotation": rotation, "shape": shape, "fill": fill,
                    "stroke": stroke, "stroke_width": width})
        if C.find(node, P, "txBody") is not None:
            self.text(C.find(node, P, "txBody"), x, y, size[0], size[1], rotation, C.find(C.find(nv, P, "nvPr"), P, "ph"), slide, layout, out)


def import_pptx(data: bytes) -> dict:
    """Read a PowerPoint file into slides (FORMAT.md §7), always as a new copy.

    Raises ``ValueError`` when the file is not a readable PowerPoint presentation, holds
    no slide, holds more than 200 slides, or breaks a limit of the package reader.
    """
    reader = Reader(data)
    presentation = next(iter(reader.targets("", C.REL_OFFICE_DOCUMENT)), "ppt/presentation.xml")
    root = reader.xml(presentation)
    if C.qname(root) != (P, "presentation"):
        raise ValueError("the file is not a PowerPoint presentation")
    reader.default_text_style = C.find(root, P, "defaultTextStyle")
    slide_size = C.find(root, P, "sldSz")
    if slide_size is None or not all(slide_size.attrib.get(axis) for axis in ("cx", "cy")):
        raise ValueError("the presentation names no slide size")
    size = {"w": int(round(_num(slide_size.attrib["cx"]) / C.EMU_PER_PX)),
            "h": int(round(_num(slide_size.attrib["cy"]) / C.EMU_PER_PX))}
    if not all(320 <= side <= 7680 for side in size.values()):
        raise ValueError(f"the slide size {size['w']} x {size['h']} px is outside the 320 to 7680 the deck allows")
    ids = C.find_all(C.find(root, P, "sldIdLst"), P, "sldId")
    if not ids:
        raise ValueError("the presentation has no slides")
    if len(ids) > MAX_SLIDES:
        raise ValueError(f"the presentation has {len(ids)} slides; a deck holds at most {MAX_SLIDES}")
    pres_rels = reader.rels(presentation)
    parts = []
    for index, slide_id in enumerate(ids, 1):
        rel = pres_rels.get(slide_id.attrib.get(R + "|id", ""))
        if rel is None or rel[0] != C.REL_SLIDE or rel[2] == "External":
            raise ValueError(f"slide {index} has no valid internal slide relationship")
        if reader.pkg.info(rel[1]) is None:
            raise ValueError(f"slide {index} refers to a missing part ({rel[1]})")
        parts.append(rel[1])
    read = [reader.slide(index, part) for index, part in enumerate(parts)]
    return {"size": size,
            "slides": [{"background": background, "elements": elements}
                       for background, elements in read],
            "warnings": reader.warnings()}
