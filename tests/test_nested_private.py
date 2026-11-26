"""R3-S2-4 (b): a nested .git or .delibra that appears during a code-execution
turn, anywhere the turn could write, is renamed aside with a turn warning."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from app.nested_private import quarantine_new_entries, scan_private_entries


@pytest.fixture
def tree(tmp_path: Path) -> dict[str, Path]:
    project = tmp_path / "project"
    figures = project / "figures"
    workspace = project / ".delibra" / "sessions" / "A" / "workspace"
    for path in (figures, workspace, project / ".git"):
        path.mkdir(parents=True)
    return {"project": project, "figures": figures, "workspace": workspace}


def turn(tree: dict[str, Path], plant, **caps):
    roots = (tree["figures"], tree["workspace"])
    excluded = (tree["project"] / ".git", tree["project"] / ".delibra")
    before = scan_private_entries(roots, excluded, **caps)
    plant()
    return quarantine_new_entries(before, roots, excluded, tree["project"], stamp="20261126T120000Z", **caps)


def test_a_nested_git_and_delibra_planted_during_a_turn_are_quarantined(tree) -> None:
    def plant() -> None:
        (tree["figures"] / "repo" / ".git" / "hooks").mkdir(parents=True)
        (tree["figures"] / "repo" / ".git" / "hooks" / "pre-commit").write_text("hook\n")
        (tree["workspace"] / "x" / ".delibra").mkdir(parents=True)

    warnings = turn(tree, plant)

    repo = tree["figures"] / "repo"
    assert not (repo / ".git").exists()
    assert (repo / ".git.quarantined-20261126T120000Z" / "hooks" / "pre-commit").read_text() == "hook\n"
    assert not (tree["workspace"] / "x" / ".delibra").exists()
    assert (tree["workspace"] / "x" / ".delibra.quarantined-20261126T120000Z").is_dir()
    assert any("figures/repo/.git" in item and "quarantined" in item for item in warnings), warnings
    assert any("x/.delibra" in item for item in warnings), warnings


def test_any_letter_case_files_and_symlinks_count_and_links_are_not_followed(tree, tmp_path) -> None:
    target = tmp_path / "elsewhere"
    target.mkdir()
    (target / "keep.txt").write_text("mine\n")

    def plant() -> None:
        (tree["figures"] / "a").mkdir()
        (tree["figures"] / "a" / ".GIT").write_text("gitdir: /somewhere\n")
        (tree["figures"] / "b").mkdir()
        (tree["figures"] / "b" / ".git").symlink_to(target)
        (tree["figures"] / "c").mkdir()
        (tree["figures"] / "c" / ".DeLiBrA").mkdir()

    warnings = turn(tree, plant)

    assert (tree["figures"] / "a" / ".GIT.quarantined-20261126T120000Z").is_file()
    moved_link = tree["figures"] / "b" / ".git.quarantined-20261126T120000Z"
    assert moved_link.is_symlink() and os.readlink(moved_link) == str(target)
    assert (target / "keep.txt").read_text() == "mine\n"  # the link's target is untouched
    assert (tree["figures"] / "c" / ".DeLiBrA.quarantined-20261126T120000Z").is_dir()
    assert len(warnings) == 3


def test_nested_repositories_present_before_the_turn_are_left_alone(tree) -> None:
    submodule = tree["figures"] / "lib"
    submodule.mkdir()
    (submodule / ".git").write_text("gitdir: ../../.git/modules/lib\n")
    (tree["figures"] / "old" / ".git").mkdir(parents=True)

    def plant() -> None:
        # Moving a repository that was already inside the root adds no new one.
        (tree["figures"] / "old").rename(tree["figures"] / "renamed")

    assert turn(tree, plant) == []
    assert (submodule / ".git").read_text() == "gitdir: ../../.git/modules/lib\n"
    assert (tree["figures"] / "renamed" / ".git").is_dir()


def test_the_projects_own_git_and_delibra_are_excluded(tree) -> None:
    roots = (tree["project"],)
    excluded = (tree["project"] / ".git", tree["project"] / ".delibra")
    before = scan_private_entries(roots, excluded)
    (tree["project"] / ".delibra" / "sessions" / "A" / "workspace" / "w" / ".git").mkdir(parents=True)

    # A build turn's root is the project: its own folders are never scanned or renamed.
    assert quarantine_new_entries(before, roots, excluded, tree["project"], stamp="s") == []
    assert (tree["project"] / ".git").is_dir() and (tree["project"] / ".delibra").is_dir()


def test_a_capped_scan_warns_and_never_renames_what_it_could_not_compare(tree) -> None:
    for index in range(20):
        (tree["figures"] / f"f{index:02d}").write_text("x")

    def plant() -> None:
        (tree["figures"] / "zz" / ".git").mkdir(parents=True)

    warnings = turn(tree, plant, max_entries=5)

    assert (tree["figures"] / "zz" / ".git").is_dir()  # not compared, so never renamed
    assert any("stopped after 5 entries" in item and "figures" in item for item in warnings), warnings


def test_a_name_already_taken_gets_a_numbered_quarantine(tree) -> None:
    (tree["figures"] / "r").mkdir()
    (tree["figures"] / "r" / ".git.quarantined-20261126T120000Z").mkdir()

    def plant() -> None:
        (tree["figures"] / "r" / ".git").mkdir()

    turn(tree, plant)

    assert (tree["figures"] / "r" / ".git.quarantined-20261126T120000Z-2").is_dir()
    assert not (tree["figures"] / "r" / ".git").exists()


def test_a_root_that_vanished_or_became_a_link_is_skipped(tree, tmp_path) -> None:
    roots = (tree["figures"],)
    before = scan_private_entries(roots, ())
    tree["figures"].rename(tmp_path / "gone")
    (tmp_path / "gone" / "n" / ".git").mkdir(parents=True)
    tree["figures"].symlink_to(tmp_path / "gone")

    warnings = quarantine_new_entries(before, roots, (), tree["project"], stamp="s")

    assert (tmp_path / "gone" / "n" / ".git").is_dir()  # never followed through the link
    assert len(warnings) == 1 and "not checked" in warnings[0] and "figures" in warnings[0]


def test_a_build_turn_watches_the_whole_project_and_a_code_turn_its_roots(tree) -> None:
    from types import SimpleNamespace

    from app.nested_private import PrivateWatch

    build = PrivateWatch.start(SimpleNamespace(project_root=tree["project"], scope="project", write_dirs=()),
                               tree["workspace"])
    code = PrivateWatch.start(SimpleNamespace(project_root=tree["project"], scope="workspace",
                                              write_dirs=(tree["figures"],)), tree["workspace"])
    (tree["project"] / "docs" / ".git").mkdir(parents=True)

    assert build.roots == (tree["project"],)
    assert code.roots == (tree["figures"], tree["workspace"])
    [warning] = build.finish()
    assert "docs/.git" in warning and not (tree["project"] / "docs" / ".git").exists()
    assert code.finish() == []  # docs is not one of the code turn's roots
