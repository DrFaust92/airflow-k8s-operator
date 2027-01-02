import kopf
from airflow_client.client.api.variable_api import VariableApi
from airflow_client.client.exceptions import NotFoundException
from airflow_client.client.model.variable import Variable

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
from resources.schemas import VariableSpec

variables_api = VariableApi(api_client=api_client)


def _build_variable(name, spec, namespace, logger) -> Variable:
    parsed = VariableSpec.model_validate(spec)
    # Value may be a direct value or resolved from a Kubernetes Secret; never
    # log the resolved value.
    var_value = resolve_value(spec, namespace, logger=logger)
    fields = {
        "key": name,
        "value": var_value,
        "description": parsed.description,
        # team_name is an Airflow 3 (v2) multi-team field; only send it there.
        "team_name": parsed.team_name if IS_API_V2 else None,
    }
    # The airflow client model rejects None for optional str fields.
    return Variable(**{k: v for k, v in fields.items() if v is not None})


def _with_cleared_fields(variable: Variable) -> Variable:
    """The PATCH body with an empty description if the spec doesn't set one:
    Airflow keeps the old value of a missing field. Airflow 2 rejects null."""
    empty = None if IS_API_V2 else ""
    # The client model otherwise rejects None.
    return Variable(
        **{"description": empty, **variable.to_dict()},
        _check_type=False,
    )


def _ownership(spec, name, namespace, status, logger, patch=None) -> Ownership:
    return Ownership(
        kind="Variable",
        name=name,
        handler="create_variable",
        adopt=VariableSpec.model_validate(spec).adopt,
        namespace=namespace,
        status=status,
        logger=logger,
        patch=patch,
    )


def _create(ownership, spec, name, namespace, logger) -> dict:
    variable = _build_variable(name, spec, namespace, logger)
    record = ownership.create(
        get=lambda: variables_api.get_variable(
            variable_key=name, _preload_content=False
        ),
        post=lambda: variables_api.post_variables(variable, _preload_content=False),
        update=lambda: variables_api.patch_variable(
            variable_key=name, variable=variable, _preload_content=False
        ),
    )
    return record


@kopf.on.create("airflow.drfaust92", "v1beta1", "variables")
def create_variable(spec, name, namespace, logger, patch, status=None, **kwargs):
    logger.info(f"Creating Airflow Variable: {name}")
    ownership = _ownership(spec, name, namespace, status, logger, patch)
    with track("variable", "create", logger, patch=patch):
        record = _create(ownership, spec, name, namespace, logger)
    set_managed("variable", kwargs.get("uid"), True)
    return record


@kopf.on.resume("airflow.drfaust92", "v1beta1", "variables")
@kopf.on.update("airflow.drfaust92", "v1beta1", "variables")
@kopf.on.timer(
    "airflow.drfaust92",
    "v1beta1",
    "variables",
    interval=OPERATOR_RECONCILE_INTERVAL,
    initial_delay=OPERATOR_RECONCILE_INTERVAL_DELAY,
)
def reconcile_variable(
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
    logger.info(f"Reconciling Airflow Variable: {name}")
    ownership = _ownership(spec, name, namespace, status, logger, patch)
    if should_create(ownership, reason):
        with track("variable", "create", logger, patch=patch):
            patch.status["create_variable"] = _create(
                ownership, spec, name, namespace, logger
            )
        set_managed("variable", kwargs.get("uid"), True)
        return None
    if not ownership.exists:
        logger.info(f"Variable {name} is not managed by this resource; skipping")
        return None
    set_managed("variable", kwargs.get("uid"), True)
    with track("variable", "update", logger, patch=patch), ownership.lock:
        ownership.check()
        variable = _build_variable(name, spec, namespace, logger)
        try:
            variables_api.patch_variable(
                variable_key=name,
                variable=_with_cleared_fields(variable)
                if ownership.created
                else variable,
                _preload_content=False,
            )
        except NotFoundException:
            if is_deleting(meta):
                return None
            logger.info(f"Variable {name} missing in Airflow; recreating")
            variables_api.post_variables(variable, _preload_content=False)
    return {"message": f"Variable {name} reconciled successfully."}


@kopf.on.delete("airflow.drfaust92", "v1beta1", "variables", retries=DELETE_MAX_RETRIES)
def delete_variable(spec, name, namespace, logger, retry=0, status=None, **kwargs):
    # retries caps how long a failing delete blocks: after DELETE_MAX_RETRIES
    # attempts kopf gives up and releases the finalizer instead of wedging the
    # resource forever. The final attempt emits a Warning event + metric.
    #
    # Returns nothing: with a result to store, kopf skips its re-check of a
    # resource whose timer is still running, and it stays in Terminating.
    if _ownership(spec, name, namespace, status, logger).deletable_name() is None:
        logger.info(f"Variable {name} is not managed by this resource; leaving it")
        return
    logger.info(f"Deleting Airflow Variable: {name}")
    with track(
        "variable",
        "delete",
        logger,
        delay=10,
        retry=retry,
        max_retries=DELETE_MAX_RETRIES,
        body=kwargs.get("body"),
    ):
        try:
            variables_api.delete_variable(variable_key=name, _preload_content=False)
        except NotFoundException:
            logger.info(f"Variable {name} already absent in Airflow")
        set_managed("variable", kwargs.get("uid"), False)
