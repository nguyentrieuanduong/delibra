"""Localhost request-boundary protections and form validation."""

from __future__ import annotations

from dataclasses import dataclass
from http import HTTPStatus
import ipaddress
import re
from typing import Any, Awaitable, Callable, Iterable
from urllib.parse import urlsplit

from fastapi import HTTPException, Request

from app import platform_support
from app.pass_prompts import PASS_PROMPT_TEMPLATE_MAX_CHARS
from app.prompts import PromptError, checked_template
from app.storage import normalize_agent_name, sanitize_name


Scope = dict[str, Any]
Message = dict[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]


# Add file (DL1.3): the only request that may be larger than the app-wide limit.
_ADD_FILE_PATH = re.compile(r"/projects/[^/]+/downloads/D[1-9][0-9]{0,8}/file")
ADD_FILE_MAX_BYTES = 100 * 1024 * 1024


class RequestBodyTooLarge(Exception):
    pass


def _header(scope: Scope, name: bytes) -> str | None:
    for key, value in scope.get("headers", []):
        if key.lower() == name:
            return value.decode("latin-1")
    return None


def _parse_authority(value: str) -> tuple[str, int | None] | None:
    candidate = value.strip()
    if not candidate or any(character.isspace() for character in candidate):
        return None
    try:
        parsed = urlsplit(f"//{candidate}")
        port = parsed.port
    except ValueError:
        return None
    if (
        parsed.hostname is None
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path
        or parsed.query
        or parsed.fragment
    ):
        return None
    return parsed.hostname.lower(), port


LOCALHOST = "localhost"
# Widens which Host values are accepted; it never widens what parses as one.
WILDCARD_HOST = "*"


Network = ipaddress.IPv4Network | ipaddress.IPv6Network
Address = ipaddress.IPv4Address | ipaddress.IPv6Address


def parse_network(value: str) -> Network | None:
    """One CIDR range, or None for anything that is not written as one.

    Only a ``/`` makes an entry a range, so a bare address stays an authority
    that matches any port rather than becoming a silent /32.
    """

    if "/" not in value:
        return None
    try:
        # Non-strict: "my address slash prefix" is the common shorthand and
        # denotes exactly one range, so it is read rather than refused.
        return ipaddress.ip_network(value, strict=False)
    except ValueError:
        return None


def _address(value: str) -> Address | None:
    try:
        parsed = ipaddress.ip_address(value)
    except ValueError:
        return None
    # A dual-stack listener reports IPv4 peers in v4-mapped form; compare them
    # as the IPv4 addresses an operator actually wrote down.
    return getattr(parsed, "ipv4_mapped", None) or parsed


def _is_loopback(address: Address | None) -> bool:
    return address is not None and address.is_loopback


LOCAL_ONLY_REFUSAL = "The sandbox is off (config.json): only this machine can use Delibra"


def _peer_address(scope: Scope) -> Address | None:
    client = scope.get("client")
    peer = client[0] if client else None
    return _address(peer) if peer else None


def is_loopback_client(request: Request) -> bool:
    return _is_loopback(_peer_address(request.scope))


CODING_ONLY_HERE = "Only this machine may change code execution settings"
CODE_EXECUTION_HERE = "Only this machine can run agents with code execution."
HELD_RUN_HERE = ("An earlier Auto run has agents with code execution and a pending must-read note, which a new run "
                 "would retire. Only this machine can start one now.")
# Prompts that reach build runs, downloads or the model check (PromptSpec.lan_editable).
PROMPT_ONLY_HERE = "Only this machine can change this prompt"


def require_code_execution_local(request: Request, involved: bool) -> None:
    """Agents with code execution run commands as the operator: when code execution
    is involved, only this machine may act (user decision 2026-11-25: research-only
    projects keep their LAN behaviour). Callers use app/routes/guards.py."""

    if involved:
        require_loopback_client(request, CODE_EXECUTION_HERE)


def require_loopback_client(
    request: Request, reason: str = "Only this machine can change this setting"
) -> None:
    """Gate actions that widen what agents may do: this machine only.

    Delibra has no user authentication, so a LAN peer that may start a build
    run could execute code as the operator. `reason` is the 403's detail.
    """

    if not is_loopback_client(request):
        raise HTTPException(status_code=403, detail=reason)


def within_networks(address: Address | None, networks: tuple[Network, ...]) -> bool:
    return address is not None and any(
        address.version == network.version and address in network
        for network in networks
    )


def normalize_allowed_host(value: str) -> str:
    """Canonical form of one allowlist entry, raising ValueError on garbage.

    Entries are authorities or CIDR ranges, never URLs: ``192.168.1.50:8000``
    binds that one port, a bare ``my-mac.local`` matches any port,
    ``192.168.1.0/24`` matches any address in range on any port, and ``*``
    accepts anything.
    """

    candidate = value.strip()
    if candidate == WILDCARD_HOST:
        return WILDCARD_HOST
    network = parse_network(candidate)
    if network is not None:
        return str(network)
    parsed = _parse_authority(candidate)
    if parsed is None:
        raise ValueError(
            f"allowed host {value!r} must be a host or host:port authority"
        )
    hostname, port = parsed
    # urlsplit strips the brackets an IPv6 literal needs to round-trip.
    literal = f"[{hostname}]" if ":" in hostname else hostname
    return literal if port is None else f"{literal}:{port}"


def normalize_allowed_client(value: str) -> str:
    """Canonical form of one peer-address entry, raising ValueError on garbage.

    Unlike a Host entry this restricts who may connect at all, so every entry is
    an address or a range; a bare address is stored as the single-address
    network it denotes.
    """

    candidate = value.strip()
    if candidate == WILDCARD_HOST:
        return WILDCARD_HOST
    try:
        return str(ipaddress.ip_network(candidate, strict=False))
    except ValueError as exc:
        raise ValueError(
            f"allowed client {value!r} must be an IP address or CIDR range"
        ) from exc


def _same_origin(value: str, host: str, scheme: str) -> bool:
    try:
        parsed = urlsplit(value)
        origin_port = parsed.port
    except ValueError:
        return False
    host_parts = _parse_authority(host)
    if host_parts is None or parsed.hostname is None:
        return False
    if parsed.path or parsed.query or parsed.fragment or parsed.username is not None:
        return False
    expected_port = host_parts[1] or (443 if scheme == "https" else 80)
    actual_port = origin_port or (443 if parsed.scheme == "https" else 80)
    return (
        parsed.scheme == scheme
        and parsed.hostname.lower() == host_parts[0]
        and actual_port == expected_port
    )


def _no_store_html(message: Message) -> Message:
    """Mark HTML `no-store` so Back refetches the page instead of reusing it.

    Pages reflect live state (a running Auto, a busy agent). A browser's
    history navigation reuses a cached document regardless of its age, so a
    page without this showed the state from when it was first loaded.
    """

    headers = list(message.get("headers", []))
    names = {name.lower() for name, _ in headers}
    content_type = next(
        (value for name, value in headers if name.lower() == b"content-type"), b""
    )
    if b"cache-control" in names or not content_type.lower().startswith(b"text/html"):
        return message
    return {**message, "headers": [*headers, (b"cache-control", b"no-store")]}


async def _plain_response(send: Send, status: int, text: str) -> None:
    body = text.encode("utf-8")
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"text/plain; charset=utf-8"),
                (b"content-length", str(len(body)).encode("ascii")),
                (b"connection", b"close"),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


@dataclass(frozen=True)
class AccessPolicy:
    """Allowed hosts and clients, parsed once so requests only compare."""

    allow_any_host: bool
    allowed_authorities: frozenset[tuple[str, int | None]]
    allowed_host_networks: tuple[Network, ...]
    allow_any_client: bool
    allowed_client_networks: tuple[Network, ...]
    restrict_clients: bool

    @classmethod
    def build(
        cls, allowed_hosts: tuple[str, ...], allowed_clients: tuple[str, ...]
    ) -> "AccessPolicy":
        normalized = [normalize_allowed_host(item) for item in allowed_hosts]
        clients = [normalize_allowed_client(item) for item in allowed_clients]
        allow_any_client = WILDCARD_HOST in clients
        return cls(
            allow_any_host=WILDCARD_HOST in normalized,
            allowed_authorities=frozenset(
                authority
                for authority in (
                    _parse_authority(item) for item in normalized if item != WILDCARD_HOST
                )
                if authority is not None
            ),
            allowed_host_networks=tuple(
                network
                for network in (parse_network(item) for item in normalized)
                if network is not None
            ),
            allow_any_client=allow_any_client,
            allowed_client_networks=tuple(
                network
                for network in (
                    parse_network(item) for item in clients if item != WILDCARD_HOST
                )
                if network is not None
            ),
            # Naming no client at all is what every install did before peer
            # filtering existed: the bind address is the access control, and this
            # check stays off until an operator turns it on.
            restrict_clients=bool(clients) and not allow_any_client,
        )

    def local_only(self) -> bool:
        """Blank clients leave access unrestricted. Host entries must be loopback authorities."""
        return (
            self.restrict_clients
            and all(network.is_loopback for network in self.allowed_client_networks)
            and not self.allow_any_host
            and not self.allowed_host_networks
            and all(name == LOCALHOST or _is_loopback(_address(name)) for name, _ in self.allowed_authorities)
        )


class AccessHolder:
    """The live access policy. Global settings replaces `policy` in one
    assignment; each request reads it once, so it sees one whole policy."""

    def __init__(self, policy: AccessPolicy) -> None:
        self.policy = policy


def access_refusal(policy: AccessPolicy, scope: Scope) -> str | None:
    """Why this peer or this Host may not use Delibra now, or None. Asked for every request, and
    again by the page's long stream before it sends."""

    # Sandbox-off design D9 (review SO-2): read per request from the same process-wide
    # flag the Codex argv and the converter wrapper read; no policy or Settings change undoes it.
    # Uvicorn may already have replaced the transport peer when it trusts proxy headers.
    if platform_support.any_sandbox_off() and (
        not _is_loopback(_peer_address(scope)) or _header(scope, b"x-forwarded-for") is not None
    ):
        return LOCAL_ONLY_REFUSAL
    # Before the Host check, so a peer outside the range learns nothing
    # about which Host values this server is configured to answer to.
    if not _client_allowed(policy, scope):
        return "Forbidden Client"
    host = _header(scope, b"host")
    return None if host is not None and _host_allowed(policy, host) else "Forbidden Host"


def _client_allowed(policy: AccessPolicy, scope: Scope) -> bool:
    if not policy.restrict_clients:
        return True
    address = _peer_address(scope)
    if _is_loopback(address):
        return True
    # A transport with no IP peer cannot be shown to be inside the range, so
    # a configured restriction fails closed rather than waving it through.
    return within_networks(address, policy.allowed_client_networks)


def _host_allowed(policy: AccessPolicy, value: str) -> bool:
    parsed = _parse_authority(value)
    if parsed is None:
        return False
    hostname, port = parsed
    address = _address(hostname)
    if hostname == LOCALHOST or _is_loopback(address):
        return True
    if policy.allow_any_host:
        return True
    # A portless entry matches any port; a ported one binds that port only.
    if (hostname, port) in policy.allowed_authorities or (
        hostname,
        None,
    ) in policy.allowed_authorities:
        return True
    # A range matches the literal a browser sent, never a name that would
    # resolve into it: this check reads the header and resolves nothing.
    return within_networks(address, policy.allowed_host_networks)


class LocalSecurityMiddleware:
    def __init__(self, app, *, body_limit: int, access: AccessHolder) -> None:
        self.app = app
        self.body_limit = body_limit
        self.access = access

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        refusal = access_refusal(self.access.policy, scope)
        if refusal is not None:
            await _plain_response(send, HTTPStatus.FORBIDDEN, refusal)
            return
        host = _header(scope, b"host")
        assert host is not None  # refused above

        if scope.get("method", "GET").upper() not in {"GET", "HEAD", "OPTIONS"}:
            # Fetch Metadata (review B4, chosen over per-form CSRF tokens): a
            # browser names where a request came from; only this page itself
            # ("same-origin") or the user ("none": typed, bookmarked) may change
            # state. Browsers send this or Origin; scripts and tests send neither.
            site = _header(scope, b"sec-fetch-site")
            if site is not None and site.lower() not in {"same-origin", "none"}:
                await _plain_response(send, HTTPStatus.FORBIDDEN, "Forbidden Fetch Site")
                return
            origin = _header(scope, b"origin")
            if origin is not None and not _same_origin(
                origin,
                host,
                str(scope.get("scheme", "http")),
            ):
                await _plain_response(send, HTTPStatus.FORBIDDEN, "Forbidden Origin")
                return

        body_limit = self.body_limit
        if scope.get("method") == "POST" and _ADD_FILE_PATH.fullmatch(str(scope.get("path", ""))):
            body_limit = max(body_limit, ADD_FILE_MAX_BYTES)  # counted as it streams, below
        content_length = _header(scope, b"content-length")
        if content_length is not None:
            try:
                if int(content_length) > body_limit:
                    await _plain_response(
                        send,
                        HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                        "Request body too large",
                    )
                    return
            except ValueError:
                await _plain_response(send, HTTPStatus.BAD_REQUEST, "Invalid Content-Length")
                return

        received = 0
        response_started = False

        async def limited_receive() -> Message:
            nonlocal received
            message = await receive()
            if message.get("type") == "http.request":
                received += len(message.get("body", b""))
                if received > body_limit:
                    raise RequestBodyTooLarge
            return message

        async def tracked_send(message: Message) -> None:
            nonlocal response_started
            if message.get("type") == "http.response.start":
                response_started = True
                message = _no_store_html(message)
            await send(message)

        try:
            await self.app(scope, limited_receive, tracked_send)
        except RequestBodyTooLarge:
            if not response_started:
                await _plain_response(
                    send,
                    HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                    "Request body too large",
                )


def validate_field(
    value: str,
    label: str,
    *,
    maximum: int,
    allow_empty: bool = False,
) -> str:
    if not allow_empty and not value.strip():
        raise HTTPException(status_code=422, detail=f"{label} must not be empty")
    if len(value) > maximum:
        raise HTTPException(
            status_code=422,
            detail=f"{label} must be at most {maximum} characters",
        )
    if "\x00" in value:
        raise HTTPException(status_code=422, detail=f"{label} contains invalid characters")
    return value


def validate_name(value: str, label: str = "Name") -> str:
    validate_field(value, label, maximum=200)
    try:
        return sanitize_name(value)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def validate_agent_name(value: str) -> str:
    try:
        return normalize_agent_name(value)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def validate_pass_prompt_template_field(value: str) -> str:
    validate_field(
        value,
        "Pass prompt",
        maximum=PASS_PROMPT_TEMPLATE_MAX_CHARS,
    )
    # The same rule as a stored Pass prompt (review round 1, 2026-11-19).
    try:
        return checked_template("pass", value)
    except PromptError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
