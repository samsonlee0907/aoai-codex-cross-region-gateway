"""Keyless Microsoft Entra ID token provider for Azure OpenAI / Foundry backends.

Supports three modes (configured via `auth_mode` or `GATEWAY_AUTH_MODE`):
  - `imds`   : Azure VM / Container Apps Managed Identity via IMDS (recommended on Azure)
  - `az_cli` : Local developer session via `az account get-access-token` (zero keys on disk)
  - `env`    : Pre-supplied bearer token in `AZURE_OPENAI_BEARER_TOKEN` (testing/CI)
"""
from __future__ import annotations

import json
import os
import subprocess
import threading
import time
import urllib.request

COGNITIVE_SERVICES_RESOURCE = "https://cognitiveservices.azure.com"
IMDS_URL = (
    "http://169.254.169.254/metadata/identity/oauth2/token"
    f"?api-version=2018-02-01&resource={COGNITIVE_SERVICES_RESOURCE}"
)


class EntraTokenProvider:
    """Caches short-lived Entra ID bearer tokens and refreshes 2 minutes before expiry."""

    def __init__(self, mode: str = "imds", tenant_id: str | None = None) -> None:
        if mode not in ("imds", "az_cli", "env"):
            raise ValueError(f"Unsupported auth mode: {mode}")
        self._mode = mode
        self._tenant_id = tenant_id
        self._lock = threading.Lock()
        self._token: str | None = None
        self._expires_on: int = 0

    def get_token(self) -> str:
        now = int(time.time())
        with self._lock:
            if self._token and now < self._expires_on - 120:
                return self._token

        if self._mode == "imds":
            token, expires_on = self._fetch_imds(now)
        elif self._mode == "az_cli":
            token, expires_on = self._fetch_az_cli(now)
        else:
            token = os.environ.get("AZURE_OPENAI_BEARER_TOKEN", "").strip()
            if not token:
                raise RuntimeError("AZURE_OPENAI_BEARER_TOKEN is not set for auth_mode='env'")
            expires_on = now + 1800

        with self._lock:
            self._token = token
            self._expires_on = expires_on
            return token

    def _fetch_imds(self, now: int) -> tuple[str, int]:
        req = urllib.request.Request(IMDS_URL, headers={"Metadata": "true"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        return payload["access_token"], int(payload.get("expires_on", now + 1800))

    def _fetch_az_cli(self, now: int) -> tuple[str, int]:
        cmd = [
            "az",
            "account",
            "get-access-token",
            "--resource",
            COGNITIVE_SERVICES_RESOURCE,
            "-o",
            "json",
        ]
        if self._tenant_id:
            cmd.extend(["--tenant", self._tenant_id])
        env = os.environ.copy()
        env["BROWSER"] = "true"
        proc = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=30,
            env=env,
            check=True,
        )
        payload = json.loads(proc.stdout)
        return payload["accessToken"], int(payload.get("expires_on", now + 1800))
