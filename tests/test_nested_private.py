"""R3-S2-4 (b): a nested .git or .delibra that appears during a code-execution
turn, anywhere the turn could write, is renamed aside with a turn warning."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from app.nested_private import PrivateWatch, quarantine_new_entries, scan_private_entries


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


def test_scan_and_quarantine_through_a_search_only_ancestor(tmp_path: Path) -> None:
    ancestor = tmp_path / "shared"
    project = ancestor / "project"
    project.mkdir(parents=True)
    existing = project / ".git"
    existing.mkdir()
    original_mode = ancestor.stat().st_mode
    ancestor.chmod(0o111)
    try:
        before = scan_private_entries((project,), ())
        assert before.roots[project].incomplete is None
        assert set(before.roots[project].found) == {existing}
        (project / ".delibra").mkdir()
        warnings = quarantine_new_entries(before, (project,), (), project, stamp="test")
        assert len(warnings) == 1
        assert (project / ".delibra.quarantined-test").is_dir()
        assert existing.is_dir()
    finally:
        ancestor.chmod(original_mode)


def test_each_added_link_is_quarantined_and_moved_original_is_preserved(tree) -> None:
    figures = tree["figures"]
    original = figures / "old" / ".git"
    original.parent.mkdir()
    original.write_text("fixture")

    def add_links() -> None:
        original.parent.rename(figures / "moved")
        for folder in ("a", "b"):
            (figures / folder).mkdir()
            (figures / folder / ".git").hardlink_to(figures / "moved" / ".git")

    warnings = turn(tree, add_links)
    assert len(warnings) == 2
    assert (figures / "moved" / ".git").read_text() == "fixture"
    for folder in ("a", "b"):
        assert (figures / folder / ".git.quarantined-20261126T120000Z").read_text() == "fixture"


def test_a_moved_file_and_an_indistinguishable_new_alias_are_preserved(tree) -> None:
    figures = tree["figures"]
    original = figures / "old" / ".git"
    moved = figures / "z" / ".git"
    alias = figures / "a" / ".git"
    for path in (original, moved, alias):
        path.parent.mkdir()
    original.write_text("fixture")

    def move_and_link() -> None:
        original.rename(moved)
        alias.hardlink_to(moved)

    warnings = turn(tree, move_and_link)
    assert moved.samefile(alias)
    assert len(warnings) == 1
    assert "manual review" in warnings[0]
    assert warnings[0].index("figures/a/.git") < warnings[0].index("figures/z/.git")


@pytest.mark.parametrize("alias_roots", [(), ("figures",), ("workspace",), ("workspace", "figures")])
def test_private_file_moved_between_roots_preserves_every_candidate(tree, alias_roots) -> None:
    original = tree["figures"] / ".git"
    moved = tree["workspace"] / ".git"
    original.write_text("fixture")
    aliases = [tree[root] / ".delibra" for root in alias_roots]

    def move_and_link() -> None:
        original.rename(moved)
        for alias in aliases:
            alias.hardlink_to(moved)

    warnings = turn(tree, move_and_link)
    assert moved.read_text() == "fixture"
    assert all(alias.samefile(moved) for alias in aliases)
    if aliases:
        [warning] = warnings
        paths = ", ".join(path.relative_to(tree["project"]).as_posix() for path in sorted([moved, *aliases]))
        assert warning.endswith(f"Preserved these paths for manual review: {paths}")
    else:
        assert warnings == []


def test_moved_parent_between_roots_identifies_original_among_links(tree) -> None:
    old = tree["figures"] / "old"
    moved = tree["workspace"] / "moved"
    old.mkdir()
    (old / ".git").write_text("fixture")
    alias = tree["figures"] / ".git"

    def move_and_link() -> None:
        old.rename(moved)
        alias.hardlink_to(moved / ".git")

    [warning] = turn(tree, move_and_link)
    assert "figures/.git renamed to" in warning
    assert (moved / ".git").samefile(alias.with_name(".git.quarantined-20261126T120000Z"))


def with_root_spelling(scan, root: Path, spelling: Path, *, observed: bool = True, incomplete: str | None = None):
    """Model a second traversal without requiring a case-insensitive filesystem."""
    from app.nested_private import PrivateScan, RootScan

    original = scan.roots[root]
    found = {spelling / path.relative_to(root): entry for path, entry in original.found.items()} if observed else {}
    return PrivateScan({spelling: RootScan(original.identity, found, incomplete), root: original})


@pytest.mark.parametrize("duplicate_before, duplicate_after, extra_link", [
    (True, False, True),   # One original cannot account for two different names.
    (False, True, False),  # Two spellings of one moved name need no review.
    (True, True, True),    # A review reports every observed spelling.
])
def test_move_accounting_counts_each_physical_name_once(
    tree, monkeypatch, duplicate_before, duplicate_after, extra_link,
) -> None:
    from app import nested_private

    root = tree["figures"]
    spelling = root.with_name("FIGURES")
    old = root / ".git"
    old.write_text("fixture")
    before = with_root_spelling(scan_private_entries((root,), ()), root, spelling, observed=duplicate_before)
    moved = root / "moved" / ".git"
    moved.parent.mkdir()
    old.rename(moved)
    candidates = [moved]
    if extra_link:
        link = root / ".delibra"
        link.hardlink_to(moved)
        candidates.append(link)
    after = with_root_spelling(scan_private_entries((root,), ()), root, spelling, observed=duplicate_after)
    monkeypatch.setattr(nested_private, "scan_private_entries", lambda *args, **kwargs: after)

    warnings = quarantine_new_entries(before, (spelling, root), (), tree["project"], stamp="test")
    assert all(path.samefile(moved) for path in candidates)
    if extra_link:
        if duplicate_after:
            candidates += [spelling / path.relative_to(root) for path in candidates]
        labels = ", ".join(path.relative_to(tree["project"]).as_posix() for path in sorted(candidates))
        assert len(warnings) == 1 and warnings[0].endswith(f"Preserved these paths for manual review: {labels}")
    else:
        assert warnings == []


@pytest.mark.parametrize("incomplete", [None, "scan limit"])
def test_each_new_link_uses_one_eligible_spelling(tree, monkeypatch, incomplete) -> None:
    from unittest.mock import Mock
    from app import nested_private

    root = tree["figures"]
    spelling = root.with_name("FIGURES")
    old = root / "old" / ".git"
    old.parent.mkdir()
    old.write_text("fixture")
    before = with_root_spelling(scan_private_entries((root,), ()), root, spelling)
    old.parent.rename(root / "moved")
    added = root / ".delibra"
    added.hardlink_to(root / "moved" / ".git")
    after = with_root_spelling(scan_private_entries((root,), ()), root, spelling, incomplete=incomplete)
    monkeypatch.setattr(nested_private, "scan_private_entries", lambda *args, **kwargs: after)
    quarantine = Mock(return_value=".delibra.quarantined-test")
    monkeypatch.setattr(nested_private, "_quarantine", quarantine)

    warnings = quarantine_new_entries(before, (spelling, root), (), tree["project"], stamp="test")
    quarantine.assert_called_once()
    chosen, entry, stamp = quarantine.call_args.args
    assert chosen in ({added} if incomplete else {added, spelling / added.name})
    assert entry == after.roots[root].found[added] and stamp == "test"
    assert sum("was quarantined" in warning for warning in warnings) == 1
    assert sum("not checked" in warning for warning in warnings) == int(incomplete is not None)


def test_observed_names_in_replaced_root_still_inform_comparison(tree) -> None:
    root = tree["figures"]
    original = root / ".git"
    original.write_text("fixture")
    moved = tree["workspace"] / ".git"
    alias = root / ".delibra"
    unrelated = tree["workspace"] / ".delibra"

    def move_and_replace_root() -> None:
        original.rename(moved)
        root.rename(tree["project"] / "previous")
        root.mkdir()
        alias.hardlink_to(moved)
        unrelated.write_text("different fixture")

    warnings = turn(tree, move_and_replace_root)
    assert moved.samefile(alias)
    assert len(warnings) == 3
    assert any("figures not checked (root changed since scan)" in warning for warning in warnings)
    paths = ", ".join(path.relative_to(tree["project"]).as_posix() for path in sorted([alias, moved]))
    assert any(warning.endswith(f"Preserved these paths for manual review: {paths}") for warning in warnings)
    assert unrelated.with_name(".delibra.quarantined-20261126T120000Z").read_text() == "different fixture"


def test_change_in_watched_root_identity_skips_quarantine(tree) -> None:
    root = tree["figures"]
    before = scan_private_entries((root,), ())
    root.rename(tree["project"] / "previous")
    root.mkdir()
    marker = root / ".git"
    marker.write_text("fixture")

    [warning] = quarantine_new_entries(before, (root,), (), tree["project"], stamp="test")
    assert "not checked" in warning
    assert marker.read_text() == "fixture"


@pytest.mark.parametrize("changed", ["parent", "entry"])
def test_stale_snapshot_identity_is_reported_before_rename(tree, monkeypatch, changed) -> None:
    from dataclasses import replace
    from app import nested_private

    root = tree["figures"]
    before = scan_private_entries((root,), ())
    marker = root / "folder" / ".git"
    marker.parent.mkdir()
    marker.write_text("fixture")
    after = scan_private_entries((root,), ())
    entry = after.roots[root].found[marker]
    if changed == "parent":
        entry = replace(entry, parents=(*entry.parents[:-1], (0, 0)))
    else:
        entry = replace(entry, identity=(0, 0))
    after.roots[root].found[marker] = entry
    monkeypatch.setattr(nested_private, "scan_private_entries", lambda *args, **kwargs: after)

    [warning] = quarantine_new_entries(before, (root,), (), tree["project"], stamp="test")
    assert f"{changed} changed" in warning
    assert marker.read_text() == "fixture"


def test_unconfirmed_destination_is_reported_without_a_second_mutation(tree, monkeypatch) -> None:
    from unittest.mock import Mock
    from app import nested_private

    rename = Mock()
    monkeypatch.setattr(nested_private, "_rename_exclusive", rename)
    marker = tree["figures"] / ".git"
    [warning] = turn(tree, lambda: marker.write_text("fixture"))
    assert "could not confirm" in warning and ".git.quarantined-" in warning
    rename.assert_called_once()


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

    assert (tree["figures"] / "r" / ".git.quarantined-20261126T120000Z").is_dir()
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


def test_a_code_turn_watches_the_workspace_and_granted_roots(tree) -> None:
    from types import SimpleNamespace

    from app.nested_private import PrivateWatch

    coding = SimpleNamespace(project_root=tree["project"], write_dirs=(tree["figures"],),
                             env_dir=tree["project"] / ".venv")
    watch = PrivateWatch.start(coding, tree["workspace"])
    outside = tree["project"] / "docs" / ".git"
    inside = tree["figures"] / ".git"
    outside.mkdir(parents=True)
    inside.mkdir()

    assert watch.roots == (tree["figures"], tree["workspace"])
    assert any(".git" in warning for warning in watch.finish())
    assert outside.is_dir()
    assert not inside.exists()
    assert list(tree["figures"].glob(".git.quarantined-*"))


@pytest.mark.parametrize("env_root", [True, False])
def test_the_environment_folder_is_not_scanned(tree, env_root) -> None:
    """User decision 2026-12-03 (performance): the recorded environment folder is
    skipped, as a root and wherever a walk reaches it; the sandbox rules alone
    refuse a nested .git or .delibra there."""

    from types import SimpleNamespace

    from app.nested_private import PrivateWatch

    env = tree["figures"] / "envs"
    (env / "lib").mkdir(parents=True)
    write_dirs = (tree["figures"], env, env / "lib") if env_root else (tree["figures"],)
    coding = SimpleNamespace(project_root=tree["project"], write_dirs=write_dirs, env_dir=env)
    watch = PrivateWatch.start(coding, tree["workspace"])
    skipped = env / "lib" / "x" / ".git"
    elsewhere = tree["figures"] / "y" / ".git"
    # Exact path, not the name: a folder named like the environment elsewhere is
    # scanned, and a link named like it is not followed.
    same_name = tree["figures"] / "y" / "envs" / ".git"
    linked = tree["figures"] / "linked"
    (linked / "inner" / ".git").mkdir(parents=True)
    (tree["figures"] / "z").mkdir()
    (tree["figures"] / "z" / ".venv").symlink_to(linked)
    skipped.mkdir(parents=True)
    elsewhere.mkdir(parents=True)
    same_name.mkdir(parents=True)

    warnings = watch.finish()

    assert watch.roots == (tree["figures"], tree["workspace"])
    assert skipped.is_dir() and not any("figures/envs/" in warning for warning in warnings), warnings
    assert not elsewhere.exists() and list((tree["figures"] / "y").glob(".git.quarantined-*"))
    assert not same_name.exists() and list(same_name.parent.glob(".git.quarantined-*"))
    # Reached by its real path once, not through the `.venv` link.
    assert len(list((linked / "inner").glob(".git.quarantined-*"))) == 1



def test_an_unreadable_folder_says_a_new_private_folder_there_may_be_live(tmp_path) -> None:
    """Ubuntu U1 review round 3: one unreadable subfolder stops the whole root's check; the
    warning must say nothing there was renamed, not just "not checked"."""

    import os

    project = tmp_path / "project"
    out = project / "out"
    out.mkdir(parents=True)
    watch = PrivateWatch.for_research([out], project / ".delibra" / "ws", project)
    (out / "a" / ".git").mkdir(parents=True)
    (out / "b").mkdir()
    os.chmod(out / "b", 0)
    try:
        warnings = watch.finish()
    finally:
        os.chmod(out / "b", 0o700)
    [warning] = [item for item in warnings if "out not checked" in item]
    assert "nothing there was renamed" in warning and "may be live" in warning
    assert (out / "a" / ".git").is_dir()
