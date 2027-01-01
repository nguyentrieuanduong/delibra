"""A web page as plain Markdown text that an agent can read in parts (WP1).

A page's HTML can hold hundreds of thousands of characters on one line, and most of them are
markup. The text file beside it keeps the headings, paragraphs, lists, tables, code and links.
Nothing of the page runs, and the text stays untrusted material like the page itself.
"""

from __future__ import annotations

import codecs
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from html import unescape
from html.entities import html5
from html.parser import HTMLParser
import io
import re
import time
from pathlib import Path, PurePosixPath
from urllib.parse import quote, urldefrag, urljoin, urlsplit, urlunsplit
from uuid import uuid4

from app.download_fetch import FetchError, _PartFile
from app.download_rules import DOWNLOAD_NAME_MAX_CHARS, header_charset, known_charset, safe_name
from app.page_capture import Saved, _fill, _too_large

HTML_MAX_BYTES = 20 * 1024 * 1024
TEXT_MAX_BYTES = 20 * 1024 * 1024  # links can be far longer than what the page says
TEXT_SECONDS = 30  # a captured page's text is made while the one browser slot is held
LINE_CHARS = 500
LIST_LEVELS = 10  # deeper lists are not indented further
FEED_CHARS = 256 * 1024
TOO_LONG = "it is over the 20 MB limit"

_DROPPED = frozenset({"script", "style", "noscript", "template"})
MENUS = frozenset({"nav", "footer"})  # not "aside": documentation keeps its notes and warnings there
_HEADINGS = {f"h{level}": "#" * level + " " for level in range(1, 7)}
_BLOCKS = frozenset(
    "address article aside blockquote body caption center dd details dialog div dl dt fieldset figcaption figure "
    "footer form header hgroup hr legend main menu nav ol optgroup p section summary ul".split())
_BREAK_A_CELL = frozenset({"table", "pre", "ul", "ol", *_HEADINGS})  # a page laid out with a table
_FRAMES = frozenset({"iframe", "frame", "embed"})
_LINKED = re.compile(r"(?:https?|ftp|mailto):", re.IGNORECASE)
_CODE = frozenset({"code", "kbd", "samp", "tt"})
_DRAWINGS = frozenset({"svg", "math"})  # only in here does the slash of <style/> end it
# Marks of its own while a block is open, never in a page's text (see _pieces) or in the file:
_EDGE = "\0"  # where a link begins or ends: a line may be cut there
_HOLD = str.maketrans(" \t\xa0", "\1\2\3")  # spaces of inline code, which stay as they are
_RESTORE = str.maketrans("\1\2\3", " \t\xa0")
_MARKS = re.compile("[\0-\x08\x0e-\x1f\x7f]")  # and the other control characters, which say nothing
_BREAK = re.compile("[ \0\1\2]")
_SPACES = re.compile(r"\s+")
_SPACE = re.compile(r"\s")
WORDS_CHARS = 64 * 1024  # text is split into words this many characters at a time
_TAG_NAME = re.compile(r"<[^ \t\n\r\f/>]+")
_ATTRIBUTE = re.compile(  # not \s: a wide or no-break space is part of a name or an address
    r"""[ \t\n\r\f/]*([^ \t\n\r\f/>][^ \t\n\r\f/=>]*)"""
    r"""(?:[ \t\n\r\f]*=[ \t\n\r\f]*("[^"]*"|'[^']*'|(?!["'])[^ \t\n\r\f>]*))?""")
_XML_ENCODING = re.compile(rb"""\s*<\?xml\s[^>]{0,200}?encoding\s*=\s*["']([A-Za-z0-9_:.-]{1,40})["']""")
_CHARACTER = re.compile(r"&(?:#(?:[0-9]+|[xX][0-9a-fA-F]+);?|([a-zA-Z][a-zA-Z0-9]*)(;|=)?)")


class _MetaCharset(HTMLParser):
    """The first encoding a <meta> names. Comments and scripts are not tags, so what they hold does not count."""

    found: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag != "meta" or self.found is not None:
            return
        given = dict(reversed(attrs))
        if given.get("charset"):
            self.found = known_charset(given["charset"])
        elif (given.get("http-equiv") or "").strip().lower() == "content-type":
            content = given.get("content") or ""  # here the ";" before it may be missing
            self.found = header_charset(f";{content[at:]}" if (at := content.lower().find("charset")) >= 0 else "")


_LACKING = frozenset({"euc_jp", "iso2022_jp", "big5hkscs"})


def _as_browsers(error: UnicodeError) -> tuple[str, int]:
    """Two bytes that Python's decoder does not know, read as browsers do: Japanese pages hold characters
    of NEC and IBM, such as a circled number. Else the usual mark for one that cannot be read."""

    assert isinstance(error, UnicodeDecodeError)
    pair, big5 = error.object[error.start:error.start + 2], error.encoding.startswith("big5")
    if big5:
        whole = len(pair) == 2 and 0x81 <= pair[0] <= 0xFE and 0xA1 <= pair[1] <= 0xFE
    else:
        high = 0x80 if error.encoding == "euc_jp" else 0  # ISO-2022-JP writes the same codes without the high bit
        whole = len(pair) == 2 and all(high + 0x21 <= byte <= high + 0x7E for byte in pair)
    if not whole:
        return "\ufffd", error.end
    if not big5:  # from its row and place to Shift_JIS
        row, place = pair[0] - high - 0x21, pair[1] - high - 0x21
        low = place + (0x9F if row % 2 else 0x40 + (place >= 63))
        pair = bytes((row // 2 + (0x81 if row < 62 else 0xC1), low))
    read = pair.decode("cp950" if big5 else "cp932", "replace")
    return "\ufffd" if "\ufffd" in read else read, error.start + 2


codecs.register_error("delibra-as-browsers", _as_browsers)


def page_encoding(data: bytes, charset: str | None, *, xhtml: bool = False) -> str:
    """As browsers decide: the file's own mark, the header, the page's <meta>, its XML line, then a guess.
    For XHTML the XML line comes first."""

    if (known := _marked(data) or charset) is not None:
        return known
    meta = _MetaCharset()
    meta.feed(data[:4096].decode("latin-1"))
    declared = _xml_charset(data)
    return _named_or_guessed(data, declared or meta.found if xhtml else meta.found or declared)


def decode_text(data: bytes, charset: str | None, *, kind: str, end: Deadline) -> str:
    """A text that is no web page: a <meta> in it is only something it quotes, and so is an XML line unless it is XML.
    `kind`: its media type. Blocking: each byte that can't be read may take a call of `_as_browsers`."""

    encoding = _marked(data) or charset
    if encoding is None and kind.endswith(("/xml", "+xml")) and (named := _xml_charset(data)) is not None:
        encoding = _named_or_guessed(data, named)
    if encoding is None:  # JSON is always UTF-8
        encoding = "utf-8" if kind.endswith(("/json", "+json")) or _mostly_utf8(data) else "cp1252"
    decoder, made = codecs.getincrementaldecoder(encoding)(_unreadable(encoding)), []
    for at in range(0, len(data), FEED_CHARS):
        made.append(decoder.decode(data[at:at + FEED_CHARS]))
        _in_time(end)
    return "".join((*made, decoder.decode(b"", True)))


def _mostly_utf8(data: bytes) -> bool:
    """A few damaged bytes do not make it another encoding, which would garble every other letter."""

    read = data.decode("utf-8", "ignore")
    return data.decode("utf-8", "replace").count("\ufffd") <= len(read) - len(read.encode("ascii", "ignore"))


def _marked(data: bytes) -> str | None:
    if data.startswith(codecs.BOM_UTF8):
        return "utf-8-sig"
    return "utf-16" if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)) else None


def _xml_charset(data: bytes) -> str | None:
    line = _XML_ENCODING.match(data[:1024])
    return known_charset(line[1].decode("ascii")) if line is not None else None


def _named_or_guessed(data: bytes, named: str | None) -> str:
    if named is not None:
        return "utf-8" if named.startswith("utf-16") else named  # it was read as ASCII, so it is not UTF-16
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return "cp1252"
    return "utf-8"


def _unreadable(encoding: str) -> str:
    """What the decoder does with bytes it does not know."""

    return "delibra-as-browsers" if encoding in _LACKING else "replace"


def _one_space(text: str) -> str:
    """`text` with one space between words. In parts: a list of every word of a 20 MB page takes 1 GB."""

    if len(text) <= WORDS_CHARS:
        return " ".join(text.split())
    parts, at = [], 0
    while at < len(text):
        gap = _SPACE.search(text, at + WORDS_CHARS)  # one: a run can be as long as the page
        cut = gap.start() if gap is not None else len(text)
        parts.append(" ".join(text[at:cut].split()))
        at = cut + 1
    return " ".join(filter(None, parts))


def _lines(text: str) -> Iterator[str]:
    at = 0
    while (cut := text.find("\n", at)) >= 0:
        yield text[at:cut]
        at = cut + 1
    yield text[at:]


def _wrap(text: str, width: int) -> Iterator[str]:
    """`text`, whose words are one space apart, in lines of at most `width` characters, cut at a space, else
    at the edge of a link, else after a space in code, which is kept. A longer word stays whole."""

    at = 0
    while at < len(text):
        cut = len(text)
        if cut - at > width:
            cut = text.rfind(" ", at + 1, at + width + 1)
            if cut < 0:
                cut = text.rfind(_EDGE, at + 1, at + width + 1)
            if cut < 0:
                cut = max(text.rfind("\1", at + 1, at + width), text.rfind("\2", at + 1, at + width))
            if cut < 0:
                cut = found.start() if (found := _BREAK.search(text, at + width)) else len(text)
        kept = text[cut:cut + 1] if text[cut:cut + 1] in ("\1", "\2") else ""
        if line := text[at:cut].replace(_EDGE, "").strip() + kept:
            yield line
        at = cut + 1


def _blank(text: str) -> bool:
    text = text.strip()
    return not text or text[0] < "\4" and not text.translate(_RESTORE).replace(_EDGE, "").strip()


def _plain_path(path: str) -> str:
    """`path` without its "." and ".." parts. Empty parts stay: they are part of the address."""

    parts: list[str] = []
    for part in path.split("/")[1:]:
        if part == "..":
            del parts[-1:]
        elif part != ".":
            parts.append(part)
    if path.endswith(("/.", "/..")):
        parts.append("")
    return "/" + "/".join(parts)


def _plain_base(url: str) -> str:
    """`url` to resolve links against: its path as browsers read it, and never a user name or
    password, which every link of the page would repeat."""

    here = urlsplit(url)
    if here.scheme not in ("http", "https"):
        return url
    path = _plain_path(here.path) if "/." in here.path else here.path
    return urlunsplit(here._replace(netloc=here.netloc.rpartition("@")[2], path=path))


def _character(found: re.Match[str]) -> str:
    name, end = found.groups()
    if name is None:
        return unescape(found[0])
    return html5.get(name + ";", found[0]) if end == ";" else html5.get(name, found[0]) if end is None else found[0]


def _attributes(tag: str) -> list[tuple[str, str | None]]:
    """The attributes of a start tag. As in browsers, "&copy=1" or "&section=2" in an address is no
    character: only a name with its ";", or one that nothing follows, is. The parser decodes them all."""

    start = _TAG_NAME.match(tag)
    at, given = start.end() if start is not None else len(tag), []
    while (found := _ATTRIBUTE.match(tag, at)) is not None:
        name, value = found.groups()
        if value is not None:
            value = _CHARACTER.sub(_character, value[1:-1] if value[:1] in ("'", '"') else value)
        given.append((name.lower(), value))
        at = found.end()
    return given


def _resolve(base: str, link: str) -> str:
    """`link` as a complete address, as browsers make it: `urljoin` drops the empty parts of a path ("a//b").
    `base` comes from `_plain_base`."""

    here, given = urlsplit(base), urlsplit(link)
    full = urljoin(base, link)
    if (here.scheme not in ("http", "https") or given.scheme not in ("", here.scheme) or given.netloc or not given.path
            or "//" not in here.path + given.path):
        return full
    path = given.path if given.path.startswith("/") else here.path.rpartition("/")[0] + "/" + given.path
    return urlunsplit((here.scheme, here.netloc, _plain_path(path), given.query, given.fragment))


class _Reader(HTMLParser):
    """Collects the page's text as Markdown in `out`. `size` counts every character once, written or
    still in the unfinished block, so one block cannot grow past the limit unseen. Every event
    checks the time: what one costs can grow with the page."""

    # Raw text up to its end tag, as in browsers that run scripts: bad markup in it ends there too.
    CDATA_CONTENT_ELEMENTS = (*HTMLParser.CDATA_CONTENT_ELEMENTS, "noscript", "iframe")

    def __init__(self, url: str, *, end: Deadline, xhtml: bool, skip: frozenset[str] = frozenset()) -> None:
        super().__init__(convert_charrefs=True)
        self.skip = skip  # parts of the page to leave out
        self.end, self.xhtml = end, xhtml
        self.base, self.based = _plain_base(url), False
        # Both ways it can come out of `_resolve`, which may drop an empty part of it.
        self.page = {urldefrag(self.base).url, urldefrag(_resolve(self.base, "#")).url}
        self.out = io.StringIO()  # not a list: one block can hold millions of short lines
        self.size = 0
        self.chars = 0  # of the page's own text: no markup, no addresses
        self.title: list[str] | None = None
        self.titled = False
        self.dropped: list[str] = []
        self.drawings: list[str] = []  # open <svg>, <math>, and the HTML inside one
        self.line: list[str] = []  # the open block
        self.first = ""  # what its first line starts with: a heading's or a list item's mark
        self.links: list[tuple[int, str | None]] = []  # where in `line` each open link began
        self.inline_code = 0  # open <code> tags in this block
        self.held = False  # whether any space of inline code was marked, see _HOLD
        self.lists: list[int | None] = []  # the next number, or None for bullets
        self.around: list[str] = []  # the mark that was open where each list began
        self.code: list[str] | None = None
        self.code_opened = False  # by the tag just read
        self.tables: list[bool] = []  # whether each open table is read row by row
        self.row: list[str] | None = None
        self.in_cell = False
        self.header = False  # the next row is its table's first

    # ----- what is kept
    @staticmethod
    def _len(text: str) -> int:
        return len(text) - text.count(_EDGE)  # which is not written

    def _count(self, text: str) -> str:
        self.size += self._len(text)
        if self.size > TEXT_MAX_BYTES:
            raise FetchError(TOO_LONG)
        return text

    def _put(self, text: str) -> None:
        self.line.append(self._count(text))

    def _write(self, text: str) -> None:
        self.out.write(self._count(text.translate(_RESTORE) if self.held else text))

    def _take(self, parts: list[str]) -> str:
        """The text of `parts`, no longer counted: what is written of it counts again."""

        text = "".join(parts)
        self.size -= self._len(text)
        return text

    def _text(self) -> str:
        """The open block's text. A link that has none yet goes on to the next block: it may hold a heading."""

        waiting = [(0, address) for start, address in self.links if _blank("".join(self.line[start:]))]
        while self.links:
            self._end_link(closed=False)
        text, self.line, self.links, self.inline_code = self._take(self.line), [], waiting, 0
        return text

    def _flush(self) -> None:
        """End the open block. Inside a table cell, a block is only a space."""

        if self.in_cell:
            self._put(" ")
            return
        self._paragraph(self._text())

    def _paragraph(self, text: str) -> None:
        indent = "  " * min(len(self.lists), LIST_LEVELS)
        first = None
        for number, line in enumerate(_lines(text)):  # one at a time: there can be millions
            if number % 1000 == 0:
                _in_time(self.end)
            if _blank(line := _one_space(line)):
                continue
            if first is None:
                first, self.first = self.first or indent, ""
            for more in _wrap(line, LINE_CHARS - len(indent) - 8):  # room for the mark
                if len(more) <= LINE_CHARS < len(first) + len(more):  # a word that fits, but not beside the mark
                    first = f"{first.rstrip()}\n" if first.strip() else ""
                self._write(f"{first}{more}\n")
                first = indent
        if first is not None and not self.lists:
            self._write("\n")

    # ----- links
    def _address(self, value: str | None) -> str | None:
        if not value:
            return None
        try:
            full = _resolve(self.base, value.strip())
            if not _LINKED.match(full) or urldefrag(full).url in self.page:
                return None  # a script, inline data, or this page, whose own address may hold a secret
        except ValueError:
            return None
        return re.sub(r"[\s()<>]", lambda found: quote(found[0]), full)

    def _end_link(self, *, closed: bool = True) -> None:
        """A link that is `closed` and got no text in any block, such as a picture, keeps its bare address."""

        start, address = self.links.pop()
        before = "".join(self.line[start:])
        if _blank(before):
            before = before.translate(_RESTORE)
        label = _one_space(before.replace(_EDGE, ""))
        if address is None or not label and not closed:
            return
        lead = " " if before[:1].isspace() else ""
        tail = " " if before[-1:].isspace() else ""
        del self.line[start:]
        self.size -= self._len(before)
        self._put(f"{lead}{self._link(label, address)}{tail}")

    @staticmethod
    def _link(label: str, address: str) -> str:
        """Markdown for a link. An address too long to share a line with the end of its label stands alone."""

        if len(label.rpartition(" ")[2]) + len(address) + 3 > LINE_CHARS - 2 * LIST_LEVELS - 8:
            return f"{_EDGE}[{label}] {address} " if label else f" {address} "
        return f"{_EDGE}[{label}]({address}){_EDGE}" if label else f"{_EDGE}<{address}>{_EDGE}"

    # ----- tables
    def _end_cell(self) -> None:
        if self.in_cell:
            self.in_cell = False
            assert self.row is not None
            self.row.append(self._count(_one_space(self._text())))

    def _end_row(self) -> None:
        self._end_cell()
        row, self.row = self.row, None
        if not row or not any(row):
            return
        self._take(row)
        cells = [cell.replace(_EDGE, "").replace("|", "\\|") for cell in row]
        # The row, and the line of dashes that may follow it.
        if max(sum(map(len, cells)) + 3 * len(cells), 4 * len(cells)) + 1 > LINE_CHARS:
            for cell in row:  # one line would be too long to read in parts
                self._paragraph(cell)
            self.header = True
            return
        self._write("| " + " | ".join(cells) + " |\n")
        if self.header:
            self._write("|" + "---|" * len(cells) + "\n")
            self.header = False

    def _break_table(self) -> None:
        """This table only lays out the page: read its cells as ordinary blocks from here on."""

        if self.row is None:
            return
        self._end_cell()
        row, self.row = self.row, None
        self.tables[-1] = False
        self._take(row)
        for cell in row:
            self._paragraph(cell)

    # ----- the parser's events
    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        _in_time(self.end)
        if self.dropped:
            if tag == self.dropped[-1]:
                self.dropped.append(tag)
            return
        self.code_opened = False
        if "&" in (written := self.get_starttag_text() or ""):
            attrs = _attributes(written)
        given = dict(reversed(attrs))  # of a repeated one, browsers take the first
        if tag in _DRAWINGS or tag == "foreignobject" and self.drawings:
            self.drawings.append(tag)
        elif self._in_drawing() and (tag in _BLOCKS or tag in _HEADINGS or tag in ("li", "pre", "table")):
            self.drawings.clear()  # browsers end a drawing here
        if tag in _DROPPED:
            if tag != "template" or given.get("shadowrootmode") != "open":  # the inside of a web component is text
                self.dropped.append(tag)
        elif tag in self.skip:
            if self.code is not None:  # the text before it and after it stay apart
                self._code_line(tag)
            else:
                self._flush()
            self.dropped.append(tag)
        elif tag == "base":
            if not self.based and "href" in given:  # an empty one counts too
                self.based = True
                try:
                    self.base = _plain_base(_resolve(self.base, (given["href"] or "").strip()))
                except ValueError:
                    pass
        elif tag == "title":
            if not self.titled:  # a drawing has titles too
                self.title, self.titled = [], True
        elif tag in _FRAMES:
            if self.code is None and (address := self._address(given.get("src"))) is not None:
                self._put(f" {self._link('frame', address)} ")
            if tag == "iframe":
                self.dropped.append(tag)  # its text is for browsers without frames
        elif self.code is not None:
            if tag == "br":
                self.code.append(self._count("\n"))
            else:
                self._code_line(tag)
        elif tag == "a":
            if self.links:
                self._end_link()
            self.links.append((len(self.line), None if self.inline_code else self._address(given.get("href"))))
        elif tag in _CODE:
            self.inline_code += 1
        elif tag == "br":
            self._put(" " if self.in_cell else "\n")
        elif tag == "img":
            if given.get("alt") and given["alt"].strip():
                self.chars += len("".join(given["alt"].split()))
                self._put(f"[image: {' '.join(given['alt'].split())}]")
        elif tag in ("tr", "td", "th", "table"):
            self._table_part(tag)
        elif tag == "option":
            self._put(" ")
        else:
            self._start_block(tag, given)

    def _code_line(self, tag: str) -> None:
        """A block inside code, such as one <div> for each line, begins and ends on a line of its own."""

        if tag in _BLOCKS or tag in _HEADINGS or tag in ("li", "tr", "table"):
            if next(filter(None, reversed(self.code)), "\n")[-1] != "\n":
                self.code.append(self._count("\n"))

    def _in_drawing(self) -> bool:
        return bool(self.drawings) and self.drawings[-1] in _DRAWINGS

    def _table_part(self, tag: str) -> None:
        if tag == "table":
            self._break_table()
            self._flush()
            self.tables.append(True)
            self.header = True
        elif not self.tables or not self.tables[-1]:
            self._flush()
        elif tag == "tr":
            self._end_row()
            self._flush()
            self.row = []
        else:
            if self.row is None:
                self._flush()
                self.row = []
            self._end_cell()
            self.in_cell = True

    def _start_block(self, tag: str, given: dict[str, str | None]) -> None:
        if tag in _BREAK_A_CELL and self.in_cell:
            self._break_table()
        if tag in ("ul", "ol", "menu"):
            self._flush()
            self.around.append(self.first)
            start = given.get("start") or ""
            self.lists.append(None if tag != "ol" else int(start) if re.fullmatch(r"\d{1,6}", start) else 1)
        elif tag == "li":
            self._flush()
            indent = "  " * (min(max(len(self.lists), 1), LIST_LEVELS) - 1)
            number = self.lists[-1] if self.lists else None
            self.first = f"{indent}- " if number is None else f"{indent}{number}. "
            if number is not None:
                self.lists[-1] = number + 1
        elif tag == "pre":
            self._flush()
            self.code, self.code_opened = [], True
        elif tag in _HEADINGS:
            self._flush()
            self.first = self._no_heading() + _HEADINGS[tag]
        elif tag in _BLOCKS:
            self._flush()

    def _no_heading(self) -> str:
        """The mark of the open block without a heading's: a heading can stand in a list item."""

        return re.sub("#+ $", "", self.first)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        outside = not self.dropped
        self.handle_starttag(tag, attrs)
        if self.xhtml:
            self.handle_endtag(tag)
        elif not outside:
            return
        elif self._in_drawing():
            self.handle_endtag(tag)
        elif tag in ("script", "style", "noscript", "iframe"):  # browsers ignore the slash in HTML, which the parser does not know
            self.set_cdata_mode(tag)

    def handle_endtag(self, tag: str) -> None:
        _in_time(self.end)
        if self.dropped:
            if tag == self.dropped[-1]:
                self.dropped.pop()
        elif (tag in _DRAWINGS or tag == "foreignobject") and tag in self.drawings:
            while self.drawings.pop() != tag:
                pass
        elif tag == "title":
            self._end_title()
        elif tag == "pre":
            self._end_code()
        elif self.code is not None:
            self._code_line(tag)
        elif tag == "a":
            if self.links:
                self._end_link()
        elif tag in _CODE:
            self.inline_code = max(0, self.inline_code - 1)
        elif tag in ("td", "th"):
            if self.in_cell:
                self._end_cell()
            else:
                self._flush()
        elif tag == "tr":
            self._end_row()
        elif tag == "table":
            self._end_row()
            self._flush()
            if self.tables:
                self.tables.pop()
            self._write("\n")
        elif tag in ("ul", "ol", "menu"):
            self._flush()
            if self.lists:
                if self.around.pop() != self.first:
                    self.first = ""  # an empty item marks nothing after its list
                self.lists.pop()
                if not self.lists:
                    self._write("\n")
        elif tag in _BLOCKS or tag in _HEADINGS or tag == "li":
            self._flush()
            if tag == "li" and not self.in_cell:
                self.first = ""  # an empty item marks nothing
            elif tag in _HEADINGS:
                self.first = self._no_heading()

    def handle_data(self, data: str) -> None:
        _in_time(self.end)
        if self.dropped:
            return
        self.chars += len("".join(data.split()))
        if self.title is not None:
            self.title.append(self._count(data))
        elif self.code is not None:
            if self.code_opened:  # browsers skip the line end right after <pre>
                self.code_opened = False
                data = data.removeprefix("\r").removeprefix("\n")
            self.code.append(self._count(data))
        elif self.inline_code:
            self.held = True
            self._put(data.replace("\r\n", "\n").translate(_HOLD))
        else:
            self._put(_SPACES.sub(" ", data))  # as it is written, so that indentation is not counted

    def _end_title(self) -> None:
        if self.title is not None:
            text, self.title = _one_space(self._take(self.title)), None
            if text:
                self._write("\n".join(_wrap(f"Page title: {text}", LINE_CHARS)) + "\n\n")

    def _end_code(self) -> None:
        """Code keeps its lines, blank ones too: wrapping would change it."""

        if self.code is None:
            return
        text, self.code = self._take(self.code), None
        if text.strip():
            fence = "`" * max(3, 1 + max((len(run[0]) for run in re.finditer(r"`+", text)), default=0))
            end = "" if text.endswith("\n") else "\n"
            self._write(f"{self.first}{fence}\n{text}{end}{fence}\n\n")
            self.first = ""

    def finish(self) -> None:
        self.close()
        self._end_title()
        self._end_code()
        self._end_row()
        while self.links:  # never closed
            self._end_link()
        self._flush()


class Deadline:
    """When the work on a page has to end. It works in a thread, which only it can stop."""

    def __init__(self, seconds: float) -> None:
        self.at = time.monotonic() + seconds

    def stop(self) -> None:
        self.at = 0.0


def _in_time(end: Deadline) -> None:
    if time.monotonic() > end.at:
        raise FetchError("it took too long")


def _pieces(reader: _Reader, data: bytes, encoding: str, end: Deadline) -> Iterator[bytes]:
    written = 0

    def piece() -> bytes:
        nonlocal written
        made = reader.out.getvalue().encode("utf-8", "replace")
        reader.out = io.StringIO()
        written += len(made)
        if written > TEXT_MAX_BYTES:  # one character can be four bytes
            raise FetchError(TOO_LONG)
        return made

    decoder = codecs.getincrementaldecoder(encoding)(_unreadable(encoding))
    for at in range(0, len(data), FEED_CHARS):
        reader.feed(_MARKS.sub("", decoder.decode(data[at:at + FEED_CHARS])))
        if _too_large(reader.rawdata, in_tag=reader.cdata_elem is None):
            raise FetchError("one part of the page is too large")
        _in_time(end)
        yield piece()
    reader.feed(decoder.decode(b"", True))
    reader.finish()
    yield piece()


def read_text(data: bytes, url: str, *, charset: str | None, xhtml: bool, end: Deadline) -> str:
    """The page's text for an agent, without its menus and footer. Blocking."""

    encoding = page_encoding(data, charset, xhtml=xhtml)

    def text(skip: frozenset[str]) -> tuple[str, bool]:
        reader = _Reader(url, end=end, xhtml=xhtml, skip=skip)
        made = b"".join(_pieces(reader, data, encoding, end)).decode("utf-8").strip()
        # A part that was never closed would hide the rest of the page, and some pages are nothing but links.
        return made, not reader.dropped and reader.chars >= 200

    made, whole = text(MENUS)
    return made if whole else text(frozenset())[0]


@dataclass(frozen=True)
class PageText:
    file: Saved
    chars: int

    def to_dict(self) -> dict[str, object]:
        return {**self.file.to_dict(), "chars": self.chars}


def publish_text(project_root: Path, source: str, data: bytes, url: str, request_id: str, *, charset: str | None,
                 affordable: Callable[[int], None], xhtml: bool = False) -> PageText:
    """Save `<name>.text.md` beside the page `source`. No existing file is replaced, and nothing is
    left behind on failure. `affordable(bytes)` raises when the run budget has no room for it."""

    if len(data) > HTML_MAX_BYTES:
        raise FetchError("the page is over the 20 MB limit for a text copy")
    folder, _, leaf = source.rpartition("/")
    stem = leaf[: -len(PurePosixPath(leaf).suffix)] if PurePosixPath(leaf).suffix.lower() in (".html", ".htm") else leaf
    stem = safe_name(stem, max_chars=DOWNLOAD_NAME_MAX_CHARS - len(".text.md"))
    end = Deadline(TEXT_SECONDS)
    reader = _Reader(url, end=end, xhtml=xhtml)
    # A name of its own: _PartFile removes a file that already has the part's name.
    with _PartFile(project_root, folder, f"{stem}.text.md", f"{request_id}-{uuid4().hex}") as part:
        digest, size = _fill(part, _pieces(reader, data, page_encoding(data, charset, xhtml=xhtml), end), TEXT_MAX_BYTES)
        affordable(size)
        _in_time(end)
        return PageText(Saved(f"{folder}/{part.commit()}", digest, size), reader.chars)
