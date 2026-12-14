"""Table-driven redaction matrix (pre-release review B1, H1, M1).

Every secret row must lose its secret value on both paths: redact_secrets (write-time backstop and
query time) and desensitize (live capture). Every keep row must come back unchanged, so the rules
do not eat ordinary text. All values are synthetic.
"""
from __future__ import annotations

import pytest

from penpal.foundation.desensitizer import desensitize, mask_emails, redact_documents, redact_secrets

PEM_BODY = "b3BlbnNzaC1rZXktdjEAAAAABG5vbmUAAAAEbm9uZQAAAAAAAAABAAAAMwAAAAtzc2gtZW"
PEM = (
    "-----BEGIN OPENSSH PRIVATE KEY-----\n"
    f"{PEM_BODY}\n"
    "QyNTUxOQAAACBzZWNyZXRib2R5bGluZXNlY3JldGJvZHlsaW5lc2VjcmV0\n"
    "-----END OPENSSH PRIVATE KEY-----"
)
PGP = (
    "-----BEGIN PGP PRIVATE KEY BLOCK-----\n\n"
    "lQOYBGVzZWNyZXRwZ3Bib2R5bGluZXNlY3JldHBncGJvZHlsaW5l\n"
    "=AbCd\n"
    "-----END PGP PRIVATE KEY BLOCK-----"
)

# (case id, text, secret substring that must be gone, text that must survive)
SECRETS = [
    ("pem_openssh", f"key:\n{PEM}\nafter", PEM_BODY, "after"),
    ("pem_rsa", PEM.replace("OPENSSH", "RSA"), PEM_BODY, None),
    ("pgp_private_block", f"here {PGP} done", "lQOYBGVzZWNyZXRwZ3Bib2R5", "done"),
    ("json_quoted_key", '{"api_key": "AbCdEf123456Secret"}', "AbCdEf123456Secret", None),
    ("json_single_quoted", "{'password': 'hunter2hunter2'}", "hunter2hunter2", None),
    ("json_client_secret", '"client_secret":"cs_9f8e7d6c5b4a"', "cs_9f8e7d6c5b4a", None),
    ("env_export_aws", "export AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMIK7MDENGbPxRfiCYEXAMPLEKEY", "wJalrXUtnFEMI", "AWS_SECRET_ACCESS_KEY"),
    ("env_db_password", "DB_PASSWORD=Sup3rS3cret!", "Sup3rS3cret", "DB_PASSWORD"),
    ("env_quoted", 'GITHUB_TOKEN="ghx1234567890abcdef"', "ghx1234567890abcdef", "GITHUB_TOKEN"),
    ("env_api_key", "OPENROUTER_API_KEY=or-v1-abcdef0123456789", "or-v1-abcdef0123456789", None),
    ("mysql_inline_p", "mysql -u root -pS3cr3tDbPass mydb", "S3cr3tDbPass", "mysql -u root"),
    ("mysqldump_inline_p", "mysqldump -h db -uadmin -pPa55word prod > x.sql", "Pa55word", None),
    ("password_flag", "psql --password S3cretPgPw -h localhost", "S3cretPgPw", None),
    ("curl_user", "curl -u admin:Curl5ecret https://api.example.com", "Curl5ecret", "https://api.example.com"),
    ("sshpass", "sshpass -p 'R00tPass' ssh host", "R00tPass", "ssh host"),
    ("url_userinfo_pg", "postgres://admin:S3cretPw@db.internal:5432/app", "S3cretPw", "db.internal:5432/app"),
    ("url_userinfo_https", "git clone https://bob:tok3nValue9@github.com/acme/repo.git", "tok3nValue9", "github.com/acme/repo.git"),
    # Bare API keys pasted into AI chats (reported by a caller: two such keys reached the database raw).
    ("openai_project_key", "use sk-proj-EXAMPLEexample0000example ok", "EXAMPLEexample0000example", "ok"),
    ("openai_key_after_cjk", "我的key是sk-EXAMPLEexample0000example，别外传", "EXAMPLEexample0000example", "别外传"),
    ("tavily_key", "search with tvly-EXAMPLEexample00000 here", "EXAMPLEexample00000", "here"),
    ("tavily_dev_key", "tvly-dev-EXAMPLEexample00000", "EXAMPLEexample00000", None),
    ("tavily_key_after_cjk", "密钥tvly-EXAMPLEexample00000，记得删", "EXAMPLEexample00000", "记得删"),
    ("as_sk_key", "export key as_sk_EXAMPLEexample00000 now", "EXAMPLEexample00000", "now"),
    ("as_sk_key_after_cjk", "用这个as_sk_EXAMPLEexample00000就行", "EXAMPLEexample00000", "就行"),
    ("basic_auth_header", "Authorization: Basic YWRtaW46c2VjcmV0cGFzc3dvcmQ=", "YWRtaW46c2VjcmV0cGFzc3dvcmQ", None),
    ("stripe_live", "charge with sk_live_EXAMPLE00000", "sk_live_EXAMPLE00000", "charge with"),
    ("stripe_restricted", "rk_test_EXAMPLE00000", "rk_test_EXAMPLE00000", None),
    ("github_oauth", "token gho_16C7e42F292c6912E7710c838347Ae178B4a", "gho_16C7e42F292c6912E7710c838347Ae178B4a", None),
    ("github_server", "ghs_16C7e42F292c6912E7710c838347Ae178B4a", "ghs_16C7e42F292c6912E7710c838347Ae178B4a", None),
    ("github_user_to_server", "ghu_16C7e42F292c6912E7710c838347Ae178B4a", "ghu_16C7e42F292c6912E7710c838347Ae178B4a", None),
    ("slack_bot", "xoxb-1234567890-0987654321-AbCdEfGhIjKl", "xoxb-1234567890-0987654321", None),
    ("slack_app", "xapp-1-A0123456789-1234567890123-abcdef0123456789", "xapp-1-A0123456789", None),
    ("google_api", "key AIzaSyA1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q", "AIzaSyA1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q", None),
    ("npm_token", "npm_AbCdEfGhIjKlMnOpQrStUvWxYz0123456789", "npm_AbCdEfGhIjKlMnOpQrStUvWxYz0123456789", None),
    ("huggingface", "hf_AbCdEfGhIjKlMnOpQrStUvWxYz01234567", "hf_AbCdEfGhIjKlMnOpQrStUvWxYz01234567", None),
    ("aws_temp_key", "ASIAIOSFODNN7EXAMPLE", "ASIAIOSFODNN7EXAMPLE", None),
    ("url_param_sig", "https://cdn.example.com/f?X-Amz-Signature=abcdef0123456789&x=1", "abcdef0123456789", "cdn.example.com"),
    ("url_param_code", "https://app.example.com/cb?code=4/0AbCdEfOauthCode&state=s", "4/0AbCdEfOauthCode", None),
    ("penpal_token", "PENPAL_TOKEN=kp_" + "A" * 43, "kp_" + "A" * 43, None),
]

KEEP = [
    ("prose_tokens", "The model has a max of 4096 tokens per request."),
    ("max_tokens_env", "MAX_TOKENS=4096"),
    ("token_count", "token_count = 12"),
    ("password_path_env", "PASSWORD_FILE_PATH=/etc/app/pw"),
    ("find_print", "find . -name '*.py' -print"),
    ("docker_password_stdin", "docker login --password-stdin ghcr.io"),
    ("ssh_remote", "git@github.com:acme/repo.git"),
    ("plain_url", "https://example.com/docs/page?id=42"),
    ("basic_prose", "Basic understanding of Python is enough."),
    ("short_sk_word", "sk_live is a prefix we check for"),
]


@pytest.mark.parametrize("case,text,secret,survivor", SECRETS, ids=[c[0] for c in SECRETS])
def test_redact_secrets_removes_secret(case, text, secret, survivor):
    out = redact_secrets(text)
    assert secret not in out
    assert "[REDACTED]" in out
    if survivor:
        assert survivor in out
    assert redact_secrets(out) == out  # idempotent: re-running a backfill changes nothing


@pytest.mark.parametrize("case,text,secret,survivor", SECRETS, ids=[c[0] for c in SECRETS])
def test_desensitize_removes_secret(case, text, secret, survivor):
    out = desensitize(text, redact_shell=False)
    assert secret not in out


@pytest.mark.parametrize("case,text", KEEP, ids=[c[0] for c in KEEP])
def test_redact_secrets_keeps_ordinary_text(case, text):
    assert redact_secrets(text) == text


def test_desensitize_pem_body_never_survives_live_capture():
    """B1: the live path redacted only the BEGIN line and stored the key body."""
    out = desensitize(PEM)
    assert PEM_BODY not in out
    assert "QyNTUxOQ" not in out
    assert "END OPENSSH PRIVATE KEY" not in out


def test_redact_secrets_cleans_orphan_pem_tail_from_old_rows():
    """Rows stored before the fix hold '[REDACTED]' + body + END line; query time must hide the body."""
    stored = f"note\n[REDACTED]\n{PEM_BODY}\nQyNTUxOQAAACBzZWNyZXQ\n-----END OPENSSH PRIVATE KEY-----\nbye"
    out = redact_secrets(stored)
    assert PEM_BODY not in out
    assert "QyNTUxOQ" not in out
    assert out.startswith("note\n") and out.endswith("bye")


# ---- M1: personal data formats ----

@pytest.mark.parametrize(
    "text,secret",
    [
        ("card 4111 1111 1111 1111 exp", "4111 1111 1111 1111"),
        ("card 4111-1111-1111-1111", "4111-1111-1111-1111"),
        ("卡号6222020200112233446", "6222020200112233446"),
    ],
)
def test_bank_cards_with_separators_are_redacted(text, secret):
    assert secret not in redact_documents(text)
    assert secret not in desensitize(text)


def test_card_like_numbers_failing_luhn_are_kept():
    text = "order 4111 1111 1111 1112"
    assert redact_documents(text) == text


@pytest.mark.parametrize(
    "text,phone",
    [
        ("call +86 138 1234 5678 now", "138 1234 5678"),
        ("电话008613812345678", "13812345678"),
        ("手机 138-1234-5678", "138-1234-5678"),
        ("手机13812345678", "13812345678"),
    ],
)
def test_cn_phone_variants_are_redacted(text, phone):
    assert phone not in desensitize(text)


@pytest.mark.parametrize(
    "text,local",
    [
        ("mail josé.garcía@example.com", "josé"),
        ("почта иван@example.ru", "иван"),
    ],
)
def test_unicode_email_local_parts_are_masked(text, local):
    out = mask_emails(text)
    assert local not in out
    assert "@example." in out


def test_email_mask_keeps_preceding_cjk_text():
    out = mask_emails("邮箱是alice@example.com")
    assert out == "邮箱是***@example.com"
