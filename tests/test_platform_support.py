"""app/platform_support.py: capabilities per OS and the Linux research admission (no real bwrap)."""

from __future__ import annotations

import asyncio
import json

import pytest

import app.platform_support as ps
from tests.platform_marks import converter_not_qualified, qualified_linux

QUALIFIED = {("claude", "24.04", "aarch64"): "2.1.322 (Claude Code)",
             ("codex", "24.04", "aarch64"): "codex-cli 0.174.0"}
UBUNTU = ps.Host("ubuntu", "24.04", "aarch64")
SHIPPED = dict(ps.LINUX_RESEARCH_QUALIFIED)  # before the fixture below replaces it


@pytest.fixture(autouse=True)
def fresh_probe(monkeypatch):
    monkeypatch.setattr(ps, "_sandbox_state", None)
    monkeypatch.setattr(ps, "LINUX_RESEARCH_QUALIFIED", dict(QUALIFIED))
    monkeypatch.setattr(ps.shutil, "which", lambda name: f"/usr/bin/{name}")


def admit(provider="claude", version="2.1.322 (Claude Code)", host=UBUNTU, sandbox=True, monkeypatch=None):
    async def probe():
        return None if sandbox else ps.BWRAP_BLOCKED
    monkeypatch.setattr(ps, "sandbox_problem", probe)
    return asyncio.run(ps.linux_research_admission(provider, version, host=host))


def test_macos_keeps_every_capability() -> None:
    caps = ps.capabilities("darwin")
    assert caps.code_execution and caps.document_converter and caps.image_conversion and caps.docker_lima
    assert caps.research_providers == {"claude", "codex"}


def test_the_converter_is_off_on_linux_until_its_evidence_qualifies_the_host(monkeypatch) -> None:
    monkeypatch.setattr(ps, "vips_present", lambda: False)
    qualified_linux(monkeypatch)
    monkeypatch.setattr(ps, "LINUX_CONVERTER_QUALIFIED", frozenset())
    assert not ps.capabilities("linux").document_converter
    monkeypatch.setattr(ps, "LINUX_CONVERTER_QUALIFIED", frozenset({("24.04", "aarch64")}))
    assert ps.capabilities("linux").document_converter
    assert not ps.capabilities("linux").image_conversion


@pytest.mark.parametrize("state", [None, ps.BWRAP_BLOCKED, ps.BWRAP_WEAK])
def test_a_qualified_host_without_a_passed_bwrap_probe_keeps_the_converter_off(monkeypatch, state) -> None:
    """Acceptance 4: not run yet (None) or failed probe -> off for Settings, the POST and the policy."""
    monkeypatch.setattr(ps, "current_system", lambda: "linux")
    qualified_linux(monkeypatch, state=state)
    assert not ps.capabilities().document_converter
    assert ps.converter_refusal() is not None
    from app.coding import DownloadPolicy
    assert ps.turn_download_policy(DownloadPolicy(enabled=True, convert=True)).convert is False


@pytest.mark.parametrize("host", [ps.Host("debian", "24.04", "aarch64"), ps.Host("ubuntu", "22.04", "aarch64"),
                                  ps.Host("ubuntu", "24.04", "x86_64")])
def test_the_converter_stays_off_on_an_unqualified_linux_host(monkeypatch, host) -> None:
    qualified_linux(monkeypatch, host=(host.os_id, host.version_id, host.machine))
    assert not ps.capabilities("linux").document_converter
    assert ps.linux_converter_qualified(host) is False


def test_the_u3_evidence_qualifies_the_converter_on_ubuntu_24_04_arm64_only() -> None:
    assert ps.LINUX_CONVERTER_QUALIFIED == frozenset({("24.04", "aarch64")})


def test_linux_starts_with_no_platform_bound_feature_and_only_qualified_providers(monkeypatch) -> None:
    # A host the U3 evidence does not cover: the converter stays off there.
    monkeypatch.setattr(ps, "_cached_host", lambda: ps.Host("debian", "12", "aarch64"))
    caps = ps.capabilities("linux")
    assert caps.os_name == "Linux"
    assert not (caps.code_execution or caps.document_converter or caps.image_conversion
                or caps.docker_lima or caps.docker_local)
    assert caps.research_providers == {"claude", "codex"}


def test_a_qualified_configuration_is_admitted(monkeypatch) -> None:
    assert admit(monkeypatch=monkeypatch) is None
    assert admit(version="2.4.0 (Claude Code)", monkeypatch=monkeypatch) is None  # same major, newer


@pytest.mark.parametrize("kwargs, reason", [
    ({"provider": "codex", "version": "codex-cli 0.174.0", "host": ps.Host("ubuntu", "24.04", "x86_64")},
     "no evidence for Ubuntu 24.04 on x86_64"),
    ({"host": ps.Host("ubuntu", "22.04", "aarch64")}, "no evidence for Ubuntu 22.04 on aarch64"),
    ({"host": ps.Host("ubuntu", "24.04", "x86_64")}, "no evidence for Ubuntu 24.04 on x86_64"),
    ({"host": ps.Host("debian", "12", "aarch64")}, "Delibra supports Ubuntu on Linux (found debian)"),
    ({"version": "3.0.0 (Claude Code)"}, "is not 2.1.322 (Claude Code) or a newer release of that major"),
    ({"version": "2.1.300 (Claude Code)"}, "is not 2.1.322 (Claude Code) or a newer release of that major"),
    ({"version": None}, "CLI (version probe failed)"),
    ({"provider": "codex", "version": "codex-cli 0.174.0", "sandbox": False},
     "bubblewrap cannot create a sandbox"),
])
def test_an_unqualified_release_machine_version_or_sandbox_is_refused(monkeypatch, kwargs, reason) -> None:
    refusal = admit(monkeypatch=monkeypatch, **kwargs)
    assert refusal is not None and reason in refusal
    assert refusal.startswith(("Claude is not qualified", "Codex is not qualified"))


def test_claude_research_turns_need_neither_bwrap_nor_socat(monkeypatch) -> None:
    # User decision 2026-12-09: Claude uses bwrap only for code execution, which Linux lacks.
    monkeypatch.setattr(ps.shutil, "which", lambda name: None)
    assert admit(sandbox=False, monkeypatch=monkeypatch) is None


def test_a_blocked_codex_sandbox_names_the_one_time_fix(monkeypatch) -> None:
    refusal = admit(provider="codex", version="codex-cli 0.174.0", sandbox=False, monkeypatch=monkeypatch)
    # Ubuntu's own confined profile (apparmor-profiles), not a profile of Delibra's.
    assert refusal is not None and "bwrap-userns-restrict" in refusal and "README, Platforms" in refusal
    assert "allow_bwrap_userns" not in refusal


def test_macos_needs_no_admission_and_other_systems_are_refused(monkeypatch) -> None:
    async def never(*_args, **_kwargs):
        raise AssertionError("macOS must not probe")

    monkeypatch.setattr(ps, "linux_research_admission", never)
    for system, expected in (("darwin", False), ("linux", True), ("freebsd14", True), ("win32", True)):
        monkeypatch.setattr(ps, "current_system", lambda system=system: system)
        assert ps.admission_needed() is expected
    monkeypatch.setattr(ps, "current_system", lambda: "darwin")
    assert asyncio.run(ps.research_admission("codex", None)) is None
    monkeypatch.setattr(ps, "current_system", lambda: "freebsd14")
    refusal = asyncio.run(ps.research_admission("codex", "codex-cli 0.174.0"))
    assert refusal is not None and refusal.startswith("Codex is not qualified on this system")
    assert "macOS and Ubuntu" in refusal


def test_on_linux_the_admission_is_the_linux_one(monkeypatch) -> None:
    async def linux(provider, version, *, host=None, purpose="research"):
        return f"linux:{provider}:{version}"

    monkeypatch.setattr(ps, "linux_research_admission", linux)
    monkeypatch.setattr(ps, "current_system", lambda: "linux")
    assert asyncio.run(ps.research_admission("claude", "2.1.337")) == "linux:claude:2.1.337"


def _hung_probe(monkeypatch, tmp_path):
    pid_file = tmp_path / "pid"
    # A grandchild: only killing the process group ends it, not killing the shell alone.
    monkeypatch.setattr(ps, "BWRAP_PROBE", ("/bin/sh", "-c", f'sleep 30 & echo $! > "{pid_file}"; wait'))
    return pid_file


def _gone(pid_file) -> bool:
    import os
    import time

    pid = int(pid_file.read_text())
    for _ in range(50):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.05)
    return False


def test_a_hung_sandbox_probe_is_killed_and_fails_closed(monkeypatch, tmp_path) -> None:
    pid_file = _hung_probe(monkeypatch, tmp_path)
    monkeypatch.setattr(ps, "PROBE_SECONDS", 0.5)
    assert asyncio.run(ps.sandbox_problem()) == ps.BWRAP_BLOCKED
    assert _gone(pid_file)


def test_a_cancelled_sandbox_probe_is_killed_and_not_cached(monkeypatch, tmp_path) -> None:
    pid_file = _hung_probe(monkeypatch, tmp_path)

    async def cancel_it() -> None:
        task = asyncio.create_task(ps.sandbox_problem())
        while not pid_file.exists() or not pid_file.read_text().strip():
            await asyncio.sleep(0.02)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(cancel_it())
    assert _gone(pid_file)
    assert ps._sandbox_state is None


def test_the_sandbox_probe_fails_closed_without_bwrap(monkeypatch) -> None:
    monkeypatch.setattr(ps.shutil, "which", lambda name: None)
    assert asyncio.run(ps.sandbox_problem()) == ps.BWRAP_BLOCKED


def test_os_release_is_parsed_with_quotes(tmp_path) -> None:
    release = tmp_path / "os-release"
    release.write_text('NAME="Ubuntu"\nID=ubuntu\nVERSION_ID="24.04"\n')
    host = ps.read_host(release)
    assert (host.os_id, host.version_id) == ("ubuntu", "24.04")


def test_the_u1_evidence_qualifies_both_providers_on_arm64_only() -> None:
    # spike/FINDINGS.md "Ubuntu U1 qualification" 2026-12-09. Codex: accepted risk (user decision),
    # its Linux sandbox cannot refuse a new nested .git/.delibra.
    assert SHIPPED == {("claude", "24.04", "aarch64"): "2.1.337 (Claude Code)",
                       ("codex", "24.04", "aarch64"): "codex-cli 0.174.0"}


def test_a_saved_conversion_switch_is_kept_but_not_used_where_the_converter_cannot_run(monkeypatch) -> None:
    """Settings stay editable in the manifest (user decision 2026-12-09); the OS decides at use."""

    from app.coding import DownloadPolicy

    saved = DownloadPolicy(enabled=True, convert=True)
    monkeypatch.setattr(ps, "current_system", lambda: "darwin")
    assert ps.turn_download_policy(saved) is saved
    monkeypatch.setattr(ps, "current_system", lambda: "linux")
    assert ps.turn_download_policy(saved) == DownloadPolicy(enabled=True, convert=False)
    assert saved.convert is True



@pytest.mark.parametrize("restricted, escapes, expected", [
    ("1\n", True, "weak"),     # Ubuntu's restriction on, yet a sandboxed program got a user namespace
    ("1\n", False, None),      # bwrap-userns-restrict: bubblewrap works, its programs get none
    ("0\n", True, None),       # no restriction on this machine: every program may, nothing to detect
    (None, True, None),         # no such setting (another kernel)
])
def test_a_bubblewrap_profile_that_lets_sandboxed_programs_escape_is_refused(
        monkeypatch, tmp_path, restricted, escapes, expected) -> None:
    setting = tmp_path / "apparmor_restrict_unprivileged_userns"
    if restricted is not None:
        setting.write_text(restricted)
    monkeypatch.setattr(ps, "USERNS_RESTRICT", setting)
    monkeypatch.setattr(ps, "BWRAP_PROBE", ("/bin/sh", "-c", "exit 0"))
    monkeypatch.setattr(ps, "ESCAPE_PROBE", ("/bin/sh", "-c", f"exit {0 if escapes else 1}"))
    problem = asyncio.run(ps.sandbox_problem())
    if expected is None:
        assert problem is None
    else:
        assert problem == ps.BWRAP_WEAK
        assert "/etc/apparmor.d/bwrap" in problem and "bwrap-userns-restrict" in problem


# Ubuntu U3 Amendment A1.4: the Tesseract probe (a fake binary; runs on every OS).
def _fake_tesseract(tmp_path, monkeypatch, languages: list[str] | None, code: int = 0) -> None:
    script = tmp_path / "tesseract"
    listing = "".join(f"{lang}\\n" for lang in languages or [])
    script.write_text(f"#!/bin/sh\nprintf 'List of available languages in \"/usr/share\" ({len(languages or [])}):\\n{listing}'\nexit {code}\n")
    script.chmod(0o755)
    monkeypatch.setattr(ps, "TESSERACT", str(script) if languages is not None else str(tmp_path / "missing"))
    monkeypatch.setattr(ps, "_ocr_state", None)


@pytest.mark.parametrize("languages, code, ready", [
    (["eng", "osd", "vie"], 0, True),
    (["eng", "osd"], 0, False),        # no Vietnamese data
    (["vie"], 0, False),               # no English data
    (["eng", "vie"], 1, False),        # the binary failed
    (None, 0, False),                  # not installed
])
def test_ocr_needs_tesseract_with_vietnamese_and_english(tmp_path, monkeypatch, languages, code, ready) -> None:
    _fake_tesseract(tmp_path, monkeypatch, languages, code)
    assert ps.ocr_warning() is None  # not probed yet: no warning shown
    problem = asyncio.run(ps.ocr_problem())
    assert (problem is None) is ready
    if not ready:
        assert problem == ps.TESSERACT_MISSING and "sudo apt-get install tesseract-ocr tesseract-ocr-vie" in problem
        assert ps.ocr_warning() == ps.TESSERACT_MISSING
    else:
        assert ps.ocr_warning() is None


def test_the_tesseract_probe_runs_once(tmp_path, monkeypatch) -> None:
    _fake_tesseract(tmp_path, monkeypatch, ["eng", "vie"])
    assert asyncio.run(ps.ocr_problem()) is None
    (tmp_path / "tesseract").unlink()
    assert asyncio.run(ps.ocr_problem()) is None  # cached for the process, like the bwrap probe


def test_the_converter_needs_the_bwrap_its_conversions_run(monkeypatch) -> None:
    # The probe runs `bwrap` from PATH (as Codex does); conversions run /usr/bin/bwrap only.
    qualified_linux(monkeypatch)
    assert ps.capabilities("linux").document_converter
    monkeypatch.setattr(ps, "converter_bwrap_present", lambda: False)
    assert not ps.capabilities("linux").document_converter


def test_an_unreadable_os_release_names_no_host(tmp_path) -> None:
    # Every Linux page reads it (capabilities); a bad byte must not raise there.
    bad = tmp_path / "os-release"
    bad.write_bytes(b'ID=ubuntu\nVERSION_ID="24.04\xff"\n')
    host = ps.read_host(bad)
    assert (host.os_id, host.version_id) == ("", "")


def test_the_converter_needs_the_pack_on_macos(monkeypatch) -> None:
    from app import converter_env
    monkeypatch.setattr(converter_env, "_state", converter_env.PackState(None, converter_env.NOT_INSTALLED))
    monkeypatch.setattr(converter_env, "refresh", lambda *a, **k: converter_env._state)
    assert not ps.capabilities("darwin").document_converter
    monkeypatch.setattr(ps, "current_system", lambda: "darwin")
    assert ps.converter_refusal() == converter_env.NOT_INSTALLED


def test_an_unqualified_host_keeps_its_own_refusal_before_the_pack(monkeypatch) -> None:
    from app import converter_env
    monkeypatch.setattr(converter_env, "_state", converter_env.PackState(None, converter_env.NOT_INSTALLED))
    monkeypatch.setattr(ps, "current_system", lambda: "linux")
    monkeypatch.setattr(ps, "_cached_host", lambda: ps.Host("debian", "12", "aarch64"))
    assert ps.converter_refusal() == "The document converter is not available on Linux yet"


def test_turn_policy_tracks_cli_changes_without_settings(tmp_path, monkeypatch):
    import shutil
    from app import converter_env as ce
    from tests.test_converter_env import make_repo, make_generation, sha_of

    repo = make_repo(tmp_path)
    monkeypatch.delenv(ce.OVERRIDE_ENV, raising=False)
    monkeypatch.setattr(ce, "REPO", repo)
    monkeypatch.setattr(ce, "_main_env_ok", False)
    monkeypatch.setattr(ce, "_main_pin", None)
    monkeypatch.setattr(ce, "_home", None)
    monkeypatch.setattr(ps, "current_system", lambda: "darwin")
    ce.configure(tmp_path)
    policy = ps.DownloadPolicy(enabled=True, convert=True)
    assert not ps.turn_download_policy(policy).convert
    generation = make_generation(ce.locations(tmp_path, repo)[0], "gen-cli", sha_of(repo))
    assert ps.turn_download_policy(policy).convert
    shutil.rmtree(generation)
    assert not ps.turn_download_policy(policy).convert


def test_the_switch_is_effective_only_on_linux(monkeypatch) -> None:
    ps.configure_sandbox_off(("codex",), True)
    monkeypatch.setattr(ps, "current_system", lambda: "darwin")
    assert not ps.provider_sandbox_off("codex") and not ps.converter_sandbox_off()
    assert not ps.any_sandbox_off()
    monkeypatch.setattr(ps, "current_system", lambda: "linux")
    assert ps.provider_sandbox_off("codex") and ps.converter_sandbox_off() and ps.any_sandbox_off()
    assert not ps.provider_sandbox_off("claude")


def test_the_policy_is_bound_once_per_process(monkeypatch) -> None:
    """Re-review SO-2: a second, different policy is refused before anything changes."""
    monkeypatch.setattr(ps, "current_system", lambda: "linux")
    ps.configure_sandbox_off((), True)
    ps.configure_sandbox_off((), True)  # the same policy again: fine
    with pytest.raises(RuntimeError, match="already set differently"):
        ps.configure_sandbox_off(("codex",), False)
    assert ps.converter_sandbox_off() and not ps.provider_sandbox_off("codex")


def test_research_admission_applies_the_switch_and_the_model_check_does_not(monkeypatch) -> None:
    host = ps.Host("ubuntu", "24.04", "aarch64")
    monkeypatch.setattr(ps, "current_system", lambda: "linux")
    monkeypatch.setattr(ps, "read_host", lambda: host)
    monkeypatch.setattr(ps, "_sandbox_state", ps.BWRAP_BLOCKED)

    def admit(**kw):
        return asyncio.run(ps.research_admission("codex", "codex-cli 0.175.0", **kw))
    assert ps.BWRAP_BLOCKED in admit()
    ps.configure_sandbox_off(("codex",), False)
    assert admit() is None
    assert ps.BWRAP_BLOCKED in admit(purpose="model_check")
    assert "unsandboxed_providers" not in admit(purpose="model_check")
    monkeypatch.setattr(ps, "read_host", lambda: ps.Host("ubuntu", "22.04", "aarch64"))
    assert "no evidence for Ubuntu 22.04" in admit()


def test_codex_creation_warning_ends_after_opt_out(monkeypatch) -> None:
    monkeypatch.setattr(ps, "current_system", lambda: "linux")
    qualified_linux(monkeypatch, state=ps.BWRAP_BLOCKED)
    assert "unsandboxed_providers" in ps.codex_creation_warning()
    ps.configure_sandbox_off(("codex",), False)
    assert not ps.codex_creation_warning()


def test_opt_out_only_replaces_the_converter_sandbox_requirement(monkeypatch) -> None:
    monkeypatch.setattr(ps, "current_system", lambda: "linux")
    qualified_linux(monkeypatch, state=ps.BWRAP_BLOCKED)
    monkeypatch.setattr(ps, "converter_bwrap_present", lambda: False)
    ps.configure_sandbox_off((), True)
    assert ps.capabilities().document_converter
    assert ps.converter_sentence() == (
        "Documents are converted without a sandbox (config.json unsandboxed_converter): no network or file restrictions."
    )
    monkeypatch.setattr(ps, "LINUX_CONVERTER_QUALIFIED", frozenset())
    assert not ps.capabilities().document_converter
    assert ps.converter_sentence() == "The document converter is not available on Linux yet"


@pytest.mark.parametrize("state", ["ok", ps.BWRAP_BLOCKED])
@pytest.mark.parametrize("enabled", [True, False])
def test_no_switch_can_replace_the_converter_pack(monkeypatch, enabled, state) -> None:
    from app import converter_env

    monkeypatch.setattr(ps, "current_system", lambda: "linux")
    ready = converter_env.ready
    qualified_linux(monkeypatch, state=state)
    monkeypatch.setattr(converter_env, "ready", ready)
    missing = converter_env.PackState(None, converter_env.NOT_INSTALLED)
    monkeypatch.setattr(converter_env, "current_state", lambda: missing)
    ps.configure_sandbox_off((), enabled)
    assert not ps.capabilities().document_converter
    if enabled or state == "ok":
        assert ps.converter_sentence() == converter_env.NOT_INSTALLED


def test_the_image_switch_is_effective_only_on_linux_and_alone(monkeypatch) -> None:
    ps.configure_sandbox_off((), False, images=True)
    monkeypatch.setattr(ps, "current_system", lambda: "darwin")
    assert not ps.images_sandbox_off() and not ps.any_sandbox_off()
    monkeypatch.setattr(ps, "current_system", lambda: "linux")
    assert ps.images_sandbox_off() and ps.any_sandbox_off()
    assert not ps.converter_sandbox_off() and not ps.provider_sandbox_off("codex")


def test_the_converter_switch_never_loosens_images(monkeypatch) -> None:
    monkeypatch.setattr(ps, "current_system", lambda: "linux")
    ps.configure_sandbox_off((), True)
    assert ps.converter_sandbox_off() and not ps.images_sandbox_off()


def test_a_different_image_policy_is_refused_once_bound(monkeypatch) -> None:
    monkeypatch.setattr(ps, "current_system", lambda: "linux")
    ps.configure_sandbox_off((), False, images=True)
    with pytest.raises(RuntimeError, match="already set differently"):
        ps.configure_sandbox_off((), False, images=False)
    assert json.loads(ps.sandbox_policy_json()) == {"providers": [], "converter": False, "images": True}


def test_linux_image_conversion_needs_host_sandbox_and_tools(monkeypatch) -> None:
    monkeypatch.setattr(ps, "current_system", lambda: "linux")
    qualified_linux(monkeypatch)
    monkeypatch.setattr(ps, "vips_present", lambda: True)
    assert ps.image_conversion_ready() and ps.capabilities().image_conversion
    monkeypatch.setattr(ps, "vips_present", lambda: False)
    assert ps.image_host_ready() and not ps.image_conversion_ready()


def test_linux_image_conversion_ignores_the_pack_and_the_converter_switch(monkeypatch) -> None:
    monkeypatch.setattr(ps, "current_system", lambda: "linux")
    qualified_linux(monkeypatch, state="blocked")
    monkeypatch.setattr("app.converter_env.ready", lambda: False)
    monkeypatch.setattr(ps, "vips_present", lambda: True)
    ps.configure_sandbox_off((), True)
    assert not ps.image_conversion_ready()


def test_the_image_switch_replaces_bubblewrap_only(monkeypatch) -> None:
    monkeypatch.setattr(ps, "current_system", lambda: "linux")
    qualified_linux(monkeypatch, state="blocked")
    monkeypatch.setattr(ps, "converter_bwrap_present", lambda: False)
    monkeypatch.setattr(ps, "vips_present", lambda: True)
    ps.configure_sandbox_off((), False, images=True)
    assert ps.image_conversion_ready()
    converter_not_qualified(monkeypatch)
    assert not ps.image_conversion_ready()


def test_linux_image_conversion_works_without_the_converter_pack(monkeypatch) -> None:
    """Review A1 (design D6): image conversion does not need the document converter pack."""
    monkeypatch.setattr(ps, "current_system", lambda: "linux")
    qualified_linux(monkeypatch)
    monkeypatch.setattr("app.converter_env.ready", lambda: False)
    monkeypatch.setattr(ps, "vips_present", lambda: True)
    assert ps.image_conversion_ready() and ps.capabilities().image_conversion
    assert not ps.capabilities().document_converter
