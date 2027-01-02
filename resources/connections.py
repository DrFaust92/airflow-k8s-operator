import kopf
from airflow_client.client.api.connection_api import ConnectionApi
from airflow_client.client.exceptions import NotFoundException
from airflow_client.client.model.connection import Connection

from config.base import (
    IS_API_V2,
    OPERATOR_RECONCILE_INTERVAL,
    OPERATOR_RECONCILE_INTERVAL_DELAY,
)
from config.client import api_client
from config.k8s_secret import resolve_value
from config.metrics import set_managed
from config.ownership import Ownership, is_deleting, should_create
from config.reconcile import DELETE_MAX_RETRIES, track
from resources.schemas import ConnectionSpec

connections_api = ConnectionApi(api_client=api_client)

# Airflow keeps the old value of a field that is missing from a PATCH; null clears
# it. The password is not here because Airflow ignores an empty one.
_CLEARABLE = ("description", "host", "login", "port", "schema", "extra")


def _build_connection(name, spec, namespace, logger) -> Connection:
    parsed = ConnectionSpec.model_validate(spec)
    # Resolve sensitive fields from direct values or secret references.
    login = (
        resolve_value(spec["login"], namespace, logger=logger)
        if spec.get("login")
        else None
    )
    password = (
        resolve_value(spec["password"], namespace, logger=logger)
        if spec.get("password")
        else None
    )
    fields = {
        "connection_id": name,
        "conn_type": parsed.conn_type,
        "description": parsed.description,
        "host": parsed.host,
        "login": login,
        "password": password,
        "port": parsed.port,
        "schema": parsed.schema_,
        "extra": parsed.extra,
        # team_name is an Airflow 3 (v2) multi-team field; only send it there.
        "team_name": parsed.team_name if IS_API_V2 else None,
    }
    # The airflow client model rejects None for optional str fields, so only
    # pass the fields that are actually set.
    return Connection(**{k: v for k, v in fields.items() if v is not None})


def _with_cleared_fields(connection: Connection) -> Connection:
    """The PATCH body with null for every optional field the spec doesn't set."""
    fields = {**dict.fromkeys(_CLEARABLE), **connection.to_dict()}
    # The client model otherwise rejects None.
    return Connection(**fields, _check_type=False)


def _password_removed(old, spec) -> bool:
    return bool(((old or {}).get("spec") or {}).get("password")) and not spec.get(
        "password"
    )


def _ownership(spec, name, namespace, status, logger, patch=None) -> Ownership:
    return Ownership(
        kind="Connection",
        name=name,
        handler="create_connection",
        adopt=ConnectionSpec.model_validate(spec).adopt,
        namespace=namespace,
        status=status,
        logger=logger,
        patch=patch,
    )


def _create(ownership, spec, name, namespace, logger) -> dict:
    connection = _build_connection(name, spec, namespace, logger)
    record = ownership.create(
        get=lambda: connections_api.get_connection(
            connection_id=name, _preload_content=False
        ),
        post=lambda: connections_api.post_connection(
            connection, _preload_content=False
        ),
        update=lambda: connections_api.patch_connection(
            connection_id=name, connection=connection, _preload_content=False
        ),
    )
    return record


@kopf.on.create("airflow.drfaust92", "v1beta1", "connections")
def create_connection(spec, name, namespace, logger, patch, status=None, **kwargs):
    logger.info(f"Creating Airflow Connection: {name}")
    ownership = _ownership(spec, name, namespace, status, logger, patch)
    with track("connection", "create", logger, patch=patch):
        record = _create(ownership, spec, name, namespace, logger)
    set_managed("connection", kwargs.get("uid"), True)
    return record


@kopf.on.resume("airflow.drfaust92", "v1beta1", "connections")
@kopf.on.update("airflow.drfaust92", "v1beta1", "connections")
@kopf.on.timer(
    "airflow.drfaust92",
    "v1beta1",
    "connections",
    interval=OPERATOR_RECONCILE_INTERVAL,
    initial_delay=OPERATOR_RECONCILE_INTERVAL_DELAY,
)
def reconcile_connection(
    spec,
    name,
    namespace,
    logger,
    patch,
    status=None,
    reason=None,
    meta=None,
    old=None,
    **kwargs,
):
    logger.info(f"Reconciling Airflow Connection: {name}")
    ownership = _ownership(spec, name, namespace, status, logger, patch)
    if should_create(ownership, reason):
        with track("connection", "create", logger, patch=patch):
            patch.status["create_connection"] = _create(
                ownership, spec, name, namespace, logger
            )
        set_managed("connection", kwargs.get("uid"), True)
        return None
    if not ownership.exists:
        logger.info(f"Connection {name} is not managed by this resource; skipping")
        return None
    set_managed("connection", kwargs.get("uid"), True)
    with track("connection", "update", logger, patch=patch), ownership.lock:
        ownership.check()
        connection = _build_connection(name, spec, namespace, logger)
        try:
            if ownership.created and _password_removed(old, spec):
                # Airflow has no call that clears a password.
                logger.info(f"Password removed from Connection {name}; recreating")
                connections_api.delete_connection(
                    connection_id=name, _preload_content=False
                )
                connections_api.post_connection(connection, _preload_content=False)
            elif ownership.created:
                connections_api.patch_connection(
                    connection_id=name,
                    connection=_with_cleared_fields(connection),
                    _preload_content=False,
                )
            else:
                connections_api.patch_connection(
                    connection_id=name, connection=connection, _preload_content=False
                )
        except NotFoundException:
            if is_deleting(meta):
                return None
            logger.info(f"Connection {name} missing in Airflow; recreating")
            connections_api.post_connection(connection, _preload_content=False)
    return {"message": f"Connection {name} reconciled successfully."}


@kopf.on.delete(
    "airflow.drfaust92", "v1beta1", "connections", retries=DELETE_MAX_RETRIES
)
def delete_connection(spec, name, namespace, logger, retry=0, status=None, **kwargs):
    # retries caps how long a failing delete blocks: after DELETE_MAX_RETRIES
    # attempts kopf gives up and releases the finalizer instead of wedging the
    # resource forever. The final attempt emits a Warning event + metric.
    #
    # Returns nothing: with a result to store, kopf skips its re-check of a
    # resource whose timer is still running, and it stays in Terminating.
    if _ownership(spec, name, namespace, status, logger).deletable_name() is None:
        logger.info(f"Connection {name} is not managed by this resource; leaving it")
        return
    logger.info(f"Deleting Airflow Connection: {name}")
    with track(
        "connection",
        "delete",
        logger,
        delay=10,
        retry=retry,
        max_retries=DELETE_MAX_RETRIES,
        body=kwargs.get("body"),
    ):
        try:
            connections_api.delete_connection(
                connection_id=name, _preload_content=False
            )
        except NotFoundException:
            logger.info(f"Connection {name} already absent in Airflow")
        set_managed("connection", kwargs.get("uid"), False)
