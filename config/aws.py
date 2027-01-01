import logging
import os
import time

import boto3
import requests

from config.api_client import AuthApiClient
from config.base import AIRFLOW_API_BASE_URL, IS_API_V2
from config.metrics import AUTH_FAILURES

logger = logging.getLogger(__name__)

AWS_REGION = os.getenv("AWS_REGION")
MWAA_ENV_NAME = os.getenv("MWAA_ENV_NAME")
# MWAA logs in differently per Airflow version: Airflow 3 returns a JWT in the
# _token cookie, sent as a Bearer header; Airflow 2 returns a web session in the
# session cookie, sent back as that cookie.
# https://docs.aws.amazon.com/mwaa/latest/userguide/access-mwaa-apache-airflow-rest-api.html
MWAA_LOGIN_PATH = os.getenv(
    "MWAA_LOGIN_PATH",
    "/pluginsv2/aws_mwaa/login" if IS_API_V2 else "/aws_mwaa/login",
)
SESSION_COOKIE = "_token" if IS_API_V2 else "session"

if not AWS_REGION or not MWAA_ENV_NAME:
    raise RuntimeError(
        "AWS_REGION and MWAA_ENV_NAME must be set when USE_AWS_AUTH is enabled"
    )


def get_token_info(region, env_name, login_path):
    """Obtain a new MWAA session token and return (hostname, token, expires_in).

    Args:
        region: AWS region for the MWAA environment.
        env_name: Name of the MWAA environment.
        login_path: Path to the login endpoint.

    Returns:
        Tuple of (hostname, session_token, expires_in_seconds).

    Raises:
        RuntimeError: naming the step that failed (the AWS call, the login
            request or the missing session cookie) and, for errors, only
            their AWS error code or exception type, chained to the cause.
            The message reaches the resource status and Events, and an AWS
            error message names the operator's role ARN and account, so the
            full cause goes to the operator log only.
    """
    try:
        # Initialize MWAA client and request a web login token
        mwaa = boto3.client("mwaa", region_name=region)
        response = mwaa.create_web_login_token(Name=env_name)
    except Exception as e:
        logger.error(
            "MWAA CreateWebLoginToken for %r in %s failed: %s", env_name, region, e
        )
        raise RuntimeError(
            f"MWAA CreateWebLoginToken for environment {env_name!r} in "
            f"{region} failed: {_error_code(e)}"
        ) from e
    # Extract the web server hostname, login token, and expiration time
    web_server_host_name = response["WebServerHostname"]
    web_token = response["WebToken"]
    expires_in = response.get("ExpiresIn", 3600)  # Default to 1 hour
    # The token travels in the POST body, never in the URL, so the URL is
    # safe to put in messages.
    login_url = f"https://{web_server_host_name}{login_path}"
    try:
        response = requests.post(login_url, data={"token": web_token}, timeout=10)
    except requests.RequestException as e:
        logger.error("MWAA login request to %s failed: %s", login_url, e)
        raise RuntimeError(
            f"MWAA login request to {login_url} failed: {type(e).__name__}"
        ) from e
    if response.status_code != 200:
        raise RuntimeError(
            f"MWAA login at {login_url} failed: HTTP {response.status_code}"
        )
    session_token = response.cookies.get(SESSION_COOKIE)
    if not session_token:
        raise RuntimeError(
            f"MWAA login at {login_url} returned HTTP 200 without the "
            f"{SESSION_COOKIE!r} session cookie"
        )
    return (f"https://{web_server_host_name}", session_token, expires_in)


def _error_code(exc: Exception) -> str:
    """The AWS error code of a botocore ClientError, else the exception type."""
    response = getattr(exc, "response", None)
    if isinstance(response, dict):
        code = response.get("Error", {}).get("Code")
        if code:
            return code
    return type(exc).__name__


class AWSAuthApiClient(AuthApiClient):
    """API client with MWAA token caching and refresh logic.

    Implements token caching to avoid unnecessary MWAA API calls.
    Tokens are refreshed only when they are within a grace period of expiration.
    """

    # Grace period (in seconds) before token expiration to refresh proactively
    TOKEN_REFRESH_GRACE = 60

    def __init__(
        self,
        configuration,
        region,
        env_name,
        login_path,
        credentials,
        api_base_url=AIRFLOW_API_BASE_URL,
    ):
        super().__init__(configuration)
        self._api_base_url = api_base_url
        self._region = region
        self._env_name = env_name
        self._login_path = login_path
        self._credentials = credentials  # (hostname, token, expires_in) or None
        self._token_expires_at = None  # Unix timestamp of token expiration

    def _needs_token_refresh(self):
        """Check if the cached token is expired or near expiration.

        Returns True if the token is missing, expired, or within the grace period.
        """
        if not self._credentials or self._token_expires_at is None:
            return True
        # Refresh if within grace period of expiration
        time_until_expiry = self._token_expires_at - time.time()
        return time_until_expiry <= self.TOKEN_REFRESH_GRACE

    def _auth_headers(self, force=False):
        # Refresh MWAA session token only if necessary (expired or near expiration)
        if self._needs_token_refresh():
            try:
                refreshed = get_token_info(
                    self._region, self._env_name, self._login_path
                )
            except RuntimeError as e:
                # Counted once here, with the cause in the message.
                AUTH_FAILURES.labels(auth_type="aws").inc()
                logger.error("Failed to refresh MWAA session token: %s", e)
                raise RuntimeError(f"MWAA authentication failed: {e}") from e
            # Update cached credentials and expiration time
            self._credentials = refreshed
            # expires_in is in seconds, compute absolute expiration time
            self._token_expires_at = time.time() + refreshed[2]
        token = self._credentials[1]
        if IS_API_V2:
            auth = {"Authorization": f"Bearer {token}"}
        else:
            auth = {"Cookie": f"{SESSION_COOKIE}={token}"}
        return {**auth, "Content-Type": "application/json"}

    def _request_host(self, host):
        # Ensure the call targets the MWAA web server + API base path.
        return f"{self._credentials[0].rstrip('/')}{self._api_base_url}"
