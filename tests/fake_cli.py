"""Deterministic subprocess fixture used by runner integration tests."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import time


CODEX_REVOKED = (
    "Your access token could not be refreshed because your refresh token was revoked."
)
TRANSIENT_FAILURE = (
    "API Error: Connection closed mid-response. "
    "The response above may be incomplete."
)


def emit(payload: dict) -> None:
    sys.stdout.write(json.dumps(payload) + "\n")
    sys.stdout.flush()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", default="success")
    parser.add_argument("--delay", type=float, default=0.01)
    parser.add_argument("--bytes", type=int, default=2_000)
    parser.add_argument("--source")
    parser.add_argument("--mcp-url")
    parser.add_argument("--mcp-calls")
    args = parser.parse_args()
    sys.stdin.read()

    if args.source:
        Path(args.source).write_text("mutated by target\n", encoding="utf-8")

    mode = args.mode
    if mode == "mark-notes":
        # A chat turn that reads its notes view and marks every note read.
        view = json.loads(Path("delibra-notes.json").read_text(encoding="utf-8"))
        Path("delibra-notes-read.json").write_text(
            json.dumps({"read": [note["id"] for note in view["notes"]]}), encoding="utf-8"
        )
        mode = "success"
    if mode == "echo-notes":
        # A chat turn whose answer is the notes view it started with.
        emit({"kind": "init", "session_id": "fake-native-session"})
        emit({"kind": "result", "text": Path("delibra-notes.json").read_text(encoding="utf-8")})
        return 0
    if mode == "mermaid":
        # A reply holding a diagram, for the Mermaid browser tests.
        emit({"kind": "init", "session_id": "fake-native-session"})
        emit({"kind": "result", "text": "```mermaid\nflowchart LR\n  Start --> Finish\n```\n"})
        return 0
    if mode == "access-before-verified":
        # A Claude MCP code turn whose access request lands before its start-up check passes
        # (review round 2): it must be taken when the check passes, not at turn end.
        spool = Path("requests") / "outbox"
        (spool / "r1.json").write_text(json.dumps({"access": [{"host": "api.example.org", "reason": "api"}]}),
                                       encoding="utf-8")
        emit({"kind": "init", "session_id": "fake-native-session"})
        time.sleep(1.5)  # past the watcher's registration rescan, which still sees the gate shut
        emit({"kind": "verified", "ok": True})
        deadline = time.monotonic() + 3
        while (spool / "r1.json").exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        emit({"kind": "result", "text": "taken live" if not (spool / "r1.json").exists() else "never taken"})
        return 0
    if mode == "access-request-hold":
        # A chat reply that files a blocking request, then keeps replying until the
        # test writes `release` in the workspace (at most 60 s).
        (Path("requests") / "outbox" / "r1.json").write_text(json.dumps({"access": [
            {"write": "corpus", "reason": "store pages"}, {"host": "api.example.org", "reason": "api"}]}),
            encoding="utf-8")
        deadline = time.monotonic() + 60
        while not Path("release").exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        emit({"kind": "init", "session_id": "fake-native-session"})
        emit({"kind": "result", "text": "released"})
        return 0
    if mode in ("access-request", "access-request-bad", "access-request-sensitive"):
        # A code-execution turn that files an access request, then waits (up to
        # 5 s) for Delibra to take it while the turn still runs.
        spool = Path("requests") / "outbox"
        name = "bad.json" if mode == "access-request-bad" else "r1.json"
        items = [{"write": "corpus", "reason": "store pages"}, {"host": "api.example.org", "reason": "api"}]
        if mode == "access-request-sensitive":
            items.insert(1, {"write": ".env", "create": "file", "reason": "the API key"})
        body = {"access": [] if mode == "access-request-bad" else items}
        (spool / name).write_text(json.dumps(body), encoding="utf-8")
        deadline = time.monotonic() + 5
        while (spool / name).exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        emit({"kind": "init", "session_id": "fake-native-session"})
        emit({"kind": "result", "text": "taken live" if not (spool / name).exists() else "never taken"})
        return 0
    if mode == "write-files":
        # A code-execution turn that creates, modifies and deletes files in figures/,
        # and installs into the environment (which the change report leaves out).
        project = Path.cwd().parents[3]
        (project / "figures" / "new").mkdir()
        (project / "figures" / "new" / "chart.png").write_bytes(b"png")
        (project / "figures" / "old.txt").write_text("changed, longer\n", encoding="utf-8")
        (project / "figures" / "gone.txt").unlink()
        (project / ".venv" / "lib.py").write_text("installed\n", encoding="utf-8")
        mode = "success"
    if mode.startswith("workflow-"):
        # A workflow turn that submits what the mode names, as files: record, list, question, change, return.
        folder = Path("questions")
        forms = {
            "record": ("decision-record.json", {
                "question": "Which tool fits?", "constraints": "Offline use", "recommendation": "Use the small tool",
                "objection": "It has no import", "uncertainty": "Its price next year", "would_change": "A larger team",
                "options": [{"name": "Small tool", "solves": "Daily notes", "costs": "Free",
                             "sources": ["https://example.org/small"]},
                            {"name": "Large tool", "shortfalls": "Needs a server", "costs": "90 USD a year"}]}),
            "list": ("item-list.json", {"items": [
                {"title": "Cost", "aspects": ["licence", "training"]}, {"title": "Safety", "aspects": ["backups"]}]}),
            "question": ("outbox/q1.json", {"questions": [
                {"question": "Which year matters?", "assumption": "This year", "blocking": True}]}),
            "change": ("plan-change.json", {"revision": 1, "reason": "Nobody checks the licence.", "changes": [
                {"action": "add", "after": "a", "name": "Check the licence", "mode": "single",
                 "instructions": "Read the licence text."}]}),
            "return": ("path-review.json", {
                "outcome": "return", "summary": "The price comes from one old page.", "tasks": ["a"],
                "question": "Is the 2024 price still valid?", "paths": [
                    {"path": 1, "assessment": "Sound, except for the price."}]}),
        }
        for part in mode.split("-")[1:]:
            name, content = forms[part]
            (folder / name).write_text(json.dumps(content), encoding="utf-8")
        mode = "success"
    if mode == "commit-request":
        # A code-execution turn that writes a file into figures/, asks Delibra to
        # commit it and to commit README.md (outside its scope), then reads both results.
        project = Path.cwd().parents[3]
        (project / "figures" / "out.txt").write_text("chart\n", encoding="utf-8")
        requests = {"c1.json": ["figures/out.txt"], "c2.json": ["README.md"]}
        for name, paths in requests.items():
            body = {"message": f"Add {name}\n\nWritten by the fake.", "paths": paths}
            (Path("commits") / "outbox" / name).write_text(json.dumps(body), encoding="utf-8")
        results = Path("commits") / "results"
        deadline = time.monotonic() + 10
        while len(list(results.glob("*.json"))) < 2 and time.monotonic() < deadline:
            time.sleep(0.05)
        text = json.dumps({path.name: json.loads(path.read_text()) for path in sorted(results.glob("*.json"))})
        emit({"kind": "init", "session_id": "fake-native-session"})
        emit({"kind": "result", "text": text})
        return 0
    if mode == "codex-auth-event":
        emit({"kind": "error", "text": CODEX_REVOKED})
        return 1
    if mode == "codex-auth-stderr":
        sys.stderr.write(CODEX_REVOKED + "\n")
        sys.stderr.flush()
        return 1
    if mode in {"refuse-with-files", "noinit-with-files", "unconnected-with-files", "refuse-marks-dir"}:
        # MCP step 2 (R11): a Claude MCP turn that leaves access, commit and note-mark files.
        project = Path.cwd().parents[3]  # as "commit-request": cwd is the agent workspace
        (project / "figures").mkdir(exist_ok=True)
        (project / "figures" / "out.txt").write_text("chart\n", encoding="utf-8")
        for folder, name, body in (
                ("requests/outbox", "r1.json", {"access": [{"host": "api.example.org", "reason": "x"}]}),
                ("commits/outbox", "c1.json", {"message": "Add", "paths": ["figures/out.txt"]})):
            Path(folder).mkdir(parents=True, exist_ok=True)
            Path(folder, name).write_text(json.dumps(body), encoding="utf-8")
        if mode == "refuse-marks-dir":
            Path("delibra-notes-read.json").mkdir()  # a cleanup that cannot remove a file (round 2, F2)
        else:
            Path("delibra-notes-read.json").write_text(json.dumps({"read": ["N1"]}), encoding="utf-8")
        Path("questions").mkdir(exist_ok=True)  # an Auto turn's marks file, beside its questions spool
        Path("questions", "notes-read.json").write_text(json.dumps({"read": ["N1"]}), encoding="utf-8")
        if mode == "noinit-with-files":
            sys.stderr.write("Error: 429 Too Many Requests\n")  # quota text must not make it a pause
            sys.stderr.flush()
        else:
            emit({"kind": "init", "session_id": "refused-native-session"})
        if mode in {"refuse-with-files", "refuse-marks-dir"}:
            time.sleep(0.3)  # the live watchers would have run by now
            emit({"kind": "refuse"})
            time.sleep(5)
            return 0
        if mode == "unconnected-with-files":
            emit({"kind": "verified", "ok": False})
            time.sleep(0.3)
        emit({"kind": "result", "text": "done"})
        return 0
    if mode in {"mcp-ask", "refuse-then-ask", "mcp-ask-claude", "mcp-ask-fail", "mcp-ask-silent"}:
        # A real MCP client over HTTP (stdlib only): discovery, then one tools/call per item.
        import urllib.error
        import urllib.request

        def post(message: dict) -> dict:
            request = urllib.request.Request(args.mcp_url, data=json.dumps(message).encode(), method="POST",
                                             headers={"content-type": "application/json",
                                                      "accept": "application/json, text/event-stream"})
            try:
                with urllib.request.urlopen(request, timeout=10) as reply:
                    body = reply.read()
            except urllib.error.HTTPError as refused:
                body = refused.read() if "json" in refused.headers.get("content-type", "") else b""
            return json.loads(body) if body else {}

        if mode == "refuse-then-ask":
            emit({"kind": "refuse"})
        emit({"kind": "init", "session_id": "fake-native-session"})  # real CLIs report init first
        if mode == "mcp-ask-claude":
            emit({"kind": "verified", "ok": True})  # Claude's init passed the isolation check
        post({"jsonrpc": "2.0", "id": 1, "method": "initialize",
              "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                         "clientInfo": {"name": "fake", "version": "1"}}})
        post({"jsonrpc": "2.0", "method": "notifications/initialized"})
        post({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        calls = json.loads(args.mcp_calls or "[]")
        names = [arguments.get("__tool", "ask_user") for arguments in calls]
        # MCP step 2: an item may name its tool ("__tool"); the default is ask_user.
        answers = [post({"jsonrpc": "2.0", "id": 3 + index, "method": "tools/call",
                         "params": {"name": arguments.pop("__tool", "ask_user"), "arguments": arguments}})
                   for index, arguments in enumerate(calls)]
        if mode != "mcp-ask-silent":  # as the real CLIs do, report each call in the output
            for name, answer in zip(names, answers):
                emit({"kind": "mcp_call", "tool": name, "ok": not answer.get("result", {"isError": True}).get("isError")})
        if mode == "mcp-ask-fail":  # the calls were made, then the provider failed
            emit({"kind": "error", "text": "provider failed"})
            return 1
        emit({"kind": "result", "text": json.dumps([a.get("result", {}).get("structuredContent") for a in answers])})
        return 0
    if mode == "exit-leaving-child":
        # The CLI exits while a child it started keeps stdout open (R2 B3).
        subprocess.Popen([sys.executable, "-c", "import time; time.sleep(1.5)"], stdout=sys.stdout)
        emit({"kind": "init", "session_id": "fake-native-session"})
        emit({"kind": "result", "text": "done"})
        return 0
    if mode in {"verified-false", "verified-true"}:
        # A Claude MCP turn's init check outcome (MCP step 1), after a call has started waiting.
        emit({"kind": "init", "session_id": "fake-native-session"})
        time.sleep(0.15)
        emit({"kind": "verified", "ok": mode == "verified-true"})
        time.sleep(0.6)
        emit({"kind": "result", "text": "done"})
        return 0
    if mode == "refuse-ignore-term":
        # A refused MCP turn whose CLI ignores SIGTERM and wrote a quota marker: the refusal
        # must stay final (permanent) and the stop bounded (TERM, then KILL).
        import signal

        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        sys.stderr.write("Error: 429 rate limit exceeded for this account\n")
        sys.stderr.flush()
        emit({"kind": "init", "session_id": "fake-native-session"})
        time.sleep(0.15)
        emit({"kind": "refuse"})
        time.sleep(60)
        return 0
    if mode == "mcp-call-failed":
        emit({"kind": "init", "session_id": "fake-native-session"})
        emit({"kind": "mcp_call", "tool": "ask_user", "ok": False})
        emit({"kind": "result", "text": "done"})
        return 0
    if mode == "print-env":
        emit({"kind": "init", "session_id": "fake-native-session"})
        emit({"kind": "verified", "ok": True})  # a Claude MCP turn's clean init (R11 round 2)
        emit({"kind": "result", "text": os.environ.get("CLAUDE_CODE_DISABLE_AUTO_MEMORY", "<unset>")})
        return 0
    if mode == "transient":
        # The exact failure reported in modifications.md:6.
        emit({"kind": "error", "text": TRANSIENT_FAILURE})
        return 1
    if mode == "transient-noisy-stderr":
        # A proven retryable event beside text no classifier recognizes: the
        # noise must not outrank the structured verdict.
        emit({"kind": "error", "text": TRANSIENT_FAILURE})
        sys.stderr.write("note: workspace cache warmed in 12ms\n")
        sys.stderr.flush()
        return 1
    if mode == "quota-stderr":
        # Quota evidence that never reaches the adapter, which sees stdout only.
        sys.stderr.write("Error: 429 rate limit exceeded for this account\n")
        sys.stderr.flush()
        return 1
    if mode == "transient-then-quota":
        emit({"kind": "error", "text": TRANSIENT_FAILURE})
        emit({"kind": "error", "text": "429 rate limit exceeded"})
        return 1
    if mode == "spawn-child":
        subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(300)"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        time.sleep(300)
        return 0
    if mode == "sleep":
        time.sleep(300)
        return 0
    if mode != "no-session":
        emit({"kind": "init", "session_id": "fake-native-session"})
    if mode == "spaced":
        # Chunks that start with a space or are only a line break, as real
        # providers stream them; then hold the round open so the live view
        # can be read.
        for text in ("Hello", " world", "\n", "Next ", " line", "\n\n", "End"):
            emit({"kind": "delta", "text": text})
            time.sleep(args.delay)
        time.sleep(300)
        return 0
    if mode == "huge-line":
        emit({"kind": "delta", "text": "x" * args.bytes})
        time.sleep(0.2)
        return 0

    emit({"kind": "delta", "text": "Hel"})
    time.sleep(args.delay)
    emit({"kind": "progress"})
    if mode == "malformed":
        sys.stdout.write("not-json\n")
        sys.stdout.flush()
    if mode == "provider-error":
        emit({"kind": "error", "text": "provider rejected request"})
    if mode == "flood":
        for _ in range(max(1, args.bytes // 10)):
            emit({"kind": "delta", "text": "0123456789"})
    time.sleep(args.delay)
    emit({"kind": "delta", "text": "lo"})
    if mode == "rate-limit":
        emit(
            {
                "kind": "rate_limit",
                "window": "five_hour",
                "status": "rejected",
                # Relative, so the observation is live whenever the suite runs.
                "resets_at": time.time() + 3600,
            }
        )
    if mode in {"usage", "usage-error", "usage-no-window"}:
        # A provider that reports occupancy but no window: Codex reports its
        # window only in the rollout, never on stdout.
        emit(
            {
                "kind": "usage",
                "input": 11,
                "output": 3,
                "used": 14,
                "window": None if mode == "usage-no-window" else 100,
            }
        )
    if mode == "usage-error":
        emit({"kind": "error", "text": "provider rejected request"})
    if mode != "empty-result":
        emit({"kind": "result", "text": "Hello"})
    if mode in {"nonzero", "stderr"}:
        sys.stderr.write("deliberate stderr tail\n")
        sys.stderr.flush()
    return 7 if mode == "nonzero" else 0


if __name__ == "__main__":
    raise SystemExit(main())
