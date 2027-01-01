"""A model server on this machine with the OpenAI-compatible API. Its "model" follows a small script: it does what the
server test asks with its tools, and otherwise says how many messages of the user it was given."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import re
import threading


def text(message: dict) -> str:
    content = message.get("content")
    return content if isinstance(content, str) else "".join(part.get("text", "") for part in content or [])


def call(number: int, name: str, arguments: dict) -> dict:
    return {"tool_calls": [{"index": 0, "id": f"call-{number}", "type": "function",
                            "function": {"name": name, "arguments": json.dumps(arguments)}}]}


def answer(messages: list[dict]) -> dict:
    """The next message: one tool call, or text."""

    users = [text(item) for item in messages if item["role"] == "user"]
    results = [text(item) for item in messages if item["role"] == "tool"]
    if "which number" in users[-1].casefold():
        return {"content": re.search(r"Remember the number (\d+)", users[0])[1]}
    if "Use the grep tool" in users[-1] and len(results) < 3:
        word = re.search(r"code word: (\w+)", "\n".join(results))
        name, arguments = (("grep", {"pattern": "code word", "path": "."}), ("read", {"path": "notes.txt"}),
                           ("write", {"path": "answer.txt", "content": word[1] if word else ""}))[len(results)]
        return call(len(results), name, arguments)
    if results:
        return {"content": re.search(r"code word: (\w+)", "\n".join(results))[1]}
    return {"content": f"Messages from you: {len(users)}.\n\nConverged"}


@contextmanager
def model_server(script: Callable[[list[dict]], dict] = answer) -> Iterator[tuple[str, list[dict]]]:
    """Its address, and every request it got. `script` gives the next message for a conversation."""

    requests: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args: object) -> None:
            pass

        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append(body)
            delta = script(body["messages"])
            shared = {"id": "x", "object": "chat.completion.chunk", "created": 1, "model": body["model"]}
            chunks = ({"choices": [{"index": 0, "delta": delta, "finish_reason": None}]},
                      {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls" if "tool_calls" in delta else "stop"}]},
                      {"choices": [], "usage": {"prompt_tokens": 100, "completion_tokens": 5, "total_tokens": 105}})
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()  # HTTP/1.0: the end of the connection ends the answer
            for chunk in chunks:
                self.wfile.write(f"data: {json.dumps(shared | chunk)}\n\n".encode())
            self.wfile.write(b"data: [DONE]\n\n")

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}/v1", requests
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
