"""Convert text formatting between Telegram and MAX (quotes, bold, etc.)."""

from __future__ import annotations

import html
import logging
import re
from typing import Any

from aiogram.enums import ParseMode
from aiogram.types import Message as TgMessage
from aiogram.utils.text_decorations import html_decoration

try:
    from maxapi.enums.format import Format as MaxFormat
except ImportError:  # pragma: no cover - older maxapi
    from maxapi.enums.parse_mode import TextFormat as MaxFormat

logger = logging.getLogger(__name__)

_FORMAT_TAG_RE = re.compile(
    r"<(blockquote|b|strong|i|em|u|ins|s|strike|del|code|pre|a|h1|mark)\b",
    re.IGNORECASE,
)


def telegram_rich_text(message: TgMessage) -> tuple[str, Any | None]:
    """
    Build text for MAX from a Telegram message.

    Returns (text, max_format). max_format is MaxFormat.HTML when entities exist.
    """
    if message.text:
        plain = message.text
        entities = message.entities or []
    elif message.caption:
        plain = message.caption
        entities = message.caption_entities or []
    else:
        return "", None

    if not entities:
        return plain, None

    rich = html_decoration.unparse(plain, entities)
    return adapt_html_tg_to_max(rich), MaxFormat.HTML


def max_body_rich_text(body) -> tuple[str, ParseMode | None]:
    """
    Build text for Telegram from a MAX message body.

    Returns (text, parse_mode). Uses HTML when markup/quotes are present.
    """
    if body is None:
        return "", None

    plain = body.text or ""
    markup = getattr(body, "markup", None) or []
    if not plain:
        return "", None
    if not markup:
        return plain, None

    rich_html = None
    try:
        rich_html = getattr(body, "html_text", None)
    except Exception as exc:
        logger.warning("html_text failed for MAX body: %s", exc)

    if not rich_html:
        try:
            decorated = getattr(body, "text_decorated", None)
            if decorated is not None:
                rich_html = decorated.as_html()
        except Exception as exc:
            logger.warning("text_decorated.as_html failed: %s", exc)

    if rich_html and _FORMAT_TAG_RE.search(rich_html):
        return adapt_html_max_to_tg(rich_html), ParseMode.HTML

    logger.debug(
        "MAX markup present (%d) but no usable HTML; styles=%s",
        len(markup),
        [getattr(m, "type", None) for m in markup],
    )
    return plain, None


def wrap_blockquote(text: str, *, is_html: bool) -> str:
    """Wrap text as a Telegram/MAX HTML blockquote."""
    inner = text if is_html else html.escape(text)
    stripped = inner.strip()
    if stripped.startswith("<blockquote>") and stripped.endswith("</blockquote>"):
        return stripped
    return f"<blockquote>{inner}</blockquote>"


def combine_html_parts(*parts: str) -> str:
    return "\n".join(part for part in parts if part and part.strip())


_HTML_TAGS = {
    "a",
    "b",
    "strong",
    "i",
    "em",
    "u",
    "ins",
    "s",
    "strike",
    "del",
    "code",
    "pre",
    "blockquote",
    "h1",
    "mark",
}
_TAG_RE = re.compile(r"<(/?)([a-zA-Z][a-zA-Z0-9]*)\b([^>]*)>")


def _tag_stack(fragment: str) -> list[tuple[str, str]]:
    stack: list[tuple[str, str]] = []
    for match in _TAG_RE.finditer(fragment):
        name = match.group(2).lower()
        if name not in _HTML_TAGS:
            continue
        if match.group(1):
            for index in range(len(stack) - 1, -1, -1):
                if stack[index][0] == name:
                    stack.pop(index)
                    break
            continue
        stack.append((name, match.group(0)))
    return stack


def _safe_cut(text: str, limit: int) -> int:
    if limit <= 0 or not text:
        return 0
    if len(text) <= limit:
        return len(text)
    cut = text.rfind("\n", 0, limit)
    if cut < limit // 2:
        space = text.rfind(" ", 0, limit)
        cut = space if space >= limit // 2 else limit
    last_open = text.rfind("<", 0, cut)
    last_close = text.rfind(">", 0, cut)
    if last_open > last_close:
        cut = last_open
    amp = text.rfind("&", 0, cut)
    if amp >= 0:
        semi = text.find(";", amp + 1)
        if semi >= cut:
            cut = amp
    return max(0, cut)


def html_to_plain(text: str) -> str:
    """Drop tags and decode entities. Plain fallbacks must not keep ``&amp;``."""
    return html.unescape(re.sub(r"<[^>]+>", "", text))


def _split_html(text: str, limit: int) -> list[str] | None:
    """Split HTML without leaving a tag open across parts. None if that is impossible."""
    remaining = text.strip()
    prefix = ""
    chunks: list[str] = []
    for _ in range(10000):
        if not remaining:
            break
        if len(prefix) + len(remaining) <= limit:
            chunks.append((prefix + remaining).strip())
            break
        budget = limit - len(prefix)
        cut = _safe_cut(remaining, budget)
        fitted = False
        while cut > 0:
            piece = remaining[:cut].rstrip()
            if not piece.strip():
                cut = _safe_cut(remaining, cut - 1)
                continue
            stack = _tag_stack(prefix + piece)
            closers = "".join(f"</{name}>" for name, _raw in reversed(stack))
            if len(prefix) + len(piece) + len(closers) <= limit:
                chunks.append(prefix + piece + closers)
                prefix = "".join(raw for _name, raw in stack)
                remaining = remaining[cut:].lstrip()
                fitted = True
                break
            cut = _safe_cut(remaining, cut - 1)
        if not fitted:
            return None
    else:
        return None
    if not chunks or any(len(chunk) > limit for chunk in chunks):
        return None
    return chunks


def _plain_chunks(text: str, limit: int) -> list[str]:
    chunks: list[str] = []
    remaining = text
    while remaining:
        if len(remaining) <= limit:
            piece = remaining.strip()
            if piece:
                chunks.append(piece)
            break
        cut = remaining.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = remaining.rfind(" ", 0, limit)
        if cut < limit // 2:
            cut = limit
        piece = remaining[:cut].strip()
        if piece:
            chunks.append(piece)
        remaining = remaining[cut:].lstrip()
    return chunks


def split_telegram_text(
    text: str,
    parse_mode: ParseMode | None,
    *,
    limit: int = 4096,
) -> list[tuple[str, ParseMode | None]]:
    """Split text for the Telegram message limit, keeping HTML tags closed in each part.

    Telegram applies the limit after parsing, so a text that fits without its
    tags stays whole.
    """
    if not text:
        return []
    if len(text if parse_mode is None else html_to_plain(text)) <= limit:
        return [(text, parse_mode)]
    if parse_mode is not None:
        html_chunks = _split_html(text, limit)
        if html_chunks:
            return [(chunk, parse_mode) for chunk in html_chunks]
        logger.info(
            "Text exceeds %d chars and HTML could not be split; sending plain text",
            limit,
        )
        plain = html_to_plain(text)
        return [(chunk, None) for chunk in _plain_chunks(plain, limit)]
    return [(chunk, None) for chunk in _plain_chunks(text, limit)]


def split_max_text(
    text: str, *, is_html: bool, limit: int = 3999
) -> list[tuple[str, bool]]:
    """Split text so every piece is strictly under the MAX 4000-character limit.

    Returns (chunk, keep_html). Open tags are closed at the end of a part and
    reopened in the next one. Plain text is the fallback when a tag cannot be cut.
    """
    if not text:
        return []
    if len(text) <= limit:
        return [(text, is_html)]
    if is_html:
        html_chunks = _split_html(text, limit)
        if html_chunks:
            return [(chunk, True) for chunk in html_chunks]
        logger.info(
            "MAX text exceeds %d chars and HTML could not be split; sending plain text",
            limit,
        )
        plain = html_to_plain(text)
        return [(chunk, False) for chunk in _plain_chunks(plain, limit)]
    return [(chunk, False) for chunk in _plain_chunks(text, limit)]


def part_gaps(text: str, parts: list[tuple[str, bool]], *, is_html: bool) -> list[str]:
    """Whitespace dropped between the parts of a split text, so a join can restore it.

    Empty when the parts cannot be matched against the text.
    """
    visible = html_to_plain(text) if is_html else text
    gaps: list[str] = []
    position = 0
    for index, (part, part_is_html) in enumerate(parts):
        shown = html_to_plain(part) if part_is_html else part
        start = visible.find(shown, position)
        if start < 0 or visible[position:start].strip():
            return []
        if index:
            gaps.append(visible[position:start])
        position = start + len(shown)
    return gaps


def adapt_html_tg_to_max(rich: str) -> str:
    """Map Telegram HTML tags to what MAX accepts."""
    rich = rich.replace("<u>", "<ins>").replace("</u>", "</ins>")
    rich = re.sub(
        r"<blockquote\s+expandable\s*>", "<blockquote>", rich, flags=re.IGNORECASE
    )
    rich = re.sub(
        r'<span\s+class="tg-spoiler">(.*?)</span>',
        r"\1",
        rich,
        flags=re.IGNORECASE | re.DOTALL,
    )
    rich = re.sub(r"</?tg-spoiler>", "", rich, flags=re.IGNORECASE)
    rich = re.sub(r"<pre>\s*<code[^>]*>", "<code>", rich, flags=re.IGNORECASE)
    rich = re.sub(r"</code>\s*</pre>", "</code>", rich, flags=re.IGNORECASE)
    rich = re.sub(r"</?pre>", "", rich, flags=re.IGNORECASE)
    rich = re.sub(r"<tg-emoji[^>]*>|</tg-emoji>", "", rich, flags=re.IGNORECASE)
    return rich


def adapt_html_max_to_tg(rich: str) -> str:
    """Map MAX HTML tags to Telegram Bot API HTML."""
    rich = rich.replace("<ins>", "<u>").replace("</ins>", "</u>")
    rich = rich.replace("<h1>", "<b>").replace("</h1>", "</b>")
    rich = re.sub(r"</?mark>", "", rich, flags=re.IGNORECASE)
    # MAX and Telegram user ids are different namespaces. Keeping max://user/<id>
    # as tg://user?id=<id> would mention an unrelated Telegram account.
    rich = re.sub(
        r'<a\s+[^>]*href="max://user/\d+"[^>]*>(.*?)</a>',
        r"\1",
        rich,
        flags=re.IGNORECASE | re.DOTALL,
    )
    return rich
