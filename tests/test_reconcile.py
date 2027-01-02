import logging
from types import SimpleNamespace

import kopf
import pytest
from airflow_client.client.exceptions import (
    ApiException,
    ForbiddenException,
    UnauthorizedException,
)
from botocore.exceptions import ClientError
from prometheus_client import REGISTRY

from config import reconcile
from config.reconcile import track

logger = logging.getLogger("test")


def _patch():
    return SimpleNamespace(status={})


def _counter(name, **labels):
    """Current value of a labelled counter sample (0.0 if not yet observed)."""
    return REGISTRY.get_sample_value(name, labels) or 0.0


def _ops(operation, status):
    return _counter(
        "airflow_resource_operations_total",
        resource_type="unittest",
        operation=operation,
        status=status,
    )


def _failures():
    return _counter("airflow_reconciliation_failures_total", resource_type="unittest")


def _duration_count(operation):
    return _counter(
        "airflow_resource_reconciliation_duration_seconds_count",
        resource_type="unittest",
        operation=operation,
    )


def test_success_records_metrics_and_does_not_raise():
    before_ok = _ops("create", "success")
    before_dur = _duration_count("create")

    with track("unittest", "create", logger):
        pass

    assert _ops("create", "success") == before_ok + 1
    assert _duration_count("create") == before_dur + 1


def test_failure_is_reraised_as_temporary_error():
    before_fail = _ops("update", "failure")
    before_failures = _failures()
    before_dur = _duration_count("update")

    with pytest.raises(kopf.TemporaryError):
        with track("unittest", "update", logger):
            raise ValueError("boom")

    # A generic failure is wrapped so kopf retries instead of treating the
    # handler as succeeded.
    assert _ops("update", "failure") == before_fail + 1
    assert _failures() == before_failures + 1
    assert _duration_count("update") == before_dur + 1


def test_permanent_error_propagates_unwrapped():
    before_fail = _ops("delete", "failure")

    with pytest.raises(kopf.PermanentError):
        with track("unittest", "delete", logger):
            raise kopf.PermanentError("do not retry")

    # Still counted as a failure, but the permanent semantics are preserved
    # (not downgraded to a retryable TemporaryError).
    assert _ops("delete", "failure") == before_fail + 1


def test_temporary_error_propagates_unwrapped():
    with pytest.raises(kopf.TemporaryError) as excinfo:
        with track("unittest", "create", logger):
            raise kopf.TemporaryError("original message", delay=99)

    # Re-raised as-is rather than double-wrapped with the "Failed to ..." prefix.
    assert "original message" in str(excinfo.value)
    assert "Failed to create" not in str(excinfo.value)


def _giveups(operation):
    return _counter(
        "airflow_resource_giveups_total",
        resource_type="unittest",
        operation=operation,
    )


def test_success_reflects_synced_status():
    patch = _patch()
    with track("unittest", "create", logger, patch=patch):
        pass
    assert patch.status["phase"] == "Synced"


def test_failure_reflects_error_status():
    patch = _patch()
    with pytest.raises(kopf.TemporaryError):
        with track("unittest", "update", logger, patch=patch):
            raise ValueError("boom")
    assert patch.status["phase"] == "Error"


def test_http_error_detail_kept_out_of_status_and_retry_message():
    # The full ApiException text carries response headers and the body (which
    # for a 422 echoes the request, e.g. a Variable value from a Secret).
    resp = SimpleNamespace(
        status=503,
        reason="Service Unavailable",
        data=b'{"input": "s3cr3t"}',
        getheaders=lambda: {"Set-Cookie": "session=abc"},
    )
    patch = _patch()
    with pytest.raises(kopf.TemporaryError) as err:
        with track("unittest", "update", logger, patch=patch):
            raise ApiException(http_resp=resp)
    assert patch.status["message"] == "update failed: HTTP 503 Service Unavailable"
    for leaked in ("s3cr3t", "session=abc"):
        assert leaked not in patch.status["message"]
        assert leaked not in str(err.value)


def test_delete_does_not_write_status():
    patch = _patch()
    with track("unittest", "delete", logger, patch=patch):
        pass
    # Deletes remove the object, so no status is written.
    assert patch.status == {}


def test_giveup_on_final_retry_emits_metric():
    before = _giveups("delete")
    with pytest.raises(kopf.TemporaryError):
        # retry=4 is the 5th (final) attempt when max_retries=5.
        with track("unittest", "delete", logger, retry=4, max_retries=5):
            raise ValueError("backend down")
    assert _giveups("delete") == before + 1


def test_no_giveup_before_final_retry():
    before = _giveups("delete")
    with pytest.raises(kopf.TemporaryError):
        with track("unittest", "delete", logger, retry=0, max_retries=5):
            raise ValueError("backend down")
    # Not the final attempt yet -> no give-up recorded.
    assert _giveups("delete") == before


def test_permanent_status_raises_permanent_error():
    # A 4xx that won't succeed on retry must stop the loop.
    with pytest.raises(kopf.PermanentError):
        with track("unittest", "create", logger):
            raise ApiException(status=422, reason="unprocessable")


def test_retryable_status_raises_temporary_error():
    # A 5xx is transient and should keep retrying.
    with pytest.raises(kopf.TemporaryError):
        with track("unittest", "create", logger):
            raise ApiException(status=503, reason="unavailable")


def test_unauthorized_is_retryable_and_marks_error():
    # 401 (bad/missing credentials) is deliberately retryable so the operator
    # self-heals once the credentials/secret are fixed -- surfaced as Error but
    # NOT downgraded to a PermanentError that would park the resource.
    patch = _patch()
    with pytest.raises(kopf.TemporaryError):
        with track("unittest", "create", logger, patch=patch):
            raise UnauthorizedException(status=401, reason="Unauthorized")
    assert patch.status["phase"] == "Error"


def test_forbidden_is_retryable_and_marks_error():
    # 403 is also retryable: on Airflow 3 a bad/expired JWT surfaces as
    # 403 "Invalid JWT", which the client refresh (or a secret rotation) can
    # resolve, so it must not be treated as permanent.
    patch = _patch()
    with pytest.raises(kopf.TemporaryError):
        with track("unittest", "create", logger, patch=patch):
            raise ForbiddenException(status=403, reason="Forbidden")
    assert patch.status["phase"] == "Error"


def test_validation_errors_reach_status_without_input():
    # Airflow 3 (FastAPI) 422: keep loc and msg so the user knows what to fix,
    # never input, which echoes the submitted value.
    resp = SimpleNamespace(
        status=422,
        reason="Unprocessable Entity",
        data=(
            b'{"detail": [{"type": "missing", "loc": ["body", "conn_type"],'
            b' "msg": "Field required", "input": {"password": "s3cr3t"}}]}'
        ),
        getheaders=lambda: {"Set-Cookie": "session=abc"},
    )
    patch = _patch()
    with pytest.raises(kopf.PermanentError) as err:
        with track("unittest", "create", logger, patch=patch):
            raise ApiException(http_resp=resp)
    assert patch.status["message"] == (
        "create failed: HTTP 422 Unprocessable Entity: body.conn_type: Field required"
    )
    for leaked in ("s3cr3t", "session=abc"):
        assert leaked not in patch.status["message"]
        assert leaked not in str(err.value)


def test_airflow2_string_detail_not_in_status():
    # Airflow 2 validation messages quote the rejected value.
    resp = SimpleNamespace(
        status=400,
        reason="Bad Request",
        data=b'{"detail": "\'s3cr3t\' is not of type \'integer\'", "status": 400}',
        getheaders=lambda: {},
    )
    patch = _patch()
    with pytest.raises(kopf.PermanentError):
        with track("unittest", "create", logger, patch=patch):
            raise ApiException(http_resp=resp)
    assert patch.status["message"] == "create failed: HTTP 400 Bad Request"


def test_s3_error_shows_only_operation_and_code():
    error = ClientError(
        {"Error": {"Code": "AccessDenied", "Message": "User: some-role may not"}},
        "GetObject",
    )
    assert reconcile._describe(error) == "S3 GetObject failed: AccessDenied"


@pytest.mark.parametrize("status, retry", [(400, 0), (503, 4)])
def test_delete_give_up_posts_an_event(monkeypatch, status, retry):
    events = []
    monkeypatch.setattr(kopf, "warn", lambda body, **kw: events.append((body, kw)))
    with pytest.raises((kopf.PermanentError, kopf.TemporaryError)):
        with track("pool", "delete", logger, retry=retry, max_retries=5, body="cr"):
            raise ApiException(status=status, reason="no")
    [(body, event)] = events
    assert body == "cr" and f"HTTP {status}" in event["message"]


def test_delete_that_is_retried_posts_no_event(monkeypatch):
    monkeypatch.setattr(kopf, "warn", lambda *a, **kw: pytest.fail("gave up"))
    with pytest.raises(kopf.TemporaryError):
        with track("pool", "delete", logger, retry=0, max_retries=5, body="cr"):
            raise ApiException(status=503, reason="no")
