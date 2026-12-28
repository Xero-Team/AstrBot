from astrbot.core.utils.error_redaction import (
    redact_sensitive_text,
    safe_error,
    sanitize_error_text,
)


def test_redact_sensitive_text_removes_credentials_urls_and_absolute_paths():
    text = (
        "api_key=top-secret "
        "Bearer bearer-secret "
        "password=super-secret "
        "https://internal.example.test/private/config "
        "C:\\runtime\\secrets\\config.json "
        "/srv/astrbot/data/config.json"
    )

    redacted = redact_sensitive_text(text)

    for sensitive_value in (
        "top-secret",
        "bearer-secret",
        "super-secret",
        "internal.example.test",
        "C:\\runtime\\secrets\\config.json",
        "/srv/astrbot/data/config.json",
    ):
        assert sensitive_value not in redacted


def test_redact_sensitive_text_can_keep_absolute_paths():
    text = (
        "Bearer bearer-secret "
        "https://internal.example.test/private/config "
        "/srv/astrbot/data/config.json"
    )

    redacted = redact_sensitive_text(text, redact_paths=False)

    assert "bearer-secret" not in redacted
    assert "internal.example.test" not in redacted
    assert "/srv/astrbot/data/config.json" in redacted


def test_redact_sensitive_text_redacts_data_uris():
    payload = "A" * 64
    redacted = redact_sensitive_text(f"failed data:image/gif;base64,{payload}")

    assert payload not in redacted
    assert "data:image" not in redacted
    assert "[REDACTED_URL]" in redacted


def test_redact_sensitive_text_redacts_parameterized_data_uris():
    payload = "B" * 32
    redacted = redact_sensitive_text(
        f"failed data:image/png;charset=utf-8;base64,{payload}"
    )

    assert payload not in redacted
    assert "[REDACTED_URL]" in redacted


def test_redact_sensitive_text_data_uri_pattern_is_linear():
    probe = "data:image/gif" + (";!" * 4000)
    redacted = redact_sensitive_text(f"failed {probe}")

    assert probe not in redacted
    assert "[REDACTED_URL]" in redacted


def test_redact_sensitive_text_does_not_corrupt_ascii_art():
    logo_fragment = r" /  /_\  \       \   \       |  |     |  |"

    assert redact_sensitive_text(logo_fragment) == logo_fragment
    assert redact_sensitive_text("/__user/config.json") == "[REDACTED_PATH]"


def test_sanitize_error_text_strips_controls_and_redacts_detail():
    message = "boom\napi_key=secret-token /srv/private/config.json\x1b[31m"
    cleaned = sanitize_error_text(message)
    assert "\n" not in cleaned
    assert "\x1b" not in cleaned
    assert "secret-token" not in cleaned
    assert "/srv/private/config.json" not in cleaned
    assert "boom" in cleaned


def test_sanitize_error_text_keeps_business_text():
    assert sanitize_error_text("分组 'abc' 不存在") == "分组 'abc' 不存在"


def test_redact_sensitive_text_keeps_token_prose():
    assert redact_sensitive_text("token refresh failed") == "token refresh failed"
    assert redact_sensitive_text("session token expired") == "session token expired"
    assert "credential-shaped-token-value" not in redact_sensitive_text(
        "token credential-shaped-token-value"
    )


def test_redact_sensitive_text_redacts_any_authorization_scheme():
    redacted = redact_sensitive_text("Authorization: token ghp_secretvalue123456")

    assert "ghp_secretvalue123456" not in redacted
    assert "Authorization: token [REDACTED]" == redacted


def test_redact_sensitive_text_redacts_colon_separated_secrets():
    redacted = redact_sensitive_text("password: hunter2 secret: s3cr3t")

    assert "hunter2" not in redacted
    assert "s3cr3t" not in redacted


def test_sanitize_error_text_removes_controls_before_redacting():
    cleaned = sanitize_error_text("pass\nword: hunter2 /srv/private/config.json")

    assert "hunter2" not in cleaned
    assert "\n" not in cleaned


def test_sanitize_error_text_handles_unprintable_message():
    class Unprintable:
        def __str__(self) -> str:
            raise RuntimeError("no str")

        def __repr__(self) -> str:
            raise RuntimeError("no repr")

    assert sanitize_error_text(Unprintable()) == "<unprintable error>"

    class Reprable:
        def __str__(self) -> str:
            raise RuntimeError("no str")

        def __repr__(self) -> str:
            return "Reprable()"

    assert sanitize_error_text(Reprable()) == "Reprable()"


def test_redact_sensitive_text_matches_prefixed_and_escaped_json_keys():
    for text, secret in (
        ('{"client_secret": "abc123"}', "abc123"),
        ('{"db_password": "abc123"}', "abc123"),
        ('{"password": "it\'s secret"}', "it's secret"),
        ('{"password": "ab\\"cd"}', "ab"),
        ('{"openai_api_key": "plainvalue"}', "plainvalue"),
    ):
        redacted = redact_sensitive_text(text)
        assert secret not in redacted
        assert "[REDACTED]" in redacted


def test_redact_sensitive_text_matches_quoted_and_dotenv_values():
    for text, secret in (
        ('password: "hunter2"', "hunter2"),
        ("API_KEY='abc'", "abc"),
        ('db_password = "x"', "x"),
    ):
        redacted = redact_sensitive_text(text)
        assert secret not in redacted
        assert "[REDACTED]" in redacted


def test_redact_sensitive_text_matches_modern_sk_keys():
    for key in (
        "sk-proj-abcdefghijklmnopqrstuvwxyz",
        "sk-ant-api03-abcdefghijklmnop",
    ):
        assert key not in redact_sensitive_text(f"provider failed for {key}")


def test_redact_sensitive_text_preserves_authorization_scheme():
    text = (
        "Authorization: Basic dXNlcjpwYXNz "
        "Bearer ab+/cd== "
        '{"authorization": "Digest opaque-value"}'
    )

    redacted = redact_sensitive_text(text)

    for secret in ("dXNlcjpwYXNz", "ab+/cd==", "opaque-value"):
        assert secret not in redacted
    assert "Basic [REDACTED]" in redacted
    assert "Bearer [REDACTED]" in redacted
    assert "Digest [REDACTED]" in redacted


def test_redact_sensitive_text_does_not_match_unrelated_key_names():
    assert redact_sensitive_text("monkey: banana") == "monkey: banana"
    assert "value" not in redact_sensitive_text("key=value")


def test_redact_sensitive_text_keeps_field_name_prose_readable():
    assert redact_sensitive_text("Missing key: username") == "Missing key: username"
    assert redact_sensitive_text("Missing key: message") == "Missing key: message"


def test_redact_sensitive_text_matches_hyphenated_credential_keys():
    for text, secret in (
        ("x-api-key: abc123", "abc123"),
        ("api-key: abc123", "abc123"),
        ("session-id: abc123", "abc123"),
        ('{"session-id": "abc123"}', "abc123"),
    ):
        redacted = redact_sensitive_text(text)
        assert secret not in redacted
        assert "[REDACTED]" in redacted


def test_redacts_bearer_tokens_in_and_after_query_values():
    message = safe_error(
        "", "api_key=Bearer first-secret&key=value\nBearer second-secret"
    )
    assert "first-secret" not in message
    assert "second-secret" not in message
    assert "\nBearer [REDACTED]" in message
