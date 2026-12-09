"""Content-Disposition for downloads: no name can break out of the header (RFC 6266)."""

from __future__ import annotations

import re
import unicodedata
from urllib.parse import quote


def ascii_name(text: str, fallback: str) -> str:
    """`text` folded to ASCII, with only [A-Za-z0-9._-] left; `fallback` if nothing is."""

    folded = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return re.sub(r"[^A-Za-z0-9._-]+", "_", folded).strip("._-") or fallback


def attachment_disposition(safe_filename: str, filename: str) -> str:
    """`safe_filename` (an ASCII-safe name, e.g. from `ascii_name` or
    `download_rules.safe_name`) for every browser, and the exact name as
    `filename*` wherever it differs."""

    disposition = f'attachment; filename="{safe_filename}"'
    if safe_filename == filename:
        return disposition
    return f"{disposition}; filename*=UTF-8''{quote(filename, safe='')}"
