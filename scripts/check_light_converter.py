import subprocess
from app.doc_convert import WORKER
from app import doc_convert as dc

def pdf_fixture(bits, fixture):
    if bits == 128 and fixture == "open":
        return WORKER.with_name("selftest-aes.pdf")
    return WORKER.parents[2] / "tests/fixtures/convert" / f"encrypted-{bits}-{fixture}.pdf"

def check_encrypted(python, work):
    for bits in (128, 256):
        check_cipher(python, work, bits)

def check_cipher(python, work, bits):
    for fixture, secret, expected in (
        ("open", b"", "ok"), ("locked", b"", "PasswordRequired"),
        ("locked", b"incorrect", "PasswordIncorrect"), ("locked", b"fixture only", "ok")):
        target = work / f"{bits}-{fixture}-{expected}"
        target.mkdir()
        source = pdf_fixture(bits, fixture)
        result = subprocess.run([python, "-I", "-B", str(WORKER), str(source),
                                 str(target / "out.md"), "pdf-text"],
                                input=secret, capture_output=True, timeout=30)
        if expected == "ok":
            assert result.returncode == 0
            assert b"checks that the PDF models load" in (target / "out.md").read_bytes()
        else:
            assert result.returncode == 3 and not (target / "out.md").exists()
            assert (target / "error.txt").read_text() == expected
        if secret:
            assert secret not in result.stdout + result.stderr

async def check_entry(root, python, formats):
    for bits in (128, 256):
        for name, password, expected in (
            ("open", None, "converted"),
            ("locked", None, "Password required"),
            ("locked", b"wrong", "Incorrect password"),
            ("locked", b"fixture only", "converted"),
        ):
            work = root / f"{bits}-{name}-{expected}"
            work.mkdir(parents=True)
            await check_attempt(work, python, formats, pdf_fixture(bits, name), password, expected)

async def check_attempt(tmp_path, python, formats, source, password, expected):
    import hashlib
    staged = tmp_path / "source"
    staged.write_bytes(source.read_bytes())
    secret = bytearray(password) if password else None
    digest = hashlib.sha256(staged.read_bytes()).hexdigest()
    result = await dc.convert_file(staged, display_path="report.pdf", source_sha256=digest,
        scratch_root=tmp_path / "scratch", python=python,
        formats=formats, pdf_secret=secret)
    assert staged.read_bytes() == source.read_bytes()
    if expected == "converted":
        assert result.state == expected and b"checks that the PDF models load" in result.markdown
    else:
        assert result.state == "failed" and result.reason == expected and result.markdown is None
    assert secret is None or not any(secret)
