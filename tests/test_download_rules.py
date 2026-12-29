import hashlib
import io
import json
from pathlib import Path
import re
import time
import tracemalloc
import zipfile
import pytest
from app import download_rules as rules
from app.download_rules import (
    MASKED_URL, RequestError, converted_output, detect_type, downloads_prompt, executable_extension, is_executable,
    convert_prompt, is_public_address, parse_convert_request, parse_request, safe_host, safe_name,
    sanitize_filename, url_flags,
)

def request(**fields) -> bytes:
    return json.dumps(fields).encode()

def test_a_request_parses_and_trims() -> None:
    proposal = parse_request(request(url=" https://arxiv.org/pdf/1706.03762 ", purpose="paper"))
    assert (proposal.url, proposal.purpose, proposal.filename) == ("https://arxiv.org/pdf/1706.03762", "paper", None)

@pytest.mark.parametrize("data", [
    b"x" * (16 * 1024 + 1),
    b"\xff",
    b"[]",
    request(purpose="no url"),
    request(url="https://a.org", extra=1),
    request(url="https://a.org/" + "a" * 5000),
    request(url="https://a.org", purpose="p" * 501),
    request(url="https://a.org", filename="f" * 129),
    request(url=7),
    # Past Python's 4300-digit limit json.loads raises a plain ValueError.
    b'{"url": ' + b"9" * 5000 + b"}",
])
def test_bad_requests_are_refused(data: bytes) -> None:
    with pytest.raises(RequestError):
        parse_request(data)

@pytest.mark.parametrize("url", [
    "https://arxiv.org/pdf/1706.03762",
    "https://www.nature.com/articles/s41586-021-03819-2.pdf",
    "https://github.com/o/r/commit/" + "a" * 40,
    "https://example.com/attention_is_all_you_need_transformer_architecture_paper.pdf",
    "http://legacy.example.edu/~smith/thesis.pdf",
])
def test_ordinary_urls_pass(url: str) -> None:
    assert url_flags(url) == []

@pytest.mark.parametrize(("url", "rule"), [
    ("ftp://a.org/x", "scheme"),
    ("https://a.org:8443/x", "port"),
    ("https://u:p@a.org/x", "userinfo"),
    ("https://10.0.0.1/x", "host"),
    ("https://localhost/x", "host"),
    ("https://a.org/x?" + "q=" + "a" * 1100, "query-length"),
    ("https://a.org/x?k=ghp_" + "A1b2" * 9, "secret"),
    ("https://a.org/x?k=AKIA" + "ABCDEFGHIJKLMNOP", "secret"),
    ("https://a.org/x?to=me%40corp.com", "email"),
    ("https://a.org/x?d=" + "QmFzZTY0IGVuY29kZWQgc2VjcmV0IGRhdGEgZm9yIHRlc3Q1" + "Ab1" * 4, "encoded-blob"),
    ("https://a.org/" + "f" * 65, "encoded-blob"),
    ("https://" + "m" * 40 + ".evil.org/x", "encoded-blob"),
])
def test_risky_urls_are_flagged(url: str, rule: str) -> None:
    assert rule in url_flags(url)

def test_the_mask_names_nothing_from_the_url() -> None:
    # Plan review B3: a host label can carry the encoded data itself.
    assert MASKED_URL == "(URL hidden)"

@pytest.mark.parametrize(("hint", "url", "name"), [
    (None, "https://a.org/papers/x%20y.pdf", "x_y.pdf"),
    ("../../etc/passwd", "https://a.org/", "etc_passwd"),
    ("x" * 100 + ".pdf", "https://a.org/", "x" * 52 + ".pdf"),
    (None, "https://a.org/", "download"),
    (".hidden", "https://a.org/", "hidden"),
])
def test_filenames_are_sanitised(hint, url, name) -> None:
    assert sanitize_filename(hint, url) == name

def test_types_are_sniffed_and_executables_refused() -> None:
    assert detect_type(b"%PDF-1.7") == "pdf"
    assert detect_type(b"  <!DOCTYPE html><html>") == "html"
    assert detect_type("tiếng Việt".encode()) == "text"
    assert detect_type(b"\x00\x01\x02\xff") == "binary"
    assert all(is_executable(head) for head in (b"\x7fELF..", b"MZ\x90\x00", b"#!/bin/sh", b"\xcf\xfa\xed\xfe"))
    assert not is_executable(b"%PDF-1.7")

@pytest.mark.parametrize(("address", "public"), [
    ("151.101.3.42", True), ("127.0.0.1", False), ("10.1.2.3", False), ("192.168.1.1", False),
    ("169.254.1.1", False), ("100.64.0.1", False), ("::1", False), ("::ffff:127.0.0.1", False),
    ("fe80::1%en0", False), ("224.0.0.1", False), ("2606:4700::1111", True),
])
def test_public_addresses(address: str, public: bool) -> None:
    assert is_public_address(address) is public

@pytest.mark.parametrize("field", ["url", "purpose", "filename"])
def test_text_that_cannot_be_utf8_is_refused(field: str) -> None:
    # Review 2026-11-15: a lone surrogate (JSON "\ud800") in a stored record
    # made every page rendering it fail to encode, taking Chat down.
    fields = {"url": "https://arxiv.org/pdf/1", "purpose": "p", "filename": "f.pdf"}
    data = json.dumps(fields).replace(f'"{fields[field]}"', f'"{fields[field]}\\ud800"', 1).encode()
    with pytest.raises(RequestError, match="text"):
        parse_request(data)

@pytest.mark.parametrize("address, public", [
    ("::127.0.0.1", False), ("::8.8.8.8", False),          # IPv4-compatible: deprecated
    ("::ffff:0:7f00:1", False), ("::ffff:0:808:808", False),  # IPv4-translated
    ("64:ff9b::a00:1", False), ("64:ff9b::7f00:1", False),    # NAT64 to private
    ("64:ff9b::808:808", True),                             # NAT64 (DNS64) to public
])
def test_ipv6_forms_that_embed_ipv4_are_judged_by_it(address: str, public: bool) -> None:
    assert is_public_address(address) is public


@pytest.mark.parametrize(("text", "name"), [
    ("Báo cáo tài chính.pdf", "Bao_cao_tai_chinh.pdf"),
    ("Đề án ưu tiên.docx", "De_an_uu_tien.docx"),
    ("名前.pdf", "download.pdf"),
    ("con.pdf", "con_.pdf"),
    ("con.tar.gz", "con_.tar.gz"),
    ("LPT1", "LPT1_"),
    ("report.", "report"),
    ("-rf.txt", "rf.txt"),
    ("a  b__c.pdf", "a_b_c.pdf"),
    ("x" * 100 + ".pdf", "x" * 60 + ".pdf"),
    ("", "download"),
])
def test_saved_names_are_portable_ascii_of_at_most_64_characters(text, name) -> None:
    assert safe_name(text) == name
    assert len(name) <= 64 and name.isascii()


def test_host_folders_are_ascii() -> None:
    assert safe_host("files.test") == "files.test"
    assert safe_host("2606:4700::1111") == "2606_4700_1111"
    unicode_host = safe_host("tài-liệu.vn")
    assert unicode_host.isascii() and unicode_host.startswith("xn--") and unicode_host.endswith(".vn")


def test_converted_outputs_are_safe_and_never_shared() -> None:
    assert converted_output("raw", "docs/a.pdf") == "raw/converted/docs/a.pdf.md"
    digest = hashlib.sha256("Tài liệu/Báo cáo.docx".encode()).hexdigest()[:8]
    assert converted_output("raw", "Tài liệu/Báo cáo.docx") == f"raw/converted/Tai_lieu/Bao_cao.docx-{digest}.md"
    assert converted_output("raw", "Tai lieu/Bao cao.docx") != converted_output("raw", "Tai_lieu/Bao_cao.docx")
    long_leaf = converted_output("raw", "y" * 70 + ".pdf").rsplit("/", 1)[1]
    assert len(long_leaf) == 64


def test_installers_and_scripts_are_refused_by_name_and_content() -> None:
    assert executable_extension("Setup.EXE") == "exe"
    assert executable_extension("tool.exe. ") == "exe"
    assert executable_extension("paper.pdf") is None
    assert executable_extension("script.sh") is None
    assert all(is_executable(head) for head in (b"xar!\x00\x1c", b"!<arch>\ndebian", b"\xed\xab\xee\xdb\x03"))
    with pytest.raises(RequestError, match=r"executable file type refused \(\.msi\)"):
        parse_request(json.dumps({"url": "https://a.org/x", "purpose": "p", "filename": "x.msi"}).encode())
    with pytest.raises(RequestError, match=r"executable file type refused \(\.dmg\)"):
        parse_request(json.dumps({"url": "https://a.org/App.dmg", "purpose": "p"}).encode())


def test_any_text_becomes_a_portable_name() -> None:
    import random
    import re

    rng = random.Random(20261118)
    alphabet = "abcXYZ019 .-_/\\:*?\"<>|\t\nàáạđĐườ名前ß́​\x00"
    allowed = re.compile(r"[A-Za-z0-9._-]+")
    for _ in range(3000):
        text = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 120)))
        limit = rng.choice((52, 56, 64))  # converted leaf, download, any saved name
        name = safe_name(text, max_chars=limit)
        assert allowed.fullmatch(name), (text, name)
        assert len(name) <= limit and not name.startswith((".", "-", "_"))
        assert name.split(".")[0].casefold() not in {"con", "prn", "aux", "nul"}


def test_the_no_shell_download_note_has_no_wait_loop() -> None:
    status, spool = Path("/w/downloads/status.json"), Path("/w/downloads/requests")
    shell = downloads_prompt(status, spool, manual=False, shell=True)
    reread = downloads_prompt(status, spool, manual=False, shell=False)
    manual = downloads_prompt(status, spool, manual=True, shell=False)

    assert "until grep" in shell
    assert "until grep" not in reread
    assert (
        "To see a request's result, read the status file again later in your turn; a download "
        "that finishes after your turn ends is listed there in your next turn."
    ) in reread
    assert "Approval is manual: do not wait for it" in manual
    assert downloads_prompt(status, spool, manual=True, shell=True) == manual


def test_convert_requests_parse_one_path() -> None:
    assert parse_convert_request(b'{"path": "docs/a.pdf"}') == "docs/a.pdf"
    for bad in (b"[]", b'{"path": 3}', b'{"path": ""}', b'{"path": "a.pdf", "x": 1}', b"x" * 5000):
        with pytest.raises(RequestError):
            parse_convert_request(bad)


def test_any_bytes_either_parse_to_a_path_or_are_refused() -> None:
    import random

    rng = random.Random(7)
    pieces = [b'{"path": "', b'"}', b"docs/a.pdf", b"\\u0000", b"\xff", b"{", b"}", b'"', b"[", b"null", b" ", b"x" * 900]
    for _ in range(3000):
        data = b"".join(rng.choice(pieces) for _ in range(rng.randint(0, 8)))
        try:
            path = parse_convert_request(data)
        except RequestError:
            continue
        assert isinstance(path, str) and path.strip() and len(path) <= 1024


def test_the_convert_note_names_spool_status_and_output() -> None:
    note = convert_prompt(Path("/w/convert/status.json"), Path("/w/convert/requests"),
                          "docs/source/raw/converted", shell=False)
    assert "/w/convert/requests/ named like c1.json" in note
    assert '{"path": "' in note
    assert "docs/source/raw/converted" in note
    assert "until grep" not in note


# Review round 1, finding 3: the refusal judges the name that will be saved.
@pytest.mark.parametrize(("filename", "url", "extension"), [
    ("run.bat_", "https://a.org/x", "bat"),
    (None, "https://a.org/run.bat_", "bat"),
    ("x.ｐｓ１", "https://a.org/x", "ps1"),
    ("run.ｃｏｍｍａｎｄ", "https://a.org/x", "command"),
    ("setup.exe​", "https://a.org/x", "exe"),
    ("a.jar_", "https://a.org/x", "jar"),
    (None, "https://a.org/setup.%EF%BD%85%EF%BD%98%EF%BD%85", "exe"),
    ("note.webloc", "https://a.org/x", "webloc"),
    (None, "https://a.org/Run.terminal", "terminal"),
])
def test_names_that_normalise_to_a_refused_type_are_refused(filename, url, extension) -> None:
    fields = {"url": url, "purpose": "p", **({"filename": filename} if filename else {})}
    with pytest.raises(RequestError, match=rf"executable file type refused \(\.{extension}\)"):
        parse_request(json.dumps(fields).encode())


@pytest.mark.parametrize("name", ["report.docm", "sheet.xlsm", "deck.pptm", "script.sh", "app.js"])
def test_macro_documents_and_source_code_stay_allowed(name) -> None:
    assert parse_request(json.dumps({"url": "https://a.org/x", "purpose": "p", "filename": name}).encode())


@pytest.mark.parametrize("extension", [
    "iso", "img", "cdr", "sparseimage", "sparsebundle", "mobileconfig", "shortcut", "afploc", "prefpane",
    "lnk", "hta", "reg", "url", "pif", "msix", "msixbundle", "appx", "xll",
])
def test_disk_images_profiles_shortcuts_and_windows_launchers_are_refused(extension) -> None:
    with pytest.raises(RequestError, match=rf"executable file type refused \(\.{extension}\)"):
        parse_request(json.dumps({"url": f"https://a.org/thing.{extension}", "purpose": "p"}).encode())


@pytest.mark.parametrize("state", ["converted", "failed", "refused", "cancelled"])
def test_the_convert_wait_loop_ends_on_every_final_state(tmp_path, state) -> None:
    import re
    import subprocess

    from app.convert_store import ConversionRecord, render_convert_status
    from app.download_rules import convert_prompt

    status = tmp_path / "status.json"
    record = ConversionRecord(id="C1", path="a.pdf", request="c1.json", state=state, reason=None,
                              auto_run=0, round_n=1, agent="a" * 32, created_at="", updated_at="")
    status.write_bytes(render_convert_status([record], {"C1": "c1.json"}))
    note = convert_prompt(status, tmp_path / "requests", "raw/converted", shell=True)
    loop = re.search(r"until grep .*? done", note).group(0)

    subprocess.run(["/bin/sh", "-c", loop], check=True, timeout=10)  # never the 110 s bound


def test_a_convert_path_with_a_lone_surrogate_is_refused() -> None:
    from app.download_rules import RequestError, parse_convert_request

    with pytest.raises(RequestError, match="path must be valid text"):
        parse_convert_request(b'{"path": "x\\ud800.pdf"}')

def test_only_enabled_formats_are_advertised():
    from pathlib import Path
    from app import converter_formats as cf
    note = convert_prompt(Path("/w/status"), Path("/w/requests"), "raw/converted",
                          shell=True, formats=("excel",))
    assert "from an Excel (.xls, .xlsx) file" in note and "Word" not in note and "PDF" not in note
    assert cf.label(("pdf", "excel")) == "PDF or Excel (.xls, .xlsx)"
    assert "/w/status" in note and "untrusted" in note


def test_a_tool_download_uses_the_file_rules() -> None:
    from app.download_rules import RequestError, parse_request, proposed_download

    assert proposed_download({"url": " https://arxiv.org/pdf/1 ", "purpose": " paper "}) == \
        parse_request(b'{"url": "https://arxiv.org/pdf/1", "purpose": "paper"}')
    for value, message in (({"url": ""}, "url must be"), ({"url": "https://a.org/x.exe"}, "executable"),
                           ({"url": "https://a.org/x", "extra": 1}, "request must be"),
                           ({"url": "https://a.org/x", "purpose": 3}, "must be text")):
        with pytest.raises(RequestError, match=message):
            proposed_download(value)


def test_a_tool_conversion_path_uses_the_file_rules() -> None:
    from app.download_rules import RequestError, convert_path, parse_convert_request

    assert convert_path("raw/a.pdf") == parse_convert_request(b'{"path": "raw/a.pdf"}')
    assert convert_path("../a.pdf") == "../a.pdf"  # shape only; the worker refuses it (parity, R5)
    for value in ("", "  ", 3, "x" * 1025, "\ud800"):
        with pytest.raises(RequestError):
            convert_path(value)


def _notes(tool: bool = False) -> dict[str, str]:
    from pathlib import Path as P

    from app.download_rules import convert_prompt, downloads_prompt

    status, spool = P("/w/a b/downloads/status.json"), P("/w/a b/downloads/requests")
    cstatus, cspool = P("/w/a b/convert/status.json"), P("/w/a b/convert/requests")
    extra = {"tool": True} if tool else {}
    out = {}
    for manual, shell in ((True, True), (False, True), (False, False)):
        out[f"dl-{manual}-{shell}"] = downloads_prompt(status, spool, manual=manual, shell=shell, **extra)
    for shell in (True, False):
        for formats in (None, ("pdf",)):
            out[f"cv-{shell}-{formats}"] = convert_prompt(cstatus, cspool, "raw/converted", shell=shell,
                                                          formats=formats, **extra)
    return out


def test_the_files_notes_render_exactly_as_before() -> None:
    # MCP step 2 (R8): moving the file-only sentence into {request_file} changes no byte. The one
    # later change (follow-up): the wait loop quotes a status path that needs it, as the tool loops do.
    # The note also covers web pages the agent's own fetch could not read, and their text copy (WP2).
    fixture = Path(__file__).parent / "fixtures" / "prompts" / "files-notes-before-mcp-step2.json"
    expected = {
        key: note.replace(" /w/a b/downloads/status.json ||", " '/w/a b/downloads/status.json' ||")
                 .replace(" /w/a b/convert/status.json ||", " '/w/a b/convert/status.json' ||")
                 .replace("from a host not on your network allowlist, write", "from a host not on your network "
                          "allowlist, or to get a web page or document that your web fetch tool returned cut off, "
                          "empty or unreadable, was refused (such as HTTP 403) or did not get at all, write")
                 .replace("Never put project content", "For a web page, read the file named in `text` when there "
                          "is one. Check `incomplete` and the warnings: if the text is missing or incomplete, read "
                          "`source` or `path`, and report what you still could not read. Never put project content")
        for key, note in json.loads(fixture.read_text(encoding="utf-8")).items()
    }
    assert _notes() == expected


def test_the_tool_notes_name_the_tools_and_wait_by_id() -> None:
    for key, note in _notes(tool=True).items():
        assert "/w/a b/downloads/requests" not in note and "/w/a b/convert/requests" not in note, key
        assert "never edit" not in note, key
        assert ("request_download tool" if key.startswith("dl") else "request_conversion tool") in note, key
    assert '"id": "D1",.*"state": "(downloaded|refused|failed)"' in _notes(tool=True)["dl-False-True"]
    assert "'/w/a b/downloads/status.json'" in _notes(tool=True)["dl-False-True"]  # quoted (round 3, F19)
    convert = _notes(tool=True)["cv-True-None"]
    assert '"id": "C1",' in convert and "'/w/a b/convert/status.json'" in convert


def test_the_tool_wait_loop_waits_for_its_own_id(tmp_path) -> None:
    # Round 3, F19: one shell word for a path with spaces; D1 never matches D10.
    import shlex
    import subprocess

    from app.prompts import tool_wait_pattern

    status = tmp_path / "an agent" / "status.json"
    status.parent.mkdir()
    status.write_text('{"id": "D10", "state": "downloaded"}\n')
    loop = (f"until grep -Eq {shlex.quote(tool_wait_pattern('D1'))} {shlex.quote(status.as_posix())} "
            "|| [ $SECONDS -ge 2 ]; do sleep 0.2; done; grep -c '\"D1\"' "
            f"{shlex.quote(status.as_posix())} || true")
    assert subprocess.run(["bash", "-c", loop], capture_output=True, text=True, timeout=10).stdout.strip() == "0"
    status.write_text('{"id": "D10", "state": "downloaded"}\n{"id": "D1", "state": "failed"}\n')
    assert subprocess.run(["bash", "-c", loop], capture_output=True, text=True, timeout=10).stdout.strip() == "1"


def test_a_stored_override_keeps_its_files_text(tmp_path) -> None:
    from app.download_rules import downloads_prompt
    from app.prompts import CATALOGUE, Prompts

    old = CATALOGUE["downloads"].default.replace(
        "{request_file}.", "{request_file}. One URL per file; never edit, rename or reuse a file.")
    note = downloads_prompt(tmp_path / "s.json", tmp_path / "r", manual=True, prompts=Prompts({}, {"downloads": old}))
    assert note.count("One URL per file") == 1


@pytest.mark.parametrize("prompt_id, rule", [
    ("downloads", "One URL per file; never edit, rename or reuse a file"),
    ("convert", "One file per request; never edit, rename or reuse a file"),
])
def test_text_edited_from_the_new_default_keeps_the_file_rule(tmp_path, prompt_id, rule) -> None:
    # Review round 1: only a text that already states the rule (an override saved before MCP step 2)
    # goes without it; any other edit still tells a Files turn never to edit, rename or reuse a file.
    from app.download_rules import convert_prompt, downloads_prompt
    from app.prompts import CATALOGUE, Prompts

    edited = CATALOGUE[prompt_id].default.replace("Delibra", "Delibra (the app)", 1)
    prompts = Prompts({}, {prompt_id: edited})
    if prompt_id == "downloads":
        note = downloads_prompt(tmp_path / "s.json", tmp_path / "r", manual=True, prompts=prompts)
    else:
        note = convert_prompt(tmp_path / "s.json", tmp_path / "r", "raw", shell=True, prompts=prompts)
    assert note.count(rule) == 1


@pytest.mark.parametrize("kind", ["downloads", "convert"])
def test_a_files_wait_loop_quotes_an_unusual_status_path(tmp_path, kind) -> None:
    # MCP step 2 follow-up: agent names may hold spaces, quotes or $(...); the Files loop takes the
    # path as one shell word and never runs it (as the tool loops do since round 3, F19).
    import re
    import subprocess

    from app.download_rules import convert_prompt, downloads_prompt

    folder = tmp_path / "an agent $(touch pwned)"
    folder.mkdir()
    status = folder / "status.json"
    if kind == "downloads":
        status.write_text('{"id": "D1", "request": "d1.json", "state": "downloaded"}\n')
        note = downloads_prompt(status, folder / "requests", manual=False)
    else:
        status.write_text('{"id": "C1", "request": "c1.json", "state": "converted"}\n')
        note = convert_prompt(status, folder / "requests", "raw/converted", shell=True)
    loop = re.search(r"until grep .*? done", note).group(0)
    subprocess.run(["/bin/sh", "-c", loop], check=True, timeout=10, cwd=tmp_path)  # never the 110 s bound
    assert not (tmp_path / "pwned").exists()


@pytest.mark.parametrize(("filename", "url", "expected"), [
    ("paper.pdf", "https://a.org/x", "pdf"), (None, "https://a.org/x.PDF?y=1", "pdf"), (None, "https://a.org/pdf/2101", None),
    ("notes.txt", "https://a.org/x.pdf", None), ("old.doc", "https://a.org/x", None), ("d.tar.gz", "https://a.org/x", "gzip"),
])
def test_the_expected_type_comes_from_the_name_then_the_address(filename, url, expected) -> None:
    assert rules.expected_type(filename, url) == expected


@pytest.mark.parametrize(("url", "hops", "expected"), [
    ("https://a.org/view", ["https://a.org/paper.pdf"], "pdf"),
    ("https://a.org/view", ["https://a.org/paper.pdf", "https://a.org/login.php"], "pdf"),
    ("https://a.org/view", ["https://a.org/get.php", "https://a.org/paper.pdf"], "pdf"),
    ("https://a.org/index.html", ["https://a.org/paper.pdf"], None), ("https://a.org/view", ["https://a.org/in"], None),
])
def test_a_redirect_can_name_the_type_when_the_link_does_not(url, hops, expected) -> None:
    assert rules.expected_type(None, url, *hops) == expected


WORD = "application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"
EXCEL = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"
SLIDES = "application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml"


def office(part: str, types: str | None) -> io.BytesIO:
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as archive:
        if types is not None:
            archive.writestr("[Content_Types].xml", types)
        archive.writestr(part, "x")
    return data


def listed(row: str) -> str:
    return f'<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">{row}</Types>'


def part_type(part: str, content_type: str) -> str:
    return listed(f'<Default Extension="xml" ContentType="application/xml"/><Override PartName="/{part}" ContentType="{content_type}"/>')


@pytest.mark.parametrize(("expected", "part", "types"), [
    ("docx", "word/document.xml", part_type("word/document.xml", WORD)),
    ("docx", "word/document2.xml", part_type("word/document2.xml", WORD)),  # SharePoint
    ("docx", "word/document.xml", listed(f'<Default Extension="xml" ContentType="{WORD}"/>')),  # .NET
    ("docx", "word/document.xml", part_type("word/document.xml", "application/vnd.ms-word.document.macroEnabled.main+xml")),
    ("xlsx", "xl/workbook.xml", part_type("xl/workbook.xml", EXCEL)),
    ("pptx", "ppt/presentation.xml", part_type("ppt/presentation.xml", SLIDES)),
])
def test_a_real_office_file_never_warns(expected: str, part: str, types: str) -> None:
    assert rules.check_type(expected, "zip", office(part, types)) == rules.TypeCheck()


@pytest.mark.parametrize(("part", "types"), [
    ("word/notes.txt", None), ("word/document.xml", None), ("word/notes.txt", part_type("word/document.xml", WORD)),
    ("word/notes.txt", listed("")), ("xl/workbook.xml", part_type("xl/workbook.xml", EXCEL)),
])
def test_another_zip_with_the_same_folder_names_warns(part: str, types: str | None) -> None:
    assert rules.check_type("docx", "zip", office(part, types)).warning == "Expected a Word file, received a zip file"


def test_an_office_list_is_read_within_a_limit_and_expands_nothing(monkeypatch) -> None:
    bomb = '<!DOCTYPE x [<!ENTITY a "aaaaaaaaaa">]>' + listed("&a;")
    assert rules.check_type("docx", "zip", office("word/document.xml", bomb)).warning is None
    monkeypatch.setattr(rules, "CONTENT_TYPES_MAX_BYTES", 10)
    assert rules.check_type("docx", "zip", office("other.txt", listed(""))).warning is None  # unknown never warns


def test_only_a_certain_mismatch_warns() -> None:
    empty = io.BytesIO()
    assert rules.check_type("pdf", "html", empty).warning == "Expected a PDF, received a web page"
    assert rules.check_type("pdf", "binary", empty).warning == "Expected a PDF, received a different kind of file"
    assert rules.check_type("pdf", "pdf", empty) == rules.check_type(None, "html", empty) == rules.TypeCheck()
    unknown = rules.check_type("docx", "zip", io.BytesIO(b"PK\x03\x04 damaged"))
    assert unknown == rules.TypeCheck(unsure="Could not check that this is a Word file")  # never a warning


def test_an_empty_zip_is_a_zip_but_no_word_file() -> None:
    whole = io.BytesIO()
    with zipfile.ZipFile(whole, "w"):
        pass
    cut = io.BytesIO(whole.getvalue()[:9])
    for handle, as_word in ((whole, "Expected a Word file, received a zip file"), (cut, None)):
        kind = rules.detect_type(handle.getvalue())
        assert kind == "zip" and rules.check_type("zip", kind, handle).warning is None
        assert rules.check_type("docx", kind, handle).warning == as_word


def test_types_are_read_past_harmless_leading_bytes() -> None:
    assert rules.detect_type(b"\n\n%PDF-1.4") == "pdf"
    assert rules.detect_type(b"\x1b%-12345X@PJL JOB\r\n%PDF-1.7\n") == "pdf"  # a printer's file
    assert rules.detect_type(b"\xef\xbb\xbf<!-- x --><!DOCTYPE html><html>") == "html"
    assert rules.detect_type(b"a page about <html> tags") == "text"
    assert rules.detect_type(b"<!doctype html><html><p>Expected %PDF-1.7 header</p>") == "html"
    assert rules.detect_type(b"<!doctype html><html><pre>\n%PDF-1.7\n</pre>") == "html"
    assert rules.detect_type(b"Every file starts with %PDF-1.7 or so") == "text"
    for opening in (b"<title>File error</title>", b"\n<HEAD><meta name=x>", b"<body class=x>", b"<script>go()</script>"):
        assert rules.detect_type(opening + b"<pre>\n%PDF-1.7\n</pre>") == "html"
    for text in (b"<h1>No file</h1>\n%PDF-1.7\n", b"How a file starts:\n%PDF-1.7\n", b"<headline>\n%PDF-1.7", b"<p>\n%PDF-1.7\n\xe9"):
        assert rules.detect_type(text) != "pdf"
    assert rules.detect_type(b"\xef\xbb\xbf \0\t%PDF-1.4") == "pdf"
    # Not a known opening, but bytes no text has: a certain mismatch must not be claimed.
    assert rules.detect_type(b"Content-Type: application/pdf\r\n\r\n%PDF-1.4\n%\xe2\xe3\xcf\xd3\n") == "pdf"
    assert (rules.detect_type(b"GIF89a.."), rules.detect_type(b"RIFF\0\0\0\0WEBPVP8 ")) == ("gif", "webp")


@pytest.mark.parametrize(("head", "media", "kind"), [
    (b"<div>Sign in</div><script>go()</script>", "text/html; charset=utf-8", "html"),
    (b"Please <a href='/in'>sign in</a>", "Text/HTML", "html"),
    (b"<div>Connexion \xe0 votre compte</div>", "application/xhtml+xml", "html"),  # not UTF-8
    (b"<div>Sign in</div><script>go()</script>", "", "text"),
    (b"<div align=center>\n\n# Notes", "text/plain", "text"),
    (b"a plain answer, 1 < 2", "text/html", "text"),
    (b"<strong>Sign in</strong>", "text/html", "html"), (b"Wait <my-spinner/>", "text/html", "html"),
    (b"<!-- 403 -->\nNo access", "text/html", "html"), (b"<strong>Sign in</strong>", "text/plain", "text"),
    (b"#include <stdio.h>\n<<EOF", "text/html", "text"),
    (b"Printed by X\r\n%PDF-1.4\n%\xe2\xe3\n<</S /URI>> <b>", "text/html", "pdf"),
    (b"\xe2\xe3 <</S /URI /P 1 0 R>>", "text/html", "binary"),
    (b"%PDF-1.7\n<div>", "text/html", "pdf"), (b"\n\n%PDF-1.7\n<p>", "text/html", "pdf"),
    (b"PK\x03\x04<div>", "text/html", "zip"), (b"\x89PNG\r\n\x1a\n<div>", "text/html", "png"),
    (b"\xff\x00<div>", "text/html", "binary"),
])
def test_a_declared_page_needs_markup_and_never_beats_a_signature(head: bytes, media: str, kind: str) -> None:
    assert rules.detect_type(head, media) == kind


@pytest.mark.parametrize("url", [
    "javascript:alert(1)", "data:text/html,x", "ftp://a.org/x", "https://u:p@a.org/x", "http://localhost/x",
    "http://127.0.0.1/x", "https:a.org", "//a.org/x", "https://a.org/\nx", "https://a.org\\@b.org/", "https://a.org:x/",
])
def test_only_plain_web_addresses_become_links(url: str) -> None:
    assert rules.web_link(url) is None


def test_a_normal_address_is_a_link_and_every_flag_is_explained() -> None:
    assert rules.web_link("https://a.org/x.pdf?y=1") == "https://a.org/x.pdf?y=1"
    source = Path(rules.__file__).read_text()
    assert set(re.findall(r'flags\.append\("([a-z-]+)"\)', source)) == set(rules.FLAG_TEXT)


@pytest.mark.parametrize("head", [b"II+\x00\x08\x00\x00\x00", b"MM\x00+\x00\x08\x00\x00"])
def test_a_large_tiff_is_a_tiff(head: bytes) -> None:
    assert rules.check_type("tiff", rules.detect_type(head), io.BytesIO(head)) == rules.TypeCheck()


def test_an_encrypted_office_file_cannot_be_checked() -> None:
    encrypted = bytes.fromhex("d0cf11e0a1b11ae1") + b"\0" * 100  # Office puts a password-protected .docx in this container
    handle = io.BytesIO(encrypted)
    handle.seek(0, io.SEEK_END)  # where a file just written stands
    kind = rules.detect_type(encrypted)
    assert rules.check_type("docx", kind, handle) == rules.TypeCheck(unsure="Could not check that this is a Word file")
    assert rules.check_type("pdf", kind, handle).warning == "Expected a PDF, received a different kind of file"


@pytest.mark.parametrize("method", [zipfile.ZIP_BZIP2, zipfile.ZIP_LZMA])
def test_an_office_list_packed_without_a_limit_cannot_be_checked(method: int) -> None:
    whole = io.BytesIO()
    with zipfile.ZipFile(whole, "w", method) as archive:
        archive.writestr("[Content_Types].xml", b"<Types/>")
    assert rules.check_type("docx", "zip", whole) == rules.TypeCheck(unsure="Could not check that this is a Word file")


def test_a_long_office_list_is_judged_quickly() -> None:
    """Its cost must not be the listed types times the files: that took minutes."""

    main = "application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"
    listed = "".join(f'<Default Extension="e{n}" ContentType="{main}"/>' for n in range(8_000))
    whole = io.BytesIO()
    with zipfile.ZipFile(whole, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml",
                         f'<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">{listed}</Types>')
        for n in range(8_000):
            archive.writestr(f"f{n}.x", b"")
    started = time.process_time()
    assert rules.check_type("docx", "zip", whole).warning == "Expected a Word file, received a zip file"
    assert time.process_time() - started < 2


def test_a_long_namespace_does_not_multiply_the_list() -> None:
    """expat can put the namespace before every name it keeps: 2.5 KB of zip took 618 MB."""

    elements = "".join(f"<e{n}/>" for n in range(200))
    tracemalloc.start()
    try:
        found = rules._content_types(f'<Types xmlns="{"u" * 1_000_000}">{elements}</Types>'.encode())
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert found == [] and peak < 20_000_000


def test_the_list_is_read_with_and_without_a_prefix() -> None:
    for prefix in ("", "ct:"):
        xmlns = f"xmlns{prefix and ':ct'}"
        listed = f'<{prefix}Types {xmlns}="u"><{prefix}Override PartName="/A.xml" ContentType="T"/></{prefix}Types>'
        assert rules._content_types(listed.encode()) == [("Override", "a.xml", "t")]


def test_a_long_header_is_read_at_once() -> None:
    began = time.monotonic()
    for media in ("text/html;charset=" + " " * 90_000 + "!", "text/html" + ";" * 90_000, "text/html;charset" + " " * 90_000,
                  "text/html;charset='" + " " * 90_000 + "!"):
        assert rules.header_charset(media) is None and rules.detect_type(b"<p>x</p>", media) == "html"
    assert time.monotonic() - began < 1
    assert rules.header_charset("text/html; charset = ' utf-8'") == "utf-8"
