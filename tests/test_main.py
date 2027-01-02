import inspect
import logging
from types import SimpleNamespace

import kopf
import pytest

import main


def test_kubernetes_retries_outlast_a_control_plane_upgrade():
    settings = kopf.OperatorSettings()
    main.configure(settings=settings)
    assert sum(settings.networking.error_backoffs) >= 600


def test_liveness_probe_does_not_use_the_handler_threads():
    assert inspect.iscoroutinefunction(main.get_current_timestamp)


@pytest.mark.parametrize("name", ["botocore.auth", "urllib3.connectionpool"])
def test_sdk_debug_logs_stay_off_in_verbose_mode(name):
    root = logging.getLogger()
    level = root.level
    root.setLevel(logging.DEBUG)
    try:
        assert not logging.getLogger(name).isEnabledFor(logging.DEBUG)
    finally:
        root.setLevel(level)


def test_large_values_are_tracked_by_digest():
    storage = main.DiffBaseStorage(prefix="airflow.drfaust92", key="k")

    def essence(code):
        body = {"metadata": {}, "spec": {"dagId": "d", "source": {"code": code}}}
        return storage.build(body=kopf.Body(body))

    big = "x" * 300_000
    assert len(str(essence(big))) < 300
    assert essence(big) == essence(big) != essence(big + "y")
    assert essence("x = 1")["spec"]["source"]["code"] == "x = 1"


@pytest.mark.parametrize(
    "finalizers, deleted, left, warned",
    [
        ([main.OLD_FINALIZER, main.FINALIZER], False, [main.FINALIZER], False),
        ([main.OLD_FINALIZER, main.FINALIZER], True, [main.FINALIZER], False),
        # Our delete handler never runs for this one.
        ([main.OLD_FINALIZER], True, [], True),
        ([main.FINALIZER], False, None, False),
    ],
)
def test_finalizer_of_old_releases_is_dropped(
    monkeypatch, finalizers, deleted, left, warned
):
    events = []
    monkeypatch.setattr(kopf, "warn", lambda body, **kw: events.append(kw["reason"]))
    meta = {"finalizers": finalizers}
    if deleted:
        meta["deletionTimestamp"] = "2027-01-01T00:00:00Z"
    patch = SimpleNamespace(fns=[])
    main.drop_old_finalizer(
        body={}, meta=meta, patch=patch, logger=logging.getLogger("test")
    )
    assert bool(events) is warned
    if left is None:
        assert patch.fns == []
        return
    # Applied to the newest version, which has someone else's finalizer too.
    newest = {"metadata": {"finalizers": [*finalizers, "other"]}}
    patch.fns[0](newest)
    assert newest["metadata"]["finalizers"] == [*left, "other"]
