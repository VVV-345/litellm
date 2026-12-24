"""本模块只负责生成号池 CLIProxyAPI 配置及 Compose 描述，不执行 Docker 操作。"""

import hashlib
import hmac
import re
from typing import Final
from urllib.parse import urlsplit
from uuid import UUID

import yaml

from account_pool.config import Settings, validate_proxy_profile_url
from account_pool.domain import EnvironmentRecord
from account_pool.oauth_browser import (
    OAUTH_BROWSER_NAVIGATION_TIMEOUT_SECONDS,
    OAUTH_BROWSER_WAIT_TIMEOUT_SECONDS,
    OAuthBrowserAutomation,
    OAuthBrowserSession,
    oauth_browser_control_host,
)


def oauth_browser_relay_token(manager_token: str, session_id: UUID) -> str:
    return hmac.new(
        manager_token.encode("utf-8"),
        f"oauth-browser-relay:{session_id.hex}".encode(),
        hashlib.sha256,
    ).hexdigest()


def render_cli_proxy_config(management_key: str, gateway_key: str, *, proxy_url: str = "") -> str:
    config: Final = {
        "host": "0.0.0.0",
        "port": 8317,
        "remote-management": {
            "allow-remote": True,
            "secret-key": management_key,
            "disable-control-panel": True,
        },
        "auth-dir": "/data/auths",
        "api-keys": [gateway_key],
        "debug": False,
        "logging-to-file": False,
        "usage-statistics-enabled": False,
        "save-cooldown-status": True,
        "request-retry": 0,
        "max-retry-credentials": 1,
        "max-retry-interval": 0,
        "transient-error-cooldown-seconds": 1,
        "streaming": {"bootstrap-retries": 0},
        "quota-exceeded": {"switch-project": False, "switch-preview-model": False},
        # v8 默认开启响应压缩，网关侧显式关闭以避免流式首帧缓冲与额外 CPU 开销。
        "response-compression": {"enabled": False},
        "kv-store": {"sync-mode": "batch"},
        "shutdown-timeout": 15,
        "tls-handshake-timeout-seconds": 20,
        "proxy-url": proxy_url,
        "ws-auth": True,
        "plugins": {"enabled": False, "dir": "/data/plugins"},
    }
    return yaml.safe_dump(config, sort_keys=False, allow_unicode=False)


def render_compose(record: EnvironmentRecord, settings: Settings) -> str:
    environment_slug: Final = record.id.hex
    service_name: Final = f"cliproxy-{environment_slug}"
    volume_name: Final = data_volume_name(record.id)
    compose: Final = {
        "name": f"account-pool-{environment_slug}",
        "services": {
            "cli-proxy-api": {
                "image": settings.cli_proxy_image,
                "command": ["./CLIProxyAPI", "-config", "/data/config/config.yaml"],
                "restart": "unless-stopped",
                "read_only": True,
                "user": settings.cli_proxy_user,
                "mem_limit": "512m",
                "cpus": "1.0",
                "pids_limit": 256,
                "ulimits": {"nofile": {"soft": 4096, "hard": 4096}},
                "logging": {
                    "driver": "json-file",
                    "options": {"max-size": "10m", "max-file": "3"},
                },
                "security_opt": ["no-new-privileges:true"],
                "cap_drop": ["ALL"],
                "tmpfs": ["/tmp:rw,noexec,nosuid,size=32m"],
                "extra_hosts": ["host.docker.internal:host-gateway"],
                "volumes": [
                    "cliproxy-data:/data:rw",
                ],
                "networks": {"environment": {"aliases": [service_name]}},
            }
        },
        "networks": {
            "environment": {"name": settings.runtime_network, "external": True},
        },
        "volumes": {"cliproxy-data": {"name": volume_name}},
    }
    return yaml.safe_dump(compose, sort_keys=False, allow_unicode=False)


def render_oauth_browser_compose(
    session: OAuthBrowserSession,
    settings: Settings,
    *,
    proxy_url: str,
    authorization_url: str,
    callback_token: str,
    callback_port: int,
    callback_path: str,
    automation: OAuthBrowserAutomation | None = None,
) -> str:
    image: Final = settings.oauth_browser_image
    if image is None or re.fullmatch(r"[^\s@]+@sha256:[a-f0-9]{64}", image) is None:
        raise ValueError("OAuth browser image must be pinned by sha256 digest")
    if not callback_token:
        raise ValueError("OAuth browser callback token is required")

    selected_proxy: Final = validate_proxy_profile_url(proxy_url)
    authorization: Final = urlsplit(authorization_url)
    if (
        authorization.scheme != "https"
        or authorization.hostname is None
        or authorization.username is not None
        or authorization.password is not None
    ):
        raise ValueError("OAuth authorization URL must be credential-free HTTPS")

    session_slug: Final = session.id.hex
    project_name: Final = f"account-pool-oauth-browser-{session_slug}"
    compose: Final = {
        "name": project_name,
        "services": {
            "browser": {
                "image": image,
                "init": True,
                "read_only": True,
                "user": "10001:10001",
                "mem_limit": "1g",
                "cpus": "2.0",
                "pids_limit": 256,
                "shm_size": "256m",
                "security_opt": ["no-new-privileges:true"],
                "cap_drop": ["ALL"],
                "tmpfs": ["/tmp:rw,noexec,nosuid,size=128m"],
                "environment": {
                    "DISPLAY": ":99",
                    "CHROME_PROXY": "http://egress-relay:8080",
                    "CALLBACK_RELAY_URL": "http://callback-relay:8092/callback",
                    "OAUTH_AUTHORIZATION_URL": authorization_url,
                    "OAUTH_BROWSER_NAVIGATION_TIMEOUT_SECONDS": str(OAUTH_BROWSER_NAVIGATION_TIMEOUT_SECONDS),
                    "OAUTH_CALLBACK_LISTEN_PORT": str(callback_port),
                    "OAUTH_CALLBACK_LISTEN_PATH": callback_path,
                    "OAUTH_BROWSER_EXPIRES_AT": min(session.expires_at, automation.expires_at).isoformat() if automation else session.expires_at.isoformat(),
                    **({"OAUTH_LOGIN_SCRIPT_PACKAGE": automation.login_script_package.replace("$", "$$")}
                       if automation and automation.login_script_package is not None else {}),
                    **({
                        "OAUTH_AUTOMATION": "true",
                        "OAUTH_SUPPLIER": automation.supplier,
                        **({"OAUTH_BROWSER_PURPOSE": "email_rebind"} if automation.purpose == "email_rebind" else {}),
                        "OAUTH_AUTOMATION_TOKEN": automation.worker_token,
                        "OAUTH_FINGERPRINT_PROFILE": automation.fingerprint_json,
                        "OAUTH_HUMAN_TIMEOUT_SECONDS": str(automation.human_timeout_seconds),
                    } if automation else {}),
                },
                "networks": {"browser": {"aliases": ["browser"]}},
                "depends_on": {
                    "callback-relay": {"condition": "service_healthy"},
                    "egress-relay": {"condition": "service_healthy"},
                },
                "healthcheck": {
                    "test": ["CMD", "python", "/app/entrypoint.py", "healthcheck", "browser"],
                    "interval": "2s",
                    "timeout": "5s",
                    "retries": 3,
                    "start_period": f"{OAUTH_BROWSER_WAIT_TIMEOUT_SECONDS}s",
                },
                "restart": "no",
            },
            "callback-relay": {
                "image": image,
                "command": ["callback-relay"],
                "read_only": True,
                "user": "10001:10001",
                "mem_limit": "256m",
                "cpus": "0.25",
                "pids_limit": 32,
                "security_opt": ["no-new-privileges:true"],
                "cap_drop": ["ALL"],
                "tmpfs": ["/tmp:rw,noexec,nosuid,size=8m"],
                "environment": {
                    "CALLBACK_TOKEN": callback_token,
                    "VNC_RELAY_TOKEN": oauth_browser_relay_token(settings.manager_token, session.id),
                    **({"OAUTH_AUTOMATION_TOKEN": automation.worker_token} if automation else {}),
                    "MANAGER_CALLBACK_URL": (
                        f"http://{settings.manager_container}:8091/internal/oauth-browser-sessions/"
                        f"{session.id}/callback"
                    ),
                },
                "networks": {
                    "browser": None,
                    "control": {"aliases": [oauth_browser_control_host(session.id)]},
                },
                "healthcheck": {
                    "test": ["CMD", "python", "/app/entrypoint.py", "healthcheck", "callback-relay"],
                    "interval": "2s",
                    "timeout": "5s",
                    "retries": 10,
                },
                "restart": "no",
            },
            "egress-relay": {
                "image": image,
                "command": ["egress-relay"],
                "read_only": True,
                "user": "10001:10001",
                "mem_limit": "64m",
                "cpus": "0.25",
                "pids_limit": 32,
                "security_opt": ["no-new-privileges:true"],
                "cap_drop": ["ALL"],
                "tmpfs": ["/tmp:rw,noexec,nosuid,size=8m"],
                "environment": {"PROXY_URL": selected_proxy},
                "extra_hosts": ["host.docker.internal:host-gateway"],
                "networks": ["browser", "egress"],
                "healthcheck": {
                    "test": ["CMD", "python", "/app/entrypoint.py", "healthcheck", "egress-relay"],
                    "interval": "2s",
                    "timeout": "5s",
                    "retries": 10,
                },
                "restart": "no",
            },
        },
        "networks": {
            "browser": {
                "name": f"{project_name}-browser",
                "driver": "bridge",
                "internal": True,
            },
            "egress": {
                "name": f"{project_name}-egress",
                "driver": "bridge",
                "internal": False,
            },
            "control": {"external": True, "name": settings.control_network},
        },
    }
    return yaml.safe_dump(compose, sort_keys=False, allow_unicode=False)


def data_volume_name(environment_id: UUID) -> str:
    return f"account-pool-{environment_id.hex}-data"
