import logging
from types import SimpleNamespace
from unittest.mock import DEFAULT, MagicMock

import kopf
import pytest
from airflow_client.client.exceptions import ApiException, NotFoundException

import config.auth_manager as auth_manager
import config.client as core_client
import config.reconcile as reconcile
import resources.roles as roles
import resources.users as users

logger = logging.getLogger("test")

ROLE_SPEC = {
    "name": "Data Engineers",
    "actions": [{"action": "can_read", "resource": "DAGs"}],
}
USER_SPEC = {
    "email": "jane@example.com",
    "firstName": "Jane",
    "lastName": "Doe",
    "roles": ["Viewer"],
    "passwordSecretRef": {"name": "jane", "key": "password"},
}


def _patch():
    return SimpleNamespace(status={})


@pytest.fixture
def role_api(monkeypatch):
    api = MagicMock()
    api.get_role.side_effect = NotFoundException(status=404)
    monkeypatch.setattr(roles, "auth_manager_api", api)
    return api


@pytest.fixture
def user_api(monkeypatch):
    api = MagicMock()
    api.get_user.side_effect = NotFoundException(status=404)
    monkeypatch.setattr(users, "auth_manager_api", api)
    monkeypatch.setattr(
        users, "get_secret_value_with_version", lambda *a: ("s3cret", "v1")
    )
    return api


# --- roles ----------------------------------------------------------------


def test_create_role_uses_spec_name_and_actions(role_api):
    patch = _patch()
    roles.create_role(
        spec=ROLE_SPEC, name="data-eng", namespace="ns", logger=logger, patch=patch
    )
    role_api.post_role.assert_called_once_with(
        {
            "name": "Data Engineers",
            "actions": [{"action": {"name": "can_read"}, "resource": {"name": "DAGs"}}],
        }
    )
    assert patch.status["phase"] == "Synced"


def test_create_role_defaults_name_to_resource_name(role_api):
    roles.create_role(
        spec={"actions": []},
        name="viewer2",
        namespace="ns",
        logger=logger,
        patch=_patch(),
    )
    assert role_api.post_role.call_args.args[0]["name"] == "viewer2"


def test_create_role_conflict_without_adopt_is_permanent(role_api):
    role_api.get_role.side_effect = [NotFoundException(status=404), DEFAULT]
    role_api.post_role.side_effect = ApiException(status=409, reason="exists")
    with pytest.raises(kopf.PermanentError):
        roles.create_role(
            spec=ROLE_SPEC, name="r", namespace="ns", logger=logger, patch=_patch()
        )
    role_api.patch_role.assert_not_called()


def test_create_role_conflict_with_adopt_patches(role_api):
    role_api.get_role.side_effect = [NotFoundException(status=404), DEFAULT]
    role_api.post_role.side_effect = ApiException(status=409, reason="exists")
    roles.create_role(
        spec={**ROLE_SPEC, "adopt": True},
        name="r",
        namespace="ns",
        logger=logger,
        patch=_patch(),
    )
    role_api.patch_role.assert_called_once()
    assert role_api.patch_role.call_args.args[0] == "Data Engineers"


def test_reconcile_role_recreates_when_missing(role_api):
    role_api.patch_role.side_effect = NotFoundException(status=404)
    roles.reconcile_role(
        spec=ROLE_SPEC,
        name="r",
        namespace="ns",
        logger=logger,
        patch=_patch(),
        status={"create_role": {"message": "created"}},
    )
    role_api.post_role.assert_called_once()


def test_reconcile_role_skips_unowned(role_api):
    roles.reconcile_role(
        spec=ROLE_SPEC, name="r", namespace="ns", logger=logger, patch=_patch()
    )
    role_api.patch_role.assert_not_called()


def test_delete_role_tolerates_missing(role_api):
    role_api.delete_role.side_effect = NotFoundException(status=404)
    roles.delete_role(
        spec=ROLE_SPEC,
        name="r",
        namespace="ns",
        logger=logger,
        status={"create_role": {"message": "created"}},
    )
    role_api.delete_role.assert_called_once()


# --- users ----------------------------------------------------------------


def test_create_user_sends_password_and_records_secret_version(user_api):
    patch = _patch()
    users.create_user(
        spec=USER_SPEC, name="jane", namespace="ns", logger=logger, patch=patch
    )
    body = user_api.post_user.call_args.args[0]
    assert body == {
        "username": "jane",
        "email": "jane@example.com",
        "first_name": "Jane",
        "last_name": "Doe",
        "roles": [{"name": "Viewer"}],
        "password": "s3cret",
    }
    assert patch.status[users.PASSWORD_VERSION_KEY] == "jane/password@v1"
    # The password must never reach the resource status.
    assert "s3cret" not in str(patch.status)


# Releases up to 0.13.0 stored only the resourceVersion.
@pytest.mark.parametrize("recorded", ["jane/password@v1", "v1"])
def test_reconcile_user_omits_password_when_secret_unchanged(user_api, recorded):
    users.reconcile_user(
        spec=USER_SPEC,
        name="jane",
        namespace="ns",
        logger=logger,
        patch=_patch(),
        status={
            "create_user": {"message": "created"},
            "passwordSecretVersion": recorded,
        },
    )
    args, kwargs = user_api.patch_user.call_args
    assert "password" not in args[1]
    assert "password" not in kwargs["update_mask"]


def test_reconcile_user_sends_password_when_secret_changed(user_api):
    patch = _patch()
    users.reconcile_user(
        spec=USER_SPEC,
        name="jane",
        namespace="ns",
        logger=logger,
        patch=patch,
        status={"create_user": {"message": "created"}, "passwordSecretVersion": "v0"},
    )
    args, kwargs = user_api.patch_user.call_args
    assert args[1]["password"] == "s3cret"
    assert "password" in kwargs["update_mask"]
    assert patch.status[users.PASSWORD_VERSION_KEY] == "jane/password@v1"


def test_reconcile_user_recreates_with_password_when_missing(user_api):
    user_api.patch_user.side_effect = NotFoundException(status=404)
    users.reconcile_user(
        spec=USER_SPEC,
        name="jane",
        namespace="ns",
        logger=logger,
        patch=_patch(),
        status={"create_user": {"message": "created"}, "passwordSecretVersion": "v1"},
    )
    assert user_api.post_user.call_args.args[0]["password"] == "s3cret"


def test_create_user_missing_secret_marks_error(user_api, monkeypatch):
    def boom(*a):
        raise ValueError("Secret 'jane' not found")

    monkeypatch.setattr(users, "get_secret_value_with_version", boom)
    patch = _patch()
    with pytest.raises(kopf.TemporaryError):
        users.create_user(
            spec=USER_SPEC, name="jane", namespace="ns", logger=logger, patch=patch
        )
    user_api.post_user.assert_not_called()
    assert patch.status["phase"] == "Error"


def test_delete_user_leaves_unowned(user_api):
    users.delete_user(spec=USER_SPEC, name="jane", namespace="ns", logger=logger)
    user_api.delete_user.assert_not_called()


# --- auth manager client --------------------------------------------------


@pytest.fixture
def fresh_client_cache():
    auth_manager.get_auth_manager_api_client.cache_clear()
    yield
    auth_manager.get_auth_manager_api_client.cache_clear()


def test_auth_manager_reuses_core_client_on_airflow_2(monkeypatch, fresh_client_cache):
    monkeypatch.setattr(auth_manager, "AIRFLOW_AUTH_MANAGER_BASE_URL", "/api/v1")
    monkeypatch.setattr(auth_manager, "AIRFLOW_API_BASE_URL", "/api/v1")
    assert auth_manager.get_auth_manager_api_client() is auth_manager.api_client


def _airflow_3(monkeypatch, username=None, password=None, token=None, basic=None):
    monkeypatch.setattr(auth_manager, "AIRFLOW_AUTH_MANAGER_BASE_URL", "/auth/fab/v1")
    monkeypatch.setattr(auth_manager, "AIRFLOW_API_BASE_URL", "/api/v2")
    monkeypatch.setattr(auth_manager, "AIRFLOW_HOST_ROOT", "http://airflow:8080")
    # Credentials and auth flags are read by config.client.build_api_client.
    monkeypatch.setattr(core_client, "IS_API_V2", True)
    monkeypatch.setattr(core_client, "USE_GOOGLE_AUTH", None)
    monkeypatch.setattr(core_client, "USE_AWS_AUTH", None)
    monkeypatch.setattr(core_client, "AIRFLOW_USERNAME", username)
    monkeypatch.setattr(core_client, "AIRFLOW_PASSWORD", password)
    monkeypatch.setattr(core_client, "AIRFLOW_ACCESS_TOKEN", token)
    monkeypatch.setattr(auth_manager, "AIRFLOW_AUTH_MANAGER_BASIC_AUTH", basic)


def test_auth_manager_uses_jwt_on_airflow_3(monkeypatch, fresh_client_cache):
    # FAB provider 3.2+ serves users/roles from FastAPI behind the Airflow 3
    # JWT, so username/password go through /auth/token like the core API.
    _airflow_3(monkeypatch, username="admin", password="pw")
    c = auth_manager.get_auth_manager_api_client()
    assert isinstance(c, core_client.JwtAuthApiClient)
    assert c.configuration.host == "http://airflow:8080/auth/fab/v1"
    assert c._token_url == "http://airflow:8080/auth/token"
    assert "Basic" not in c.configuration.auth_settings()


def test_auth_manager_uses_access_token_on_airflow_3(monkeypatch, fresh_client_cache):
    _airflow_3(monkeypatch, token="tok")
    c = auth_manager.get_auth_manager_api_client()
    assert c is not auth_manager.api_client
    assert c.configuration.host == "http://airflow:8080/auth/fab/v1"
    assert c.default_headers["Authorization"] == "Bearer tok"


def test_auth_manager_basic_auth_opt_in_for_legacy_fab(monkeypatch, fresh_client_cache):
    _airflow_3(monkeypatch, username="admin", password="pw", token="tok", basic="true")
    c = auth_manager.get_auth_manager_api_client()
    assert not isinstance(c, core_client.JwtAuthApiClient)
    assert c.configuration.auth_settings()["Basic"]["value"].startswith("Basic ")
    assert "Authorization" not in c.default_headers


def test_auth_manager_basic_auth_opt_in_without_credentials_is_permanent(
    monkeypatch, fresh_client_cache
):
    _airflow_3(monkeypatch, token="tok", basic="true")
    with pytest.raises(kopf.PermanentError, match="AIRFLOW_USERNAME"):
        auth_manager.get_auth_manager_api_client()


def test_auth_manager_without_credentials_is_permanent(monkeypatch, fresh_client_cache):
    _airflow_3(monkeypatch)
    with pytest.raises(kopf.PermanentError):
        auth_manager.get_auth_manager_api_client()


def test_auth_manager_api_quotes_names_and_sends_update_mask():
    client = MagicMock()
    client.call_api.return_value = SimpleNamespace(data=b'{"name": "x"}')
    api = auth_manager.AuthManagerApi(lambda: client)

    assert api.get_role("Data Engineers") == {"name": "x"}
    assert client.call_api.call_args.args[:2] == ("/roles/Data%20Engineers", "GET")

    api.patch_user("jane", {"email": "e"}, update_mask=["email", "roles"])
    kwargs = client.call_api.call_args.kwargs
    assert client.call_api.call_args.args[:2] == ("/users/jane", "PATCH")
    assert kwargs["query_params"] == [("update_mask", "email,roles")]
    assert kwargs["body"] == {"email": "e"}


# --- AIRFLOW_AUTH_NAMESPACES limits where users and roles are managed from --


def _limit_auth(monkeypatch, *namespaces):
    monkeypatch.setattr(reconcile, "AUTH_NAMESPACES", frozenset(namespaces))


CREATED = {"create_role": {"message": "created"}, "create_user": {"message": "c"}}


@pytest.mark.parametrize("allowed", [(), ("ns",), ("*",), ("admin-ns", "ns")])
def test_auth_gate_allows_unset_listed_and_wildcard(monkeypatch, allowed):
    _limit_auth(monkeypatch, *allowed)
    assert reconcile.auth_resources_allowed("ns")


def test_auth_gate_denies_unlisted_namespace(monkeypatch):
    _limit_auth(monkeypatch, "admin-ns")
    assert not reconcile.auth_resources_allowed("ns")


def test_create_role_outside_auth_namespaces_is_denied(role_api, monkeypatch):
    _limit_auth(monkeypatch, "admin-ns")
    patch = _patch()
    with pytest.raises(kopf.PermanentError):
        roles.create_role(
            spec=ROLE_SPEC, name="data-eng", namespace="ns", logger=logger, patch=patch
        )
    role_api.post_role.assert_not_called()
    assert patch.status["phase"] == "Error"
    assert "AIRFLOW_AUTH_NAMESPACES" in patch.status["message"]


def test_create_role_in_auth_namespace_is_allowed(role_api, monkeypatch):
    _limit_auth(monkeypatch, "ns")
    roles.create_role(
        spec=ROLE_SPEC, name="data-eng", namespace="ns", logger=logger, patch=_patch()
    )
    role_api.post_role.assert_called_once()


def test_reconcile_role_outside_auth_namespaces_is_denied(role_api, monkeypatch):
    _limit_auth(monkeypatch, "admin-ns")
    patch = _patch()
    with pytest.raises(kopf.PermanentError):
        roles.reconcile_role(
            spec=ROLE_SPEC,
            name="data-eng",
            namespace="ns",
            logger=logger,
            patch=patch,
            status=CREATED,
        )
    role_api.patch_role.assert_not_called()
    role_api.post_role.assert_not_called()
    assert "AIRFLOW_AUTH_NAMESPACES" in patch.status["message"]


def test_create_user_outside_auth_namespaces_is_denied(user_api, monkeypatch):
    _limit_auth(monkeypatch, "admin-ns")
    patch = _patch()
    with pytest.raises(kopf.PermanentError):
        users.create_user(
            spec=USER_SPEC, name="jane", namespace="ns", logger=logger, patch=patch
        )
    user_api.post_user.assert_not_called()
    assert "AIRFLOW_AUTH_NAMESPACES" in patch.status["message"]


def test_create_user_in_auth_namespace_is_allowed(user_api, monkeypatch):
    _limit_auth(monkeypatch, "ns")
    users.create_user(
        spec=USER_SPEC, name="jane", namespace="ns", logger=logger, patch=_patch()
    )
    user_api.post_user.assert_called_once()


def test_reconcile_user_outside_auth_namespaces_is_denied(user_api, monkeypatch):
    _limit_auth(monkeypatch, "admin-ns")
    with pytest.raises(kopf.PermanentError):
        users.reconcile_user(
            spec=USER_SPEC,
            name="jane",
            namespace="ns",
            logger=logger,
            patch=_patch(),
            status=CREATED,
        )
    user_api.patch_user.assert_not_called()
    user_api.post_user.assert_not_called()


@pytest.mark.parametrize("adopt", [False, True])
def test_delete_outside_auth_namespaces_leaves_uncreated_objects(
    role_api, user_api, monkeypatch, adopt
):
    # A denied create never recorded ownership, and spec.adopt (even from an
    # adopting namespace) must not let the resource delete someone else's
    # user or role. The handler still returns so the finalizer is released.
    _limit_auth(monkeypatch, "admin-ns")
    roles.delete_role(
        spec={**ROLE_SPEC, "adopt": adopt},
        name="data-eng",
        namespace="ns",
        logger=logger,
    )
    users.delete_user(
        spec={**USER_SPEC, "adopt": adopt}, name="jane", namespace="ns", logger=logger
    )
    role_api.delete_role.assert_not_called()
    user_api.delete_user.assert_not_called()


def test_delete_outside_auth_namespaces_cleans_up_objects_it_created(
    role_api, user_api, monkeypatch
):
    # Created before the namespace was excluded: the resource still owns the
    # object, so deleting the resource removes it instead of orphaning it.
    _limit_auth(monkeypatch, "admin-ns")
    roles.delete_role(
        spec=ROLE_SPEC, name="data-eng", namespace="ns", logger=logger, status=CREATED
    )
    users.delete_user(
        spec=USER_SPEC, name="jane", namespace="ns", logger=logger, status=CREATED
    )
    role_api.delete_role.assert_called_once_with("Data Engineers")
    user_api.delete_user.assert_called_once_with("jane")
