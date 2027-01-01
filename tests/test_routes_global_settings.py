from __future__ import annotations

import json
import os
import re
from pathlib import Path

from fastapi.testclient import TestClient
from markupsafe import escape
import pytest

from app.config import GuidancePreset, Settings
from app.main import create_app
from tests.platform_marks import converter_not_qualified, qualified_linux

LOCAL = ("127.0.0.1", 5000)
LAN = ("192.168.1.20", 5000)


@pytest.fixture(autouse=True)
def no_access_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DELIBRA_ALLOWED_CLIENTS", raising=False)
    monkeypatch.delenv("DELIBRA_ALLOWED_HOSTS", raising=False)


def make_app(tmp_path: Path, **overrides):
    settings = Settings(home=tmp_path / "home", run_timeout=2, **overrides)
    return create_app(
        settings_override=settings,
        provider_commands={"claude": "/missing/claude", "codex": "/missing/codex"},
    )


def config(tmp_path: Path) -> dict:
    return json.loads((tmp_path / "home" / "config.json").read_text(encoding="utf-8"))


def form(**fields: str) -> dict[str, str]:
    data = {"allowed_clients": "", "allowed_hosts": "", "preset_count": "1"}
    data.update(fields)
    return data


def test_only_this_machine_may_open_or_save_global_settings(tmp_path) -> None:
    app = make_app(tmp_path)
    with TestClient(app, base_url="http://localhost", client=LAN) as client:
        page = client.get("/settings")
        saved_access = client.post("/settings/access", data=form())
        saved_presets = client.post("/settings/presets", data=form())
        index = client.get("/").text

    assert page.status_code == 403
    assert saved_access.status_code == 403
    assert saved_presets.status_code == 403
    assert page.json()["detail"] == "Only this machine may view or change global settings"
    assert 'href="/settings"' not in index
    assert not (tmp_path / "home" / "config.json").exists()


def test_the_page_shows_current_values_and_one_empty_preset(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "skills").mkdir()
    (tmp_path / "skills" / "a.md").write_text("x" * 2000)
    app = make_app(
        tmp_path,
        allowed_clients=("192.168.1.0/24",),
        guidance_presets=(GuidancePreset("code-craft", ("~/skills/a.md", "/opt/delibra-gone.md")),),
    )
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        access = client.get("/settings").text
        page = client.get("/settings/presets").text
        index = client.get("/").text

    assert 'href="/settings"' in index
    assert ">192.168.1.0/24</textarea>" in access
    assert 'name="preset_name_0" value="code-craft"' in page
    assert (
        'id="preset-files-0" name="preset_files_0" value="~/skills/a.md\n/opt/delibra-gone.md"'
    ) in page
    assert "<code>~/skills/a.md</code> 2 KB" in page
    assert '<code>/opt/delibra-gone.md</code> <span class="warning">missing</span>' in page
    assert "2 files, " in page
    assert "preset_paths_" not in page
    assert "preset_subdirs_" not in page
    assert (
        'data-picker-target="preset-files-0" data-picker-files-list="preset-files-list-0" '
        'data-picker-list="files" aria-controls="path-picker">Choose pasted files…</button>'
    ) in page
    assert (
        'data-picker-target="preset-skills-0" data-picker-files-list="preset-skills-list-0" '
        'data-picker-list="skills" aria-controls="path-picker">Choose skills…</button>'
    ) in page
    assert '<div id="preset-skills-list-0" class="preset-files" aria-live="polite">' in page
    assert page.count('<p class="preset-list-heading">Pasted every turn</p>') == 2
    assert page.count('<p class="preset-list-heading">Agents can read</p>') == 2
    assert 'name="preset_name_1" value=""' in page
    assert "No files yet." in page
    assert 'name="preset_count" value="2"' in page
    assert 'id="path-picker"' in page
    assert "the other agents review approval steps in guidance" in page
    assert "They ask you if they cannot agree within 3 cycles." in page
    assert "merging, pushing or working outside the project" in page


def test_saving_writes_config_keeps_other_keys_and_applies_presets(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "skills").mkdir()
    (tmp_path / "skills" / "a.md").write_text("# A\n")
    (tmp_path / "b.md").write_text("# B\n")
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.json").write_text(json.dumps({"extra": 1}), encoding="utf-8")
    app = make_app(tmp_path)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        saved_access = client.post(
            "/settings/access",
            data={"allowed_clients": "", "allowed_hosts": "my-mac.local\n\n192.168.1.0/24"},
            follow_redirects=False,
        )
        saved = client.post(
            "/settings/presets",
            data={
                "preset_count": "2",
                "preset_name_0": " zeta ",
                "preset_files_0": f"~/skills/a.md\n{tmp_path / 'b.md'}\n",
                "preset_name_1": "",
                "preset_files_1": "",
            },
            follow_redirects=False,
        )

    assert (saved_access.status_code, saved_access.headers["location"]) == (303, "/settings")
    assert (saved.status_code, saved.headers["location"]) == (303, "/settings/instruction")
    assert config(tmp_path) == {
        "extra": 1,
        "allowed_clients": [],
        "allowed_hosts": ["my-mac.local", "192.168.1.0/24"],
        "guidance_presets": {"zeta": {"files": ["~/skills/a.md", str(tmp_path / "b.md")]}},
    }
    assert os.stat(home / "config.json").st_mode & 0o777 == 0o600
    assert app.state.settings.guidance_presets == (
        GuidancePreset("zeta", ("~/skills/a.md", str(tmp_path / "b.md"))),
    )
    assert app.state.settings.allowed_hosts == ("my-mac.local", "192.168.1.0/24")


def test_saved_client_list_applies_without_restart(tmp_path) -> None:
    app = make_app(tmp_path, allowed_clients=("192.168.1.0/24",))
    with TestClient(app, base_url="http://localhost", client=LOCAL) as local:
        # Shares the running app's state; only the peer address differs.
        peer = TestClient(app, base_url="http://localhost", client=("10.0.0.5", 5000))
        before = peer.get("/")
        local.post("/settings/access", data=form(allowed_clients="10.0.0.0/8"))
        after = peer.get("/")

    assert before.status_code == 403
    assert after.status_code == 200


def test_an_environment_variable_keeps_its_list_read_only(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("DELIBRA_ALLOWED_HOSTS", "10.0.0.9")
    app = make_app(tmp_path, allowed_hosts=("10.0.0.9",))
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        page = client.get("/settings").text
        client.post("/settings/access", data=form(allowed_hosts="evil.example"))

    assert 'name="allowed_hosts" rows="4" maxlength="65536" disabled' in page
    assert "DELIBRA_ALLOWED_HOSTS is set and overrides this list" in page
    assert "allowed_hosts" not in config(tmp_path)
    assert app.state.settings.allowed_hosts == ("10.0.0.9",)


@pytest.mark.parametrize(
    ("fields", "detail"),
    [
        ({"allowed_clients": "not-an-ip"}, "allowed client 'not-an-ip' must be an IP address or CIDR range"),
        ({"preset_name_0": "x", "preset_files_0": "relative.md"}, "guidance preset 'x': 'relative.md' must be an absolute or ~/ path to a .md file"),
        ({"preset_name_0": "x", "preset_files_0": "/opt/skills"}, "guidance preset 'x': '/opt/skills' must be an absolute or ~/ path to a .md file"),
        ({"preset_name_0": "", "preset_files_0": "/opt/a.md"}, "guidance preset name '' must be 1-40 printable characters without surrounding spaces"),
        ({"preset_name_0": "x"}, "guidance preset 'x' must list at least one file"),
        (
            {"preset_name_0": "x", "preset_files_0": "/opt/delibra-gone.md"},
            "Guidance preset 'x': '/opt/delibra-gone.md' must be an existing regular file reached without symlinks",
        ),
        (
            {"preset_count": "2", "preset_name_0": "x", "preset_files_0": "/a.md", "preset_name_1": "x", "preset_files_1": "/b.md"},
            "Guidance preset 'x' is listed twice",
        ),
    ],
)
def test_invalid_input_changes_nothing(tmp_path, fields, detail) -> None:
    home = tmp_path / "home"
    home.mkdir()
    original = json.dumps({"allowed_clients": ["192.168.1.0/24"]})
    (home / "config.json").write_text(original, encoding="utf-8")
    app = make_app(tmp_path, allowed_clients=("192.168.1.0/24",))
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        target = "/settings/access" if "allowed_clients" in fields else "/settings/presets"
        response = client.post(target, data=form(**fields))

    assert response.status_code == 422
    sentence = detail[:1].upper() + detail[1:]
    assert "Global settings" in response.text
    assert f"<div hidden data-page-alert>Nothing was saved: {escape(sentence)}</div>" in response.text
    assert (home / "config.json").read_text(encoding="utf-8") == original
    assert app.state.settings.allowed_clients == ("192.168.1.0/24",)


def test_a_preset_count_the_page_never_sends_is_refused(tmp_path) -> None:
    app = make_app(tmp_path)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        response = client.post("/settings/presets", data=form(preset_count="34"))

    assert response.status_code == 422
    assert response.json()["detail"] == "preset_count must be between 0 and 33"
    assert not (tmp_path / "home" / "config.json").exists()


def test_a_refused_save_shows_the_page_with_what_was_typed_and_chosen(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "skills").mkdir()
    (tmp_path / "skills" / "a.md").write_text("x" * 2000)
    (tmp_path / "skills" / "b.md").write_text("# B\n")
    app = make_app(tmp_path, guidance_presets=(GuidancePreset("old", ("~/skills/b.md",)),))
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        response = client.post(
            "/settings/presets",
            data=form(
                preset_count="2",
                preset_name_0="old",
                preset_files_0="~/skills/b.md",
                preset_remove_0="true",
                preset_name_1="",
                preset_files_1="~/skills/a.md",
            ),
        )

    page = response.text
    assert response.status_code == 422
    assert not (tmp_path / "home" / "config.json").exists()
    assert app.state.settings.guidance_presets == (GuidancePreset("old", ("~/skills/b.md",)),)
    assert 'name="preset_remove_0" value="true" checked' in page
    assert 'id="preset-files-1" name="preset_files_1" value="~/skills/a.md"' in page
    assert "<code>~/skills/a.md</code> 2 KB" in page
    message = (
        "Guidance preset name &#39;&#39; must be 1-40 printable characters without "
        "surrounding spaces"
    )
    # A browser alert says it, as Start new phase's confirm asks; no banner.
    assert f"<div hidden data-page-alert>Nothing was saved: {message}</div>" in page
    assert '<p class="warning" role="alert">Nothing was saved' not in page
    # The message also marks the second preset's box, after its legend.
    second = page[page.index('id="preset-files-1"') - 600 : page.index('id="preset-files-1"')]
    assert message in second
    # Both rows were filled, so a fresh empty row is offered again.
    assert 'name="preset_count" value="3"' in page
    assert 'name="preset_name_2" value=""' in page


def test_a_ticked_remove_drops_the_preset(tmp_path) -> None:
    app = make_app(tmp_path, guidance_presets=(GuidancePreset("old", ("/opt/a.md",)),))
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        client.post(
            "/settings/presets",
            data=form(preset_name_0="old", preset_files_0="/opt/a.md", preset_remove_0="true"),
        )

    assert config(tmp_path)["guidance_presets"] == {}
    assert app.state.settings.guidance_presets == ()


def test_a_preset_keeps_its_skills_list(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "skills" / "tdd").mkdir(parents=True)
    (tmp_path / "skills" / "tdd" / "SKILL.md").write_text("# TDD\n")
    (tmp_path / "router.md").write_text("# Router\n")
    app = make_app(tmp_path)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        saved = client.post(
            "/settings/presets",
            data=form(
                preset_name_0="suite",
                preset_files_0="~/router.md",
                preset_skills_0="~/skills/tdd/SKILL.md",
            ),
            follow_redirects=False,
        )
        page = client.get("/settings/presets").text
        refused = client.post(
            "/settings/presets",
            data=form(
                preset_name_0="suite",
                preset_files_0="~/router.md",
                preset_skills_0="~/skills/tdd/SKILL.md\n~/skills/gone.md",
            ),
        )

    assert saved.status_code == 303
    assert config(tmp_path)["guidance_presets"] == {
        "suite": {"files": ["~/router.md"], "skills": ["~/skills/tdd/SKILL.md"]}
    }
    assert 'name="preset_skills_0" value="~/skills/tdd/SKILL.md"' in page
    assert refused.status_code == 422
    assert "Guidance preset &#39;suite&#39;: &#39;" in refused.text
    assert 'name="preset_skills_0" value="~/skills/tdd/SKILL.md\n~/skills/gone.md"' in refused.text


def test_an_unchanged_preset_with_a_missing_file_does_not_block_saving(tmp_path) -> None:
    app = make_app(
        tmp_path, guidance_presets=(GuidancePreset("old", ("/opt/delibra-gone.md",)),)
    )
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        saved = client.post(
            "/settings/presets",
            data=form(preset_name_0="old", preset_files_0="/opt/delibra-gone.md"),
            follow_redirects=False,
        )
        # Saving the other tab is not blocked by the preset's missing file either.
        access = client.post(
            "/settings/access", data=form(allowed_hosts="my-mac.local"), follow_redirects=False
        )

    assert saved.status_code == 303 and access.status_code == 303
    assert config(tmp_path)["guidance_presets"] == {"old": {"files": ["/opt/delibra-gone.md"]}}
    assert app.state.settings.allowed_hosts == ("my-mac.local",)


def preset_files(client: TestClient, **fields: str):
    data = {"view": "dialog"}
    data.update(fields)
    return client.post("/settings/preset-files", data=data)


def _skills(tmp_path: Path) -> Path:
    skills = tmp_path / "skills"
    (skills / "sub").mkdir(parents=True)
    (skills / "a.md").write_text("x" * 2000)
    (skills / "sub" / "b.md").write_text("# B\n")
    (skills / "notes.txt").write_text("n")
    return skills


def test_adding_a_folder_lists_its_files_at_that_moment(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    _skills(tmp_path)
    (tmp_path / "c.md").write_text("# C\n")
    app = make_app(tmp_path)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        flat = preset_files(client, files="~/c.md", add="~/skills").text
        deep = preset_files(client, files="~/c.md", add="~/skills\n~/c.md", subdirs="true").text

    assert 'id="picker-files-value" name="files" value="~/c.md\n~/skills/a.md"' in flat
    assert "<code>~/skills/a.md</code> 2 KB" in flat
    assert "sub/b.md" not in flat
    assert "2 files, " in flat
    assert 'value="~/c.md\n~/skills/a.md\n~/skills/sub/b.md"' in deep
    assert "data-path-picker-use" in deep
    assert not (tmp_path / "home" / "config.json").exists()


def test_remove_drops_one_file_and_the_row_view_is_read_only(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    _skills(tmp_path)
    app = make_app(tmp_path)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        removed = preset_files(
            client, files="~/skills/a.md\n~/skills/sub/b.md", remove="~/skills/a.md"
        ).text
        row = preset_files(client, view="row", files="~/skills/a.md").text
        empty = preset_files(client, files="").text

    assert 'name="files" value="~/skills/sub/b.md"' in removed
    assert "<code>~/skills/a.md</code>" not in removed
    assert """hx-vals='{"list": "files", "remove": "~/skills/sub/b.md", "view": "dialog"}'""" in removed
    assert "1 file, " in removed
    assert "<code>~/skills/a.md</code> 2 KB" in row
    assert "picker-files-value" not in row
    assert "Remove" not in row
    assert "data-path-picker-use" not in row
    assert "No files yet." in empty
    remove_all = """hx-vals='{"files": "", "list": "files", "view": "dialog"}'"""
    assert remove_all in removed
    assert ">Remove all</button>" in removed
    assert remove_all not in empty
    assert remove_all not in row


def test_an_add_over_the_limits_or_without_markdown_adds_nothing(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    many = tmp_path / "many"
    many.mkdir()
    for index in range(33):
        (many / f"{index:02}.md").write_text("x")
    (tmp_path / "empty").mkdir()
    (tmp_path / "wide").mkdir()
    for index in range(5):
        (tmp_path / "wide" / f"{index}.txt").write_text("x")
    app = make_app(tmp_path)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        over = preset_files(client, files="", add="~/many").text
        nothing = preset_files(client, files="", add="~/empty").text
        monkeypatch.setattr("app.coding.GUIDANCE_SCAN_MAX_ENTRIES", 3)
        wide = preset_files(client, files="", add="~/wide").text

    assert re.search(
        r"Adding these makes 33 files and \d+ KB with file headers; the limit is 32 files "
        r"and 256 KB; nothing was added",
        over,
    )
    assert 'id="picker-files-value" name="files" value=""' in over
    assert "No .md files in the ticked paths; nothing was added" in nothing
    assert (
        "The ticked folders have more than 3 directory entries; tick a smaller folder; "
        "nothing was added"
    ) in wide


@pytest.mark.parametrize(
    "fields",
    [
        {"files": "relative.md"},
        {"files": "~/skills"},
        {"files": "\n".join(f"/{index}.md" for index in range(33))},
        {"view": "other"},
        {"list": "other"},
        {"list": "skills", "files": "\n".join(f"/{index}.md" for index in range(513))},
        {"add": "relative"},
    ],
)
def test_malformed_preset_file_requests_are_refused(tmp_path, fields) -> None:
    app = make_app(tmp_path)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        response = preset_files(client, **fields)

    assert response.status_code == 422


def test_preset_files_are_for_this_machine_only(tmp_path) -> None:
    app = make_app(tmp_path)
    with TestClient(app, base_url="http://localhost", client=LAN) as client:
        response = preset_files(client, files="/opt/a.md")

    assert response.status_code == 403


def test_the_skills_list_has_its_own_heading_limits_and_layout_check(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    for suite in ("a", "b"):
        (tmp_path / suite / "tdd").mkdir(parents=True)
        (tmp_path / suite / "tdd" / "SKILL.md").write_text("x" * 3000)
    app = make_app(tmp_path)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        listed = preset_files(client, list="skills", files="~/a/tdd/SKILL.md").text
        pasted = preset_files(client, files="~/a/tdd/SKILL.md").text
        clash = preset_files(
            client, list="skills", files="~/a/tdd/SKILL.md", add="~/b/tdd", subdirs="true"
        ).text
        monkeypatch.setattr("app.routes.settings.SKILLS_MAX_FILES", 1)
        over = preset_files(client, list="skills", files="~/a/tdd/SKILL.md", add="~/b/tdd").text
        row = preset_files(client, view="row", list="skills", files="~/a/tdd/SKILL.md").text

    assert '<h3 class="picker-files-heading">Will include: agents can read</h3>' in listed
    assert "1 file, 3 KB (limit 512 files, 4096 KB)." in listed
    assert """hx-vals='{"list": "skills", "remove": "~/a/tdd/SKILL.md", "view": "dialog"}'""" in listed
    assert """hx-vals='{"files": "", "list": "skills", "view": "dialog"}'""" in listed
    assert '<h3 class="picker-files-heading">Will include: pasted every turn</h3>' in pasted
    assert "with file headers (limit 32 files, 256 KB)." in pasted
    assert (
        f"Skill files {str(tmp_path / 'a' / 'tdd' / 'SKILL.md')!r} and "
        f"{str(tmp_path / 'b' / 'tdd' / 'SKILL.md')!r} would both be copied as "
        "'tdd/SKILL.md'; nothing was added"
    ).replace("'", "&#39;") in clash
    assert 'name="files" value="~/a/tdd/SKILL.md"' in clash
    assert (
        "Adding these makes 2 files and 6 KB; the limit is 1 files and 4096 KB; nothing was added"
    ) in over
    assert "(limit 512 files, 4096 KB)" in row and "Remove" not in row


def test_a_failed_config_write_shows_the_page_and_changes_nothing(tmp_path, monkeypatch) -> None:
    from app.routes import settings as settings_routes
    from app.storage import StorageError

    def full_disk(_home, _data) -> None:
        raise StorageError("disk full")

    monkeypatch.setattr(settings_routes, "write_config_file", full_disk)
    app = make_app(tmp_path)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        response = client.post("/settings/access", data=form(allowed_hosts="my-mac.local"))

    assert response.status_code == 422
    assert ">my-mac.local</textarea>" in response.text
    assert "<div hidden data-page-alert>Nothing was saved: Disk full</div>" in response.text
    assert app.state.settings.allowed_hosts == ()


@pytest.mark.parametrize("field", ["allowed_clients", "allowed_hosts"])
def test_an_access_list_longer_than_the_box_allows_is_refused(tmp_path, field) -> None:
    app = make_app(tmp_path)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        response = client.post("/settings/access", data=form(**{field: "a" * 65537}))

    label = "Allowed clients" if field == "allowed_clients" else "Allowed hosts"
    assert response.status_code == 422
    assert (
        f"<div hidden data-page-alert>Nothing was saved: {label} is longer than 65536 characters</div>"
    ) in response.text
    assert not (tmp_path / "home" / "config.json").exists()


def test_the_global_instruction_saves_and_shows(tmp_path) -> None:
    app = make_app(tmp_path)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        empty = client.get("/settings/instruction").text
        saved = client.post(
            "/settings/global-instruction",
            data={"global_instruction": "Be concise.\r\n"},
            follow_redirects=False,
        )
        page = client.get("/settings/instruction").text

    assert '<textarea name="global_instruction" rows="12" maxlength="65536"></textarea>' in empty
    assert saved.status_code == 303
    assert saved.headers["location"] == "/settings/instruction"
    assert (tmp_path / "home" / "instructions.md").read_text() == "Be concise.\n"
    assert ">Be concise.\n</textarea>" in page
    assert not (tmp_path / "home" / "config.json").exists()


def test_a_global_instruction_over_64_kb_is_refused_and_kept_in_the_box(tmp_path) -> None:
    app = make_app(tmp_path)
    text = "a" * 65537
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        response = client.post("/settings/global-instruction", data={"global_instruction": text})

    assert response.status_code == 422
    assert not (tmp_path / "home" / "instructions.md").exists()
    assert f">{text}</textarea>" in response.text
    assert (
        "<div hidden data-page-alert>Nothing was saved: "
        "The global instruction is larger than 64 KB</div>"
    ) in response.text


def test_an_unreadable_global_instruction_is_reported_on_the_page(tmp_path) -> None:
    app = make_app(tmp_path)
    (tmp_path / "home").mkdir(parents=True, exist_ok=True)
    (tmp_path / "home" / "instructions.md").write_bytes(b"\xff")
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        page = client.get("/settings/instruction").text

    assert "<div hidden data-page-alert>The global instruction is not valid UTF-8</div>" in page
    assert '<textarea name="global_instruction" rows="12" maxlength="65536"></textarea>' in page


def test_only_this_machine_may_save_the_global_instruction(tmp_path) -> None:
    app = make_app(tmp_path)
    with TestClient(app, base_url="http://localhost", client=LAN) as client:
        response = client.post("/settings/global-instruction", data={"global_instruction": "x"})

    assert response.status_code == 403
    assert not (tmp_path / "home" / "instructions.md").exists()


def test_global_settings_has_access_and_instruction_with_presets_tabs(tmp_path) -> None:
    app = make_app(tmp_path)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        access = client.get("/settings").text
        same = client.get("/settings/access").text
        instruction = client.get("/settings/instruction").text
        presets = client.get("/settings/presets").text
        unknown = client.get("/settings/other")

    assert access == same
    assert 'id="access-heading"' in access and 'id="presets-heading"' not in access
    assert 'id="global-instruction-heading"' in instruction and 'id="access-heading"' not in instruction
    assert presets == instruction  # /settings/presets now lands on the Instruction tab
    assert 'id="presets-heading"' in instruction
    assert '<a href="/settings/instruction" aria-current="page">Instruction</a>' in instruction
    assert unknown.status_code == 404


def test_access_and_presets_save_independently(tmp_path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.json").write_text(json.dumps({
        "allowed_clients": ["10.0.0.0/8"], "guidance_presets": {}, "other": 1,
    }), encoding="utf-8")
    app = make_app(tmp_path, allowed_clients=("10.0.0.0/8",))
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        access = client.post("/settings/access", data={"allowed_clients": "192.168.1.0/24", "allowed_hosts": ""},
                             follow_redirects=False)
        presets = client.post("/settings/presets", data={"preset_count": "0"}, follow_redirects=False)
        old = client.post("/settings", data=form())

    saved = config(tmp_path)
    assert (access.status_code, access.headers["location"]) == (303, "/settings")
    assert (presets.status_code, presets.headers["location"]) == (303, "/settings/instruction")
    assert saved["allowed_clients"] == ["192.168.1.0/24"]
    assert saved["other"] == 1
    assert old.status_code == 405


def test_the_agents_tab_shows_one_row_per_agent_type_with_its_defaults(tmp_path) -> None:
    app = make_app(tmp_path)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        page = client.get("/settings/agents").text
    assert ">Agents</a>" in page or 'aria-current="page">Agents' in page
    assert "Applies from its next use." in page
    assert 'name="model_claude" value="opus"' in page and 'name="model_codex" value=""' in page
    assert 'placeholder="CLI default"' in page
    assert re.search(r'name="effort_codex".*?<option value="high" selected>', page, re.S)
    assert '<option value="minimal"' in page  # Codex's own effort list


def test_agent_defaults_save_and_return_to_the_agents_tab(tmp_path) -> None:
    app = make_app(tmp_path)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        saved = client.post("/settings/agents", data={
            "model_claude": "sonnet", "effort_claude": "max", "model_codex": "", "effort_codex": "low",
        }, follow_redirects=False)
        page = client.get("/settings/agents").text
    assert (saved.status_code, saved.headers["location"]) == (303, "/settings/agents")
    assert config(tmp_path)["agent_defaults"] == {
        "claude": {"model": "sonnet", "effort": "max"}, "codex": {"model": "", "effort": "low"},
        "pi": {"model": "", "effort": "medium"},  # the form of a page from before Pi has no such field
    }
    assert 'name="model_claude" value="sonnet"' in page


def test_a_refused_agent_defaults_save_keeps_the_typed_values(tmp_path) -> None:
    app = make_app(tmp_path)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        refused = client.post("/settings/agents", data={
            "model_claude": "-bad", "effort_claude": "max", "model_codex": "typed", "effort_codex": "low",
        })
    assert refused.status_code == 422
    assert "<div hidden data-page-alert>Nothing was saved: Model must not start with" in refused.text
    assert 'name="model_claude" value="-bad"' in refused.text and 'name="model_codex" value="typed"' in refused.text
    assert not (tmp_path / "home" / "config.json").exists()


def test_agent_defaults_are_this_machine_only(tmp_path) -> None:
    app = make_app(tmp_path)
    with TestClient(app, base_url="http://localhost", client=LAN) as client:
        page = client.get("/settings/agents")
        saved = client.post("/settings/agents", data={"model_claude": "x", "effort_claude": "high",
                                                      "model_codex": "", "effort_codex": "high"})
    assert (page.status_code, saved.status_code) == (403, 403)


def test_a_blank_default_model_is_refused_like_an_agents_model(tmp_path) -> None:
    app = make_app(tmp_path)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        refused = client.post("/settings/agents", data={
            "model_claude": "   ", "effort_claude": "high", "model_codex": "", "effort_codex": "high"})
    assert refused.status_code == 422 and "not blank" in refused.text


def test_the_global_tabs_are_access_instruction_agents_converter(tmp_path) -> None:
    app = make_app(tmp_path)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        page = client.get("/settings").text
        moved = client.get("/settings/presets", follow_redirects=False)
        instruction = client.get("/settings/instruction").text
        saved = client.post("/settings/presets", data={"preset_count": "0"}, follow_redirects=False)
    tabs = re.findall(r'<a [^>]*href="(/settings[^"]*)"[^>]*>(Access|Instruction|Presets|Agents|Converter)</a>', page)
    assert [label for _href, label in tabs] == ["Access", "Instruction", "Agents", "Converter"]
    assert (moved.status_code, moved.headers["location"]) == (303, "/settings/instruction")
    assert instruction.index('name="global_instruction"') < instruction.index('name="preset_count"')
    assert (saved.status_code, saved.headers["location"]) == (303, "/settings/instruction")


def test_the_converter_tab_downloads_the_models_from_this_machine_only(tmp_path, monkeypatch) -> None:
    import time as _time

    app = make_app(tmp_path)
    homes = []

    async def fake_download(home, revisions=None, **kwargs):
        homes.append(home)

    monkeypatch.setattr("app.routes.settings.download_models", fake_download)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        page = client.get("/settings/converter").text
        started = client.post("/settings/converter-models", follow_redirects=False)
        for _ in range(100):
            if homes:
                break
            _time.sleep(0.01)
    with TestClient(app, base_url="http://localhost", client=LAN) as client:
        refused = client.post("/settings/converter-models", follow_redirects=False)
        hidden = client.get("/settings/converter")
    assert "Converter models (PDF layout and tables):" in page and "Not downloaded" in page
    assert "Download models (about 0.7 GB)" in page
    assert (started.status_code, started.headers["location"]) == (303, "/settings/converter")
    assert homes == [app.state.settings.home]
    assert (refused.status_code, hidden.status_code) == (403, 403)


def test_the_converter_models_task_does_not_outlive_its_lifespan(tmp_path, monkeypatch) -> None:
    # A second lifespan (another event loop) must never await the first one's task:
    # Python 3.14 raises "The future belongs to a different loop".
    app = make_app(tmp_path)

    async def fake_download(home, revisions=None, **kwargs):
        return None

    monkeypatch.setattr("app.routes.settings.download_models", fake_download)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        started = client.post("/settings/converter-models", follow_redirects=False)
    assert started.status_code == 303
    assert app.state.converter_models_task is None


def test_the_models_download_is_not_restarted_needlessly(tmp_path, monkeypatch) -> None:
    import asyncio
    from app.converter_models import READY_NAME, models_dir

    app = make_app(tmp_path)
    started = []

    async def fake_download(home, revisions=None, **kwargs):
        started.append(home)

    monkeypatch.setattr("app.routes.settings.download_models", fake_download)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        target = models_dir(app.state.settings.home)
        target.mkdir(parents=True)
        (target / READY_NAME).write_text("x")
        ready = client.post("/settings/converter-models", follow_redirects=False)
        target.joinpath(READY_NAME).unlink()
        app.state.download_manager._convert_slot = asyncio.Semaphore(0)  # a conversion holds the slot
        busy = client.post("/settings/converter-models", follow_redirects=False)
    assert (ready.status_code, ready.headers["location"]) == (303, "/settings/converter")
    assert busy.status_code == 409
    assert "Models were not downloaded: A conversion is running" in busy.text
    assert started == []


def test_a_refused_global_instruction_save_keeps_the_presets_on_the_page(tmp_path) -> None:
    # Final review F1: the refused page showed no presets, and saving presets from it
    # deleted them all.
    from html import unescape

    guide = tmp_path / "keep.md"
    guide.write_text("# Keep\n")
    app = make_app(tmp_path)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        client.post("/settings/presets", data={"preset_count": "1", "preset_name_0": "keep",
                                               "preset_files_0": str(guide)}, follow_redirects=False)
        refused = client.post("/settings/global-instruction", data={"global_instruction": "x" * 70_000})
        page = refused.text
        form_html = page[page.index('action="/settings/presets"'):]
        form_html = form_html[: form_html.index("</form>")]
        fields = {name: unescape(value) for tag, name, value in
                  re.findall(r'(<input[^>]*name="(preset_[a-z_0-9]+)"[^>]*value="([^"]*)")', form_html)
                  if 'type="checkbox"' not in tag}  # an unticked box is not sent
        fields |= {name: unescape(text) for name, text in
                   re.findall(r'<textarea[^>]*name="(preset_[a-z_0-9]+)"[^>]*>([^<]*)</textarea>', form_html)}
        resaved = client.post("/settings/presets", data=fields, follow_redirects=False)
    assert refused.status_code == 422
    assert fields.get("preset_name_0") == "keep"
    assert resaved.status_code == 303
    assert [preset.name for preset in app.state.settings.guidance_presets] == ["keep"]


def test_a_busy_models_download_is_not_called_nothing_saved(tmp_path) -> None:
    import asyncio

    app = make_app(tmp_path)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        app.state.download_manager._convert_slot = asyncio.Semaphore(0)
        busy = client.post("/settings/converter-models", follow_redirects=False)
    assert busy.status_code == 409
    assert "<div hidden data-page-alert>Models were not downloaded: A conversion is running" in busy.text


# Task 14: Settings -> Converter actions.
def _converter_home(app, *, ready: bool = True, revision: str = "main", check: dict | None = None):
    from app.converter_models import MANIFEST_NAME, MODEL_REPOS, READY_NAME, models_dir

    home = app.state.settings.home
    target = models_dir(home)
    if ready:
        target.mkdir(parents=True)
        (target / READY_NAME).write_text("x")
        (target / MANIFEST_NAME).write_text(json.dumps({"models": [
            {"repo_id": repo, "revision": revision if n == 0 else default, "commit": ("b" if n == 0 else "c") * 40,
             "downloaded_at": "2026-11-19T00:00:00Z", "default": (revision if n == 0 else default) == default}
            for n, (repo, default) in enumerate(MODEL_REPOS)]}))
    if check is not None:
        (home / "models").mkdir(parents=True, exist_ok=True)
        (home / "models" / "docling-check.json").write_text(json.dumps(check))
    return MODEL_REPOS


CHECKED = {"checked_at": "2026-11-19T01:00:00Z", "repos": {
    "docling-project/docling-layout-heron": {"refs": [{"name": "main", "kind": "branch", "commit": "d" * 40}],
                                             "commits": [{"commit": "d" * 40, "title": "new", "date": None},
                                                         {"commit": "b" * 40, "title": "old", "date": None}]},
    "docling-project/docling-layout-heron-onnx": {"refs": [{"name": "main", "kind": "branch", "commit": "c" * 40}], "commits": []},
    "docling-project/docling-models": {"refs": [{"name": "v2.3.0", "kind": "tag", "commit": "c" * 40}], "commits": []},
}}


def test_the_converter_tab_lists_installed_models_and_a_checked_update(tmp_path) -> None:
    app = make_app(tmp_path)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        _converter_home(app, check=CHECKED)
        page = client.get("/settings/converter").text
    assert "docling-project/docling-layout-heron" in page and "main @ bbbbbbb" in page
    assert "Update available" in page  # main now points to ddddddd
    assert '<select name="revision_0"' in page and '<option value="' + "d" * 40 + '"' in page
    assert 'name="sha_0"' in page and "Download chosen versions" in page and "Remove models" in page


def test_a_non_default_version_carries_the_warning(tmp_path) -> None:
    app = make_app(tmp_path)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        _converter_home(app, revision="b" * 40)
        page = client.get("/settings/converter").text
    assert "Not the version this Docling release expects; conversions may fail or differ." in page


def test_check_for_updates_runs_and_returns(tmp_path, monkeypatch) -> None:
    calls = []

    async def fake_check(home, *, python):
        calls.append(home)

    monkeypatch.setattr("app.routes.settings.check_updates", fake_check)
    app = make_app(tmp_path)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        done = client.post("/settings/converter-models/check", follow_redirects=False)
    assert (done.status_code, done.headers["location"], calls) == (303, "/settings/converter", [app.state.settings.home])


def test_a_chosen_version_downloads_those_revisions(tmp_path, monkeypatch) -> None:
    import time as _time

    chosen = []

    async def fake_download(home, revisions=None, **kwargs):
        chosen.append(revisions)

    monkeypatch.setattr("app.routes.settings.download_models", fake_download)
    app = make_app(tmp_path)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        repos = _converter_home(app, check=CHECKED)
        done = client.post("/settings/converter-models/version", data={
            "revision_0": "main", "sha_0": "bbbbbbb", "revision_1": "main", "revision_2": "v2.3.0"},
            follow_redirects=False)
        for _ in range(100):
            if chosen:
                break
            _time.sleep(0.01)
    assert (done.status_code, done.headers["location"]) == (303, "/settings/converter")
    assert chosen == [{repos[0][0]: "b" * 40, repos[1][0]: "main", repos[2][0]: "v2.3.0"}]


def test_an_invalid_commit_is_refused_and_kept(tmp_path, monkeypatch) -> None:
    async def never(*args, **kwargs):
        raise AssertionError("must not download")

    monkeypatch.setattr("app.routes.settings.download_models", never)
    app = make_app(tmp_path)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        _converter_home(app, check=CHECKED)
        refused = client.post("/settings/converter-models/version", data={
            "revision_0": "main", "sha_0": "xyz123!", "revision_1": "main", "revision_2": "v2.3.0"})
    assert refused.status_code == 422
    assert "<div hidden data-page-alert>Models were not downloaded: A commit must be 40 hex characters" in refused.text
    assert 'name="sha_0" value="xyz123!"' in refused.text


def test_models_actions_are_refused_while_converting_and_from_the_lan(tmp_path) -> None:
    import asyncio

    app = make_app(tmp_path)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        _converter_home(app, check=CHECKED)
        app.state.download_manager._convert_slot = asyncio.Semaphore(0)
        responses = [client.post(path, data=data, follow_redirects=False) for path, data in (
            ("/settings/converter-models", {"force": "true"}), ("/settings/converter-models/check", {}),
            ("/settings/converter-models/remove", {}),
            ("/settings/converter-models/version", {"revision_0": "main", "revision_1": "main", "revision_2": "v2.3.0"}))]
    with TestClient(app, base_url="http://localhost", client=LAN) as client:
        lan = [client.post(path, follow_redirects=False).status_code
               for path in ("/settings/converter-models/check", "/settings/converter-models/remove",
                            "/settings/converter-models/version")]
    assert [r.status_code for r in responses] == [409] * 4
    assert all("A conversion is running" in r.text for r in responses)
    assert lan == [403] * 3


def test_remove_models_falls_back_to_not_downloaded(tmp_path) -> None:
    from app.converter_models import models_dir

    app = make_app(tmp_path)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        _converter_home(app)
        removed = client.post("/settings/converter-models/remove", follow_redirects=False)
        page = client.get("/settings/converter").text
    assert (removed.status_code, removed.headers["location"]) == (303, "/settings/converter")
    assert not models_dir(app.state.settings.home).exists() and "Not downloaded" in page


def test_no_update_is_offered_when_the_default_points_to_the_installed_commit(tmp_path) -> None:
    current = json.loads(json.dumps(CHECKED))
    current["repos"]["docling-project/docling-layout-heron"]["refs"][0]["commit"] = "b" * 40
    app = make_app(tmp_path)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        _converter_home(app, check=current)
        page = client.get("/settings/converter").text
    assert "Update available" not in page


def test_one_models_action_at_a_time(tmp_path, monkeypatch) -> None:
    # Task 14 review 1: a running Check must block Update, Choose, Remove and another Check.
    import asyncio

    app = make_app(tmp_path)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        _converter_home(app, check=CHECKED)
        lock = app.state.converter_models_lock
        client.portal.call(lock.acquire)  # a check is running (held by another request)
        responses = {path: client.post(path, data=data, follow_redirects=False) for path, data in (
            ("/settings/converter-models", {"force": "true"}), ("/settings/converter-models/check", {}),
            ("/settings/converter-models/remove", {}),
            ("/settings/converter-models/version", {"revision_0": "main", "revision_1": "main", "revision_2": "v2.3.0"}))}
        page = client.get("/settings/converter").text
        client.portal.call(lock.release)
    assert {path: r.status_code for path, r in responses.items()} == dict.fromkeys(responses, 409)
    assert "Models action refused: Another models action is running" in responses["/settings/converter-models/check"].text
    assert "Models action refused: Another models action is running" in responses["/settings/converter-models/remove"].text
    assert "Models were not downloaded: Another models action is running" in responses["/settings/converter-models"].text
    assert page.count("disabled") >= 4 and "A models action is running" in page


def test_remove_asks_first_with_the_size(tmp_path) -> None:
    app = make_app(tmp_path)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        _converter_home(app)
        page = client.get("/settings/converter").text
    assert ("return confirm('Remove the converter models (0 MB)? PDFs will be converted as plain text until you "
            "download them again.')") in page


def test_downloads_hold_the_conversion_slot_for_the_self_test(tmp_path, monkeypatch) -> None:
    import time as _time

    seen = []

    async def fake_download(home, revisions=None, *, python, self_test, slot=None):
        async with slot():
            seen.append(app.state.download_manager.converting())

    monkeypatch.setattr("app.routes.settings.download_models", fake_download)
    app = make_app(tmp_path)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        client.post("/settings/converter-models", follow_redirects=False)
        for _ in range(100):
            if seen:
                break
            _time.sleep(0.01)
    assert seen == [True]


def test_the_models_lock_is_released_after_a_failing_download(tmp_path, monkeypatch) -> None:
    import time as _time

    calls = []

    async def boom(home, revisions=None, **kwargs):
        calls.append(1)
        raise ValueError("x")

    def wait(condition) -> bool:
        for _ in range(300):
            if condition():
                return True
            _time.sleep(0.01)
        return False

    monkeypatch.setattr("app.routes.settings.download_models", boom)
    app = make_app(tmp_path)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        first = client.post("/settings/converter-models", follow_redirects=False)
        assert wait(lambda: calls and not app.state.converter_models_lock.locked())
        second = client.post("/settings/converter-models", follow_redirects=False)
        assert wait(lambda: len(calls) == 2)
    assert (first.status_code, second.status_code) == (303, 303)


def test_remove_waits_for_the_conversion_slot(tmp_path, monkeypatch) -> None:
    from app.converter_models import models_dir

    held = []

    def remove(home):
        held.append(app.state.download_manager.converting())

    monkeypatch.setattr("app.routes.settings.remove_models", remove)
    app = make_app(tmp_path)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        _converter_home(app)
        client.post("/settings/converter-models/remove", follow_redirects=False)
    assert held == [True] and models_dir(app.state.settings.home).exists()


# --- Default writable roots for code execution (P1a Task 11) ----------------


def test_global_code_roots_save_normalized_refuse_request_only_and_reset(tmp_path) -> None:
    from app.code_execution import BUILT_IN_DEFAULT_ROOTS, global_code_roots

    app = make_app(tmp_path)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        saved = client.post("/settings/code-roots", data={"code_roots": " figures \n\ndata/raw\nfigures/x\n"},
                            follow_redirects=False)
        stored = config(tmp_path)["code_execution_roots"]
        refused = client.post("/settings/code-roots", data={"code_roots": "figures\n.env"})
        after_refusal = config(tmp_path)["code_execution_roots"]
        reset = client.post("/settings/code-roots", data={"action": "reset"}, follow_redirects=False)

    assert saved.status_code == 303 and saved.headers["location"] == "/settings/agents"
    assert stored == ["data/raw", "figures"]
    assert refused.status_code == 422
    assert "needs an agent request; it cannot be a default root" in refused.text
    assert "figures\n.env</textarea>" in refused.text
    assert after_refusal == stored
    assert reset.status_code == 303
    assert "code_execution_roots" not in config(tmp_path)
    assert global_code_roots(tmp_path / "home") == sorted(BUILT_IN_DEFAULT_ROOTS)


def test_a_network_client_cannot_change_global_code_roots(tmp_path) -> None:
    app = make_app(tmp_path)
    with TestClient(app, base_url="http://localhost", client=LAN) as client:
        refused = client.post("/settings/code-roots", data={"code_roots": "figures"})

    assert refused.status_code == 403
    assert not (tmp_path / "home" / "config.json").exists() or "code_execution_roots" not in config(tmp_path)


def test_an_invalid_stored_roots_list_is_shown_one_per_line(tmp_path) -> None:
    app = make_app(tmp_path)
    (tmp_path / "home").mkdir(exist_ok=True)
    (tmp_path / "home" / "config.json").write_text(json.dumps({"code_execution_roots": [".env", "figures"]}))
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        page = client.get("/settings/agents").text

    assert ">.env\nfigures</textarea>" in page  # R1 nit: never a Python list repr


# --- Ubuntu U1: the converter models where the converter cannot run ------------


@pytest.mark.parametrize("route, data", [
    ("/settings/converter-models", {"force": "true"}),
    ("/settings/converter-models/version", {"revision_0": "main"}),
])
def test_on_linux_downloading_converter_models_is_refused(tmp_path, monkeypatch, route, data) -> None:
    monkeypatch.setattr("app.platform_support.current_system", lambda: "linux")
    converter_not_qualified(monkeypatch)
    app = make_app(tmp_path)
    downloads: list[object] = []

    async def fake_download(home, revisions=None, **kwargs):
        downloads.append(revisions)

    monkeypatch.setattr("app.routes.settings.download_models", fake_download)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        refused = client.post(route, data=data, follow_redirects=False)
        task = app.state.converter_models_task
        locked = app.state.converter_models_lock.locked()
        checked = client.post("/settings/converter-models/remove", follow_redirects=False)
    assert refused.status_code == 409
    assert "The document converter is not available on Linux yet" in refused.text
    assert (task, locked, downloads) == (None, False, [])
    assert checked.status_code == 303  # removing stays allowed


def test_a_qualified_linux_host_whose_bwrap_probe_failed_offers_no_models_download(tmp_path, monkeypatch) -> None:
    """Acceptance 4 (Ubuntu U3): the capability needs the passed bwrap probe, not only the host."""
    import app.platform_support as ps

    monkeypatch.setattr(ps, "current_system", lambda: "linux")
    qualified_linux(monkeypatch, state=ps.BWRAP_BLOCKED)
    app = make_app(tmp_path)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        page = client.get("/settings/converter").text
        refused = client.post("/settings/converter-models", follow_redirects=False)
    assert refused.status_code == 409
    forms = re.findall(r'<form[^>]*action="([^"]*)"[^>]*>(.*?)</form>', page, re.S)
    download = [body for action, body in forms if action == "/settings/converter-models"]
    assert download == []  # no Download models form


@pytest.mark.parametrize("problem", [None, "tesseract-missing"])
def test_the_converter_tab_warns_on_linux_when_tesseract_is_missing(tmp_path, monkeypatch, problem) -> None:
    """A1.4: the converter stays on without Tesseract; Settings says scans are not read and how to fix it."""
    import app.platform_support as ps

    monkeypatch.setattr(ps, "current_system", lambda: "linux")
    qualified_linux(monkeypatch)
    monkeypatch.setattr(ps, "_ocr_state", ps.TESSERACT_MISSING if problem else "ok")
    app = make_app(tmp_path)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        page = client.get("/settings/converter").text
    warnings = re.findall(r'<p class="warning">(.*?)</p>', page, re.S)
    assert (str(escape(ps.TESSERACT_MISSING)) in warnings) is bool(problem)
    assert 'action="/settings/converter-models"' in page  # the download stays offered either way


def test_on_macos_downloading_converter_models_is_not_refused_by_the_platform(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr("app.platform_support.current_system", lambda: "darwin")
    app = make_app(tmp_path)

    async def fake_download(home, revisions=None, **kwargs):
        return None

    monkeypatch.setattr("app.routes.settings.download_models", fake_download)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        started = client.post("/settings/converter-models", data={"force": "true"}, follow_redirects=False)
    assert started.status_code == 303


@pytest.mark.parametrize("system", ["linux", "darwin"])
def test_the_models_download_button_shows_only_where_the_converter_runs(tmp_path, monkeypatch, system) -> None:
    monkeypatch.setattr("app.platform_support.current_system", lambda: system)
    converter_not_qualified(monkeypatch)
    app = make_app(tmp_path)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        page = client.get("/settings/converter").text
    assert ("Download models (about 0.7 GB)" in page) is (system == "darwin")
    assert ("The document converter is not available on Linux yet" in page) is (system == "linux")
    assert "/settings/converter-models/check" in page  # checking stays available


# U3 Amendment A1.5: "Longest conversion (minutes)" on Settings → Converter, both OSes.
def test_the_converter_tab_shows_and_saves_the_longest_conversion(tmp_path) -> None:
    app = make_app(tmp_path)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        page = client.get("/settings/converter").text
        assert re.search(r'<input type="number" name="minutes" min="5" max="480" step="1" required value="30">', page)
        response = client.post("/settings/converter-limit", data={"minutes": " 90 "}, follow_redirects=False)
        assert (response.status_code, response.headers["location"]) == (303, "/settings/converter")
        assert config(tmp_path)["longest_conversion_minutes"] == 90
        assert 'value="90"' in client.get("/settings/converter").text


@pytest.mark.parametrize("typed", ["4", "481", "abc", "", "30.5"])
def test_a_refused_longest_conversion_pops_up_and_keeps_what_was_typed(tmp_path, typed) -> None:
    app = make_app(tmp_path)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        response = client.post("/settings/converter-limit", data={"minutes": typed})
    assert response.status_code == 422
    assert ("<div hidden data-page-alert>Nothing was saved: "
            "Longest conversion must be a whole number of minutes from 5 to 480</div>") in response.text
    assert f'name="minutes" min="5" max="480" step="1" required value="{escape(typed)}"' in response.text
    assert not (tmp_path / "home" / "config.json").exists()


def test_only_this_machine_may_change_the_longest_conversion(tmp_path) -> None:
    app = make_app(tmp_path)
    with TestClient(app, base_url="http://localhost", client=LAN) as client:
        assert client.post("/settings/converter-limit", data={"minutes": "60"}).status_code == 403
    assert not (tmp_path / "home" / "config.json").exists()


# U3 Amendment A2.3 (M2): "PDF layout and table models run on" (device), Settings → Converter.
DEVICE_SELECT = re.compile(r'<select name="device"( disabled)?>(.*?)</select>', re.S)


def test_the_converter_tab_shows_and_saves_the_device(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr("app.routes.settings.converter_os", lambda: "darwin")
    app = make_app(tmp_path)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        disabled, options = DEVICE_SELECT.search(client.get("/settings/converter").text).groups()
        assert disabled is None
        assert '<option value="cpu" selected>CPU (default, less memory)</option>' in options
        assert '<option value="gpu">GPU when available (faster, more memory)</option>' in options
        response = client.post("/settings/converter-device", data={"device": "gpu"}, follow_redirects=False)
        assert (response.status_code, response.headers["location"]) == (303, "/settings/converter")
        assert config(tmp_path)["converter_device"] == "gpu"
        page = client.get("/settings/converter").text
    assert '<option value="gpu" selected>' in DEVICE_SELECT.search(page).group(2)
    assert "OCR on macOS uses Apple Vision either way" in page


@pytest.mark.parametrize("typed", ["tpu", "", "GPU"])
def test_a_refused_device_pops_up_and_saves_nothing(tmp_path, monkeypatch, typed) -> None:
    monkeypatch.setattr("app.routes.settings.converter_os", lambda: "darwin")
    app = make_app(tmp_path)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        response = client.post("/settings/converter-device", data={"device": typed})
    assert response.status_code == 422
    assert "<div hidden data-page-alert>Nothing was saved: Converter device must be CPU or GPU</div>" in response.text
    assert not (tmp_path / "home" / "config.json").exists()


def test_on_linux_the_device_is_the_cpu_only(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr("app.routes.settings.converter_os", lambda: "linux")
    app = make_app(tmp_path)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        page = client.get("/settings/converter").text
        disabled, options = DEVICE_SELECT.search(page).groups()
        assert disabled == " disabled" and 'value="gpu"' not in options
        assert "Linux uses the CPU only (Delibra installs CPU-only torch)" in page
        refused = client.post("/settings/converter-device", data={"device": "gpu"})
        assert refused.status_code == 422
        assert ("<div hidden data-page-alert>Nothing was saved: "
                "Linux uses the CPU only (Delibra installs CPU-only torch)</div>") in refused.text
        assert not (tmp_path / "home" / "config.json").exists()
        saved = client.post("/settings/converter-device", data={"device": "cpu"}, follow_redirects=False)
    assert saved.status_code == 303 and config(tmp_path)["converter_device"] == "cpu"


def test_only_this_machine_may_change_the_device(tmp_path) -> None:
    app = make_app(tmp_path)
    with TestClient(app, base_url="http://localhost", client=LAN) as client:
        assert client.post("/settings/converter-device", data={"device": "gpu"}).status_code == 403
    assert not (tmp_path / "home" / "config.json").exists()


def test_pack_install_reservation_and_busy_removal(tmp_path, monkeypatch):
    import sys
    from app import converter_install

    monkeypatch.setattr(converter_install.InstallJob, "argv_default",
                        staticmethod(lambda home, formats: [sys.executable, "-c", "import time; time.sleep(90)"]))
    app = make_app(tmp_path)
    path = "/settings/converter-pack/"
    with TestClient(app, base_url="http://localhost", client=LOCAL, follow_redirects=False) as client:
        monkeypatch.setattr(app.state.download_manager, "converting", lambda: True)
        assert client.post(path + "remove").status_code == 409
        assert client.post(path + "install").status_code == 303
        again = client.post(path + "install")
        assert again.status_code == 409 and "a converter install is already running" in again.text.lower()
        monkeypatch.setattr(app.state.download_manager, "converting", lambda: False)
        assert client.post(path + "remove").status_code == 409
        assert client.post(path + "cancel").status_code == 303
    with TestClient(app, base_url="http://localhost", client=LAN) as client:
        for action in ("install", "cancel", "remove"):
            assert client.post(path + action).status_code == 403


def test_pack_removal_holds_the_models_lock_and_conversion_slot(tmp_path, monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from app import converter_env as ce
    from tests.test_converter_env import make_generation, make_repo, sha_of

    repo = make_repo(tmp_path)
    monkeypatch.delenv(ce.OVERRIDE_ENV, raising=False)
    monkeypatch.setattr(ce, "REPO", repo)
    monkeypatch.setattr(ce, "cleanup", lambda home: None)
    gen = make_generation(repo / ce.CHECKOUT_DIR, "gen-review", sha_of(repo))
    remove_pack = ce.remove
    entered = threading.Event()
    finish = threading.Event()
    started = threading.Event()

    def remove(home):
        assert app.state.converter_models_lock.locked()
        entered.set()
        assert finish.wait(5)
        remove_pack(home, repo)

    async def conversion():
        async with app.state.download_manager.conversion_slot():
            started.set()

    monkeypatch.setattr("app.converter_env.remove", remove)
    app = make_app(tmp_path)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client, ThreadPoolExecutor() as pool:
        response = pool.submit(client.post, "/settings/converter-pack/remove", follow_redirects=False)
        assert entered.wait(5)
        task = client.portal.start_task_soon(conversion)
        try:
            assert not started.wait(0.1)
        finally:
            finish.set()
        assert response.result().status_code == 303
        assert not gen.exists()
        task.result(timeout=5)
        assert started.is_set()


@pytest.mark.parametrize("state", ["missing", "stale", "ready", "legacy", "legacy-stale", "installing"])
def test_converter_pack_actions_follow_disk_and_job_state(tmp_path, monkeypatch, state):
    from types import SimpleNamespace
    from app import converter_env as ce, converter_install as ci
    from tests.test_converter_env import make_generation

    location = tmp_path / "managed"
    monkeypatch.setenv(ce.OVERRIDE_ENV, str(location))
    if state in ("ready", "stale", "legacy-stale"):
        digest = ce.lock_sha256(ce.REPO / ce.LOCK_NAME) if state == "ready" else "0" * 64
        make_generation(location, "gen-review", digest)
    app = make_app(tmp_path)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        monkeypatch.setattr(ce, "_main_pin", None)
        monkeypatch.setattr(ce, "_main_env_ok", state.startswith("legacy"))
        if state == "installing":
            app.state.converter_pack_job = SimpleNamespace(running=lambda: True)
        page = client.get("/settings/converter").text
        assert ("Apply changes</button>" in page) == (state != "installing")
        assert ("Remove converter pack</button>" in page) == (state in ("stale", "ready", "legacy-stale"))
        assert ("Cancel install</button>" in page) == (state == "installing")
        if state == "missing":
            for status in ("failed", "interrupted"):
                ci.write_status(app.state.settings.home, status, "review failure")
                assert "review failure" in client.get("/settings/converter").text


@pytest.mark.parametrize("protected", ["override", "linked", "read-only"])
def test_settings_reports_a_pack_that_cannot_be_removed(tmp_path, monkeypatch, protected):
    from app import converter_env as ce
    from tests.test_converter_env import make_generation, make_repo, sha_of

    repo = make_repo(tmp_path)
    monkeypatch.setattr(ce, "REPO", repo)
    monkeypatch.delenv(ce.OVERRIDE_ENV, raising=False)
    location = repo / ce.CHECKOUT_DIR
    if protected == "override":
        monkeypatch.setenv(ce.OVERRIDE_ENV, str(location))
    if protected == "linked":
        (tmp_path / "elsewhere").mkdir()
        location.symlink_to(tmp_path / "elsewhere")
    gen = make_generation(location, "gen-review", sha_of(repo))
    if protected == "read-only":
        access = os.access
        monkeypatch.setattr(os, "access", lambda path, flags, **kw:
                            False if path == location and flags & os.W_OK else access(path, flags, **kw))
    remove = ce.remove
    monkeypatch.setattr(ce, "remove", lambda home: remove(home, repo))
    monkeypatch.setattr(ce, "cleanup", lambda home: None)
    with TestClient(make_app(tmp_path), base_url="http://localhost", client=LOCAL) as client:
        result = client.post("/settings/converter-pack/remove", follow_redirects=False)
        assert result.status_code == 409
        assert "read-only" in result.text
        assert gen.exists() and (location / ce.CURRENT).is_symlink()


def test_settings_identifies_linked_install_status_directory(tmp_path):
    app = make_app(tmp_path)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        (app.state.settings.home / "envs").symlink_to(tmp_path / "elsewhere")
        result = client.post("/settings/converter-pack/install", follow_redirects=False)
        assert result.status_code == 409
        assert "$DELIBRA_HOME/envs is a link" in result.text
        assert "scripts/setup_env.sh --pack converter" in result.text


@pytest.mark.parametrize("switch", [{"unsandboxed_providers": ("codex",)}, {"unsandboxed_converter": True},
                                    {"unsandboxed_images": True}])
def test_either_opt_out_blocks_remote_requests_even_after_policy_replacement(tmp_path, monkeypatch, switch) -> None:
    from app.security import AccessPolicy

    monkeypatch.setattr("app.platform_support.current_system", lambda: "linux")
    converter_not_qualified(monkeypatch)
    app = make_app(tmp_path, **switch)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as local:
        assert local.get("/settings").status_code == 200
        lan = TestClient(app, base_url="http://localhost", client=LAN)
        for clients in [("192.168.1.0/24",), ()]:
            app.state.access.policy = AccessPolicy.build((), clients)
            for path in ["/", "/events", "/settings"]:
                response = lan.get(path)
                assert response.status_code == 403
                assert response.text == "The sandbox is off (config.json): only this machine can use Delibra"


@pytest.mark.parametrize("enabled", [False, True])
def test_conflicting_app_cannot_change_the_running_policy(tmp_path, monkeypatch, enabled) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from app import doc_convert, platform_support as ps

    monkeypatch.setattr(doc_convert, "converter_os", lambda: "linux")

    monkeypatch.setattr(ps, "current_system", lambda: "linux")
    converter_not_qualified(monkeypatch)
    first = make_app(tmp_path, unsandboxed_converter=enabled)
    other = tmp_path / "other"
    path = other / "home" / "config.json"
    path.parent.mkdir(parents=True)
    path.write_text("{}")
    original = path.stat().st_mtime_ns
    barrier = Barrier(2, timeout=10)

    def conflict() -> None:
        barrier.wait()
        with pytest.raises(RuntimeError, match="already set differently"):
            make_app(other, unsandboxed_converter=not enabled)

    with ThreadPoolExecutor(max_workers=1) as pool:
        attempt = pool.submit(conflict)
        queued = pool.submit(doc_convert.wrapper)
        barrier.wait()
        if enabled:
            assert TestClient(first, base_url="http://localhost", client=LAN).get("/").status_code == 403
        attempt.result()
        assert queued.result() == ("none" if enabled else "bwrap")
    assert path.stat().st_mtime_ns == original
    make_app(tmp_path, unsandboxed_converter=enabled)


def test_local_only_rewrite_survives_restart_and_logs_old_lists(tmp_path, monkeypatch) -> None:
    from app.log_setup import LOG_DIRNAME, LOG_FILENAME

    monkeypatch.setattr("app.platform_support.current_system", lambda: "linux")
    converter_not_qualified(monkeypatch)
    monkeypatch.setenv("DELIBRA_HOME", str(tmp_path))
    path = tmp_path / "config.json"
    path.write_text(json.dumps(dict(allowed_clients=["192.168.1.0/24"], allowed_hosts=["my.local"],
                                    unsandboxed_converter=True, x=1)))
    log = tmp_path / LOG_DIRNAME / LOG_FILENAME
    for index in range(2):
        app = create_app(provider_commands={"claude": "/missing/claude", "codex": "/missing/codex"})
        with TestClient(app, base_url="http://localhost", client=LOCAL):
            assert app.state.settings.allowed_clients == ("127.0.0.1/32",)
            assert app.state.settings.allowed_hosts == ()
        assert json.loads(path.read_text()) == dict(allowed_clients=["127.0.0.1"], allowed_hosts=[],
                                                    unsandboxed_converter=True, x=1)
        messages = log.read_text()
        assert "192.168.1.0/24" in messages and "my.local" in messages
        assert messages.count("only this machine can use Delibra") == index + 1
        if index:
            assert path.stat().st_mtime_ns == changed
        changed = path.stat().st_mtime_ns
    data = json.loads(path.read_text())
    del data["unsandboxed_converter"]
    path.write_text(json.dumps(data))
    monkeypatch.setattr("app.platform_support._sandbox_policy", None)
    restarted = create_app()
    assert restarted.state.settings.allowed_clients == ("127.0.0.1/32",)
    assert TestClient(restarted, base_url="http://localhost", client=LAN).get("/").text == "Forbidden Client"


@pytest.mark.parametrize("clients,hosts,accepted", [
    ("192.168.1.0/24", "", False), ("", "", False), ("*", "", False),
    ("127.0.0.1", "my.local", False), ("127.0.0.1", "", True), ("127.0.0.1/32", "", True),
    ("127.0.0.1\n::1", "localhost", True), ("127.0.0.1/7", "", False),
    ("127.0.0.1", "localhost:8000\n[::1]:8000\n127.0.0.2", True),
])
def test_local_only_access_save(tmp_path, monkeypatch, clients, hosts, accepted) -> None:
    monkeypatch.setattr("app.platform_support.current_system", lambda: "linux")
    converter_not_qualified(monkeypatch)
    app = make_app(tmp_path, unsandboxed_converter=True)
    original = config(tmp_path)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        response = client.post("/settings/access", data=form(allowed_clients=clients, allowed_hosts=hosts),
                               follow_redirects=False)
    if accepted:
        assert response.status_code == 303
    else:
        assert response.status_code == 422
        assert "Nothing was saved: the sandbox is off (config.json), so only this machine can use Delibra" in response.text
        assert config(tmp_path) == original


def test_overridden_clients_do_not_prevent_a_hosts_only_save(tmp_path, monkeypatch) -> None:
    from app.log_setup import LOG_DIRNAME, LOG_FILENAME

    monkeypatch.setenv("DELIBRA_ALLOWED_CLIENTS", "192.168.1.0/24")
    monkeypatch.setattr("app.platform_support.current_system", lambda: "linux")
    converter_not_qualified(monkeypatch)
    app = make_app(tmp_path, unsandboxed_converter=True)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        assert app.state.settings.allowed_clients == ("127.0.0.1/32",)
        response = client.post("/settings/access", data={"allowed_hosts": "localhost"}, follow_redirects=False)
        assert response.status_code == 303
    assert "DELIBRA_ALLOWED_CLIENTS is overridden" in (tmp_path / "home" / LOG_DIRNAME / LOG_FILENAME).read_text()


def test_macos_ignores_both_switches(tmp_path) -> None:
    from app.log_setup import LOG_DIRNAME, LOG_FILENAME

    app = make_app(tmp_path, unsandboxed_providers=("codex",), unsandboxed_converter=True,
                   allowed_clients=("192.168.1.0/24",))
    with TestClient(app, base_url="http://localhost", client=LAN) as client:
        assert client.get("/").status_code == 200
    assert app.state.settings.allowed_clients == ("192.168.1.0/24",)
    assert not (tmp_path / "home" / "config.json").exists()
    assert "ignored on macOS" in (tmp_path / "home" / LOG_DIRNAME / LOG_FILENAME).read_text()


@pytest.mark.parametrize("codex,converter", [(True, False), (False, True), (True, True), (False, False)])
def test_notices_follow_only_the_effective_sandbox_switches(tmp_path, monkeypatch, codex, converter) -> None:
    from app.storage import RegistryStore

    monkeypatch.setattr("app.platform_support.current_system", lambda: "linux")
    qualified_linux(monkeypatch)
    app = make_app(tmp_path, unsandboxed_providers=("codex",) if codex else (), unsandboxed_converter=converter)
    project = tmp_path / "project"
    project.mkdir()
    RegistryStore(app.state.settings.home).register("Example", project)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        for provider in ("claude", "codex"):
            response = client.post("/projects/Example/sessions", data={
                "name": provider, "agent": provider, "model": "", "effort": "low", "role_instructions": "",
            }, follow_redirects=False)
            assert response.status_code == 303
        chat = client.get("/projects/Example/chat").text
        access = client.get("/settings").text
        settings = client.get("/settings/converter").text
        general = client.get("/projects/Example/settings").text
    assert chat.count("Sandbox off (config.json)") == int(codex)
    assert ("only this machine can use Delibra" in access) == (codex or converter)
    for page in (settings, general):
        assert ("Documents are converted without a sandbox" in page) == converter
        assert ("Documents are converted in a sandbox" in page) != converter


def test_forwarded_client_identity_cannot_assert_local_access(tmp_path, monkeypatch) -> None:
    from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

    monkeypatch.setattr("app.platform_support.current_system", lambda: "linux")
    converter_not_qualified(monkeypatch)
    app = make_app(tmp_path, unsandboxed_converter=True)
    with TestClient(ProxyHeadersMiddleware(app, trusted_hosts="*"), base_url="http://localhost", client=LAN) as client:
        response = client.get("/settings", headers={"X-Forwarded-For": "127.0.0.1"})
        assert response.status_code == 403
        assert response.text == "The sandbox is off (config.json): only this machine can use Delibra"


@pytest.mark.parametrize("variable", ["DELIBRA_ALLOWED_CLIENTS", "DELIBRA_ALLOWED_HOSTS"])
def test_local_only_start_ignores_invalid_access_overrides(tmp_path, monkeypatch, variable) -> None:
    monkeypatch.setenv("DELIBRA_HOME", str(tmp_path))
    monkeypatch.setenv(variable, "bad entry /")
    (tmp_path / "config.json").write_text('{"unsandboxed_providers":["codex"]}')
    monkeypatch.setattr("app.platform_support.current_system", lambda: "darwin")
    with pytest.raises(ValueError):
        Settings.from_env()  # ignored on macOS, normal validation still applies
    monkeypatch.setattr("app.platform_support.current_system", lambda: "linux")
    converter_not_qualified(monkeypatch)
    app = create_app()
    assert app.state.settings.allowed_clients == ("127.0.0.1/32",)
    assert app.state.settings.allowed_hosts == ()


def test_converter_warning_precedes_pack_installation(tmp_path, monkeypatch) -> None:
    from app import converter_env as ce

    monkeypatch.setattr("app.platform_support.current_system", lambda: "linux")
    qualified_linux(monkeypatch, state="blocked")
    monkeypatch.setattr(ce, "ready", lambda: False)
    monkeypatch.setattr(ce, "refresh", lambda home: ce.PackState(None, ce.NOT_INSTALLED))
    app = make_app(tmp_path, unsandboxed_converter=True)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        page = client.get("/settings/converter")
        assert page.status_code == 200 and "Apply changes" in page.text
        assert "Converter sandbox off (config.json)" in page.text


def test_converter_format_posts(tmp_path, monkeypatch):
    from app import converter_install, converter_env as ce
    seen = []
    import threading
    done = threading.Event()

    async def fake(job):
        seen.append(job.argv[-2:])
        done.set()

    monkeypatch.setattr(converter_install.InstallJob, "run", fake)
    app = make_app(tmp_path)
    path = "/settings/converter-pack/install"
    with TestClient(app, base_url="http://localhost", client=LOCAL, follow_redirects=False) as client:
        for data in ({"mode": "light"}, {"formats": "pdf"}, {"mode": "full", "formats": "pdf"},
                     {"mode": "light", "formats": ["pdf", "pdf"]}, {"mode": "light", "formats": "word,pdf"}):
            assert client.post(path, data=data).status_code == 422
        assert client.post(path, data={"mode": "light", "formats": ["excel", "pdf"]}).status_code == 303
        assert done.wait(5) and seen == [["--formats", "pdf,excel"]]
        light = ce.PackState(ce.Selected("test", None, "home", ("excel",)), None)
        monkeypatch.setattr(ce, "refresh", lambda *a, **kw: light)
        monkeypatch.setattr(ce, "current_state", lambda: light)
        assert client.post(path).status_code == 422
        for action in ("models", "models/version", "models/check", "device", "limit"):
            response = client.post("/settings/converter-" + action)
            assert response.status_code == 409 and "requires the Full" in response.text
        light = ce.PackState(None, "stale", True, ("word",))
        assert client.post(path).status_code == 422
    with TestClient(app, base_url="http://localhost", client=LAN) as client:
        assert client.post(path, data={"mode": "light", "formats": "pdf"}).status_code == 403


def test_converter_warning_outside_radio_and_light_recovery(tmp_path, monkeypatch):
    from tests.platform_marks import converter_not_qualified
    converter_not_qualified(monkeypatch)
    app = make_app(tmp_path)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        page = client.get("/settings/converter").text
        assert "<p" not in page.split('name="mode" value="full"')[1].split("</label>")[0]
        (app.state.settings.home / "envs").symlink_to(tmp_path / "external")
        result = client.post("/settings/converter-pack/install", data={"mode":"light", "formats":["excel","pdf"]})
        assert result.status_code == 409 and "--pack converter --formats pdf,excel" in result.text


@pytest.mark.parametrize("images", [False, True])
def test_the_image_switch_shows_its_notices_on_linux(tmp_path, monkeypatch, images) -> None:
    """Review A2 (design acceptance 5): the startup note, local-only and the Settings line."""
    from app.log_setup import LOG_DIRNAME, LOG_FILENAME

    monkeypatch.setattr("app.platform_support.current_system", lambda: "linux")
    qualified_linux(monkeypatch)
    app = make_app(tmp_path, unsandboxed_images=images)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        access = client.get("/settings").text
        converter = client.get("/settings/converter").text
    assert ("only this machine can use Delibra" in access) == images
    assert ("Images are converted without a sandbox (config.json unsandboxed_images)." in converter) == images
    log = (tmp_path / "home" / LOG_DIRNAME / LOG_FILENAME).read_text()
    assert ("Images are converted without a sandbox (config.json unsandboxed_images)" in log) == images


def test_macos_ignores_the_image_switch(tmp_path) -> None:
    from app.log_setup import LOG_DIRNAME, LOG_FILENAME

    app = make_app(tmp_path, unsandboxed_images=True, allowed_clients=("192.168.1.0/24",))
    with TestClient(app, base_url="http://localhost", client=LAN) as client:
        assert client.get("/").status_code == 200
        assert "Images are converted without a sandbox" not in client.get("/settings/converter").text
    assert app.state.settings.allowed_clients == ("192.168.1.0/24",)
    log = (tmp_path / "home" / LOG_DIRNAME / LOG_FILENAME).read_text()
    assert "unsandboxed_images are ignored on macOS" in log


def test_request_channels_save_and_show(tmp_path, monkeypatch) -> None:
    from app.config import read_request_channels

    monkeypatch.setattr("app.request_channels.host_key", lambda host=None: "macos")
    app = make_app(tmp_path)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        before = client.get("/settings/agents").text
        reply = client.post("/settings/request-channels", data={"channel_claude": "files", "channel_codex": "files"},
                            follow_redirects=False)
        after = client.get("/settings/agents").text
    assert re.search(r'name="channel_codex".*?<option value="mcp" selected', before, re.S)
    assert reply.status_code == 303 and reply.headers["location"] == "/settings/agents"
    assert read_request_channels(tmp_path / "home") == {"claude": "files", "codex": "files"}
    assert re.search(r'name="channel_codex".*?<option value="files" selected>', after, re.S)


def test_request_channels_refuse_mcp_without_evidence(tmp_path, monkeypatch) -> None:
    from app.config import read_request_channels

    monkeypatch.setattr("app.request_channels.MCP_QUALIFIED", {})
    app = make_app(tmp_path)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        reply = client.post("/settings/request-channels", data={"channel_claude": "mcp", "channel_codex": "files"})
    assert reply.status_code == 422
    assert "<div hidden data-page-alert>Nothing was saved: No MCP evidence for Claude" in reply.text
    assert read_request_channels(tmp_path / "home")["claude"] == "files"


def test_a_failed_request_channels_save_keeps_both_choices_and_the_old_config(tmp_path, monkeypatch) -> None:
    from app.config import read_request_channels
    from app.storage import StorageError

    def fail(*args, **kwargs):
        raise StorageError("disk full")

    monkeypatch.setattr("app.request_channels.host_key", lambda host=None: "macos")
    monkeypatch.setattr("app.routes.settings.save_request_channels", fail)
    app = make_app(tmp_path)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        reply = client.post("/settings/request-channels", data={"channel_claude": "files", "channel_codex": "files"})
    assert reply.status_code == 422
    assert "<div hidden data-page-alert>Nothing was saved: Disk full</div>" in reply.text
    assert read_request_channels(tmp_path / "home") == {"claude": "files", "codex": "mcp"}
    assert re.search(r'name="channel_codex".*?<option value="files" selected>', reply.text, re.S)  # typed kept


def test_request_channels_are_local_only(tmp_path) -> None:
    app = make_app(tmp_path)
    with TestClient(app, base_url="http://localhost", client=LAN) as client:
        assert client.post("/settings/request-channels", data={"channel_codex": "files"}).status_code == 403
