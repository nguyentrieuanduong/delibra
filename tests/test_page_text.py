"""The text copy of a web page (WP1): complete, readable in parts, bounded, and never worse than no text."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import re
import time
from types import SimpleNamespace

import pytest

from app import browser_env, page_text
from app.browser_fetch import Browser, BrowserResult
from app.coding import DownloadPolicy
from app.download_fetch import FetchError
from app.download_manager import DownloadManager
from app.download_rules import header_charset, known_charset
from app.download_store import DownloadStore, render_status
from app.page_text import LINE_CHARS, page_encoding, publish_text
from app.storage import StorageError
from tests.test_download_recovery import PDF, project_with, request, run, server_fetcher

URL = "http://files.test/v1/guide"


def copy(tmp_path: Path, page: str | bytes, *, url: str = URL, leaf: str = "guide.html", charset: str | None = None,
         affordable=lambda amount: None):
    folder = tmp_path / "raw"
    folder.mkdir(exist_ok=True)
    data = page.encode() if isinstance(page, str) else page
    made = publish_text(tmp_path, f"raw/{leaf}", data, url, "D1", charset=charset, affordable=affordable)
    return (tmp_path / made.file.path).read_text("utf-8"), made


def test_the_text_keeps_what_the_page_says(tmp_path: Path) -> None:
    text, made = copy(tmp_path, """<html><head><title>A &amp; B</title><style>p{}</style></head><body><h2>Prices</h2>
      <p>See the <a href="/list?a=1">full list</a>.<br>Next line</p>
      <ul><li>one<li><p>two</p><ol start="3"><li>three</li></ol></ul>
      <table><tr><th>Name<th>EUR|USD<tr><td>x<td><div>5</div></table>
      <pre>if a:\n    b  = "```"</pre><script>var hidden = 1</script><noscript>turn it on</noscript>
      <img src="data:image/png;base64,AAAA" alt="a chart"><iframe src="/frame"></iframe>
      <a href="javascript:x()">run</a> <a href="#top">top</a><template>not shown</template></body>""")
    assert made.file.path == "raw/guide.text.md"
    assert text.startswith("Page title: A & B\n\n## Prices\n\nSee the [full list](http://files.test/list?a=1).\nNext line\n\n")
    assert "- one\n- two\n  3. three\n" in text
    assert "| Name | EUR\\|USD |\n|---|---|\n| x | 5 |\n" in text
    assert '````\nif a:\n    b  = "```"\n````\n' in text
    assert "[image: a chart] [frame](http://files.test/frame) run top" in text
    for gone in ("hidden", "turn it on", "not shown", "data:", "javascript:"):
        assert gone not in text


def test_one_very_long_line_becomes_readable_lines_and_loses_nothing(tmp_path: Path) -> None:
    words = [f"word{n}" for n in range(30_000)]
    long = "x" * 900
    text, made = copy(tmp_path, f"<p>{' '.join(words)} {long} <a href='/end'>end</a></p>")
    assert text.split() == [*words, long, "[end](http://files.test/end)"]
    assert all(len(line) <= LINE_CHARS for line in text.splitlines() if line != long)
    assert made.chars == sum(map(len, words)) + len(long) + 3


def test_a_table_that_lays_out_the_page_or_has_long_cells_is_read_as_blocks(tmp_path: Path) -> None:
    text, _ = copy(tmp_path, "<table><tr><td>menu<td><h1>Title</h1><table><tr><td>a<td>b</table><p>body</table>"
                             f"<table><tr><td>{'long ' * 200}<td>short</table>")
    assert "menu\n\n# Title\n\n| a | b |\n" in text and "\nbody\n" in text and "\nshort\n" in text
    assert all(len(line) <= LINE_CHARS for line in text.splitlines()) and text.count("long") == 200


@pytest.mark.parametrize(("page", "url", "link"), [
    ('<base href="/manual/"><a href="install">x</a>', "http://files.test/v1/guide", "http://files.test/manual/install"),
    ('<base href="m/"><base href="/no/"><a href="i">x</a>', "http://files.test/new/page", "http://files.test/new/m/i"),
    ('<a href="a b(1)">x</a>', URL, "http://files.test/v1/a%20b%281%29"),
    ('<base href="http://["><a href="i">x</a>', URL, "http://files.test/v1/i"),
    ('<base href=""><base href="/other/"><a href="i">x</a>', URL, "http://files.test/v1/i"),
    ('<base target="_top"><base href="/m/"><a href="i">x</a>', URL, "http://files.test/m/i"),
    ('<a href="chapter\u2003one%20two">x</a>', URL, "http://files.test/v1/chapter%E2%80%83one%20two"),
    # As `new URL(link, base)` gives them: an empty part of a path is part of the address.
    ('<a href="a//b">x</a>', URL, "http://files.test/v1/a//b"),
    ('<a href="a/b">x</a>', URL, "http://files.test/v1/a/b"),
    ('<a href="../a//b/">x</a>', URL, "http://files.test/a//b/"),
    ('<a href="a//../b">x</a>', URL, "http://files.test/v1/a/b"),
    ('<a href="./x//./y">x</a>', URL, "http://files.test/v1/x//y"),
    ('<a href="../../../z//">x</a>', URL, "http://files.test/z//"),
    ('<a href="a//..">x</a>', URL, "http://files.test/v1/a/"),
    ('<a href="a//?x=//y#z//w">x</a>', URL, "http://files.test/v1/a//?x=//y#z//w"),
    ('<a href="/r//s">x</a>', URL, "http://files.test/r//s"),
    ('<a href="//other.test/a//b">x</a>', URL, "http://other.test/a//b"),
    ('<a href="http:foo//x">x</a>', URL, "http://files.test/v1/foo//x"),
    ('<a href="?q=1">x</a>', "http://files.test/a//b/c", "http://files.test/a//b/c?q=1"),
    ('<a href="../d">x</a>', "http://files.test/a//b/c", "http://files.test/a//d"),
    ('<base href="m//n/"><a href="i">x</a>', URL, "http://files.test/v1/m//n/i"),
    ('<a href="a//b">x</a>', "http://files.test", "http://files.test/a//b"),
    ('<a href="../i">x</a>', "http://files.test/a/b/../c/d", "http://files.test/a/i"),
])
def test_links_are_complete_addresses(tmp_path: Path, page: str, url: str, link: str) -> None:
    assert copy(tmp_path, page, url=url)[0] == f"[x]({link})\n\n"


@pytest.mark.parametrize(("page", "text"), [
    ('<a href="/g"><h2>Install</h2></a>', "## [Install](http://files.test/g)\n\n"),
    ('<a href="/g"><div><h3>One</h3><p>two</p></div></a><p>three', "### [One](http://files.test/g)\n\ntwo\n\nthree\n\n"),
    ('<p><code><a href="/f">foo</a>()</code> <a href="/g"><code>bar</code></a>', "foo() [bar](http://files.test/g)\n\n"),
    ('<p><code>x<p><a href="/g">y</a>', "x\n\n[y](http://files.test/g)\n\n"),  # never closed
    ('<p>See <a href="/g"><img src="i.png"></a> now', "See <http://files.test/g> now\n\n"),  # nothing names it
    ('<a href="/g"><div><img src="i.png"></div></a><a href="/h">', "<http://files.test/g><http://files.test/h>\n\n"),
    ('<a href="/g"><img src="i.png"><h3>One</h3><p>two</p></a>', "### [One](http://files.test/g)\n\ntwo\n\n"),
    ('<table><tr><td><a href="/g"><img></a><td>b</table>', "| <http://files.test/g> | b |\n|---|---|\n\n"),
])
def test_links_around_blocks_stay_and_links_inside_code_do_not(tmp_path: Path, page: str, text: str) -> None:
    assert copy(tmp_path, page)[0] == text


@pytest.mark.parametrize("around", ["<p>{}</p>", "<table><tr><td>{}<td>" + "b " * 100 + "</table>", "<ul><li>{}</ul>",
                                    "<h2>{}</h2>", "<ol><li>" * 9 + "{}"])
@pytest.mark.parametrize("length", [300, 470, 480, 490, 495, 499, 500])
def test_a_link_never_makes_its_line_longer_than_its_address(tmp_path: Path, around: str, length: int) -> None:
    address = "https://example.org/".ljust(length, "x")
    text, _ = copy(tmp_path, around.format(f'before<a href="{address}">alphabet soup foo bar</a>, <a href="{address}"><img></a>'
                                           f'<iframe src="{address}"></iframe>after'))
    assert max(map(len, text.splitlines())) <= LINE_CHARS
    assert text.count(address) == 3 and len(re.findall(rf"(?<![^\s(<]){address}(?![^\s)>])", text)) == 3
    assert "alphabet soup foo bar]" in " ".join(text.split()) and "after" in text


@pytest.mark.parametrize(("page", "text"), [
    ('<p>Run <code>echo "a  b"</code>  now', 'Run echo "a  b" now\n\n'),
    ("<p><code>a\tb\xa0\xa0c</code>", "a\tb\xa0\xa0c\n\n"),
    ("<p><code><span>if</span>  <span>x</span></code>", "if  x\n\n"),
    ("<p><code>if a:\r\n    b  = 1\n\n</code>then", "if a:\n    b  = 1\nthen\n\n"),
    ('<p><a href="/g"><code>a  b</code></a> <code>c  <a href="/f">d  e</a></code>',
     "[a  b](http://files.test/g) c  d  e\n\n"),
    ('<table><tr><td><code>a  b\n  c</code><td>x  y</table>', "| a  b   c | x y |\n|---|---|\n\n"),
    ('<p><a href="/g"><code> </code></a>x', "<http://files.test/g> x\n\n"),
])
def test_inline_code_keeps_its_spaces(tmp_path: Path, page: str, text: str) -> None:
    copy(tmp_path, page)
    assert (tmp_path / "raw/guide.text.md").read_bytes().decode() == text


def test_inline_code_is_cut_only_when_it_is_longer_than_a_line(tmp_path: Path) -> None:
    short, long = "x  y " * 60 + "z", "p  q " * 500 + "r"
    text, _ = copy(tmp_path, f"<p>{'word ' * 60}<code>{short}</code> {'word ' * 60}<code>{long}</code>")
    assert short in text and max(map(len, text.splitlines())) <= LINE_CHARS
    assert long in text.replace("\n", "")  # cut after a space, which stays


@pytest.mark.parametrize(("page", "text"), [
    ('<script src="file.js"/>var debug=0;</script><p>hello</p>', "hello"),
    ('<script src="f.js"/>if (a<b) "<!-- </p><a "</script><p>hello', "hello"),
    ('<style media="x"/>p{}</style><p>hello', "hello"),
    ('<svg><style/><path/><script href="x"/></svg><p>hello', "hello"),
    ('<svg><style/><p>hello<script src="f.js"/>var debug</script>', "hello"),  # <p> ends a drawing nobody closed
    ('<svg><foreignObject><script/>var debug</script></foreignObject><style/></svg>hello', "hello"),
    ('<math><mi>x</mi></math><script/>var debug</script>', "x"),
])
def test_a_slash_does_not_end_a_script(tmp_path: Path, page: str, text: str) -> None:
    said, made = copy(tmp_path, page)
    assert said.split() == [text] and made.chars == len(text)


def test_titles_and_wide_tables_keep_the_line_limit(tmp_path: Path) -> None:
    text, _ = copy(tmp_path, f"<title>{'word ' * 400}</title><table><tr><th>one{'<th>' * 129}<tr><td>two</table>")
    assert max(map(len, text.splitlines())) <= LINE_CHARS and text.count("word") == 400
    assert "one" in text and "two" in text


@pytest.mark.parametrize("around", ["{}", "<table><tr><td>{}<td>b</table>", "<table><tr><td>{}</table>"])
def test_links_with_no_space_between_them_are_wrapped(tmp_path: Path, around: str) -> None:
    links = "".join(f'<a href="p/{n}">item{n}</a>' for n in range(40))
    text, _ = copy(tmp_path, around.format(links))
    assert "".join(text.split()).startswith("".join(f"[item{n}](http://files.test/v1/p/{n})" for n in range(40)))
    assert max(map(len, text.splitlines())) <= LINE_CHARS and "\0" not in text


def test_words_without_spaces_are_read_in_time(tmp_path: Path) -> None:
    began = time.monotonic()
    copy(tmp_path, f"<p>{' '.join(['x' * 600] * 15_000)}</p>")  # 9 MB
    assert time.monotonic() - began < 10


def test_short_links_in_a_row_stay_on_one_line(tmp_path: Path) -> None:
    assert copy(tmp_path, '<p>a\0b<a href="/g">x</a><a href="/h">y</a>c')[0] == (
        "ab[x](http://files.test/g)[y](http://files.test/h)c\n\n")
    assert copy(tmp_path, '<table><tr><td><a href="/g">x</a>|<td>b</table>')[0].startswith("| [x](http://files.test/g)\\| | b |\n")


@pytest.mark.parametrize(("page", "code"), [
    ("<pre><code>\nalpha\n\n</code></pre>", "\nalpha\n\n"),
    ("<pre>\n\nalpha\n\n</pre>", "\nalpha\n\n"),  # as browsers do, the line end right after <pre> is not code
    ("<pre>\r\nalpha</pre>", "alpha\n"),
])
def test_code_keeps_its_blank_lines(tmp_path: Path, page: str, code: str) -> None:
    folder = tmp_path / "raw"
    copy(tmp_path, page)
    assert (folder / "guide.text.md").read_bytes().decode() == f"```\n{code}```\n\n"


def test_the_count_holds_everything_the_page_says(tmp_path: Path) -> None:
    text, made = copy(tmp_path, '<title>Guide</title><a href="/long/address"><img alt="Map"></a>')
    assert "Guide" in text and "Map" in text and made.chars == 8


def test_only_what_is_written_counts_toward_the_limit(tmp_path: Path) -> None:
    # 50,000 links that touch: 20,950,001 bytes of text, just below the limit.
    _, made = copy(tmp_path, "<p>" + f'<a href="/{"x" * 393}">a</a>' * 50_000, url="https://example.org/")
    assert 20_900_000 < made.file.size < page_text.TEXT_MAX_BYTES
    # Indentation is not written either.
    _, made = copy(tmp_path, ("<b>a</b>\n" + " " * 1000) * 10_000 + f'<a href="/{"x" * 1000}">a</a> ' * 9_000,
                   url="https://example.org/" + "y" * 100)
    assert made.chars == 19_000


def test_a_long_paragraph_counts_once_toward_the_limit(tmp_path: Path) -> None:
    _, made = copy(tmp_path, b"<p>" + b"word " * 3_600_000)  # 18 MB
    assert made.chars == 4 * 3_600_000 and made.file.size < page_text.TEXT_MAX_BYTES


@pytest.mark.parametrize(("data", "charset", "text"), [
    ("caf\xe9 \u201cq\u201d".encode("cp1252"), "cp1252", "caf\xe9 \u201cq\u201d"),
    (b'<meta charset="windows-1251">' + "\u0446\u0435\u043d\u0430".encode("cp1251"), None, "\u0446\u0435\u043d\u0430"),
    ("caf\xe9".encode("cp1252"), None, "caf\xe9"), ("gi\xe1 v\xe0ng".encode(), None, "gi\xe1 v\xe0ng"),
    ("\ufeffgi\xe1".encode("utf-16"), "cp1252", "gi\xe1"), (b'<meta charset="utf-16">ok', None, "ok"),
    ("<!--<meta charset=windows-1252>--><meta charset=utf-8>gi\xe1".encode(), None, "gi\xe1"),
    ("<script>'<meta charset=windows-1252>'</script><meta name=x content='charset=cp1252'>gi\xe1".encode(), None, "gi\xe1"),
    (b"<meta http-equiv=Content-Type content='text/html; charset=windows-1251'>" + "\u0446".encode("cp1251"), None, "\u0446"),
])
def test_the_page_is_read_in_its_own_encoding(tmp_path: Path, data: bytes, charset: str | None, text: str) -> None:
    assert copy(tmp_path, data, charset=charset)[0].strip("\ufeff\n") == text


def test_only_text_encodings_can_be_named() -> None:
    assert header_charset('text/html; Charset="ISO-8859-1"') == "cp1252" and header_charset("text/html") is None
    for name in ("unicode_escape", "zlib", "idna", "utf-7", "../x", ""):
        assert known_charset(name) is None
    assert page_encoding(b"x", None) == "utf-8"


def test_a_page_that_would_grow_or_stall_is_stopped_and_leaves_nothing(tmp_path: Path, monkeypatch) -> None:
    links = b'<base href="/' + b"b" * 1000 + b'/">' + b"<a href=x>x</a>" * 200_000  # 3 MB that say 200 MB
    began = time.monotonic()
    with pytest.raises(FetchError, match="20 MB"):
        copy(tmp_path, links)
    with pytest.raises(FetchError, match="too large"):
        copy(tmp_path, b"<a " + b"x" * 9 * 2**20)
    with pytest.raises(FetchError, match="20 MB limit for a text copy"):
        copy(tmp_path, b"x" * (page_text.HTML_MAX_BYTES + 1))
    assert time.monotonic() - began < 20

    def poor(amount: int) -> None:
        raise FetchError("run download budget exhausted")

    with pytest.raises(FetchError, match="budget"):
        copy(tmp_path, "<p>x</p>", affordable=poor)
    monkeypatch.setattr(page_text, "TEXT_SECONDS", -1)
    with pytest.raises(FetchError, match="too long"):
        copy(tmp_path, "<p>x</p>")
    assert list((tmp_path / "raw").iterdir()) == []


def test_time_that_runs_out_at_the_end_still_counts(tmp_path: Path, monkeypatch) -> None:
    now, really = [0.0], page_text._Reader.finish

    def finish(self) -> None:
        really(self)
        now[0] = page_text.TEXT_SECONDS + 1

    monkeypatch.setattr(page_text, "time", SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr(page_text._Reader, "finish", finish)
    with pytest.raises(FetchError, match="too long"):
        copy(tmp_path, "<p>x</p>")
    assert list((tmp_path / "raw").iterdir()) == []


def test_another_programs_file_is_never_removed(tmp_path: Path) -> None:
    (tmp_path / "raw").mkdir()
    (tmp_path / "raw/.part-D1-text").write_text("not Delibra's")
    copy(tmp_path, "<p>x</p>")
    assert sorted(path.name for path in (tmp_path / "raw").iterdir()) == [".part-D1-text", "guide.text.md"]


def test_names_keep_the_limit_and_no_file_is_replaced(tmp_path: Path) -> None:
    (tmp_path / "raw").mkdir()
    leaf = "n" * 56
    for wanted in ("a.text.md", "a.text-2.md"):
        (tmp_path / "raw/a.text.md").exists() or (tmp_path / "raw/a.text.md").write_text("the user's")
        assert copy(tmp_path, "<p>x</p>", leaf="a.html")[1].file.path != "raw/a.text.md"
    first, second = (copy(tmp_path, "<p>x</p>", leaf=leaf)[1].file.path for _ in range(2))
    assert first != second and all(len(Path(path).name) <= 64 for path in (first, second))
    assert (tmp_path / "raw/a.text.md").read_text() == "the user's"


# ----- in a download
def status(record) -> dict:
    return json.loads(render_status([record]))["requests"][0]


@pytest.mark.asyncio
async def test_a_downloaded_page_has_its_text_before_it_is_reported(tmp_path: Path, monkeypatch) -> None:
    store, records, settings = project_with(tmp_path, page_capture=False)
    page = '<base href="../m/"><p>caf\xe9 <a href="i">x</a></p>'.encode("cp1252")
    manager = DownloadManager(settings, {}, fetcher=server_fetcher({
        "/old": (302, {"Location": "/v1/page.html"}, b""),
        "/v1/page.html": (200, {"Content-Type": "text/html; charset=windows-1252"}, page)}))
    seen, really = [], DownloadStore.update

    def update(self, rid, **changes):
        record = really(self, rid, **changes)
        if record.state == "downloaded":
            seen.append(record.text)
        return record

    monkeypatch.setattr(DownloadStore, "update", update)
    record = await run(manager, store, records, request(records, "http://files.test/old").id)
    text = (store.project_path / record.text["path"]).read_text("utf-8")
    assert text == "caf\xe9 [x](http://files.test/m/i)\n\n" and None not in seen
    assert (status(record)["text"], status(record)["text_chars"]) == (record.text["path"], 5)
    assert records.load().run_bytes == {"1": len(page) + record.text["size"]} and records.load().reservations == {}


@pytest.mark.asyncio
@pytest.mark.parametrize(("encoding", "mark", "media"), [
    ("utf-16-le", b"\xff\xfe", "text/html; charset=utf-16"), ("utf-16-be", b"\xfe\xff", "text/html"),
    ("utf-16-be", b"\xfe\xff", ""), ("utf-16-le", b"", "text/html; charset=utf-16le"),
    ("utf-16-le", b"", "text/html; charset=utf-16"), ("utf-16-be", b"", "text/html; charset=utf-16be"),
    ("utf-16-be", b"\xfe\xff", "text/html; charset=utf-16")])
async def test_a_utf_16_page_is_a_web_page_with_a_text(tmp_path: Path, encoding: str, mark: bytes, media: str) -> None:
    store, records, settings = project_with(tmp_path, page_capture=False)
    page = mark + "<html><p>gi\xe1</p></html>".encode(encoding)
    manager = DownloadManager(settings, {}, fetcher=server_fetcher({"/v1/page": (200, {"Content-Type": media}, page)}))
    record = await run(manager, store, records, request(records, "http://files.test/v1/page").id)
    assert record.detected_type == "html" and status(record)["text_chars"] == 3
    assert (store.project_path / record.text["path"]).read_text("utf-8") == "gi\xe1\n\n"


class Finished:
    """A hidden browser whose finished page says more than the server's."""

    def __init__(self, tmp_path: Path, before=lambda: None) -> None:
        self.file, self.before, self.calls = tmp_path / "finished", before, 0

    async def __call__(self, browser, url, **options):
        self.calls += 1
        self.before()
        self.file.write_text('<meta charset="windows-1252"><base href="/m/"><p>gi\xe1 <a href="i">x</a></p>', "utf-8")
        return await options["use"](BrowserResult(url, self.file))


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", [None, "text", "budget"])
async def test_a_captured_pages_text_comes_from_the_finished_page(tmp_path: Path, monkeypatch, fault) -> None:
    monkeypatch.setattr(browser_env, "installed", lambda home: Browser(Path("/x"), Path("/x")))
    store, records, settings = project_with(tmp_path, page_capture=True)
    if fault == "text":
        monkeypatch.setattr(page_text, "TEXT_SECONDS", -1)
    if fault == "budget":
        really = page_text.publish_text

        def poor(*args, affordable, **options):
            return really(*args, affordable=lambda amount: affordable(3 * 1024**3), **options)

        monkeypatch.setattr(page_text, "publish_text", poor)
    manager = DownloadManager(settings, {}, browse=Finished(tmp_path),
                              fetcher=server_fetcher({"/page.html": (200, {}, b"<html>s</html>")}))
    record = await run(manager, store, records, request(records, "http://files.test/page.html").id)
    kept = sum(path.stat().st_size for path in (store.project_path / "raw/files.test").iterdir())
    assert record.state == "downloaded" and record.path == "raw/files.test/page.page.html"
    assert records.load().run_bytes == {"1": kept} and records.load().reservations == {}
    if fault is None:
        assert record.text["path"] == "raw/files.test/page.text.md"
        assert (store.project_path / record.text["path"]).read_text("utf-8") == "gi\xe1 [x](http://files.test/m/i)\n\n"
    else:
        reason = {"text": "it took too long", "budget": "run download budget exhausted"}[fault]
        assert record.text is None and status(record)["text_warning"] == f"No text copy: {reason}"
        assert "text" not in status(record) and "text_chars" not in status(record)


@pytest.mark.asyncio
async def test_a_captured_page_and_its_end_are_saved_in_one_write(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(browser_env, "installed", lambda home: Browser(Path("/x"), Path("/x")))
    store, records, settings = project_with(tmp_path, page_capture=True)
    stops, really = [], DownloadStore.update

    def update(self, rid, **changes):
        before = self.path.read_bytes()
        record = really(self, rid, **changes)
        if changes.get("text") is not None:
            stops.extend((before, self.path.read_bytes()))
        return record

    monkeypatch.setattr(DownloadStore, "update", update)
    manager = DownloadManager(settings, {}, browse=Finished(tmp_path),
                              fetcher=server_fetcher({"/page.html": (200, {}, b"<html>s</html>")}))
    done = await run(manager, store, records, request(records, "http://files.test/page.html", convert=True).id)
    assert len(stops) == 2  # the text is named once
    kept = 14 + done.size + done.text["size"]
    for stop, (state, charged, path, has_text) in zip(stops, (
            ("downloading", 14, "raw/files.test/page.html", False), ("downloaded", kept, done.path, True)), strict=True):
        records.path.write_bytes(stop)
        assert records.get("D1").state == state
        DownloadManager(settings, {}).recover(store.root)
        record = records.get("D1")
        assert (record.state, record.path, record.text is not None) == ("downloaded", path, has_text)
        assert (records.load().run_bytes, records.load().reservations) == ({"1": charged}, {})
        assert (record.convert_state, record.convert_reason) == ("failed", "interrupted by restart")  # offered again


@pytest.mark.asyncio
@pytest.mark.parametrize("reached_the_disk", [False, True])
async def test_a_capture_whose_write_fails_keeps_only_what_the_record_names(
    tmp_path: Path, monkeypatch, reached_the_disk: bool
) -> None:
    monkeypatch.setattr(browser_env, "installed", lambda home: Browser(Path("/x"), Path("/x")))
    store, records, settings = project_with(tmp_path, page_capture=True)
    really, failed = DownloadStore.update, []

    def update(self, rid, **changes):
        if changes.get("capture") is None or failed:
            return really(self, rid, **changes)
        failed.append(rid)
        if reached_the_disk:
            really(self, rid, **changes)
        raise OSError("disk full")

    monkeypatch.setattr(DownloadStore, "update", update)
    manager = DownloadManager(settings, {}, browse=Finished(tmp_path),
                              fetcher=server_fetcher({"/page.html": (200, {}, b"<html><p>s</html>")}))
    record = await run(manager, store, records, request(records, "http://files.test/page.html").id)
    files = {path.name: path.stat().st_size for path in (store.project_path / "raw/files.test").iterdir()}
    assert failed and record.state == "downloaded" and record.text["path"].rpartition("/")[2] in files
    assert set(files) == {"page.html", "page.text.md", *(["page.page.html"] if reached_the_disk else [])}
    assert (record.capture is not None) == reached_the_disk
    assert records.load().run_bytes == {"1": sum(files.values())} and records.load().reservations == {}


@pytest.mark.asyncio
async def test_a_stop_on_either_side_of_the_last_write_charges_what_is_kept(tmp_path: Path, monkeypatch) -> None:
    store, records, settings = project_with(tmp_path, page_capture=False)
    stops, really = [], DownloadStore.update

    def update(self, rid, **changes):
        last = changes.get("state") == "downloaded"
        if last:
            stops.append(self.path.read_bytes())
        record = really(self, rid, **changes)
        if last:
            stops.append(self.path.read_bytes())
        return record

    monkeypatch.setattr(DownloadStore, "update", update)
    page = b"<html><p>words</p></html>"
    manager = DownloadManager(settings, {}, fetcher=server_fetcher({"/page.html": (200, {}, page)}))
    done = await run(manager, store, records, request(records, "http://files.test/page.html").id)
    for stop, (charged, has_text) in zip(stops, ((len(page), False), (len(page) + done.text["size"], True)), strict=True):
        records.path.write_bytes(stop)
        DownloadManager(settings, {}).recover(store.root)
        record = records.get("D1")
        assert (record.state, record.path) == ("downloaded", "raw/files.test/page.html")
        assert (records.load().run_bytes, records.load().reservations) == ({"1": charged}, {})
        assert (record.text is not None, "Delibra stopped" in (record.text_warning or "")) == (has_text, not has_text)


@pytest.mark.asyncio
@pytest.mark.parametrize("reached_the_disk", [False, True])
async def test_a_last_write_that_fails_keeps_only_what_the_record_names(tmp_path: Path, monkeypatch, reached_the_disk) -> None:
    store, records, settings = project_with(tmp_path, page_capture=False)
    really = DownloadStore.update

    def update(self, rid, **changes):
        if changes.get("state") != "downloaded":
            return really(self, rid, **changes)
        if reached_the_disk:
            really(self, rid, **changes)
        raise OSError("disk full")

    monkeypatch.setattr(DownloadStore, "update", update)
    manager = DownloadManager(settings, {}, fetcher=server_fetcher({"/page.html": (200, {}, b"<html>s</html>")}))
    rid = request(records, "http://files.test/page.html").id
    manager._enqueue(store.project.id, store.project_path, records, rid)
    await manager.idle()
    files = {path.name: path.stat().st_size for path in (store.project_path / "raw/files.test").iterdir()}
    assert set(files) == ({"page.html", "page.text.md"} if reached_the_disk else {"page.html"})
    assert records.load().run_bytes == {"1": sum(files.values())} and records.load().reservations == {}
    assert (records.get(rid).text is not None) == reached_the_disk


@pytest.mark.asyncio
@pytest.mark.parametrize("capture", [False, True])
@pytest.mark.parametrize("reached_the_disk", [False, True])
async def test_one_failed_last_write_still_reports_the_page(
    tmp_path: Path, monkeypatch, reached_the_disk: bool, capture: bool
) -> None:
    monkeypatch.setattr(browser_env, "installed", lambda home: Browser(Path("/x"), Path("/x")))
    store, records, settings = project_with(tmp_path, page_capture=capture)
    really, failed = DownloadStore.update, []

    def update(self, rid, **changes):
        if changes.get("state") != "downloaded" or failed:
            return really(self, rid, **changes)
        failed.append(rid)
        if reached_the_disk:
            really(self, rid, **changes)
        raise OSError("busy")

    monkeypatch.setattr(DownloadStore, "update", update)
    manager = DownloadManager(settings, {}, browse=Finished(tmp_path),
                              fetcher=server_fetcher({"/page.html": (200, {}, b"<html><p>s</html>")}))
    record = await run(manager, store, records, request(records, "http://files.test/page.html").id)
    shown, files = status(record), {path.name: path.stat().st_size for path in (store.project_path / "raw/files.test").iterdir()}
    assert failed and shown["state"] == "downloaded" and shown["path"].rpartition("/")[2] in files
    if reached_the_disk or capture:  # a capture that failed leaves the server's file, whose own end is written next
        assert shown["text"].rpartition("/")[2] in files and "text_warning" not in shown
    else:
        assert set(files) == {"page.html"} and shown["text_warning"] == "No text copy: it could not be saved"
    assert records.load().run_bytes == {"1": sum(files.values())} and records.load().reservations == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("capture", [False, True])
@pytest.mark.parametrize("fault", ["reserve", "release", "every release", "last write"])
async def test_a_text_that_was_not_kept_is_never_charged(tmp_path: Path, monkeypatch, fault: str, capture: bool) -> None:
    """Whichever write of its charge fails, before a restart and after one."""

    monkeypatch.setattr(browser_env, "installed", lambda home: Browser(Path("/x"), Path("/x")))
    store, records, settings = project_with(tmp_path, page_capture=capture)
    reserve, release, publish = DownloadStore.reserve, DownloadStore.release, page_text.publish_text
    update, making, failed = DownloadStore.update, [], []

    def publish_text(*args, **options):
        making.append(1)
        if "release" in fault:
            options["affordable"](5)
            raise FetchError("it took too long")
        return publish(*args, **options)

    def reserving(self, key, amount, rid):
        granted = reserve(self, key, amount, rid)  # saved, and then an error
        if fault == "reserve" and making and not failed:
            failed.append(1)
            raise OSError("busy")
        return granted

    def releasing(self, key, amount, rid):
        if "release" in fault and making and amount > 0 and (not failed or fault == "every release"):
            failed.append(1)
            raise OSError("busy")
        return release(self, key, amount, rid)

    def updating(self, rid, **changes):
        if fault == "last write" and changes.get("state") == "downloaded":
            failed.append(1)
            raise OSError("busy")
        return update(self, rid, **changes)

    monkeypatch.setattr(page_text, "publish_text", publish_text)
    monkeypatch.setattr(DownloadStore, "reserve", reserving)
    monkeypatch.setattr(DownloadStore, "release", releasing)
    monkeypatch.setattr(DownloadStore, "update", updating)
    manager = DownloadManager(settings, {}, browse=Finished(tmp_path),
                              fetcher=server_fetcher({"/page.html": (200, {}, b"<html><p>s</html>")}))
    rid = request(records, "http://files.test/page.html").id
    manager._enqueue(store.project.id, store.project_path, records, rid)
    await manager.idle()
    assert making

    def check() -> None:
        files = {path.name: path.stat().st_size for path in (store.project_path / "raw/files.test").iterdir()}
        assert not any(name.endswith(".text.md") for name in files) and records.get(rid).text is None
        assert records.load().run_bytes == {"1": sum(files.values())} and records.load().reservations == {}

    check()
    assert (records.get(rid).state == "downloaded") == (fault != "last write")
    DownloadManager(settings, {}).recover(store.root)
    check()
    assert records.get(rid).state == "downloaded" and records.get(rid).text_warning


@pytest.mark.asyncio
@pytest.mark.parametrize("end_fails", [False, True])
async def test_a_failed_text_keeps_the_charge_of_what_the_browser_received(tmp_path: Path, monkeypatch, end_fails: bool) -> None:
    monkeypatch.setattr(browser_env, "installed", lambda home: Browser(Path("/x"), Path("/x")))
    store, records, settings = project_with(tmp_path, page_capture=True)

    async def browse(browser, url, *, budget, **options):  # received 1,000 bytes, and gave no page
        await budget.reserve(1000)
        raise FetchError("the page did not open")

    update, finish = DownloadStore.update, DownloadStore.finish_reservation

    def publish_text(*args, affordable, **options):
        affordable(5)
        raise FetchError("it took too long")

    def updating(self, rid, **changes):
        if end_fails and changes.get("state") == "downloaded":
            raise OSError("busy")
        return update(self, rid, **changes)

    def finishing(self, *args, **options):
        if end_fails:
            raise OSError("busy")
        return finish(self, *args, **options)

    monkeypatch.setattr(page_text, "publish_text", publish_text)
    monkeypatch.setattr(DownloadStore, "update", updating)
    monkeypatch.setattr(DownloadStore, "finish_reservation", finishing)
    manager = DownloadManager(settings, {}, browse=browse, fetcher=server_fetcher({"/page.html": (200, {}, b"<html>s</html>")}))
    rid = request(records, "http://files.test/page.html").id
    manager._enqueue(store.project.id, store.project_path, records, rid)
    await manager.idle()
    page = b"<html>s</html>"
    if not end_fails:
        assert records.get(rid).state == "downloaded" and records.load().run_bytes == {"1": len(page) + 1000}
    else:  # nothing could be saved: what is held stays on record, for the restart to give back
        assert records.load().reservations[rid] > 1000
        DownloadManager(settings, {}).recover(store.root)
        assert records.load().run_bytes == {"1": len(page)}
    assert records.load().reservations == {}


@pytest.mark.asyncio
async def test_a_failed_capture_that_could_not_be_given_back_is_not_charged(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(browser_env, "installed", lambda home: Browser(Path("/x"), Path("/x")))
    store, records, settings = project_with(tmp_path, page_capture=True)
    update, failed = DownloadStore.update, []

    def updating(self, rid, **changes):
        if changes.get("capture") is not None:
            failed.append("write")
            raise OSError("busy")
        return update(self, rid, **changes)

    def releasing(self, key, amount, rid):
        if amount > 0:
            failed.append("release")
            raise OSError("busy")

    monkeypatch.setattr(DownloadStore, "update", updating)
    monkeypatch.setattr(DownloadStore, "release", releasing)
    manager = DownloadManager(settings, {}, browse=Finished(tmp_path),
                              fetcher=server_fetcher({"/page.html": (200, {}, b"<html><p>s</html>")}))
    record = await run(manager, store, records, request(records, "http://files.test/page.html").id)
    files = {path.name: path.stat().st_size for path in (store.project_path / "raw/files.test").iterdir()}
    assert failed == ["write", "release"] and set(files) == {"page.html", "page.text.md"} and record.text
    assert records.load().run_bytes == {"1": sum(files.values())} and records.load().reservations == {}


@pytest.mark.asyncio
async def test_a_cancelled_text_leaves_no_file_and_no_charge(tmp_path: Path, monkeypatch) -> None:
    store, records, settings = project_with(tmp_path, page_capture=False)
    really = page_text.publish_text
    manager = DownloadManager(settings, {}, fetcher=server_fetcher({"/page.html": (200, {}, b"<html>s</html>")}))

    def published(*args, **options):
        made = really(*args, **options)
        for task in manager._tasks:
            task.get_loop().call_soon_threadsafe(task.cancel)
        time.sleep(0.2)
        return made

    monkeypatch.setattr(page_text, "publish_text", published)
    await run(manager, store, records, request(records, "http://files.test/page.html").id)
    assert [path.name for path in (store.project_path / "raw/files.test").iterdir()] == ["page.html"]
    assert records.load().run_bytes == {"1": 14}


@pytest.mark.asyncio
async def test_a_page_changed_meanwhile_gives_no_text(tmp_path: Path, monkeypatch) -> None:
    store, records, settings = project_with(tmp_path, page_capture=False)
    manager = DownloadManager(settings, {}, fetcher=server_fetcher({"/page.html": (200, {}, b"<html>s</html>")}))
    really = DownloadStore.update

    def update(self, rid, **changes):
        record = really(self, rid, **changes)
        if changes.get("path") and changes.get("state") is None:
            (store.project_path / changes["path"]).write_bytes(b"<p>the user's</p>")
        return record

    monkeypatch.setattr(DownloadStore, "update", update)
    record = await run(manager, store, records, request(records, "http://files.test/page.html").id)
    assert record.state == "downloaded" and record.text_warning == "No text copy: the page was changed meanwhile"


@pytest.mark.asyncio
async def test_the_right_file_added_later_drops_the_wrong_pages_text(tmp_path: Path) -> None:
    store, records, settings = project_with(tmp_path)
    manager = DownloadManager(settings, {}, fetcher=server_fetcher({"/paper.pdf": (200, {}, b"<html>log in</html>")}))
    record = await run(manager, store, records, request(records, "http://files.test/paper.pdf").id)
    assert record.text["path"] == "raw/files.test/paper.text.md"

    async def chunks():
        yield PDF

    claimed = manager.claim_file(store.project_path, store.root, "D1", "paper.pdf")
    added = await manager.add_file(store.project.id, store.project_path, store.root, claimed, "paper.pdf", "", chunks())
    await manager.idle()
    assert added.path.endswith(".pdf") and added.text is None and "text" not in status(added)


def test_records_from_before_and_malformed_ones(tmp_path: Path) -> None:
    _store, records, _settings = project_with(tmp_path)
    request(records, "http://files.test/page.html")
    data = json.loads(records.path.read_text())
    for name in ("text", "text_warning", "charset"):
        del data["requests"][0][name]
    records.path.write_text(json.dumps(data))
    assert records.get("D1").text is None
    data["requests"][0]["text"] = {"path": 1, "chars": 2}
    records.path.write_text(json.dumps(data))
    with pytest.raises(StorageError):
        records.load()


# ----- when the hidden browser may open (WP-D3)
@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["default", "omitted", "off", "downloads off", "unreadable", "null", "[]", "no pack",
                                  "off while waiting", "downloads off while waiting", "unreadable while waiting"])
async def test_the_browser_opens_only_when_the_saved_settings_say_so(tmp_path: Path, monkeypatch, case: str) -> None:
    monkeypatch.setattr(browser_env, "installed",
                        lambda home: None if case == "no pack" else Browser(Path("/x"), Path("/x")))
    store, records, settings = project_with(tmp_path)
    manifest = store.root / "manifest.json"

    def change() -> None:
        saved = json.loads(manifest.read_text())
        downloads = next(part["downloads"] for part in (saved, *saved.values())
                         if isinstance(part, dict) and "downloads" in part)
        if case == "omitted":
            del downloads["page_capture"]
        elif case.startswith("off"):
            downloads["page_capture"] = False
        elif case.startswith("downloads off"):
            downloads["enabled"] = False
        manifest.write_text("{" if case.startswith("unreadable") else case if case in ("null", "[]") else json.dumps(saved))

    browser = Finished(tmp_path)
    manager = DownloadManager(settings, {}, browse=browser,
                              fetcher=server_fetcher({"/page.html": (200, {}, b"<html><p>s</html>")}))
    rid = request(records, "http://files.test/page.html").id
    if case.endswith("while waiting"):
        async with manager.changing_browser():
            manager._enqueue(store.project.id, store.project_path, records, rid)
            async with asyncio.timeout(10):
                while records.get(rid).capture_warning is None:  # it waits for the browser now
                    await asyncio.sleep(0.01)
            change()
        await manager.idle()
        assert "it is switched off, or the project's settings cannot be read" in records.get(rid).capture_warning
    else:
        if case not in ("default", "no pack"):
            change()
        await run(manager, store, records, rid)
    record = records.get(rid)
    assert browser.calls == (case in ("default", "omitted")) and record.state == "downloaded" and record.text


def test_capture_is_on_and_retry_off_until_changed() -> None:
    assert DownloadPolicy().page_capture and not DownloadPolicy().browser_retry
    assert DownloadPolicy.from_dict({"page_capture": False}).page_capture is False
