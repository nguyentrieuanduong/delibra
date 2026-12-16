import itertools
import json
import re

import pytest
from app import config


def write(home, data) -> None:
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.json").write_text(json.dumps(data))


def test_the_sandbox_keys_default_to_on(tmp_path) -> None:
    assert config.unsandboxed_providers(tmp_path) == ()
    assert config.unsandboxed_converter(tmp_path) is False


def test_codex_and_the_converter_can_be_listed(tmp_path) -> None:
    write(tmp_path, {"unsandboxed_providers": ["codex"], "unsandboxed_converter": True})
    assert config.unsandboxed_providers(tmp_path) == ("codex",)
    assert config.unsandboxed_converter(tmp_path) is True


@pytest.mark.parametrize("value, message", [
    ("codex", "must be a list of provider names"),
    (["claude"], "'claude' needs no sandbox switch"),
    (["gemini"], "unknown provider 'gemini' (use codex)"),
    (["codex", "codex"], "lists 'codex' twice"),
])
def test_bad_provider_lists_stop_the_start(tmp_path, value, message) -> None:
    write(tmp_path, {"unsandboxed_providers": value})
    with pytest.raises(ValueError, match=re.escape(message)):  # the messages hold parentheses
        config.unsandboxed_providers(tmp_path)


@pytest.mark.parametrize("value", ["true", 1, None])
def test_a_non_boolean_converter_key_stops_the_start(tmp_path, value) -> None:
    write(tmp_path, {"unsandboxed_converter": value})
    with pytest.raises(ValueError, match="unsandboxed_converter must be true or false"):
        config.unsandboxed_converter(tmp_path)


def test_settings_carry_both_keys(tmp_path, monkeypatch) -> None:
    write(tmp_path, {"unsandboxed_providers": ["codex"], "unsandboxed_converter": True})
    monkeypatch.setenv("DELIBRA_HOME", str(tmp_path))
    settings = config.Settings.from_env()
    assert settings.unsandboxed_providers == ("codex",) and settings.unsandboxed_converter is True


def test_generated_policy_values_accept_only_known_shapes(tmp_path) -> None:
    values = [None, False, True, 0, 1, {}, [], ["codex"], "claude", "codex", "other"]
    for pair in itertools.product(values, repeat=2):
        write(tmp_path, {"unsandboxed_providers": list(pair)})
        with pytest.raises(ValueError, match="config.json unsandboxed_providers"):
            config.unsandboxed_providers(tmp_path)
    for value in values:
        write(tmp_path, {"unsandboxed_converter": value})
        if type(value) is bool:
            assert config.unsandboxed_converter(tmp_path) is value
        else:
            with pytest.raises(ValueError, match="config.json unsandboxed_converter"):
                config.unsandboxed_converter(tmp_path)


def test_the_image_key_defaults_to_sandboxed_and_reads_true(tmp_path) -> None:
    assert config.unsandboxed_images(tmp_path) is False
    write(tmp_path, {"unsandboxed_images": True})
    assert config.unsandboxed_images(tmp_path) is True


@pytest.mark.parametrize("value", ["true", 1, None, [], {}])
def test_a_non_boolean_image_key_stops_the_start(tmp_path, value) -> None:
    write(tmp_path, {"unsandboxed_images": value})
    with pytest.raises(ValueError, match="config.json unsandboxed_images must be true or false"):
        config.unsandboxed_images(tmp_path)


def test_settings_carry_the_image_key_and_go_local_only_on_linux(tmp_path, monkeypatch) -> None:
    write(tmp_path, {"unsandboxed_images": True, "allowed_clients": ["192.168.1.0/24"]})
    monkeypatch.setenv("DELIBRA_HOME", str(tmp_path))
    monkeypatch.setattr("app.platform_support.current_system", lambda: "linux")
    settings = config.Settings.from_env()
    assert settings.unsandboxed_images is True
    assert settings.allowed_clients == ("127.0.0.1/32",) and settings.allowed_hosts == ()
