"""本模块集中处理跨业务层复用的错误信息 URL 和凭据脱敏。"""

import re
from typing import Final
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit


def safe_error(error: Exception) -> str:
    message: Final = str(error).strip() or error.__class__.__name__
    without_urls: Final = redact_urls(message)
    without_credentials: Final = re.sub(
        r"(?i)(bearer\s+|basic\s+|(?:access|refresh|id)?[_-]?token\s*[:=]\s*|(?:x-(?:goog-)?api-key|api[_-]?key|secret(?:[-_]?key)?|client[_-]?secret|password|code|state|proxy[_-]?url)\s*[:=]\s*)[^\s,;]+",
        r"\1[redacted]",
        without_urls,
    )
    without_quoted: Final = re.sub(
        r"(?i)([\"'](?:access_token|refresh_token|id_token|api_key|x-api-key|x-goog-api-key|client_secret|proxy_url|authorization|cookie|password|secret|code|state)[\"']\s*:\s*)([\"']).*?\2",
        r'\1"[redacted]"',
        without_credentials,
    )
    without_keys: Final = re.sub(
        r"\b(?:cpk_|sk-)[A-Za-z0-9_-]+|eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+",
        "[redacted]",
        without_quoted,
    )
    return without_keys[:500]


def redact_urls(message: str) -> str:
    def replace(match: re.Match[str]) -> str:
        raw_url: Final = match.group(0)
        try:
            parsed: Final = urlsplit(raw_url)
            safe_query: Final = urlencode(
                tuple((key, "[redacted]") for key, _ in parse_qsl(parsed.query, keep_blank_values=True))
            )
            safe_netloc: str = parsed.hostname or ""
            if parsed.port is not None:
                safe_netloc = f"{safe_netloc}:{parsed.port}"
            return urlunsplit((parsed.scheme, safe_netloc, parsed.path, safe_query, ""))
        except ValueError:
            return "[redacted-url]"

    return re.sub(r"[a-zA-Z][a-zA-Z0-9+.-]*://[^\s\"'\]\[)>,;]+", replace, message)
