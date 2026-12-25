"""验证号池错误信息脱敏规则，防止凭据进入用户可见错误。"""

from account_pool.error_safety import safe_error


def test_safe_error_redacts_url_credentials_and_oauth_parameters() -> None:
    error = RuntimeError(
        "request failed for https://user:password@example.com/oauth?code=oauth-code&state=oauth-state "
        "Bearer access-token"
    )

    result = safe_error(error)

    assert "password" not in result
    assert "oauth-code" not in result
    assert "oauth-state" not in result
    assert "access-token" not in result
    assert "example.com/oauth" in result


def test_safe_error_redacts_json_urls_and_extra_secret_fields() -> None:
    error = RuntimeError(
        '{"proxy_url":"socks5://alice:bob@proxy.internal:1080","x-api-key":"key-1",'
        '"x-goog-api-key":"key-2","client_secret":"sec-3","url":"postgres://u:p@db:5432/app?sslmode=require"}'
    )

    result = safe_error(error)

    for secret in ("alice", "bob", "key-1", "key-2", "sec-3", "u:p"):
        assert secret not in result
    assert "proxy.internal:1080" not in result or "[redacted]" in result
    assert "db:5432/app" not in result or "[redacted]" in result
