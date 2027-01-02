"""Status written by 0.13.0 and earlier, and resources that compete for a name."""

import logging
from types import SimpleNamespace
from unittest.mock import MagicMock

import kopf
import pytest
from airflow_client.client.exceptions import ApiException, NotFoundException

import resources.connections as connections
import resources.pools as pools
import resources.roles as roles
import resources.users as users
from config.ownership import UNCONFIRMED_KEY

MISSING = NotFoundException(status=404, reason="Not Found")
USER = {
    "username": "jane",
    "email": "a@example.com",
    "firstName": "A",
    "lastName": "L",
    "roles": ["Viewer"],
    "passwordSecretRef": {"name": "s", "key": "k"},
}


@pytest.fixture
def api(monkeypatch):
    api = MagicMock()
    for get in (api.get_pool, api.get_user, api.get_role):
        get.side_effect = MISSING
    monkeypatch.setattr(connections, "connections_api", api)
    monkeypatch.setattr(pools, "pools_api", api)
    monkeypatch.setattr(roles, "auth_manager_api", api)
    monkeypatch.setattr(users, "auth_manager_api", api)
    monkeypatch.setattr(users, "get_secret_value_with_version", lambda *a: ("p", "12"))
    return api


def _args(spec, name="x", **kw):
    return {
        "spec": spec,
        "name": name,
        "namespace": "ns",
        "logger": logging.getLogger("test"),
        "patch": SimpleNamespace(status={}),
        **kw,
    }


def _delete(handler, **kw):
    args = _args(**kw)
    args.pop("patch")
    handler(**args)


def test_fields_of_an_object_that_may_be_adopted_are_kept(api):
    spec = {"connType": "http", "adopt": True}
    status = {"create_connection": {"message": "Connection x created successfully."}}
    connections.reconcile_connection(**_args(spec, status=status))
    body = api.patch_connection.call_args.kwargs["connection"].to_dict()
    assert set(body) == {"connection_id", "conn_type"}


def test_upgrade_does_not_reset_passwords(api):
    status = {
        "create_user": {"message": "User jane created successfully."},
        "passwordSecretVersion": "12",
    }
    args = _args(USER, status=status, reason="resume")
    users.reconcile_user(**args)
    assert "password" not in api.patch_user.call_args.args[1]
    assert args["patch"].status["passwordSecretVersion"] == "s/k@12"


def test_user_renamed_before_the_upgrade_stays_managed(api):
    spec = {**USER, "username": "jane.doe"}
    status = {"create_user": {"message": "User jane created successfully."}}
    args = _args(spec, status=status, reason="resume", old={"spec": spec})
    users.reconcile_user(**args)
    assert api.patch_user.call_args.args[0] == "jane.doe"

    _delete(users.delete_user, spec=spec, status=args["patch"].status)
    api.delete_user.assert_called_once_with("jane.doe")


def test_rename_after_the_upgrade_is_refused_for_good(api):
    status = {"create_role": {"message": "Role a created successfully."}}
    spec = {"name": "Admin", "actions": []}
    args = _args(
        spec, status=status, reason="update", old={"spec": {"name": "a", "actions": []}}
    )
    with pytest.raises(kopf.PermanentError, match="can't be renamed"):
        roles.reconcile_role(**args)
    # The next timer has no old spec, only what the update recorded.
    with pytest.raises(kopf.PermanentError, match="can't be renamed"):
        roles.reconcile_role(**_args(spec, status=args["patch"].status))
    api.patch_role.assert_not_called()


def _lose_answer(api, name):
    api.get_pool.side_effect = MISSING
    api.post_pool.side_effect = ApiException(status=504, reason="Gateway Timeout")
    args = _args({"slots": 1}, name)
    with pytest.raises(kopf.TemporaryError):
        pools.create_pool(**args)
    api.post_pool.side_effect = None
    return args["patch"].status


def test_object_another_resource_created_is_not_claimed(api):
    status = _lose_answer(api, "etl")
    pools.create_pool(**_args({"slots": 9}, "etl", namespace="other"))

    api.get_pool.side_effect = None
    with pytest.raises(kopf.PermanentError, match="already exists"):
        pools.create_pool(**_args({"slots": 1}, "etl", status=status))
    _delete(pools.delete_pool, spec={"slots": 1}, name="etl", status=status)
    api.patch_pool.assert_not_called()
    api.delete_pool.assert_not_called()


def test_retry_that_finds_nothing_gives_up_the_claim(api):
    status = _lose_answer(api, "etl2")
    api.post_pool.side_effect = ApiException(status=422, reason="bad")
    args = _args({"slots": 1}, "etl2", status=status)
    with pytest.raises(kopf.PermanentError):
        pools.create_pool(**args)
    assert args["patch"].status[UNCONFIRMED_KEY] is None


def test_server_error_claims_nothing(api):
    api.post_pool.side_effect = ApiException(status=503, reason="Unavailable")
    args = _args({"slots": 1}, "etl3")
    with pytest.raises(kopf.TemporaryError):
        pools.create_pool(**args)
    assert UNCONFIRMED_KEY not in args["patch"].status


def test_rename_after_a_lost_answer_keeps_track_of_the_first_user(api):
    spec = {**USER, "username": "jane.doe"}
    status = {UNCONFIRMED_KEY: "jane"}
    with pytest.raises(kopf.PermanentError, match="jane may already"):
        users.reconcile_user(**_args(spec, status=status, reason="update"))
    api.post_user.assert_not_called()
    _delete(users.delete_user, spec=spec, status=status)
    api.delete_user.assert_called_once_with("jane")


def test_waiting_timer_uses_the_newest_spec(api, monkeypatch):
    """The timer waits for an update that removes the password."""
    spec = {"connType": "http", "password": {"value": "old"}}

    class EditedWhileWaiting:
        def __enter__(self):
            del spec["password"]

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(
        "config.ownership._locks", {("Connection", "x"): EditedWhileWaiting()}
    )
    status = {"create_connection": {"name": "x", "adopted": False}}
    connections.reconcile_connection(**_args(spec, status=status))
    body = api.patch_connection.call_args.kwargs["connection"].to_dict()
    assert "password" not in body
