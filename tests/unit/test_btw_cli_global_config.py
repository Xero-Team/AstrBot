"""Tests for writing a provider preset into a CLI's own global config."""

import json
import os
import tomllib

import pytest

from astrbot.core.agent.btw import cli_global_config as cg


@pytest.fixture
def homes(tmp_path, monkeypatch):
    """Point both CLIs at directories of the test's own."""
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    return tmp_path


PROVIDER = {
    "id": "gw",
    "name": "Gateway",
    "base_url": "https://gw.example",
    "api_key": "sk-secret",
    "model": "opus",
    "wire_api": "responses",
}


def test_an_unknown_cli_is_refused(homes):
    with pytest.raises(ValueError):
        cg.target_path("nope")
    with pytest.raises(ValueError):
        cg.apply_provider("nope", {**PROVIDER, "api_key": ""})


def test_a_provider_without_an_endpoint_or_key_is_refused(homes):
    with pytest.raises(ValueError):
        cg.apply_provider("claude_code", {"id": "a", "base_url": "", "api_key": ""})
    with pytest.raises(ValueError):
        cg.apply_provider("claude_code", {"id": "", "base_url": "https://x"})


def test_claude_writes_the_endpoint_and_keeps_every_other_key(homes):
    path = cg.target_path("claude_code")
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps(
            {
                "env": {"ANTHROPIC_BASE_URL": "https://mine.example", "KEEP": "1"},
                "permissions": {"allow": ["Bash"]},
                "model": "sonnet",
            }
        ),
        encoding="utf-8",
    )

    state = cg.apply_provider("claude_code", {**PROVIDER, "api_key": ""})

    payload = json.loads(path.read_text(encoding="utf-8"))
    # The endpoint AstrBot manages is replaced...
    assert payload["env"]["ANTHROPIC_BASE_URL"] == "https://gw.example"
    assert payload["env"]["ANTHROPIC_MODEL"] == "opus"
    # ...and everything else is exactly as the user left it.
    assert payload["env"]["KEEP"] == "1"
    assert payload["permissions"] == {"allow": ["Bash"]}
    assert payload["model"] == "sonnet"
    assert state.managed is True
    assert state.base_url == "https://gw.example"
    assert state.model == "opus"


def test_a_credential_is_written_only_when_asked_for(homes):
    path = cg.target_path("claude_code")

    cg.apply_provider("claude_code", {**PROVIDER, "api_key": ""})
    assert (
        "ANTHROPIC_AUTH_TOKEN"
        not in json.loads(path.read_text(encoding="utf-8"))["env"]
    )

    state = cg.apply_provider("claude_code", PROVIDER)
    env = json.loads(path.read_text(encoding="utf-8"))["env"]
    assert env["ANTHROPIC_AUTH_TOKEN"] == "sk-secret"
    assert state.has_credential is True
    if os.name != "nt":
        # A file holding a key is readable by its owner alone.  Windows does not
        # model the POSIX bits, so the check only means something elsewhere.
        assert path.stat().st_mode & 0o077 == 0


def test_a_state_never_carries_the_credential(homes):
    cg.apply_provider("claude_code", PROVIDER)
    state = cg.read_state("claude_code")
    assert "sk-secret" not in repr(state)


def test_an_unasked_credential_is_removed_rather_than_left_behind(homes):
    cg.apply_provider("claude_code", PROVIDER)
    cg.apply_provider("claude_code", {**PROVIDER, "api_key": ""})
    env = json.loads(cg.target_path("claude_code").read_text(encoding="utf-8"))["env"]
    assert "ANTHROPIC_AUTH_TOKEN" not in env


def test_the_first_write_backs_the_file_up_once(homes):
    path = cg.target_path("claude_code")
    path.parent.mkdir(parents=True)
    original = json.dumps({"env": {"KEEP": "1"}})
    path.write_text(original, encoding="utf-8")

    cg.apply_provider("claude_code", {**PROVIDER, "api_key": ""})
    backup = path.with_name(path.name + cg.BACKUP_SUFFIX)
    assert backup.read_text(encoding="utf-8") == original

    # A second write does not clobber the original with AstrBot's own output.
    cg.apply_provider("claude_code", {**PROVIDER, "base_url": "https://other.example"})
    assert backup.read_text(encoding="utf-8") == original


def test_codex_keeps_the_users_comments_and_keys(homes):
    path = cg.target_path("codex")
    path.parent.mkdir(parents=True)
    path.write_text(
        '# my own settings\nmodel = "gpt-5"\n\n[mcp_servers.mine]\ncommand = "npx"\n',
        encoding="utf-8",
    )

    state = cg.apply_provider("codex", PROVIDER)

    text = path.read_text(encoding="utf-8")
    # The user's comments and unrelated tables survive; the selected provider's
    # model replaces the user's top-level model without creating duplicate keys.
    assert "# my own settings" in text
    assert 'model = "gpt-5"' not in text
    assert 'model = "opus"' in text
    assert "[mcp_servers.mine]" in text
    assert cg.CODEX_MANAGED_BEGIN in text and cg.CODEX_MANAGED_END in text
    assert 'base_url = "https://gw.example"' in text
    assert state.managed is True
    assert state.base_url == "https://gw.example"

    # The credential goes in auth.json under the name the section points at.
    auth = json.loads(
        (cg.codex_home() / cg.CODEX_AUTH_FILE).read_text(encoding="utf-8")
    )
    assert auth[cg.credential_env_name("gw")] == "sk-secret"
    assert "sk-secret" not in text


def test_codex_unicode_values_round_trip_in_current_state(homes):
    provider = {
        **PROVIDER,
        "model": '模型-🚀 "A"',
        "base_url": "https://gw.example/地址",
    }
    state = cg.apply_provider("codex", provider)
    parsed = tomllib.loads(state.path.read_text(encoding="utf-8"))
    assert state.model == parsed["model"] == provider["model"]
    assert state.base_url == provider["base_url"]
    assert state.has_credential


def test_existing_codex_unicode_escapes_are_decoded(homes):
    path = cg.target_path("codex")
    path.parent.mkdir(parents=True)
    model = '模型-"A"'
    endpoint = "https://gw.example/地址"
    path.write_text(
        f"{cg.CODEX_MANAGED_BEGIN}\n"
        f"model = {json.dumps(model)} # legacy preset\n"
        f"[model_providers.{cg.CODEX_PROVIDER_ID}]\n"
        f"base_url = {json.dumps(endpoint)}\n"
        f"{cg.CODEX_MANAGED_END}\n",
        encoding="utf-8",
    )
    state = cg.read_state("codex")
    assert state.model == model
    assert state.base_url == endpoint


def test_a_second_switch_keeps_the_users_top_level_keys_and_tables(homes):
    path = cg.target_path("codex")
    path.parent.mkdir(parents=True)
    path.write_text(
        '# my own settings\ntheme = "dark"\n\n[mcp_servers.mine]\ncommand = "npx"\n',
        encoding="utf-8",
    )

    cg.apply_provider("codex", PROVIDER)
    cg.apply_provider("codex", {**PROVIDER, "base_url": "https://second.example"})

    text = path.read_text(encoding="utf-8")
    assert "# my own settings" in text
    assert 'theme = "dark"' in text
    assert "[mcp_servers.mine]" in text
    assert text.count(cg.CODEX_MANAGED_BEGIN) == 1
    assert 'base_url = "https://second.example"' in text

    parsed = tomllib.loads(text)
    assert parsed["theme"] == "dark"
    assert parsed["model"] == "opus"
    assert parsed["model_provider"] == cg.CODEX_PROVIDER_ID
    assert parsed["mcp_servers"]["mine"]["command"] == "npx"


def test_a_multiline_array_is_not_mistaken_for_a_table(homes):
    path = cg.target_path("codex")
    path.parent.mkdir(parents=True)
    path.write_text(
        'matrix = [\n  [1, 2],\n  [3, 4],\n]\n\n[mcp_servers.mine]\ncommand = "npx"\n',
        encoding="utf-8",
    )

    cg.apply_provider("codex", PROVIDER)
    cg.apply_provider("codex", {**PROVIDER, "base_url": "https://second.example"})

    parsed = tomllib.loads(path.read_text(encoding="utf-8"))
    assert parsed["matrix"] == [[1, 2], [3, 4]]
    assert parsed["mcp_servers"]["mine"]["command"] == "npx"


def test_a_conflicting_key_after_a_multiline_array_is_replaced(homes):
    path = cg.target_path("codex")
    path.parent.mkdir(parents=True)
    path.write_text(
        'matrix = [\n  [1, 2],\n]\nmodel = "user-model"\n\n'
        '[mcp_servers.mine]\ncommand = "npx"\n',
        encoding="utf-8",
    )

    cg.apply_provider("codex", PROVIDER)

    parsed = tomllib.loads(path.read_text(encoding="utf-8"))
    assert parsed["model"] == "opus"
    assert parsed["matrix"] == [[1, 2]]
    assert parsed["mcp_servers"]["mine"]["command"] == "npx"


def test_rewriting_replaces_the_section_instead_of_stacking_it(homes):
    path = cg.target_path("codex")
    cg.apply_provider("codex", {**PROVIDER, "api_key": ""})
    cg.apply_provider("codex", {**PROVIDER, "base_url": "https://second.example"})
    text = path.read_text(encoding="utf-8")
    assert text.count(cg.CODEX_MANAGED_BEGIN) == 1
    second = "https://second.example"
    first = "https://gw.example"
    assert f'base_url = "{second}"' in text
    assert f'"{first}"' not in text


def test_a_truncated_section_is_left_alone(homes):
    path = cg.target_path("codex")
    path.parent.mkdir(parents=True)
    # No closing marker: AstrBot cannot know where the section ended, so it must
    # not guess and swallow the rest of the file.
    path.write_text(
        f'{cg.CODEX_MANAGED_BEGIN}\nbase_url = "https://x.example"\n[user]\n',
        encoding="utf-8",
    )
    state = cg.read_state("codex")
    assert state.managed is False


def test_a_truncated_section_refuses_the_write_rather_than_doubling_it(homes):
    path = cg.target_path("codex")
    path.parent.mkdir(parents=True)
    original = f'{cg.CODEX_MANAGED_BEGIN}\nbase_url = "https://x.example"\n[user]\n'
    path.write_text(original, encoding="utf-8")

    # Leaving the orphan alone is not enough on its own: prepending a complete
    # section in front of it would keep the orphan for good, and the next
    # rewrite would strip only the section it wrote.
    with pytest.raises(ValueError):
        cg.apply_provider("codex", PROVIDER)

    assert path.read_text(encoding="utf-8") == original
    assert not path.with_name(path.name + cg.BACKUP_SUFFIX).exists()


def test_an_unparseable_json_file_is_left_alone_rather_than_replaced(homes):
    path = cg.target_path("claude_code")
    path.parent.mkdir(parents=True)
    path.write_text("{ this is not json", encoding="utf-8")

    # The file holds settings that are not AstrBot's, and failing to read it is
    # not a reason to discard them: a backup would only make the loss
    # recoverable, so the switch is refused before anything is written.
    with pytest.raises(ValueError):
        cg.apply_provider("claude_code", {**PROVIDER, "api_key": ""})

    assert path.read_text(encoding="utf-8") == "{ this is not json"
    assert not path.with_name(path.name + cg.BACKUP_SUFFIX).exists()


def test_a_json_array_is_not_replaced_by_an_object(homes):
    path = cg.target_path("claude_code")
    path.parent.mkdir(parents=True)
    path.write_text('["not", "an", "object"]', encoding="utf-8")

    with pytest.raises(ValueError):
        cg.apply_provider("claude_code", {**PROVIDER, "api_key": ""})

    assert path.read_text(encoding="utf-8") == '["not", "an", "object"]'


def test_a_broken_codex_auth_file_is_refused_before_the_config_is_written(homes):
    config = cg.target_path("codex")
    config.parent.mkdir(parents=True)
    auth = cg.codex_home() / cg.CODEX_AUTH_FILE
    auth.write_text("{not json", encoding="utf-8")

    # Running the switch in two steps would leave the config written and the
    # credential not; both files are read before either is written.
    with pytest.raises(ValueError):
        cg.apply_provider("codex", PROVIDER)

    assert not config.exists()
    assert auth.read_text(encoding="utf-8") == "{not json"


def test_removing_restores_what_the_user_had(homes):
    path = cg.target_path("claude_code")
    path.parent.mkdir(parents=True)
    original = json.dumps({"env": {"KEEP": "1"}, "permissions": {}}, indent=2) + "\n"
    path.write_text(original, encoding="utf-8")

    cg.apply_provider("claude_code", PROVIDER)
    assert cg.read_state("claude_code").managed is True

    state = cg.remove_provider("claude_code")
    assert path.read_text(encoding="utf-8") == original
    assert state.managed is False
    assert not path.with_name(path.name + cg.BACKUP_SUFFIX).exists()


def test_removing_without_a_backup_takes_only_astrbots_keys(homes):
    path = cg.target_path("claude_code")
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps({"env": {"KEEP": "1", "ANTHROPIC_BASE_URL": "https://gw.example"}}),
        encoding="utf-8",
    )
    path.with_name(path.name + cg.BACKUP_SUFFIX).unlink(missing_ok=True)

    cg.remove_provider("claude_code")

    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["env"] == {"KEEP": "1"}


def test_removing_a_codex_preset_drops_the_section_and_the_credential(homes):
    path = cg.target_path("codex")
    path.parent.mkdir(parents=True)
    path.write_text('# mine\nmodel = "gpt-5"\n', encoding="utf-8")

    cg.apply_provider("codex", PROVIDER)
    cg.remove_provider("codex")

    text = path.read_text(encoding="utf-8")
    assert cg.CODEX_MANAGED_BEGIN not in text
    assert "# mine" in text
    auth = cg.codex_home() / cg.CODEX_AUTH_FILE
    assert not auth.exists()


def test_a_missing_file_reports_absent_rather_than_raising(homes):
    state = cg.read_state("claude_code")
    assert state.exists is False
    assert state.managed is False
    assert state.has_credential is False


def test_codex_managed_block_keeps_user_toml_parseable(homes):
    import tomllib

    path = cg.target_path("codex")
    path.parent.mkdir(parents=True)
    path.write_text(
        'model = "gpt-5"\nmodel_provider = "openai"\n\n'
        '[mcp_servers.mine]\ncommand = "npx"\n',
        encoding="utf-8",
    )

    cg.apply_provider("codex", PROVIDER)

    text = path.read_text(encoding="utf-8")
    parsed = tomllib.loads(text)
    assert parsed["model_provider"] == cg.CODEX_PROVIDER_ID
    assert parsed["model_providers"][cg.CODEX_PROVIDER_ID]["base_url"] == (
        "https://gw.example"
    )
    assert parsed["mcp_servers"]["mine"]["command"] == "npx"
    assert text.count("model_provider =") == 1


@pytest.mark.parametrize("cli", cg.CODING_GLOBAL_AGENT_TYPES)
@pytest.mark.parametrize("switches", [0, 1, 2])
@pytest.mark.parametrize("exists", [False, True])
def test_remove_recovers_the_original_after_any_number_of_switches(
    homes, cli, switches, exists
):
    path = cg.target_path(cli)
    original = b'{"lang":"en"}\r\n' if cli == "claude_code" else b'lang = "en"\r\n'
    if exists:
        path.parent.mkdir(parents=True)
        path.write_bytes(original)
    for n in range(switches):
        state = cg.apply_provider(cli, {**PROVIDER, "id": f"p{n}", "model": f"m{n}"})
        assert state.backed_up is exists
    state = cg.remove_provider(cli)
    assert not state.managed
    assert not state.backed_up
    assert path.exists() is exists
    if exists:
        assert path.read_bytes() == original
    assert not list(path.parent.glob(f"*{cg.CREATED_SUFFIX}"))
    if cli == "codex" and switches:
        auth = path.with_name(cg.CODEX_AUTH_FILE)
        assert not auth.exists()
        assert not auth.with_name(auth.name + cg.BACKUP_SUFFIX).exists()


@pytest.mark.parametrize("cli", cg.CODING_GLOBAL_AGENT_TYPES)
def test_switching_a_created_file_preserves_later_unrelated_edits(homes, cli):
    path = cg.target_path(cli)
    cg.apply_provider(cli, PROVIDER)
    if cli == "claude_code":
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload["env"]["KEEP"] = "1"
        path.write_text(json.dumps(payload), encoding="utf-8")
    else:
        with path.open("a", encoding="utf-8") as stream:
            stream.write('[user]\nkeep = "1"\n')
    cg.apply_provider(cli, {**PROVIDER, "model": "other"})
    assert not cg.remove_provider(cli).managed
    text = path.read_text(encoding="utf-8")
    if cli == "claude_code":
        assert json.loads(text) == {"env": {"KEEP": "1"}}
    else:
        assert tomllib.loads(text) == {"user": {"keep": "1"}}


def test_an_independent_claude_model_choice_is_not_a_managed_preset(homes):
    path = cg.target_path("claude_code")
    path.parent.mkdir(parents=True)
    original = b'{"env":{"ANTHROPIC_MODEL":"manual"}}'
    path.write_bytes(original)
    assert not cg.read_state("claude_code").managed
    assert not cg.remove_provider("claude_code").managed
    assert path.read_bytes() == original


def test_codex_preserves_quoted_keys_in_other_scopes_and_multiline_text(homes):
    path = cg.target_path("codex")
    path.parent.mkdir(parents=True)
    original = (
        '"model" = "old"\n'
        "'model_provider' = 'other'\n"
        'instructions = """\nmodel = "leave alone"\n"""\n'
        '[other]\n"model" = "nested"\n'
    )
    path.write_text(original, encoding="utf-8")
    cg.apply_provider("codex", PROVIDER)
    parsed = tomllib.loads(path.read_text(encoding="utf-8"))
    assert parsed["model"] == PROVIDER["model"]
    assert parsed["model_provider"] == cg.CODEX_PROVIDER_ID
    assert parsed["other"]["model"] == "nested"
    assert parsed["instructions"] == tomllib.loads(original)["instructions"]
    cg.remove_provider("codex")
    assert path.read_text(encoding="utf-8") == original


@pytest.mark.parametrize(
    "original",
    ['model = "unterminated\n', '[model_providers.astrbot_btw]\nname = "mine"\n'],
)
def test_invalid_input_or_conflicting_output_does_not_touch_either_file(
    homes, original
):
    path = cg.target_path("codex")
    path.parent.mkdir(parents=True)
    path.write_text(original, encoding="utf-8")
    with pytest.raises(ValueError):
        cg.apply_provider("codex", PROVIDER)
    assert path.read_text(encoding="utf-8") == original
    assert list(path.parent.iterdir()) == [path]


def test_a_legacy_codex_file_is_taken_back_whole(homes):
    """A Codex file an earlier version created carries its managed markers."""
    path = cg.target_path("codex")
    path.parent.mkdir(parents=True)
    layer = cg.codex_provider_toml(
        "https://old.example", "old", cg.credential_env_name("old")
    )
    path.write_text(
        f"{cg.CODEX_MANAGED_BEGIN}\n{layer}\n{cg.CODEX_MANAGED_END}\n",
        encoding="utf-8",
    )

    cg.apply_provider("codex", PROVIDER)
    assert not path.with_name(path.name + cg.BACKUP_SUFFIX).exists()

    state = cg.remove_provider("codex")
    assert not state.managed
    assert not path.exists()
    assert not list(path.parent.glob(f"*{cg.CREATED_SUFFIX}"))


def test_claude_managed_keys_without_evidence_are_backed_up_and_restored(homes):
    """A user's file holding only managed keys is not inferred to be generated."""
    path = cg.target_path("claude_code")
    path.parent.mkdir(parents=True)
    original = json.dumps(
        {
            "env": {
                "ANTHROPIC_BASE_URL": "https://old.example",
                "ANTHROPIC_MODEL": "old",
                "ANTHROPIC_AUTH_TOKEN": "old-key",
            }
        }
    )
    path.write_text(original, encoding="utf-8")

    cg.apply_provider("claude_code", PROVIDER)
    assert (
        path.with_name(path.name + cg.BACKUP_SUFFIX).read_text(encoding="utf-8")
        == original
    )
    assert not path.with_name(path.name + cg.CREATED_SUFFIX).exists()

    state = cg.remove_provider("claude_code")
    assert not state.backed_up
    assert path.read_text(encoding="utf-8") == original
    assert not path.with_name(path.name + cg.BACKUP_SUFFIX).exists()
    assert not path.with_name(path.name + cg.CREATED_SUFFIX).exists()


def test_a_claude_created_file_keeps_take_back_after_the_base_url_is_removed(homes):
    path = cg.target_path("claude_code")
    cg.apply_provider("claude_code", PROVIDER)
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["env"].pop("ANTHROPIC_BASE_URL")
    path.write_text(json.dumps(payload), encoding="utf-8")

    assert cg.read_state("claude_code").managed is True

    state = cg.remove_provider("claude_code")
    assert not state.managed
    assert not path.exists()


def test_a_claude_managed_file_stays_take_backable_without_the_base_url(homes):
    path = cg.target_path("claude_code")
    path.parent.mkdir(parents=True)
    original = json.dumps({"env": {"KEEP": "1"}, "permissions": {"allow": ["Bash"]}})
    path.write_text(original, encoding="utf-8")
    cg.apply_provider("claude_code", PROVIDER)
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["env"].pop("ANTHROPIC_BASE_URL")
    path.write_text(json.dumps(payload), encoding="utf-8")

    assert cg.read_state("claude_code").managed is True

    cg.remove_provider("claude_code")
    assert path.read_text(encoding="utf-8") == original


def test_a_created_marker_survives_a_failure_after_the_target_is_replaced(
    homes, monkeypatch
):
    path = cg.target_path("claude_code")
    original_fsync = cg._fsync_directory
    calls = 0

    def fail_after_replacement(directory):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("directory fsync failed")
        original_fsync(directory)

    monkeypatch.setattr(cg, "_fsync_directory", fail_after_replacement)
    with pytest.raises(OSError):
        cg._write_managed_file(path, '{"env": {}}\n', private=False)

    assert path.is_file()
    assert cg._created_path(path).is_file()


def test_a_failed_codex_switch_restores_both_files_and_markers(homes, monkeypatch):
    path = cg.target_path("codex")
    path.parent.mkdir(parents=True)
    original_config = b'# mine\nmodel = "gpt-5"\n'
    path.write_bytes(original_config)
    auth_path = cg.codex_home() / cg.CODEX_AUTH_FILE
    original_auth = b'{"OPENAI_API_KEY": "user-key"}\n'
    auth_path.write_bytes(original_auth)

    def fail_credentials(env_key, api_key):
        raise OSError("auth file failed")

    monkeypatch.setattr(cg, "_apply_codex_credential", fail_credentials)
    with pytest.raises(OSError):
        cg.apply_provider("codex", PROVIDER)

    assert path.read_bytes() == original_config
    assert auth_path.read_bytes() == original_auth
    assert not cg._backup_path(path).exists()
    assert not cg._created_path(path).exists()
    assert not cg._created_path(auth_path).exists()


def test_a_failed_codex_switch_removes_a_new_config_and_marker(homes, monkeypatch):
    path = cg.target_path("codex")
    auth_path = cg.codex_home() / cg.CODEX_AUTH_FILE

    def fail_credentials(env_key, api_key):
        raise OSError("auth file failed")

    monkeypatch.setattr(cg, "_apply_codex_credential", fail_credentials)
    with pytest.raises(OSError):
        cg.apply_provider("codex", PROVIDER)

    assert not path.exists()
    assert not auth_path.exists()
    assert not cg._created_path(path).exists()
    assert not cg._created_path(auth_path).exists()
    assert not cg._backup_path(path).exists()


def test_a_failed_codex_take_back_keeps_the_managed_config_and_credential(
    homes, monkeypatch
):
    path = cg.target_path("codex")
    cg.apply_provider("codex", PROVIDER)
    managed = path.read_bytes()
    auth_path = cg.codex_home() / cg.CODEX_AUTH_FILE
    managed_auth = auth_path.read_bytes()

    def fail_drop():
        raise OSError("auth file failed")

    monkeypatch.setattr(cg, "_drop_stored_credentials", fail_drop)
    with pytest.raises(OSError):
        cg.remove_provider("codex")

    assert path.read_bytes() == managed
    assert auth_path.read_bytes() == managed_auth
    assert cg._created_path(path).is_file()
    assert cg.read_state("codex").managed is True
    assert cg.read_state("codex").has_credential is True


def test_a_failed_codex_take_back_restores_the_backup_and_credentials(
    homes, monkeypatch
):
    path = cg.target_path("codex")
    path.parent.mkdir(parents=True)
    original = b'# mine\nmodel = "gpt-5"\n'
    path.write_bytes(original)
    cg.apply_provider("codex", PROVIDER)
    managed = path.read_bytes()
    auth_path = cg.codex_home() / cg.CODEX_AUTH_FILE
    managed_auth = auth_path.read_bytes()

    def fail_drop():
        raise OSError("auth file failed")

    monkeypatch.setattr(cg, "_drop_stored_credentials", fail_drop)
    with pytest.raises(OSError):
        cg.remove_provider("codex")

    assert path.read_bytes() == managed
    assert auth_path.read_bytes() == managed_auth
    assert cg._backup_path(path).is_file()
    assert cg.read_state("codex").managed is True


def test_switches_for_one_target_wait_for_the_process_lock(homes, monkeypatch):
    import threading
    import time

    path = cg.target_path("codex")
    lock_path = cg._lock_path(path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    from filelock import FileLock

    started = threading.Event()
    finished = threading.Event()

    def switch():
        started.set()
        cg.apply_provider("codex", PROVIDER)
        finished.set()

    with FileLock(lock_path, fallback_to_soft=False, preserve_lock_file=True):
        worker = threading.Thread(target=switch)
        worker.start()
        assert started.wait(1)
        time.sleep(0.1)
        assert not finished.is_set()
    worker.join(timeout=5)
    assert finished.is_set()
    assert cg.read_state("codex").managed is True


def test_first_time_codex_switch_in_threads_keeps_the_backup_original(homes):
    import threading

    path = cg.target_path("codex")
    path.parent.mkdir(parents=True)
    original = b'# mine\nmodel = "gpt-5"\n'
    path.write_bytes(original)
    errors: list[BaseException] = []

    def switch(index: int):
        try:
            cg.apply_provider("codex", {**PROVIDER, "id": f"p{index}"})
        except BaseException as exc:  # pragma: no cover - reported below
            errors.append(exc)

    threads = [threading.Thread(target=switch, args=(index,)) for index in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert not errors
    assert cg._backup_path(path).read_bytes() == original
    assert cg.remove_provider("codex").managed is False
    assert path.read_bytes() == original


def test_a_legacy_codex_file_keeps_user_content_without_astrbot_section(homes):
    path = cg.target_path("codex")
    path.parent.mkdir(parents=True)
    layer = cg.codex_provider_toml(
        "https://old.example", "old", cg.credential_env_name("old")
    )
    user_table = '[mcp_servers.mine]\ncommand = "npx"\n'
    path.write_text(
        f"{cg.CODEX_MANAGED_BEGIN}\n{layer}\n{cg.CODEX_MANAGED_END}\n\n{user_table}",
        encoding="utf-8",
    )

    cg.apply_provider("codex", PROVIDER)
    cg.remove_provider("codex")

    assert path.read_text(encoding="utf-8") == user_table


def test_an_existing_auth_file_is_left_in_place_without_a_backup(homes):
    auth_path = cg.codex_home() / cg.CODEX_AUTH_FILE
    auth_path.parent.mkdir(parents=True)
    auth_path.write_text(json.dumps({"OPENAI_API_KEY": "user-key"}), encoding="utf-8")

    cg.apply_provider("codex", PROVIDER)
    assert not auth_path.with_name(auth_path.name + cg.BACKUP_SUFFIX).exists()

    cg.remove_provider("codex")
    assert json.loads(auth_path.read_text(encoding="utf-8")) == {
        "OPENAI_API_KEY": "user-key"
    }


def test_a_dotted_model_table_is_refused_not_dropped(homes):
    path = cg.target_path("codex")
    path.parent.mkdir(parents=True)
    original = 'model.name = "nested"\n'
    path.write_text(original, encoding="utf-8")

    with pytest.raises(ValueError):
        cg.apply_provider("codex", PROVIDER)
    assert path.read_text(encoding="utf-8") == original


def test_a_dotted_model_table_is_kept_when_astrbot_sets_no_model(homes):
    path = cg.target_path("codex")
    path.parent.mkdir(parents=True)
    path.write_text('model.name = "nested"\n', encoding="utf-8")

    cg.apply_provider("codex", {**PROVIDER, "model": ""})

    parsed = tomllib.loads(path.read_text(encoding="utf-8"))
    assert parsed["model"]["name"] == "nested"
