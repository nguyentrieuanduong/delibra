ORDER = ("pdf", "word", "excel", "pptx")
KINDS = {"pdf": ("pdf",), "word": ("docx",), "excel": ("xls", "xlsx"), "pptx": ("pptx",)}
LABELS = {"pdf": "PDF", "word": "Word (.docx)", "excel": "Excel (.xls, .xlsx)",
          "pptx": "PowerPoint (.pptx)"}
IMPORTS = {"pdf": "pypdf,Crypto.Cipher.AES", "word": "docx", "excel": "defusedxml,openpyxl,xlrd", "pptx": "pptx"}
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
