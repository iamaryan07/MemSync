from __future__ import annotations

import pytest

from app.core.redaction import REDACTED, is_secret_key, redact_data, redact_text


@pytest.mark.parametrize(
    "secret_text",
    [
        "sk-1234567890abcdefghijklmnop",
        "ghp_abcdefghijklmnopqrstuvwxyz0123456789",
        "github_pat_abcdefghijklmnopqrstuvwxyz_0123456789",
        "AKIAIOSFODNN7EXAMPLE",
        "xoxb-1234567890-abcdefghij",
        "AIzaSyA1234567890abcdefghijklmnopqrstuv",
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0In0.signature123",
    ],
)
def test_known_token_formats_are_redacted(secret_text: str) -> None:
    result = redact_text(f"debug value: {secret_text} end")
    assert secret_text not in result
    assert REDACTED in result


def test_private_key_block_is_redacted() -> None:
    block = "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA\n-----END RSA PRIVATE KEY-----"
    result = redact_text(f"key={block}")
    assert "MIIEowIBAAKCAQEA" not in result
    assert REDACTED in result


def test_key_value_and_auth_patterns_are_redacted() -> None:
    result = redact_text(
        'password="hunter2" Authorization: Bearer abcdefghijklmnop '
        "api_key=my-secret-key token: tok_123456789"
    )
    assert "hunter2" not in result
    assert "abcdefghijklmnop" not in result
    assert "my-secret-key" not in result
    assert "tok_123456789" not in result


def test_url_credentials_are_redacted() -> None:
    result = redact_text("postgresql://user:dbpassword@localhost:5432/memsync")
    assert "dbpassword" not in result
    assert "postgresql://user:" in result
    assert REDACTED in result


def test_redaction_is_idempotent() -> None:
    text = "token=abc123456 password=hunter2"
    once = redact_text(text)
    twice = redact_text(once)
    assert once == twice


def test_plain_text_without_secrets_is_unchanged() -> None:
    text = "Implemented JWT authentication in src/auth.js"
    assert redact_text(text) == text


def test_secret_keys_detected() -> None:
    assert is_secret_key("password")
    assert is_secret_key("API-KEY")
    assert is_secret_key("db_password")
    assert is_secret_key("access_token")
    assert not is_secret_key("files_changed")
    assert not is_secret_key("task")


def test_redact_data_recurses_and_masks_secret_keys() -> None:
    payload = {
        "task": "Configured provider with api_key=sk-1234567890abcdefghijklmnop",
        "password": "hunter2",
        "nested": {
            "refresh_token": "refresh-secret",
            "files_changed": ["src/auth.js", "token=abc123456"],
        },
        "count": 3,
        "empty_secret": "",
    }

    result = redact_data(payload)

    assert result["password"] == REDACTED
    assert result["nested"]["refresh_token"] == REDACTED
    assert result["nested"]["files_changed"][0] == "src/auth.js"
    assert "abc123456" not in result["nested"]["files_changed"][1]
    assert "sk-1234567890abcdefghijklmnop" not in result["task"]
    assert result["count"] == 3
    assert result["empty_secret"] == ""
    # Original payload is not mutated.
    assert payload["password"] == "hunter2"
