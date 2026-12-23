import re
from pathlib import Path

ORDER = ("pdf", "word", "excel", "pptx")
KINDS = {"pdf": ("pdf",), "word": ("docx",), "excel": ("xls", "xlsx"), "pptx": ("pptx",)}
LABELS = {"pdf": "PDF", "word": "Word (.docx)", "excel": "Excel (.xls, .xlsx)",
          "pptx": "PowerPoint (.pptx)"}
IMPORTS = {"pdf": "pypdf,Crypto.Cipher.AES", "word": "docx", "excel": "defusedxml,openpyxl,xlrd", "pptx": "pptx"}
OLE_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"  # old binary Office files and password-protected new ones
GROUPS = ((("pdf",), 3342779), (("word",), 252987), (("excel",), 391128),
          (("pptx",), 7172680), (("word", "pptx"), 4985267))

def parse(raw: str) -> tuple[str, ...]:
    items = raw.split(",")
    ordered = tuple(key for key in ORDER if key in items)
    if not ordered or len(items) != len(ordered):
        raise ValueError("Choose each format once from pdf,word,excel,pptx")
    return ordered

def estimate(formats: tuple[str, ...]) -> int:
    return sum(size for group, size in GROUPS if set(formats).intersection(group))

def label(formats: tuple[str, ...] | None) -> str:
    if formats is None:
        return "Full"
    names = [LABELS[k] for k in formats]
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " or " + names[-1]


def snapshot(repo: Path, formats: tuple[str, ...]) -> bytes:
    if parse(",".join(formats)) != formats:
        raise ValueError("Invalid format order")
    pins = {}
    for key in formats:
        lines = (repo / f"requirements-converter-{key}.lock").read_text(encoding="utf-8").splitlines()
        found = False
        for line in lines:
            if not line or line.startswith("#"):
                continue
            match = re.fullmatch(r"([A-Za-z0-9_.-]+)==([A-Za-z0-9.+!-]+)", line)
            if not match:
                raise ValueError(f"Invalid {key} lock")
            name = re.sub(r"[-_.]+", "-", match[1]).lower()
            if pins.setdefault(name, match[2]) != match[2]:
                raise ValueError(f"Conflicting pin for {name}")
            found = True
        if not found:
            raise ValueError(f"Empty {key} lock")
    header = "# lightweight " + ",".join(formats) + "\n"
    return (header + "".join(f"{n}=={v}\n" for n, v in sorted(pins.items()))).encode()
