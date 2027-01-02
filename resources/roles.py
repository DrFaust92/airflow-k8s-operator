import kopf
from airflow_client.client.exceptions import NotFoundException

from config.auth_manager import AuthManagerApi
from config.base import OPERATOR_RECONCILE_INTERVAL, OPERATOR_RECONCILE_INTERVAL_DELAY
from config.metrics import set_managed
from config.ownership import Ownership, is_deleting, should_create
from config.reconcile import (
    DELETE_MAX_RETRIES,
    auth_resources_allowed,
    auth_resources_denied,
    track,
)
from resources.schemas import AirflowRoleSpec

auth_manager_api = AuthManagerApi()

# status key: the permissions this resource granted to the role.
GRANTED_KEY = "grantedPermissions"

_RESOURCE = ("airflow.drfaust92", "v1beta1", "airflowroles")


def _role_name(name, spec) -> str:
    return AirflowRoleSpec.model_validate(spec).name or name


def _build_role(role_name, spec) -> dict:
    parsed = AirflowRoleSpec.model_validate(spec)
    return {
        "name": role_name,
        "actions": [
            {"action": {"name": a.action}, "resource": {"name": a.resource}}
            for a in parsed.actions
        ],
    }


def _permissions(role) -> set[str]:
    return {
        f"{a['action']['name']} on {a['resource']['name']}"
        for a in (role or {}).get("actions") or []
    }


def _check_revoked(role_name, role, status, patch):
    """Report permissions that were removed from the spec but are still granted.

    Some Airflow releases only add permissions when a role is updated. Only
    permissions this resource granted are checked, because Airflow and DAG
    access_control add others.
    """
    wanted = _permissions(role)
    removed = set((status or {}).get(GRANTED_KEY) or []) - wanted
    kept = set()
    if removed:
        kept = removed & _permissions(auth_manager_api.get_role(role_name))
    patch.status[GRANTED_KEY] = sorted(wanted | kept)
    if kept:
        raise kopf.PermanentError(
            f"Airflow did not revoke {', '.join(sorted(kept))} from Role {role_name}; "
            f"remove it in Airflow, or delete this resource and create it again"
        )


def _ownership(spec, role_name, namespace, status, logger, patch=None) -> Ownership:
    return Ownership(
        kind="Role",
        name=role_name,
        handler="create_role",
        adopt=AirflowRoleSpec.model_validate(spec).adopt,
        namespace=namespace,
        status=status,
        logger=logger,
        patch=patch,
        kind_allowed=auth_resources_allowed(namespace),
    )


def _create(ownership, spec, role_name, namespace, patch) -> dict:
    if not auth_resources_allowed(namespace):
        raise auth_resources_denied("Role", role_name, namespace)
    role = _build_role(role_name, spec)
    record = ownership.create(
        get=lambda: auth_manager_api.get_role(role_name),
        post=lambda: auth_manager_api.post_role(role),
        update=lambda: auth_manager_api.patch_role(role_name, role),
    )
    patch.status[GRANTED_KEY] = sorted(_permissions(role))
    return record


@kopf.on.create(*_RESOURCE)
def create_role(spec, name, namespace, logger, patch, status=None, **kwargs):
    role_name = _role_name(name, spec)
    logger.info(f"Creating Airflow Role: {role_name}")
    ownership = _ownership(spec, role_name, namespace, status, logger, patch)
    with track("role", "create", logger, patch=patch):
        record = _create(ownership, spec, role_name, namespace, patch)
    set_managed("role", kwargs.get("uid"), True)
    return record


@kopf.on.resume(*_RESOURCE)
@kopf.on.update(*_RESOURCE)
@kopf.on.timer(
    *_RESOURCE,
    interval=OPERATOR_RECONCILE_INTERVAL,
    initial_delay=OPERATOR_RECONCILE_INTERVAL_DELAY,
)
def reconcile_role(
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
    role_name = _role_name(name, spec)
    logger.info(f"Reconciling Airflow Role: {role_name}")
    ownership = _ownership(spec, role_name, namespace, status, logger, patch)
    if should_create(ownership, reason):
        with track("role", "create", logger, patch=patch):
            patch.status["create_role"] = _create(
                ownership, spec, role_name, namespace, patch
            )
        set_managed("role", kwargs.get("uid"), True)
        return None
    if not ownership.exists:
        logger.info(f"Role {role_name} is not managed by this resource; skipping")
        return None
    set_managed("role", kwargs.get("uid"), True)
    with track("role", "update", logger, patch=patch), ownership.lock:
        ownership.migrate(_role_name(name, (old or {}).get("spec") or spec))
        if not auth_resources_allowed(namespace):
            raise auth_resources_denied("Role", role_name, namespace)
        ownership.check()
        role = _build_role(role_name, spec)
        try:
            auth_manager_api.patch_role(role_name, role)
        except NotFoundException:
            if is_deleting(meta):
                return None
            logger.info(f"Role {role_name} missing in Airflow; recreating")
            auth_manager_api.post_role(role)
        _check_revoked(role_name, role, status, patch)
    return {"message": f"Role {role_name} reconciled successfully."}


@kopf.on.delete(*_RESOURCE, retries=DELETE_MAX_RETRIES)
def delete_role(spec, name, namespace, logger, retry=0, status=None, **kwargs):
    # retries caps how long a failing delete blocks: after DELETE_MAX_RETRIES
    # attempts kopf gives up and releases the finalizer instead of wedging the
    # resource forever. The final attempt emits a Warning event + metric.
    #
    # Returns nothing: with a result to store, kopf skips its re-check of a
    # resource whose timer is still running, and it stays in Terminating.
    ownership = _ownership(spec, _role_name(name, spec), namespace, status, logger)
    role_name = ownership.deletable_name()
    if role_name is None:
        logger.info(
            f"Role {ownership.name} is not managed by this resource; leaving it"
        )
        return
    logger.info(f"Deleting Airflow Role: {role_name}")
    with track(
        "role",
        "delete",
        logger,
        delay=10,
        retry=retry,
        max_retries=DELETE_MAX_RETRIES,
        body=kwargs.get("body"),
    ):
        try:
            auth_manager_api.delete_role(role_name)
        except NotFoundException:
            logger.info(f"Role {role_name} already absent in Airflow")
        set_managed("role", kwargs.get("uid"), False)
