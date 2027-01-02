import logging
from types import SimpleNamespace
from unittest.mock import MagicMock

from airflow_client.client.exceptions import NotFoundException
from prometheus_client import REGISTRY

import config.metrics as metrics
import resources.pools as pools


def test_managed_resources_are_counted_once_and_after_a_restart(monkeypatch):
    api = MagicMock()
    api.get_pool.side_effect = NotFoundException(status=404)
    monkeypatch.setattr(pools, "pools_api", api)
    monkeypatch.setattr(metrics, "_managed", metrics.collections.defaultdict(set))

    def call(handler, uid, status=None):
        handler(
            spec={"slots": 1},
            name=uid,
            namespace="ns",
            logger=logging.getLogger("test"),
            patch=SimpleNamespace(status={}),
            status=status,
            uid=uid,
        )
        labels = {"resource_type": "pool"}
        return REGISTRY.get_sample_value("airflow_managed_resources", labels)

    # Created before this process started, so only reconciled by it.
    old = {"create_pool": {"name": "old", "adopted": False}}
    assert call(pools.reconcile_pool, "old", old) == 1
    assert call(pools.reconcile_pool, "old", old) == 1
    assert call(pools.create_pool, "new") == 2
    # Never created its object.
    assert call(pools.reconcile_pool, "unmanaged", {}) == 2
    assert call(pools.delete_pool, "old", old) == 1
    assert call(pools.delete_pool, "old", old) == 1
