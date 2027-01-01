"""Values taken out of a spec must not silently stay in Airflow."""

import logging
from types import SimpleNamespace
from unittest.mock import MagicMock

import kopf
import pytest

import resources.connections as connections
import resources.pools as pools
import resources.roles as roles
import resources.users as users
import resources.variables as variables


def _args(spec, **kw):
    return {
        "spec": spec,
        "name": "x",
        "namespace": "ns",
        "logger": logging.getLogger("test"),
        "patch": SimpleNamespace(status={}),
        **kw,
    }


def _record(kind, adopted=False, **status):
    return {f"create_{kind}": {"name": "x", "adopted": adopted}, **status}


@pytest.fixture
def api(monkeypatch):
    api = MagicMock()
    monkeypatch.setattr(connections, "connections_api", api)
    monkeypatch.setattr(pools, "pools_api", api)
    monkeypatch.setattr(variables, "variables_api", api)
    monkeypatch.setattr(roles, "auth_manager_api", api)
    monkeypatch.setattr(users, "auth_manager_api", api)
    return api


def test_connection_fields_are_cleared(api):
    spec = {"connType": "http", "host": "h"}
    connections.reconcile_connection(**_args(spec, status=_record("connection")))
    body = api.patch_connection.call_args.kwargs["connection"].to_dict()
    assert body["host"] == "h"
    assert all(body[f] is None for f in ("login", "port", "schema", "extra"))
    # Airflow 2 rejects a null password, and both versions ignore it.
    assert "password" not in body


def test_removed_connection_password_recreates_it(api):
    connections.reconcile_connection(
        **_args(
            {"connType": "http"},
            status=_record("connection"),
            old={"spec": {"connType": "http", "password": {"value": "p"}}},
        )
    )
    api.delete_connection.assert_called_once()
    assert "password" not in api.post_connection.call_args.args[0].to_dict()
    api.patch_connection.assert_not_called()


def test_adopted_connection_keeps_fields_nobody_manages(api):
    spec = {"connType": "http", "adopt": True}
    connections.reconcile_connection(
        **_args(
            spec,
            status=_record("connection", adopted=True),
            old={"spec": {**spec, "password": {"value": "p"}}},
        )
    )
    body = api.patch_connection.call_args.kwargs["connection"].to_dict()
    assert set(body) == {"connection_id", "conn_type"}
    api.delete_connection.assert_not_called()


@pytest.mark.parametrize("v2, empty", [(False, ""), (True, None)])
def test_variable_description_is_cleared(api, monkeypatch, v2, empty):
    monkeypatch.setattr(variables, "IS_API_V2", v2)
    variables.reconcile_variable(**_args({"value": "v"}, status=_record("variable")))
    assert (
        api.patch_variable.call_args.kwargs["variable"].to_dict()["description"]
        == empty
    )


def test_pool_description_is_cleared_or_kept(api):
    api.get_pool.return_value.data = b'{"description": "theirs"}'
    pools.reconcile_pool(**_args({"slots": 1}, status=_record("pool")))
    assert api.patch_pool.call_args.kwargs["pool"].to_dict()["description"] is None

    spec = {"slots": 1, "adopt": True}
    pools.reconcile_pool(**_args(spec, status=_record("pool", adopted=True)))
    assert api.patch_pool.call_args.kwargs["pool"].to_dict()["description"] == "theirs"


READ = {"action": "can_read", "resource": "DAGs"}
DELETE = {"action": "can_delete", "resource": "Connections"}


def _api_role(*actions):
    return {
        "actions": [
            {"action": {"name": a["action"]}, "resource": {"name": a["resource"]}}
            for a in actions
        ]
    }


def test_permission_airflow_did_not_revoke_is_reported(api):
    api.get_role.return_value = _api_role(READ, DELETE)
    status = _record(
        "role", grantedPermissions=["can_delete on Connections", "can_read on DAGs"]
    )
    args = _args({"actions": [READ]}, status=status)
    with pytest.raises(kopf.PermanentError, match="can_delete on Connections"):
        roles.reconcile_role(**args)
    # Remembered, so the next reconcile reports it again.
    assert "can_delete on Connections" in args["patch"].status["grantedPermissions"]

    api.get_role.return_value = _api_role(READ)
    args = _args({"actions": [READ]}, status=status)
    roles.reconcile_role(**args)
    assert args["patch"].status["grantedPermissions"] == ["can_read on DAGs"]


def test_permissions_added_by_others_are_not_reported(api):
    status = _record("role", grantedPermissions=["can_read on DAGs"])
    roles.reconcile_role(**_args({"actions": [READ]}, status=status))
    api.get_role.assert_not_called()


USER = {
    "email": "a@example.com",
    "firstName": "A",
    "lastName": "L",
    "roles": ["Viewer"],
    "passwordSecretRef": {"name": "s", "key": "new"},
}


def test_password_key_change_sends_the_password(api, monkeypatch):
    monkeypatch.setattr(users, "get_secret_value_with_version", lambda *a: ("p", "1"))
    status = _record("user", passwordSecretVersion="s/old@1")
    users.reconcile_user(**_args(USER, status=status))
    assert api.patch_user.call_args.args[1]["password"] == "p"


def test_roles_are_applied_while_the_password_secret_is_missing(api, monkeypatch):
    monkeypatch.setattr(
        users,
        "get_secret_value_with_version",
        MagicMock(side_effect=ValueError("gone")),
    )
    with pytest.raises(kopf.TemporaryError):
        users.reconcile_user(**_args(USER, status=_record("user")))
    assert api.patch_user.call_args.args[1]["roles"] == [{"name": "Viewer"}]
    assert "password" not in api.patch_user.call_args.args[1]
