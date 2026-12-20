"""Bot API RichMessage extraction: structured text, embedded media, mentions, and non-text blocks."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import re
from typing import Any, Dict, List, Mapping, Optional, Tuple

# Bot API allows up to 16 nesting levels and 500 blocks; cap traversal defensively for untrusted input.
_MAX_DEPTH = 32
_MAX_NODES = 10_000
_INLINE_WRAP_TYPES = frozenset({
    "bold", "italic", "underline", "strikethrough", "spoiler",
    "subscript", "superscript", "marked",
})
_SEMANTIC_FALLBACK_FIELD = {
    "email_address": "email_address",
    "phone_number": "phone_number",
    "bank_card_number": "bank_card_number",
    "ton_address": "address",
    "hashtag": "hashtag",
    "cashtag": "cashtag",
    "bot_command": "bot_command",
}
_MEDIA_BLOCKS = {
    "photo": ("photo", "photo"),
    "video": ("video", "video"),
    "animation": ("animation", "animation"),
    "audio": ("audio", "audio"),
    "voice_note": ("voice", "voice_note"),
    "document": ("document", "document"),
}


@dataclass(frozen=True)
class RichMessageContent:
    """Extracted content of a Telegram Bot API RichMessage."""

    text: str
    media_specs: Tuple[Tuple[str, Any], ...]
    non_text: Tuple[Tuple[str, str], ...]
    mention_user_ids: Tuple[str, ...]
    mention_usernames: Tuple[str, ...]


class _RichWalker:
    """Bounded recursive walker for RichMessage blocks and RichText trees."""

    def __init__(self) -> None:
        self.nodes = 0
        self.media_specs: List[Tuple[str, Any]] = []
        self.non_text: List[Tuple[str, str]] = []
        self.mention_user_ids: List[str] = []
        self.mention_usernames: List[str] = []
        self._inline_buttons: List[str] = []

    def _take_step(self, depth: int) -> bool:
        if depth > _MAX_DEPTH or self.nodes >= _MAX_NODES:
            return False
        self.nodes += 1
        return True

    def render_text(self, node: Any, depth: int = 0) -> str:
        if node is None or not self._take_step(depth):
            return ""
        if isinstance(node, str):
            return node
        if isinstance(node, list):
            return "".join(self.render_text(item, depth + 1) for item in node)
        if not isinstance(node, Mapping):
            return ""
        kind = str(node.get("type") or "").strip()
        if kind in _INLINE_WRAP_TYPES or kind in ("anchor_link", "reference", "reference_link"):
            return self.render_text(node.get("text"), depth + 1)
        if kind == "code":
            inner = self.render_text(node.get("text"), depth + 1)
            return f"`{inner}`" if inner and "`" not in inner else inner
        if kind == "custom_emoji":
            return str(node.get("alternative_text") or "")
        if kind == "mathematical_expression":
            expr = str(node.get("expression") or "").strip()
            return f"${expr}$" if expr else ""
        if kind == "anchor":
            return ""
        if kind == "url":
            label = self.render_text(node.get("text"), depth + 1)
            href = str(node.get("url") or "").strip()
            if label and href and label.strip() != href and href not in label:
                return f"[{label}]({href})"
            return label or href
        if kind == "text_mention":
            user = node.get("user")
            if isinstance(user, Mapping):
                uid = _int_id(user.get("id"))
                if uid and uid not in self.mention_user_ids:
                    self.mention_user_ids.append(uid)
            return self.render_text(node.get("text"), depth + 1)
        if kind == "mention":
            uname = str(node.get("username") or "").lstrip("@").strip()
            if uname and uname not in self.mention_usernames:
                self.mention_usernames.append(uname)
            rendered = self.render_text(node.get("text"), depth + 1)
            return rendered or (f"@{uname}" if uname else "")
        if kind == "date_time":
            rendered = self.render_text(node.get("text"), depth + 1)
            if rendered:
                return rendered
            return _iso_epoch(node.get("unix_time"))
        if kind in _SEMANTIC_FALLBACK_FIELD:
            rendered = self.render_text(node.get("text"), depth + 1)
            return rendered or str(node.get(_SEMANTIC_FALLBACK_FIELD[kind]) or "")
        if kind == "button":
            btn = node.get("button")
            if isinstance(btn, Mapping):
                label, desc = self._describe_button(btn, depth + 1)
                if desc:
                    self._inline_buttons.append(desc)
                return label
            return ""
        if "text" in node:
            return self.render_text(node.get("text"), depth + 1)
        return ""

    def _describe_button(self, btn: Mapping[str, Any], depth: int) -> Tuple[str, str]:
        label = self.render_text(btn.get("text"), depth + 1).strip()
        parts = [f'"{label}"' if label else "button"]
        url = str(btn.get("url") or "").strip()
        if url:
            parts.append(f"({url})")
        elif isinstance(btn.get("web_app"), Mapping) and btn["web_app"].get("url"):
            parts.append(f"(web_app: {btn['web_app']['url']})")
        elif isinstance(btn.get("login_url"), Mapping) and btn["login_url"].get("url"):
            parts.append(f"(login: {btn['login_url']['url']})")
        elif isinstance(btn.get("copy_text"), Mapping) and btn["copy_text"].get("text"):
            parts.append(f'(copy: "{btn["copy_text"]["text"]}")')
        elif btn.get("callback_data"):
            parts.append("(callback)")
        elif btn.get("disabled") is not None:
            parts.append("(disabled)")
        return label, " ".join(parts)

    def _render_caption(self, caption: Any, depth: int) -> str:
        if not isinstance(caption, Mapping):
            return ""
        text = self.render_text(caption.get("text"), depth + 1).strip()
        credit = self.render_text(caption.get("credit"), depth + 1).strip()
        if text and credit:
            return f"{text} — {credit}"
        return text or credit

    def render_blocks(self, blocks: Any, depth: int = 0) -> str:
        if not isinstance(blocks, list) or not self._take_step(depth):
            return ""
        chunks: List[str] = []
        for block in blocks:
            rendered = self._render_block(block, depth + 1)
            if rendered:
                chunks.append(rendered)
        return "\n\n".join(chunks)

    def _render_block(self, block: Any, depth: int) -> str:
        if not isinstance(block, Mapping) or not self._take_step(depth):
            return ""
        kind = str(block.get("type") or "").strip()
        if kind in ("paragraph", "footer", "thinking"):
            return self.render_text(block.get("text"), depth + 1).strip()
        if kind == "heading":
            heading = self.render_text(block.get("text"), depth + 1).strip()
            if not heading:
                return ""
            raw_size = block.get("size")
            level = raw_size if type(raw_size) is int and 1 <= raw_size <= 6 else 1
            return f"{'#' * level} {heading}"
        if kind == "pre":
            code = self.render_text(block.get("text"), depth + 1).strip("\r\n")
            if not code:
                return ""
            lang = re.sub(r"[`\r\n\s]+", "", str(block.get("language") or ""))
            fence = _code_fence(code)
            return f"{fence}{lang}\n{code}\n{fence}"
        if kind == "divider":
            return "---"
        if kind == "mathematical_expression":
            expr = str(block.get("expression") or "").strip()
            if not expr:
                return ""
            return f"$$\n{expr}\n$$" if "\n" in expr else f"$${expr}$$"
        if kind == "anchor":
            return ""
        if kind == "list":
            return self._render_list(block.get("items"), depth + 1)
        if kind in ("blockquote", "expandable_blockquote"):
            body = self.render_blocks(block.get("blocks"), depth + 1)
            if not body and "text" in block:  # Bot API <10.5 expandable_blockquote used text instead of blocks
                body = self.render_text(block.get("text"), depth + 1).strip()
            credit = self.render_text(block.get("credit"), depth + 1).strip()
            return _quote_lines(body, credit)
        if kind == "pullquote":
            body = self.render_text(block.get("text"), depth + 1).strip()
            credit = self.render_text(block.get("credit"), depth + 1).strip()
            return _quote_lines(body, credit)
        if kind == "table":
            return self._render_table(block, depth + 1)
        if kind == "details":
            summary = self.render_text(block.get("summary"), depth + 1).strip()
            body = self.render_blocks(block.get("blocks"), depth + 1)
            if summary and body:
                return f"{summary}\n{body}"
            return summary or body
        if kind in ("collage", "slideshow"):
            parts = [
                self.render_blocks(block.get("blocks"), depth + 1),
                self._render_caption(block.get("caption"), depth + 1),
            ]
            return "\n\n".join(part for part in parts if part)
        if kind in _MEDIA_BLOCKS:
            att_kind, field = _MEDIA_BLOCKS[kind]
            item = block.get(field)
            if item is not None:
                self.media_specs.append((att_kind, item))
            return self._render_caption(block.get("caption"), depth + 1)
        if kind == "map":
            self._record_map(block, depth + 1)
            return ""
        if kind == "buttons":
            items = [
                desc for btn in (block.get("buttons") or [])
                if isinstance(btn, Mapping) and (desc := self._describe_button(btn, depth + 1)[1])
            ]
            if items:
                self.non_text.append(("rich_message", f"buttons: {'; '.join(items)}"))
            return ""
        label = f"Telegram rich message block {kind} (not described by this connector)" if kind else (
            "Telegram rich message block (not described by this connector)"
        )
        self.non_text.append(("other", label))
        return ""

    def _render_list(self, items: Any, depth: int) -> str:
        if not isinstance(items, list):
            return ""
        lines: List[str] = []
        for item in items:
            if not isinstance(item, Mapping) or not self._take_step(depth):
                continue
            if item.get("has_checkbox") is True:
                marker = "- [x] " if item.get("is_checked") is True else "- [ ] "
            elif isinstance(item.get("label"), str) and item["label"].strip():
                marker = f"{item['label'].strip()} "
            elif type(item.get("value")) is int:
                marker = f"{item['value']}. "
            else:
                marker = "- "
            body = self.render_blocks(item.get("blocks"), depth + 1)
            if not body:
                continue
            body_lines = body.splitlines()
            lines.append(f"{marker}{body_lines[0]}")
            for cont in body_lines[1:]:
                lines.append(f"  {cont}" if cont else "")
        return "\n".join(lines)

    def _render_table(self, block: Mapping[str, Any], depth: int) -> str:
        rows = block.get("cells")
        rendered_rows: List[List[str]] = []
        first_is_header = False
        if isinstance(rows, list):
            for idx, row in enumerate(rows):
                if not isinstance(row, list) or not self._take_step(depth):
                    continue
                cells: List[str] = []
                for cell in row:
                    if not isinstance(cell, Mapping):
                        continue
                    if idx == 0 and cell.get("is_header") is True:
                        first_is_header = True
                    raw = self.render_text(cell.get("text"), depth + 1).strip()
                    cells.append(re.sub(r"\s*\n\s*", " ", raw).replace("|", r"\|"))
                if cells:
                    rendered_rows.append(cells)
        lines: List[str] = []
        caption = self.render_text(block.get("caption"), depth + 1).strip()
        if caption:
            lines.append(caption)
        if rendered_rows:
            width = max(len(r) for r in rendered_rows)
            for idx, cells in enumerate(rendered_rows):
                padded = cells + [""] * (width - len(cells))
                lines.append("| " + " | ".join(padded) + " |")
                if idx == 0 and first_is_header:
                    lines.append("| " + " | ".join(["---"] * width) + " |")
        return "\n".join(lines)

    def _record_map(self, block: Mapping[str, Any], depth: int) -> None:
        loc = block.get("location") if isinstance(block.get("location"), Mapping) else {}
        parts: List[str] = ["map"]
        if loc.get("latitude") is not None and loc.get("longitude") is not None:
            parts.append(f"latitude {loc['latitude']}, longitude {loc['longitude']}")
        if type(block.get("zoom")) is int:
            parts.append(f"(zoom {block['zoom']})")
        caption = self._render_caption(block.get("caption"), depth + 1)
        if caption:
            parts.append(caption)
        self.non_text.append(("map", " ".join(parts)))

    def finalize_inline_buttons(self) -> None:
        if self._inline_buttons:
            self.non_text.append(("rich_message", f"inline buttons: {'; '.join(self._inline_buttons)}"))


def extract_rich_message(rich_message: Any) -> Optional[RichMessageContent]:
    """Extract text, embedded media, mentions, and non-text descriptions from a Telegram RichMessage."""
    if not isinstance(rich_message, Mapping):
        return None
    walker = _RichWalker()
    text = walker.render_blocks(rich_message.get("blocks")) if "blocks" in rich_message else ""
    walker.finalize_inline_buttons()
    return RichMessageContent(
        text=text,
        media_specs=tuple(walker.media_specs),
        non_text=tuple(walker.non_text),
        mention_user_ids=tuple(walker.mention_user_ids),
        mention_usernames=tuple(walker.mention_usernames),
    )


def render_rich_texts_quote(rich_texts: Any) -> str:
    """Join Bot API TextQuote.rich_texts items into plain text separated by line feeds."""
    if not isinstance(rich_texts, list):
        return ""
    walker = _RichWalker()
    parts = [rendered for item in rich_texts if (rendered := walker.render_text(item).strip())]
    return "\n".join(parts)


def _quote_lines(body: str, credit: str) -> str:
    lines = [f"> {line}" if line else ">" for line in body.splitlines()] if body else []
    if credit:
        lines.append(f"> — {credit}")
    return "\n".join(lines)


def _code_fence(code: str) -> str:
    longest = max((len(match.group(0)) for match in re.finditer(r"`+", code)), default=0)
    return "`" * max(3, longest + 1)


def _int_id(value: Any) -> str:
    if isinstance(value, bool):
        return ""
    try:
        return str(int(value))
    except (TypeError, ValueError):
        return ""


def _iso_epoch(value: Any) -> str:
    if isinstance(value, bool) or not isinstance(value, int):
        return ""
    try:
        return datetime.fromtimestamp(value, timezone.utc).isoformat()
    except (OverflowError, OSError, ValueError):
        return ""
