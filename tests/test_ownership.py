"""Which Airflow object a resource may create, change and delete."""

import logging
from types import SimpleNamespace
from unittest.mock import MagicMock

import kopf
import pytest
import urllib3.exceptions
from airflow_client.client.exceptions import ApiException, NotFoundException

import config.reconcile as reconcile
import resources.dags as dags
import resources.pools as pools
import resources.roles as roles
import resources.users as users
from config.ownership import UNCONFIRMED_KEY

SPEC = {"slots": 5}
MISSING = NotFoundException(status=404, reason="Not Found")
CREATED = {"create_pool": {"name": "p", "adopted": False}}
ADOPTED = {"create_pool": {"name": "p", "adopted": True}}


@pytest.fixture
def api(monkeypatch):
    api = MagicMock()
    api.get_pool.return_value.data = b'{"description": null}'
    api.get_pool.side_effect = MISSING
    monkeypatch.setattr(pools, "pools_api", api)
    return api


def _args(spec=SPEC, name="p", **kw):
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
    assert handler(**args) is None


# --- records ---------------------------------------------------------------


def test_create_records_name_and_origin(api):
    record = pools.create_pool(**_args())
    assert (record["name"], record["adopted"]) == ("p", False)

    api.get_pool.side_effect = None
    record = pools.create_pool(**_args({**SPEC, "adopt": True}))
    assert record["adopted"] is True
    api.patch_pool.assert_called_once()


def test_existing_object_is_left_alone_without_adopt(api):
    api.get_pool.side_effect = None
    with pytest.raises(kopf.PermanentError, match="spec.adopt"):
        pools.create_pool(**_args())
    api.post_pool.assert_not_called()
    api.patch_pool.assert_not_called()


def test_conflict_about_another_value_is_not_reported_as_existing(api):
    api.post_pool.side_effect = ApiException(status=409, reason="email taken")
    with pytest.raises(kopf.PermanentError, match="one of its values"):
        pools.create_pool(**_args({**SPEC, "adopt": True}))
    api.patch_pool.assert_not_called()


# --- a first create that failed --------------------------------------------


@pytest.mark.parametrize("reason", ["update", "resume"])
def test_update_or_restart_makes_a_create_that_never_succeeded(api, reason):
    args = _args(reason=reason)
    pools.reconcile_pool(**args)
    api.post_pool.assert_called_once()
    assert args["patch"].status["create_pool"]["name"] == "p"
    assert args["patch"].status["phase"] == "Synced"


@pytest.mark.parametrize("reason", ["create", None])
def test_create_is_not_raced_while_it_is_still_retried(api, reason):
    pools.reconcile_pool(**_args(reason=reason))
    api.post_pool.assert_not_called()


# --- a create whose answer was lost ----------------------------------------


@pytest.mark.parametrize(
    "error",
    [
        ApiException(status=504, reason="Gateway Timeout"),
        urllib3.exceptions.ReadTimeoutError(None, "/pools", "timed out"),
    ],
)
def test_lost_answer_is_recognised_on_retry(api, error):
    api.post_pool.side_effect = error
    args = _args()
    with pytest.raises(kopf.TemporaryError):
        pools.create_pool(**args)
    status = args["patch"].status
    assert status[UNCONFIRMED_KEY] == "p"

    api.get_pool.side_effect = None
    args = _args(status=status)
    record = pools.create_pool(**args)
    assert record["adopted"] is False
    assert args["patch"].status[UNCONFIRMED_KEY] is None
    api.patch_pool.assert_called_once()


@pytest.mark.parametrize(
    "error",
    [
        ApiException(status=403, reason="Forbidden"),
        urllib3.exceptions.MaxRetryError(
            None, "/pools", urllib3.exceptions.NewConnectionError(None, "refused")
        ),
    ],
)
def test_request_that_changed_nothing_claims_nothing(api, error):
    api.post_pool.side_effect = error
    args = _args()
    with pytest.raises(kopf.TemporaryError):
        pools.create_pool(**args)
    assert UNCONFIRMED_KEY not in args["patch"].status


def test_delete_after_a_lost_answer_removes_the_object(api):
    _delete(pools.delete_pool, status={UNCONFIRMED_KEY: "p"})
    api.delete_pool.assert_called_once()


# --- adopted objects -------------------------------------------------------


def test_adopted_object_is_managed_while_adopt_is_set(api):
    spec = {**SPEC, "adopt": True}
    api.get_pool.side_effect = None
    pools.reconcile_pool(**_args(spec, status=ADOPTED))
    api.patch_pool.assert_called_once()
    _delete(pools.delete_pool, spec=spec, status=ADOPTED)
    api.delete_pool.assert_called_once()


@pytest.mark.parametrize("adopt, allowed", [(False, True), (True, False)])
def test_adopted_object_is_given_back(api, monkeypatch, adopt, allowed):
    monkeypatch.setattr(
        reconcile, "ADOPT_NAMESPACES", frozenset({"ns"} if allowed else ())
    )
    spec = {**SPEC, "adopt": adopt}
    with pytest.raises(kopf.PermanentError):
        pools.reconcile_pool(**_args(spec, status=ADOPTED))
    _delete(pools.delete_pool, spec=spec, status=ADOPTED)
    api.patch_pool.assert_not_called()
    api.delete_pool.assert_not_called()


def test_created_object_does_not_need_adopt(api):
    pools.reconcile_pool(**_args(status=CREATED))
    api.patch_pool.assert_called_once()


def test_adopted_role_outside_auth_namespaces_is_left(monkeypatch):
    api = MagicMock()
    monkeypatch.setattr(roles, "auth_manager_api", api)
    monkeypatch.setattr(reconcile, "AUTH_NAMESPACES", frozenset({"admin-ns"}))
    _delete(
        roles.delete_role,
        spec={"actions": [], "adopt": True},
        status={"create_role": {"name": "p", "adopted": True}},
    )
    api.delete_role.assert_not_called()


# --- renames ---------------------------------------------------------------


@pytest.mark.parametrize(
    "record",
    [
        {"name": "team-role", "adopted": False},
        # Written by releases that recorded only a message.
        {"message": "Role team-role created successfully."},
    ],
)
def test_renamed_role_keeps_to_the_object_it_created(monkeypatch, record):
    api = MagicMock()
    monkeypatch.setattr(roles, "auth_manager_api", api)
    spec = {"name": "other", "actions": []}
    status = {"create_role": record}
    with pytest.raises(kopf.PermanentError, match="can't be renamed"):
        old = {"spec": {**spec, "name": "team-role"}}
        roles.reconcile_role(**_args(spec, status=status, reason="update", old=old))
    api.patch_role.assert_not_called()

    _delete(roles.delete_role, spec=spec, status=status)
    api.delete_role.assert_called_once_with("team-role")


# --- deletes ---------------------------------------------------------------


def test_timer_does_not_bring_back_a_deleted_object(api):
    api.patch_pool.side_effect = MISSING
    meta = {"deletionTimestamp": "2027-01-01T00:00:00Z"}
    pools.reconcile_pool(**_args(status=CREATED, meta=meta))
    api.post_pool.assert_not_called()


# --- users -----------------------------------------------------------------


@pytest.mark.parametrize(
    "v2", [b'{"detail":"Unknown roles: \'a\'"}', "Unknown roles: a"]
)
def test_user_waits_for_its_role(monkeypatch, v2):
    api = MagicMock()
    api.get_user.side_effect = MISSING
    error = ApiException(status=400, reason="Bad Request")
    error.body = v2
    api.post_user.side_effect = error
    monkeypatch.setattr(users, "auth_manager_api", api)
    monkeypatch.setattr(users, "get_secret_value_with_version", lambda *a: ("x", "1"))
    spec = {
        "email": "a@example.com",
        "firstName": "A",
        "lastName": "L",
        "roles": ["a"],
        "passwordSecretRef": {"name": "s", "key": "k"},
    }
    with pytest.raises(kopf.TemporaryError, match="spec.roles"):
        users.create_user(**_args(spec))


# --- dags ------------------------------------------------------------------


@pytest.fixture
def folder(monkeypatch):
    store = {}
    backend = SimpleNamespace(
        read=store.get,
        write=store.__setitem__,
        delete=lambda name: store.pop(name, None),
    )
    api = MagicMock()
    api.get_dag.side_effect = lambda dag_id, **kw: MagicMock(
        data=f'{{"fileloc": "/dags/{dag_id}.py"}}'
    )
    monkeypatch.setattr(dags, "dags_api", api)
    monkeypatch.setattr(dags, "get_backend", lambda: backend)
    return SimpleNamespace(store=store, api=api)


def _dag(dag_id, **kw):
    return {"dagId": dag_id, "isPaused": True, "source": {"code": "x = 1\n"}, **kw}


def test_changed_dag_id_removes_the_old_file(folder):
    args = _args(_dag("etl_v1"))
    dags.create_dag(**args)
    dags.reconcile_dag(**_args(_dag("etl_v2"), status=args["patch"].status))
    assert list(folder.store) == ["etl_v2.py"]


def test_dag_is_not_uploaded_once_deleted(folder):
    meta = {"deletionTimestamp": "2027-01-01T00:00:00Z"}
    with pytest.raises(kopf.PermanentError):
        dags.reconcile_dag(**_args(_dag("d"), meta=meta))
    assert folder.store == {}


def test_delete_dag_record_is_retried(folder, monkeypatch):
    # The files that prove ownership are gone by the retry, and this namespace
    # may not adopt.
    monkeypatch.setattr(reconcile, "ADOPT_NAMESPACES", frozenset())
    spec = _dag("d", deleteDag=True)
    dags.create_dag(**_args(spec))
    folder.api.delete_dag.side_effect = ApiException(status=409, reason="Conflict")
    args = _args(spec)
    with pytest.raises(kopf.TemporaryError):
        dags.delete_dag(**args)
    assert folder.store == {}

    folder.api.delete_dag.side_effect = None
    dags.delete_dag(**_args(spec, status=args["patch"].status))
    assert folder.api.delete_dag.call_count == 2


def test_slow_fetch_does_not_undo_a_newer_spec(folder, monkeypatch):
    spec = _dag("d")
    fetch = dags._resolve_source

    def edited_meanwhile(source, namespace, logger):
        data = fetch(source, namespace, logger)
        spec["source"] = {"code": "x = 2\n"}
        return data

    monkeypatch.setattr(dags, "_resolve_source", edited_meanwhile)
    dags.reconcile_dag(**_args(spec))
    assert folder.store["d.py"].endswith(b"x = 2\n")


def test_file_left_behind_is_reported(folder, monkeypatch):
    events = []
    monkeypatch.setattr(kopf, "warn", lambda body, **kw: events.append(kw["reason"]))
    monkeypatch.setattr(dags, "get_backend", lambda: None)
    _delete(
        dags.delete_dag, spec=_dag("d"), status={dags.DELIVERED_KEY: "d"}, body="cr"
    )
    assert events == ["FileLeftBehind"]
