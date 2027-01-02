"""End-to-end test of the bounded-delete give-up path.

Runs the operator against an UNREACHABLE Airflow (configured via env in its own
CI job), so every Airflow call fails. A delete must then give up after
DELETE_MAX_RETRIES and release the finalizer instead of wedging the resource
forever -- proving `kubectl delete` completes even when the backend is down.
"""

import subprocess

import requests
from kopf.testing import KopfRunner

TEST_PATH = "tests"

# CRDs live in their own chart now; render it with helm and pipe to kubectl.
CRD_RENDER = "helm template t chart/airflow-k8s-operator-crds"


def test_delete_gives_up_when_backend_unreachable():
    with KopfRunner(["run", "-A", "--verbose", "main.py"]):
        subprocess.run(f"{CRD_RENDER} | kubectl apply -f -", shell=True, check=True)
        subprocess.run(
            "kubectl wait --for=condition=established --timeout=60s "
            "crd/variables.airflow.drfaust92",
            shell=True,
            check=True,
        )

        # Create is attempted (and fails against the unreachable backend), but
        # kopf still attaches the finalizer because a delete handler exists.
        subprocess.run(
            f"kubectl apply -f {TEST_PATH}/variable-giveup.yaml", shell=True, check=True
        )
        # Wait for that attempt: deleting before the operator watches the resource
        # would never reach its delete handler.
        subprocess.run(
            f"kubectl wait -f {TEST_PATH}/variable-giveup.yaml "
            "--for=jsonpath='{.status.phase}'=Error --timeout=120s",
            shell=True,
            check=True,
        )

        # Record a successful create, as if Airflow went down afterwards;
        # otherwise delete would rightly skip Airflow.
        subprocess.run(
            [
                *("kubectl", "patch", "-f", f"{TEST_PATH}/variable-giveup.yaml"),
                *("--subresource=status", "--type=merge", "-p"),
                '{"status": {"create_variable": '
                '{"name": "giveup-variable", "adopted": false}}}',
            ],
            check=True,
        )

        # Delete blocks on the finalizer while the delete handler keeps failing;
        # after DELETE_MAX_RETRIES kopf gives up and releases it. If give-up were
        # broken this would hang until the timeout (-> test failure), because the
        # delete can never succeed against an unreachable backend. ~50s worst case.
        subprocess.run(
            f"kubectl delete -f {TEST_PATH}/variable-giveup.yaml",
            shell=True,
            check=True,
            timeout=180,
        )

        # Positively confirm the give-up via the operator's metrics endpoint
        # (log capture through KopfRunner is unreliable; the metric is not).
        metrics = requests.get("http://localhost:9000/metrics", timeout=10).text

        subprocess.run(f"{CRD_RENDER} | kubectl delete -f -", shell=True, check=True)

    giveups = [
        line
        for line in metrics.splitlines()
        if line.startswith("airflow_resource_giveups_total{")
        and 'operation="delete"' in line
        and float(line.rsplit(" ", 1)[1]) >= 1
    ]
    assert giveups, "expected a delete give-up to be recorded in metrics"
