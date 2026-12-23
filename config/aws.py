import logging
import os
import time

import airflow_client.client as client
import boto3
import requests

from config.base import AIRFLOW_API_BASE_URL
from config.metrics import AUTH_FAILURES

logger = logging.getLogger(__name__)

AWS_REGION = os.getenv("AWS_REGION")
MWAA_ENV_NAME = os.getenv("MWAA_ENV_NAME")
MWAA_LOGIN_PATH = os.getenv("MWAA_LOGIN_PATH", "/pluginsv2/aws_mwaa/login")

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
    session_token = response.cookies.get("_token")
    if not session_token:
        raise RuntimeError(
            f"MWAA login at {login_url} returned HTTP 200 without the "
            "'_token' session cookie"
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


class AWSAuthApiClient(client.ApiClient):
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

    def call_api(
        self,
        resource_path,
        method,
        path_params=None,
        query_params=None,
        header_params=None,
        body=None,
        post_params=None,
        files=None,
        response_type=None,
        auth_settings=None,
        async_req=None,
        _return_http_data_only=None,
        collection_formats=None,
        _preload_content=True,
        _request_timeout=None,
        _host=None,
        _check_type=None,
    ):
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

        # Set the authorization header
        if header_params is None:
            header_params = {}
        header_params["Authorization"] = f"Bearer {self._credentials[1]}"
        header_params["Content-Type"] = "application/json"

        # Ensure the call targets the correct host + API base path
        host = f"{self._credentials[0].rstrip('/')}{self._api_base_url}"

        return super().call_api(
            resource_path,
            method,
            path_params=path_params,
            query_params=query_params,
            header_params=header_params,
            body=body,
            post_params=post_params,
            files=files,
            response_type=response_type,
            auth_settings=auth_settings,
            async_req=async_req,
            _return_http_data_only=_return_http_data_only,
            collection_formats=collection_formats,
            _preload_content=_preload_content,
            _request_timeout=_request_timeout,
            _host=host,
            _check_type=_check_type,
        )


# Defer MWAA token acquisition until the first API call to avoid import-time failures.
credentials = None

# Configuration host will be overridden per call via the `_host` parameter in `call_api`.
configuration = client.Configuration(host=AIRFLOW_API_BASE_URL)
aws_api_client = AWSAuthApiClient(
    configuration, AWS_REGION, MWAA_ENV_NAME, MWAA_LOGIN_PATH, credentials
)
