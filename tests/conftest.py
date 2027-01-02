import os

import pytest

# Importing ``resources.*`` triggers ``config.client`` at import time, which
# requires Airflow auth to be configured. Provide harmless defaults so the pure
# unit tests can import the handler modules without real credentials. Real CI
# values (set via the environment) still take precedence.
os.environ.setdefault("AIRFLOW_HOST", "http://localhost:8080")
os.environ.setdefault("AIRFLOW_ACCESS_TOKEN", "unit-test-token")
# The handler tests run in namespace "ns"; let it adopt by default. Tests of
# the denied path patch config.reconcile.ADOPT_NAMESPACES.
os.environ.setdefault("AIRFLOW_ADOPT_NAMESPACES", "ns")


@pytest.fixture(autouse=True)
def _no_confirmed_objects(monkeypatch):
    """What one test creates must not affect the next."""
    monkeypatch.setattr("config.ownership._confirmed", set())
