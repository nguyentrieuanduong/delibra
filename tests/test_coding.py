import os
import random
from pathlib import Path

import pytest

from app.coding import (
    CODE_EXECUTION_VERIFIED_VERSIONS,
    DOCKER_VERIFIED_VERSIONS,
    GUIDANCE_MAX_BYTES,
    GUIDANCE_MAX_FILES,
    GuidancePickError,
    GuidancePresetError,
    DEFAULT_NETWORK_ALLOWLIST,
    CodingPolicy,
    CodingPolicyError,
    DockerPolicy,
    DownloadPolicy,
    build_capable,
    cli_newer_than_verified,
    cli_version_compatible,
    docker_capable,
    expand_guidance_picks,
    guidance_file_size,
    guidance_snapshot_size,
    normalize_check_model,
    normalize_download_folder,
    normalize_git_exclude,
    normalize_guidance_paths,
    normalize_network_allowlist,
    parse_cli_version,
    preset_guidance_lists,
    read_skill_library,
    render_skill_index,
    skill_layout,
    skill_summary,
    normalize_skill_paths,
    SKILLS_MAX_BYTES,
    SKILLS_MAX_FILES,
    private_resolution_warnings,
    read_guidance,
    version_at_least,
)
from app.config import GuidancePreset
from app.storage import ProjectStore, RegistryStore


def test_default_policy_is_disabled_with_package_indexes() -> None:
    policy = CodingPolicy.from_manifest({})
    assert policy.enabled is False
    assert policy.network_allowlist == list(DEFAULT_NETWORK_ALLOWLIST)
    assert policy.env.status == "absent"


def test_policy_round_trips() -> None:
    policy = CodingPolicy.from_manifest({})
    assert policy.guidance_skills == []
    policy.enabled = True
    policy.guidance_skills = ["/s/a/SKILL.md"]
    again = CodingPolicy.from_manifest({"coding": policy.to_dict()})
    assert again == policy


def test_hosts_are_lowercased_and_kept_in_order() -> None:
    assert normalize_network_allowlist([" PyPI.org ", "github.com"]) == [
        "pypi.org",
        "github.com",
    ]


def test_empty_list_means_no_network() -> None:
    assert normalize_network_allowlist([]) == []


@pytest.mark.parametrize(
    "bad",
    [
        "", "https://pypi.org", "pypi.org/simple", "pypi.org:443",
        "*.pypi.org", "*", "127.0.0.1", "[::1]", "localhost",
        "api.localhost", "pypi", "bad_host.org", "-x.org", "1.2.3",
        "printer.local", "nas.lan", "svc.internal", "box.home.arpa",
        "host.localdomain",
    ],
)
def test_invalid_hosts_are_rejected(bad: str) -> None:
    with pytest.raises(CodingPolicyError):
        normalize_network_allowlist([bad])


def test_duplicates_are_rejected() -> None:
    with pytest.raises(CodingPolicyError):
        normalize_network_allowlist(["pypi.org", "PYPI.org"])


def test_private_resolutions_warn_but_do_not_reject() -> None:
    table = {
        "pypi.org": ["151.101.0.223"],
        "intranet.example.com": ["10.1.2.3", "151.101.0.1"],
        "rebind.example.com": ["127.0.0.1"],
    }

    def resolve(host: str) -> list[str]:
        if host == "down.example.com":
            raise OSError("no such host")
        return table[host]

    warnings = private_resolution_warnings(
        ["pypi.org", "intranet.example.com", "rebind.example.com", "down.example.com"],
        resolve=resolve,
    )
    assert warnings == [
        "intranet.example.com resolves to a private address (10.1.2.3)",
        "rebind.example.com resolves to a private address (127.0.0.1)",
    ]


def test_policy_keeps_network_warnings() -> None:
    policy = CodingPolicy.from_manifest({})
    policy.network_warnings = ["x.example.com resolves to a private address (10.0.0.1)"]
    assert CodingPolicy.from_manifest({"coding": policy.to_dict()}) == policy


def test_build_runs_accept_the_same_major_and_not_lower(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(CODE_EXECUTION_VERIFIED_VERSIONS, "claude", "2.1.296 (Claude Code)")
    monkeypatch.setitem(CODE_EXECUTION_VERIFIED_VERSIONS, "codex", "codex-cli 0.162.1")
    assert build_capable("claude", "2.1.296 (Claude Code)") is True
    assert build_capable("claude", "2.1.297 (Claude Code)") is True
    assert build_capable("claude", "2.4.0 (Claude Code)") is True
    assert build_capable("claude", "2.1.295 (Claude Code)") is False
    assert build_capable("claude", "3.0.0 (Claude Code)") is False
    assert build_capable("codex", "codex-cli 0.163.0") is True
    assert build_capable("codex", "codex-cli 0.162.10") is True
    assert build_capable("codex", "codex-cli 0.162.0") is False
    assert build_capable("codex", "codex-cli 1.0.0") is False
    assert build_capable("codex", "codex-cli 0.164.0-alpha.1") is False
    assert build_capable("claude", "garbage") is False
    assert build_capable("claude", None) is False
    assert build_capable("unknown-agent", "1") is False


def test_unparseable_verified_versions_need_an_exact_match(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(CODE_EXECUTION_VERIFIED_VERSIONS, "claude", "spike-verified")
    assert build_capable("claude", "spike-verified") is True
    assert build_capable("claude", "spike-verified-2") is False


def test_cli_versions_parse_from_both_providers_output() -> None:
    assert parse_cli_version("2.1.296 (Claude Code)") == (2, 1, 296)
    assert parse_cli_version("codex-cli 0.163.0") == (0, 163, 0)
    assert parse_cli_version("1") == (1, 0, 0)
    assert parse_cli_version("codex-cli 0.164.0-alpha.1") is None
    assert parse_cli_version("garbage") is None


def test_cli_version_parsing_survives_arbitrary_text() -> None:
    # Generated inputs (TDD rule 3: the parser reads external CLI output).
    rng = random.Random(20261021)
    alphabet = "0123456789.-+ abcxyz()\t\n"
    for _ in range(5_000):
        text = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 24)))
        parsed = parse_cli_version(text)
        assert parsed is None or (len(parsed) == 3 and all(part >= 0 for part in parsed))
        # An exact match always passes; anything else never crosses a major.
        assert cli_version_compatible(text, text) is True
        if parsed is not None:
            assert cli_version_compatible("9999.0.0", text) is (parsed[0] == 9999)


def test_a_newer_accepted_cli_is_named(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(CODE_EXECUTION_VERIFIED_VERSIONS, "codex", "codex-cli 0.162.1")
    assert cli_newer_than_verified("codex", "codex-cli 0.162.1") is None
    assert cli_newer_than_verified("codex", "codex-cli 0.163.0") == (
        "codex CLI codex-cli 0.163.0 is newer than the spike-verified codex-cli 0.162.1"
    )
    assert cli_newer_than_verified("codex", "codex-cli 1.0.0") is None
    assert cli_newer_than_verified("codex", None) is None


def test_guidance_paths_must_be_absolute_markdown_regular_files(tmp_path) -> None:
    good = tmp_path / "tdd.md"
    good.write_text("# TDD\n")
    link = tmp_path / "link.md"
    link.symlink_to(good)
    assert normalize_guidance_paths([str(good)]) == [str(good)]
    for bad in ["relative.md", str(tmp_path / "missing.md"), str(tmp_path / "x.txt"), str(link)]:
        if bad.endswith("x.txt"):
            (tmp_path / "x.txt").write_text("x")
        with pytest.raises(CodingPolicyError):
            normalize_guidance_paths([bad])
    with pytest.raises(CodingPolicyError):
        normalize_guidance_paths([str(good), str(good)])


def test_guidance_total_size_is_bounded(tmp_path) -> None:
    big = tmp_path / "big.md"
    big.write_bytes(b"x" * (GUIDANCE_MAX_BYTES + 1))
    with pytest.raises(CodingPolicyError):
        normalize_guidance_paths([str(big)])


def test_read_guidance_labels_each_file(tmp_path) -> None:
    first = tmp_path / "a.md"
    first.write_text("Alpha rules\n")
    second = tmp_path / "b.md"
    second.write_text("Beta rules\n")
    text = read_guidance([str(first), str(second)]).decode()
    assert text.index(f"### {first}") < text.index("Alpha rules") < text.index(f"### {second}")


def test_a_list_accepted_on_save_is_accepted_at_run_start(tmp_path) -> None:
    guide = tmp_path / "large.md"
    header = len(f"### {guide}\n\n".encode())
    guide.write_bytes(b"x" * (GUIDANCE_MAX_BYTES - header - 1))

    assert guidance_snapshot_size([(str(guide), guide.stat().st_size)]) == GUIDANCE_MAX_BYTES
    assert normalize_guidance_paths([str(guide)]) == [str(guide)]
    assert len(read_guidance([str(guide)])) == GUIDANCE_MAX_BYTES


def test_a_list_over_the_snapshot_size_is_refused_on_save(tmp_path) -> None:
    guide = tmp_path / "large.md"
    guide.write_bytes(b"x" * GUIDANCE_MAX_BYTES)

    with pytest.raises(CodingPolicyError, match="including file headers"):
        normalize_guidance_paths([str(guide)])


def test_a_symlinked_parent_directory_is_refused_everywhere(tmp_path) -> None:
    real = tmp_path / "real" / "skills"
    real.mkdir(parents=True)
    (real / "a.md").write_text("# A\n")
    os.symlink(tmp_path / "real", tmp_path / "link")
    # The link is a parent, not the last component: plain O_NOFOLLOW misses it.
    through_link = str(tmp_path / "link" / "skills" / "a.md")

    with pytest.raises(CodingPolicyError, match="without symlinks"):
        normalize_guidance_paths([through_link])
    with pytest.raises(CodingPolicyError):
        read_guidance([through_link])
    assert expand_guidance_picks([str(tmp_path / "link" / "skills")], True) == []
    with pytest.raises(GuidancePresetError, match="without symlinks"):
        preset_guidance_lists(GuidancePreset("s", (through_link,)))


def test_a_parent_reference_is_refused(tmp_path) -> None:
    (tmp_path / "a.md").write_text("# A\n")

    with pytest.raises(CodingPolicyError, match="without symlinks"):
        normalize_guidance_paths([f"{tmp_path}/x/../a.md"])


def test_git_exclude_defaults_to_delibras_list_and_round_trips() -> None:
    assert CodingPolicy().git_exclude is None
    assert CodingPolicy.from_manifest({"coding": {"enabled": True}}).git_exclude is None
    policy = CodingPolicy(git_exclude=["build/", "!keep/", ""])
    assert CodingPolicy.from_manifest({"coding": policy.to_dict()}).git_exclude == ["build/", "!keep/", ""]


@pytest.mark.parametrize(
    "bad",
    ["build/", [1], ["a\x00b"], ["a\rb"], ["# >>> Delibra coding mode"], ["# <<< Delibra coding mode"]],
)
def test_invalid_git_exclude_is_rejected(bad) -> None:
    with pytest.raises(CodingPolicyError):
        normalize_git_exclude(bad)
    with pytest.raises(CodingPolicyError):
        CodingPolicy.from_manifest({"coding": {"git_exclude": bad}})


def test_git_exclude_is_bounded() -> None:
    assert normalize_git_exclude(["\tindented", "x"]) == ["\tindented", "x"]
    with pytest.raises(CodingPolicyError):
        normalize_git_exclude(["x"] * 2_001)
    with pytest.raises(CodingPolicyError):
        normalize_git_exclude(["x" * 70_000])


def test_docker_defaults_off_and_round_trips() -> None:
    policy = CodingPolicy.from_manifest({})
    assert policy.docker == DockerPolicy()
    policy.docker = DockerPolicy(
        enabled=True, backend="lima", status="ready",
        lima_instance="delibra-0123456789", lima_version="2.2.1",
        host_loopback_closed=False, docker_version="29.0.0",
        updated_at="2026-10-21T00:00:00Z",
    )
    assert CodingPolicy.from_manifest({"coding": policy.to_dict()}) == policy


def test_a_coding_manifest_from_before_docker_loads_with_docker_off() -> None:
    legacy = CodingPolicy.from_manifest({}).to_dict()
    del legacy["docker"]
    assert CodingPolicy.from_manifest({"coding": legacy}).docker == DockerPolicy()


@pytest.mark.parametrize(
    "bad",
    [
        {"enabled": "yes"},
        {"status": "running"},
        {"backend": "desktop"},
        {"lima_instance": "--force"},
        {"local_endpoint": "relative.sock"},
        {"host_loopback_closed": "no"},
        {"status": "ready"},
        {"status": "ready", "backend": "lima"},
        {"status": "ready", "backend": "local"},
        {"status": "deleting"},
    ],
)
def test_invalid_docker_settings_are_rejected(bad: dict) -> None:
    with pytest.raises(CodingPolicyError):
        DockerPolicy.from_dict(bad)


@pytest.mark.parametrize("minutes", [4, 61, 0, True, "10", 10.5])
def test_docker_idle_minutes_must_be_from_5_to_60(minutes) -> None:
    with pytest.raises(CodingPolicyError, match="idle minutes must be from 5 to 60"):
        DockerPolicy.from_dict({"idle_minutes": minutes})


def test_docker_idle_minutes_default_to_10_and_accept_the_bounds() -> None:
    assert DockerPolicy().idle_minutes == 10
    assert DockerPolicy.from_dict({}).idle_minutes == 10
    assert DockerPolicy.from_dict({"idle_minutes": 5}).idle_minutes == 5
    assert DockerPolicy.from_dict({"idle_minutes": 60}).idle_minutes == 60


def test_the_idle_setting_survives_every_docker_state_change(tmp_path) -> None:
    project_dir = tmp_path / "p"
    project_dir.mkdir()
    store = ProjectStore(RegistryStore(tmp_path / "home").register("P", project_dir))
    store.set_docker_idle_minutes(25)

    # Preparation, failures and deletion write whole new states.
    store.set_coding_docker(DockerPolicy(enabled=True, status="preparing", updated_at="t"))
    store.set_coding_docker(DockerPolicy.failed("boot failed", instance=None, updated_at="t"))

    assert store.coding_policy().docker.idle_minutes == 25
    with pytest.raises(CodingPolicyError, match="idle minutes must be from 5 to 60"):
        store.set_docker_idle_minutes(61)
    assert store.coding_policy().docker.idle_minutes == 25


def test_docker_capability_follows_the_same_major_rule(monkeypatch) -> None:
    monkeypatch.delitem(DOCKER_VERIFIED_VERSIONS, "claude", raising=False)
    assert not docker_capable("claude", "2.1.296 (Claude Code)")
    monkeypatch.setitem(DOCKER_VERIFIED_VERSIONS, "claude", "2.1.296 (Claude Code)")
    assert docker_capable("claude", "2.1.296 (Claude Code)")
    assert docker_capable("claude", "2.1.297 (Claude Code)")
    assert not docker_capable("claude", "2.1.295 (Claude Code)")
    assert not docker_capable("claude", "3.0.0 (Claude Code)")
    assert not docker_capable("claude", None)


def test_store_saves_docker_state(tmp_path) -> None:
    project_dir = tmp_path / "p"
    project_dir.mkdir()
    store = ProjectStore(RegistryStore(tmp_path / "home").register("P", project_dir))
    state = DockerPolicy(enabled=True, status="preparing", updated_at="t")
    assert store.set_coding_docker(state).docker == state
    assert store.coding_policy().docker == state


def test_docker_verified_versions_match_the_s3_s4_findings() -> None:
    findings = (Path(__file__).resolve().parents[1] / "spike" / "FINDINGS.md").read_text()
    assert DOCKER_VERIFIED_VERSIONS
    for agent, version in DOCKER_VERIFIED_VERSIONS.items():
        assert f"## Docker spike: {agent}" in findings
        assert f"- {agent}: `{version}`" in findings


def test_version_at_least_accepts_newer_majors_but_not_downgrades_or_prereleases() -> None:
    assert version_at_least("29.9.2", "29.9.2")
    assert version_at_least("29.9.2", "29.10.0")
    assert version_at_least("29.9.2", "30.1.0")
    assert not version_at_least("29.9.2", "29.9.1")
    assert not version_at_least("29.9.2", "30.0.0-rc.1")
    assert not version_at_least("29.9.2", None)


def _skill_tree(root: Path) -> Path:
    (root / "sub" / "deep").mkdir(parents=True)
    (root / ".git").mkdir()
    (root / "a.md").write_text("# A\n")
    (root / "b.txt").write_text("b\n")
    (root / ".hidden.md").write_text("# H\n")
    (root / "sub" / "c.md").write_text("# C\n")
    (root / "sub" / "deep" / "d.MD").write_text("# D\n")
    (root / ".git" / "e.md").write_text("# E\n")
    os.symlink(root / "a.md", root / "link.md")
    os.symlink(root / "sub", root / "linkdir")
    return root


def _picked(entries: list[str], include_subdirectories: bool = False) -> list[str]:
    return [path for path, _size in expand_guidance_picks(entries, include_subdirectories)]


def test_a_ticked_folder_gives_its_top_level_markdown_only(tmp_path) -> None:
    root = _skill_tree(tmp_path / "skills")

    assert expand_guidance_picks([str(root)], False) == [(str(root / "a.md"), 4)]


def test_a_ticked_folder_with_subdirectories_skips_links_and_dot_names(tmp_path) -> None:
    root = _skill_tree(tmp_path / "skills")

    assert _picked([str(root)], True) == [
        str(root / "a.md"),
        str(root / "sub" / "c.md"),
        str(root / "sub" / "deep" / "d.MD"),
    ]


def test_picks_keep_their_order_drop_duplicates_and_skip_missing(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    root = _skill_tree(tmp_path / "skills")

    assert _picked(
        ["~/skills/sub/c.md", "~/skills", "/missing/x.md", "~/skills/link.md"], True
    ) == [
        str(root / "sub" / "c.md"),
        str(root / "a.md"),
        str(root / "sub" / "deep" / "d.MD"),
    ]
    assert _picked([str(tmp_path / "gone")]) == []


def test_a_pick_scan_stops_at_the_entry_budget_before_listing_more(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setattr("app.coding.GUIDANCE_SCAN_MAX_ENTRIES", 3)
    for index in range(50):
        (tmp_path / f"{index}.txt").write_text("x")
    seen: list[str] = []
    real_scandir = os.scandir

    class Counting:
        def __init__(self, target):
            self.inner = real_scandir(target)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.inner.close()

        def __iter__(self):
            for entry in self.inner:
                seen.append(entry.name)
                yield entry

    monkeypatch.setattr("app.coding.os.scandir", Counting)

    with pytest.raises(GuidancePickError) as caught:
        expand_guidance_picks([str(tmp_path)], False)

    assert str(caught.value) == (
        "The ticked folders have more than 3 directory entries; tick a smaller folder; "
        "nothing was added"
    )
    assert len(seen) == 4


def test_a_pick_scan_stops_at_the_depth_limit(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr("app.coding.GUIDANCE_SCAN_MAX_DEPTH", 2)
    (tmp_path / "1" / "2" / "3").mkdir(parents=True)

    with pytest.raises(GuidancePickError) as caught:
        expand_guidance_picks([str(tmp_path)], True)

    assert str(caught.value) == (
        "The ticked folders nest deeper than 2 directories; tick a smaller folder; "
        "nothing was added"
    )


def test_guidance_file_size_needs_a_regular_file_without_links(tmp_path) -> None:
    (tmp_path / "a.md").write_text("abc")
    os.symlink(tmp_path / "a.md", tmp_path / "link.md")

    assert guidance_file_size(tmp_path / "a.md") == 3
    assert guidance_file_size(tmp_path / "link.md") is None
    assert guidance_file_size(tmp_path / "gone.md") is None
    assert guidance_file_size(tmp_path) is None


def test_a_preset_gives_its_saved_files_without_reading_a_folder(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "skills").mkdir()
    (tmp_path / "skills" / "b.md").write_text("# B\n")
    (tmp_path / "skills" / "new.md").write_text("# not in the preset\n")
    (tmp_path / "a.md").write_text("# A\n")

    def no_scan(*_args, **_kwargs):
        raise AssertionError("a preset must not read a folder")

    monkeypatch.setattr("app.coding._scan", no_scan)

    assert preset_guidance_lists(
        GuidancePreset("s", ("~/skills/b.md",), (str(tmp_path / "a.md"),))
    ) == ([str(tmp_path / "skills" / "b.md")], [str(tmp_path / "a.md")])


def test_a_preset_file_that_is_gone_is_named(tmp_path) -> None:
    gone = tmp_path / "gone.md"

    with pytest.raises(GuidancePresetError) as caught:
        preset_guidance_lists(GuidancePreset("s", (str(gone),)))

    assert str(caught.value) == (
        f"Guidance preset 's': {str(gone)!r} must be an existing regular file reached "
        "without symlinks"
    )


def test_a_preset_over_the_byte_limit_is_refused(tmp_path) -> None:
    (tmp_path / "big.md").write_bytes(b"x" * GUIDANCE_MAX_BYTES)

    with pytest.raises(
        GuidancePresetError,
        match=r"^Guidance preset 's': guidance files exceed 262144 bytes including file headers$",
    ):
        preset_guidance_lists(GuidancePreset("s", (str(tmp_path / "big.md"),)))


def test_guidance_limits_allow_32_files_and_256_kib() -> None:
    assert (GUIDANCE_MAX_FILES, GUIDANCE_MAX_BYTES) == (32, 262_144)


def _write(path: Path, text: str = "x") -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return str(path)


def test_skill_layout_keeps_each_skill_folder(tmp_path) -> None:
    tdd = _write(tmp_path / "suite" / "tdd" / "SKILL.md")
    tdd_ref = _write(tmp_path / "suite" / "tdd" / "references" / "x.md")
    inner = _write(tmp_path / "suite" / "tdd" / "inner" / "SKILL.md")
    inner_ref = _write(tmp_path / "suite" / "tdd" / "inner" / "y.md")
    review = _write(tmp_path / "other" / "review" / "SKILL.md")
    notes = _write(tmp_path / "loose" / "notes.md")

    assert skill_layout([tdd_ref, tdd, inner, inner_ref, review, notes]) == [
        (tdd_ref, "tdd/references/x.md"),
        (tdd, "tdd/SKILL.md"),
        (inner, "inner/SKILL.md"),
        (inner_ref, "inner/y.md"),
        (review, "review/SKILL.md"),
        (notes, "notes.md"),
    ]


@pytest.mark.parametrize(
    ("relative", "dest"),
    [
        (["a/tdd/SKILL.md", "b/tdd/SKILL.md"], "tdd/SKILL.md"),
        (["a/notes.md", "b/notes.md"], "notes.md"),
        # A file copied where a skill needs its folder.
        (["a/tdd.md/SKILL.md", "b/tdd.md"], "tdd.md"),
        # macOS folders ignore case: TDD and tdd are one folder (review F1).
        (["a/TDD/SKILL.md", "b/tdd/SKILL.md"], "tdd/SKILL.md"),
        (["a/Notes.md", "b/notes.md"], "notes.md"),
    ],
)
def test_skill_layout_refuses_two_files_on_one_path(tmp_path, relative, dest) -> None:
    paths = [str(tmp_path / item) for item in relative]

    with pytest.raises(CodingPolicyError) as caught:
        skill_layout(paths)

    assert str(caught.value).startswith("Skill files ")
    assert str(caught.value).endswith(f" would both be copied as {dest!r}")


def test_normalize_skill_paths_checks_files_count_and_size(tmp_path, monkeypatch) -> None:
    a = _write(tmp_path / "s" / "a" / "SKILL.md", "12345")
    b = _write(tmp_path / "s" / "b" / "SKILL.md", "12345")
    c = _write(tmp_path / "c.md", "1")
    os.symlink(tmp_path / "s", tmp_path / "link")

    assert normalize_skill_paths([a, b]) == [a, b]
    with pytest.raises(CodingPolicyError, match="must be an existing regular file"):
        normalize_skill_paths([str(tmp_path / "gone.md")])
    with pytest.raises(CodingPolicyError, match="without symlinks"):
        normalize_skill_paths([str(tmp_path / "link" / "a" / "SKILL.md")])
    with pytest.raises(CodingPolicyError, match="is listed twice"):
        normalize_skill_paths([a, a])
    with pytest.raises(CodingPolicyError, match="absolute path to a .md file"):
        normalize_skill_paths(["s/a.md"])
    monkeypatch.setattr("app.coding.SKILLS_MAX_FILES", 2)
    with pytest.raises(CodingPolicyError, match="^at most 2 skill files$"):
        normalize_skill_paths([a, b, c])
    monkeypatch.setattr("app.coding.SKILLS_MAX_BYTES", 10)
    assert normalize_skill_paths([a, b]) == [a, b]
    with pytest.raises(CodingPolicyError, match="^skill files exceed 10 bytes$"):
        normalize_skill_paths([a, _write(tmp_path / "d" / "SKILL.md", "123456")])


def test_skill_limits_allow_512_files_and_4_mib() -> None:
    assert (SKILLS_MAX_FILES, SKILLS_MAX_BYTES) == (512, 4 * 1024 * 1024)


def test_read_skill_library_rereads_and_refuses_a_changed_file(tmp_path) -> None:
    skill = _write(tmp_path / "s" / "tdd" / "SKILL.md", "# TDD\n")
    ref = _write(tmp_path / "s" / "tdd" / "references" / "r.md", "ref\n")

    assert read_skill_library([skill, ref]) == [
        (skill, "tdd/SKILL.md", b"# TDD\n"),
        (ref, "tdd/references/r.md", b"ref\n"),
    ]
    os.remove(ref)
    with pytest.raises(CodingPolicyError, match="must be an existing regular file"):
        read_skill_library([skill, ref])


def test_skill_summary_reads_front_matter() -> None:
    folded = (
        "---\nname: brainstorming\ndescription: >-\n  Use BEFORE any\n  creative work.\n"
        "---\n\n# Body\n"
    )
    long = "---\nname: x\ndescription: " + "word " * 100 + "\n---\n"

    assert skill_summary(folded) == ("brainstorming", "Use BEFORE any creative work.")
    name, description = skill_summary(long)
    assert name == "x" and len(description) == 300 and description.endswith("…")
    assert skill_summary("# No front matter\n") == (None, None)
    assert skill_summary("---\nname: [unclosed\n---\n") == (None, None)
    assert skill_summary("---\nname: 3\ndescription: d\n---\n") == (None, "d")
    assert skill_summary("---\nname: a\n") == (None, None)
    # Review F2: a name is cut like a description, so the index stays small.
    long_name, _ = skill_summary("---\nname: " + "n" * 5000 + "\n---\n")
    assert len(long_name) == 100 and long_name.endswith("…")


def test_render_skill_index_lists_skills_then_files(tmp_path) -> None:
    root = tmp_path / "run" / "skills"
    library = [
        ("/src/notes.md", "notes.md", b"# Notes\n"),
        ("/src/tdd/SKILL.md", "tdd/SKILL.md", b"---\nname: test-driven-development\ndescription: Red first.\n---\n"),
        ("/src/tdd/references/r.md", "tdd/references/r.md", b"ref"),
        ("/src/plain/SKILL.md", "plain/SKILL.md", b"# no front matter\n"),
    ]

    assert render_skill_index(library, root) == (
        f"- test-driven-development — {root}/tdd/SKILL.md\n"
        "  Red first.\n"
        f"- plain — {root}/plain/SKILL.md\n"
        f"- notes.md — {root}/notes.md\n"
    ).encode()


def test_a_preset_skill_that_is_gone_is_named(tmp_path) -> None:
    gone = tmp_path / "s" / "SKILL.md"

    with pytest.raises(GuidancePresetError) as caught:
        preset_guidance_lists(GuidancePreset("s", (), (str(gone),)))

    assert str(caught.value) == (
        f"Guidance preset 's': {str(gone)!r} must be an existing regular file reached "
        "without symlinks"
    )


def test_a_manifest_without_downloads_loads_defaults() -> None:
    policy = CodingPolicy.from_manifest({"coding": {"enabled": True}})
    assert policy.downloads == DownloadPolicy()
    assert policy.downloads.folder == "docs/source/raw"
    assert policy.downloads.approval == "manual"
    assert policy.downloads.model_check is False
    assert policy.downloads.check_model == "haiku"
    assert "downloads" in policy.to_dict()


def test_a_saved_check_model_is_kept_over_the_default() -> None:
    policy = CodingPolicy.from_manifest(
        {"coding": {"enabled": True, "downloads": {"check_model": "sonnet", "check_model_default": 2}}}
    )
    assert policy.downloads.check_model == "sonnet"


def test_the_old_sonnet_default_becomes_haiku_once() -> None:
    old = {"check_provider": "claude", "check_model": "sonnet"}
    assert DownloadPolicy.from_dict(old).check_model == "haiku"
    assert DownloadPolicy.from_dict({"check_model": "sonnet"}).check_model == "haiku"


@pytest.mark.parametrize("block", [
    {"check_provider": "codex", "check_model": "sonnet"},
    {"check_provider": "claude", "check_model": "opus"},
    {"check_provider": "claude", "check_model": "sonnet", "check_model_default": 2},
])
def test_codex_custom_and_marked_check_models_are_never_migrated(block) -> None:
    assert DownloadPolicy.from_dict(block).check_model == block["check_model"]


def test_every_saved_downloads_block_carries_the_marker() -> None:
    saved = DownloadPolicy(check_model="sonnet").to_dict()
    assert saved["check_model_default"] == 2
    assert DownloadPolicy.from_dict(saved).check_model == "sonnet"
    manifest = CodingPolicy(downloads=DownloadPolicy(check_model="sonnet")).to_dict()
    assert manifest["downloads"]["check_model_default"] == 2


def test_downloads_round_trip() -> None:
    policy = CodingPolicy(downloads=DownloadPolicy(
        enabled=True, folder="raw", approval="automatic", model_check=True,
        check_provider="codex", check_model="gpt-5.5-mini",
    ))
    assert CodingPolicy.from_manifest({"coding": policy.to_dict()}) == policy


@pytest.mark.parametrize(
    "value", ["", "/abs", "../x", ".delibra/x", ".git", "envs/raw", ".venv/raw", "VENV", "a,b"]
)
def test_download_folder_rejects_unsafe_values(value: str) -> None:
    with pytest.raises(CodingPolicyError, match="Download folder"):
        normalize_download_folder(value)


def test_download_folder_is_canonical() -> None:
    assert normalize_download_folder("docs/./source/raw/") == "docs/source/raw"


@pytest.mark.parametrize("value", ["", "-x", "a b", "x" * 201, "a\tb"])
def test_check_model_rejects_unsafe_values(value: str) -> None:
    with pytest.raises(CodingPolicyError, match="Model check model"):
        normalize_check_model(value)


def test_invalid_download_fields_are_rejected_on_load() -> None:
    with pytest.raises(CodingPolicyError):
        CodingPolicy.from_manifest({"coding": {"downloads": {"approval": "sometimes"}}})


def test_the_verified_build_versions_are_the_validated_clis_and_docker_keeps_its_own() -> None:
    assert CODE_EXECUTION_VERIFIED_VERSIONS == {"claude": "2.1.322 (Claude Code)", "codex": "codex-cli 0.169.0"}
    assert DOCKER_VERIFIED_VERSIONS == {"claude": "2.1.296 (Claude Code)", "codex": "codex-cli 0.163.0"}


def test_guidance_files_are_read_one_by_one_within_the_limit(tmp_path) -> None:
    from app.coding import read_guidance_files

    first, second = tmp_path / "a.md", tmp_path / "b.md"
    first.write_text("A\n")
    second.write_text("B\n")
    assert read_guidance_files([str(first), str(second)]) == [(str(first), b"A\n"), (str(second), b"B\n")]
    second.write_bytes(b"x" * GUIDANCE_MAX_BYTES)
    with pytest.raises(CodingPolicyError, match="exceed"):
        read_guidance_files([str(first), str(second)])
