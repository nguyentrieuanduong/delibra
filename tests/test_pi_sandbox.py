from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
import stat
import sys

import pytest

from app import pi_sandbox
from app.model_servers import Destination, ModelServer, limits_of
from app.pi_sandbox import (
    PI_PACKAGE, SRT_PACKAGE, PiTools, PiUnavailable, Reach, check_programs, find_tools, policy, prepare,
)

SERVER = ModelServer("server-" + "a" * 32, "Home", "http://192.168.1.10:8080/v1", "qwen", context=32_768)
LAN = Destination("http://192.168.1.10:8080/v1", "192.168.1.10", 8080, False)


def script(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def fake_tools(tmp_path: Path, srt: str = 'import os,sys; a=sys.argv; os.execv(a[a.index("--")+1], a[a.index("--")+1:])',
               pi: str = "") -> PiTools:
    """Python stands in for Node; this "srt" runs the command with no sandbox at all."""

    return PiTools(Path(sys.executable), script(tmp_path / "tools/srt.py", srt), "0", script(tmp_path / "tools/pi", pi), "0",
                   "/usr/bin:/bin", (), (), (tmp_path / "tools",))


def installed(tmp_path: Path, package: str = SRT_PACKAGE) -> Path:
    home = tmp_path / "home"
    node = home / "node/v24"
    script(node / "bin/node", "#!/bin/sh\n")
    module = node / "lib/node_modules/srt-package"
    script(module / "dist/cli.js", "")
    (module / "package.json").write_text(json.dumps({"name": package, "version": "0.0.84"}))
    (node / "bin/srt").symlink_to(module / "dist/cli.js")
    # As Homebrew installs it: a script, with the package under libexec. Running it would leave a trace.
    script(tmp_path / "opt/bin/pi", f"#!/bin/sh\ntouch {tmp_path}/pi-ran\n")
    pi = tmp_path / "opt/libexec/lib/node_modules" / PI_PACKAGE
    pi.mkdir(parents=True)
    (pi / "package.json").write_text(json.dumps({"name": PI_PACKAGE, "version": "1.12.0"}))
    script(tmp_path / "opt/bin/rg", "#!/bin/sh\n")
    return home


def test_programs_are_found_and_the_sandbox_path_has_no_denied_folder(tmp_path: Path) -> None:
    home = installed(tmp_path)
    (home / "tools").mkdir()
    tools = find_tools(f"{home}/tools:{home}/node/v24/bin:{tmp_path}/opt/bin:relative:/usr/bin:/bin", home)
    assert (tools.srt_version, tools.pi_version, tools.missing) == ("0.0.84", "1.12.0", ("fd",))
    # srt starts `which` by name before there is a sandbox: the system's own comes before other folders.
    assert tools.path.split(":") == [f"{home}/node/v24/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin", f"{tmp_path}/opt/bin"]
    assert f"{home}/tools" not in tools.path and "relative" not in tools.path
    assert tools.read_roots == (home / "node/v24/bin",)  # not all of ~ for ~/bin/node
    assert not (tmp_path / "pi-ran").exists()  # Pi never starts outside the sandbox
    assert tools.packages == (home / "node/v24/lib/node_modules", home / "node/v24/lib/node_modules/srt-package",
                              tmp_path / "opt/libexec/lib/node_modules", tmp_path / "opt/libexec/lib/node_modules" / PI_PACKAGE)


def test_a_long_version_is_kept_whole(tmp_path: Path) -> None:
    home, found = installed(tmp_path), []
    for end in "ab":
        version = f"1.12.0-{'x' * 60}{end}"
        (tmp_path / "opt/libexec/lib/node_modules" / PI_PACKAGE / "package.json").write_text(json.dumps({"name": PI_PACKAGE, "version": version}))
        found.append(find_tools(f"{home}/node/v24/bin:{tmp_path}/opt/bin", home).versions)
        assert version in found[-1]
    assert found[0] != found[1]


@pytest.mark.parametrize("project", ["home/node", "home/node/v24/bin", "home/node/v24/lib/node_modules/srt-package", "OPT", "opt/libexec"])
def test_no_program_may_lie_in_a_project(tmp_path: Path, project: str) -> None:
    home = installed(tmp_path)
    tools = find_tools(f"{home}/node/v24/bin:{tmp_path}/opt/bin", home)
    check_programs(tools, [tmp_path / "elsewhere"])
    with pytest.raises(PiUnavailable, match="outside your projects"):
        check_programs(tools, [tmp_path / "elsewhere", tmp_path / project])
    with pytest.raises(PiUnavailable, match="outside your projects"):
        rules(tmp_path, tools=tools, other_projects=(tmp_path / project,))


PARTS = {"pi": f"opt/libexec/lib/node_modules/{PI_PACKAGE}", "its scope": "opt/libexec/lib/node_modules/@earendil-works", "libexec": "opt/libexec",
         "srt": "home/node/v24/lib/node_modules/srt-package", "a package srt uses": "home/node/v24/lib/node_modules/srt-package/node_modules/zod",
         "one that uses": "home/node/v24/lib/node_modules/deep"}


def linked(tmp_path: Path, part: str) -> PiTools:
    """An installation of which one part is a link into tmp_path/project."""

    home, modules = installed(tmp_path), tmp_path / "home/node/v24/lib/node_modules"
    for folder, uses in ((modules / "srt-package", "zod"), (modules / "srt-package/node_modules/zod", "deep"), (modules / "deep", "zod")):
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "package.json").write_text(json.dumps({"name": SRT_PACKAGE, "version": "0.0.84", "dependencies": {uses: "1", "absent": "1"}}))
    real, moved = tmp_path / PARTS[part], tmp_path / "project/moved"
    moved.parent.mkdir()
    real.rename(moved)
    real.symlink_to(moved)
    return find_tools(f"{home}/node/v24/bin:{tmp_path}/opt/bin", home)


@pytest.mark.parametrize("part", PARTS)
def test_no_part_of_a_program_may_be_a_link_into_a_project(tmp_path: Path, part: str) -> None:
    tools = linked(tmp_path, part)
    check_programs(tools, [tmp_path / "elsewhere"])
    with pytest.raises(PiUnavailable, match="outside your projects"):
        check_programs(tools, [tmp_path / "project"])


def test_a_linked_package_that_srt_and_pi_do_not_use_is_no_obstacle(tmp_path: Path) -> None:
    home = installed(tmp_path)
    (tmp_path / "project").mkdir()
    (home / "node/v24/lib/node_modules/my-own").symlink_to(tmp_path / "project")  # as `npm link` makes it
    check_programs(find_tools(f"{home}/node/v24/bin:{tmp_path}/opt/bin", home), [tmp_path / "project"])


def test_private_names_are_hidden_beside_programs_outside_the_home_folder_too(tmp_path: Path) -> None:
    home = installed(tmp_path)
    files = rules(tmp_path, tools=find_tools(f"{home}/node/v24/bin:{tmp_path}/opt/bin", home))["filesystem"]
    for folder in ("home/node/v24/bin", "opt/bin", "opt/libexec/lib/node_modules"):
        assert {f"{tmp_path}/{folder}/**/.env", f"{tmp_path}/{folder}/**/.git/**"} <= set(files["denyRead"])
    assert not [path for path in files["allowRead"] if path.startswith(f"{tmp_path}/opt")]  # they need no exception


def test_pi_from_npm_is_known_by_its_package(tmp_path: Path) -> None:
    home = installed(tmp_path)
    module = home / "node/v24/lib/node_modules" / PI_PACKAGE
    script(module / "dist/cli.js", "")
    (module / "package.json").write_text(json.dumps({"name": PI_PACKAGE, "version": "1.13.0"}))
    (home / "node/v24/bin/pi").symlink_to(module / "dist/cli.js")
    tools = find_tools(f"{home}/node/v24/bin:/usr/bin", home)
    assert tools.pi_version == "1.13.0"
    assert tools.read_roots == (home / "node/v24/bin", module / "dist/cli.js", home / "node/v24/lib/node_modules", module)
    for package in ("{}", json.dumps({"name": PI_PACKAGE, "version": " "})):
        (module / "package.json").write_text(package)
        with pytest.raises(PiUnavailable, match="version of pi"):
            find_tools(f"{home}/node/v24/bin:/usr/bin", home)


def test_another_program_called_srt_is_refused(tmp_path: Path) -> None:
    home = installed(tmp_path, "secure-reliable-transport")
    with pytest.raises(PiUnavailable, match="not Anthropic's sandbox runtime"):
        find_tools(f"{home}/node/v24/bin:{tmp_path}/opt/bin", home)
    with pytest.raises(PiUnavailable, match="brew install pi-coding-agent"):
        find_tools(f"{installed(tmp_path / 'b')}/node/v24/bin", home)


def rules(tmp_path: Path, target: Destination = LAN, tools: PiTools | None = None, **reach: object) -> dict:
    return policy(Reach(**{"workspace": tmp_path / "p/.delibra/w", "project": tmp_path / "p", **reach}), delibra_home=tmp_path / "d",
                  agent_dir=tmp_path / "d/l/agent", session_dir=tmp_path / "d/s", temp=tmp_path / "d/l/tmp",
                  tools=tools or fake_tools(tmp_path), target=target, home=tmp_path / "home")


def test_a_launch_reaches_its_server_and_nothing_else(tmp_path: Path) -> None:
    assert rules(tmp_path)["network"] == {"allowedDomains": ["192.168.1.10:8080"], "deniedDomains": []}
    # No port of this machine is opened: srt would open it on 127.0.0.1 and ::1, whichever was chosen.
    assert rules(tmp_path, Destination("http://[::1]:80", "::1", 80, True))["network"] == {
        "allowedDomains": ["[::1]:80"], "deniedDomains": []}


def test_the_file_rules(tmp_path: Path) -> None:
    other, out, inputs = tmp_path / "other", tmp_path / "p/out", tmp_path / "p/.delibra/w/inputs"
    files = rules(tmp_path, other_projects=(other,), write=(out,), read_only=(inputs,))["filesystem"]
    assert {str(tmp_path / "home"), "/Volumes", str(tmp_path / "d"), str(other), "/tmp/claude"} <= set(files["denyRead"])
    # A plain rule for the project's .delibra would hide the workspace inside it (srt 0.0.84).
    assert f"{tmp_path}/p/.delibra" not in files["denyRead"] and f"{tmp_path}/p/**/.delibra/**" in files["denyRead"]
    assert set(files["allowWrite"]) == {str(tmp_path / part) for part in ("p/.delibra/w", "d/l/tmp", "d/l/agent", "d/s", "p/out")}
    assert {str(inputs), str(tmp_path / "d/l/agent/models.json"), f"{out}/**/.git", f"{tmp_path}/p/.delibra/w/**/.env", "/tmp/claude"} <= set(files["denyWrite"])


def test_private_names_are_hidden_in_every_place_a_launch_may_see(tmp_path: Path) -> None:
    program, guide = tmp_path / "home/node/bin", tmp_path / "guide"
    files = rules(tmp_path, tools=replace(fake_tools(tmp_path), read_roots=(program,)), read=(guide,), write=(tmp_path / "out",))["filesystem"]
    assert {str(program), str(guide), str(tmp_path / "d/s"), str(tmp_path / "d/l/tmp")} <= set(files["allowRead"])
    for allowed, denied in (("allowRead", "denyRead"), ("allowWrite", "denyWrite")):
        for root in files[allowed]:
            assert {f"{root}/**/{name}{end}" for name in pi_sandbox.PRIVATE_NAMES for end in ("", "/**")} <= set(files[denied])


@pytest.mark.parametrize("name", ["a*b", "a[b]", "a?b", "a{b}", "a\nb"])
def test_a_path_srt_would_read_as_a_pattern_is_refused(tmp_path: Path, name: str) -> None:
    with pytest.raises(PiUnavailable, match="rename"):
        rules(tmp_path, other_projects=(tmp_path / name,))


@pytest.mark.parametrize(("program", "folder"), [
    ("p/node/bin", "p"), ("Other/node_modules/.bin", "other"), ("other", "other/inside"), ("d/node", "d"), ("home", "elsewhere"), (".", "x")])
def test_programs_inside_a_project_do_not_open_it(tmp_path: Path, program: str, folder: str) -> None:
    tools = replace(fake_tools(tmp_path), read_roots=(tmp_path / program,))
    with pytest.raises(PiUnavailable, match="outside your projects"):
        rules(tmp_path, tools=tools, other_projects=(tmp_path / folder,))
    assert rules(tmp_path, tools=replace(tools, read_roots=(tmp_path / "home/node/bin",)))


@pytest.mark.parametrize(("folder", "other"), [("p/out", "p/out/Other"), ("p/out", "P/OUT/Other"), ("p/out/Other/sub", "p/out/Other"),
                                               ("p/other", "p/.delibra/w/made")])
def test_no_writable_folder_overlaps_another_project(tmp_path: Path, folder: str, other: str) -> None:
    # srt 0.0.84 lets a launch write in a place it may not read.
    with pytest.raises(PiUnavailable, match="another project"):
        rules(tmp_path, write=(tmp_path / folder,), other_projects=(tmp_path / other,))
    assert rules(tmp_path, write=(tmp_path / folder,), other_projects=(tmp_path / "p/beside",))


def test_a_project_inside_another_one_writes_only_its_own_files(tmp_path: Path) -> None:
    inner = tmp_path / "outer/p"

    def write(place: Path) -> dict:
        return rules(tmp_path, workspace=inner / ".delibra/w", project=inner, write=(place,), other_projects=(tmp_path / "outer",))

    files = write(inner / "out")["filesystem"]
    assert str(inner / "out") in files["allowWrite"] and str(tmp_path / "outer") in files["denyRead"]
    with pytest.raises(PiUnavailable, match="another project"):
        write(tmp_path / "outer/beside")


def test_a_writable_folder_cannot_hold_the_workspace(tmp_path: Path) -> None:
    with pytest.raises(PiUnavailable, match="own workspace"):
        rules(tmp_path, write=(tmp_path / "p",))


def test_each_launch_has_its_own_files_and_a_clean_environment(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("SECRET_TOKEN", "x")
    tools, home = fake_tools(tmp_path), tmp_path / "d"
    home.mkdir()
    one, two = (prepare(home, tools, SERVER, model, limits_of(SERVER), LAN, Reach(tmp_path / "w"), ["--mode", "json"])
                for model in ("a", "b"))
    models = [json.loads((launch.root / "agent/models.json").read_text())["providers"]["server"] for launch in (one, two)]
    assert [item["models"][0]["id"] for item in models] == ["a", "b"] and models[0]["baseUrl"] == LAN.url
    saved = json.loads((one.root / "agent/settings.json").read_text())
    assert saved["compaction"] == {"enabled": True, "reserveTokens": 12_288, "keepRecentTokens": 10_240}
    assert saved["retry"]["maxRetries"] == 1 and "SECRET_TOKEN" not in one.env and "--no-session" in one.argv
    assert stat.S_IMODE(one.root.stat().st_mode) == 0o700
    one.remove()
    assert not one.root.exists() and two.root.exists()
    launches = home / "providers/pi/launches"
    (launches / "mine").mkdir()
    (launches / f"test-{'0' * 32}").mkdir()
    pi_sandbox.sweep(home)
    assert [left.name for left in launches.iterdir()] == ["mine"]  # only what Delibra made


@pytest.mark.parametrize("linked", ["providers", "providers/pi", "providers/pi/launches"])
def test_the_cleanup_at_start_follows_no_link(tmp_path: Path, linked: str) -> None:
    home, outside = tmp_path / "d", tmp_path / "outside"
    home.mkdir()
    pi_sandbox.sweep(home)
    assert list(home.iterdir()) == []
    kept = outside / "providers/pi/launches" / ("a" * 32) / "file"
    kept.parent.mkdir(parents=True)
    kept.write_text("x")
    (home / linked).parent.mkdir(parents=True, exist_ok=True)
    (home / linked).symlink_to(outside / linked)
    pi_sandbox.sweep(home)
    assert kept.exists()


def test_nothing_is_left_when_a_launch_cannot_be_prepared(tmp_path: Path) -> None:
    home = tmp_path / "d"
    home.mkdir()
    with pytest.raises(PiUnavailable):
        prepare(home, fake_tools(tmp_path), SERVER, "a", limits_of(SERVER), LAN, Reach(tmp_path / "a*"), [])
    assert list((home / "providers/pi/launches").iterdir()) == []


def test_a_launch_folder_is_made_whole_or_not_at_all(tmp_path: Path, monkeypatch) -> None:
    launches = tmp_path / "providers/pi/launches"
    with pytest.raises(OSError):
        pi_sandbox.new_root(tmp_path, folders=("a", "a"))  # the second one fails
    assert list(launches.iterdir()) == []
    fixed = pi_sandbox.uuid4()
    monkeypatch.setattr(pi_sandbox, "uuid4", lambda: fixed)
    (launches / f"test-{fixed.hex}").mkdir()
    (launches / f"test-{fixed.hex}/kept").write_text("x")
    with pytest.raises(FileExistsError):
        pi_sandbox.new_root(tmp_path, "test-")
    assert (launches / f"test-{fixed.hex}/kept").exists()  # another launch's
