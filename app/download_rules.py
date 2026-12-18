"""Pure rules for Delibra downloads: request files, URL checks, names, types."""

from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import ipaddress
import json
import shlex
from pathlib import Path, PurePosixPath
import re
import unicodedata
from urllib.parse import parse_qsl, unquote, urlsplit

from app import converter_formats as cf
from app.prompts import (
    FULL_CONVERT_LIST,
    BUILT_IN, CONVERT_TOOL, CONVERT_TOOL_WAIT_LOOP, CONVERT_WAIT_LOOP, DOWNLOAD_TOOL,
    DOWNLOAD_TOOL_WAIT_LOOP, DOWNLOAD_WAIT_LOOP, Prompts, convert_request_file, download_request_file,
    tool_wait_pattern,
    wait_pattern,
)

# Per turn (build: its temp dir; discussion and chat: the agent's workspace): the
# agent writes request files in downloads/requests/; Delibra writes downloads/status.json.
DOWNLOADS_DIR = "downloads"
DOWNLOAD_SPOOL = "requests"
STATUS_NAME = "status.json"
REQUEST_FILE_MAX_BYTES = 16 * 1024
URL_MAX_CHARS = 4_096
PURPOSE_MAX_CHARS = 500
FILENAME_MAX_CHARS = 128
QUERY_MAX_CHARS = 1_024
TURN_MAX_REQUESTS = 64
# Per turn, beside downloads/: the agent asks Delibra to convert a project file.
CONVERT_DIR = "convert"
CONVERT_SPOOL = "requests"
CONVERT_REQUEST_MAX_BYTES = 4096
TURN_MAX_CONVERSIONS = 20
_REQUEST_KEYS = frozenset({"url", "purpose", "filename"})
_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_SECRETS = tuple(re.compile(pattern) for pattern in (
    r"sk-[A-Za-z0-9_-]{20,}",
    r"gh[opsu]_[A-Za-z0-9]{30,}",
    r"github_pat_[A-Za-z0-9_]{30,}",
    r"(?:AKIA|ASIA)[A-Z0-9]{16}",
    r"xox[abprs]-[A-Za-z0-9-]{10,}",
    r"AIza[0-9A-Za-z_-]{35}",
    r"eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.",
    r"-----BEGIN",
))
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")
_RUN = re.compile(r"[A-Za-z0-9+/=_-]{40,}")
_HEX = re.compile(r"[0-9a-fA-F]{65,}")
_UNSAFE_NAME = re.compile(r"[^A-Za-z0-9._-]+")
_EXECUTABLE = (
    b"\x7fELF", b"\xfe\xed\xfa\xce", b"\xfe\xed\xfa\xcf", b"\xce\xfa\xed\xfe",
    b"\xcf\xfa\xed\xfe", b"\xca\xfe\xba\xbe", b"MZ", b"#!",
    b"xar!", b"!<arch>\n", b"\xed\xab\xee\xdb",  # macOS .pkg, .deb, .rpm (2026-11-16)
)
_MAGIC = (
    (b"%PDF-", "pdf"), (b"PK\x03\x04", "zip"), (b"\x1f\x8b", "gzip"),
    (b"\x89PNG\r\n\x1a\n", "png"), (b"\xff\xd8\xff", "jpeg"),
    (b"II*\x00", "tiff"), (b"MM\x00*", "tiff"),
)


SAVED_NAME_MAX_CHARS = 64  # every file name Delibra writes (user decision 2026-11-16)
# A download's own name leaves room for "-1000" (NAME_ATTEMPTS) and the converted ".md".
DOWNLOAD_NAME_MAX_CHARS = SAVED_NAME_MAX_CHARS - len("-1000") - len(".md")
_LETTERS = str.maketrans({"đ": "d", "Đ": "D", "ß": "ss", "æ": "ae", "Æ": "AE", "ø": "o", "Ø": "O", "ł": "l", "Ł": "L"})
_EXTENSION = re.compile(r"[A-Za-z0-9]{1,10}")
_WINDOWS_RESERVED = frozenset(
    {"con", "prn", "aux", "nul", *(f"com{n}" for n in range(1, 10)), *(f"lpt{n}" for n in range(1, 10))}
)
EXECUTABLE_EXTENSIONS = frozenset(
    "exe msi msp dll scr com cpl sys bat cmd ps1 vbs vbe wsf jar apk ipa app dmg pkg mpkg deb rpm "
    "appimage command "
    # macOS runs these on open (review round 1); macro Office files stay allowed.
    "terminal fileloc inetloc webloc scpt applescript tool jnlp "
    # Disk images, profiles, shortcuts and Windows launchers (review round 2).
    "iso img cdr sparseimage sparsebundle mobileconfig shortcut afploc prefpane lnk hta reg url pif "
    "msix msixbundle appx xll".split()
)


def _clean(text: str) -> str:
    return re.sub(r"_{2,}", "_", _UNSAFE_NAME.sub("_", text)).strip("._- ")


def safe_name(text: str, *, fallback: str = "download", max_chars: int = SAVED_NAME_MAX_CHARS) -> str:
    """A portable file name: ASCII letters, digits, '.', '_', '-'; extension kept.

    Accents are transliterated (Báo cáo → Bao_cao), other characters become '_',
    Windows reserved names get '_' appended, and the result has at most
    `max_chars` characters.
    """

    plain = "".join(
        ch for ch in unicodedata.normalize("NFKD", text.translate(_LETTERS)) if not unicodedata.combining(ch)
    )
    raw_stem, dot, raw_extension = plain.rpartition(".")
    if not dot or not raw_stem.strip(". ") or not _EXTENSION.fullmatch(raw_extension):
        raw_stem, raw_extension = plain, ""
    suffix = f".{raw_extension}" if raw_extension else ""
    room = max_chars - len(suffix)
    stem = _clean(raw_stem)[:room].rstrip("._-") or fallback[:room]
    head, dot, rest = stem.partition(".")
    if head.casefold() in _WINDOWS_RESERVED:  # Windows reserves "con" and "con.<anything>"
        stem = f"{head}_{dot}{rest}"[:room].rstrip(".-")
    return stem + suffix


def safe_host(host: str) -> str:
    """The download folder for a host: its ASCII (punycode) form, as a safe name."""

    try:
        ascii_host = host.encode("idna").decode("ascii")
    except UnicodeError:
        ascii_host = host
    return safe_name(ascii_host, fallback="host")


def converted_output(folder: str, source_path: str) -> str:
    """Where a convert request's Markdown goes: `<folder>/converted/<clean path>.md`.

    Each part is a safe name; if cleaning changed any part, an 8-hex hash of the
    original path keeps two different sources from sharing one output.
    """

    parts = source_path.split("/")
    directories = [safe_name(part, fallback="folder") for part in parts[:-1]]
    leaf = safe_name(parts[-1], fallback="file", max_chars=SAVED_NAME_MAX_CHARS - len("-12345678.md"))
    if directories != parts[:-1] or leaf != parts[-1]:
        leaf = f"{leaf}-{sha256(source_path.encode('utf-8')).hexdigest()[:8]}"
    return "/".join([folder, "converted", *directories, f"{leaf}.md"])


def url_leaf(url: str) -> str:
    try:
        return PurePosixPath(unquote(urlsplit(url).path)).name
    except ValueError:
        return ""


def executable_extension(name: str | None) -> str | None:
    """The extension when `name` is an installer, program or script type Delibra refuses."""

    if not name:
        return None
    extension = PurePosixPath(name.rstrip(". ")).suffix.lower().lstrip(".")
    return extension if extension in EXECUTABLE_EXTENSIONS else None


def refused_extension(filename: str | None, url: str) -> str | None:
    """The refused type of the agent's name, the URL's last part, or -- what counts --
    the name Delibra would save (`run.bat_`, fullwidth or zero-width forms normalise
    to a refused extension; review round 1)."""

    for name in (filename, url_leaf(url), sanitize_filename(filename, url), safe_name(url_leaf(url))):
        extension = executable_extension(name)
        if extension is not None:
            return extension
    return None


class RequestError(ValueError):
    """A spool file Delibra will not turn into a request."""


@dataclass(frozen=True)
class ProposedDownload:
    url: str
    purpose: str
    filename: str | None


def parse_request(data: bytes) -> ProposedDownload:
    if len(data) > REQUEST_FILE_MAX_BYTES:
        raise RequestError("request file is over 16 KiB")
    try:
        value = json.loads(data.decode("utf-8"))
    # ValueError: also an integer past Python's 4300-digit limit.
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise RequestError("request file is not UTF-8 JSON") from exc
    return proposed_download(value)


def proposed_download(value: object) -> ProposedDownload:
    """The fields of one download request, file or tool (MCP step 2: one rule set)."""

    if not isinstance(value, dict) or "url" not in value or set(value) - _REQUEST_KEYS:
        raise RequestError('request must be {"url", "purpose", "filename"}')
    url, purpose, filename = value["url"], value.get("purpose", ""), value.get("filename")
    if type(url) is not str or type(purpose) is not str or (
        filename is not None and type(filename) is not str
    ):
        raise RequestError("request fields must be text")
    try:
        # JSON escapes can decode to lone surrogates, which no page or file
        # can encode: one stored record would take the Chat page down.
        for text in (url, purpose, filename or ""):
            text.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise RequestError("request fields must be valid text") from exc
    url, purpose = url.strip(), purpose.strip()
    filename = filename.strip() if filename else None
    if not url or len(url) > URL_MAX_CHARS:
        raise RequestError(f"url must be 1-{URL_MAX_CHARS} characters")
    if len(purpose) > PURPOSE_MAX_CHARS:
        raise RequestError(f"purpose must be at most {PURPOSE_MAX_CHARS} characters")
    if filename is not None and len(filename) > FILENAME_MAX_CHARS:
        raise RequestError(f"filename must be at most {FILENAME_MAX_CHARS} characters")
    extension = refused_extension(filename, url)
    if extension is not None:
        raise RequestError(f"executable file type refused (.{extension})")
    return ProposedDownload(url, purpose, filename or None)


def _dns_host(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return False
    except ValueError:
        pass
    labels = host.split(".")
    return (
        len(host) <= 253 and len(labels) >= 2 and not labels[-1].isdigit()
        and host != "localhost" and not host.endswith(".localhost")
        and all(_LABEL.fullmatch(label) for label in labels)
    )


def _base64_like(run: str) -> bool:
    return (
        any(c.isupper() for c in run) and any(c.islower() for c in run)
        and any(c.isdigit() for c in run)
    )


def _blob(path: str, query: str, host: str) -> bool:
    pieces = [segment for segment in unquote(path).split("/")]
    pieces += [value for _key, value in parse_qsl(query, keep_blank_values=True)]
    for piece in pieces:
        if any(_base64_like(match.group()) for match in _RUN.finditer(piece)):
            return True
        if _HEX.search(piece):
            return True
    return any(len(label) >= 40 for label in host.split("."))


def url_flags(url: str) -> list[str]:
    """Names of the pattern rules this URL breaks; empty when it passes."""

    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return ["scheme"]
    host = (parts.hostname or "").lower()
    flags: list[str] = []
    if parts.scheme not in ("http", "https"):
        flags.append("scheme")
    if port not in (None, 80, 443):
        flags.append("port")
    if "@" in parts.netloc:
        flags.append("userinfo")
    if not _dns_host(host):
        flags.append("host")
    if len(parts.query) + len(parts.fragment) > QUERY_MAX_CHARS:
        flags.append("query-length")
    decoded = unquote(url)
    if any(pattern.search(url) or pattern.search(decoded) for pattern in _SECRETS):
        flags.append("secret")
    if _EMAIL.search(unquote(f"{parts.path}?{parts.query}#{parts.fragment}")):
        flags.append("email")
    if _blob(parts.path, parts.query, host):
        flags.append("encoded-blob")
    return flags


def url_host(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


# Shown instead of any URL a check refused (plan review B3): neither the
# host (a long label can be the payload) nor any other part.
MASKED_URL = "(URL hidden)"


def sanitize_filename(hint: str | None, url: str) -> str:
    return safe_name(hint or url_leaf(url), max_chars=DOWNLOAD_NAME_MAX_CHARS)


def is_executable(head: bytes) -> bool:
    return head.startswith(_EXECUTABLE)


def detect_type(head: bytes) -> str:
    for magic, name in _MAGIC:
        if head.startswith(magic):
            return name
    start = head.lstrip()[:20].lower()
    if start.startswith((b"<!doctype html", b"<html")):
        return "html"
    sample = head[:4096]
    try:
        sample.decode("utf-8")
        return "text"
    except UnicodeDecodeError as exc:
        # A multi-byte character cut by the sample end is still text.
        if exc.start >= len(sample) - 3 and b"\x00" not in sample:
            return "text"
    return "binary"


def downloads_prompt(
    status_path: Path, spool_path: Path, *, manual: bool, shell: bool = True, prompts: Prompts = BUILT_IN,
    tool: bool = False,
) -> str:
    """The download note: how to request a download (a file, or Delibra's tool when `tool`)
    and see its result."""

    if manual:
        wait = prompts.render("downloads_manual")
    elif shell and tool:
        wait = DOWNLOAD_TOOL_WAIT_LOOP.format(pattern=tool_wait_pattern("D1"),
                                              status=shlex.quote(status_path.as_posix()))
    elif shell:
        # One shell word whatever the agent name holds (a plain path renders exactly as before).
        wait = DOWNLOAD_WAIT_LOOP.format(pattern=wait_pattern("d1.json"), status=shlex.quote(status_path.as_posix()))
    else:
        # Claude chat and discussion turns have no shell (design Part A).
        wait = prompts.render("downloads_reread")
    return " " + prompts.render(
        "downloads",
        request_file=DOWNLOAD_TOOL if tool else download_request_file(
            prompts.template("downloads"), spool_path.as_posix()),
        status_path=status_path.as_posix(),
        wait=wait,
    )


def parse_convert_request(data: bytes) -> str:
    if len(data) > CONVERT_REQUEST_MAX_BYTES:
        raise RequestError("request file is larger than 4 KB")
    try:
        value = json.loads(data)
    except ValueError as exc:
        raise RequestError("request is not JSON") from exc
    if not isinstance(value, dict) or set(value) != {"path"}:
        raise RequestError('request must be {"path": "..."}')
    return convert_path(value["path"])


CONVERT_PATH_MAX_CHARS = 1024  # shared with the request_conversion schema


def convert_path(path: object) -> str:
    """A conversion request's path, file or tool (shape only: the worker refuses a path
    outside the project or not convertible, MCP step 2 R5)."""

    if not isinstance(path, str) or not path.strip() or len(path) > CONVERT_PATH_MAX_CHARS:
        raise RequestError("path must be a non-empty project-relative path")
    try:
        path.encode("utf-8")  # a JSON escape can decode to a lone surrogate (review B1)
    except UnicodeEncodeError as exc:
        raise RequestError("path must be valid text") from exc
    return path


def convert_prompt(
    status_path: Path, spool_path: Path, output_folder: str, *, shell: bool, prompts: Prompts = BUILT_IN,
    formats: tuple[str, ...] | None = None, tool: bool = False,
) -> str:
    """The conversion note: how to ask Delibra for Markdown of a project document (a file, or
    Delibra's tool when `tool`)."""

    if shell and tool:
        wait = CONVERT_TOOL_WAIT_LOOP.format(status=shlex.quote(status_path.as_posix()))
    elif shell:
        wait = CONVERT_WAIT_LOOP.format(status=shlex.quote(status_path.as_posix()))
    else:
        wait = prompts.render("convert_reread")
    note = " " + prompts.render(
        "convert",
        request_file=CONVERT_TOOL if tool else convert_request_file(
            prompts.template("convert"), spool_path.as_posix()),
        output_folder=output_folder,
        status_path=status_path.as_posix(),
        wait=wait,
    )
    if formats is not None:
        names = cf.label(formats)
        if prompts.source("convert") == "built-in":
            article = "an" if formats[0] == "excel" else "a"
            note = note.replace(FULL_CONVERT_LIST, f"{article} {names} file", 1)
        note += f" The active converter accepts only {names}. It has no OCR."
    return note


_NAT64 = ipaddress.IPv6Network("64:ff9b::/96")
_EMBEDDED_IPV4 = (ipaddress.IPv6Network("::/96"), ipaddress.IPv6Network("::ffff:0:0:0/96"))


def is_public_address(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        elif ip in _NAT64:
            # DNS64 gives v4-only hosts these on IPv6-only networks; judge
            # the IPv4 address inside, which the gateway connects to.
            ip = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        elif any(ip in net for net in _EMBEDDED_IPV4):
            return False  # deprecated forms that some stacks route as IPv4
    return ip.is_global and not ip.is_multicast
