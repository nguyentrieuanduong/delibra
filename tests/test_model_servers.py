from __future__ import annotations

import asyncio
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import socket
import ssl
import subprocess
import sys
import threading
import time

import httpx
import pytest

from app import model_servers as ms
from app.model_servers import ModelServer, ModelServerError, checked, destination, normalized_url, turn_limits

SERVER = ModelServer("server-" + "a" * 32, "Home", "http://192.168.1.10:8080/v1", "qwen")


def names(*addresses: str):
    return lambda _host, _port: list(addresses)


@pytest.mark.parametrize(("typed", "stored"), [
    ("http://192.168.1.10:8080/v1/", "http://192.168.1.10:8080/v1"),
    ("HTTP://Box.Local/v1", "http://box.local:80/v1"),
    ("https://box.example", "https://box.example:443"),
    ("http://[::1]:8080/v1", "http://[::1]:8080/v1"),
])
def test_one_address_has_one_spelling(typed: str, stored: str) -> None:
    assert normalized_url(typed) == stored


@pytest.mark.parametrize("url", [
    "", "box:8080", "ftp://box/v1", "http://", "http://user@box/v1", "http://user:pass@box/v1", "http://box/v1?key=1",
    "http://box/v1#a", "http://box:0/v1", "http://box:99999/v1", "http://box/../v1", "http://box/%2e/v1", "http://127.1/v1",
    "http://2130706433/v1", "http://0x7f000001/v1", "http://bo x/v1", "http://box\\@evil/v1", "http://bòx/v1", "http://a..b/v1",
    "http://box/" + "v" * 500,
])
def test_an_unclear_address_is_refused(url: str) -> None:
    with pytest.raises(ModelServerError):
        normalized_url(url)


@pytest.mark.parametrize("address", ["192.168.1.10", "10.0.0.5", "172.16.3.4", "fd00::1"])
def test_plain_http_goes_to_a_private_network_unless_switched_off(address: str) -> None:
    target = destination("http://box.local:8080/v1", True, names(address))
    assert (target.host, target.loopback) == (address, False)
    assert target.url == f"http://{f'[{address}]' if ':' in address else address}:8080/v1"  # the checked IP, not the name
    with pytest.raises(ModelServerError, match="switched off"):
        destination("http://box.local:8080/v1", False, names(address))


@pytest.mark.parametrize("answer", [
    ["8.8.8.8"], ["192.168.1.10", "8.8.8.8"], ["0.0.0.0"], ["169.254.169.254"], ["100.64.0.1"], ["224.0.0.1"],
    ["::"], ["::ffff:8.8.8.8"], ["2001:db8::1"],
])
def test_plain_http_to_anything_else_is_always_refused(answer: list[str]) -> None:
    with pytest.raises(ModelServerError, match="Plain HTTP is allowed only"):
        destination("http://box.example/v1", True, names(*answer))


def test_https_keeps_its_name_and_loopback_needs_no_permission() -> None:
    assert destination("https://box.example/v1", False, names("8.8.8.8")).host == "box.example"
    assert destination("http://localhost:8080/v1", False, names("::1", "127.0.0.1")) == ms.Destination(
        "http://127.0.0.1:8080/v1", "127.0.0.1", 8080, True)
    with pytest.raises(ModelServerError, match="was not found"):
        destination("http://gone.local/v1", True, names())


@pytest.mark.parametrize(("context", "expected"), [
    (339_968, (32_768, 40_960, 20_000)), (32_768, (8_192, 12_288, 10_240)), (16_384, (4_096, 6_144, 5_120)),
])
def test_limits_fit_the_context(context: int, expected: tuple[int, int, int]) -> None:
    limits = turn_limits(context)
    assert (limits.output, limits.reserve, limits.keep_recent) == expected
    assert limits.keep_recent < context - limits.reserve  # shortening a chat always makes room


@pytest.mark.parametrize("values", [(8_192,), (32_768, 30_000), (32_768, 4_096, 4_096), (32_768, 4_096, 30_000), (32_768, 100)])
def test_limits_that_cannot_work_are_refused(values: tuple[int, ...]) -> None:
    with pytest.raises(ModelServerError):
        turn_limits(*values)


@pytest.mark.parametrize("change", [
    {"id": "server-1"}, {"name": " "}, {"name": "a\nb"}, {"model": ""}, {"model": "--help"}, {"thinking": "x"}, {"quota": "x"},
    {"on_change": "x"}, {"parallel": 0}, {"parallel": 17}, {"parallel": True}, {"retries": 6}, {"timeout": 14_401},
    {"url": "http://192.0.2.5/v1"}, {"url": "http://8.8.8.8/v1", "enabled": False}, {"private_http": False},
    {"output": -1}, {"context": "32768"}, {"enabled": 1}, {"url": "http://user@box/v1"},
])
def test_a_wrong_field_is_refused(change: dict[str, object]) -> None:
    with pytest.raises(ModelServerError):
        checked(replace(SERVER, **change))


def test_a_damaged_entry_is_shown_and_does_not_hide_the_others(tmp_path: Path) -> None:
    ms.save_server(tmp_path, SERVER)
    data = json.loads((tmp_path / "config.json").read_text())
    data["other"] = 1
    data["model_servers"] |= {"server-" + "b" * 32: {"name": "B"}, "server-" + "c" * 32: 5,
                              "server-" + "e" * 32: {**data["model_servers"][SERVER.id], "url": "http://192.0.2.5/v1"},
                              "server-" + "d" * 32: {**data["model_servers"][SERVER.id], "key": "x"}}
    (tmp_path / "config.json").write_text(json.dumps(data))

    servers, problems = ms.read_servers(tmp_path)

    assert list(servers) == [SERVER.id] and len(problems) == 4
    ms.remove_server(tmp_path, SERVER.id)
    assert ms.read_servers(tmp_path)[0] == {} and json.loads((tmp_path / "config.json").read_text())["other"] == 1


def test_names_are_unique_and_the_lowest_limit_of_an_address_counts(tmp_path: Path) -> None:
    ms.save_server(tmp_path, replace(SERVER, parallel=4))
    with pytest.raises(ModelServerError, match="already has this name"):
        ms.save_server(tmp_path, replace(SERVER, id=ms.new_id(), name="HOME"))
    ms.save_server(tmp_path, replace(SERVER, id=ms.new_id(), name="Second", url="HTTP://192.168.1.10:8080/v1/", parallel=2))
    assert ms.parallel_limit(ms.read_servers(tmp_path)[0], SERVER.url) == 2


class Answers(BaseHTTPRequestHandler):
    status, body, seen, hosts, pause = 200, b"", [], [], 0.0

    def do_GET(self) -> None:
        type(self).seen.append(self.path)
        type(self).hosts.append(self.headers["Host"])
        self.send_response(self.status)
        self.send_header("Location", "/elsewhere")
        self.send_header("Content-Length", str(len(self.body)))
        self.end_headers()
        try:
            if not self.pause:
                self.wfile.write(self.body)
            for byte in self.body if self.pause else b"":
                self.wfile.write(bytes([byte]))
                time.sleep(self.pause)
        except OSError:
            pass  # the client gave up

    def log_message(self, *_args: object) -> None: ...


@pytest.fixture
def server(monkeypatch):
    monkeypatch.setattr(Answers, "seen", [])
    with ThreadingHTTPServer(("127.0.0.1", 0), Answers) as http:
        threading.Thread(target=http.serve_forever, daemon=True).start()
        yield f"http://127.0.0.1:{http.server_port}/v1"
        http.shutdown()


def ask(url: str, seconds: float = 5.0) -> list[tuple[str, int | None]]:
    return [(item.model, item.context) for item in asyncio.run(ms.discover(url, False, seconds))]


def test_each_model_keeps_its_own_context(server, monkeypatch) -> None:
    rows = [{"meta": {"n_ctx": 99_999}}, 5, {"id": " "}, {"id": "--help"}, {"id": " a"}, {"id": "a", "meta": {"n_ctx": 131_072}}, {"id": "b", "max_model_len": 16_384},
            {"id": "c"}, {"id": "d", "meta": {"n_ctx": 4_096}}]
    monkeypatch.setattr(Answers, "body", json.dumps({"data": rows}).encode())
    assert ask(server) == [("a", 131_072), ("b", 16_384), ("c", None), ("d", None)]
    assert Answers.seen == ["/v1/models"]
    assert all(checked(replace(SERVER, model=model)) for model, _context in ask(server))  # what is offered can be saved


@pytest.mark.parametrize(("status", "body"), [
    (302, b"{}"), (500, b""), (200, b"<html>"), (200, b'{"data": []}'), (200, b"[]"), (200, b" " * (ms.DISCOVERY_MAX_BYTES + 1))])
def test_no_redirect_is_followed_and_a_strange_answer_is_explained(server, monkeypatch, status: int, body: bytes) -> None:
    monkeypatch.setattr(Answers, "status", status)
    monkeypatch.setattr(Answers, "body", body)
    with pytest.raises(ModelServerError):
        ask(server)
    assert Answers.seen == ["/v1/models"]


def test_a_server_that_is_off_is_explained() -> None:
    with pytest.raises(ModelServerError, match="can't be reached"):
        ask("http://127.0.0.1:1/v1")


def test_a_slow_answer_and_a_slow_name_share_one_time_limit(server, monkeypatch) -> None:
    monkeypatch.setattr(Answers, "body", b" " * 100)
    monkeypatch.setattr(Answers, "pause", 0.05)  # each byte is quick, the whole answer is not
    started = time.monotonic()
    with pytest.raises(ModelServerError, match="within 0.3 seconds"):
        ask(server, 0.3)
    release = threading.Event()
    monkeypatch.setattr(ms.socket, "getaddrinfo", lambda *_args, **_more: release.wait(10) and [])
    try:
        for _ in range(3):  # more than there are lookup threads
            with pytest.raises(ModelServerError, match="within 0.2 seconds"):
                ask("http://box.local/v1", 0.2)
        assert asyncio.run(ms.locate(SERVER.url, True, 0.2)).host == "192.168.1.10"  # needs no lookup
        assert time.monotonic() - started < 3
    finally:
        release.set()


def test_a_hanging_name_does_not_keep_delibra_from_stopping() -> None:
    code = ("import asyncio, time; from app import model_servers as ms; ms.socket.getaddrinfo = lambda *a, **k: time.sleep(60)\n"
            "try: asyncio.run(ms.locate('http://box.local/v1', True, 0.1))\n"
            "except ms.NameNotFound: print('gave up')")
    ended = subprocess.run([sys.executable, "-c", code], cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=20)
    assert (ended.stdout, ended.stderr) == ("gave up\n", "")


CERTIFICATE = ("/usr/bin/openssl req -x509 -newkey rsa:2048 -nodes -days 2 -subj /CN=box.example "
               "-addext subjectAltName=DNS:box.example -keyout key.pem -out cert.pem")


@pytest.fixture
def https(tmp_path: Path, monkeypatch):
    """A server with a certificate for box.example only. Yields its port and the names clients asked for in TLS."""

    subprocess.run(CERTIFICATE.split(), cwd=tmp_path, check=True, capture_output=True)
    context, asked = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER), []
    context.load_cert_chain(tmp_path / "cert.pem", tmp_path / "key.pem")
    context.sni_callback = lambda _socket, name, _context: asked.append(name)
    monkeypatch.setattr(Answers, "seen", [])
    monkeypatch.setattr(Answers, "hosts", [])
    monkeypatch.setattr(Answers, "body", b'{"data": [{"id": "a"}]}')
    with ThreadingHTTPServer(("127.0.0.1", 0), Answers) as http:
        http.socket = context.wrap_socket(http.socket, server_side=True)
        threading.Thread(target=http.serve_forever, daemon=True).start()
        yield http.server_port, asked
        http.shutdown()


def test_https_goes_to_the_address_found_and_still_proves_its_name(https, tmp_path: Path, monkeypatch) -> None:
    port, asked = https
    lookups = []

    def lookup(host: str, *_args, **_more) -> list:
        lookups.append(host)
        return [(0, 0, 0, "", (address, 0)) for address in ("::1", "127.0.0.1")]

    monkeypatch.setattr(ms.socket, "getaddrinfo", lookup)
    with pytest.raises(ModelServerError, match="can't be reached"):  # nobody vouches for this certificate
        ask(f"https://box.example:{port}/v1")
    trusting = ssl.create_default_context(cafile=str(tmp_path / "cert.pem"))
    monkeypatch.setattr(ms.ssl, "create_default_context", lambda: trusting)
    lookups.clear()
    assert ask(f"https://box.example:{port}/v1") == [("a", None)]
    assert lookups == ["box.example"] and asked[-1] == "box.example" and Answers.hosts == [f"box.example:{port}"]
    with pytest.raises(ModelServerError, match="can't be reached"):
        ask(f"https://other.example:{port}/v1")
    assert asked[-1] == "other.example" and Answers.seen == ["/v1/models"]


@pytest.mark.parametrize("failure", [httpx.ConnectError, httpx.ConnectTimeout])
def test_https_tries_the_next_address_when_one_does_not_answer(https, tmp_path: Path, monkeypatch, failure: type[Exception]) -> None:
    port, asked = https
    tried, send = [], httpx.AsyncClient.send

    async def first_is_away(client, request, **options):
        tried.append(request.url.host)
        if len(tried) == 1:
            raise failure("away", request=request)
        return await send(client, request, **options)

    trusting = ssl.create_default_context(cafile=str(tmp_path / "cert.pem"))
    monkeypatch.setattr(ms.ssl, "create_default_context", lambda: trusting)
    monkeypatch.setattr(ms.socket, "getaddrinfo", lambda *_args, **_more: [(0, 0, 0, "", (item, 0)) for item in ("192.0.2.1", "127.0.0.1")])
    monkeypatch.setattr(httpx.AsyncClient, "send", first_is_away)
    assert ask(f"https://box.example:{port}/v1") == [("a", None)]
    assert tried == ["192.0.2.1", "127.0.0.1"] and asked == ["box.example"] and Answers.hosts == [f"box.example:{port}"]


def test_a_second_lookup_cannot_keep_delibra_from_stopping(https) -> None:
    code = ("import asyncio, time; from app import model_servers as ms; asked = []\n"
            "def lookup(*a, **k):\n"
            "    asked.append(a)\n"
            "    if len(asked) > 1: time.sleep(60)\n"
            "    return [(0, 0, 0, '', ('127.0.0.1', 0))]\n"
            "ms.socket.getaddrinfo = lookup\n"
            f"try: asyncio.run(ms.discover('https://box.example:{https[0]}/v1', True, 3.0))\n"
            "except ms.ModelServerError as exc: print(exc)")
    ended = subprocess.run([sys.executable, "-c", code], cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=20)
    assert (ended.stdout, ended.stderr) == ("The model server can't be reached (ConnectError)\n", "")


def test_a_lookup_gives_its_place_back(monkeypatch) -> None:
    monkeypatch.setattr(ms.socket, "getaddrinfo", lambda *_args, **_more: [(0, 0, 0, "", ("192.168.1.10", 0))])

    async def several() -> set[str]:
        return {(await ms.locate("http://box.local/v1", True)).host for _ in range(5)}

    assert asyncio.run(several()) == {"192.168.1.10"}


def test_a_damaged_list_of_servers_is_never_replaced(tmp_path: Path) -> None:
    ms.write_config_file(tmp_path, {ms.CONFIG_KEY: [{"name": "by hand"}]})
    with pytest.raises(ms.ModelServerError, match="is not an object"):
        ms.save_server(tmp_path, ms.ModelServer(ms.new_id(), "Home", "http://127.0.0.1:8080/v1", "m"))
    assert ms.read_config_file(tmp_path)[ms.CONFIG_KEY] == [{"name": "by hand"}]


def test_an_ipv4_address_is_used_without_waiting_for_ipv6(monkeypatch) -> None:
    # With only an IPv4 line in /etc/hosts, macOS looks 5 seconds for the IPv6 address of a .local name.
    known = {("box.local", socket.AF_INET): ["192.168.1.10"],
             ("six.local", socket.AF_INET6): ["fd00::1"], ("open.example", socket.AF_INET): ["192.168.1.12", "8.8.8.8"]}
    asked = []

    def lookup(host: str, port: int, family: int = 0, type: int = 0) -> list[tuple]:
        asked.append((host, family))
        if (host, family) not in known:
            raise socket.gaierror(socket.EAI_NONAME, "not known")
        return [(family, type, 6, "", (address, port)) for address in known[host, family]]

    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    assert destination("http://box.local:8080/v1", True).url == "http://192.168.1.10:8080/v1"
    assert asked == [("box.local", socket.AF_INET)]
    assert destination("http://six.local:8080/v1", True).url == "http://[fd00::1]:8080/v1"  # none in IPv4
    with pytest.raises(ModelServerError, match="only to this machine or a private network"):
        destination("http://open.example/v1", True)  # every IPv4 address counts
    with pytest.raises(ms.NameNotFound):
        destination("http://gone.local/v1", True)
