#!/usr/bin/env python3
"""Build a PDF from plain or lightly structured text.

Supported light markup: ``#``/``##``/``###`` headings, blank-line separated
paragraphs, ``- ``/``* `` bullets, ``1. `` numbered items, ``---`` rule, pipe
tables with a ``|---|---|`` row under the header, plus inline ``**bold**`` and
``*italic*``. Every font in the PDF is embedded and the bundled one has
Cyrillic, so the page looks the same on a device without that font.
"""

from __future__ import annotations

import argparse
import html
import re
import sys
from itertools import accumulate

import pdf_common as common
import pdf_markup as markup

# Type size and side padding of table cells; the first pair that leaves every word and number in one piece is used.
CELL_STEPS = ((9.5, 6), (9, 5), (8.5, 4), (8, 3), (7.5, 2.5), (7, 2.5))
# In characters. Only something longer than a word gets, such as a link or a hash, may be cut at the end of a line,
# and its column always has room for a piece of the second length.
LONGEST_WORD, SHORTEST_PIECE = 30, 10
# Words end at a space. Chinese and Japanese have none, there a line may end after any character.
WORD_RE = re.compile("[^ \n\u2e80-\u9fff\uf900-\ufaff\uff00-\uffef]+|[^ \n]")
FRAME_PADDING = 6  # what reportlab leaves free on each side of the text column


class JsonArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        common.fail(message, hint=self.format_usage().strip())


def to_xml(runs: list[markup.Run], swaps: dict[int, str] | None = None) -> str:
    """Escape text for reportlab and put its tags around bold and italic runs."""
    parts = []
    for text, bold, italic in runs:
        part = html.escape(text.translate(swaps or {}), quote=False).replace("\n", "<br/>")
        part = f"<i>{part}</i>" if italic else part
        parts.append(f"<b>{part}</b>" if bold else part)
    return "".join(parts)


def share(least: list[float], wanted: list[float], available: float) -> list[float]:
    """Column widths that fit into *available*: the widest columns give way first, none below its *least*."""
    low, high = 0.0, available
    for _ in range(40):
        limit = (low + high) / 2
        if sum(min(max(limit, a), b) for a, b in zip(least, wanted)) > available:
            high = limit
        else:
            low = limit
    return [min(max(low, a), b) for a, b in zip(least, wanted)]


def measure(cell: list[markup.Run], swaps: dict[int, str], fonts: dict[bool, str]) -> tuple[float, float, float]:
    """Widths of a cell in type of size 1: its longest line, its longest word, and the least it can do with."""
    from reportlab.pdfbase.pdfmetrics import stringWidth

    chars = [(char, fonts[run.bold]) for run in cell for char in run.text.translate(swaps)]
    text = "".join(char for char, _ in chars)
    ends = [0.0, *accumulate(stringWidth(char, font, 1) for char, font in chars)]

    def width(match: re.Match) -> float:
        return ends[match.end()] - ends[match.start()]

    words = [(width(word), len(word[0])) for word in WORD_RE.finditer(text)]
    return (max(width(line) for line in re.finditer("[^\n]+", text)),
            max(wide for wide, _ in words),
            max(wide if long <= LONGEST_WORD else wide * SHORTEST_PIECE / long for wide, long in words))


def build_table(block: markup.Block, styles, swaps: dict[int, str], width: float, height: float):
    """A table inside the text column (*width* by *height*): cells wrap, long tables and rows go on overleaf."""
    from reportlab.lib.colors import HexColor
    from reportlab.lib.enums import TA_CENTER, TA_LEFT, TA_RIGHT
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.platypus import Paragraph, Table, TableStyle

    # An empty cell gets a space, so that a row left blank to be filled in by hand keeps its height.
    cells = [[cell or [markup.Run("\u00a0")] for cell in row] for row in block.rows]
    fonts = {False: styles["PdfBody"].fontName, True: styles["PdfTitle"].fontName}
    columns = [[measure(cell, swaps, fonts) for cell in column] for column in zip(*cells)]
    needs = [[max(widths) for widths in zip(*column)] for column in columns]
    for size, padding in CELL_STEPS:
        edges = 2 * padding + 0.5  # half a point against rounding
        lines, words, least = ([need * size + edges for need in kind] for kind in zip(*needs))
        if sum(least) <= width:
            break
    else:
        fitting = sum(total <= width for total in accumulate(least))
        common.fail(
            f"line {block.line}: this table is too wide for the page, its {len(least)} columns do not fit side by side "
            "even in the smallest type",
            hint=f"split it into narrower tables of at most {fitting} columns, the first column repeated in each",
            status="table_error", line=block.line, row=" | ".join(plain(cell) for cell in block.rows[0])[:200],
        )
    widths = share(words if sum(words) <= width else least, lines, width)

    codes = {"left": TA_LEFT, "center": TA_CENTER, "right": TA_RIGHT}
    looks = [ParagraphStyle("PdfCell", parent=styles["PdfBody"], fontSize=size, leading=size * 1.37,
                            spaceAfter=0, alignment=codes[align]) for align in block.align]
    rows = [[Paragraph(to_xml(cell, swaps), look) for cell, look in zip(row, looks)] for row in cells]
    header_height = max(cell.wrap(column - edges, height)[1] for cell, column in zip(rows[0], widths))
    # A header that fills half a page would leave no room for the rows if every page repeated it.
    table = Table(rows, colWidths=widths, repeatRows=int(header_height < height / 2), splitInRow=1,
                  hAlign="LEFT", spaceBefore=4, spaceAfter=10)
    everything = (0, 0), (-1, -1)
    table.setStyle(TableStyle([
        ("FONTNAME", *everything, styles["PdfBody"].fontName),  # or reportlab names Helvetica for every cell
        ("VALIGN", *everything, "TOP"),
        ("LEFTPADDING", *everything, padding), ("RIGHTPADDING", *everything, padding),
        ("TOPPADDING", *everything, 4), ("BOTTOMPADDING", *everything, 5),
        ("LINEBELOW", *everything, 0.4, HexColor("#CBD2D9")),
        ("LINEBELOW", (0, 0), (-1, 0), 0.8, HexColor("#8A94A0")),
        ("BACKGROUND", (0, 0), (-1, 0), HexColor("#EEF1F4")),
    ]))
    return table


def build_story(blocks: list[markup.Block], styles, swaps: dict[int, str], width: float, height: float) -> list:
    from reportlab.platypus import HRFlowable, Paragraph, Spacer

    story = []
    for block in blocks:
        if block.kind == "table":
            story.append(build_table(block, styles, swaps, width, height))
        elif block.kind == "rule":
            story += [Spacer(1, 6), HRFlowable(width="100%", thickness=0.6, color="#999999"), Spacer(1, 6)]
        else:
            name = {"title": "PdfTitle", "heading": f"PdfH{min(block.level, 3)}", "text": "PdfBody",
                    "item": "PdfBullet" if block.marker == "\u2022" else "PdfNumbered"}[block.kind]
            story.append(Paragraph(to_xml(block.runs, swaps), styles[name], bulletText=block.marker or None))
            if block.kind == "title":
                story.append(Spacer(1, 10))
    return story


def make_styles(font_name: str, bold_name: str):
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet

    styles = getSampleStyleSheet()
    styles.add(ParagraphStyle(name="PdfTitle", fontName=bold_name, fontSize=19,
                              leading=24, spaceAfter=8))
    styles.add(ParagraphStyle(name="PdfH1", fontName=bold_name, fontSize=16,
                              leading=21, spaceBefore=12, spaceAfter=6))
    styles.add(ParagraphStyle(name="PdfH2", fontName=bold_name, fontSize=13.5,
                              leading=18, spaceBefore=10, spaceAfter=5))
    styles.add(ParagraphStyle(name="PdfH3", fontName=bold_name, fontSize=11.5,
                              leading=16, spaceBefore=8, spaceAfter=4))
    styles.add(ParagraphStyle(name="PdfBody", fontName=font_name, fontSize=10.5,
                              leading=15, spaceAfter=6))
    # reportlab draws list markers in Helvetica unless told otherwise, and does not embed it.
    styles.add(ParagraphStyle(name="PdfBullet", fontName=font_name, fontSize=10.5,
                              leading=15, leftIndent=16, bulletIndent=4, spaceAfter=3,
                              bulletFontName=font_name, bulletFontSize=10.5))
    # Wide enough for two digits, so that wrapped lines and all items of a list start at one edge.
    styles.add(ParagraphStyle(name="PdfNumbered", parent=styles["PdfBullet"], leftIndent=26))
    return styles


def register_fonts(faces: dict) -> tuple[str, str]:
    from reportlab.pdfbase import pdfmetrics

    for face in faces.values():
        pdfmetrics.registerFont(face)
    font_name, bold_name = faces[False].fontName, faces[True].fontName
    pdfmetrics.registerFontFamily(font_name, normal=font_name, bold=bold_name,
                                  italic=font_name, boldItalic=bold_name)
    return font_name, bold_name


def plain(runs: list[markup.Run]) -> str:
    return " ".join("".join(run.text for run in runs).split())


def build_pdf(raw: str, title_text: str, font_path: str, page_size: str, out_path) -> dict:
    """Lay the text out and write the file; returns what the agent gets to know about it."""
    from reportlab.lib.pagesizes import A4, letter
    from reportlab.lib.units import mm
    from reportlab.platypus import SimpleDocTemplate

    blocks = markup.parse_blocks(raw)
    if not blocks:
        common.fail("nothing to render: the input text is empty")
    title = markup.parse_inline(markup.clean(title_text).replace("\n", " ").strip(), bold=True)
    if title:
        heading = next((block for block in blocks if block.level == 1), None)
        if heading and plain(heading.runs) == plain(title):
            blocks.remove(heading)  # the text brings its own title along: print it once
        blocks.insert(0, markup.Block("title", title))

    drawn = [run for block in blocks for run in block.drawn()]
    needed = {bold: set("".join(run.text for run in drawn if run.bold == bold)) - {"\n"}
              for bold in (False, True)}
    font = common.choose_font(needed, font_path)
    font_name, bold_name = register_fonts(font.faces)

    doc = SimpleDocTemplate(
        str(out_path),
        pagesize=A4 if page_size == "a4" else letter,
        title=plain(title) or out_path.stem,
        leftMargin=20 * mm, rightMargin=20 * mm,
        topMargin=18 * mm, bottomMargin=18 * mm,
        initialFontName=font_name,  # or every page starts by naming Helvetica
    )
    doc.build(build_story(blocks, make_styles(font_name, bold_name), str.maketrans(font.swaps),
                          doc.width - 2 * FRAME_PADDING, doc.height - 2 * FRAME_PADDING))

    result = {
        "status": "ok",
        "file": str(out_path),
        "name": out_path.name,
        "pages": getattr(doc, "page", 0),
        "bytes": out_path.stat().st_size,
        "font": str(font.regular),
        "bold_font": str(font.bold) if font.bold else None,
        "font_source": font.source,
    }
    if font.swaps:
        result["substitutions"] = [
            {"from": sign, "to": lookalike, "count": sum(run.text.count(sign) for run in drawn)}
            for sign, lookalike in font.swaps.items()
        ]
    return result


def run(argv: list[str]) -> int:
    parser = JsonArgumentParser(description="Build a PDF from text.")
    parser.add_argument("--out", required=True,
                        help="output PDF file name, created under the skill "
                             "state dir outputs/")
    parser.add_argument("--in", dest="src", default="", help="text/markdown source file")
    parser.add_argument("--text", default="", help="inline text (alternative to --in)")
    parser.add_argument("--title", default="", help="document title rendered on the first page")
    parser.add_argument("--font", default="",
                        help="TrueType font file supplied by the user; the bundled font needs no option")
    parser.add_argument("--page-size", default="a4", choices=["a4", "letter"])
    args = parser.parse_args(argv)

    if bool(args.src.strip()) == bool(args.text.strip()):
        common.fail("provide exactly one of --in <file> or --text <string>")

    if args.src.strip():
        source = common.resolve_path(args.src, must_exist=True)
        try:
            raw = source.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            common.fail(f"cannot read source text: {exc}")
    else:
        raw = args.text

    out_path = common.resolve_output_path(args.out, ".pdf")
    common.require("reportlab", "reportlab")
    common.emit(build_pdf(raw, args.title, args.font, args.page_size, out_path))
    return 0


def main(argv: list[str]) -> int:
    try:
        return run(argv)
    except Exception as exc:  # noqa: BLE001 — the agent reads JSON, so no failure ends in a traceback
        common.fail(f"failed to build PDF: {type(exc).__name__}: {exc}")


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
