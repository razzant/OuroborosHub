"""The Slides PPTX converter (skills/slides/pptx_io.py): export, import and their refusals.

Every file here is built in the test: no real presentation, no office program. The
checks read the bytes the converter wrote and read back what it imported.
"""
from __future__ import annotations

import base64
import importlib
import io
import posixpath
import random
import re
import struct
import sys
import types
import zipfile
import zlib
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest

SKILL = Path(__file__).resolve().parents[2] / "skills" / "slides"


PACKAGE = "slides_pptx_under_test"  # a package alias so the modules import each other the way the host loads them
sys.modules[PACKAGE] = types.ModuleType(PACKAGE)
sys.modules[PACKAGE].__path__ = [str(SKILL)]
pptx = importlib.import_module(PACKAGE + ".pptx_io")


def png(width: int = 8, height: int = 4) -> bytes:
    raw = b"".join(b"\x00" + b"\xff\x00\x00" * width for _ in range(height))

    def chunk(kind: bytes, body: bytes) -> bytes:
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body) & 0xFFFFFFFF)

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


JPEG = base64.b64decode(  # 16×8 solid blue JPEG
    "/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAAgGBgcGBQgHBwcJCQgKDBQNDAsLDBkSEw8UHRofHh0aHBwgJC4nICIsIxwc"
    "KDcpLDAxNDQ0Hyc5PTgyPC4zNDL/2wBDAQkJCQwLDBgNDRgyIRwhMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIy"
    "MjIyMjIyMjIyMjIyMjIyMjIyMjIyMjL/wAARCAAIABADASIAAhEBAxEB/8QAFQABAQAAAAAAAAAAAAAAAAAAAAX/"
    "xAAUEAEAAAAAAAAAAAAAAAAAAAAA/8QAFAEBAAAAAAAAAAAAAAAAAAAABv/EABQRAQAAAAAAAAAAAAAAAAAAAAD/"
    "2gAMAwEAAhEDEQA/AIABYJP/2Q==")
R_SLIDE = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide"
NS = {"a": "http://schemas.openxmlformats.org/drawingml/2006/main",
      "p": "http://schemas.openxmlformats.org/presentationml/2006/main",
      "r": R_SLIDE.rsplit("/", 1)[0]}
TIFF_LITTLE = b"II*\x00\x08\x00\x00\x00" + b"\x00" * 40


def pack(parts: dict, order: list = None) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name in (order or list(parts)):
            archive.writestr(name, parts[name])
    return buffer.getvalue()


def unpack(data: bytes) -> dict:
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        return {name: archive.read(name) for name in archive.namelist()}


def text_run(text: str, **style) -> dict:
    return {"text": text, **style}


TEXT_STYLE = {"font": "Arial", "size": 32, "color": "#111111", "bold": False, "italic": False,
              "underline": False, "align": "left", "valign": "top"}


def element(kind: str, **fields) -> dict:
    return {"id": "e_000000000001", "type": kind, "x": 10.0, "y": 20.0, "w": 300.0, "h": 120.0, "rotation": 0,
            "guard": [], **fields}


def lookup(media_id: str):
    return media().get(media_id)


def deck(slides: list = None, **fields) -> dict:
    return {"id": "d_0f3a6c9d2b51", "title": "Обзор & <итог>", "revision": 3, "size": {"w": 1920, "h": 1080},
            "background": "#FAFAFA", "guard": [], "comments": [], "slides": slides or [], **fields}


def media(*values: bytes) -> dict:
    return {f"m_{index:012d}": value for index, value in enumerate(values, 1)}


def one(parts: dict, prefix: str) -> str:
    return next(value for name, value in parts.items() if name.startswith(prefix))


# ------------------------------------------------------------------ export


def test_export_writes_a_standard_package_with_real_runs():
    slide = {"id": "s_1", "background": "#102030", "guard": [], "elements": [
        element("text", style={**TEXT_STYLE, "font": "Inter, sans-serif", "size": 44, "align": "center", "valign": "middle"},
                runs=[text_run("Привет "), text_run("мир", bold=True, color="#FF0000", size=60, italic=True),
                      text_run(" line two\nthird"), text_run("utf: ая", underline=True, font="Georgia")])]}
    parts = unpack(pptx.export_pptx(deck([slide]), lookup))
    assert parts["[Content_Types].xml"].count(b"presentationml.slide+xml") == 1
    presentation = parts["ppt/presentation.xml"].decode()
    assert '<p:sldSz cx="12192000" cy="6858000"/>' in presentation
    slide_xml = parts["ppt/slides/slide1.xml"].decode()
    assert '<a:srgbClr val="102030"/>' in slide_xml and '<a:srgbClr val="FAFAFA"/>' in parts["ppt/slideMasters/slideMaster1.xml"].decode()
    assert 'lIns="0" tIns="0" rIns="0" bIns="0" anchor="ctr"' in slide_xml and '<a:pPr algn="ctr"><a:defRPr' in slide_xml
    assert 'sz="2200" dirty="0"><a:solidFill><a:srgbClr val="111111"/></a:solidFill><a:latin typeface="Inter"/>' in slide_xml
    assert 'sz="3000" b="1" i="1"' in slide_xml and 'sz="2200" u="sng"' in slide_xml and 'typeface="Georgia"' in slide_xml
    assert "<a:br><a:rPr" in slide_xml and "<a:t>Привет </a:t>" in slide_xml and "<a:t> line two</a:t>" in slide_xml
    assert b"comments" not in b" ".join(name.encode() for name in parts)
    assert '<dc:title>Обзор &amp; &lt;итог&gt;</dc:title>' in parts["docProps/core.xml"].decode()


def test_export_cr_and_crlf_are_soft_breaks_with_the_visual_break_style():
    runs = [text_run("A\r", bold=True), text_run("", font="Georgia"), text_run("", size=72),
            text_run("\nB\rC", italic=True), text_run("\r\nD", underline=True),
            text_run("\r", color="#225599"), text_run("Z\n", size=50), text_run("")]
    doc = deck([{"elements": [element("text", style=TEXT_STYLE, runs=runs)]}])
    before = repr(doc)
    written = pptx.export_pptx(doc, lookup)
    assert repr(doc) == before
    xml = ET.fromstring(unpack(written)["ppt/slides/slide1.xml"])
    paragraph = xml.find(".//p:txBody/a:p", NS)
    contents = [(node.tag.rsplit("}", 1)[-1], node.findtext("a:t", default=None, namespaces=NS))
                for node in list(paragraph)[1:]]
    assert contents == [("r", "A"), ("r", ""), ("r", ""), ("br", None), ("r", "B"),
                        ("br", None), ("r", "C"), ("br", None), ("r", "D"), ("br", None),
                        ("r", "Z"), ("br", None), ("r", "")]
    breaks = [item.find("a:rPr", NS) for item in paragraph.findall("a:br", NS)]
    assert [props.get("i") for props in breaks] == ["1", "1", None, None, None]
    assert all(props.get("b") is None for props in breaks)
    assert breaks[2].get("u") == "sng"
    assert breaks[3].find("a:solidFill/a:srgbClr", NS).get("val") == "225599"
    assert breaks[4].get("sz") == "2500"
    restored, = pptx.import_pptx(written)["slides"][0]["elements"]
    assert "".join(run["text"] for run in restored["runs"]) == "A\nB\nC\nD\nZ\n"


def test_relationship_graph_and_master_schema_without_a_pptx_library():
    store = media(png())
    image = element("image", media_id=next(iter(store)), fit="fill")
    parts = unpack(pptx.export_pptx(deck([{"elements": [image]}, {"elements": []}]), store.get))
    content_types = ET.fromstring(parts["[Content_Types].xml"])
    overrides = {node.get("PartName").removeprefix("/") for node in content_types if "PartName" in node.attrib}
    defaults = {node.get("Extension") for node in content_types if "Extension" in node.attrib}
    graph = {}
    for name in parts:
        if name == "[Content_Types].xml":
            continue
        assert name in overrides or name.rsplit(".", 1)[-1] in defaults
        if not name.endswith(".rels"):
            continue
        base, leaf = name.rsplit("_rels/", 1)
        source = base + leaf.removesuffix(".rels")
        assert not source or source in parts
        links = graph[source] = {}
        for rel in ET.fromstring(parts[name]):
            target = rel.attrib["Target"]
            resolved = posixpath.normpath(posixpath.join(base, target)) if not target.startswith("/") else target[1:]
            assert resolved in parts and rel.attrib["Id"] not in links
            links[rel.attrib["Id"]] = rel.attrib["Type"].rsplit("/", 1)[-1], resolved

    def referenced(source, xml_path, relation):
        reference = ET.fromstring(parts[source]).find(xml_path, NS)
        kind, target = graph[source][reference.attrib[f"{{{NS['r']}}}id"]]
        assert kind == relation
        return target

    presentation = "ppt/presentation.xml"
    master = referenced(presentation, "p:sldMasterIdLst/p:sldMasterId", "slideMaster")
    layout = referenced(master, "p:sldLayoutIdLst/p:sldLayoutId", "slideLayout")
    assert list(graph[layout].values()) == [("slideMaster", master)]
    assert any(kind == "theme" for kind, _ in graph[master].values())
    # CT_SlideMaster owns one txStyles wrapper; CT_SlideMasterTextStyles owns three style lists.
    master_xml = ET.fromstring(parts[master])
    assert [node.tag.rsplit("}", 1)[-1] for node in master_xml] == ["cSld", "clrMap", "sldLayoutIdLst", "txStyles"]
    assert [node.tag.rsplit("}", 1)[-1] for node in master_xml.find("p:txStyles", NS)] == ["titleStyle", "bodyStyle", "otherStyle"]
    slides = ET.fromstring(parts[presentation]).findall("p:sldIdLst/p:sldId", NS)
    for index, slide in enumerate(slides, 1):
        rel_id = slide.attrib[f"{{{NS['r']}}}id"]
        assert graph[presentation][rel_id] == ("slide", f"ppt/slides/slide{index}.xml")
        assert ("slideLayout", layout) in graph[f"ppt/slides/slide{index}.xml"].values()
    slip = "ppt/slides/slide1.xml"
    blip = ET.fromstring(parts[slip]).find(".//a:blip", NS)
    assert graph[slip][blip.attrib[f"{{{NS['r']}}}embed"]] == ("image", "ppt/media/image1.png")


def test_export_writes_shapes_and_pictures_as_separate_objects():
    image = element("image", media_id="m_000000000001", fit="contain")
    slides = [{"id": "s_1", "background": None, "guard": [], "elements": [
        element("shape", shape="ellipse", fill="#112233", stroke="#ABCDEF", stroke_width=2.5),
        element("shape", shape="triangle", fill=None, stroke=None, stroke_width=0), image]}]
    store = media(png(64, 16))
    parts = unpack(pptx.export_pptx(deck(slides), lambda media_id: store.get(media_id)))
    slide_xml = parts["ppt/slides/slide1.xml"].decode()
    assert '<a:prstGeom prst="ellipse"><a:avLst/></a:prstGeom><a:solidFill><a:srgbClr val="112233"/></a:solidFill><a:ln w="15875" algn="in">' in slide_xml
    assert '<a:prstGeom prst="triangle"><a:avLst/></a:prstGeom><a:noFill/><a:ln><a:noFill/></a:ln>' in slide_xml
    assert 'r:embed="rId1"' in slide_xml and '<p:blipFill><a:blip r:embed="rId1"/><a:stretch><a:fillRect/></a:stretch>' in slide_xml
    assert '<a:off x="63500" y="269875"/><a:ext cx="1905000" cy="476250"/>' in slide_xml  # contain: 4:1 image, 300 x 75 px centred in the 300 x 120 px box
    assert store["m_000000000001"] == parts["ppt/media/image1.png"]


def test_export_cover_crops_and_fill_stretches():
    slides = [{"id": "s_1", "background": None, "guard": [], "elements": [
        element("image", media_id="m_000000000001", fit="cover"),
        element("image", x=1, media_id="m_000000000001", fit="fill")]}]
    store = media(png(64, 16))
    slide_xml = unpack(pptx.export_pptx(deck(slides), store.get))["ppt/slides/slide1.xml"].decode()
    assert '<a:blip r:embed="rId1"/><a:srcRect l="18750" r="18750"/><a:stretch><a:fillRect/></a:stretch>' in slide_xml  # cover: 4:1 image in a 2.5:1 box, 18.75 % cut per side
    assert slide_xml.count("<a:fillRect/>") == 2


@pytest.mark.parametrize("format_, orientation, red_at", [("JPEG", 6, (27, 4)), ("PNG", 5, (4, 4))])
def test_exif_portrait_export_and_reimport_preserve_displayed_aspect(format_, orientation, red_at):
    from PIL import Image

    original = io.BytesIO()
    with Image.new("RGB", (48, 32), "blue") as source:
        source.paste("red", (0, 0, 16, 16))
        exif = source.getexif()
        exif[274] = orientation
        source.save(original, format_, exif=exif)
    data = original.getvalue()
    if format_ == "PNG":
        # Exercise eXIf after IDAT: it is not visible in Pillow's header info.
        start = data.index(b"eXIf") - 4
        stop = start + 12 + struct.unpack(">I", data[start:start + 4])[0]
        data = data[:start] + data[stop:-12] + data[start:stop] + data[-12:]
    store = media(data)
    pictures = [element("image", media_id=next(iter(store)), w=300, h=300, fit=fit)
                for fit in ("contain", "cover", "fill")]
    parts = unpack(pptx.export_pptx(deck([{"elements": pictures}]), store.get))
    targets = [name for name in parts if name.startswith("ppt/media/")]
    target, = targets  # bake the orientation once, despite three placements
    with Image.open(io.BytesIO(parts[target]), formats=(format_,)) as normalized:
        assert normalized.size == (32, 48) and normalized.getexif().get(274, 1) == 1
        red, green, blue = normalized.getpixel(red_at)
        assert red > 200 and green < 60 and blue < 60
    slide = ET.fromstring(parts["ppt/slides/slide1.xml"])
    crop, = slide.findall(".//a:srcRect", NS)
    assert crop.attrib == {"t": "16667", "b": "16667"}
    result = pptx.import_pptx(pack(parts))
    assert result["warnings"] == []
    contain, cover, fill = result["slides"][0]["elements"]
    assert tuple(contain[key] for key in ("x", "y", "w", "h")) == (60, 20, 200, 300)
    assert (cover["w"], cover["h"], cover["fit"]) == (300, 300, "cover")
    assert (fill["w"], fill["h"], fill["fit"]) == (300, 300, "fill")
    assert contain["media"] == cover["media"] == fill["media"] == parts[target]
    # Simulate a deck whose producer left the orientation on the embedded image.
    # Keep only the cover geometry, whose crop is given in display coordinates.
    external = dict(parts)
    external[target] = data
    tree = slide.find("p:cSld/p:spTree", NS)
    first, _, last = tree.findall("p:pic", NS)
    tree.remove(first)
    tree.remove(last)
    external["ppt/slides/slide1.xml"] = ET.tostring(slide)
    result = pptx.import_pptx(pack(external))
    assert result["warnings"] == []
    assert result["slides"][0]["elements"][0]["media"] == data


def test_export_does_not_decode_an_ordinary_png(monkeypatch):
    from PIL.PngImagePlugin import PngImageFile

    def unexpectedly_decoded(_image):
        pytest.fail("a PNG without EXIF needs no pixel decoding for export")

    monkeypatch.setattr(PngImageFile, "load", unexpectedly_decoded)
    data = png()
    picture = element("image", media_id="m_000000000001", fit="contain")
    parts = unpack(pptx.export_pptx(deck([{"elements": [picture]}]), media(data).get))
    assert parts["ppt/media/image1.png"] == data


def test_export_fits_an_exif_rotated_jpeg_within_the_image_limit():
    from PIL import Image

    # Noise makes the same full-size pixels much larger at the default export quality.
    source, default_quality = io.BytesIO(), io.BytesIO()
    with Image.frombytes("L", (4400, 3000), random.Random(1729).randbytes(4400 * 3000)) as image:
        exif = image.getexif()
        exif[274] = 6
        image.save(source, "JPEG", quality=75, exif=exif)
    data = source.getvalue()
    with Image.open(source) as image, image.transpose(Image.Transpose.ROTATE_270) as upright:
        upright.save(default_quality, "JPEG", quality=95)
    assert len(data) <= 8 << 20 < default_quality.tell()

    picture = element("image", media_id="m_000000000001", w=300, h=300, fit="cover")
    exported = pptx.export_pptx(deck([{"elements": [picture]}]), media(data).get)
    parts = unpack(exported)
    embedded = parts["ppt/media/image1.jpg"]
    assert len(embedded) <= 8 << 20
    with Image.open(io.BytesIO(embedded), formats=("JPEG",)) as image:
        assert image.size == (3000, 4400) and image.getexif().get(274, 1) == 1
        image.load()
    crop, = ET.fromstring(parts["ppt/slides/slide1.xml"]).findall(".//a:srcRect", NS)
    assert crop.attrib == {"t": "15909", "b": "15909"}
    result = pptx.import_pptx(exported)
    assert result["warnings"] == [] and result["slides"][0]["elements"][0]["media"] == embedded


@pytest.mark.parametrize("kind, fields, message", [
    ("unknown", {"type": "video"}, "not a text, image or shape"),
    ("fit", {"media_id": "m_000000000001", "fit": "stretch"}, "must be cover, contain or fill"),
    ("missing", {"media_id": "m_000000000009", "fit": "fill"}, "no stored bytes"),
    ("tiff", {"media_id": "m_000000000001", "fit": "fill"}, "not a PNG or JPEG"),
    ("shape", {"shape": "star"}, "not a rect, ellipse or triangle"),
    ("nan", {"shape": "rect", "fill": None, "stroke": None, "w": float("nan")}, "not a finite number"),
    ("colour", {"shape": "rect", "fill": "red", "stroke": None}, "is not \"#RRGGBB\""),
    ("text", {"style": TEXT_STYLE, "runs": [{"text": "a\x00b"}]}, "XML cannot carry"),
])
def test_export_refuses_what_it_cannot_write(kind, fields, message):
    store = media(TIFF_LITTLE if kind == "tiff" else png())
    with pytest.raises(ValueError, match=message):
        pptx.export_pptx(deck([{"elements": [element({"unknown": "video", "text": "text"}.get(kind, "image" if kind in ("fit", "missing", "tiff") else "shape"), **fields)]}]),
                         store.get)


def test_export_checks_the_document_and_the_media_reader():
    with pytest.raises(ValueError, match="media_bytes must be a function"):
        pptx.export_pptx(deck(), None)
    with pytest.raises(ValueError, match="size.w"):
        pptx.export_pptx(deck(size={"w": 100, "h": 1080}), lookup)
    with pytest.raises(ValueError, match="at most 200 slides"):
        pptx.export_pptx(deck([{"elements": []}] * 201), lookup)
    with pytest.raises(ValueError, match="at least one"):
        pptx.export_pptx(deck(), lookup)


# ------------------------------------------------------------------ round trip


def test_what_is_written_reads_back_as_the_same_deck():
    slides = [
        {"id": "s_1", "background": None, "guard": [], "elements": [
            element("shape", x=100.5, y=50, w=600, h=300, rotation=15, shape="ellipse", fill="#112233", stroke="#ABCDEF", stroke_width=2.5),
            element("text", x=100, y=60, w=600, h=200,
                    style={**TEXT_STYLE, "font": "Inter", "size": 44, "align": "center", "valign": "middle"},
                    runs=[text_run("Привет "), text_run("мир", bold=True, color="#FF0000", size=60, italic=True),
                          text_run("\nстрока\nконец")]),
            element("image", x=800, y=100, w=400, h=200, media_id="m_000000000001", fit="fill"),
            element("image", x=800, y=400, w=400, h=250, media_id="m_000000000002", fit="cover")]},
        {"id": "s_2", "background": "#102030", "guard": [], "elements": [
            element("text", style=TEXT_STYLE, runs=[text_run("A &amp; B < 3 \"q\" ")])]}]
    store = media(png(64, 16), JPEG)
    result = pptx.import_pptx(pptx.export_pptx(deck(slides, size={"w": 1280, "h": 720}), store.get))
    assert result["warnings"] == [] and result["size"] == {"w": 1280, "h": 720}
    first, second = (slide["elements"] for slide in result["slides"])
    shape, text, fill, cover = first
    assert {key: shape[key] for key in shape} == {"type": "shape", "x": 100.5, "y": 50.0, "w": 600.0, "h": 300.0, "rotation": 15.0,
                                                  "shape": "ellipse", "fill": "#112233", "stroke": "#ABCDEF", "stroke_width": 2.5}
    assert text["style"] == {**TEXT_STYLE, "font": "Inter", "size": 44, "align": "center", "valign": "middle"}
    assert text["runs"] == [{"text": "Привет "}, {"text": "мир", "bold": True, "italic": True, "color": "#FF0000", "size": 60},
                            {"text": "\nстрока\nконец"}]
    assert [slide["background"] for slide in result["slides"]] == ["#FAFAFA", "#102030"]
    assert fill["media"] == store["m_000000000001"] and fill["mime"] == "image/png" and fill["fit"] == "fill"
    assert cover["media"] == JPEG and cover["mime"] == "image/jpeg" and cover["fit"] == "cover"  # a cropped picture reads back as cover
    assert second[0]["runs"] == [{"text": 'A &amp; B < 3 "q" '}] and second[0]["style"] == TEXT_STYLE


def test_backgrounds_resolve_per_slide_and_white_can_override_a_dark_master():
    inherited = {"elements": []}
    slides = [{**inherited, "background": "#0B0D12"}, inherited, {**inherited, "background": "#0B0D12"},
              {**inherited, "background": "#FFFFFF"}]
    parts = unpack(pptx.export_pptx(deck(slides, background="#131313"), lookup))
    assert [slide["background"] for slide in pptx.import_pptx(pack(parts))["slides"]] == ["#0B0D12", "#131313", "#0B0D12", None]
    layout = parts["ppt/slideLayouts/slideLayout1.xml"]
    parts["ppt/slideLayouts/slideLayout1.xml"] = layout.replace(
        b'<p:cSld name="Blank">', b'<p:cSld name="Blank"><p:bg><p:bgRef idx="1001"><a:schemeClr val="accent1"/></p:bgRef></p:bg>')
    result = pptx.import_pptx(pack(parts))
    assert not result["warnings"]
    assert [slide["background"] for slide in result["slides"]] == ["#0B0D12", "#4472C4", "#0B0D12", None]
    # The reference darkens the input. Theme index 1002 then takes 20% of that input and 80% white.
    parts["ppt/theme/theme1.xml"] = parts["ppt/theme/theme1.xml"].replace(b'<a:tint val="95000"/>', b'<a:tint val="20000"/>')
    parts["ppt/slideLayouts/slideLayout1.xml"] = parts["ppt/slideLayouts/slideLayout1.xml"].replace(
        b'<p:bgRef idx="1001"><a:schemeClr val="accent1"/></p:bgRef>',
        b'<p:bgRef idx="1002"><a:srgbClr val="FF0000"><a:shade val="40000"/></a:srgbClr></p:bgRef>')
    assert pptx.import_pptx(pack(parts))["slides"][1]["background"] == "#E0CCCC"


@pytest.mark.parametrize("fill", [b"<p:bgPr><a:noFill/></p:bgPr>", b'<p:bgRef idx="0"><a:schemeClr val="bg1"/></p:bgRef>',
                                b'<p:bgRef idx="1000"><a:schemeClr val="bg1"/></p:bgRef>',
                                b'<p:bgRef idx="1001"><a:schemeClr val="bg1"/></p:bgRef>'])
def test_background_without_a_fill_warns_before_importing_white(fill):
    parts = unpack(pptx.export_pptx(deck([{"elements": []}, {"elements": []}], background="#131313"), lookup))
    path = "ppt/slides/slide2.xml"
    parts[path] = parts[path].replace(b"<p:cSld>", b"<p:cSld><p:bg>" + fill + b"</p:bg>", 1)
    theme = "ppt/theme/theme1.xml"
    parts[theme] = parts[theme].replace(b'<a:bgFillStyleLst><a:solidFill><a:schemeClr val="phClr"/></a:solidFill>',
                                        b"<a:bgFillStyleLst><a:noFill/>", 1)
    result = pptx.import_pptx(pack(parts))
    assert [slide["background"] for slide in result["slides"]] == ["#131313", None]
    warning, = result["warnings"]
    assert (warning["slide_index"], warning["code"]) == (1, "background_fill_dropped")
    assert "white" in warning["message"]


def test_preserves_styled_soft_breaks_empty_boxes_and_explicit_false():
    plain = dict(bold=False, italic=False, underline=False, color=None)
    runs = [text_run("\n\nA\r", **plain), text_run("\nB")]
    style = {**TEXT_STYLE, "font": "A&B", "bold": True, "italic": True, "underline": True}
    items = [element("text", style=style, runs=runs), element("text", style=TEXT_STYLE, runs=[text_run("")]),
             element("shape", shape="rect", fill="#FF0000", stroke="#000000", stroke_width=0),
             element("shape", shape="rect", fill="#FF0000", stroke="#000000", stroke_width=0.5)]
    result = pptx.import_pptx(pptx.export_pptx(deck([{"elements": items}]), lookup))
    first, empty, thin, hairline = result["slides"][0]["elements"]
    assert result["warnings"] == [] and first["style"] == style
    assert first["runs"] == [text_run("\n\nA", **plain), text_run("\nB")]
    assert empty["runs"] == [text_run("")]
    assert thin["stroke_width"] == 0 and thin["stroke"] is None
    assert hairline["stroke_width"] == 0.5 and hairline["stroke"] == "#000000"


def test_import_reads_a_presentation_made_elsewhere():
    """Slides named by relationships, in the order the presentation lists them, with a layout, master and theme."""
    NS = 'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'
    rel = 'xmlns="http://schemas.openxmlformats.org/package/2006/relationships"'
    R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/"
    xfrm = '<a:xfrm rot="5400000"><a:off x="635000" y="1270000"/><a:ext cx="1905000" cy="635000"/></a:xfrm>'
    title = f'<p:sp><p:nvSpPr><p:cNvPr id="2" name="Title"/><p:cNvSpPr/><p:nvPr><p:ph type="title"/></p:nvPr></p:nvSpPr><p:spPr/><p:txBody><a:bodyPr/><a:p><a:r><a:t>Заголовок</a:t></a:r></a:p></p:txBody></p:sp>'
    body = (f'<p:sp><p:nvSpPr><p:cNvPr id="3" name="Box"/><p:cNvSpPr txBox="1"/><p:nvPr/></p:nvSpPr><p:spPr>{xfrm}</p:spPr><p:txBody><a:bodyPr anchor="ctr"/>'
            '<a:p><a:pPr algn="r"><a:buChar char="•"/><a:defRPr b="1"/></a:pPr>'
            '<a:r><a:rPr sz="2400" b="0" dirty="0"><a:solidFill><a:srgbClr val="FF0000"/></a:solidFill><a:latin typeface="Georgia"/><a:hlinkClick r:id="rId9"/></a:rPr><a:t>Часть &amp; </a:t></a:r>'
            '<a:br/><a:fld><a:rPr sz="2400"/><a:t>4</a:t></a:fld><a:endParaRPr/></a:p><a:p><a:r><a:rPr sz="1800"><a:latin typeface="Arial"/></a:rPr><a:t>хвост</a:t></a:r></a:p></p:txBody></p:sp>')
    group = (f'<p:grpSp><p:grpSpPr><a:xfrm><a:off x="1000000" y="1000000"/><a:ext cx="2000000" cy="1000000"/>'
             '<a:chOff x="0" y="0"/><a:chExt cx="4000000" cy="2000000"/></a:xfrm></p:grpSpPr>'
             f'<p:pic><p:nvPicPr><p:cNvPr id="4" name="Pic"/><p:cNvPicPr/><p:nvPr/></p:nvPicPr><p:blipFill><a:blip r:embed="rIdPic"/>'
             '<a:srcRect l="10000" r="10000"/><a:stretch><a:fillRect/></a:stretch></p:blipFill><p:spPr>'
             '<a:xfrm><a:off x="0" y="0"/><a:ext cx="4000000" cy="2000000"/></a:xfrm><a:prstGeom prst="rect"><a:avLst/></a:prstGeom></p:spPr></p:pic></p:grpSp>')
    table = '<p:graphicFrame><a:graphic><a:graphicData uri="x"><a:tbl><a:tblPr/><a:tblGrid><a:gridCol w="1"/></a:tblGrid></a:tbl></a:graphicData></a:graphic></p:graphicFrame>'
    round_shape = (f'<p:sp><p:nvSpPr><p:cNvPr id="5" name="Round"/><p:cNvSpPr/><p:nvPr/></p:nvSpPr><p:spPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="1270000" cy="635000"/></a:xfrm>'
                   '<a:prstGeom prst="roundRect"><a:avLst/></a:prstGeom><a:noFill/><a:ln w="12700"><a:solidFill><a:schemeClr val="accent1"><a:lumMod val="50000"/></a:schemeClr></a:solidFill></a:ln></p:spPr></p:sp>')
    free = (f'<p:sp><p:nvSpPr><p:cNvPr id="6" name="Free"/><p:cNvSpPr/><p:nvPr/></p:nvSpPr><p:spPr><a:xfrm><a:off x="1270000" y="0"/><a:ext cx="635000" cy="635000"/></a:xfrm>'
            '<a:custGeom><a:pathLst/></a:custGeom></p:spPr><p:style><a:lnRef idx="1"><a:schemeClr val="accent2"/></a:lnRef><a:fillRef idx="2"><a:schemeClr val="accent1"/></a:fillRef></p:style></p:sp>')
    bad_pic = ('<p:pic><p:nvPicPr><p:cNvPr id="8" name="Scan"/><p:cNvPicPr/><p:nvPr/></p:nvPicPr>'
               '<p:blipFill><a:blip r:embed="rIdBad"/><a:stretch><a:fillRect/></a:stretch></p:blipFill>'
               '<p:spPr><a:xfrm><a:off x="0" y="635000"/><a:ext cx="635000" cy="635000"/></a:xfrm></p:spPr></p:pic>')
    line = '<p:cxnSp><p:nvCxnSpPr><p:cNvPr id="7" name="Line"/></p:nvCxnSpPr><p:spPr/></p:cxnSp>'
    second = ('<?xml version="1.0" encoding="UTF-8"?><p:sld ' + NS + ' show="0"><p:cSld><p:bg><p:bgPr><a:gradFill/></p:bgPr></p:bg><p:spTree>'
              + title + body + group + table + round_shape + free + bad_pic + line + '</p:spTree></p:cSld></p:sld>')
    first = '<?xml version="1.0" encoding="UTF-8"?><p:sld ' + NS + '><p:cSld><p:spTree><p:sp><p:nvSpPr><p:cNvPr id="2" name="Empty"/><p:cNvSpPr/><p:nvPr/></p:nvSpPr><p:spPr/><p:txBody><a:bodyPr/><a:p><a:endParaRPr/></a:p></p:txBody></p:sp></p:spTree></p:cSld></p:sld>'
    head = '<?xml version="1.0" encoding="UTF-8"?>'
    parts = {
        "[Content_Types].xml": head + "<Types/>",
        "_rels/.rels": head + f'<Relationships {rel}><Relationship Id="rId1" Type="{R}officeDocument" Target="ppt/presentation.xml"/></Relationships>',
        "ppt/presentation.xml": head + f"<p:presentation {NS}><p:sldIdLst><p:sldId id=\"256\" r:id=\"ra\"/><p:sldId id=\"257\" r:id=\"rb\"/></p:sldIdLst><p:sldSz cx=\"9144000\" cy=\"5143500\"/></p:presentation>",
        "ppt/_rels/presentation.xml.rels": head + f'<Relationships {rel}><Relationship Id="ra" Type="{R}slide" Target="/ppt/parts/a.xml"/><Relationship Id="rb" Type="{R}slide" Target="slideParts/b.xml"/></Relationships>',
        "ppt/parts/a.xml": first,
        "ppt/slideParts/b.xml": second,
        "ppt/slideParts/_rels/b.xml.rels": head + f'<Relationships {rel}><Relationship Id="rIdLayout" Type="{R}slideLayout" Target="../layouts/one.xml"/><Relationship Id="rIdNotes" Type="{R}notesSlide" Target="notes.xml"/><Relationship Id="rIdPic" Type="{R}image" Target="../media/pic.png"/><Relationship Id="rIdBad" Type="{R}image" Target="../media/scan.tiff"/></Relationships>',
        "ppt/media/pic.png": png(40, 10),
        "ppt/media/scan.tiff": TIFF_LITTLE,
        "ppt/layouts/one.xml": head + f"<p:sldLayout {NS} type=\"blank\"><p:cSld><p:spTree/><p:bg><p:bgPr><a:solidFill><a:srgbClr val=\"EEFFEE\"/></a:solidFill></p:bgPr></p:bg></p:cSld></p:sldLayout>",
        "ppt/layouts/_rels/one.xml.rels": head + f'<Relationships {rel}><Relationship Id="rIdMaster" Type="{R}slideMaster" Target="../masters/m.xml"/></Relationships>',
        "ppt/masters/m.xml": head + f"<p:sldMaster {NS}><p:cSld><p:spTree>"
            "<p:sp><p:nvSpPr><p:cNvPr id=\"2\"/><p:cNvSpPr/><p:nvPr><p:ph type=\"title\"/></p:nvPr></p:nvSpPr><p:spPr><a:xfrm><a:off x=\"500000\" y=\"300000\"/><a:ext cx=\"5000000\" cy=\"600000\"/></a:xfrm></p:spPr></p:sp>"
            "</p:spTree></p:cSld><p:txStyles><p:titleStyle><a:lvl1pPr><a:defRPr sz=\"4400\" b=\"1\"><a:latin typeface=\"Cambria\"/></a:defRPr></a:lvl1pPr></p:titleStyle></p:txStyles></p:sldMaster>",
        "ppt/masters/_rels/m.xml.rels": head + f'<Relationships {rel}><Relationship Id="rIdTheme" Type="{R}theme" Target="../theme/t.xml"/></Relationships>',
        "ppt/theme/t.xml": head + '<a:theme xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"><a:themeElements><a:clrScheme name="x">'
            '<a:dk1><a:sysClr val="windowText" lastClr="001122"/></a:dk1><a:accent1><a:srgbClr val="FF0000"/></a:accent1><a:accent2><a:srgbClr val="00FF00"/></a:accent2></a:clrScheme></a:themeElements></a:theme>',
    }
    result = pptx.import_pptx(pack(parts))
    assert result["size"] == {"w": 1440, "h": 810}
    first_slide, rich = result["slides"]
    assert first_slide["background"] is None and rich["background"] is None  # the explicit gradient does not use the layout's fill
    assert [element["type"] for element in first_slide["elements"]] == []
    kinds = [element["type"] for element in rich["elements"]]
    assert kinds == ["text", "text", "image", "shape", "shape"]
    heading, box, picture, rounded, freeform = rich["elements"]
    assert heading["style"] == {"font": "Cambria", "size": 88, "color": "#111111", "bold": True, "italic": False, "underline": False, "align": "left", "valign": "top"}
    assert tuple(heading[key] for key in ("x", "y", "w", "h")) == pytest.approx(tuple(v / 6350 for v in (500000, 300000, 5000000, 600000)))
    assert heading["runs"] == [{"text": "Заголовок"}]
    assert box["rotation"] == 90.0 and box["style"]["align"] == "right" and box["style"]["valign"] == "middle"
    assert box["runs"] == [{"text": "Часть & ", "bold": False, "color": "#FF0000", "size": 48, "font": "Georgia"},
                           {"text": "\n4", "size": 48}, {"text": "\nхвост", "bold": False, "size": 36}]
    assert tuple(picture[key] for key in ("x", "y", "w", "h")) == pytest.approx(tuple(v / 6350 for v in (1000000, 1000000, 2000000, 1000000)))
    assert picture["fit"] == "cover"
    assert picture["media"] == png(40, 10) and picture["mime"] == "image/png"
    assert rounded == {"type": "shape", "x": 0.0, "y": 0.0, "w": 200.0, "h": 100.0, "rotation": 0.0, "shape": "rect", "fill": None, "stroke": "#800000", "stroke_width": 2.0}
    assert freeform["fill"] == "#FF0000" and freeform["stroke"] == "#00FF00"
    warnings = {(item["slide_index"], item["code"]) for item in result["warnings"]}
    assert warnings == {(1, code) for code in (
        "hidden_slide_imported", "bullets_dropped", "hyperlink_dropped", "field_as_text", "group_flattened", "image_crop_approximated",
        "table_skipped", "custom_geometry_as_rect", "theme_style_flat", "background_fill_dropped",
        "image_unsupported_format", "connector_skipped", "shape_geometry_simplified", "mixed_alignment_flattened", "notes_dropped")} | {(0, "positionless_element_skipped")}
    assert all(item["slide_index"] < len(result["slides"]) for item in result["warnings"])  # 0-based, as the preview lists slides


@pytest.mark.parametrize("hidden", ["true", "1"])
def test_import_skips_hidden_group_subtree_before_reading_its_picture(hidden, monkeypatch):
    common = importlib.import_module(PACKAGE + ".pptx_common")
    store = media(png())
    elements = [element("text", style=TEXT_STYLE, runs=[text_run(text)]) for text in ("Visible", "Hidden")]
    elements.append(element("image", media_id=next(iter(store)), fit="fill"))
    parts = unpack(pptx.export_pptx(deck([{"elements": elements}]), store.get))
    path = "ppt/slides/slide1.xml"
    first, second = re.findall(rb"<p:sp>.*?</p:sp>", parts[path])
    picture, = re.findall(rb"<p:pic>.*?</p:pic>", parts[path])

    def group(children, group_id, flag):
        attrs = f'id="{group_id}" name="Group" hidden="{flag}"'.encode()
        return (b'<p:grpSp><p:nvGrpSpPr><p:cNvPr ' + attrs + b'/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr>'
                b'<p:grpSpPr><a:xfrm><a:off x="635000" y="1270000"/><a:ext cx="1270000" cy="1270000"/>'
                b'<a:chOff x="0" y="0"/><a:chExt cx="635000" cy="635000"/></a:xfrm></p:grpSpPr>'
                + children + b'</p:grpSp>')

    nested = group(second + group(picture, 22, "false"), 21, hidden)
    parts[path] = parts[path].replace(first + second + picture, group(first + nested, 20, "false"))
    read = common.Package.read
    media_reads = []

    def track_media(package, name):
        if name.startswith("ppt/media/"):
            media_reads.append(name)
        return read(package, name)

    monkeypatch.setattr(common.Package, "read", track_media)
    result = pptx.import_pptx(pack(parts))
    assert media_reads == []
    visible, = result["slides"][0]["elements"]
    assert visible["runs"] == [{"text": "Visible"}]
    assert tuple(visible[key] for key in ("x", "y", "w", "h")) == (120, 240, 600, 240)
    assert [(item["code"], item["slide_index"]) for item in result["warnings"]] == [
        ("group_flattened", 0), ("hidden_group_skipped", 0)]
    assert "contents" in result["warnings"][1]["message"]


@pytest.mark.parametrize("geometry, masked", [
    (b'<a:prstGeom prst="rect"><a:avLst/></a:prstGeom>', False),
    (b'<a:prstGeom prst="ellipse"><a:avLst/></a:prstGeom>', True),
    (b'<a:custGeom><a:pathLst><a:path w="1" h="1"><a:moveTo><a:pt x="0" y="0"/></a:moveTo>'
     b'<a:lnTo><a:pt x="1" y="0"/></a:lnTo><a:lnTo><a:pt x="0" y="1"/></a:lnTo>'
     b'<a:close/></a:path></a:pathLst></a:custGeom>', True),
])
def test_picture_mask_loss_is_reported_in_the_import_preview(geometry, masked):
    data = png()
    picture = element("image", media_id="m_000000000001", fit="fill")
    parts = unpack(pptx.export_pptx(deck([{"elements": [picture]}]), media(data).get))
    path = "ppt/slides/slide1.xml"
    parts[path], replaced = re.subn(rb'<a:prstGeom prst="rect"><a:avLst/></a:prstGeom>', geometry, parts[path])
    assert replaced == 1
    result = pptx.import_pptx(pack(parts))
    restored, = result["slides"][0]["elements"]
    assert (restored["type"], restored["media"], restored["fit"]) == ("image", data, "fill")
    assert tuple(restored[k] for k in ("x", "y", "w", "h")) == (10, 20, 300, 120)
    if masked:
        warning, = result["warnings"]
        assert (warning["code"], warning["slide_index"]) == ("picture_mask_dropped", 0)
        assert "rectangular" in warning["message"] and "visible" in warning["message"]
    else:
        assert result["warnings"] == []


@pytest.mark.parametrize("placeholder", ["match", "no_match", "none"])
def test_picture_without_own_transform_uses_matching_layout_placeholder(placeholder):
    data = png()
    picture = element("image", media_id="m_000000000001", fit="fill")
    parts = unpack(pptx.export_pptx(deck([{"elements": [picture]}]), media(data).get))
    path = "ppt/slides/slide1.xml"
    parts[path], replaced = re.subn(rb'<p:spPr><a:xfrm\b[^>]*>.*?</a:xfrm>', b'<p:spPr>', parts[path])
    assert replaced == 1
    if placeholder != "none":
        index = b"7" if placeholder == "match" else b"8"
        parts[path], replaced = re.subn(rb'<p:nvPr/></p:nvPicPr>',
            b'<p:nvPr><p:ph idx="' + index + b'"/></p:nvPr></p:nvPicPr>', parts[path])
        assert replaced == 1
    layout = "ppt/slideLayouts/slideLayout1.xml"
    parts[layout], replaced = re.subn(rb'</p:spTree>',
        b'<p:sp><p:nvSpPr><p:cNvPr id="2" name="Picture placeholder"/><p:cNvSpPr/>'
        b'<p:nvPr><p:ph type="pic" idx="7"/></p:nvPr></p:nvSpPr><p:spPr>'
        b'<a:xfrm><a:off x="190500" y="254000"/><a:ext cx="2032000" cy="1016000"/></a:xfrm>'
        b'</p:spPr></p:sp></p:spTree>', parts[layout])
    assert replaced == 1

    result = pptx.import_pptx(pack(parts))
    elements = result["slides"][0]["elements"]
    if placeholder == "match":
        assert elements == [{"type": "image", "media": data, "mime": "image/png", "fit": "fill",
                             "x": 30, "y": 40, "w": 320, "h": 160, "rotation": 0}]
        assert result["warnings"] == []
    else:
        assert elements == []
        assert [(item["code"], item["slide_index"]) for item in result["warnings"]] == [
            ("positionless_element_skipped", 0)]


@pytest.mark.parametrize("source", ["typed_master", "master_index_decoy", "nowhere"])
def test_slide_placeholders_follow_layout_index_then_master_type(source):
    data = png()
    picture = element("image", media_id="m_000000000001", fit="fill")
    caption = element("text", style=TEXT_STYLE, runs=[text_run("Body")])
    parts = unpack(pptx.export_pptx(deck([{"elements": [picture, caption]}]), media(data).get))
    path = "ppt/slides/slide1.xml"
    parts[path], replaced = re.subn(rb'<p:spPr><a:xfrm\b[^>]*>.*?</a:xfrm>', b'<p:spPr>', parts[path])
    assert replaced == 2
    parts[path], replaced = re.subn(rb'<p:nvPr/>(</p:nv(?:Pic|Sp)Pr>)', rb'<p:nvPr><p:ph idx="7"/></p:nvPr>\1', parts[path])
    assert replaced == 2

    def placeholder(idx, kind, xfrm):
        return (f'<p:sp><p:nvSpPr><p:cNvPr id="{idx + 2}" name="Placeholder"/><p:cNvSpPr/>'
                f'<p:nvPr><p:ph idx="{idx}" type="{kind}"/></p:nvPr></p:nvSpPr><p:spPr>{xfrm}</p:spPr></p:sp>').encode()

    transform = '<a:xfrm><a:off x="190500" y="254000"/><a:ext cx="2032000" cy="1016000"/></a:xfrm>'
    layout = "ppt/slideLayouts/slideLayout1.xml"
    parts[layout] = parts[layout].replace(b'</p:spTree>', placeholder(7, "body", "") + b'</p:spTree>')
    master = "ppt/slideMasters/slideMaster1.xml"
    shapes = b''
    if source != "nowhere":
        shapes += placeholder(7, "title", transform.replace("190500", "6350"))
    if source == "typed_master":
        shapes += placeholder(1, "body", transform)
    parts[master] = parts[master].replace(b'</p:spTree>', shapes + b'</p:spTree>')

    imported = pptx.import_pptx(pack(parts))
    elements = imported["slides"][0]["elements"]
    if source == "typed_master":
        assert [entry["type"] for entry in elements] == ["image", "text"]
        assert [tuple(entry[k] for k in ("x", "y", "w", "h")) for entry in elements] == [(30, 40, 320, 160)] * 2
        assert elements[0]["media"] == data and elements[1]["runs"] == [text_run("Body")]
        assert [warning["code"] for warning in imported["warnings"]] == ["placeholder_formatting_dropped"]
    else:
        assert elements == []
        assert [warning["code"] for warning in imported["warnings"]] == ["positionless_element_skipped"]


@pytest.mark.parametrize("effect, dropped", [(b'<a:alphaModFix amt="0"/>', True), (b"<a:grayscl/>", True),
    (b'<a:extLst><a:ext uri="{28A0092B-C50C-407E-A947-70E740481C1C}"><a14:useLocalDpi '
     b'xmlns:a14="http://schemas.microsoft.com/office/drawing/2010/main" val="0"/></a:ext></a:extLst>', False)])
def test_picture_effect_loss_warns_in_copy_preview_without_changing_image_bytes(effect, dropped):
    files = importlib.import_module(PACKAGE + ".files")
    data = png()
    picture = element("image", media_id="m_000000000001", fit="fill")
    parts = unpack(pptx.export_pptx(deck([{"elements": [picture, picture]}]), media(data).get))
    path = "ppt/slides/slide1.xml"
    parts[path], replaced = re.subn(rb'<a:blip (r:embed="[^"]+")/>', rb'<a:blip \1>' + effect + b"</a:blip>", parts[path])
    assert replaced == 2
    result = files.import_pptx(pack(parts))
    assert [item["media"] for item in result["slides"][0]["elements"]] == [data, data]
    page = files.preview_page("i_000000000001", result, None)
    if dropped:
        warning, = page["warnings"]
        assert (warning["code"], warning["slide_index"]) == ("picture_effects_dropped", 0)
        assert "transparency" in warning["message"] and "visible" in warning["message"] and "2 times" in warning["message"]
    else:
        assert page["warnings"] == []


@pytest.mark.parametrize("layer", ["layout", "master"])
def test_import_warns_about_lost_placeholder_formatting(layer):
    item = element("text", style=TEXT_STYLE, runs=[text_run("Editable body")])
    parts = unpack(pptx.export_pptx(deck([{"elements": [item]}]), lookup))
    path = "ppt/slides/slide1.xml"
    parts[path] = parts[path].replace(b'<p:nvPr/></p:nvSpPr>', b'<p:nvPr><p:ph idx="7" type="body"/></p:nvPr></p:nvSpPr>', 1)
    parts[path] = re.sub(rb'<a:(pPr|rPr)\b[^>]*>.*?</a:\1>', b'', parts[path])
    parts[path] = parts[path].replace(b' anchor="t"', b'')
    # A second paragraph explicitly suppresses inherited list formatting. The
    # inherited warning describes the first paragraph only, not this override.
    parts[path] = parts[path].replace(b'</p:txBody>',
        b'<a:p><a:pPr marL="0" indent="0"><a:buNone/></a:pPr><a:r><a:t>Plain</a:t></a:r></a:p></p:txBody>')
    master = "ppt/slideMasters/slideMaster1.xml"
    parts[master] = re.sub(rb'<p:bodyStyle>.*?</p:bodyStyle>',
        b'<p:bodyStyle><a:lvl1pPr marL="123000" indent="-41000"><a:buChar char="*"/>'
        b'<a:defRPr sz="2400"/></a:lvl1pPr></p:bodyStyle>', parts[master])
    ph_format = b'<a:lstStyle><a:lvl1pPr><a:defRPr i="1"/></a:lvl1pPr></a:lstStyle>'

    def placeholder(index, body_pr, style):
        return (b'<p:sp><p:nvSpPr><p:cNvPr id="2" name="Body"/><p:cNvSpPr/>'
                b'<p:nvPr><p:ph idx="' + index + b'" type="body"/></p:nvPr></p:nvSpPr>'
                b'<p:spPr/><p:txBody>' + body_pr + style + b'<a:p/></p:txBody></p:sp>')

    layout = "ppt/slideLayouts/slideLayout1.xml"
    parts[layout] = parts[layout].replace(b'</p:spTree>',
        placeholder(b'7', b'<a:bodyPr anchor="ctr"/>' if layer == "layout" else b'<a:bodyPr/>',
                    ph_format if layer == "layout" else b'') + b'</p:spTree>')
    if layer == "master":
        # Match the master by type, not the layout placeholder's index.
        parts[master] = parts[master].replace(b'</p:spTree>',
            placeholder(b'1', b'<a:bodyPr anchor="b"/>', ph_format) + b'</p:spTree>')
        # A different layout placeholder's anchor must not shadow the master's.
        parts[layout] = parts[layout].replace(b'</p:spTree>',
            placeholder(b'9', b'<a:bodyPr anchor="t"/>', b'') + b'</p:spTree>')
    result = pptx.import_pptx(pack(parts))
    restored, = result["slides"][0]["elements"]
    assert restored["runs"] == [text_run("Editable body\nPlain")]
    assert (restored["style"]["size"], restored["style"]["italic"], restored["style"]["valign"]) == (48, False, "top")
    warnings = {warning["code"]: warning["message"] for warning in result["warnings"]}
    assert set(warnings) == {"bullets_dropped", "paragraph_spacing_dropped", "placeholder_formatting_dropped",
                             "placeholder_vertical_alignment_dropped"}
    assert "times" not in warnings["bullets_dropped"] and "times" not in warnings["paragraph_spacing_dropped"]
    parts[path] = parts[path].replace(b'<a:bodyPr ', b'<a:bodyPr anchor="b" ', 1)
    assert "placeholder_vertical_alignment_dropped" not in {
        warning["code"] for warning in pptx.import_pptx(pack(parts))["warnings"]}


def test_import_warns_when_a_title_uses_the_master_size_instead_of_layout_defaults():
    item = element("text", style=TEXT_STYLE, runs=[text_run("Title")])
    parts = unpack(pptx.export_pptx(deck([{"elements": [item]}]), lookup))
    slide = "ppt/slides/slide1.xml"
    parts[slide] = parts[slide].replace(b'<p:nvPr/></p:nvSpPr>', b'<p:nvPr><p:ph type="ctrTitle"/></p:nvPr></p:nvSpPr>', 1)
    parts[slide] = re.sub(rb'<a:(pPr|rPr)\b[^>]*>.*?</a:\1>', b'', parts[slide]).replace(b' anchor="t"', b'')
    master = "ppt/slideMasters/slideMaster1.xml"
    parts[master] = re.sub(rb'<p:titleStyle>.*?</p:titleStyle>',
        b'<p:titleStyle><a:lvl1pPr algn="l"><a:defRPr sz="4400"/></a:lvl1pPr></p:titleStyle>', parts[master])
    layout = "ppt/slideLayouts/slideLayout1.xml"
    parts[layout] = parts[layout].replace(b'</p:spTree>',
        b'<p:sp><p:nvSpPr><p:cNvPr id="2" name="Title"/><p:cNvSpPr/><p:nvPr><p:ph type="ctrTitle"/></p:nvPr>'
        b'</p:nvSpPr><p:spPr/><p:txBody><a:bodyPr anchor="b"/><a:lstStyle><a:lvl1pPr algn="ctr">'
        b'<a:defRPr sz="6000"/></a:lvl1pPr></a:lstStyle><a:p/></p:txBody></p:sp></p:spTree>')
    result = pptx.import_pptx(pack(parts))
    title, = result["slides"][0]["elements"]
    assert title["runs"] == [text_run("Title")]
    assert (title["style"]["size"], title["style"]["align"], title["style"]["valign"]) == (88, "left", "top")
    assert {(warning["code"], warning["slide_index"]) for warning in result["warnings"]} == {
        ("placeholder_formatting_dropped", 0), ("placeholder_vertical_alignment_dropped", 0)}


# ------------------------------------------------------------------ refusals and limits


def test_import_refuses_what_it_cannot_read():
    parts = unpack(pptx.export_pptx(deck([{"elements": [element("text", style=TEXT_STYLE, runs=[text_run("a")])]}]), lookup))
    with pytest.raises(ValueError, match="unreadable ZIP"):
        pptx.import_pptx(b"not a zip file")
    with pytest.raises(ValueError, match="empty"):
        pptx.import_pptx(b"")
    no_deck = dict(parts)
    del no_deck["ppt/presentation.xml"]
    with pytest.raises(ValueError, match="no part ppt/presentation.xml"):
        pptx.import_pptx(pack(no_deck))
    doctype = ('<?xml version="1.0"?><!DOCTYPE p [<!ENTITY x "y">]><p:presentation '
               'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main"><p:sldIdLst/></p:presentation>')
    with pytest.raises(ValueError, match="DTD or an entity"):
        pptx.import_pptx(pack({**parts, "ppt/presentation.xml": doctype.encode()}))
    broken = dict(parts)
    broken["ppt/slides/slide1.xml"] = b"<p:sld><unclosed>"
    with pytest.raises(ValueError, match="not well-formed"):
        pptx.import_pptx(pack(broken))
    assert pptx.import_pptx(bytearray(pptx.export_pptx(deck([{"elements": []}]), lookup)))["slides"] == [{"background": "#FAFAFA", "elements": []}]


def test_bad_slide_relationship_does_not_produce_an_incomplete_preview():
    parts = unpack(pptx.export_pptx(deck([{"elements": []}] * 2), lookup))
    broken = dict(parts)
    del broken["ppt/slides/slide2.xml"]
    with pytest.raises(ValueError, match="slide 2 refers to a missing part"):
        pptx.import_pptx(pack(broken))
    broken = dict(parts)
    path = "ppt/_rels/presentation.xml.rels"
    broken[path] = re.sub(rb'<Relationship Id="rId3"[^>]+/>', b"", broken[path])
    with pytest.raises(ValueError, match="slide 2 has no valid internal slide relationship"):
        pptx.import_pptx(pack(broken))


def test_import_text_limits_refuse_before_returning_a_preview():
    item = element("text", style=TEXT_STYLE, runs=[text_run("x" * 2000)])
    parts = unpack(pptx.export_pptx(deck([{"elements": [item]}]), lookup))
    path = "ppt/slides/slide1.xml"
    large = dict(parts)
    large[path] = parts[path].replace(b"x" * 2000, b"x" * 2001)
    with pytest.raises(ValueError, match="slide 1 has a text box longer than 2000 characters"):
        pptx.import_pptx(pack(large))
    many = dict(parts)
    run, = re.findall(rb"<a:r>.*?</a:r>", parts[path])
    run = run.replace(b"x" * 2000, b"x")
    bold = run.replace(b' dirty="0"', b' b="1" dirty="0"')
    many[path] = re.sub(rb"<a:r>.*?</a:r>", lambda _: (run + bold) * 100 + run, parts[path])
    with pytest.raises(ValueError, match="slide 1 has a text box with more than 200 styled runs"):
        pptx.import_pptx(pack(many))


def test_preview_and_apply_share_one_image_across_201_placements(tmp_path):
    slides_store = importlib.import_module(PACKAGE + ".store")
    files = importlib.import_module(PACKAGE + ".files")
    png_data = png()
    placed = element("image", media_id="m_000000000001", fit="fill")
    # 201 image shapes cross the media limit if the store counts placements rather than files.
    slides = [{"elements": [placed] * 200}, {"elements": [placed, {**placed, "media_id": "m_000000000002"}]}]
    payload = pptx.import_pptx(pptx.export_pptx(deck(slides), media(png_data, JPEG).get))
    assert payload["warnings"] == []
    store = slides_store.Store(tmp_path)
    import_id = store.save_import(payload)
    retained = slides_store._preview_data(payload, encode=True)
    assert [base64.b64decode(data) for data in retained["images"]] == [png_data, JPEG]
    assert retained["slides"][1]["elements"][0]["media"] == 0
    assert store.load_import(import_id) == payload
    result = store.apply_import(import_id, lambda body: files.deck_from_import(body, "Shared picture"))
    saved, stored_media = store.deck_snapshot(result["document_id"])
    assert [len(slide["elements"]) for slide in saved["slides"]] == [200, 2]
    ids = [item["media_id"] for slide in saved["slides"] for item in slide["elements"]]
    assert len(set(ids[:201])) == 1 and len(stored_media) == 2
    assert stored_media[ids[0]] == ("image/png", png_data) and stored_media[ids[-1]] == ("image/jpeg", JPEG)


def test_import_refuses_a_deck_without_slides_or_beyond_the_limits():
    empty = ('<p:presentation xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">'
             '<p:sldSz cx="12192000" cy="6858000"/><p:sldIdLst/></p:presentation>')
    with pytest.raises(ValueError, match="no slides"):
        pptx.import_pptx(pack({"_rels/.rels": b'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"/>',
                               "ppt/presentation.xml": empty.encode()}))
    many = unpack(pptx.export_pptx(deck([{"elements": []}]), lookup))
    ids = "".join('<p:sldId id="%d" r:id="rId%d"/>' % (256 + number, number + 2) for number in range(201))
    links = "".join('<Relationship Id="rId%d" Type="%s" Target="slides/slide1.xml"/>' % (number + 2, R_SLIDE) for number in range(201))
    many["ppt/presentation.xml"] = re.sub(r"<p:sldIdLst>.*?</p:sldIdLst>", "<p:sldIdLst>" + ids + "</p:sldIdLst>", many["ppt/presentation.xml"].decode()).encode()
    many["ppt/_rels/presentation.xml.rels"] = many["ppt/_rels/presentation.xml.rels"].decode().replace("</Relationships>", links + "</Relationships>").encode()
    with pytest.raises(ValueError, match="201 slides"):
        pptx.import_pptx(pack(many))


def test_import_keeps_its_limits_and_reports_them():
    text = element("text", style=TEXT_STYLE, runs=[text_run("word ") for _ in range(100)])  # 600 characters in 200 runs: one box
    result = pptx.import_pptx(pptx.export_pptx(deck([{"elements": [text]}]), lookup))
    assert len(result["slides"][0]["elements"]) == 1 and result["warnings"] == []
    one_shape = element("shape", shape="rect", fill="#112233", stroke=None)
    parts = unpack(pptx.export_pptx(deck([{"elements": [one_shape]}]), lookup))
    slide = parts["ppt/slides/slide1.xml"].decode()
    shape = re.search(r"<p:sp>.*?</p:sp>", slide).group(0)
    crowded = dict(parts)
    crowded["ppt/slides/slide1.xml"] = slide.replace(shape, shape * 205).encode()
    result = pptx.import_pptx(pack(crowded))
    assert len(result["slides"][0]["elements"]) == 200
    assert [(item["code"], item["slide_index"]) for item in result["warnings"]] == [("element_limit_skipped", 0)]


def test_late_visibility_changes_are_listed_even_when_other_warnings_fill_the_preview(tmp_path):
    slides_store = importlib.import_module(PACKAGE + ".store")
    files = importlib.import_module(PACKAGE + ".files")
    shape = element("shape", shape="rect", fill="#112233", stroke=None)
    picture = element("image", media_id="m_000000000001", fit="fill")
    slides = [{"elements": [shape]}] * 126 + [{"elements": []}, {"elements": [picture]}]
    parts = unpack(pptx.export_pptx(deck(slides), media(png()).get))
    for number in range(1, 127):
        path = f"ppt/slides/slide{number}.xml"
        # Four distinct losses per slide: flip, shape, fill and transition.
        parts[path] = (parts[path].replace(b'<p:spPr><a:xfrm>', b'<p:spPr><a:xfrm flipH="1">', 1)
                       .replace(b'prst="rect"', b'prst="roundRect"', 1)
                       .replace(b'<a:solidFill><a:srgbClr val="112233"/></a:solidFill>', b'<a:gradFill/>', 1)
                       .replace(b'</p:sld>', b'<p:transition/></p:sld>'))
    for number, flag in ((127, b'0'), (128, b'false')):
        path = f"ppt/slides/slide{number}.xml"
        parts[path] = parts[path].replace(b'<p:sld ', b'<p:sld show="' + flag + b'" ', 1)
    path = "ppt/slides/slide128.xml"
    parts[path] = parts[path].replace(b'<a:blip r:embed="rId1"/>',
        b'<a:blip r:embed="rId1"><a:alphaModFix amt="0"/></a:blip>', 1)
    result = pptx.import_pptx(pack(parts))
    assert len(result["slides"]) == 128
    assert [(warning["slide_index"], warning["code"]) for warning in result["warnings"][:3]] == [
        (126, "hidden_slide_imported"), (127, "hidden_slide_imported"), (127, "picture_effects_dropped")]
    assert len(result["warnings"]) == 504
    assert result["warnings"][-1]["code"] == "warning_limit_reached"
    store = slides_store.Store(tmp_path)
    import_id = store.save_import(result)
    saved = store.load_import(import_id)
    page = files.preview_page(import_id, saved, None)
    assert page["warnings"][:3] == result["warnings"][:3]
    assert not page["complete"] and len(page["warnings"]) < len(result["warnings"])


# ------------------------------------------------------------------ an independent reader


def independent_fixture():
    slides = [{"id": "s_1", "background": "#102030", "guard": [], "elements": [
        element("text", x=96, y=54, w=640, h=80, style={**TEXT_STYLE, "size": 40, "align": "center", "valign": "middle"},
                runs=[text_run("Line "), text_run("two", bold=True, color="#FF0000", size=64), text_run("\nStill editable")]),
        element("image", x=800, y=100, w=400, h=100, media_id="m_000000000001", fit="contain"),
        element("shape", shape="ellipse", fill="#112233", stroke="#ABCDEF", stroke_width=3)]},
        {"elements": [element("image", media_id="m_000000000002", fit="cover")]}]
    return pptx.export_pptx(deck(slides), media(png(40, 20), JPEG).get)


def test_python_pptx_reads_what_was_written():
    """A second implementation reads an editable deck. It is optional, not the ZIP/structure oracle."""
    pptx_library = pytest.importorskip("pptx", reason="python-pptx is not installed on this machine")
    presentation = pptx_library.Presentation(io.BytesIO(independent_fixture()))
    assert (presentation.slide_width, presentation.slide_height) == (12192000, 6858000)  # 1920 x 1080 px at 6350 EMU
    master = presentation.slide_master
    assert str(master.background.fill.fore_color.rgb) == "FAFAFA"
    assert master.slide_layouts[0].slide_master is master
    assert len(presentation.slides) == 2 and all(slide.slide_layout is master.slide_layouts[0] for slide in presentation.slides)
    assert str(presentation.slides[0].background.fill.fore_color.rgb) == "102030"
    shapes = presentation.slides[0].shapes
    assert [shape.shape_type for shape in shapes] == [pptx_library.enum.shapes.MSO_SHAPE_TYPE.TEXT_BOX,
                                                     pptx_library.enum.shapes.MSO_SHAPE_TYPE.PICTURE,
                                                     pptx_library.enum.shapes.MSO_SHAPE_TYPE.AUTO_SHAPE]
    text, picture, shape = shapes
    assert (text.left, text.top, text.width, text.height) == (609600, 342900, 4064000, 508000)
    runs = text.text_frame.paragraphs[0].runs
    assert [run.text for run in runs] == ["Line ", "two", "Still editable"] and [run.font.size.pt for run in runs] == [20, 32, 20]
    assert text.text == "Line two\vStill editable" and text.text_frame.margin_left == text.text_frame.margin_top == 0
    assert runs[1].font.bold is True and str(runs[1].font.color.rgb) == "FF0000"
    assert (picture.left, picture.top, picture.width, picture.height) == (5715000, 635000, 1270000, 635000)  # 200×100 centred in the 400×100 box
    assert picture.image.size == (40, 20) and presentation.slides[1].shapes[0].image.size == (16, 8)
    assert (shape.left, shape.top, shape.width, shape.height) == (63500, 127000, 1905000, 762000)
    assert str(shape.fill.fore_color.rgb) == "112233" and shape.line.width.pt == 1.5
    runs[1].text = "changed"
    edited = io.BytesIO()
    presentation.save(edited)
    assert pptx.import_pptx(edited.getvalue())["slides"][0]["elements"][0]["runs"][1]["text"] == "changed"


def test_python_pptx_input_reports_notes_chart_and_reused_media():
    library = pytest.importorskip("pptx", reason="python-pptx is not installed on this machine")
    from pptx.chart.data import ChartData
    from pptx.enum.chart import XL_CHART_TYPE
    from pptx.util import Inches

    source = library.Presentation()
    chart_data = ChartData()
    chart_data.categories = ["A", "B"]
    chart_data.add_series("Count", (1, 2))
    for _ in range(2):
        slide = source.slides.add_slide(source.slide_layouts[6])
        slide.shapes.add_picture(io.BytesIO(png()), Inches(1), Inches(2))
    slide.notes_slide.notes_text_frame.text = "Speaker notes go here."
    slide.shapes.add_chart(XL_CHART_TYPE.COLUMN_CLUSTERED, Inches(1), Inches(3), Inches(4), Inches(2), chart_data)
    buffer = io.BytesIO()
    source.save(buffer)
    loaded = pptx.import_pptx(buffer.getvalue())
    assert [(row["slide_index"], row["code"]) for row in loaded["warnings"]] == [(1, "notes_dropped"), (1, "chart_skipped")]
    assert [len(slide["elements"]) for slide in loaded["slides"]] == [1, 1]
    assert loaded["slides"][0]["elements"][0]["media"] == loaded["slides"][1]["elements"][0]["media"] == png()
