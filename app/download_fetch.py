"""Fetch one requested URL outside the sandbox, from public addresses only."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterable, Awaitable, Callable
from contextlib import suppress
import ctypes
from dataclasses import dataclass
from hashlib import file_digest, sha256
import logging
import os
from pathlib import Path, PurePosixPath
import socket
import sys
import time
from typing import Protocol
from urllib.parse import urljoin, urlsplit

import httpx

from app.download_rules import (
    DOWNLOAD_NAME_MAX_CHARS, TypeCheck, check_type, detect_type, expected_type, header_charset, is_executable,
    is_page_media, is_public_address, is_xhtml, refused_extension, safe_host, safe_name, sanitize_filename, url_flags,
)
from app.security import ADD_FILE_MAX_BYTES
from app.storage import StorageError, ensure_project_subdirectory, open_project_directory, writable_root_parts

LOGGER = logging.getLogger(__name__)
FILE_MAX_BYTES = ADD_FILE_MAX_BYTES  # a download and an added file have one limit
MAX_REDIRECTS = 5
CONNECT_TIMEOUT = 15.0
DOWNLOAD_TIMEOUT = 600.0
CHUNK = 64 * 1024
HEAD_BYTES = 4096
USER_AGENT = "Delibra-Downloader/1"
NAME_ATTEMPTS = 1000
_REDIRECTS = frozenset({301, 302, 303, 307, 308})

_CREATE_READABLE = os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)

Resolver = Callable[[str, int], Awaitable[list[tuple[str, int]]]]


class FetchError(Exception):
    def __init__(self, reason: str, *, status: int | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.status = status  # the site's HTTP answer, when that is the reason


class Budget(Protocol):
    async def reserve(self, amount: int) -> int: ...
    async def release(self, amount: int) -> None: ...


class HomeNetwork(FetchError):
    """The address, or a redirect, leads to something that is not public. Nobody else is asked for it either."""


@dataclass(frozen=True)
class WebPage:
    """A page read into memory, for an agent and not for a file."""

    final_url: str
    data: bytes
    media: str  # its Content-Type


@dataclass(frozen=True)
class FetchResult:
    final_url: str
    path: str
    sha256: str
    size: int
    detected_type: str
    type_warning: str | None = None
    expected: str | None = None  # what the link and its redirects promised
    charset: str | None = None  # the encoding the site named for a page
    xhtml: bool = False  # the site named the page XHTML


async def system_resolve(host: str, port: int) -> list[tuple[str, int]]:
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return [(info[4][0], int(info[4][1])) for info in infos]


_LIBC = ctypes.CDLL(None, use_errno=True) if sys.platform == "darwin" else None
QUARANTINE = "com.apple.quarantine"


def _quarantine(descriptor: int) -> None:
    """Mark a download as from the internet, so Gatekeeper asks before it runs or
    opens as an app (review round 1). Fails closed: a file that cannot carry the
    mark is not saved (review B2). Not macOS: nothing to set."""

    if _LIBC is None:
        return
    value = f"0081;{int(time.time()):08x};Delibra;".encode()
    if _LIBC.fsetxattr(descriptor, QUARANTINE.encode(), value, len(value), 0, 0) != 0:
        LOGGER.warning("could not set %s on a download: errno %d", QUARANTINE, ctypes.get_errno())
        raise FetchError("could not mark the file as downloaded from the internet (quarantine)")


class _PartFile:
    """A `.part-<id>` file in a symlink-free project folder, renamed on commit."""

    def __init__(self, project_root: Path, folder: str, name: str, request_id: str) -> None:
        self.project_root, self.folder, self.name = project_root, folder, name
        self.part = f".part-{request_id}"
        self.directory: int | None = None
        self.descriptor: int | None = None
        self.committed: str | None = None

    def __enter__(self) -> "_PartFile":
        try:
            ensure_project_subdirectory(self.project_root, self.folder)
            self._context = open_project_directory(self.project_root, writable_root_parts(self.folder))
            self.directory = self._context.__enter__()
        except StorageError as exc:
            raise FetchError(f"download folder is unavailable: {exc}") from exc
        try:
            os.unlink(self.part, dir_fd=self.directory)
        except FileNotFoundError:
            pass
        self.descriptor = os.open(self.part, _CREATE_READABLE, 0o644, dir_fd=self.directory)
        try:
            _quarantine(self.descriptor)
        except FetchError:
            self.__exit__(None, None, None)  # a with-statement never exits a failed __enter__
            raise
        return self

    def write(self, data: bytes) -> None:
        view = memoryview(data)
        while view:
            view = view[os.write(self.descriptor, view):]

    async def check_type(self, expected: str | None, detected: str) -> TypeCheck:
        """In a thread: an Office file's own list can be long. The thread closes its own handle."""

        handle = os.fdopen(os.dup(self.descriptor), "rb")

        def check() -> TypeCheck:
            with handle:
                return check_type(expected, detected, handle)

        return await asyncio.to_thread(check)

    def commit(self) -> str:
        os.close(self.descriptor)
        self.descriptor = None
        stem, suffix = PurePosixPath(self.name).stem, PurePosixPath(self.name).suffix
        # link() never replaces: EEXIST means another download or an agent
        # owns that name, so try the next suffix (plan review B2).
        for number in range(1, NAME_ATTEMPTS + 1):
            candidate = self.name if number == 1 else f"{stem}-{number}{suffix}"
            try:
                os.link(self.part, candidate, src_dir_fd=self.directory,
                        dst_dir_fd=self.directory, follow_symlinks=False)
            except FileExistsError:
                continue
            except OSError as exc:
                raise FetchError(f"could not save the file: {exc.strerror or type(exc).__name__}") from exc
            break
        else:
            raise FetchError("could not save the file: no free name")
        self.committed = candidate
        try:
            os.unlink(self.part, dir_fd=self.directory)
        except OSError:
            pass  # the saved file is complete; a stray part file is harmless
        return candidate

    def __exit__(self, *exc: object) -> None:
        if self.descriptor is not None:
            os.close(self.descriptor)
        if self.committed is None and self.directory is not None:
            try:
                os.unlink(self.part, dir_fd=self.directory)
            except FileNotFoundError:
                pass
        if self.directory is not None:
            self._context.__exit__(None, None, None)


def refuse_layers(response: httpx.Response) -> None:
    """httpx unpacks every layer in memory before any limit here sees it; one layer it unpacks piece by piece."""

    layers = response.headers.get_list("content-encoding", split_commas=True)
    if len([layer for layer in layers if layer.strip().lower() not in ("", "identity")]) > 1:
        raise FetchError("the answer is compressed more than once")


class Fetcher:
    def __init__(self, resolve: Resolver = system_resolve,
                 address_allowed: Callable[[str], bool] = is_public_address) -> None:
        self._resolve = resolve
        self._allowed = address_allowed

    async def vetted(self, host: str, port: int) -> tuple[str, int]:
        # Reasons never name the host: a hidden URL's host can be its payload (B3).
        try:
            pairs = await self._resolve(host, port)
        except OSError as exc:
            raise FetchError("could not resolve the host") from exc
        if not pairs:
            raise FetchError("could not resolve the host")
        if not all(self._allowed(address) for address, _ in pairs):
            raise HomeNetwork("the host resolves to a non-public address")
        return pairs[0]

    async def fetch(self, url: str, *, check_first: bool, project_root: Path, folder: str,
                    filename: str | None, request_id: str, budget: Budget,
                    on_type: Callable[[str], None] = lambda kind: None, expected: str | None = None) -> FetchResult:
        """`expected` is the type an earlier try's redirect named. `on_type` hears the type a redirect names as soon as it is known, so that it is kept
        however this download ends (DL1-15)."""

        # httpx's timeout bounds each read; this bounds the whole download, so
        # a slow-drip server cannot hold a download slot for ever.
        try:
            async with asyncio.timeout(DOWNLOAD_TIMEOUT):
                return await self._fetch(url, check_first, project_root, folder, filename, request_id, budget, on_type, expected)
        except TimeoutError as exc:
            raise FetchError("download timed out") from exc

    async def _fetch(self, url: str, check_first: bool, project_root: Path, folder: str,
                     filename: str | None, request_id: str, budget: Budget, on_type: Callable[[str], None],
                     expected: str | None) -> FetchResult:
        current, expected = url, expected_type(filename, url) or expected
        hops: list[str] = []
        timeout = httpx.Timeout(DOWNLOAD_TIMEOUT, connect=CONNECT_TIMEOUT)
        async with httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=timeout,
                                     headers={"User-Agent": USER_AGENT}) as client:
            for hop in range(MAX_REDIRECTS + 1):
                if hop or check_first:
                    flags = url_flags(current)
                    if flags:
                        raise FetchError(("redirect refused: " if hop else "refused: ") + ", ".join(flags))
                extension = refused_extension(filename, current)
                if extension is not None:  # before every hop, on the name it would be saved as
                    raise FetchError(f"executable file type refused (.{extension})")
                host = (urlsplit(current).hostname or "").lower()
                response = await self._open(client, current, {"Accept-Encoding": "identity"} if expected == "gzip" else {})
                try:
                    if response.status_code in _REDIRECTS:
                        location = response.headers.get("location")
                        if not location:
                            raise FetchError("redirect without a Location")
                        current = urljoin(current, location)
                        hops.append(current)
                        if expected is None and (expected := expected_type(filename, url, *hops)) is not None:
                            on_type(expected)
                        continue
                    if response.status_code != 200:
                        raise FetchError(f"HTTP {response.status_code}", status=response.status_code)
                    name = sanitize_filename(filename, current)
                    return await self._save(
                        response, current, project_root, f"{folder}/{safe_host(host)}", name, request_id, budget, expected,
                    )
                finally:
                    await response.aclose()
            raise FetchError("too many redirects")

    async def _open(self, client: httpx.AsyncClient, url: str, headers: dict[str, str]) -> httpx.Response:
        """One request, to the address that was checked. The caller closes the answer."""

        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        https = parts.scheme == "https"
        address, port = await self.vetted(host, parts.port or (443 if https else 80))
        shown = f"[{address}]" if ":" in address else address
        target = f"{parts.scheme}://{shown}:{port}{parts.path or '/'}" + (f"?{parts.query}" if parts.query else "")
        request = client.build_request(
            "GET", target, headers={"Host": host} | headers, extensions={"sni_hostname": host} if https else {})
        client.cookies.clear()  # no cookie follows a redirect to another host
        try:
            return await client.send(request, stream=True)
        except httpx.HTTPError as exc:
            if "location header" in str(exc):  # httpx reads it too, before anyone follows it
                raise FetchError("redirect refused: its address is malformed") from exc
            raise FetchError(f"connection failed: {type(exc).__name__}") from exc

    async def _refusal(self, url: str, reason: str) -> FetchError:
        """For an address that is not asked. One in the home network is refused as that, whatever else is wrong with it."""

        parts = urlsplit(url)
        try:
            await self.vetted((parts.hostname or "").lower(), parts.port or (443 if parts.scheme == "https" else 80))
        except HomeNetwork as exc:
            return exc
        except FetchError:
            pass
        return FetchError(reason)

    async def read(self, url: str, *, limit: int, longest: int, seconds: float) -> WebPage:
        """A page of at most `limit` bytes, with redirects to addresses of at most `longest` characters, under the rules of a download: every hop is checked, nothing is saved."""

        try:
            async with asyncio.timeout(seconds), httpx.AsyncClient(
                    trust_env=False, follow_redirects=False, timeout=httpx.Timeout(seconds, connect=CONNECT_TIMEOUT),
                    headers={"User-Agent": USER_AGENT}) as client:
                for hop in range(MAX_REDIRECTS + 1):
                    if flags := url_flags(url):
                        reason = ("redirect refused: " if hop else "refused: ") + ", ".join(flags)
                        raise HomeNetwork(reason) if {"host", "scheme"} & {*flags} else await self._refusal(url, reason)
                    response = await self._open(client, url, {})
                    try:
                        if response.status_code in _REDIRECTS:
                            if not (location := response.headers.get("location")):
                                raise FetchError("redirect without a Location")
                            try:
                                url = urljoin(url, location)
                                urlsplit(url).port  # noqa: B018 - it says whether the address can be read
                            except ValueError:
                                raise FetchError("redirect refused: its address is malformed") from None
                            if len(url) > longest:
                                raise await self._refusal(url, f"redirect refused: its address is over {longest:,} characters")
                            continue
                        if response.status_code != 200:
                            raise FetchError(f"HTTP {response.status_code}", status=response.status_code)
                        refuse_layers(response)
                        data = bytearray()
                        async for chunk in response.aiter_bytes(CHUNK):
                            data += chunk
                            if len(data) > limit:
                                raise FetchError(f"the page is over the {limit // 1024 ** 2} MB limit")
                        return WebPage(url, bytes(data), response.headers.get("content-type", ""))
                    finally:
                        await response.aclose()
                raise FetchError("too many redirects")
        except TimeoutError as exc:
            raise FetchError("the page took too long") from exc
        except (httpx.HTTPError, httpx.InvalidURL, ValueError) as exc:  # an address may still be one that httpx can't use
            raise FetchError(f"reading failed: {type(exc).__name__}") from exc

    async def _save(self, response: httpx.Response, final_url: str, project_root: Path,
                    folder: str, name: str, request_id: str, budget: Budget,
                    expected: str | None = None) -> FetchResult:
        refuse_layers(response)
        # Some sites label a .gz file itself as gzip-encoded: unpacking it would save another file.
        # A packed web page is still unpacked, so that it is named and reported as one.
        as_sent = (expected == "gzip" and not is_page_media(response.headers.get("content-type", ""))
                   and response.headers.get("content-encoding", "").strip().lower() in ("gzip", "x-gzip"))

        async def chunks() -> AsyncIterable[bytes]:
            try:
                async for chunk in response.aiter_raw(CHUNK) if as_sent else response.aiter_bytes(CHUNK):
                    yield chunk
            except httpx.HTTPError as exc:
                raise FetchError(f"download failed: {type(exc).__name__}") from exc

        return await save_chunks(
            chunks(), final_url, project_root, folder, name, request_id, budget,
            length=response.headers.get("content-length", ""), expected=expected,
            media=response.headers.get("content-type", ""),
        )


async def save_chunks(chunks: AsyncIterable[bytes], final_url: str, project_root: Path, folder: str, name: str,
                      request_id: str, budget: Budget, *, length: str = "", expected: str | None = None, media: str = "",
                      accept: Callable[[TypeCheck], None] = lambda check: None) -> FetchResult:
    """Every file Delibra saves for a request goes through here: a direct download, the
    hidden browser's file and one the user adds. `accept` may still refuse it by raising."""

    if length.isdigit() and int(length) > FILE_MAX_BYTES:
        raise FetchError("file is over the 100 MB limit")
    reserved = await budget.reserve(min(int(length), FILE_MAX_BYTES) if length.isdigit() else FILE_MAX_BYTES)
    written, digest, head = 0, sha256(), b""
    try:
        with _PartFile(project_root, folder, name, request_id) as part:
            async for chunk in chunks:
                if written + len(chunk) > FILE_MAX_BYTES:
                    raise FetchError("file is over the 100 MB limit")
                if written + len(chunk) > reserved:
                    reserved += await budget.reserve(written + len(chunk) - reserved)
                    if written + len(chunk) > reserved:
                        raise FetchError("run download budget exhausted")
                if len(head) < HEAD_BYTES:
                    head += chunk[: HEAD_BYTES - len(head)]
                    if len(head) >= 4 and is_executable(head):
                        raise FetchError("executable content refused")
                part.write(chunk)
                digest.update(chunk)
                written += len(chunk)
            if is_executable(head):
                raise FetchError("executable content refused")
            detected = detect_type(head, media)
            check = await part.check_type(expected, detected)
            if check.warning is not None and detected == "html":
                # Named by what it is, within the length limit.
                part.name = safe_name(f"{PurePosixPath(name).stem}.html", max_chars=DOWNLOAD_NAME_MAX_CHARS)
            await budget.release(reserved - written)
            reserved = written
            accept(check)
            saved = part.commit()  # last: nothing after it can fail or be cancelled
    finally:
        if reserved > written:
            await budget.release(reserved - written)
    return FetchResult(final_url, f"{folder}/{saved}", digest.hexdigest(), written, detected, check.warning, expected,
                       header_charset(media), is_xhtml(media))


def remove_saved(project_root: Path, path: str, digest: str) -> None:
    """Remove a file just published for a record that was not updated, if it is still the same."""

    folder, _, leaf = path.rpartition("/")
    with suppress(OSError, StorageError), open_project_directory(project_root, writable_root_parts(folder)) as at:
        descriptor = os.open(leaf, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=at)
        with os.fdopen(descriptor, "rb") as handle:
            same = file_digest(handle, "sha256").hexdigest() == digest
        if same:
            os.unlink(leaf, dir_fd=at)
