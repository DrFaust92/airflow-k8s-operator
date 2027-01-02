import contextlib

import kopf
from airflow_client.client.exceptions import ApiException, NotFoundException

from config.auth_manager import AuthManagerApi
from config.base import OPERATOR_RECONCILE_INTERVAL, OPERATOR_RECONCILE_INTERVAL_DELAY
from config.k8s_secret import get_secret_value_with_version
from config.metrics import set_managed
from config.ownership import Ownership, is_deleting, should_create
from config.reconcile import (
    DELETE_MAX_RETRIES,
    auth_resources_allowed,
    auth_resources_denied,
    track,
)
from resources.schemas import AirflowUserSpec

auth_manager_api = AuthManagerApi()

_RESOURCE = ("airflow.drfaust92", "v1beta1", "airflowusers")

# status key naming the password Secret's key and resourceVersion last sent to
# Airflow. Only those are kept: never the password or a hash of it.
PASSWORD_VERSION_KEY = "passwordSecretVersion"

_PROFILE_FIELDS = ["email", "first_name", "last_name", "roles"]


def _username(name, spec) -> str:
    return AirflowUserSpec.model_validate(spec).username or name


def _build_user(username, parsed: AirflowUserSpec) -> dict:
    return {
        "username": username,
        "email": parsed.email,
        "first_name": parsed.first_name,
        "last_name": parsed.last_name,
        "roles": [{"name": r} for r in parsed.roles],
    }


def _password(parsed: AirflowUserSpec, namespace) -> tuple[str, str]:
    ref = parsed.password_secret_ref
    password, version = get_secret_value_with_version(ref.name, ref.key, namespace)
    return password, f"{ref.name}/{ref.key}@{version}"


def _ownership(spec, username, namespace, status, logger, patch=None) -> Ownership:
    return Ownership(
        kind="User",
        name=username,
        handler="create_user",
        adopt=AirflowUserSpec.model_validate(spec).adopt,
        namespace=namespace,
        status=status,
        logger=logger,
        patch=patch,
        kind_allowed=auth_resources_allowed(namespace),
    )


@contextlib.contextmanager
def _retry_unknown_roles():
    """Retry when Airflow doesn't know one of the user's roles yet.

    It answers 400, which is otherwise permanent, but a user is often applied
    together with the AirflowRole that creates its role.
    """
    try:
        yield
    except ApiException as e:
        if e.status == 400 and "Unknown roles" in _body_text(e):
            raise kopf.TemporaryError(
                "Airflow does not know all of spec.roles yet; waiting for them "
                "to be created",
                delay=30,
            ) from e
        raise


def _body_text(exc) -> str:
    body = getattr(exc, "body", None) or ""
    return body.decode(errors="replace") if isinstance(body, bytes) else body


def _create(ownership, spec, username, namespace, patch) -> dict:
    if not auth_resources_allowed(namespace):
        raise auth_resources_denied("User", username, namespace)
    parsed = AirflowUserSpec.model_validate(spec)
    password, version = _password(parsed, namespace)
    user = {**_build_user(username, parsed), "password": password}
    with _retry_unknown_roles():
        record = ownership.create(
            get=lambda: auth_manager_api.get_user(username),
            post=lambda: auth_manager_api.post_user(user),
            update=lambda: auth_manager_api.patch_user(
                username, user, update_mask=[*_PROFILE_FIELDS, "password"]
            ),
        )
    patch.status[PASSWORD_VERSION_KEY] = version
    return record


@kopf.on.create(*_RESOURCE)
def create_user(spec, name, namespace, logger, patch, status=None, **kwargs):
    username = _username(name, spec)
    logger.info(f"Creating Airflow User: {username}")
    ownership = _ownership(spec, username, namespace, status, logger, patch)
    with track("user", "create", logger, patch=patch):
        record = _create(ownership, spec, username, namespace, patch)
    set_managed("user", kwargs.get("uid"), True)
    return record


@kopf.on.resume(*_RESOURCE)
@kopf.on.update(*_RESOURCE)
@kopf.on.timer(
    *_RESOURCE,
    interval=OPERATOR_RECONCILE_INTERVAL,
    initial_delay=OPERATOR_RECONCILE_INTERVAL_DELAY,
)
def reconcile_user(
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
    username = _username(name, spec)
    logger.info(f"Reconciling Airflow User: {username}")
    ownership = _ownership(spec, username, namespace, status, logger, patch)
    if should_create(ownership, reason):
        with track("user", "create", logger, patch=patch):
            patch.status["create_user"] = _create(
                ownership, spec, username, namespace, patch
            )
        set_managed("user", kwargs.get("uid"), True)
        return None
    if not ownership.exists:
        logger.info(f"User {username} is not managed by this resource; skipping")
        return None
    set_managed("user", kwargs.get("uid"), True)
    with (
        track("user", "update", logger, patch=patch),
        _retry_unknown_roles(),
        ownership.lock,
    ):
        ownership.migrate(_username(name, (old or {}).get("spec") or spec))
        if not auth_resources_allowed(namespace):
            raise auth_resources_denied("User", username, namespace)
        ownership.check()
        parsed = AirflowUserSpec.model_validate(spec)
        user = _build_user(username, parsed)
        try:
            password, version = _password(parsed, namespace)
        except Exception:
            # Still apply the rest, such as a role taken away from the user.
            with contextlib.suppress(NotFoundException):
                auth_manager_api.patch_user(username, user, update_mask=_PROFILE_FIELDS)
            raise
        try:
            # Releases up to 0.13.0 stored only the resourceVersion.
            sent = (status or {}).get(PASSWORD_VERSION_KEY)
            if sent not in (version, version.rpartition("@")[2]):
                logger.info(f"Password Secret for user {username} changed; updating")
                auth_manager_api.patch_user(
                    username,
                    {**user, "password": password},
                    update_mask=[*_PROFILE_FIELDS, "password"],
                )
            else:
                auth_manager_api.patch_user(username, user, update_mask=_PROFILE_FIELDS)
        except NotFoundException:
            if is_deleting(meta):
                return None
            logger.info(f"User {username} missing in Airflow; recreating")
            auth_manager_api.post_user({**user, "password": password})
        patch.status[PASSWORD_VERSION_KEY] = version
    return {"message": f"User {username} reconciled successfully."}


@kopf.on.delete(*_RESOURCE, retries=DELETE_MAX_RETRIES)
def delete_user(spec, name, namespace, logger, retry=0, status=None, **kwargs):
    # retries caps how long a failing delete blocks: after DELETE_MAX_RETRIES
    # attempts kopf gives up and releases the finalizer instead of wedging the
    # resource forever. The final attempt emits a Warning event + metric.
    #
    # Returns nothing: with a result to store, kopf skips its re-check of a
    # resource whose timer is still running, and it stays in Terminating.
    ownership = _ownership(spec, _username(name, spec), namespace, status, logger)
    username = ownership.deletable_name()
    if username is None:
        logger.info(
            f"User {ownership.name} is not managed by this resource; leaving it"
        )
        return
    logger.info(f"Deleting Airflow User: {username}")
    with track(
        "user",
        "delete",
        logger,
        delay=10,
        retry=retry,
        max_retries=DELETE_MAX_RETRIES,
        body=kwargs.get("body"),
    ):
        try:
            auth_manager_api.delete_user(username)
        except NotFoundException:
            logger.info(f"User {username} already absent in Airflow")
        set_managed("user", kwargs.get("uid"), False)
