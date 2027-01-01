import importlib
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import airflow_client.client as client
import pytest
from airflow_client.client.exceptions import (
    ForbiddenException,
    UnauthorizedException,
)

from config.api_client import REQUEST_TIMEOUT, AuthApiClient, TimeoutApiClient
from config.client import JwtAuthApiClient

CONF = client.Configuration(host="http://airflow:8080/api/v2")


@pytest.fixture
def sent(monkeypatch):
    """Records what the real ApiClient.call_api hands to its private sender.

    Patching below call_api keeps the parent's real signature in play, so an
    argument passed twice (positionally and by keyword) still fails.
    """
    calls = []

    def fake(self, resource_path, method, path_params, query_params, header_params,
             body, post_params, files, response_type, auth_settings,
             _return_http_data_only, collection_formats, _preload_content,
             _request_timeout, _host, _check_type):  # fmt: skip
        calls.append(SimpleNamespace(**dict(locals())))
        return "ok"

    monkeypatch.setattr(client.ApiClient, "_ApiClient__call_api", fake)
    return calls


class StaticAuth(AuthApiClient):
    def _auth_headers(self, force=False):
        return {"Authorization": "Bearer static"}


def test_generated_call_shape(sent):
    # How the generated endpoints call it: five positionals, then keywords.
    headers = {"Accept": "application/json"}
    result = StaticAuth(CONF).call_api(
        "/pools",
        "GET",
        {"id": 1},
        [("limit", 5)],
        headers,
        body=None,
        post_params=[],
        files={},
        response_type=(dict,),
        auth_settings=["Basic"],
        async_req=False,
        _check_type=True,
        _return_http_data_only=True,
        _preload_content=True,
        _request_timeout=7,
        _host=None,
        collection_formats={},
    )
    assert result == "ok"
    (c,) = sent
    assert c.header_params is headers
    assert headers == {"Accept": "application/json", "Authorization": "Bearer static"}
    assert (c.resource_path, c.method, c.path_params, c.query_params) == (
        "/pools",
        "GET",
        {"id": 1},
        [("limit", 5)],
    )
    assert c.response_type == (dict,)
    assert c._request_timeout == 7
    assert c._check_type is True
    assert c._host is None


def test_keyword_call_shape(sent):
    # How AuthManagerApi calls it: everything after the method by keyword.
    StaticAuth(CONF).call_api(
        "/roles",
        "POST",
        query_params=[],
        header_params={"Content-Type": "application/json"},
        body={"name": "x"},
        auth_settings=["Basic"],
        _return_http_data_only=True,
        _preload_content=False,
    )
    (c,) = sent
    assert c.header_params == {
        "Content-Type": "application/json",
        "Authorization": "Bearer static",
    }
    assert c.body == {"name": "x"}
    assert c._preload_content is False


def test_all_positional_and_missing_headers(sent):
    args = ["/x", "GET", None, None, None] + [None] * 10 + ["http://h", None]
    StaticAuth(CONF).call_api(*args)
    StaticAuth(CONF).call_api("/y", "GET")
    first, second = sent
    assert first.header_params == {"Authorization": "Bearer static"}
    assert first._host == "http://h"
    assert second.header_params == {"Authorization": "Bearer static"}


def test_jwt_header_and_retry(monkeypatch, sent):
    tokens = iter(["t1", "t2"])
    monkeypatch.setattr(
        "config.client.requests.post",
        lambda *a, **kw: MagicMock(json=lambda: {"access_token": next(tokens)}),
    )
    jwt = JwtAuthApiClient(CONF, "http://airflow:8080", "u", "p")
    jwt.call_api("/x", "GET")
    assert sent[0].header_params["Authorization"] == "Bearer t1"

    parent = MagicMock(side_effect=[UnauthorizedException(status=401), "ok"])
    monkeypatch.setattr(client.ApiClient, "call_api", parent)
    assert jwt.call_api("/x", "GET") == "ok"
    assert parent.call_count == 2
    assert parent.call_args.kwargs["header_params"]["Authorization"] == "Bearer t2"


@pytest.fixture
def aws(monkeypatch):
    monkeypatch.setenv("AWS_REGION", "eu-west-1")
    monkeypatch.setenv("MWAA_ENV_NAME", "prod")
    sys.modules.pop("config.aws", None)
    mod = importlib.import_module("config.aws")
    monkeypatch.setattr(
        mod,
        "get_token_info",
        MagicMock(return_value=("https://mwaa.example/", "sess", 600)),
    )
    yield mod
    sys.modules.pop("config.aws", None)


def test_aws_header_and_host(aws, sent):
    api = aws.AWSAuthApiClient(CONF, "eu-west-1", "prod", "/l", None)
    api.call_api("/x", "GET", None, None, None, _host="http://ignored")
    api.call_api("/x", "GET")
    for c in sent:
        assert c.header_params == {
            "Cookie": "session=sess",
            "Content-Type": "application/json",
        }
        assert c._host == "https://mwaa.example/api/v1"
    # Cached: one token fetch for both calls.
    aws.get_token_info.assert_called_once()


def test_aws_airflow_3_sends_bearer(monkeypatch, aws, sent):
    monkeypatch.setattr(aws, "IS_API_V2", True)
    aws.AWSAuthApiClient(CONF, "eu-west-1", "prod", "/l", None).call_api("/x", "GET")
    assert sent[0].header_params["Authorization"] == "Bearer sess"
    assert "Cookie" not in sent[0].header_params


def _forbidden(body):
    exc = ForbiddenException(status=403, reason="Forbidden")
    exc.body = body
    return exc


def test_jwt_refreshed_after_signing_key_change(monkeypatch):
    tokens = iter(["t1", "t2"])
    monkeypatch.setattr(
        "config.client.requests.post",
        lambda *a, **kw: MagicMock(json=lambda: {"access_token": next(tokens)}),
    )
    parent = MagicMock(
        side_effect=[_forbidden(b'{"detail":"Invalid JWT token"}'), "ok"]
    )
    monkeypatch.setattr(client.ApiClient, "call_api", parent)
    jwt = JwtAuthApiClient(CONF, "http://airflow:8080", "u", "p")
    assert jwt.call_api("/x", "GET") == "ok"
    assert parent.call_args.kwargs["header_params"]["Authorization"] == "Bearer t2"


@pytest.mark.parametrize("body", [b'{"detail":"Forbidden"}', None])
def test_jwt_not_refreshed_on_ordinary_403(monkeypatch, body):
    post = MagicMock(return_value=MagicMock(json=lambda: {"access_token": "t"}))
    monkeypatch.setattr("config.client.requests.post", post)
    parent = MagicMock(side_effect=_forbidden(body))
    monkeypatch.setattr(client.ApiClient, "call_api", parent)
    with pytest.raises(ForbiddenException):
        JwtAuthApiClient(CONF, "http://airflow:8080", "u", "p").call_api("/x", "GET")
    assert parent.call_count == 1
    post.assert_called_once()


def test_every_client_sets_a_timeout(sent):
    TimeoutApiClient(CONF).call_api("/x", "GET")
    StaticAuth(CONF).call_api("/x", "GET", _request_timeout=None)
    TimeoutApiClient(CONF).call_api("/x", "GET", _request_timeout=7)
    assert [c._request_timeout for c in sent] == [REQUEST_TIMEOUT, REQUEST_TIMEOUT, 7]


@pytest.mark.parametrize("mode", ["basic", "token"])
def test_plain_auth_modes_set_a_timeout(monkeypatch, mode):
    import config.client as core

    monkeypatch.setattr(core, "auth_mode", lambda: mode)
    built = core.build_api_client(CONF, "http://airflow:8080", "/api/v1")
    assert isinstance(built, TimeoutApiClient)


@pytest.fixture
def gcp(monkeypatch):
    import google.auth

    creds = MagicMock(valid=True, token="gtok")
    monkeypatch.setattr(google.auth, "default", lambda **kw: (creds, "proj"))
    sys.modules.pop("config.gcp", None)
    yield importlib.import_module("config.gcp")
    sys.modules.pop("config.gcp", None)


def test_gcp_header(gcp, sent):
    api = gcp.GoogleAuthApiClient(CONF, gcp.credentials, gcp.auth_req)
    api.call_api("/x", "GET", header_params={"Accept": "application/json"})
    (c,) = sent
    assert c.header_params == {
        "Accept": "application/json",
        "Authorization": "Bearer gtok",
    }
    assert c._host is None


def test_aws_and_gcp_do_not_retry_on_401(monkeypatch, aws, gcp):
    parent = MagicMock(side_effect=UnauthorizedException(status=401))
    monkeypatch.setattr(client.ApiClient, "call_api", parent)
    for api in (
        aws.AWSAuthApiClient(CONF, "eu-west-1", "prod", "/l", None),
        gcp.GoogleAuthApiClient(CONF, gcp.credentials, gcp.auth_req),
    ):
        parent.reset_mock()
        with pytest.raises(UnauthorizedException):
            api.call_api("/x", "GET")
        assert parent.call_count == 1
