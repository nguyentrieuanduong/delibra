"""Hugging Face side of the converter models: check refs/commits, download revisions.

Run only by app.converter_models, in its own process with HF_HOME and the other
Hugging Face caches pointed inside $DELIBRA_HOME (the server never imports
huggingface_hub). It has network access, like the first models download; the
converter sandbox never runs it. stdout carries one JSON object, the interface.

Usage: hub.py check REPO...
       hub.py download DEST REPO=REVISION... [--file NAME=URL=SHA256]...

A --file is one of RapidOCR's ONNX models from ModelScope (Linux OCR, Ubuntu U3): streamed
into DEST/RapidOcr/ and kept only when its SHA-256 matches the pinned value.
"""

from __future__ import annotations

from hashlib import sha256
import itertools
import json
from pathlib import Path
import sys
from typing import Any, Callable
from urllib.request import HTTPRedirectHandler

COMMITS_SHOWN = 20
FILE_MAX_BYTES = 64 * 1024**2
FILE_PREFIX = "https://www.modelscope.cn/models/RapidAI/RapidOCR/resolve/"
_CHUNK = 1024 * 1024


def check(api: Any, repo_ids: list[str]) -> dict[str, Any]:
    """Each repo's branches and tags (with their commits) and its newest commits."""

    repos: dict[str, Any] = {}
    for repo_id in repo_ids:
        refs = api.list_repo_refs(repo_id)
        commits = list(itertools.islice(api.iter_commits(repo_id), COMMITS_SHOWN))
        repos[repo_id] = {
            "refs": [{"name": ref.name, "kind": kind, "commit": ref.target_commit}
                     for kind, items in (("branch", refs.branches), ("tag", refs.tags)) for ref in items],
            "commits": [{"commit": item.commit_id, "title": (item.title or "")[:120],
                         "date": item.created_at.isoformat() if item.created_at else None} for item in commits],
        }
    return {"repos": repos}


class _Api:
    """HfApi plus a lazy commit listing: only the pages the first 20 commits need
    (list_repo_commits always fetches the whole history)."""

    def __init__(self) -> None:
        from huggingface_hub import HfApi

        self._api = HfApi()

    def list_repo_refs(self, repo_id: str) -> Any:
        return self._api.list_repo_refs(repo_id)

    def iter_commits(self, repo_id: str) -> Any:
        from types import SimpleNamespace

        from huggingface_hub.utils import build_hf_headers, paginate

        for item in paginate(f"{self._api.endpoint}/api/models/{repo_id}/commits/main",
                             headers=build_hf_headers(), params={}):
            yield SimpleNamespace(commit_id=item["id"], title=item.get("title"),
                                  created_at=_parse_date(item.get("date")))


def _parse_date(value: str | None) -> Any:
    from datetime import datetime

    return datetime.fromisoformat(value.replace("Z", "+00:00")) if value else None


def snapshot_commit(local_dir: Path) -> str | None:
    """The commit a snapshot_download into local_dir came from (its download metadata)."""

    for metadata in sorted((local_dir / ".cache" / "huggingface" / "download").glob("*.metadata")):
        first = metadata.read_text(encoding="utf-8").splitlines()[:1]
        if first and len(first[0]) == 40:
            return first[0]
    return None


def download(snapshot: Callable[..., str], dest: Path, pairs: list[tuple[str, str]]) -> dict[str, Any]:
    """Download each repo at its revision into the folder docling-tools uses."""

    models = []
    for repo_id, revision in pairs:
        local_dir = dest / repo_id.replace("/", "--")
        snapshot(repo_id=repo_id, revision=revision, local_dir=local_dir)
        models.append({"repo_id": repo_id, "revision": revision, "commit": snapshot_commit(local_dir)})
    return {"models": models}


def fetch_file(opener: Callable[..., Any], folder: Path, name: str, url: str, digest: str) -> dict[str, Any]:
    """One pinned file: streamed to NAME.part, hashed while written, renamed on a match."""

    if not url.startswith(FILE_PREFIX) or not name or "/" in name or name.startswith("."):
        raise ValueError(f"refused file {name!r} from {url!r}")
    folder.mkdir(parents=True, exist_ok=True)
    part = folder / f"{name}.part"
    hasher, size = sha256(), 0
    try:
        with opener(url, timeout=60) as response, part.open("xb") as out:
            while chunk := response.read(_CHUNK):
                size += len(chunk)
                if size > FILE_MAX_BYTES:
                    raise ValueError(f"{name} is larger than {FILE_MAX_BYTES // 1024**2} MiB")
                hasher.update(chunk)
                out.write(chunk)
        if hasher.hexdigest() != digest:
            raise ValueError(f"{name}: SHA-256 mismatch")
        part.rename(folder / name)
    finally:
        part.unlink(missing_ok=True)
    return {"name": name, "sha256": digest, "size": size}


class HttpsOnlyRedirects(HTTPRedirectHandler):
    """Every hop stays HTTPS (Codex review #7). No host list: the pinned SHA-256 decides what
    is installed, and ModelScope's CDN host may change."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not newurl.startswith("https://"):
            raise ValueError(f"refused redirect to {newurl!r}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def parse_download(items: list[str]) -> tuple[list[tuple[str, str]], list[tuple[str, str, str]]]:
    """`REPO=REVISION` pairs and `--file NAME=URL=SHA256` triples, as the parent passes them."""

    pairs: list[tuple[str, str]] = []
    files: list[tuple[str, str, str]] = []
    rest = list(items)
    while rest:
        item = rest.pop(0)
        if item == "--file":
            name, tail = rest.pop(0).split("=", 1)
            url, digest = tail.rsplit("=", 1)
            files.append((name, url, digest))
        else:
            repo, revision = item.split("=", 1)
            pairs.append((repo, revision))
    return pairs, files


def main(argv: list[str]) -> int:
    from huggingface_hub import snapshot_download
    from huggingface_hub.utils import disable_progress_bars

    disable_progress_bars()
    try:
        if len(argv) >= 3 and argv[1] == "check":
            result = check(_Api(), argv[2:])
        elif len(argv) >= 4 and argv[1] == "download":
            pairs, files = parse_download(argv[3:])
            result = download(snapshot_download, Path(argv[2]), pairs)
            if files:
                from urllib.request import build_opener

                opener = build_opener(HttpsOnlyRedirects()).open
                result["files"] = [fetch_file(opener, Path(argv[2]) / "RapidOcr", *item) for item in files]
        else:
            result = {"error": "bad arguments"}
    except Exception as exc:  # the parent shows one line; no traceback reaches the page
        result = {"error": f"{type(exc).__name__}: {exc}"[:300]}
    sys.stdout.write(json.dumps(result))
    return 0 if "error" not in result else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
