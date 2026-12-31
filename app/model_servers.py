"""The user's own model servers for Pi agents (design 2026-12-26 revision 5).

Stored in $DELIBRA_HOME/config.json under ``model_servers``, by a random permanent id.
Nothing here is built for one server: the defaults suit a single-user server at home.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
import contextlib
from dataclasses import asdict, dataclass, fields, replace
import ipaddress
import json
from pathlib import Path
import re
import socket
import ssl
import threading
from typing import TypeVar
from urllib.parse import urlsplit
from uuid import uuid4

import httpx

from app.config import read_config_file, write_config_file
from app.security import Network, within_networks

CONFIG_KEY = "model_servers"
SERVERS_MAX = 16
NAME_MAX = 40
URL_MAX = 500
MODEL_MAX = 200
CONTEXT_MIN, CONTEXT_DEFAULT, CONTEXT_MAX = 16_384, 32_768, 10_000_000
OUTPUT_DEFAULT, OUTPUT_MIN = 32_768, 1_024
RESERVE_EXTRA = 8_192  # room for the next prompt and tool results before Pi compacts
USABLE_MIN = 8_192  # tokens of a conversation Pi must be able to hold
KEEP_RECENT_MAX = 20_000  # Pi's own default
PARALLEL_MAX, RETRIES_MAX, TIMEOUT_MAX = 16, 5, 14_400
THINKING_FORMATS = {"qwen-chat-template": "Qwen chat template", "qwen": "Qwen", "none": "None"}
QUOTAS = {"unmetered": "Unmetered", "unknown": "Unknown"}
ON_CHANGE = {"ask": "Stop and ask", "continue": "Continue the same chats on the new server"}
DISCOVERY_SECONDS = 5.0
DISCOVERY_MAX_BYTES = 1024 * 1024
MODELS_MAX = 200
CONNECT_SECONDS = 1.5  # for each address of a name that has several

_ID = re.compile(r"server-[0-9a-f]{32}\Z")
_HOST = re.compile(r"[a-z0-9]([a-z0-9._-]*[a-z0-9])?\Z")
_LOOPBACK: tuple[Network, ...] = (ipaddress.ip_network("127.0.0.0/8"), ipaddress.ip_network("::1/128"))
_PRIVATE: tuple[Network, ...] = (*_LOOPBACK, *map(ipaddress.ip_network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7")))
Resolver = Callable[[str, int], list[str]]
T = TypeVar("T")
_LOOKUPS = threading.BoundedSemaphore(2)  # how many name lookups can hang at once


class ModelServerError(ValueError):
    """A setting the user can correct; the text is shown as it is."""


class NameNotFound(ModelServerError):
    """The address may be fine: its name just has no answer now."""


@dataclass(frozen=True)
class ModelServer:
    id: str
    name: str
    url: str
    model: str
    context: int = CONTEXT_DEFAULT
    enabled: bool = True
    private_http: bool = True
    output: int = 0  # 0: worked out from the context
    reserve: int = 0  # 0: worked out from the output limit
    thinking: str = "qwen-chat-template"
    parallel: int = 1
    quota: str = "unmetered"
    on_change: str = "ask"
    retries: int = 1
    timeout: int = 0  # seconds; 0: Delibra's own


@dataclass(frozen=True)
class Limits:
    """What Pi is told about the model's window, in tokens."""

    context: int
    output: int
    reserve: int
    keep_recent: int


@dataclass(frozen=True)
class Destination:
    """Where a launch connects: `url` for Pi, `host:port` for the sandbox. `addresses`: what an HTTPS name was found to be."""

    url: str
    host: str
    port: int
    loopback: bool
    addresses: tuple[str, ...] = ()


def new_id() -> str:
    return f"server-{uuid4().hex}"


def turn_limits(context: int, output: int = 0, reserve: int = 0) -> Limits:
    """One consistent set, for the server or for an agent's own model (review finding 8)."""

    if not CONTEXT_MIN <= context <= CONTEXT_MAX:
        raise ModelServerError(f"Context size must be from {CONTEXT_MIN:,} to {CONTEXT_MAX:,} tokens")
    output = output or min(OUTPUT_DEFAULT, context // 4)
    reserve = reserve or output + min(RESERVE_EXTRA, context // 8)
    if output < OUTPUT_MIN:
        raise ModelServerError(f"Output limit must be at least {OUTPUT_MIN:,} tokens")
    if reserve <= output:
        raise ModelServerError("Space kept free must be larger than the output limit")
    if context - reserve < USABLE_MIN:
        raise ModelServerError(
            f"The context leaves {max(0, context - reserve):,} tokens for the conversation; at least {USABLE_MIN:,} "
            "are needed. Lower the output limit or the space kept free")
    return Limits(context, output, reserve, min(KEEP_RECENT_MAX, (context - reserve) // 2))


def limits_of(server: ModelServer) -> Limits:
    return turn_limits(server.context, server.output, server.reserve)


def normalized_url(url: str) -> str:
    """One spelling per address, so two entries for one server are seen as one."""

    refused = ModelServerError("Address must look like http://192.168.1.10:8080/v1, without user name, query or fragment")
    if len(url) > URL_MAX or not url.isascii() or any(not 32 < ord(char) < 127 for char in url) or "\\" in url:
        raise refused
    try:
        parts = urlsplit(url)
        host, port = (parts.hostname or "").lower().rstrip("."), parts.port
    except ValueError:
        raise refused from None
    if parts.scheme not in ("http", "https") or "@" in parts.netloc or "?" in url or "#" in url or port == 0:
        raise refused
    try:
        address = ipaddress.ip_address(host)
        shown = f"[{address}]" if address.version == 6 else str(address)
    except ValueError:
        if not _HOST.match(host) or ".." in host or re.fullmatch(r"[0-9.]+|0x[0-9a-f]+", host.rsplit(".", 1)[-1]):
            raise refused from None  # also 127.1 and 0x7f000001, which some clients read as addresses
        shown = host
    path = parts.path.rstrip("/")
    if any(part in (".", "..") for part in path.split("/")) or "%" in path or "//" in path:
        raise refused
    return f"{parts.scheme}://{shown}:{port or (443 if parts.scheme == 'https' else 80)}{path}"


def resolve_host(host: str, port: int) -> list[str]:
    """IPv6 only without an IPv4 address. Asked for both, macOS waits 5 seconds for the IPv6 address of a .local name that
    /etc/hosts gives just an IPv4 one. Plain HTTP goes to an address found here, so one that isn't asked for is never used."""

    try:
        found = socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM)
    except socket.gaierror:
        found = socket.getaddrinfo(host, port, socket.AF_INET6, socket.SOCK_STREAM)
    return list(dict.fromkeys(str(item[4][0]) for item in found))


def destination(url: str, private_http: bool, resolve: Resolver = resolve_host) -> Destination:
    """The address one launch may use, checked now. Plain HTTP goes only to this machine or, when
    allowed, a private network, and to the very IP that was checked: a name may answer
    differently a moment later. HTTPS keeps its name, which its certificate proves."""

    url = normalized_url(url)
    parts = urlsplit(url)
    host, port = parts.hostname or "", parts.port or 0
    try:
        addresses = [ipaddress.ip_address(host)]
    except ValueError:
        try:
            addresses = [ipaddress.ip_address(item.split("%", 1)[0]) for item in resolve(host, port)]
        except (OSError, ValueError):
            addresses = []
        if not addresses:
            raise NameNotFound(f"The name {host} was not found on this network") from None
    loopback = all(within_networks(item, _LOOPBACK) for item in addresses)
    if parts.scheme == "https":
        found = tuple(str(item) for item in sorted(addresses, key=lambda item: item.version) if str(item) != host)
        return Destination(url, host, port, loopback, found)
    if not all(within_networks(item, _PRIVATE) for item in addresses):
        raise ModelServerError("Plain HTTP is allowed only to this machine or a private network; use HTTPS")
    if not loopback and not private_http:
        raise ModelServerError("Plain HTTP on the private network is switched off for this server; use HTTPS")
    chosen = min(addresses, key=lambda item: item.version)
    literal = f"[{chosen}]" if chosen.version == 6 else str(chosen)
    return Destination(f"http://{literal}:{port}{parts.path}", str(chosen), port, loopback)


async def locate(url: str, private_http: bool, seconds: float = DISCOVERY_SECONDS) -> Destination:
    """`destination`, for at most `seconds`: a name server may never answer."""

    with contextlib.suppress(NameNotFound):  # an IP address needs no lookup, also while others hang
        return destination(url, private_http, _no_lookup)
    try:
        async with asyncio.timeout(seconds):
            return await _abandonable(lambda: destination(url, private_http))
    except TimeoutError:
        raise NameNotFound(f"The name in the address was not found within {seconds:g} seconds") from None


async def _abandonable(func: Callable[[], T]) -> T:
    """A name lookup can't be interrupted. In a daemon thread, unlike an executor's, one that hangs doesn't keep
    Delibra from stopping."""

    while not _LOOKUPS.acquire(blocking=False):
        await asyncio.sleep(0.05)
    loop = asyncio.get_running_loop()
    future: asyncio.Future[T] = loop.create_future()

    def deliver(result: T | None, error: Exception | None) -> None:
        if future.done():
            return  # nobody waits any more
        if error is not None:
            future.set_exception(error)
        else:
            future.set_result(result)

    def work() -> None:
        result = error = None
        try:
            result = func()
        except Exception as exc:
            error = exc
        finally:
            _LOOKUPS.release()
        with contextlib.suppress(RuntimeError):  # the event loop has ended
            loop.call_soon_threadsafe(deliver, result, error)

    try:
        threading.Thread(target=work, name="model-server-name", daemon=True).start()
    except RuntimeError:  # no more threads
        _LOOKUPS.release()
        raise
    return await future


def _no_lookup(_host: str, _port: int) -> list[str]:
    return []


_CHOICES = {"thinking": THINKING_FORMATS, "quota": QUOTAS, "on_change": ON_CHANGE}
_RANGES = {"parallel": (1, PARALLEL_MAX, "Parallel turns"), "retries": (0, RETRIES_MAX, "Retries"),
           "timeout": (0, TIMEOUT_MAX, "Turn time limit")}


def usable_model(model: str) -> bool:
    """One rule for what a server lists and what is saved. Pi would read a leading hyphen as an option."""

    return 1 <= len(model) <= MODEL_MAX and model.isprintable() and model == model.strip() and not model.startswith("-")


def checked(server: ModelServer) -> ModelServer:
    """The entry as it is stored, or why not. No network."""

    for item in fields(ModelServer):
        if type(getattr(server, item.name)) is not {"str": str, "int": int, "bool": bool}[str(item.type)]:
            raise ModelServerError(f"{item.name} has the wrong type")
    if not _ID.match(server.id):
        raise ModelServerError("The server id is invalid")
    name, model = server.name.strip(), server.model.strip()
    if not 1 <= len(name) <= NAME_MAX or not name.isprintable():
        raise ModelServerError(f"Name must be 1 to {NAME_MAX} printable characters")
    if not usable_model(model):
        raise ModelServerError("Enter the model's id, as the server lists it")
    for key, choices in _CHOICES.items():
        if getattr(server, key) not in choices:
            raise ModelServerError(f"{key} must be one of: {', '.join(choices)}")
    for key, (low, high, label) in _RANGES.items():
        if not low <= getattr(server, key) <= high:
            raise ModelServerError(f"{label} must be from {low} to {high}")
    if server.output < 0 or server.reserve < 0:
        raise ModelServerError("Token limits cannot be negative")
    limits_of(server)
    url = normalized_url(server.url)
    try:
        destination(url, server.private_http, _no_lookup)
    except NameNotFound:
        pass  # a name is looked up on save and before every connection
    return replace(server, name=name, model=model, url=url)


def read_servers(home: Path) -> tuple[dict[str, ModelServer], list[str]]:
    """The valid entries by id, and one sentence for each invalid one, which is left out: a
    damaged entry must not stop Delibra or the other servers."""

    raw = read_config_file(home).get(CONFIG_KEY, {})
    if not isinstance(raw, dict):
        return {}, ["model_servers in config.json is not an object, so no model server is available"]
    servers: dict[str, ModelServer] = {}
    problems = []
    for server_id, body in list(raw.items())[:SERVERS_MAX]:
        try:
            if not isinstance(body, dict):
                raise ModelServerError("the entry is not an object")
            servers[server_id] = checked(ModelServer(**{**body, "id": server_id}))
        except (TypeError, ModelServerError) as exc:
            reason = str(exc) if isinstance(exc, ModelServerError) else "a field is missing or unknown"
            problems.append(f"Model server {server_id[:50]!r} in config.json is not used: {reason}")
    if len(raw) > SERVERS_MAX:
        problems.append(f"Only the first {SERVERS_MAX} model servers in config.json are used")
    return servers, problems


def server_ids(home: Path) -> frozenset[str]:
    """Of all entries, also those left out as invalid. ValueError when they can't be read."""

    raw = read_config_file(home).get(CONFIG_KEY, {})
    if not isinstance(raw, dict):
        raise ValueError("model_servers in config.json is not an object")
    return frozenset(raw)


def save_server(home: Path, server: ModelServer) -> ModelServer:
    server = checked(server)
    data = read_config_file(home)
    raw = data.get(CONFIG_KEY, {})
    if not isinstance(raw, dict):  # the user's own text; saving would replace it
        raise ModelServerError("model_servers in config.json is not an object; correct or remove it first")
    raw = dict(raw)
    if server.id not in raw and len(raw) >= SERVERS_MAX:
        raise ModelServerError(f"At most {SERVERS_MAX} model servers can be saved")
    others = [item for key, item in read_servers(home)[0].items() if key != server.id]
    if any(item.name.casefold() == server.name.casefold() for item in others):
        raise ModelServerError("Another model server already has this name")
    raw[server.id] = {key: value for key, value in asdict(server).items() if key != "id"}
    write_config_file(home, {**data, CONFIG_KEY: raw})
    return server


def remove_server(home: Path, server_id: str) -> None:
    data = read_config_file(home)
    raw = data.get(CONFIG_KEY)
    if isinstance(raw, dict) and server_id in raw:
        write_config_file(home, {**data, CONFIG_KEY: {key: item for key, item in raw.items() if key != server_id}})


def parallel_limit(servers: Mapping[str, ModelServer], url: str) -> int:
    """The lowest limit among the entries for one address."""

    return min((item.parallel for item in servers.values() if item.url == url), default=1)


@dataclass(frozen=True)
class Listed:
    model: str
    context: int | None  # None: not reported, or a size Delibra can't use


async def discover(url: str, private_http: bool, seconds: float = DISCOVERY_SECONDS) -> tuple[Listed, ...]:
    """The server's own models. One time limit for the name, the connection and the answer."""

    try:
        async with asyncio.timeout(seconds):
            return await ask_server(await locate(url, private_http, seconds))
    except TimeoutError:
        raise ModelServerError(f"The model server did not answer within {seconds:g} seconds") from None


async def ask_server(target: Destination) -> tuple[Listed, ...]:
    """One address, no redirect, no proxy. The caller limits the time."""

    listed = await _get(target, "/models")
    rows = listed.get("data") if isinstance(listed, dict) else None
    models = [Listed(row["id"], _context(row)) for row in (rows if isinstance(rows, list) else [])
              if isinstance(row, dict) and isinstance(row.get("id"), str) and usable_model(row["id"])]
    if not models:
        raise ModelServerError("The server answered, but listed no model that Pi can use")
    return tuple(models[:MODELS_MAX])


def _context(row: dict[str, object]) -> int | None:
    meta = row.get("meta")
    size = meta.get("n_ctx") if isinstance(meta, dict) else row.get("max_model_len")
    return size if type(size) is int and CONTEXT_MIN <= size <= CONTEXT_MAX else None


async def _first_answer(client: httpx.AsyncClient, requests: list[httpx.Request]) -> httpx.Response:
    for request in requests[:-1]:
        with contextlib.suppress(httpx.ConnectError, httpx.ConnectTimeout):
            return await client.send(request, stream=True)
    return await client.send(requests[-1], stream=True)


async def _get(target: Destination, path: str) -> object:
    """An HTTPS name was looked up already, in a thread that may hang; the HTTP client would look it up again in one that
    may not. So it connects to the address, and the name goes where it counts: `Host` and the certificate."""

    url, body = httpx.URL(target.url + path), bytearray()
    headers = {"Host": url.netloc.decode("ascii"), "Accept": "application/json", "Accept-Encoding": "identity"}
    extensions = {"sni_hostname": target.host} if target.addresses else {}
    timeout = httpx.Timeout(None, connect=CONNECT_SECONDS if len(target.addresses) > 1 else None)
    try:
        async with httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=timeout,
                                     verify=ssl.create_default_context()) as client:
            answer = await _first_answer(client, [
                client.build_request("GET", url.copy_with(host=address), headers=headers, extensions=extensions)
                for address in target.addresses or (target.host,)])
            async with contextlib.aclosing(answer):
                if answer.status_code != 200:
                    raise ModelServerError(f"The model server answered with HTTP {answer.status_code} to {url.path}")
                # Unpacked data could be far larger than what was sent, so none is asked for or unpacked.
                async for chunk in answer.aiter_raw():
                    body += chunk
                    if len(body) > DISCOVERY_MAX_BYTES:
                        raise ModelServerError("The model server's list of models is larger than 1 MB")
    except (httpx.HTTPError, OSError) as exc:
        raise ModelServerError(f"The model server can't be reached ({type(exc).__name__})") from None
    try:
        return json.loads(body)
    except (ValueError, RecursionError):
        raise ModelServerError("The model server's answer is not JSON") from None
