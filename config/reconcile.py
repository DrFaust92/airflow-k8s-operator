import json
import os
import time
from contextlib import contextmanager

import kopf

from config.metrics import (
    RECONCILIATION_FAILURES,
    RESOURCE_GIVEUPS,
    RESOURCE_OPERATIONS,
    RESOURCE_RECONCILIATION_DURATION,
)

# How many times a delete handler retries before kopf gives up and releases the
# finalizer (see resources/*.py delete handlers and the giveup handling below).
DELETE_MAX_RETRIES = 5


@contextmanager
def track(
    resource_type: str,
    operation: str,
    logger,
    *,
    patch=None,
    delay: int = 30,
    retry: int | None = None,
    max_retries: int | None = None,
    body=None,
):
    """Measure a reconcile operation, reflect its outcome, and retry on failure.

    Responsibilities:

    * Records the operation duration and a success/failure counter.
    * Reflects the outcome on the custom resource's ``status`` (``phase`` +
      ``message``) via ``patch`` so ``kubectl get/describe`` shows the state.
    * Re-raises failures as ``kopf.TemporaryError`` (retried after ``delay`` s)
      so kopf retries instead of treating the handler as succeeded -- returning
      normally is treated by kopf as success, which for a delete would drop the
      finalizer and orphan the Airflow object.
    * When a capped handler (``retry``/``max_retries`` set, i.e. deletes) is on
      its final attempt or fails for good, emits a Warning event on ``body`` +
      ``RESOURCE_GIVEUPS`` metric so the give-up (and possible orphan) is never
      silent.
    """

    def give_up(detail):
        RESOURCE_GIVEUPS.labels(resource_type=resource_type, operation=operation).inc()
        message = (
            f"Giving up on {operation} of {resource_type} after {retry + 1} "
            f"attempt(s); the Airflow object may be left orphaned: {detail}"
        )
        logger.warning(message)
        warn(body, "GaveUp", message)

    capped = max_retries is not None and retry is not None
    start = time.time()
    try:
        yield
    except kopf.PermanentError as e:
        _record(resource_type, operation, start, ok=False)
        _set_status(patch, operation, "Error", str(e))
        if capped:
            give_up(str(e))
        raise
    except kopf.TemporaryError as e:
        _record(resource_type, operation, start, ok=False)
        _set_status(patch, operation, "Error", str(e))
        raise
    except Exception as e:
        _record(resource_type, operation, start, ok=False)
        # The full error (headers, body) stays at debug level; the per-object
        # logger names the resource.
        logger.debug(f"Failed to {operation} {resource_type}: {e}")
        detail = _describe(e)
        _set_status(patch, operation, "Error", f"{operation} failed: {detail}")
        logger.error(f"Failed to {operation} {resource_type}: {detail}")
        if _is_permanent(e):
            # The spec is rejected and won't succeed on retry; park the resource
            # until it changes (an update re-triggers reconciliation) rather than
            # looping forever.
            if capped:
                give_up(detail)
            raise kopf.PermanentError(
                f"Failed to {operation} {resource_type} (not retryable): {detail}"
            ) from e
        if capped and retry + 1 >= max_retries:
            give_up(detail)
        raise kopf.TemporaryError(
            f"Failed to {operation} {resource_type}: {detail}", delay=delay
        ) from e
    else:
        _record(resource_type, operation, start, ok=True)
        _set_status(patch, operation, "Synced", f"{operation} succeeded")


def warn(body, reason: str, message: str):
    """Post a Warning event on the resource. kopf doesn't post log messages."""
    if body is not None:
        kopf.warn(body, reason=reason, message=message)


# Namespaces whose resources may adopt objects that already exist in Airflow
# (comma-separated; "*" allows all). Unset allows none. Adoption is how one
# resource takes over an object it did not create, so in a cluster where many
# namespaces share one Airflow only the operator admin may grant it; a
# per-resource flag alone can be set by anyone who can create the resource.
def _namespaces(env: str) -> frozenset[str]:
    """The comma-separated namespace list in env var ``env`` (empty if unset)."""
    return frozenset(n.strip() for n in os.getenv(env, "").split(",") if n.strip())


ADOPT_NAMESPACES = _namespaces("AIRFLOW_ADOPT_NAMESPACES")


def adoption_allowed(namespace) -> bool:
    return "*" in ADOPT_NAMESPACES or namespace in ADOPT_NAMESPACES


def adoption_denied(kind: str, name: str, namespace):
    return kopf.PermanentError(
        f"{kind} {name}: adopting existing Airflow objects is not allowed in "
        f"namespace {namespace} (operator setting AIRFLOW_ADOPT_NAMESPACES)"
    )


# Namespaces whose AirflowUser and AirflowRole resources the operator acts on
# (comma-separated; "*" allows all). Unset allows all, as before this setting
# existed. Users and roles grant access to the whole Airflow, so in a cluster
# where many namespaces share one Airflow the operator admin may want to keep
# them to a namespace only admins can write to.
AUTH_NAMESPACES = _namespaces("AIRFLOW_AUTH_NAMESPACES")


def auth_resources_allowed(namespace) -> bool:
    return not AUTH_NAMESPACES or "*" in AUTH_NAMESPACES or namespace in AUTH_NAMESPACES


def auth_resources_denied(kind: str, name: str, namespace):
    return kopf.PermanentError(
        f"{kind} {name}: Airflow {kind.lower()}s are not managed from namespace "
        f"{namespace} (operator setting AIRFLOW_AUTH_NAMESPACES)"
    )


def adopt_conflict(kind: str, name: str):
    return kopf.PermanentError(
        f"{kind} {name} already exists in Airflow and is not managed by this "
        f"resource; set spec.adopt: true to take it over"
    )


# HTTP statuses that indicate the request itself is invalid and will keep
# failing until the spec changes -- no point retrying.
#
# Auth failures (401 Unauthorized / 403 Forbidden) are deliberately NOT here:
# they are treated as temporary so the operator surfaces phase=Error but keeps
# retrying, and self-heals once the credentials/secret are fixed out-of-band.
# This also matters on Airflow 3, which returns 403 "Invalid JWT" for an
# expired/invalid token -- parking on that would wedge resources on a transient
# token problem the JwtAuthApiClient refresh (or a secret rotation) resolves.
_PERMANENT_STATUSES = frozenset({400, 422})


def _describe(exc: Exception) -> str:
    """A summary of ``exc`` that is safe to show on the resource.

    Messages land in the CR status and, through the per-object logger, in
    Kubernetes Events, both readable by anyone who can read the resource. An
    HTTP error's full text includes response headers (cookies) and the body,
    which for a 422 echoes the submitted payload, such as a Variable value
    resolved from a Secret. Keep only the status line, plus the field and
    message of each Airflow 3 validation error so a rejected spec says what to
    fix; the full error goes to the debug log.
    """
    status = getattr(exc, "status", None)
    if status is None:
        # boto3's ClientError. Its message names the operator's IAM role.
        error = getattr(exc, "response", None)
        if isinstance(error, dict) and "Error" in error:
            code = (error["Error"] or {}).get("Code") or "unknown error"
            operation = getattr(exc, "operation_name", None) or "request"
            return f"S3 {operation} failed: {code}"
        return str(exc)
    reason = getattr(exc, "reason", None)
    summary = f"HTTP {status} {reason}" if reason else f"HTTP {status}"
    if status in _PERMANENT_STATUSES:
        detail = _validation_detail(getattr(exc, "body", None))
        if detail:
            return f"{summary}: {detail}"
    return summary


def _validation_detail(body) -> str:
    """``loc: msg`` for each error in an Airflow 3 (FastAPI) validation body.

    FastAPI answers with ``{"detail": [{"loc": [...], "msg": ..., "input":
    ...}]}``. ``input`` echoes the submitted value, so it is dropped. Airflow
    2's string ``detail`` is skipped too, because its validation messages quote
    the rejected value.
    """
    if not body:
        return ""
    try:
        data = json.loads(body)
    except (TypeError, ValueError):
        return ""
    detail = data.get("detail") if isinstance(data, dict) else None
    if not isinstance(detail, list):
        return ""
    parts = []
    for err in detail:
        if not isinstance(err, dict) or "msg" not in err:
            continue
        loc = ".".join(str(p) for p in err.get("loc") or [])
        parts.append(f"{loc}: {err['msg']}" if loc else str(err["msg"]))
    return "; ".join(parts)


def _is_permanent(exc: Exception) -> bool:
    # Duck-typed on the airflow client's ApiException.status so this module
    # stays client-agnostic.
    return getattr(exc, "status", None) in _PERMANENT_STATUSES


def _record(resource_type: str, operation: str, start: float, ok: bool):
    RESOURCE_RECONCILIATION_DURATION.labels(
        resource_type=resource_type, operation=operation
    ).observe(time.time() - start)
    RESOURCE_OPERATIONS.labels(
        resource_type=resource_type,
        operation=operation,
        status="success" if ok else "failure",
    ).inc()
    if not ok:
        RECONCILIATION_FAILURES.labels(resource_type=resource_type).inc()


def _set_status(patch, operation: str, phase: str, message: str):
    # Deletes remove the object, so there is no status to reflect.
    if patch is None or operation == "delete":
        return
    patch.status["phase"] = phase
    patch.status["message"] = message
