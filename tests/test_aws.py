import importlib
import sys
from unittest.mock import MagicMock

import airflow_client.client as client
import pytest
import requests
from botocore.exceptions import ClientError
from prometheus_client import REGISTRY

ROLE_ARN = "arn:aws:sts::123456789012:assumed-role/operator/i-0abc"


@pytest.fixture
def aws(monkeypatch):
    # config.aws refuses to import without these.
    monkeypatch.setenv("AWS_REGION", "eu-west-1")
    monkeypatch.setenv("MWAA_ENV_NAME", "prod")
    sys.modules.pop("config.aws", None)
    return importlib.import_module("config.aws")


def _failures():
    return (
        REGISTRY.get_sample_value("airflow_auth_failures_total", {"auth_type": "aws"})
        or 0.0
    )


def _boto(monkeypatch, aws, **kw):
    mwaa = MagicMock(**kw)
    monkeypatch.setattr(aws.boto3, "client", MagicMock(return_value=mwaa))
    return mwaa


def _login(monkeypatch, aws, **kw):
    post = MagicMock(**kw)
    monkeypatch.setattr(aws.requests, "post", post)
    return post


TOKEN = {"WebServerHostname": "abc.mwaa.example", "WebToken": "wt", "ExpiresIn": 600}


def test_get_token_info_success(monkeypatch, aws):
    _boto(monkeypatch, aws, **{"create_web_login_token.return_value": TOKEN})
    resp = MagicMock(status_code=200)
    resp.cookies.get.return_value = "session"
    post = _login(monkeypatch, aws, return_value=resp)

    assert aws.get_token_info("eu-west-1", "prod", "/login") == (
        "https://abc.mwaa.example",
        "session",
        600,
    )
    # The web token goes in the body, not the URL.
    assert post.call_args.args == ("https://abc.mwaa.example/login",)
    assert post.call_args.kwargs["data"] == {"token": "wt"}


def test_aws_error_keeps_only_code(monkeypatch, aws):
    err = ClientError(
        {
            "Error": {
                "Code": "AccessDeniedException",
                "Message": f"User: {ROLE_ARN} is not authorized",
            }
        },
        "CreateWebLoginToken",
    )
    _boto(monkeypatch, aws, **{"create_web_login_token.side_effect": err})
    with pytest.raises(RuntimeError) as exc:
        aws.get_token_info("eu-west-1", "prod", "/login")
    assert "AccessDeniedException" in str(exc.value)
    assert "123456789012" not in str(exc.value)
    assert exc.value.__cause__ is err


@pytest.mark.parametrize(
    "post_kw, want",
    [
        ({"side_effect": requests.ConnectionError("refused")}, "ConnectionError"),
        ({"return_value": MagicMock(status_code=403)}, "HTTP 403"),
    ],
)
def test_login_failures_name_the_step(monkeypatch, aws, post_kw, want):
    _boto(monkeypatch, aws, **{"create_web_login_token.return_value": TOKEN})
    _login(monkeypatch, aws, **post_kw)
    with pytest.raises(RuntimeError, match=want):
        aws.get_token_info("eu-west-1", "prod", "/login")


def test_missing_session_cookie(monkeypatch, aws):
    _boto(monkeypatch, aws, **{"create_web_login_token.return_value": TOKEN})
    resp = MagicMock(status_code=200)
    resp.cookies.get.return_value = None
    _login(monkeypatch, aws, return_value=resp)
    with pytest.raises(RuntimeError, match="'session'"):
        aws.get_token_info("eu-west-1", "prod", "/login")


def test_refresh_failure_counted_once_with_cause(monkeypatch, aws):
    monkeypatch.setattr(
        aws,
        "get_token_info",
        MagicMock(side_effect=RuntimeError("MWAA login failed: HTTP 403")),
    )
    api = aws.AWSAuthApiClient(
        client.Configuration(host="http://unused"), "eu-west-1", "prod", "/l", None
    )
    before = _failures()
    with pytest.raises(RuntimeError, match="MWAA authentication failed: .*HTTP 403"):
        api.call_api("/variables", "GET")
    assert _failures() == before + 1
