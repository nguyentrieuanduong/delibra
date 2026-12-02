from __future__ import annotations

import json
import random
from dataclasses import dataclass
from pathlib import Path

import pytest

from app import access_requests as ar
from app.models import SessionConfig
from app.storage import ProjectStore, RegistryStore


@dataclass(frozen=True)
class CodeStore:
    store: ProjectStore
    agent: SessionConfig


@pytest.fixture
def code_store(tmp_path: Path) -> CodeStore:
    """A project whose code-execution defaults are data and figures; only figures exists."""

    project_dir = tmp_path / "project"
    (project_dir / "figures").mkdir(parents=True)
    store = ProjectStore(RegistryStore(tmp_path / "home").register("Alpha", project_dir))
    agent = SessionConfig(
        id="a" * 32, name="Alpha", agent="claude", model="haiku", effort="low",
        role_instructions="", cli_session_id=None, status="idle",
        created_at="2026-12-02T00:00:00Z", rounds=[], code_execution=True,
    )
    store.create_session(agent)
    return CodeStore(store, agent)


def test_parse_accepts_write_and_host_items() -> None:
    batch = ar.parse_request(
        b'{"access":[{"write":"data/raw","reason":"r"},{"host":"api.example.org","reason":"r"}]}'
    )
    assert [i.kind for i in batch.items] == ["write", "host"] and batch.blocking is True


def test_parse_reads_create_and_blocking() -> None:
    batch = ar.parse_request(
        b'{"access":[{"write":"pyproject.toml","create":"file","reason":" dep "},'
        b'{"write":"data/raw","reason":"r"},{"host":"API.Example.org","reason":"r"}],"blocking":false}'
    )
    assert batch.blocking is False
    assert [(i.target, i.reason, i.create) for i in batch.items] == [
        ("pyproject.toml", "dep", "file"), ("data/raw", "r", "folder"), ("api.example.org", "r", None),
    ]


@pytest.mark.parametrize("raw", [
    b'{"access":[]}', b'{"access":[{"write":"a","host":"b","reason":"r"}]}',
    b'{"access":[{"write":"a"}]}', b'{"access":[{"write":"a","reason":""}]}',
    b'{"access":[{"host":"10.0.0.1","reason":"r"}]}', b'{"other":1}',
    b'{"access":[' + b",".join([b'{"write":"a","reason":"r"}'] * 33) + b"]}",
    b'{"access":[{"host":"api.example.org","create":"file","reason":"r"}]}',
    b'{"access":[{"write":"a","create":"link","reason":"r"}]}',
    b'{"access":[{"write":"a","reason":"' + b"x" * 501 + b'"}]}',
    b'{"access":[{"write":"a","reason":"r"}],"blocking":"yes"}',
    b'{"access":[{"write":7,"reason":"r"}]}', b"not json", b"\xff\xfe", b"[]",
    b"[" * 100_000 + b"]" * 100_000,
])
def test_parse_refuses_bad_files(raw: bytes) -> None:
    with pytest.raises(ar.RequestFileError):
        ar.parse_request(raw)


def test_parse_holds_its_contract_on_generated_input() -> None:
    """Valid shapes parse; everything else raises RequestFileError and nothing else escapes."""

    generator = random.Random(20261202)
    keys = ["write", "host", "reason", "create", "other"]
    values: list[object] = ["a", "data/raw", ".git", "api.example.org", "10.0.0.1", "", " ", "folder", "file",
                            "x" * 600, 3, None, True, [], {}, "localhost", "é/ü"]
    for _ in range(3000):
        entries = [
            {generator.choice(keys): generator.choice(values) for _ in range(generator.randint(0, 4))}
            for _ in range(generator.randint(0, 4))
        ]
        document: object = {"access": entries}
        if generator.random() < 0.3:
            document = {**document, "blocking": generator.choice([True, False, "x", 1])}
        if generator.random() < 0.1:
            document = generator.choice(values)
        raw = json.dumps(document).encode()
        if generator.random() < 0.05:
            raw = raw[: generator.randint(0, len(raw))]
        try:
            batch = ar.parse_request(raw)
        except ar.RequestFileError:
            continue
        assert 1 <= len(batch.items) <= ar.ITEMS_PER_FILE
        for item in batch.items:
            assert item.kind in ("write", "host") and 1 <= len(item.reason) <= ar.REASON_MAX
            assert (item.create in ("folder", "file")) == (item.kind == "write")


def test_classify(code_store: CodeStore, monkeypatch: pytest.MonkeyPatch) -> None:
    config = code_store.agent

    def c(item: ar.Item) -> ar.Classified:
        return ar.classify(code_store.store, config, item, global_roots=["data", "figures"])

    assert c(ar.Item("write", "figures/x", "r")).status == "auto_approved"
    missing_default = c(ar.Item("write", "data", "r"))
    assert missing_default.status == "auto_approved" and missing_default.create
    assert c(ar.Item("write", ".git/hooks", "r")).status == "auto_denied"
    env = c(ar.Item("write", ".env", "r"))
    assert env.status == "pending" and env.sensitive
    assert c(ar.Item("host", "pypi.org", "r")).status == "auto_approved"
    assert c(ar.Item("host", "api.example.org", "r")).status == "pending"
    # Codex review S1: no file grants for a CLI the P1a spike failed
    monkeypatch.setitem(ar.FILE_ROOTS_SUPPORTED, config.agent, False)
    assert c(ar.Item("write", "pyproject.toml", "r", "file")).status == "auto_denied"
    assert c(ar.Item("write", "newdir", "r", "folder")).status == "pending"


@pytest.mark.parametrize("target", ["", ".", "../outside", "/etc", ".delibra/x", ".HG", "figures/sub/.git",
                                    "a/.delibra/b", "bad\nname", "star*"])
def test_classify_never_grants_reserved_or_inexpressible_paths(code_store: CodeStore, target: str) -> None:
    result = ar.classify(code_store.store, code_store.agent, ar.Item("write", target, "r", "folder"),
                         global_roots=["data", "figures"])
    assert result.status == "auto_denied" and result.note


def test_classify_refuses_a_symlink(code_store: CodeStore, tmp_path: Path) -> None:
    (code_store.store.project_path / "link").symlink_to(tmp_path)
    result = ar.classify(code_store.store, code_store.agent, ar.Item("write", "link", "r"),
                         global_roots=["data", "figures"])
    assert result.status == "auto_denied"


def test_classify_canonicalizes_the_write_target(code_store: CodeStore) -> None:
    result = ar.classify(code_store.store, code_store.agent, ar.Item("write", "./newdir//raw/", "r", "folder"),
                         global_roots=["data", "figures"])
    assert result.status == "pending" and result.item.target == "newdir/raw"
