import base64
import logging
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import kopf
import pytest
from kubernetes.client.exceptions import ApiException

import config.k8s_secret as k8s_secret
import resources.users as users
import resources.variables as variables
from config.k8s_secret import _get_secret_value, resolve_value


def test_resolve_value_direct_string():
    assert resolve_value("plain-value", "default") == "plain-value"


def test_resolve_value_with_explicit_key():
    spec = {"value": "test"}
    assert resolve_value(spec, "default") == "test"


def test_resolve_value_secret_ref():
    with patch("config.k8s_secret._get_secret_value") as mock_get_secret:
        mock_get_secret.return_value = "secret-value"
        spec = {"secretRef": {"name": "my-secret", "key": "my-key"}}
        result = resolve_value(spec, "default")
        assert result == "secret-value"
        mock_get_secret.assert_called_once_with("my-secret", "my-key", "default", None)


def test_extra_args_resolve_value_secret_ref():
    with patch("config.k8s_secret._get_secret_value") as mock_get_secret:
        mock_get_secret.return_value = "secret-value"
        spec = {
            "description": "Example Airflow Variable that fetches value from a Kubernetes Secret.",
            "secretRef": {"key": "s3-path", "name": "my-secret"},
        }
        result = resolve_value(spec, "default")
        assert result == "secret-value"
        mock_get_secret.assert_called_once_with("my-secret", "s3-path", "default", None)


def test_resolve_value_secret_ref_missing_fields():
    spec = {"secretRef": {"name": "my-secret"}}  # missing 'key'
    with pytest.raises(ValueError):
        resolve_value(spec, "default")


def test_resolve_value_invalid_spec():
    # Not a string, not a dict with 'value' or 'secretRef'
    with pytest.raises(ValueError):
        resolve_value({"foo": "bar"}, "default")


def test__get_secret_value_success():
    # Patch the Kubernetes client and secret object
    with patch("config.k8s_secret.client.CoreV1Api") as mock_api:
        mock_instance = MagicMock()
        mock_api.return_value = mock_instance
        secret_obj = MagicMock()
        secret_obj.data = {
            "my-key": b"c2VjcmV0LXZhbHVl".decode()
        }  # base64 for 'secret-value'
        mock_instance.read_namespaced_secret.return_value = secret_obj
        with patch("base64.b64decode", return_value=b"secret-value"):
            value = _get_secret_value("my-secret", "my-key", "default")
            assert value == "secret-value"


def test__get_secret_value_missing_key():
    with patch("config.k8s_secret.client.CoreV1Api") as mock_api:
        mock_instance = MagicMock()
        mock_api.return_value = mock_instance
        secret_obj = MagicMock()
        secret_obj.data = {"other-key": "irrelevant"}
        mock_instance.read_namespaced_secret.return_value = secret_obj
        with pytest.raises(ValueError):
            _get_secret_value("my-secret", "my-key", "default")


def test__get_secret_value_api_exception():
    with patch("config.k8s_secret.client.CoreV1Api") as mock_api:
        mock_instance = MagicMock()
        mock_api.return_value = mock_instance
        mock_instance.read_namespaced_secret.side_effect = ApiException(
            status=403, reason="Forbidden"
        )
        with pytest.raises(ValueError) as exc:
            _get_secret_value("my-secret", "my-key", "default")
        # Only the status line; the full ApiException carries headers and body.
        assert str(exc.value).endswith("HTTP 403")


# --- SECRET_REF_REQUIRE_LABEL ----------------------------------------------

LABEL = k8s_secret.REFERENCEABLE_LABEL


@pytest.fixture
def secret_api(monkeypatch):
    """CoreV1Api returning a Secret whose labels each test sets."""
    secret = SimpleNamespace(
        data={"key": base64.b64encode(b"secret-value").decode()},
        metadata=SimpleNamespace(labels=None, resource_version="7"),
    )
    api = MagicMock()
    api.read_namespaced_secret.return_value = secret
    monkeypatch.setattr(k8s_secret.client, "CoreV1Api", lambda: api)
    return secret


def _require_label(monkeypatch, on=True):
    monkeypatch.setattr(k8s_secret, "SECRET_REF_REQUIRE_LABEL", on)


@pytest.mark.parametrize("labels", [None, {}, {LABEL: "false"}, {LABEL: "yes"}])
def test_required_label_missing_is_permanent(secret_api, monkeypatch, labels):
    _require_label(monkeypatch)
    secret_api.metadata.labels = labels
    with pytest.raises(kopf.PermanentError) as exc:
        k8s_secret.get_secret_value_with_version("s", "key", "ns")
    assert "'s'" in str(exc.value)
    assert f'{LABEL}="true"' in str(exc.value)
    assert "secret-value" not in str(exc.value)


def test_required_label_present_resolves(secret_api, monkeypatch):
    _require_label(monkeypatch)
    secret_api.metadata.labels = {LABEL: "true"}
    assert k8s_secret.get_secret_value_with_version("s", "key", "ns") == (
        "secret-value",
        "7",
    )


def test_label_not_required_by_default(secret_api):
    assert k8s_secret.SECRET_REF_REQUIRE_LABEL is False
    assert resolve_value({"secretRef": {"name": "s", "key": "key"}}, "ns") == (
        "secret-value"
    )


def test_required_label_blocks_variable_from_unlabelled_secret(secret_api, monkeypatch):
    _require_label(monkeypatch)
    api = MagicMock()
    monkeypatch.setattr(variables, "variables_api", api)
    patch_ = SimpleNamespace(status={})
    with pytest.raises(kopf.PermanentError):
        variables.create_variable(
            spec={"secretRef": {"name": "s", "key": "key"}},
            name="v1",
            namespace="ns",
            logger=logging.getLogger("test"),
            patch=patch_,
        )
    api.post_variables.assert_not_called()
    assert patch_.status["phase"] == "Error"
    assert "Secret 's'" in patch_.status["message"]
    assert LABEL in patch_.status["message"]


def test_required_label_blocks_user_password_from_unlabelled_secret(
    secret_api, monkeypatch
):
    _require_label(monkeypatch)
    api = MagicMock()
    monkeypatch.setattr(users, "auth_manager_api", api)
    patch_ = SimpleNamespace(status={})
    with pytest.raises(kopf.PermanentError):
        users.create_user(
            spec={
                "email": "j@example.com",
                "firstName": "J",
                "lastName": "D",
                "roles": [],
                "passwordSecretRef": {"name": "s", "key": "key"},
            },
            name="jane",
            namespace="ns",
            logger=logging.getLogger("test"),
            patch=patch_,
        )
    api.post_user.assert_not_called()
    assert LABEL in patch_.status["message"]
