"""Turn light Markdown into blocks for make_pdf.py: headings, text, list items, rules and tables.

Only the text is decided here: what is bold, where a cell ends, which line is malformed.
Fonts and layout are make_pdf.py's business.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from typing import NamedTuple

import pdf_common as common

# Nothing a reader can see: control codes, soft hyphen, joiners, direction marks, variation selectors, byte order mark.
_INVISIBLE_RE = re.compile(
    "[\x00-\x08\x0e-\x1b\x7f-\x84\x86-\x9f\u00ad\u034f\u061c\u180b-\u180f\u200b-\u200f\u202a-\u202e"
    "\u2060-\u206f\ufe00-\ufe0f\ufeff\U000e0000-\U000e0fff]"
)
# Markers must touch the text they enclose, so "5 * 3 * 2" keeps its signs. A single asterisk right after a letter or
# digit is a sign too: 120*60*75 would otherwise lose both, because italics are not visible in this font.
_EMPHASIS_RE = re.compile(r"""
      (?<!\*) \*{3} (?=[^\s*])          (?P<both>.+?   (?<=[^\s*]))             \*{3} (?!\*)
    | (?<!\*) \*{2} (?=[^\s*])          (?P<bold>.+?   (?<=[^\s*]) \*??)        \*{2} (?!\*)
    | (?<![\w*]) \* (?=(?:\*\*)?[^\s*]) (?P<italic>.+? (?<=[^\s*]) (?:\*\*)??) \*    (?!\*)
    """, re.DOTALL | re.VERBOSE)
_GROUPED_NUMBER_RE = re.compile(r"(?<!\w)\d{1,3}(?:[ \u00a0]\d{3})+(?!\d)")  # 1 250 000
LONGEST_WORD = 30  # In characters. Only something longer, such as a link or a hash, may be cut at the end of a line.
_ORDERED_RE = re.compile(r"^(\d+)[.)]\s+(.*)$")
_DELIMITER_RE = re.compile(r":?-+:?")
_BREAK_RE = re.compile(r"<br\s*/?>", re.IGNORECASE)


class Run(NamedTuple):
    """A stretch of text in one weight; a line break inside a table cell is a newline."""

    text: str
    bold: bool = False
    italic: bool = False


@dataclass
class Block:
    kind: str  # "heading", "text", "item", "rule" or "table"
    runs: list[Run] = field(default_factory=list)
    level: int = 0  # of a heading
    marker: str = ""  # of a list item
    align: list[str] = field(default_factory=list)  # per table column: left, center or right
    rows: list[list[list[Run]]] = field(default_factory=list)  # of a table, header first; a cell is a list of runs
    line: int = 0  # where a table starts in the source

    def drawn(self) -> list[Run]:
        """Everything of this block that ends up on the page."""
        return [Run(self.marker), *self.runs, *(run for row in self.rows for cell in row for run in cell)]


def clean(text: str) -> str:
    """Drop what cannot be seen, compose letters (NFC), and leave two kinds of space: breaking and no-break.

    The groups of a number such as 1 250 000 get the second kind, or a line break would make two numbers of it. A row
    of digits longer than any word keeps its spaces: joined, it could be cut inside a group.
    """
    text = _INVISIBLE_RE.sub("", text.replace("\r\n", "\n").replace("\r", "\n"))
    text = re.sub("[\u2007\u202f]", "\u00a0", unicodedata.normalize("NFC", text))
    text = re.sub("[^\\S\n\u00a0]", " ", text)
    return _GROUPED_NUMBER_RE.sub(
        lambda number: number[0].replace(" ", "\u00a0") if len(number[0]) <= LONGEST_WORD else number[0], text)


def parse_inline(text: str, bold: bool = False, italic: bool = False) -> list[Run]:
    """Split text at ``*italic*``, ``**bold**`` and ``***both***``; asterisks that mark nothing stay in the text."""
    runs, end = [], 0
    for match in _EMPHASIS_RE.finditer(text):
        kind = match.lastgroup
        runs.append(Run(text[end:match.start()], bold, italic))
        runs += parse_inline(match[kind], bold or kind != "italic", italic or kind != "bold")
        end = match.end()
    runs.append(Run(text[end:], bold, italic))
    return [run for run in runs if run.text]


def split_row(line: str) -> list[str]:
    """Cells of a table row; none when the line has no pipe of its own. ``\\|`` is a pipe inside a cell."""
    cells = [""]
    for token in re.findall(r"\\.|[^\\|]+|.", line.strip()):
        if token == "|":
            cells.append("")
        else:
            cells[-1] += "|" if token == r"\|" else token
    if len(cells) == 1:
        return []
    return [cell.strip() for cell in cells[cells[0] == "":len(cells) - (cells[-1] == "")]]


def _parse_table(lines: list[str], start: int) -> tuple[Block, int] | None:
    """The table whose header is line *start* and the index after it, if a matching delimiter row follows."""
    header = split_row(lines[start])
    marks = split_row(lines[start + 1]) if header and start + 1 < len(lines) else []
    if not marks or not all(_DELIMITER_RE.fullmatch(mark) for mark in marks):
        return None
    if len(marks) != len(header):
        common.fail(
            f"line {start + 2}: the row under the table header has {len(marks)} cells, the header has {len(header)}",
            hint="give the |---| row exactly as many cells as the header", status="table_error", line=start + 2,
            row=lines[start + 1].strip()[:200],
        )

    rows, index = [header], start + 2
    while index < len(lines) and (cells := split_row(lines[index])):
        if len(cells) > len(header):
            common.fail(
                f"line {index + 1}: this table row has {len(cells)} cells, its header has {len(header)}",
                hint="give every row at most as many cells as the header; write a pipe inside a cell as \\|",
                status="table_error", line=index + 1, row=lines[index].strip()[:200],
            )
        rows.append(cells + [""] * (len(header) - len(cells)))
        index += 1
    align = [("center" if mark[0] == ":" else "right") if mark[-1] == ":" else "left" for mark in marks]
    parsed = [[parse_inline(_BREAK_RE.sub("\n", cell).strip(), bold=number == 0) for cell in row]
              for number, row in enumerate(rows)]
    return Block("table", align=align, rows=parsed, line=start + 1), index


def parse_blocks(raw: str) -> list[Block]:
    """Read the text line by line; tables come first, because their rows may look like headings or list items."""
    lines = clean(raw).split("\n")
    blocks: list[Block] = []
    paragraph: list[str] = []
    index = 0

    def flush_paragraph() -> None:
        if paragraph:
            blocks.append(Block("text", parse_inline(" ".join(paragraph))))
            paragraph.clear()

    while index < len(lines):
        table = _parse_table(lines, index)
        if table:
            flush_paragraph()
            block, index = table
            blocks.append(block)
            continue
        stripped = lines[index].strip()
        index += 1
        ordered = _ORDERED_RE.match(stripped)
        if not stripped:
            flush_paragraph()
        elif set(stripped) <= {"-", "_", "*"} and len(stripped) >= 3:
            flush_paragraph()
            blocks.append(Block("rule"))
        elif stripped.startswith("#"):
            flush_paragraph()
            text = stripped.lstrip("#")
            blocks.append(Block("heading", parse_inline(text.strip(), bold=True), level=len(stripped) - len(text)))
        elif stripped[:2] in ("- ", "* "):
            flush_paragraph()
            blocks.append(Block("item", parse_inline(stripped[2:].strip()), marker="\u2022"))
        elif ordered:
            flush_paragraph()
            blocks.append(Block("item", parse_inline(ordered.group(2).strip()), marker=ordered.group(1) + "."))
        else:
            paragraph.append(stripped)
    flush_paragraph()
    return blocks
