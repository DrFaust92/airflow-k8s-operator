import datetime
import logging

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
try:
    prometheus.start_http_server(9000)
except OSError as e:
    logging.getLogger(__name__).warning(
        "Could not start metrics server on :9000: %s", e
    )


@kopf.on.startup()
def configure(settings: kopf.OperatorSettings, **kwargs):
    settings.networking.error_backoffs = API_ERROR_BACKOFFS
    # Keep kopf's own bookkeeping in annotations so it does not collide with the
    # structural CRD status schema (which prunes undeclared status fields). This
    # leaves ``status`` for the operator's user-facing phase/message.
    settings.persistence.finalizer = "airflow.drfaust92/finalizer"
    settings.persistence.progress_storage = kopf.AnnotationsProgressStorage(
        prefix="airflow.drfaust92"
    )
    settings.persistence.diffbase_storage = kopf.AnnotationsDiffBaseStorage(
        prefix="airflow.drfaust92", key="last-handled-configuration"
    )


@kopf.on.probe(id="now")
async def get_current_timestamp(**kwargs):
    # async, so it runs on the event loop: a sync probe waits behind every queued
    # Airflow call in the handler thread pool and misses the liveness timeout.
    return datetime.datetime.now(datetime.timezone.utc).isoformat()
