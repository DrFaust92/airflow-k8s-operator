import datetime
import hashlib
import logging
import os

import kopf
import prometheus_client as prometheus

import resources.connections  # noqa: F401
import resources.dags  # noqa: F401
import resources.pools  # noqa: F401
import resources.roles  # noqa: F401
import resources.users  # noqa: F401
import resources.variables  # noqa: F401

# Seconds to wait between retries of a failed Kubernetes API request, about 11
# minutes in total. kopf ends a resource's timer for good when the retries run
# out, and its default gives up after 54 seconds, which a control plane upgrade
# can exceed. The list is finite because kopf also retries a 403.
API_ERROR_BACKOFFS = (1, 1, 2, 3, 5, 8, 13, 21, 30, *(60,) * 10)

# Serving metrics is best-effort: if the port is unavailable, keep the operator
# running (reconciliation is what matters) rather than crashing at startup.
METRICS_PORT = int(os.getenv("METRICS_PORT") or 9000)
try:
    prometheus.start_http_server(METRICS_PORT)
except OSError as e:
    logging.getLogger(__name__).warning(
        "Could not start metrics server on :%s: %s", METRICS_PORT, e
    )

# The cloud SDKs log whole requests and responses at debug level. Keep them out
# of the operator's verbose mode, which is about its own work.
for _name in ("botocore", "boto3", "s3transfer", "google", "urllib3"):
    logging.getLogger(_name).setLevel(logging.INFO)

# Operator 0.5.0 and earlier used kopf's default finalizer. Nothing removes it
# after an upgrade, so those resources would stay in Terminating.
FINALIZER = "airflow.drfaust92/finalizer"
OLD_FINALIZER = "kopf.zalando.org/KopfFinalizerMarker"

# Longer values are kept as a digest in the last-handled annotation.
_MAX_TRACKED_LENGTH = 1024


def _shorten(value):
    """``value`` with every long string replaced by its digest."""
    if isinstance(value, dict):
        return {k: _shorten(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_shorten(v) for v in value]
    if isinstance(value, str) and len(value) > _MAX_TRACKED_LENGTH:
        return f"sha256:{hashlib.sha256(value.encode()).hexdigest()}"
    return value


class DiffBaseStorage(kopf.AnnotationsDiffBaseStorage):
    """Keeps large specs, such as inline DAG code, within the 256 KiB that
    Kubernetes allows for annotations; kopf stores the spec there twice. A
    digest is enough to notice a change."""

    def build(self, **kwargs):
        return _shorten(super().build(**kwargs))


@kopf.on.startup()
def configure(settings: kopf.OperatorSettings, **kwargs):
    settings.networking.error_backoffs = API_ERROR_BACKOFFS
    # Keep kopf's own bookkeeping in annotations so it does not collide with the
    # structural CRD status schema (which prunes undeclared status fields). This
    # leaves ``status`` for the operator's user-facing phase/message.
    settings.persistence.finalizer = FINALIZER
    settings.persistence.progress_storage = kopf.AnnotationsProgressStorage(
        prefix="airflow.drfaust92"
    )
    settings.persistence.diffbase_storage = DiffBaseStorage(
        prefix="airflow.drfaust92", key="last-handled-configuration"
    )


@kopf.on.event("airflow.drfaust92", "v1beta1", "variables")
@kopf.on.event("airflow.drfaust92", "v1beta1", "connections")
@kopf.on.event("airflow.drfaust92", "v1beta1", "pools")
@kopf.on.event("airflow.drfaust92", "v1beta1", "dags")
def drop_old_finalizer(body, meta, patch, logger, **kwargs):
    finalizers = meta.get("finalizers") or []
    if OLD_FINALIZER not in finalizers:
        return
    if meta.get("deletionTimestamp") and FINALIZER not in finalizers:
        # kopf runs no delete handler without our finalizer, and Kubernetes
        # doesn't allow adding one now. Whether this resource created its Airflow
        # object is unknown too, because those releases didn't record it.
        message = (
            "Deleted before this operator version took over, so its object in "
            "Airflow was not deleted; remove it by hand if it is no longer needed"
        )
        logger.warning(message)
        kopf.warn(body, reason="ObjectLeftBehind", message=message)
    # A function, so that kopf rejects it if the finalizers changed meanwhile.
    patch.fns.append(_remove_old_finalizer)


def _remove_old_finalizer(body):
    finalizers = body.get("metadata", {}).get("finalizers", [])
    if OLD_FINALIZER in finalizers:
        finalizers.remove(OLD_FINALIZER)


@kopf.on.probe(id="now")
async def get_current_timestamp(**kwargs):
    # async, so it runs on the event loop: a sync probe waits behind every queued
    # Airflow call in the handler thread pool and misses the liveness timeout.
    return datetime.datetime.now(datetime.timezone.utc).isoformat()
