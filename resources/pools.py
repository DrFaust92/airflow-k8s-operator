import json

import kopf
from airflow_client.client.api.pool_api import PoolApi
from airflow_client.client.exceptions import NotFoundException
from airflow_client.client.model.pool import Pool

from config.base import (
    IS_API_V2,
    OPERATOR_RECONCILE_INTERVAL,
    OPERATOR_RECONCILE_INTERVAL_DELAY,
)
from config.client import api_client
from config.metrics import set_managed
from config.ownership import Ownership, is_deleting, should_create
from config.reconcile import DELETE_MAX_RETRIES, track
from resources.schemas import PoolSpec

pools_api = PoolApi(api_client=api_client)


def _build_pool(name, spec) -> Pool:
    parsed = PoolSpec.model_validate(spec)
    fields = {
        "name": name,
        "description": parsed.description,
        "include_deferred": parsed.include_deferred,
        "slots": parsed.slots,
        # team_name is an Airflow 3 (v2) multi-team field; only send it there.
        "team_name": parsed.team_name if IS_API_V2 else None,
    }
    # The airflow client model rejects None for optional fields.
    return Pool(**{k: v for k, v in fields.items() if v is not None})


def _patch_pool(name, pool: Pool, created: bool):
    """Update the pool, always sending a description: Airflow 2 keeps the old one
    if it is missing, and Airflow 3 rejects the request. Without one in the spec,
    clear it on a pool this resource created and keep it on an adopted one."""
    body = pool.to_dict()
    if "description" not in body:
        body["description"] = None
        if not created:
            current = pools_api.get_pool(pool_name=name, _preload_content=False)
            body["description"] = json.loads(current.data).get("description")
    # The client model otherwise rejects None.
    pool = Pool(**body, _check_type=False)
    pools_api.patch_pool(pool_name=name, pool=pool, _preload_content=False)


def _ownership(spec, name, namespace, status, logger, patch=None) -> Ownership:
    return Ownership(
        kind="Pool",
        name=name,
        handler="create_pool",
        adopt=PoolSpec.model_validate(spec).adopt,
        namespace=namespace,
        status=status,
        logger=logger,
        patch=patch,
    )


def _create(ownership, spec, name, namespace, logger) -> dict:
    pool = _build_pool(name, spec)
    record = ownership.create(
        get=lambda: pools_api.get_pool(pool_name=name, _preload_content=False),
        post=lambda: pools_api.post_pool(pool, _preload_content=False),
        update=lambda: _patch_pool(name, pool, created=False),
    )
    return record


@kopf.on.create("airflow.drfaust92", "v1beta1", "pools")
def create_pool(spec, name, namespace, logger, patch, status=None, **kwargs):
    logger.info(f"Creating Airflow Pool: {name}")
    ownership = _ownership(spec, name, namespace, status, logger, patch)
    with track("pool", "create", logger, patch=patch):
        record = _create(ownership, spec, name, namespace, logger)
    set_managed("pool", kwargs.get("uid"), True)
    return record


@kopf.on.resume("airflow.drfaust92", "v1beta1", "pools")
@kopf.on.update("airflow.drfaust92", "v1beta1", "pools")
@kopf.on.timer(
    "airflow.drfaust92",
    "v1beta1",
    "pools",
    interval=OPERATOR_RECONCILE_INTERVAL,
    initial_delay=OPERATOR_RECONCILE_INTERVAL_DELAY,
)
def reconcile_pool(
    spec,
    name,
    namespace,
    logger,
    patch,
    status=None,
    reason=None,
    meta=None,
    **kwargs,
):
    logger.info(f"Reconciling Airflow Pool: {name}")
    ownership = _ownership(spec, name, namespace, status, logger, patch)
    if should_create(ownership, reason):
        with track("pool", "create", logger, patch=patch):
            patch.status["create_pool"] = _create(
                ownership, spec, name, namespace, logger
            )
        set_managed("pool", kwargs.get("uid"), True)
        return None
    if not ownership.exists:
        logger.info(f"Pool {name} is not managed by this resource; skipping")
        return None
    set_managed("pool", kwargs.get("uid"), True)
    with track("pool", "update", logger, patch=patch), ownership.lock:
        ownership.check()
        pool = _build_pool(name, spec)
        try:
            _patch_pool(name, pool, ownership.created)
        except NotFoundException:
            if is_deleting(meta):
                return None
            logger.info(f"Pool {name} missing in Airflow; recreating")
            pools_api.post_pool(pool, _preload_content=False)
    return {"message": f"Pool {name} reconciled successfully."}


@kopf.on.delete("airflow.drfaust92", "v1beta1", "pools", retries=DELETE_MAX_RETRIES)
def delete_pool(spec, name, namespace, logger, retry=0, status=None, **kwargs):
    # retries caps how long a failing delete blocks: after DELETE_MAX_RETRIES
    # attempts kopf gives up and releases the finalizer instead of wedging the
    # resource forever. The final attempt emits a Warning event + metric.
    #
    # Returns nothing: with a result to store, kopf skips its re-check of a
    # resource whose timer is still running, and it stays in Terminating.
    if _ownership(spec, name, namespace, status, logger).deletable_name() is None:
        logger.info(f"Pool {name} is not managed by this resource; leaving it")
        return
    logger.info(f"Deleting Airflow Pool: {name}")
    with track(
        "pool",
        "delete",
        logger,
        delay=10,
        retry=retry,
        max_retries=DELETE_MAX_RETRIES,
        body=kwargs.get("body"),
    ):
        try:
            pools_api.delete_pool(pool_name=name, _preload_content=False)
        except NotFoundException:
            logger.info(f"Pool {name} already absent in Airflow")
        set_managed("pool", kwargs.get("uid"), False)
