"""Bot API rich messages: the plain text their quotes count in, its links, media and layout, within Telegram's limits.

TextQuote.position of a quote from a rich message counts UTF-16 code units in one text: the plain texts of all
quotable texts of the message, in their order (ReplyParameters.quote_rich_texts), joined by line feeds. That text is
an article's event text, so a quote can be found in it, and its words are the ones the chat shows: never a link's
destination, generated formatting or a draft's thinking. A link with visible words is a text_link entity over them.
The layout points at headings, lists, tables, quotes and media in those lines. Table rows and checkbox states
that do not fit are described separately, as are maps, buttons, unknown types and unread content.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Iterable, Iterator, List, Mapping, NamedTuple, Optional, Sequence, Set, Tuple

# Bot API rich message limits: nesting levels of formatting and blocks; blocks, counting list items and table rows;
# media; characters of the text, custom emoji alternative text and formula source included; columns of a table.
_MAX_LEVELS = 16
_MAX_BLOCKS = 500
_MAX_MEDIA = 50
_MAX_CHARS = 32768
_MAX_COLUMNS = 20
# Not Telegram's: bounds reading input beyond the limits above. Content within them needs fewer parts (blocks, rows,
# cells, items, buttons, photo sizes, nodes, arrays and strings): each character and each cell a table can have under
# its own chain of formatting at full depth, every level of it an array as well.
_MAX_PARTS = 2 * _MAX_LEVELS * (_MAX_CHARS + _MAX_BLOCKS * _MAX_COLUMNS)
# The layout is one non_text description, under events._NON_TEXT_CHARS (4000) so nothing is cut from its end. A
# container describes its children within its share; one nested in it has half of that. Tables and checkboxes can
# spill into separate descriptions without splitting rows or states. Those share the same per-description limit.
_DESCRIPTION_CHARS = 3800
_LAYOUT = "article layout (Ln is line n of the text): "
_APART = "article tables the layout leaves out (Ln is line n of the text): "
_CHECKBOXES_APART = "article checkboxes the layout leaves out (Ln is line n of the text): "
_LAYOUT_CHARS = _DESCRIPTION_CHARS - len(_LAYOUT)
_APART_CHARS = _DESCRIPTION_CHARS - len(_APART)
_MIN_SHARE = 300
# RichText nodes whose plain text is the plain text of their own text (Telegram's RichText::get_quote_text).
_WORDS = frozenset({
    "bold", "italic", "underline", "strikethrough", "spoiler", "subscript", "superscript", "marked", "code",
    "date_time", "email_address", "phone_number", "bank_card_number", "ton_address", "hashtag", "cashtag",
    "bot_command", "anchor_link", "reference", "reference_link", "url", "mention", "text_mention",
})
_MEDIA = {
    "photo": ("photo", "photo"), "video": ("video", "video"), "animation": ("animation", "animation"),
    "audio": ("audio", "audio"), "voice_note": ("voice", "voice_note"), "document": ("document", "document"),
}
_LEAVES = {"heading": "heading", "pre": "code", "footer": "footer", "mathematical_expression": "formula"}
_QUOTES = {"blockquote": "quote", "expandable_blockquote": "expandable quote", "pullquote": "pull quote"}


@dataclass(frozen=True)
class RichMessageContent:
    """A Telegram rich message as read here."""

    text: str  # its quotable texts joined by line feeds, exactly: what TextQuote.position counts in
    entities: Tuple[Dict[str, Any], ...]  # text_link entities over ``text``, in UTF-16 code units
    media_specs: Tuple[Tuple[str, Any], ...]  # (attachment kind, Bot API file object), within the media limit
    layout: str  # what the lines of ``text`` are and where media sit; empty when it is plain paragraphs
    tables_apart: Tuple[str, ...]  # rows of tables the main layout cannot fit
    non_text: Tuple[Tuple[str, str], ...]  # (kind, description): maps, buttons, omitted checkboxes, unread parts
    mentions: Tuple[Tuple[int, int, str], ...]  # UTF-16 offset, length, and target (decimal id or @username)
    incomplete: bool  # no reliable position in the full article if some text may be missing


class _Item(NamedTuple):
    """One layout description and the lines it covers (0 when none)."""

    text: str
    first: int = 0
    last: int = 0
    tables: range = range(0)  # the tables read in it (indexes in _Reader.tables)
    checkboxes: range = range(0)  # the checkboxes read in it (indexes in _Reader.checkboxes)


class _Row(NamedTuple):
    number: int
    text: str  # each cell's lines and notes
    width: int
    header: bool  # every cell a header
    uniform: bool  # every cell one line of text without span, all of them headers or none
    first: int
    last: int


class _Text:
    """One quotable text as it is built: pieces, UTF-16 size, line feeds, and what its visible words name."""

    def __init__(self, room: int) -> None:
        self.room = room  # characters it may still take
        self.over = False  # a piece would have passed the room: not taken, nothing more is read
        self.partial = False  # unread inline content, even if some words could be taken
        self.pieces: List[str] = []
        self.size = 0
        self.feeds = 0
        self.links: List[Tuple[int, int, str]] = []
        self.mentions: List[Tuple[int, int, str]] = []
        self.buttons: List[Tuple[int, str]] = []  # (line feeds before the button, its description)

    def add(self, piece: str) -> None:
        if len(piece) > self.room:  # measured before it is encoded or kept
            self.over = True
            return
        self.room -= len(piece)
        self.pieces.append(piece)
        self.size += _utf16(piece)
        self.feeds += piece.count("\n")


class _Reader:
    """One reading of rich content in Telegram's quote order, bounded by its limits."""

    def __init__(self) -> None:
        self.parts: List[str] = []
        self.lines = 0
        self.size = 0  # UTF-16 code units of the text so far
        self.chars = 0  # characters of the parts; the line feeds between them are no message text
        self.entities: List[Dict[str, Any]] = []
        self.media: List[Tuple[str, Any]] = []
        self.described: List[Tuple[str, str]] = []
        self.buttons: List[str] = []
        self.tables: List[Tuple[str, ...]] = []  # the complete descriptions of each table, in reading order
        self.lost: Set[int] = set()  # tables whose rows are needed outside the main layout
        self.checkboxes: List[str] = []
        self.lost_checkboxes: Set[int] = set()
        self.mentions: List[Tuple[int, int, str]] = []
        self.unknown: Dict[str, None] = {}
        self.blocks = self.seen = self.malformed = 0
        self.stopped = ""  # why reading ended before the end of the message
        self.notes: List[str] = []

    # Text

    def quotable(self, node: Any, level: int) -> Optional[Tuple[int, int]]:
        """Add one quotable text unless it is empty, as Telegram joins only texts with words: the lines it takes."""
        if node is None or self.stopped:
            return None
        return self._commit_text(self._read_text(node, level, _MAX_CHARS - self.chars))

    def _read_text(self, node: Any, level: int, room: int = _MAX_CHARS) -> _Text:
        out = _Text(room)
        self.plain(node, level, out)
        if out.over:
            self.stopped = f"more than {_MAX_CHARS} characters"
        return out

    def _commit_text(self, out: _Text) -> Optional[Tuple[int, int]]:
        text = "".join(out.pieces)
        if not text or self.stopped:
            return None
        offset, first = (self.size + 1 if self.parts else 0), self.lines + 1
        self.parts.append(text)
        self.chars += len(text)
        self.size = offset + out.size
        self.lines += out.feeds + 1
        self.entities += [{"type": "text_link", "offset": offset + start, "length": length, "url": url}
                          for start, length, url in out.links]
        self.mentions.extend((offset + start, size, target) for start, size, target in out.mentions)
        self.buttons += [f"{button} in L{first + feeds}" for feeds, button in out.buttons]
        return first, self.lines

    def plain(self, node: Any, level: int, out: _Text) -> None:
        """Add a RichText's plain text to ``out``; an array is no nesting level."""
        for item in _flat(node):
            if out.over or not self._part():
                return
            if isinstance(item, str):
                out.add(item)
            elif not isinstance(item, list):
                self._inline(item, level + 1, out)

    def _inline(self, node: Any, level: int, out: _Text) -> None:
        kind = node.get("type") if isinstance(node, Mapping) else None
        if not isinstance(kind, str) or not kind:
            self.malformed += 1
            out.partial = True
        elif not self._enter(level):
            out.partial = True
            return
        elif kind == "custom_emoji":
            out.add(self._string(node.get("alternative_text")))
        elif kind == "mathematical_expression":
            out.add(self._string(node.get("expression")))
        elif kind == "button":
            button = node.get("button")
            if isinstance(button, Mapping):
                label = self._read_text(button.get("text"), level, out.room)
                if not self.stopped:
                    text = "".join(label.pieces)
                    if not label.partial:
                        out.buttons.append((out.feeds, _button(button, text)))
                    out.partial |= label.partial
                    out.add(text)
            else:
                self.malformed += 1
                out.partial = True
        elif kind in _WORDS or "text" in node:  # a newer type with words shows them, as Telegram's default does
            start = out.size
            self.plain(node.get("text"), level, out)
            if out.size > start:  # a target behind no visible words is no link and no mention
                self._names(kind, node, start, out)
        elif kind != "anchor":
            self.unknown[kind] = None
            out.partial = True

    def _names(self, kind: str, node: Mapping[str, Any], start: int, out: _Text) -> None:
        if kind == "url":
            url = node.get("url")
            if isinstance(url, str) and url:
                out.links.append((start, out.size - start, url))
            elif url is not None and not isinstance(url, str):
                self.malformed += 1
        elif kind == "mention":
            username = node.get("username")
            if isinstance(username, str) and username.lstrip("@"):
                out.mentions.append((start, out.size - start, "@" + username.lstrip("@")))
        elif kind == "text_mention":
            user = node.get("user")
            user_id = user.get("id") if isinstance(user, Mapping) else None
            if type(user_id) is int and user_id > 0:
                out.mentions.append((start, out.size - start, str(user_id)))
            else:
                self.malformed += 1

    def _string(self, value: Any) -> str:
        if isinstance(value, str):
            return value
        if value is not None:
            self.malformed += 1
        return ""

    # Blocks

    def blocks_of(self, blocks: Any, level: int, share: int) -> List[_Item]:
        """Read a block array in order: the layout items of its blocks that are more than plain paragraphs."""
        if not isinstance(blocks, list):
            self.malformed += 1
            return []
        items = []
        for block in blocks:
            if self.stopped:
                break
            before, tables, boxes = self.lines, len(self.tables), len(self.checkboxes)
            text = self._block(block, level, share)
            if text:
                lines = (before + 1, self.lines) if self.lines > before else (0, 0)
                items.append(_Item(text, *lines, range(tables, len(self.tables)), range(boxes, len(self.checkboxes))))
        return items

    def _block(self, block: Any, level: int, share: int) -> Optional[str]:
        if not self._part():
            return None
        kind = block.get("type") if isinstance(block, Mapping) else None
        if not isinstance(kind, str) or not kind:
            self.malformed += 1
            return None
        if not self._enter(level) or not self._counted():
            return None
        before, inner, half = self.lines, level + 1, max(_MIN_SHARE, share // 2)
        if kind in ("paragraph", "anchor", "thinking"):  # thinking: a draft's placeholder, never message content
            if kind == "paragraph":
                self.quotable(block.get("text"), level)
            return None
        if kind in _LEAVES:
            source = block.get("text")
            if kind == "mathematical_expression":
                source = self._string(block.get("expression"))
            lines = self.quotable(source, level)
            return f"{_lines(*lines)} {_leaf(kind, block)}" if lines else None
        if kind == "divider":
            return f"divider {self._where()}"
        if kind == "list":
            parts = self._list(block.get("items"), inner, share)
            return self._container(before, "list", parts)
        if kind in _QUOTES:
            children: List[_Item] = []
            if kind == "pullquote" or (not isinstance(block.get("blocks"), list) and "text" in block):
                self.quotable(block.get("text"), level)  # a pull quote, or an expandable one before Bot API 10.5
            else:
                children = self.blocks_of(block.get("blocks"), inner, half)
            credit = self.quotable(block.get("credit"), level)
            parts = self.squeeze(children, share, "block") + ([f"credit {_lines(*credit)}"] if credit else [])
            return self._container(before, _QUOTES[kind], parts)
        if kind == "details":
            summary = self.quotable(block.get("summary"), level)
            children = self.blocks_of(block.get("blocks"), inner, half)
            parts = [f"summary {_lines(*summary)}"] if summary else []
            parts.append("open" if block.get("is_open") is True else "collapsed")
            return self._container(before, "details", parts + self.squeeze(children, share, "block"))
        if kind == "table":
            return self._table(block, level, share)
        if kind in ("collage", "slideshow"):
            children = self.blocks_of(block.get("blocks"), inner, half)
            parts = self.squeeze(children, share, "block") + self._caption(block.get("caption"), level)
            return self._container(before, kind, parts)
        if kind in _MEDIA:
            attachment, field = _MEDIA[kind]
            if not self._file(attachment, block.get(field)):
                if not self.stopped:
                    self.malformed += 1
                return None
            where, notes = self._where(), ["under a spoiler"] if block.get("has_spoiler") is True else []
            if len(self.media) < _MAX_MEDIA:
                self.media.append((attachment, block[field]))
            else:
                notes.append("not attached")
                self._note(f"more than {_MAX_MEDIA} media, so the later ones are not attached")
            return f"{kind.replace('_', ' ')} {where}" + _within(notes + self._caption(block.get("caption"), level))
        if kind == "map":
            where, zoom, spot = self._where(), block.get("zoom"), _spot(block.get("location"))
            if not spot:
                self.malformed += 1
            details = ([spot] if spot else []) + ([f"zoom {zoom}"] if type(zoom) is int else [])
            details += self._caption(block.get("caption"), level)
            self.described.append(("map", f"map {where}" + (f": {', '.join(details)}" if details else "")))
            return None
        if kind == "buttons":
            buttons = block.get("buttons")
            if not isinstance(buttons, list):
                self.malformed += 1
                return None
            where, labels = self._where(), []
            for button in buttons:
                if not self._part():
                    break
                if isinstance(button, Mapping):
                    label = self._read_text(button.get("text"), level)
                    if self.stopped:
                        break
                    if not label.partial:
                        labels.append(_button(button, "".join(label.pieces)))
                else:
                    self.malformed += 1
            if labels:
                self.described.append(("rich_message", f"buttons {where}: {'; '.join(labels)}"))
            return None
        self.described.append(
            ("other", f"Telegram rich message block {kind} {self._where()} (not described by this connector)"))
        return None

    def _list(self, items: Any, level: int, share: int) -> List[str]:
        if not isinstance(items, list):
            self.malformed += 1
            return []
        half, entries = max(_MIN_SHARE, share // 2), []
        for item in items:
            if not self._part():
                break
            if not isinstance(item, Mapping):
                self.malformed += 1
                continue
            if not self._counted():
                break
            start, tables, boxes = self.lines, len(self.tables), len(self.checkboxes)
            checkbox = ""
            if item.get("has_checkbox") is True:
                checkbox = "checked" if item.get("is_checked") is True else "unchecked"
                self.checkboxes.append("")  # number parent items before any checkboxes in their children
            children = self.blocks_of(item.get("blocks"), level, half)
            lines = (start + 1, self.lines) if self.lines > start else (0, 0)
            where = _lines(*lines) if lines[0] else "no text"
            if checkbox:
                anchor = where if lines[0] else self._where()
                self.checkboxes[boxes] = f"checkbox {boxes + 1}: {anchor} {checkbox}"
            text = " ".join(part for part in (_mark(item, checkbox), where) if part)
            entries.append(_Item(text + _within(self.squeeze(children, half, "block")), *lines,
                                 range(tables, len(self.tables)), range(boxes, len(self.checkboxes))))
        return self.squeeze(entries, share, "item")

    def _table(self, block: Mapping[str, Any], level: int, share: int) -> Optional[str]:
        rows = block.get("cells")
        if not isinstance(rows, list):
            self.malformed += 1
            return None
        before = self.lines
        caption = self.quotable(block.get("caption"), level)
        caption_parts = [f"caption {_lines(*caption)}"] if caption else []
        read, unread = self._rows(rows, level)
        entries = _runs(read)
        if unread <= len(rows):
            span = f"row {unread}" if unread == len(rows) else f"rows {unread}-{len(rows)}"
            entries.append(f"{span} not read")
        size = _count(len(rows), "row")
        name = f"table of {size}"
        text = self._container(before, name, caption_parts + entries)
        if not text:
            return None
        index = len(self.tables)
        if len(text) <= share:
            self.tables.append((text,))
            return text

        # Repeat the table identity and line range in every chunk, even for adjacent textless tables.
        name = f"table {index + 1} of {size}"
        head = (f"{_lines(before + 1, self.lines)} {name}" if self.lines > before else f"{name} {self._where()}")
        prefix = f"{head} (" + (f"{caption_parts[0]}; " if caption_parts else "")
        self.tables.append(tuple(prefix + page + ")" for page in _joined_chunks(entries, _APART_CHARS - len(prefix) - 1)))
        self.lost.add(index)
        return head + _within(caption_parts + ["rows described separately"])

    def _rows(self, rows: list, level: int) -> Tuple[List[_Row], int]:
        """Read rows in quote order and return the first unread row number (or one past the end)."""
        read = []
        for number, row in enumerate(rows, 1):
            if not self._part():
                return read, number
            if not isinstance(row, list):
                self.malformed += 1
                continue
            if not self._counted():
                return read, number
            start, cells, headers, one_line, columns = self.lines, [], 0, bool(row), 0
            for cell in row:
                if not self._part():
                    break
                span = cell.get("colspan") if isinstance(cell, Mapping) else None
                columns += span if type(span) is int and span > 1 else 1
                if columns > _MAX_COLUMNS:
                    self.stopped = f"more than {_MAX_COLUMNS} columns in a table"
                    break
                if not isinstance(cell, Mapping):
                    self.malformed += 1
                    cells.append(("?", []))
                    one_line = False
                    continue
                source = cell.get("text")
                words = self._read_text(source, level, _MAX_CHARS - self.chars) if source is not None else None
                if self.stopped:
                    break  # the unread cell is not an empty one
                lines = self._commit_text(words) if words is not None else None
                partial = words is not None and words.partial
                spans = [f"{span} columns"] if type(span) is int and span > 1 else []
                height = cell.get("rowspan")
                if type(height) is int and height > 1:
                    if height <= 0x7fff_ffff:  # Telegram integers are signed 32-bit
                        spans.append(f"{height} rows")
                    else:
                        self.malformed += 1
                        spans.append("invalid row span")
                headers += cell.get("is_header") is True
                one_line = one_line and bool(lines) and lines[0] == lines[1] and not (partial or spans)
                notes = ["header"] * (cell.get("is_header") is True) + spans
                if partial:
                    notes.append("text incomplete")
                cells.append((_lines(*lines) if lines else "?" if partial else "–", notes))
            header = not self.stopped and bool(cells) and headers == len(cells)
            label = f"row {number}{' header' if header else ''}"
            tokens = [base + _within([note for note in notes if not header or note != "header"], ", ")
                      for base, notes in cells]
            if self.stopped:
                tokens.append("remaining cells not read")
            lines = (start + 1, self.lines) if self.lines > start else (0, 0)
            read.append(_Row(number, f"{label}: {' | '.join(tokens) or 'no cells'}", len(cells), header,
                             not self.stopped and one_line and (header or not headers), *lines))
            if self.stopped:
                return read, number + 1
        return read, len(rows) + 1

    def _caption(self, caption: Any, level: int) -> List[str]:
        """A RichBlockCaption's text, then its credit."""
        if caption is None:
            return []
        if not isinstance(caption, Mapping):
            self.malformed += 1
            return []
        text, credit = self.quotable(caption.get("text"), level), self.quotable(caption.get("credit"), level)
        return ([f"caption {_lines(*text)}"] if text else []) + ([f"credit {_lines(*credit)}"] if credit else [])

    def _container(self, before: int, name: str, parts: List[str]) -> Optional[str]:
        if self.lines == before and not parts:
            return None  # nothing in it to show or point at
        place = f"{_lines(before + 1, self.lines)} {name}" if self.lines > before else f"{name} {self._where()}"
        return place + _within(parts)

    def _file(self, kind: str, item: Any) -> bool:
        """Whether a media block holds a file a bot can fetch (events reads photo sizes and files the same way)."""
        if kind != "photo":
            return isinstance(item, Mapping) and bool(item.get("file_id"))
        for size in item if isinstance(item, list) else ():
            if not self._part():
                return False
            if isinstance(size, Mapping) and size.get("file_id"):
                return True
        return False

    def squeeze(self, items: Sequence[_Item], limit: int, noun: str) -> List[str]:
        """Fit layout items from both ends; keep the tables and checkboxes in the omitted middle."""
        if sum(len(item.text) + 2 for item in items) <= limit:
            return [item.text for item in items]
        room, low, high, head, tail = limit - 80, 0, len(items) - 1, [], []
        while low <= high:
            at_head = len(head) < len(tail)
            item = items[low if at_head else high]
            text = item.text
            if len(text) + 2 > room:
                break
            room -= len(text) + 2
            if at_head:
                head.append(text)
                low += 1
            else:
                tail.append(text)
                high -= 1
        if low > high:
            return head + tail[::-1]
        skipped = items[low:high + 1]
        for item in skipped:
            self.lost.update(item.tables)
            self.lost_checkboxes.update(item.checkboxes)
        lines = [line for item in skipped for line in (item.first, item.last) if line]
        where = f" ({_lines(min(lines), max(lines))})" if lines else ""
        return head + [f"{_count(len(skipped), f'more {noun}')}{where} not described here"] + tail[::-1]

    # Limits

    def _part(self) -> bool:
        """Count one more part read (a block, row, cell, list item, button, photo size, rich text node, array or
        string); past _MAX_PARTS, reading ends."""
        if not self.stopped:
            self.seen += 1
            if self.seen > _MAX_PARTS:
                self.stopped = "too many parts to read"
        return not self.stopped

    def _enter(self, level: int) -> bool:
        """Whether content at this nesting level is read; deeper content is noted, not read."""
        if level <= _MAX_LEVELS:
            return True
        self._note(f"content nested deeper than {_MAX_LEVELS} levels is not shown")
        return False

    def _counted(self) -> bool:
        """Count a block, list item or table row; past the limit, reading ends."""
        self.blocks += 1
        if self.blocks > _MAX_BLOCKS:
            self.stopped = f"more than {_MAX_BLOCKS} blocks"
        return not self.stopped

    def _note(self, note: str) -> None:
        if note not in self.notes:
            self.notes.append(note)

    def _where(self) -> str:
        return f"after L{self.lines}" if self.lines else "at the start"

    def incomplete(self) -> str:
        """What was left unread, in plain words; empty when the whole message was read."""
        reasons = []
        if self.stopped:
            end = f"the text ends at L{self.lines}" if self.lines else "no text is shown"
            reasons.append(f"{self.stopped}, so {end}")
        reasons += self.notes
        if self.malformed:
            reasons.append(f"{_count(self.malformed, 'malformed part')} not shown")
        return "Telegram rich message not read in full: " + "; ".join(reasons) if reasons else ""


def extract_rich_message(rich_message: Any) -> Optional[RichMessageContent]:
    """Read a Bot API RichMessage (None when the message has none): its text, links, media, layout, descriptions."""
    if rich_message is None:
        return None
    reader, items = _Reader(), []
    if isinstance(rich_message, Mapping):
        items = reader.blocks_of(rich_message.get("blocks"), 1, _LAYOUT_CHARS // 2)
    else:
        reader.malformed += 1
    layout = "; ".join(reader.squeeze(items, _LAYOUT_CHARS, "block"))
    apart = _joined_chunks((part for index in sorted(reader.lost) for part in reader.tables[index]), _APART_CHARS)
    described = list(reader.described)
    boxes = (reader.checkboxes[index] for index in sorted(reader.lost_checkboxes))
    described.extend(("rich_message", _CHECKBOXES_APART + page)
                     for page in _joined_chunks(boxes, _DESCRIPTION_CHARS - len(_CHECKBOXES_APART)))
    if reader.unknown:
        described.append(("other", f"Telegram rich text {', '.join(reader.unknown)} (not described by this connector)"))
    if reader.buttons:
        described.append(("rich_message", "inline buttons: " + "; ".join(reader.buttons)))
    incomplete = reader.incomplete()
    if incomplete:
        described.append(("rich_message", incomplete))
    return RichMessageContent(
        text="\n".join(reader.parts),
        entities=tuple(sorted(reader.entities, key=lambda entity: (entity["offset"], -entity["length"]))),
        media_specs=tuple(reader.media),
        layout=_LAYOUT + layout if layout else "",
        tables_apart=tuple(_APART + tables for tables in apart),
        non_text=tuple(described),
        mentions=tuple(reader.mentions),
        incomplete=bool(incomplete or reader.unknown or any(kind == "other" for kind, _ in described)),
    )


def render_rich_texts_quote(rich_texts: Any) -> Tuple[str, bool]:
    """Join TextQuote.rich_texts like the article, returning whether any part went unread."""
    if not isinstance(rich_texts, list):
        return "", True
    reader = _Reader()
    for item in rich_texts:
        if not reader._part():
            break
        if item is None:
            reader.malformed += 1
        else:
            reader.quotable(item, 0)
    return "\n".join(reader.parts), bool(reader.incomplete() or reader.unknown)


def _flat(node: Any) -> Iterator[Any]:
    """A RichText and its items in order, each array before its items, opened without recursion."""
    stack = [iter((node,))]
    while stack:
        for item in stack[-1]:
            yield item
            if isinstance(item, list):
                stack.append(iter(item))
                break
        else:
            stack.pop()


def _runs(rows: Sequence[_Row]) -> List[str]:
    """Table rows as layout text: three or more consecutive uniform rows alike become one lossless range."""
    items, index = [], 0
    while index < len(rows):
        first, end = rows[index], index
        while (first.uniform and end + 1 < len(rows) and rows[end + 1].uniform
               and (rows[end + 1].width, rows[end + 1].header) == (first.width, first.header)
               and rows[end + 1].number == rows[end].number + 1):
            end += 1
        if end - index >= 2:
            last = rows[end]
            items.append(f"rows {first.number}-{last.number}{' header' if first.header else ''}: "
                         f"{_lines(first.first, last.last)}, {_count(first.width, 'one-line cell')} per row")
            index = end + 1
        else:
            items.append(first.text)
            index += 1
    return items


def _joined_chunks(parts: Iterable[str], limit: int) -> Iterator[str]:
    """Pack whole parts (each already small enough) without losing or repeating any."""
    chunk, room = [], limit
    for part in parts:
        if chunk and len(part) + 2 > room:
            yield "; ".join(chunk)
            chunk, room = [], limit
        room -= len(part) + (2 if chunk else 0)
        chunk.append(part)
    if chunk:
        yield "; ".join(chunk)


def _lines(first: int, last: int) -> str:
    return f"L{first}" if first == last else f"L{first}-{last}"


def _within(parts: Sequence[str], separator: str = "; ") -> str:
    return f" ({separator.join(parts)})" if parts else ""


def _count(number: int, noun: str) -> str:
    return f"{number} {noun}{'s' if number != 1 else ''}"


def _leaf(kind: str, block: Mapping[str, Any]) -> str:
    size, language = block.get("size"), block.get("language")
    if kind == "heading" and type(size) is int and 1 <= size <= 6:
        return f"heading {size}"
    if kind == "pre" and isinstance(language, str) and language:
        return f"code ({language})"
    return _LEAVES[kind]


def _mark(item: Mapping[str, Any], checkbox: str) -> str:
    """A list item's label and checkbox, which the chat shows and Telegram does not quote."""
    label = item.get("label")
    parts = [f'"{label}"'] if isinstance(label, str) and label else []
    if checkbox:
        parts.append(checkbox)
    return " ".join(parts)


def _button(button: Mapping[str, Any], label: str) -> str:
    """A button in words: its label and what pressing it does, as Telegram gives it."""
    def inner(field: str, key: str) -> str:
        value = button.get(field)
        return str(value.get(key) or "") if isinstance(value, Mapping) else ""

    url = button.get("url")
    if isinstance(url, str) and url:
        action = f"({url})"
    elif inner("web_app", "url"):
        action = f"(web_app: {inner('web_app', 'url')})"
    elif inner("login_url", "url"):
        action = f"(login: {inner('login_url', 'url')})"
    elif inner("copy_text", "text"):
        action = f'(copy: "{inner("copy_text", "text")}")'
    elif button.get("callback_data"):
        action = "(callback)"
    elif isinstance(button.get("disabled"), Mapping):
        action = "(disabled)"
    else:
        action = ""
    return " ".join(part for part in (f'"{label}"' if label else "button", action) if part)


def _spot(location: Any) -> str:
    if not isinstance(location, Mapping):
        return ""
    latitude, longitude = location.get("latitude"), location.get("longitude")
    if not all(isinstance(value, (int, float)) and not isinstance(value, bool) for value in (latitude, longitude)):
        return ""
    return f"latitude {latitude}, longitude {longitude}"


def _utf16(text: str) -> int:
    return len(text.encode("utf-16-le", "surrogatepass")) // 2


def article_quote_location(reply: Any, quote: Any) -> str:
    """Identify a manual quote within the article Telegram supplied with this reply, never in a later edit."""
    if not (isinstance(reply, Mapping) and reply.get("is_rich_message") and not reply.get("rich_text_incomplete")
            and isinstance(quote, Mapping) and quote.get("is_manual") is True and not quote.get("rich_text_incomplete")):
        return ""
    text, part, position = reply.get("text"), quote.get("text"), quote.get("position")
    if not isinstance(text, str) or not isinstance(part, str) or not part:
        return ""
    located = type(position) is int and position >= 0
    previous = offset = count = 0
    best = None
    index = text.find(part)
    while index >= 0:
        count += 1
        if not located and count > 1:
            return ""
        offset += _utf16(text[previous:index])
        distance = abs(offset - position) if located else 0
        if best is None or distance < best[0]:
            best = distance, index, count
        elif distance == best[0]:
            return ""  # the position lies halfway between two consecutive matches
        else:
            break
        previous = index
        index = text.find(part, index + 1)  # matches can overlap
    if best is None:
        return ""
    distance, index, occurrence = best
    line = 1 + text.count("\n", 0, index)
    where = ("nearest to" if distance else "at") + " the reported position" if located else "only match"
    return f"Quoted article: occurrence {occurrence} on line {line}, {where}."
