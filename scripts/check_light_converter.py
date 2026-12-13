"""Exercise fresh isolated converter packs on a qualified host."""

import asyncio, itertools, os, re, shutil, subprocess, tempfile
from pathlib import Path
from app import converter_env as ce, converter_formats as cf, platform_support as ps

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


def exact(expected, actual):
    return expected == actual

def counters(root, previous, peaks):
    import psutil
    total = [0] * 6
    sockets = 0
    for proc in [root, *root.children(recursive=True)]:
        try:
            with proc.oneshot():
                cpu = proc.cpu_times()
                last = previous.get(proc.pid, 0 if proc != root else cpu.user + cpu.system)
                previous[proc.pid] = cpu.user + cpu.system
                rss = proc.memory_info().rss
                values = [rss, proc.num_threads(), proc.num_fds(), 1, rss if proc == root else 0,
                          0 if proc == root else rss]
                total = [a+b for a, b in zip(total, values)]
                peaks["cpu"] += max(0, previous[proc.pid] - last)
            sockets += len(proc.net_connections())
        except (psutil.AccessDenied, NotImplementedError):
            peaks["sockets"] = -1
        except psutil.NoSuchProcess:
            continue
    for key, value in zip(("rss", "threads", "fds", "processes", "parent", "children"), total):
        peaks[key] = max(value, peaks.get(key, 0))
    if peaks.get("sockets", 0) >= 0:
        peaks["sockets"] = max(sockets, peaks.get("sockets", 0))


async def observe(root, task, label):
    import time
    start = time.monotonic()
    peaks, previous = {"cpu": 0.0}, {}
    while not task.done():
        before = time.monotonic()
        counters(root, previous, peaks)
        await asyncio.wait({task}, timeout=max(0, .05 - (time.monotonic() - before)))
    counters(root, previous, peaks)
    print(label, round(time.monotonic() - start, 3), peaks, flush=True)
    return task.result()


async def measure(selected, source, work):
    from scripts.converter_measure import sample_while
    import psutil
    task = asyncio.create_task(dc.convert_file(source, display_path=source.name,
        source_sha256="0"*64, scratch_root=work / "scratch", python=selected.python,
        formats=selected.formats))
    tree, result = await asyncio.gather(sample_while(task, interval=.05),
                                       observe(psutil.Process(), task, "harness " + source.name))
    assert result.state == "converted" and result.markdown, result.reason
    print("tree, output", tree.tree_bytes, len(result.markdown))
    assert not list((work / "scratch").iterdir())


async def live(selected, sources, base):
    import socket
    import httpx
    import psutil
    from app.storage import RegistryStore, ProjectStore
    from app.convert_store import ConversionStore
    home, project = base / "home", base / "project"
    project.mkdir()
    store = ProjectStore(RegistryStore(home).register("Samples", project))
    records = ConversionStore(store.root)
    for source in sources:
        shutil.copyfile(source, project / source.name)
    env = dict(os.environ, DELIBRA_HOME=str(home), DELIBRA_CONVERTER_ENV=str(selected.generation.parent))
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        url = f"http://127.0.0.1:{sock.getsockname()[1]}"
        code = ("import uvicorn; from app.main import create_app; "
                "app=create_app(provider_commands={'claude':'/missing/claude','codex':'/missing/codex'}); "
                f"uvicorn.run(app, fd={sock.fileno()}, access_log=False, proxy_headers=False)")
        process = await asyncio.create_subprocess_exec(
            os.sys.executable, "-c", code, cwd=ce.REPO, env=env, pass_fds=(sock.fileno(),))
        try:
            root = psutil.Process(process.pid)
            async with httpx.AsyncClient(base_url=url, trust_env=False, timeout=30) as client:
                prefix = "/projects/Samples/conversions/"
                response = await client.get(prefix + "list")
                response.raise_for_status()
                await observe(root, asyncio.create_task(asyncio.sleep(.5)), "server idle")

                async def convert(name):
                    response = await client.post(prefix + "manual", data={"path": name})
                    response.raise_for_status()
                    async with asyncio.timeout(370):
                        while True:
                            row = records.load()[-1]
                            if row.state not in ("queued", "converting"):
                                assert row.state == "converted", row.reason
                                return
                            await asyncio.sleep(.05)

                for source in sources:
                    await observe(root, asyncio.create_task(convert(source.name)), "server " + source.name)
            files = [p for p in base.rglob("*") if p.is_file()]
            print("server files, bytes", len(files), sum(p.stat().st_size for p in files))
            assert not list((store.root / "downloads/.converting").glob("*"))
        finally:
            if process.returncode is None:
                process.terminate()
            try:
                await asyncio.wait_for(process.wait(), timeout=15)
            except TimeoutError:
                process.kill()
                await process.wait()


def worker_cost(python, source, output, kind):
    args = [python, "-I", "-B", str(WORKER), str(source), str(output), kind]
    if os.uname().sysname == "Darwin":
        command = ["/usr/bin/time", "-l", *args]
    else:
        code = ("import resource, subprocess, sys; subprocess.run(sys.argv[1:],check=True); "
                "print(resource.getrusage(resource.RUSAGE_CHILDREN))")
        command = [os.sys.executable, "-I", "-c", code, *args]
    subprocess.run(command, check=True, stdin=subprocess.DEVNULL, timeout=300)


def check(repo, home, formats, tool):
    gen = ce.install(home, repo=repo, formats=formats, tool=tool)
    selected = ce.refresh(home, repo=repo, main_env_ok=False).selected
    assert selected and selected.generation == gen and selected.formats == formats
    code = ("import importlib.metadata as m; "
            "print(*[d.metadata['Name']+'=='+d.version for d in m.distributions()],sep='\\n')")
    result = subprocess.check_output([selected.python, "-I", "-c", code], text=True)
    def norm(pin):
        name, version = pin.split("==")
        return re.sub(r"[-_.]+", "-", name).lower() + "==" + version
    actual = {norm(line) for line in result.splitlines()
              if line.lower().split("==")[0] not in {"pip", "wheel", "setuptools"}}
    expected = {line for line in cf.snapshot(repo, formats).decode().splitlines()
                if line and not line.startswith("#")}
    assert exact(expected, actual), (expected, actual)
    samples = ce.REPO / "tmp" / "selectable-converter"
    samples.mkdir(parents=True, exist_ok=True)
    if formats in (("pdf",), ("pdf", "word", "excel"), cf.ORDER):
        if "excel" in formats:
            subprocess.run([selected.python, "-I", "-c", """
from openpyxl import Workbook
for n in (10, 1000):
    wb = Workbook(write_only=True)
    ws = wb.create_sheet()
    for i in range(n):
        ws.append([i, "Nghiên cứu", i * 10])
    wb.save(f"sample-{n}.xlsx")
"""], cwd=samples, check=True)
        sources = [samples / f"sample-{n}.pdf" for n in (1, 20, 132)]
        if "excel" in formats:
            sources.extend(samples / f"sample-{n}.xlsx" for n in (10, 1000))
        for source in sources:
            assert source.is_file() and source.stat().st_size > 0, source
            if source.suffix == ".pdf":
                kind = "pdf-text"
            elif source.suffix == ".xlsx" and "excel" in formats:
                kind = "lite-xlsx"
            else:
                continue
            asyncio.run(measure(selected, source, repo))
            worker_cost(selected.python, source, repo / "out.md", kind)
        with tempfile.TemporaryDirectory(dir=repo) as test:
            asyncio.run(live(selected, sources, Path(test)))
    if "pdf" in formats:
        with tempfile.TemporaryDirectory(dir=repo) as target:
            check_encrypted(selected.python, Path(target))
            asyncio.run(check_entry(Path(target) / "entry", selected.python, formats))
    if formats == ("pdf",) and tool == "uv":
        test = [os.sys.executable, "-m", "pytest", "-q", "-n", "0",
                "tests/test_routes_downloads.py", "tests/browser/test_conversions_panel.py",
                "-k", "unlock"]
        env = os.environ.copy()
        env.pop("DELIBRA_TEST_PDF_GENERATION", None)
        subprocess.run(test, cwd=ce.REPO, env=env, check=True)
        env["DELIBRA_TEST_PDF_GENERATION"] = str(gen.resolve())
        subprocess.run(test, cwd=ce.REPO, env=env, check=True)
    print(tool, formats, subprocess.check_output(["du", "-sk", gen], text=True).strip())

def main():
    assert not os.environ.get(ce.OVERRIDE_ENV)
    if ps.current_system().startswith("linux"):
        asyncio.run(ps.sandbox_problem())
    assert ps.converter_host_ready(), "Host cannot run real conversion checks"
    with tempfile.TemporaryDirectory(dir=ce.REPO / "tmp") as work:
        repo, home = Path(work), Path(work) / "home"
        for lock in ce.REPO.glob("requirements-converter*.lock"):
            shutil.copyfile(lock, repo / lock.name)
        cases = [s for n in range(1, 5) for s in itertools.combinations(cf.ORDER, n)]
        for index, formats in enumerate(cases):
            check(repo, home, formats, ("pip", "uv")[index % 2])
        check(repo, home, ("pdf",), "uv")
        check(repo, home, cf.ORDER, "pip")

if __name__ == "__main__":
    main()
