"""One ApiClient base for the auth modes that set headers per request.

The generated ``ApiClient.call_api`` takes 17 parameters, and its callers pass
some positionally and some by keyword. Subclasses implement only the hooks;
this class finds ``header_params`` and ``_host`` however they arrived and
passes every other argument through unchanged.
"""

import inspect

import airflow_client.client as client
from airflow_client.client.exceptions import (
    ForbiddenException,
    UnauthorizedException,
)

# Read once at import: tests replace ApiClient.call_api with mocks.
_CALL_API_PARAMS = tuple(inspect.signature(client.ApiClient.call_api).parameters)[1:]
_HEADERS = _CALL_API_PARAMS.index("header_params")
_HOST = _CALL_API_PARAMS.index("_host")
_TIMEOUT = _CALL_API_PARAMS.index("_request_timeout")

# (connect, read) seconds. The generated client waits forever by default, so an
# Airflow that accepts a request and never answers would hold a handler thread
# until the operator restarts. urllib3 retries idempotent requests, so a GET or
# DELETE can take up to four times the read timeout.
REQUEST_TIMEOUT = (10, 60)


def _get_arg(args, kwargs, index, name):
    return args[index] if len(args) > index else kwargs.get(name)


def _set_arg(args, kwargs, index, name, value):
    if len(args) > index:
        args[index] = value
    else:
        kwargs[name] = value


def _invalid_jwt(exc) -> bool:
    """Whether a 403 is Airflow 3 rejecting the token rather than the user.

    Airflow answers 401 for an expired JWT but 403 "Invalid JWT token" for one
    it can't verify, as after its signing key changed.
    """
    body = exc.body or b""
    if isinstance(body, str):
        body = body.encode()
    return b"Invalid JWT token" in body


class TimeoutApiClient(client.ApiClient):
    """Applies ``REQUEST_TIMEOUT`` to every call that doesn't set its own."""

    def call_api(self, *args, **kwargs):
        args = list(args)
        if _get_arg(args, kwargs, _TIMEOUT, "_request_timeout") is None:
            _set_arg(args, kwargs, _TIMEOUT, "_request_timeout", REQUEST_TIMEOUT)
        return super().call_api(*args, **kwargs)


class AuthApiClient(TimeoutApiClient):
    """Adds auth headers (and optionally a host) to every ``call_api``.

    Subclasses implement ``_auth_headers`` and may override ``_request_host``.
    Set ``retry_on_unauthorized`` to refresh the credentials with
    ``force=True`` and retry once when the API rejects them.
    """

    retry_on_unauthorized = False

    def _auth_headers(self, force=False) -> dict[str, str]:
        """Headers to set on the request, refreshing credentials if needed."""
        raise NotImplementedError

    def _request_host(self, host):
        """The ``_host`` to send; called after ``_auth_headers``."""
        return host

    def call_api(self, *args, **kwargs):
        args = list(args)
        headers = _get_arg(args, kwargs, _HEADERS, "header_params")
        if headers is None:
            headers = {}
            _set_arg(args, kwargs, _HEADERS, "header_params", headers)
        headers.update(self._auth_headers())
        host = self._request_host(_get_arg(args, kwargs, _HOST, "_host"))
        _set_arg(args, kwargs, _HOST, "_host", host)
        if not self.retry_on_unauthorized:
            return super().call_api(*args, **kwargs)
        try:
            return super().call_api(*args, **kwargs)
        except (UnauthorizedException, ForbiddenException) as e:
            if isinstance(e, ForbiddenException) and not _invalid_jwt(e):
                raise
            # Credentials expired or no longer valid; refresh and retry once.
            headers.update(self._auth_headers(force=True))
            return super().call_api(*args, **kwargs)
