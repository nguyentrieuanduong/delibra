from __future__ import annotations

from html import unescape
import json
import os
import random
import re
import shutil
import subprocess
from pathlib import Path
from urllib.parse import quote, unquote

from fastapi.testclient import TestClient
import pytest
import yaml

from app.config import Settings
from app.main import create_app
from app.storage import (
    ProjectFileDisplayError,
    ProjectFileSecurityError,
    RegistryStore,
    list_project_directory,
    project_path_parts,
    read_project_file,
)


def setup_file_project(
    tmp_path: Path,
    *,
    file_view_limit: int = 512 * 1024,
    project_name: str = "Files",
):
    settings = Settings(home=tmp_path / "home", file_view_limit=file_view_limit)
    project_path = tmp_path / "project"
    project_path.mkdir()
    registry = RegistryStore(settings.home)
    project = registry.register(project_name, project_path)
    app = create_app(
        settings_override=settings,
        provider_commands={"claude": "/missing/claude", "codex": "/missing/codex"},
    )
    return app, project, project_path


def generated_structured_value(generator: random.Random, depth: int = 0) -> object:
    leaves: list[object] = [
        None,
        True,
        False,
        generator.randint(-10_000, 10_000),
        "".join(generator.choice("abc <>é") for _ in range(12)),
    ]
    if depth >= 3:
        return generator.choice(leaves)
    choice = generator.randrange(3)
    if choice == 0:
        return generator.choice(leaves)
    if choice == 1:
        return [generated_structured_value(generator, depth + 1) for _ in range(3)]
    return {
        f"key-{index}": generated_structured_value(generator, depth + 1)
        for index in range(3)
    }


def structured_pre_text(response_text: str, kind: str) -> str:
    match = re.search(
        rf'<pre class="structured-data" data-format="{kind}">(?P<text>.*?)</pre>',
        response_text,
        flags=re.DOTALL,
    )
    assert match is not None
    return unescape(match["text"])


def test_canonical_project_name_file_urls_and_forms(
    tmp_path: Path,
) -> None:
    app, _, project_path = setup_file_project(
        tmp_path,
        project_name="Route Matrix",
    )
    (project_path / "brief.md").write_text("# Brief", encoding="utf-8")
    project_prefix = "/projects/Route%20Matrix"

    with TestClient(app, base_url="http://localhost") as client:
        response = client.get(
            f"{project_prefix}/files/view",
            params={"path": "brief.md"},
        )

    assert response.status_code == 200
    assert f'hx-get="{project_prefix}/files/focus?path=brief.md"' in response.text
    assert "/files/shared/" not in response.text


def test_project_path_parser_handles_generated_safe_and_unsafe_inputs() -> None:
    generator = random.Random(20260717)
    alphabet = "abcdefghijklmnopqrstuvwxyz0123456789-_."
    for _ in range(200):
        parts = [
            "".join(generator.choice(alphabet) for _ in range(generator.randint(1, 24)))
            for _ in range(generator.randint(0, 8))
        ]
        safe_parts = [part for part in parts if part != "."]
        value = "/".join(parts)
        assert project_path_parts(value) == tuple(safe_parts)

        for unsafe in (f"../{value}", f"{value}/../escape", f"/{value}", f"{value}\x00"):
            with pytest.raises(ProjectFileSecurityError):
                project_path_parts(unsafe)


def test_file_browser_lists_directories_then_files_with_root_breadcrumb(
    tmp_path: Path,
) -> None:
    app, project, project_path = setup_file_project(tmp_path)
    (project_path / "z-dir").mkdir()
    (project_path / "a-dir").mkdir()
    (project_path / "z.txt").write_text("z", encoding="utf-8")
    (project_path / "a.md").write_text("a", encoding="utf-8")

    with TestClient(app, base_url="http://localhost") as client:
        response = client.get(f"/projects/{quote(project.name, safe='')}/files")

    assert response.status_code == 200
    assert 'id="file-browser-list"' in response.text
    assert 'aria-label="File breadcrumbs"' in response.text
    assert "Project root" in response.text
    assert response.text.index(".delibra") < response.text.index("a-dir")
    assert response.text.index("a-dir") < response.text.index("z-dir")
    assert response.text.index("z-dir") < response.text.index("a.md")
    assert response.text.index("a.md") < response.text.index("z.txt")


def test_file_browser_has_an_explicit_empty_directory_state(tmp_path: Path) -> None:
    app, project, project_path = setup_file_project(tmp_path)
    (project_path / "empty").mkdir()

    with TestClient(app, base_url="http://localhost") as client:
        response = client.get(
            f"/projects/{quote(project.name, safe='')}/files",
            params={"path": "empty"},
        )

    assert response.status_code == 200
    assert "Project root" in response.text
    assert "empty" in response.text
    assert "No files." in response.text


def test_file_view_renders_markdown_safely_and_escapes_plain_text(
    tmp_path: Path,
) -> None:
    app, project, project_path = setup_file_project(tmp_path)
    (project_path / "unsafe.MD").write_text(
        "# Heading\n\n<script>alert('x')</script>",
        encoding="utf-8",
    )
    (project_path / "example.py").write_text(
        "value = '<b>literal</b>'",
        encoding="utf-8",
    )

    with TestClient(app, base_url="http://localhost") as client:
        markdown = client.get(
            f"/projects/{quote(project.name, safe='')}/files/view",
            params={"path": "unsafe.MD"},
        )
        plain = client.get(
            f"/projects/{quote(project.name, safe='')}/files/view",
            params={"path": "example.py"},
        )

    assert markdown.status_code == 200
    assert "<h1>Heading</h1>" in markdown.text
    assert "<script>" not in markdown.text
    assert "&lt;script&gt;alert('x')&lt;/script&gt;" in markdown.text
    assert plain.status_code == 200
    assert "<pre>value = &#39;&lt;b&gt;literal&lt;/b&gt;&#39;</pre>" in plain.text


@pytest.mark.parametrize("action", ["select", "save", "clear"])
def test_shared_markdown_routes_are_gone(tmp_path: Path, action: str) -> None:
    app, project, _path = setup_file_project(tmp_path)
    with TestClient(app, base_url="http://localhost") as client:
        response = client.post(
            f"/projects/{quote(project.name, safe='')}/files/shared/{action}",
            data={"path": "brief.md"},
        )
    assert response.status_code in (404, 405)


def test_a_markdown_file_view_offers_no_shared_context(tmp_path: Path) -> None:
    app, project, project_path = setup_file_project(tmp_path)
    (project_path / "brief.md").write_text("# Brief\n", encoding="utf-8")
    with TestClient(app, base_url="http://localhost") as client:
        page = client.get(
            f"/projects/{quote(project.name, safe='')}/files/view", params={"path": "brief.md"}
        ).text
    assert "shared context" not in page.casefold()


def test_generated_structured_file_values_are_pretty_and_safe(
    tmp_path: Path,
) -> None:
    app, project, project_path = setup_file_project(tmp_path)
    generator = random.Random(20260717)
    values = [
        {"unsafe": "<script>alert('x')</script>", "items": [1, 2]},
        *(generated_structured_value(generator) for _ in range(100)),
    ]

    with TestClient(app, base_url="http://localhost") as client:
        for index, value in enumerate(values):
            json_source = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
            (project_path / "value.json").write_text(json_source, encoding="utf-8")
            json_response = client.get(
                f"/projects/{quote(project.name, safe='')}/files/view",
                params={"path": "value.json"},
            )

            yaml_source = yaml.safe_dump(
                value,
                allow_unicode=True,
                default_flow_style=True,
                sort_keys=False,
            )
            (project_path / "value.yaml").write_text(yaml_source, encoding="utf-8")
            yaml_route = "focus" if index == 0 else "view"
            yaml_response = client.get(
                f"/projects/{quote(project.name, safe='')}/files/{yaml_route}",
                params={"path": "value.yaml"},
            )

            assert json_response.status_code == 200
            assert yaml_response.status_code == 200
            json_text = structured_pre_text(json_response.text, "json")
            yaml_text = structured_pre_text(yaml_response.text, "yaml")
            assert json.loads(json_text) == value
            assert yaml.safe_load(yaml_text) == value
            assert "<script>" not in json_response.text
            assert "<script>" not in yaml_response.text
            if index == 0:
                assert '\n  "unsafe"' in json_text
                assert "\nitems:" in yaml_text
                assert 'aria-label="Focused file"' in yaml_response.text


def test_yml_extension_uses_the_yaml_pretty_view(tmp_path: Path) -> None:
    app, project, project_path = setup_file_project(tmp_path)
    (project_path / "value.yml").write_text(
        "{items: [one, two]}\n",
        encoding="utf-8",
    )

    with TestClient(app, base_url="http://localhost") as client:
        response = client.get(
            f"/projects/{quote(project.name, safe='')}/files/view",
            params={"path": "value.yml"},
        )

    assert response.status_code == 200
    rendered = structured_pre_text(response.text, "yaml")
    assert yaml.safe_load(rendered) == {"items": ["one", "two"]}
    assert rendered != "{items: [one, two]}\n"


def test_invalid_structured_file_shows_escaped_source_and_warning(
    tmp_path: Path,
) -> None:
    app, project, project_path = setup_file_project(tmp_path)
    source = '{"unsafe":"<script>",'
    (project_path / "invalid.json").write_text(source, encoding="utf-8")

    with TestClient(app, base_url="http://localhost") as client:
        response = client.get(
            f"/projects/{quote(project.name, safe='')}/files/view",
            params={"path": "invalid.json"},
        )

    assert response.status_code == 200
    assert structured_pre_text(response.text, "json") == source
    assert "<script>" not in response.text
    assert (
        "Could not pretty-format this JSON file; showing the original text."
        in response.text
    )


def test_structured_output_limit_falls_back_to_compact_source(tmp_path: Path) -> None:
    app, project, project_path = setup_file_project(tmp_path, file_view_limit=16)
    source = '{"a":[1,2]}'
    (project_path / "compact.json").write_text(source, encoding="utf-8")

    with TestClient(app, base_url="http://localhost") as client:
        response = client.get(
            f"/projects/{quote(project.name, safe='')}/files/view",
            params={"path": "compact.json"},
        )

    assert response.status_code == 200
    assert structured_pre_text(response.text, "json") == source
    assert (
        "Pretty-formatted JSON exceeds the view limit; showing the original text."
        in response.text
    )


def test_truncated_structured_file_stays_raw_with_format_warning(
    tmp_path: Path,
) -> None:
    app, project, project_path = setup_file_project(tmp_path, file_view_limit=8)
    (project_path / "truncated.json").write_text(
        '{"items":[1,2]}',
        encoding="utf-8",
    )

    with TestClient(app, base_url="http://localhost") as client:
        response = client.get(
            f"/projects/{quote(project.name, safe='')}/files/view",
            params={"path": "truncated.json"},
        )

    assert response.status_code == 200
    assert structured_pre_text(response.text, "json") == '{"items"'
    assert "File truncated at the view limit." in response.text
    assert (
        "This JSON file is truncated; showing the original text without pretty "
        "formatting."
        in response.text
    )


def test_file_view_offers_close_and_descriptor_safe_focus(tmp_path: Path) -> None:
    app, project, project_path = setup_file_project(tmp_path)
    (project_path / "notes.md").write_text("# Focused note", encoding="utf-8")
    outside = tmp_path / "outside.md"
    outside.write_text("DO-NOT-LEAK", encoding="utf-8")

    with TestClient(app, base_url="http://localhost") as client:
        reader = client.get(
            f"/projects/{quote(project.name, safe='')}/files/view", params={"path": "notes.md"}
        )
        focused = client.get(
            f"/projects/{quote(project.name, safe='')}/files/focus", params={"path": "notes.md"}
        )
        traversal = client.get(
            f"/projects/{quote(project.name, safe='')}/files/focus",
            params={"path": "../outside.md"},
        )

    assert reader.status_code == 200
    assert (
        f'hx-get="/projects/{quote(project.name, safe='')}/files/focus?path=notes.md"'
        in reader.text
    )
    assert 'hx-target="#focus-dialog-content"' in reader.text
    assert 'hx-swap="innerHTML"' in reader.text
    assert 'data-file-reader-close' in reader.text
    assert focused.status_code == 200
    assert focused.text.count('id="file-focus"') == 1
    assert "<h1>Focused note</h1>" in focused.text
    assert 'id="file-reader"' not in focused.text
    assert 'data-file-reader-close' not in focused.text
    assert 'hx-get=' not in focused.text
    assert traversal.status_code == 422
    assert traversal.json() == {"detail": "invalid project file path"}
    assert "DO-NOT-LEAK" not in traversal.text
    assert str(outside) not in traversal.text


def test_file_view_bounds_the_descriptor_read_and_reports_display_warnings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    limit = 8
    app, project, project_path = setup_file_project(tmp_path, file_view_limit=limit)
    source = project_path / "invalid.txt"
    source.write_bytes(b"abc\xffdefghijk")
    original_read = os.read
    bytes_read = 0

    def tracking_read(descriptor: int, size: int) -> bytes:
        nonlocal bytes_read
        block = original_read(descriptor, size)
        bytes_read += len(block)
        return block

    with monkeypatch.context() as patch:
        patch.setattr("app.storage.os.read", tracking_read)
        contents = read_project_file(project_path, "invalid.txt", limit)

    assert contents.data == b"abc\xffdefg"
    assert contents.truncated is True
    assert bytes_read == limit + 1

    with TestClient(app, base_url="http://localhost") as client:
        response = client.get(
            f"/projects/{quote(project.name, safe='')}/files/view",
            params={"path": "invalid.txt"},
        )
        focused = client.get(
            f"/projects/{quote(project.name, safe='')}/files/focus",
            params={"path": "invalid.txt"},
        )

    assert response.status_code == 200
    assert "abc\ufffddefg" in response.text
    assert "File truncated at the view limit." in response.text
    assert "Invalid UTF-8 was replaced for display." in response.text
    assert focused.status_code == 200
    assert "abc\ufffddefg" in focused.text
    assert "File truncated at the view limit." in focused.text
    assert "Invalid UTF-8 was replaced for display." in focused.text
    assert 'data-file-reader-close' not in focused.text
    assert 'hx-get=' not in focused.text


def test_file_routes_reject_traversal_absolute_and_symlink_paths_without_detail(
    tmp_path: Path,
) -> None:
    app, project, project_path = setup_file_project(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.md").write_text("SECRET-CONTENT", encoding="utf-8")
    (project_path / "linked").symlink_to(outside, target_is_directory=True)
    (project_path / "leaf.md").symlink_to(outside / "secret.md")

    with TestClient(app, base_url="http://localhost") as client:
        responses = [
            client.get(
                f"/projects/{quote(project.name, safe='')}/files/view",
                params={"path": "../outside/secret.bin"},
            ),
            client.get(
                f"/projects/{quote(project.name, safe='')}/files/view",
                params={"path": "/etc/passwd"},
            ),
            client.get(f"/projects/{quote(project.name, safe='')}/files/view?path=%2e%2e%2Fsecret.md"),
            client.get(
                f"/projects/{quote(project.name, safe='')}/files/view",
                params={"path": "linked/secret.md"},
            ),
            client.get(
                f"/projects/{quote(project.name, safe='')}/files/view",
                params={"path": "leaf.md"},
            ),
        ]

    assert [response.status_code for response in responses] == [422] * len(responses)
    for response in responses:
        assert response.json() == {"detail": "invalid project file path"}
        assert "SECRET-CONTENT" not in response.text
        assert str(outside) not in response.text


def test_file_browser_rejects_a_project_root_replaced_with_a_symlink(
    tmp_path: Path,
) -> None:
    app, project, project_path = setup_file_project(tmp_path)
    outside = tmp_path / "outside-root"
    outside.mkdir()
    (outside / "secret.md").write_text("ROOT-SECRET", encoding="utf-8")
    original = tmp_path / "original-project"
    project_path.rename(original)
    project_path.symlink_to(outside, target_is_directory=True)

    with TestClient(app, base_url="http://localhost") as client:
        response = client.get(
            f"/projects/{quote(project.name, safe='')}/files/view",
            params={"path": "secret.md"},
        )

    assert response.status_code == 422
    assert response.json() == {"detail": "invalid project file path"}
    assert "ROOT-SECRET" not in response.text
    assert str(outside) not in response.text


def test_file_vanishing_between_stat_and_open_is_a_displayability_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, project_path = setup_file_project(tmp_path)
    source = project_path / "vanishing.md"
    source.write_text("temporary", encoding="utf-8")
    original_open = os.open
    removed = False

    def vanishing_open(
        path: str | bytes | Path,
        flags: int,
        mode: int = 0o777,
        *,
        dir_fd: int | None = None,
    ) -> int:
        nonlocal removed
        if path == "vanishing.md" and dir_fd is not None and not removed:
            removed = True
            source.unlink()
        return original_open(path, flags, mode, dir_fd=dir_fd)

    with monkeypatch.context() as patch:
        patch.setattr("app.storage.os.open", vanishing_open)
        with pytest.raises(ProjectFileDisplayError):
            read_project_file(project_path, "vanishing.md", 1024)


def test_directory_vanishing_between_stat_and_open_is_a_displayability_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, project_path = setup_file_project(tmp_path)
    directory = project_path / "vanishing-directory"
    directory.mkdir()
    original_open = os.open
    removed = False

    def vanishing_open(
        path: str | bytes | Path,
        flags: int,
        mode: int = 0o777,
        *,
        dir_fd: int | None = None,
    ) -> int:
        nonlocal removed
        if path == "vanishing-directory" and dir_fd is not None and not removed:
            removed = True
            directory.rmdir()
        return original_open(path, flags, mode, dir_fd=dir_fd)

    with monkeypatch.context() as patch:
        patch.setattr("app.storage.os.open", vanishing_open)
        with pytest.raises(ProjectFileDisplayError):
            list_project_directory(project_path, "vanishing-directory")


def test_valid_replacement_character_does_not_trigger_invalid_utf8_warning(
    tmp_path: Path,
) -> None:
    app, project, project_path = setup_file_project(tmp_path)
    (project_path / "valid.txt").write_text("legitimate \ufffd character", encoding="utf-8")

    with TestClient(app, base_url="http://localhost") as client:
        response = client.get(
            f"/projects/{quote(project.name, safe='')}/files/view",
            params={"path": "valid.txt"},
        )

    assert response.status_code == 200
    assert "legitimate \ufffd character" in response.text
    assert "Invalid UTF-8 was replaced for display." not in response.text


def test_descriptor_walk_rejects_parent_and_final_leaf_symlink_swaps(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, project_path = setup_file_project(tmp_path)
    outside = tmp_path / "race-outside"
    outside.mkdir()
    (outside / "secret.md").write_text("RACE-SECRET", encoding="utf-8")

    parent = project_path / "parent"
    parent.mkdir()
    (parent / "source.md").write_text("inside", encoding="utf-8")
    original_open = os.open
    swapped_parent = False

    def parent_swapping_open(
        path: str | bytes | Path,
        flags: int,
        mode: int = 0o777,
        *,
        dir_fd: int | None = None,
    ) -> int:
        nonlocal swapped_parent
        if path == "parent" and dir_fd is not None and not swapped_parent:
            swapped_parent = True
            parent.rename(project_path / "parent-original")
            parent.symlink_to(outside, target_is_directory=True)
        return original_open(path, flags, mode, dir_fd=dir_fd)

    with monkeypatch.context() as patch:
        patch.setattr("app.storage.os.open", parent_swapping_open)
        with pytest.raises(ProjectFileSecurityError):
            read_project_file(project_path, "parent/source.md", 1024)

    leaf = project_path / "leaf-race.md"
    leaf.write_text("inside", encoding="utf-8")
    swapped_leaf = False

    def leaf_swapping_open(
        path: str | bytes | Path,
        flags: int,
        mode: int = 0o777,
        *,
        dir_fd: int | None = None,
    ) -> int:
        nonlocal swapped_leaf
        if path == "leaf-race.md" and dir_fd is not None and not swapped_leaf:
            swapped_leaf = True
            leaf.rename(project_path / "leaf-original.md")
            leaf.symlink_to(outside / "secret.md")
        return original_open(path, flags, mode, dir_fd=dir_fd)

    with monkeypatch.context() as patch:
        patch.setattr("app.storage.os.open", leaf_swapping_open)
        with pytest.raises(ProjectFileSecurityError):
            read_project_file(project_path, "leaf-race.md", 1024)


def test_file_browser_encodes_names_and_marks_symlinks_and_fifos_nonopenable(
    tmp_path: Path,
) -> None:
    app, project, project_path = setup_file_project(tmp_path)
    special = project_path / "notes #1.md"
    special.write_text("encoded path", encoding="utf-8")
    (project_path / "linked.md").symlink_to(special)
    fifo = project_path / "events.log"
    os.mkfifo(fifo)

    with TestClient(app, base_url="http://localhost") as client:
        listing = client.get(f"/projects/{quote(project.name, safe='')}/files")
        opened = client.get(
            f"/projects/{quote(project.name, safe='')}/files/view",
            params={"path": special.name},
        )
        metadata = client.get(
            f"/projects/{quote(project.name, safe='')}/files",
            params={"path": ".delibra"},
        )

    assert listing.status_code == 200
    assert "path=notes+%231.md" in listing.text
    assert re.search(r'<span aria-disabled="true">linked\.md</span>', listing.text)
    assert re.search(r'<span aria-disabled="true">events\.log</span>', listing.text)
    assert opened.status_code == 200
    assert "encoded path" in opened.text
    assert (
        f'hx-get="/projects/{quote(project.name, safe='')}/files/focus?path=notes+%231.md"'
        in opened.text
    )
    assert metadata.status_code == 200
    assert "manifest.json" in metadata.text


def test_displayability_failures_are_scoped_http_200_fragments_and_routes_are_get_only(
    tmp_path: Path,
) -> None:
    app, project, project_path = setup_file_project(tmp_path)
    (project_path / "archive.bin").write_bytes(b"unsupported")
    (project_path / "binary.txt").write_bytes(b"text\x00binary")
    fifo = project_path / "blocked.log"
    os.mkfifo(fifo)
    unreadable_path = project_path / "unreadable.txt"
    unreadable_path.write_text("hidden", encoding="utf-8")
    unreadable_path.chmod(0)

    try:
        with TestClient(app, base_url="http://localhost") as client:
            unsupported = client.get(
                f"/projects/{quote(project.name, safe='')}/files/view",
                params={"path": "archive.bin"},
            )
            binary = client.get(
                f"/projects/{quote(project.name, safe='')}/files/view",
                params={"path": "binary.txt"},
            )
            focused_binary = client.get(
                f"/projects/{quote(project.name, safe='')}/files/focus",
                params={"path": "binary.txt"},
            )
            non_regular = client.get(
                f"/projects/{quote(project.name, safe='')}/files/view",
                params={"path": "blocked.log"},
            )
            unreadable = client.get(
                f"/projects/{quote(project.name, safe='')}/files/view",
                params={"path": "unreadable.txt"},
            )
            missing_listing = client.get(
                f"/projects/{quote(project.name, safe='')}/files",
                params={"path": "missing-directory"},
            )
            listing_markup = client.get(f"/projects/{quote(project.name, safe='')}/files")
            post_listing = client.post(f"/projects/{quote(project.name, safe='')}/files")
            post_view = client.post(f"/projects/{quote(project.name, safe='')}/files/view")
            post_focus = client.post(
                f"/projects/{quote(project.name, safe='')}/files/focus",
                params={"path": "notes.md"},
            )
    finally:
        unreadable_path.chmod(0o600)

    for response in (unsupported, binary, non_regular, unreadable):
        assert response.status_code == 200
        assert 'class="file-error" role="status"' in response.text
        assert 'id="chat-errors"' not in response.text
        assert 'data-file-reader-close' in response.text
        assert '/files/focus?' not in response.text
    assert focused_binary.status_code == 200
    assert 'class="file-error" role="status"' in focused_binary.text
    assert "Binary files cannot be displayed." in focused_binary.text
    assert 'data-file-reader-close' not in focused_binary.text
    assert 'hx-get=' not in focused_binary.text
    assert missing_listing.status_code == 200
    assert 'id="file-browser-list"' in missing_listing.text
    assert 'class="file-error" role="status"' in missing_listing.text
    assert 'hx-get=' in listing_markup.text
    assert 'hx-target="#file-reader"' in listing_markup.text
    assert post_listing.status_code == 405
    assert post_view.status_code == 405
    assert post_focus.status_code == 405


def test_links_in_a_viewed_file_open_files_beside_it(tmp_path: Path) -> None:
    app, project, project_path = setup_file_project(tmp_path, project_name="tu-vi")
    (project_path / ".plans" / "sub").mkdir(parents=True)
    (project_path / ".plans" / "plan.md").write_text("[01](sub/target.md)\n", encoding="utf-8")
    (project_path / ".plans" / "sub" / "target.md").write_text("# Target\n", encoding="utf-8")
    (project_path / "README.md").write_text("[plan](.plans/plan.md)\n", encoding="utf-8")
    prefix = f"/projects/{quote(project.name, safe='')}"

    with TestClient(app, base_url="http://localhost") as client:
        reader = client.get(f"{prefix}/files/view", params={"path": ".plans/plan.md"}).text
        focused = client.get(f"{prefix}/files/focus", params={"path": ".plans/plan.md"}).text
        target = client.get(f"{prefix}/files/view", params={"path": ".plans/sub/target.md"})
        root = client.get(f"{prefix}/files/view", params={"path": "README.md"}).text

    target_query = "path=.plans%2Fsub%2Ftarget.md"
    assert f'<a href="{prefix}/files/view?{target_query}" hx-get="{prefix}/files/view?{target_query}" hx-target="#file-reader"' in reader
    assert f'<a href="{prefix}/files/focus?{target_query}" hx-get="{prefix}/files/focus?{target_query}" hx-target="#focus-dialog-content"' in focused
    assert target.status_code == 200
    assert "<h1>Target</h1>" in target.text
    # A file at the project root resolves from the root.
    assert f'hx-get="{prefix}/files/view?path=.plans%2Fplan.md"' in root


def test_file_view_scroll_javascript_contract_runs_under_node() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node unavailable; file view scroll unit test not run")
    result = subprocess.run(
        [node, "--test", "tests/js/test_file_view_scroll.js"],
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def _png_bytes(size=(8, 4)) -> bytes:
    from io import BytesIO
    from PIL import Image
    buffer = BytesIO()
    Image.new("RGB", size, (1, 2, 3)).save(buffer, format="PNG")
    return buffer.getvalue()


def test_image_route_serves_png_with_safe_headers(tmp_path: Path) -> None:
    app, project, project_path = setup_file_project(tmp_path)
    data = _png_bytes()
    (project_path / "a.png").write_bytes(data)
    with TestClient(app, base_url="http://localhost") as client:
        response = client.get(f"/projects/{project.name}/files/image", params={"path": "a.png"})
        assert response.status_code == 200 and response.content == data
        assert response.headers["content-type"] == "image/png"
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["content-security-policy"].startswith("sandbox;")
        again = client.get(f"/projects/{project.name}/files/image", params={"path": "a.png"},
                           headers={"If-None-Match": response.headers["etag"]})
        assert again.status_code == 304


def test_an_image_waiting_for_a_document_is_answered_503_at_once(tmp_path: Path) -> None:
    """U4 decision 2026-12-17: the page reloads it after the conversion (app.js); the server
    holds no request open while a document converts."""
    from app.image_view import DOCUMENTS_BUSY, ImageWaiting

    app, project, project_path = setup_file_project(tmp_path)
    (project_path / "a.tiff").write_bytes(b"II*\0" + b"0" * 64)

    async def serve(*_args, **_kwargs):
        raise ImageWaiting(DOCUMENTS_BUSY)

    with TestClient(app, base_url="http://localhost") as client:
        app.state.image_service.serve = serve
        response = client.get(f"/projects/{project.name}/files/image", params={"path": "a.tiff"})
    assert (response.status_code, response.text) == (503, DOCUMENTS_BUSY)
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["cache-control"] == "no-store"


def test_image_route_refuses_with_a_sentence(tmp_path: Path) -> None:
    app, project, project_path = setup_file_project(tmp_path)
    (project_path / "fake.png").write_bytes(b"not a png")
    (project_path / "real.png").write_bytes(_png_bytes())
    (project_path / "link.png").symlink_to(project_path / "real.png")
    with TestClient(app, base_url="http://localhost") as client:
        fake = client.get(f"/projects/{project.name}/files/image", params={"path": "fake.png"})
        assert fake.status_code == 422 and fake.text == "This file is not a valid PNG image."
        link = client.get(f"/projects/{project.name}/files/image", params={"path": "link.png"})
        assert link.status_code == 422
        missing = client.get(f"/projects/{project.name}/files/image", params={"path": "none.png"})
        assert missing.status_code == 404


def test_reader_and_focus_show_an_image_figure(tmp_path: Path) -> None:
    app, project, project_path = setup_file_project(tmp_path)
    (project_path / "figures").mkdir()
    (project_path / "figures" / "a.png").write_bytes(_png_bytes())
    (project_path / "fake.png").write_bytes(b"nope")
    with TestClient(app, base_url="http://localhost") as client:
        for endpoint in ("view", "focus"):
            page = client.get(f"/projects/{project.name}/files/{endpoint}", params={"path": "figures/a.png"})
            assert '<figure class="image-view">' in page.text
            assert "files/image?path=figures%2Fa.png&amp;variant=preview" in page.text
            assert "files/image?path=figures%2Fa.png&amp;variant=full" in page.text
        bad = client.get(f"/projects/{project.name}/files/view", params={"path": "fake.png"})
        assert "This file is not a valid PNG image." in bad.text and "<figure" not in bad.text


@pytest.mark.asyncio
async def test_a_client_that_disconnects_mid_image_releases_the_file(tmp_path: Path) -> None:
    """Pre-mortem 2: the open file must close when the client goes away, not at the next
    garbage collection (seen on a live server: 13 descriptors left after 30 disconnects)."""

    import asyncio
    from io import BytesIO
    from PIL import Image

    app, project, project_path = setup_file_project(tmp_path)
    buffer = BytesIO()
    Image.frombytes("RGB", (700, 700), random.Random(1).randbytes(700 * 700 * 3)).save(buffer, format="PNG")
    assert len(buffer.getvalue()) > 1024 * 1024  # more than one streamed chunk
    (project_path / "noise.png").write_bytes(buffer.getvalue())
    gone = asyncio.Event()

    async def receive() -> dict[str, object]:
        await gone.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict[str, object]) -> None:
        if message["type"] == "http.response.body":
            gone.set()
            await asyncio.sleep(3600)  # the client stopped reading

    scope = {
        "type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"}, "http_version": "1.1",
        "method": "GET", "scheme": "http", "path": f"/projects/{project.name}/files/image",
        "raw_path": f"/projects/{project.name}/files/image".encode(), "root_path": "",
        "query_string": b"path=noise.png&variant=full", "headers": [(b"host", b"localhost")],
        "client": ("127.0.0.1", 50000), "server": ("localhost", 80),
    }
    image = (project_path / "noise.png").stat()

    def open_on_image() -> list[int]:
        found = []
        for name in os.listdir("/dev/fd"):
            try:
                info = os.fstat(int(name))
            except OSError:
                continue  # closed meanwhile, or the listing's own descriptor
            if (info.st_dev, info.st_ino) == (image.st_dev, image.st_ino):
                found.append(int(name))
        return found

    async with app.router.lifespan_context(app):
        await asyncio.wait_for(app(scope, receive, send), 10)
        assert open_on_image() == []


HOSTILE_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" width="4" height="4">'
    '<script>alert(1)</script><a xlink:href="https://example.com/"><rect width="4" height="4"/></a></svg>'
)
PAGE_REQUESTS = (
    {"Sec-Fetch-Dest": "document", "Accept": "*/*"},
    {"Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"},  # no Sec-Fetch-* (http LAN)
)
IMAGE_REQUESTS = (
    {"Sec-Fetch-Dest": "image", "Accept": "text/html"},
    {"Accept": "image/avif,image/webp,image/apng,image/svg+xml,image/*,*/*;q=0.8"},
    {},
)


def test_an_svg_opened_as_a_page_gets_a_sandboxed_image_wrapper(tmp_path: Path) -> None:
    """Amendment A6: a click on a link inside an SVG shown as a page navigates (CSP sandbox
    allows self-navigation), so a page request gets <img>, where SVG links and scripts are inert."""

    app, project, project_path = setup_file_project(tmp_path)
    name = 'x"><b>.svg'
    (project_path / name).write_text(HOSTILE_SVG)
    url = f"/projects/{project.name}/files/image"
    params = {"path": name, "variant": "full"}
    with TestClient(app, base_url="http://localhost") as client:
        raw = client.get(url, params=params, headers=IMAGE_REQUESTS[0])
        for headers in PAGE_REQUESTS:
            page = client.get(url, params=params, headers=headers)
            assert page.status_code == 200 and page.headers["content-type"].startswith("text/html")
            # allow-same-origin keeps the page's own <img> same-origin (round 2, R2-1); never allow-scripts.
            assert page.headers["content-security-policy"] == (
                "sandbox allow-same-origin; default-src 'none'; img-src 'self'; style-src 'unsafe-inline'"
            )
            assert page.headers["x-content-type-options"] == "nosniff"
            assert page.headers["vary"] == "Sec-Fetch-Dest, Accept"
            assert page.headers["etag"] != raw.headers["etag"]
            body = page.text
            assert "<script" not in body and "<svg" not in body and '"><b>' not in body
            src = f"/projects/{project.name}/files/image?path=x%22%3E%3Cb%3E.svg&amp;variant=full"
            assert f'<img src="{src}"' in body
            # A 304 answers only the same representation: the raw ETag never revalidates the page.
            stale = client.get(url, params=params, headers={**headers, "If-None-Match": raw.headers["etag"]})
            assert stale.status_code == 200 and stale.text == body
            fresh = client.get(url, params=params, headers={**headers, "If-None-Match": page.headers["etag"]})
            assert fresh.status_code == 304


def test_an_svg_fetched_as_an_image_stays_raw(tmp_path: Path) -> None:
    app, project, project_path = setup_file_project(tmp_path)
    (project_path / "a.svg").write_text(HOSTILE_SVG)
    with TestClient(app, base_url="http://localhost") as client:
        for headers in IMAGE_REQUESTS:
            raw = client.get(f"/projects/{project.name}/files/image", params={"path": "a.svg"}, headers=headers)
            assert raw.status_code == 200 and raw.headers["content-type"] == "image/svg+xml"
            assert raw.text == HOSTILE_SVG
            assert raw.headers["content-security-policy"].startswith("sandbox;")
            assert raw.headers["vary"] == "Sec-Fetch-Dest, Accept"
        page = client.get(f"/projects/{project.name}/files/image", params={"path": "a.svg"},
                          headers=PAGE_REQUESTS[0])
        assert page.headers["etag"] != raw.headers["etag"]


def test_every_image_response_is_same_origin_only(tmp_path: Path) -> None:
    """Review round 1 (S1): another site can neither embed nor read a project image."""

    app, project, project_path = setup_file_project(tmp_path)
    (project_path / "a.png").write_bytes(_png_bytes())
    (project_path / "fake.png").write_bytes(b"nope")
    (project_path / "a.svg").write_text(HOSTILE_SVG)
    url = f"/projects/{project.name}/files/image"
    corp = "cross-origin-resource-policy"
    with TestClient(app, base_url="http://localhost") as client:
        for site in ("cross-site", "same-site"):
            refused = client.get(url, params={"path": "a.png"}, headers={"Sec-Fetch-Site": site})
            assert refused.status_code == 403 and refused.headers[corp] == "same-origin"
        for headers in ({"Sec-Fetch-Site": "same-origin"}, {"Sec-Fetch-Site": "none"}, {}):
            ok = client.get(url, params={"path": "a.png"}, headers=headers)
            assert ok.status_code == 200 and ok.headers[corp] == "same-origin"
        revalidated = client.get(url, params={"path": "a.png"}, headers={"If-None-Match": ok.headers["etag"]})
        assert revalidated.status_code == 304 and revalidated.headers[corp] == "same-origin"
        page = client.get(url, params={"path": "a.svg"}, headers=PAGE_REQUESTS[0])
        assert page.headers["content-type"].startswith("text/html") and page.headers[corp] == "same-origin"
        for path, status in (("fake.png", 422), ("../a.png", 422), ("none.png", 404)):
            failed = client.get(url, params={"path": path})
            assert failed.status_code == status and failed.headers[corp] == "same-origin"


def test_a_full_disk_never_fails_an_image_view_or_shows_a_path(tmp_path: Path, monkeypatch) -> None:
    """Review round 2 (R2S-2): with the cache unwritable, the reader still shows the image
    and the image route still serves it, uncached; no response carries a server path."""

    import sys
    from app import image_view
    from tests.test_image_view import JPEG, _fake_sips, full_disk_for_storage

    app, project, project_path = setup_file_project(tmp_path)
    (project_path / "a.tiff").write_bytes(b"II*\0" + b"0" * 64)
    monkeypatch.setattr(image_view.doc_convert, "run_sips", _fake_sips())
    with TestClient(app, base_url="http://localhost") as client:
        app.state.image_service.sandbox = sys.executable  # any existing file: conversions allowed
        app.state.image_service.backend = "sips"
        full_disk_for_storage(monkeypatch)
        for endpoint in ("view", "focus"):
            page = client.get(f"/projects/{project.name}/files/{endpoint}", params={"path": "a.tiff"})
            assert page.status_code == 200 and '<figure class="image-view">' in page.text
            assert str(tmp_path) not in page.text
        image = client.get(f"/projects/{project.name}/files/image", params={"path": "a.tiff"})
        assert image.status_code == 200 and image.content == JPEG
        assert image.headers["cross-origin-resource-policy"] == "same-origin"


def test_reader_and_focus_refuse_other_sites(tmp_path: Path) -> None:
    """Review round 2: another site's <iframe> or <img> must not make the reader run sips
    (or read a file) at all; Delibra's own htmx loads and typed addresses still work."""

    app, project, project_path = setup_file_project(tmp_path)
    (project_path / "a.png").write_bytes(_png_bytes())
    (project_path / "notes.md").write_text("# Notes\n")
    with TestClient(app, base_url="http://localhost") as client:
        for endpoint in ("view", "focus"):
            url = f"/projects/{project.name}/files/{endpoint}"
            for path in ("a.png", "notes.md"):
                for site in ("cross-site", "same-site"):
                    refused = client.get(url, params={"path": path}, headers={"Sec-Fetch-Site": site})
                    assert refused.status_code == 403, (endpoint, path, site)
                for headers in ({"Sec-Fetch-Site": "same-origin", "HX-Request": "true"},
                                {"Sec-Fetch-Site": "none"}, {}):
                    assert client.get(url, params={"path": path}, headers=headers).status_code == 200


# File-panel download (2026-12-09): documents only, whole original bytes, attachment.


def _download(client, project, path: str, **kwargs):
    return client.get(f"/projects/{quote(project.name, safe='')}/files/download", params={"path": path}, **kwargs)


def test_a_document_downloads_whole_as_an_attachment(tmp_path: Path) -> None:
    app, project, project_path = setup_file_project(tmp_path, file_view_limit=1024)
    body = ("# Report\n" + "x" * 5000).encode()  # past the view limit
    (project_path / "docs").mkdir()
    (project_path / "docs" / "report.md").write_bytes(body)
    pdf = b"%PDF-1.7\n" + bytes(range(256)) * 40
    (project_path / "paper.pdf").write_bytes(pdf)

    with TestClient(app, base_url="http://localhost") as client:
        markdown = _download(client, project, "docs/report.md")
        document = _download(client, project, "paper.pdf")

    assert markdown.status_code == 200 and markdown.content == body
    assert markdown.headers["content-disposition"] == 'attachment; filename="report.md"'
    assert document.status_code == 200 and document.content == pdf
    for response in (markdown, document):
        assert response.headers["content-type"] == "application/octet-stream"
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["cross-origin-resource-policy"] == "same-origin"
        assert response.headers["content-security-policy"].startswith("sandbox")


@pytest.mark.parametrize("name", ["Báo cáo.docx", 'Lead "QA"; x.xlsx'])
def test_a_download_name_cannot_break_the_header(tmp_path: Path, name: str) -> None:
    app, project, project_path = setup_file_project(tmp_path)
    (project_path / name).write_bytes(b"PK\x03\x04")

    with TestClient(app, base_url="http://localhost") as client:
        response = _download(client, project, name)

    disposition = response.headers["content-disposition"]
    ascii_part = re.fullmatch(r'attachment; filename="([A-Za-z0-9._-]+)"; filename\*=UTF-8\'\'(\S+)', disposition)
    assert response.status_code == 200 and ascii_part is not None, disposition
    assert ascii_part[1].endswith(Path(name).suffix)
    assert unquote(ascii_part[2]) == name


@pytest.mark.parametrize("name", [".env", "id_rsa", "server.pem", "archive.zip", "run.sh", "Makefile"])
def test_files_that_are_not_documents_are_not_downloadable(tmp_path: Path, name: str) -> None:
    app, project, project_path = setup_file_project(tmp_path)
    (project_path / name).write_text("SECRET-VALUE", encoding="utf-8")

    with TestClient(app, base_url="http://localhost") as client:
        response = _download(client, project, name)
        reader = client.get(f"/projects/{quote(project.name, safe='')}/files/view", params={"path": name})

    assert response.status_code == 404 and "SECRET-VALUE" not in response.text
    assert response.json() == {"detail": "This file type cannot be downloaded."}
    assert "files/download" not in reader.text


def test_download_follows_the_readers_path_rules(tmp_path: Path) -> None:
    app, project, project_path = setup_file_project(tmp_path)
    outside = tmp_path / "outside.md"
    outside.write_text("DO-NOT-LEAK", encoding="utf-8")
    (project_path / "link.md").symlink_to(outside)
    (project_path / "folder.md").mkdir()

    with TestClient(app, base_url="http://localhost") as client:
        traversal = _download(client, project, "../outside.md")
        absolute = _download(client, project, str(outside))
        link = _download(client, project, "link.md")
        missing = _download(client, project, "missing.md")
        folder = _download(client, project, "folder.md")

    assert (traversal.status_code, absolute.status_code, link.status_code) == (422, 422, 422)
    assert (missing.status_code, folder.status_code) == (404, 404)
    for response in (traversal, absolute, link, missing, folder):
        assert "DO-NOT-LEAK" not in response.text


def test_download_refuses_other_sites(tmp_path: Path) -> None:
    app, project, project_path = setup_file_project(tmp_path)
    (project_path / "notes.md").write_text("# Notes\n")
    with TestClient(app, base_url="http://localhost") as client:
        for site in ("cross-site", "same-site"):
            assert _download(client, project, "notes.md", headers={"Sec-Fetch-Site": site}).status_code == 403
        for site in ("same-origin", "none"):
            assert _download(client, project, "notes.md", headers={"Sec-Fetch-Site": site}).status_code == 200


def test_reader_and_focus_offer_download_for_documents(tmp_path: Path) -> None:
    app, project, project_path = setup_file_project(tmp_path)
    (project_path / "notes.md").write_text("# Notes\n")
    (project_path / "paper.pdf").write_bytes(b"%PDF-1.7\n")
    (project_path / "a.png").write_bytes(_png_bytes())
    prefix = f"/projects/{quote(project.name, safe='')}/files"

    with TestClient(app, base_url="http://localhost") as client:
        pages = {
            (endpoint, path): client.get(f"{prefix}/{endpoint}", params={"path": path}).text
            for endpoint in ("view", "focus") for path in ("notes.md", "a.png")
        }
        pdf_reader = client.get(f"{prefix}/view", params={"path": "paper.pdf"}).text

    for (endpoint, path), page in pages.items():
        link = f'href="{prefix}/download?path={quote(path, safe="")}"'
        assert link in page and "download>Download</a>" in page, (endpoint, path)
    # A PDF cannot be shown, but it can be downloaded.
    assert "This file type cannot be displayed." in pdf_reader
    assert f'href="{prefix}/download?path=paper.pdf"' in pdf_reader


def _open_descriptors() -> int:
    return len(os.listdir("/dev/fd"))


@pytest.mark.parametrize("name", ["x.c\u017fv", "x.t\u017fv", "x.\u017fvg", "x.mar\u212adown"])  # ſ and the Kelvin sign casefold to ASCII
def test_a_lookalike_extension_is_not_downloadable_and_leaks_nothing(tmp_path: Path, name: str) -> None:
    # Review round 1, S1: the allowlist matched these, then the header failed
    # to encode and the open descriptor leaked on every request.
    app, project, project_path = setup_file_project(tmp_path)
    (project_path / name).write_text("data", encoding="utf-8")

    with TestClient(app, base_url="http://localhost") as client:
        _download(client, project, name)
        before = _open_descriptors()
        responses = [_download(client, project, name) for _ in range(20)]
        after = _open_descriptors()
        reader = client.get(f"/projects/{quote(project.name, safe='')}/files/view", params={"path": name})

    assert {response.status_code for response in responses} == {404}
    assert after - before < 5
    assert "files/download" not in reader.text


@pytest.mark.parametrize(
    ("name", "ascii_filename"),
    [("Đề cương.docx", "De_cuong.docx"), ("line\nbreak.pdf", "line_break.pdf"), ("con.md", "con_.md")],
)
def test_download_names_are_portable_ascii(tmp_path: Path, name: str, ascii_filename: str) -> None:
    app, project, project_path = setup_file_project(tmp_path)
    (project_path / name).write_bytes(b"doc")

    with TestClient(app, base_url="http://localhost") as client:
        response = _download(client, project, name)

    assert response.status_code == 200
    assert response.headers["content-disposition"] == (
        f'attachment; filename="{ascii_filename}"; filename*=UTF-8\'\'{quote(name, safe="")}'
    )


def test_a_document_the_panel_cannot_open_gets_no_download_link(tmp_path: Path) -> None:
    # Review round 1, F2: a missing or symlinked PDF offered a link that failed.
    app, project, project_path = setup_file_project(tmp_path)
    outside = tmp_path / "outside.pdf"
    outside.write_bytes(b"%PDF")
    (project_path / "link.pdf").symlink_to(outside)

    with TestClient(app, base_url="http://localhost") as client:
        for path in ("missing.pdf", "link.pdf"):
            page = client.get(f"/projects/{quote(project.name, safe='')}/files/view", params={"path": path})
            assert "files/download" not in page.text, path


def test_a_failing_response_setup_closes_the_descriptor(tmp_path: Path, monkeypatch) -> None:
    from app.routes import files

    app, project, project_path = setup_file_project(tmp_path)
    (project_path / "notes.md").write_text("# Notes\n")

    def broken_init(self, *args, **kwargs):
        raise RuntimeError("headers refused")

    with TestClient(app, base_url="http://localhost", raise_server_exceptions=False) as client:
        assert _download(client, project, "notes.md").status_code == 200
        before = _open_descriptors()
        monkeypatch.setattr(files.StreamingResponse, "__init__", broken_init)
        responses = [_download(client, project, "notes.md") for _ in range(20)]
        after = _open_descriptors()

    assert {response.status_code for response in responses} == {500}
    assert after - before < 5


def test_viewing_a_file_that_cannot_be_downloaded_never_opens_it(tmp_path: Path, monkeypatch) -> None:
    # Review round 2, F1: only a possible Download link is worth an open.
    from app.routes import files

    app, project, project_path = setup_file_project(tmp_path)
    (project_path / "secret.pem").write_text("KEY")
    opened: list[str] = []
    monkeypatch.setattr(files, "open_project_file", lambda root, path: opened.append(path))
    with TestClient(app, base_url="http://localhost") as client:
        client.get(f"/projects/{quote(project.name, safe='')}/files/view", params={"path": "secret.pem"})

    assert opened == []


def test_manual_file_action_only_local(tmp_path, monkeypatch):
    app, project, root = setup_file_project(tmp_path)
    (root / "report.docx").write_bytes(b"docx")
    (root / "sub").mkdir()
    with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 5000)) as client:
        path = "/projects/Files/files"
        assert client.get(path).text.count("data-manual-convert") == 1
        remote = TestClient(app, base_url="http://localhost", client=("192.0.2.1", 5000))
        assert "data-manual-convert" not in remote.get(path).text
        monkeypatch.setattr("app.routes.files.converter_refusal", lambda: "missing")
        assert "data-manual-convert" not in client.get(path).text
