"""One ApiClient base for the auth modes that set headers per request.

The generated ``ApiClient.call_api`` takes 17 parameters, and its callers pass
some positionally and some by keyword. Subclasses implement only the hooks;
this class finds ``header_params`` and ``_host`` however they arrived and
passes every other argument through unchanged.
"""

import inspect

import airflow_client.client as client
from airflow_client.client.exceptions import UnauthorizedException

# Read once at import: tests replace ApiClient.call_api with mocks.
_CALL_API_PARAMS = tuple(inspect.signature(client.ApiClient.call_api).parameters)[1:]
_HEADERS = _CALL_API_PARAMS.index("header_params")
_HOST = _CALL_API_PARAMS.index("_host")


def _get_arg(args, kwargs, index, name):
    return args[index] if len(args) > index else kwargs.get(name)


def _set_arg(args, kwargs, index, name, value):
    if len(args) > index:
        args[index] = value
    else:
        kwargs[name] = value


class AuthApiClient(client.ApiClient):
    """Adds auth headers (and optionally a host) to every ``call_api``.

    Subclasses implement ``_auth_headers`` and may override ``_request_host``.
    Set ``retry_on_unauthorized`` to refresh the credentials with
    ``force=True`` and retry once when the API answers 401.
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
        except UnauthorizedException:
            # Credentials likely expired mid-flight; refresh and retry once.
            headers.update(self._auth_headers(force=True))
            return super().call_api(*args, **kwargs)
