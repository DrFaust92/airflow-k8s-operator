import base64
import json
import logging
import os
import threading
import time

import airflow_client.client as client
import requests

from config.api_client import AuthApiClient, TimeoutApiClient
from config.base import (
    AIRFLOW_API_BASE_URL,
    AIRFLOW_HOST,
    AIRFLOW_HOST_ROOT,
    IS_API_V2,
)
from config.metrics import AUTH_FAILURES

logger = logging.getLogger(__name__)

AIRFLOW_USERNAME = os.getenv("AIRFLOW_USERNAME")
AIRFLOW_PASSWORD = os.getenv("AIRFLOW_PASSWORD")
AIRFLOW_ACCESS_TOKEN = os.getenv("AIRFLOW_ACCESS_TOKEN")

# Check if we should use Google Cloud authentication (for Cloud Composer)
USE_GOOGLE_AUTH = os.getenv("USE_GOOGLE_AUTH")
USE_AWS_AUTH = os.getenv("USE_AWS_AUTH")

# Refresh a JWT this many seconds before it expires.
_JWT_REFRESH_GRACE = 60


def _jwt_expiry(token: str) -> float:
    """Best-effort read of a JWT 'exp' claim (no signature verification).

    Returns 0.0 if it can't be parsed, in which case refresh is driven purely
    by 401 responses.
    """
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return float(json.loads(base64.urlsafe_b64decode(payload)).get("exp", 0))
    except Exception:
        return 0.0


class JwtAuthApiClient(AuthApiClient):
    """Airflow 3 (/api/v2) username/password auth.

    The 2.x client only wires HTTP Basic auth, and Airflow 3 requires a JWT
    Bearer token. This client obtains a token from ``{host}/auth/token`` and
    injects it as ``Authorization: Bearer``, refreshing it proactively before
    expiry and reactively when Airflow rejects it (so a token that expires
    mid-reconcile, or that was signed with a key Airflow has since replaced,
    self-heals within the same handler call).
    """

    retry_on_unauthorized = True

    def __init__(self, configuration, host_root, username, password):
        super().__init__(configuration)
        self._token_url = f"{host_root}/auth/token"
        self._username = username
        self._password = password
        self._token = None
        self._expires_at = 0.0
        # kopf reconciles resources on a thread pool; guard the token cache.
        self._lock = threading.Lock()

    def _fetch_token(self):
        try:
            resp = requests.post(
                self._token_url,
                json={"username": self._username, "password": self._password},
                timeout=30,
            )
            resp.raise_for_status()
            data = resp.json()
        except Exception as e:
            AUTH_FAILURES.labels(auth_type="airflow_jwt").inc()
            raise RuntimeError(
                f"Failed to obtain Airflow JWT from {self._token_url}: {e}"
            ) from e
        token = data.get("access_token") or data.get("token") or data.get("access")
        if not token:
            AUTH_FAILURES.labels(auth_type="airflow_jwt").inc()
            # Name the keys only: the values may hold a token under another name.
            raise RuntimeError(
                f"Airflow token response missing access_token (keys: {sorted(data)})"
            )
        self._token = token
        self._expires_at = _jwt_expiry(token)

    def _authorization(self, force=False):
        with self._lock:
            expiring = (
                self._expires_at
                and time.time() >= self._expires_at - _JWT_REFRESH_GRACE
            )
            if force or self._token is None or expiring:
                self._fetch_token()
            return f"Bearer {self._token}"

    def _auth_headers(self, force=False):
        return {"Authorization": self._authorization(force)}


def is_enabled(flag) -> bool:
    return flag is not None and flag.lower() == "true"


def auth_mode():
    """The configured auth mode, in order of precedence, or None."""
    if is_enabled(USE_GOOGLE_AUTH):
        return "google"
    if is_enabled(USE_AWS_AUTH):
        return "aws"
    if AIRFLOW_USERNAME and AIRFLOW_PASSWORD:
        return "jwt" if IS_API_V2 else "basic"
    if AIRFLOW_ACCESS_TOKEN:
        return "token"
    return None


def build_api_client(configuration, host_root, api_base_url):
    """An ApiClient for ``configuration`` with the configured credentials.

    ``host_root`` is the Airflow host without an API path (for the Airflow 3
    /auth/token endpoint) and ``api_base_url`` the API path MWAA calls go to.
    Returns None when no credentials are configured; callers raise their own
    error.
    """
    mode = auth_mode()
    if mode == "google":
        from config.gcp import GoogleAuthApiClient, auth_req, credentials

        return GoogleAuthApiClient(configuration, credentials, auth_req)
    if mode == "aws":
        from config.aws import (
            AWS_REGION,
            MWAA_ENV_NAME,
            MWAA_LOGIN_PATH,
            AWSAuthApiClient,
        )

        # No credentials yet: the MWAA token is fetched on the first API call.
        return AWSAuthApiClient(
            configuration,
            AWS_REGION,
            MWAA_ENV_NAME,
            MWAA_LOGIN_PATH,
            None,
            api_base_url=api_base_url,
        )
    if mode == "jwt":
        # Airflow 3: exchange username/password for a JWT and send it as Bearer.
        return JwtAuthApiClient(
            configuration, host_root, AIRFLOW_USERNAME, AIRFLOW_PASSWORD
        )
    if mode == "basic":
        # Airflow 2: HTTP Basic auth against /api/v1.
        configuration.username = AIRFLOW_USERNAME
        configuration.password = AIRFLOW_PASSWORD
        return TimeoutApiClient(configuration=configuration)
    if mode == "token":
        # Static bearer token. The 2.x client's Configuration(access_token=...)
        # is ignored (auth_settings only wires Basic), so set the header
        # explicitly. Works for both /api/v1 and /api/v2.
        token_client = TimeoutApiClient(configuration=configuration)
        token_client.set_default_header(
            "Authorization", f"Bearer {AIRFLOW_ACCESS_TOKEN}"
        )
        return token_client
    return None


api_client = build_api_client(
    client.Configuration(host=AIRFLOW_HOST), AIRFLOW_HOST_ROOT, AIRFLOW_API_BASE_URL
)
if api_client is None:
    raise RuntimeError(
        "Airflow client authentication is not configured.\n\n"
        + "Configure at least one of the following options:\n"
        + "- Set USE_GOOGLE_AUTH=true for Google Cloud authentication, or\n"
        + "- Set USE_AWS_AUTH=true for AWS authentication, or\n"
        + "- Set AIRFLOW_USERNAME and AIRFLOW_PASSWORD for basic auth (Airflow 2) "
        + "or JWT auth (Airflow 3), or\n"
        + "- Set AIRFLOW_ACCESS_TOKEN for token-based authentication."
    )
if auth_mode() == "token":
    logger.warning(
        "Using a static AIRFLOW_ACCESS_TOKEN; it is not refreshed and the "
        "operator will start failing once it expires. For a long-running "
        "operator, prefer AIRFLOW_USERNAME/AIRFLOW_PASSWORD (auto-refreshed "
        "against Airflow 3's /auth/token) or rotate the token out-of-band."
    )
