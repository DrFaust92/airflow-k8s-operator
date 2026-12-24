import logging

import google.auth
import google.auth.transport.requests

from config.api_client import AuthApiClient
from config.metrics import AUTH_FAILURES

logger = logging.getLogger(__name__)

# Authenticate using Application Default Credentials for Google Cloud Composer
try:
    credentials, project = google.auth.default(
        scopes=["https://www.googleapis.com/auth/cloud-platform"]
    )
    auth_req = google.auth.transport.requests.Request()
    credentials.refresh(auth_req)
except Exception as e:
    logger.error(f"Failed to authenticate with Google Cloud: {e}")
    AUTH_FAILURES.labels(auth_type="google_cloud").inc()
    raise


class GoogleAuthApiClient(AuthApiClient):
    """Sends the Application Default Credentials token as a Bearer header."""

    def __init__(self, configuration, credentials, auth_request):
        super().__init__(configuration)
        self._credentials = credentials
        self._auth_request = auth_request

    def _auth_headers(self, force=False):
        # Refresh token if needed before each API call
        if not self._credentials.valid:
            try:
                self._credentials.refresh(self._auth_request)
            except Exception as e:
                logger.error(f"Failed to refresh Google Cloud credentials: {e}")
                AUTH_FAILURES.labels(auth_type="google_cloud").inc()
                raise
        return {"Authorization": f"Bearer {self._credentials.token}"}
