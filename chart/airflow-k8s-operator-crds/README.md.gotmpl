# airflow-k8s-operator-crds

Cluster-scoped CustomResourceDefinitions for the Airflow Kubernetes Operator:
`Connection`, `Pool`, `Variable`, `Dag`, `AirflowRole` and `AirflowUser`
(`airflow.drfaust92/v1beta1`).

These are split into their own chart so they can be installed once and shared —
useful for multi-tenant clusters where several operator releases (one per
namespace, each pointing at its own Airflow) reuse the same CRDs.

The CRDs carry `helm.sh/resource-policy: keep`, so uninstalling this chart does
**not** delete the CRDs (and therefore does not cascade-delete the custom
resources across the cluster). CRDs installed by operator chart 0.11.0 or older
don't have it yet: upgrade that release once with `crds.create=true` before you
set it to `false`, or Helm deletes them and every custom resource.

## Usage

Install the CRDs once (cluster-admin):

```bash
helm upgrade --install airflow-crds oci://ghcr.io/drfaust92/charts/airflow-k8s-operator-crds
```

Then deploy the operator chart with `crds.create=false` so it doesn't try to
manage the CRDs itself. With one operator per namespace, also set
`scope=namespaced`; the default operator watches every namespace:

```bash
helm upgrade --install airflow-operator oci://ghcr.io/drfaust92/charts/airflow-k8s-operator \
  --namespace tenant-a --set scope=namespaced --set crds.create=false \
  --set operator.airflowHost=http://airflow.example.com \
  --set operator.basicAuthSecret.enabled=true
```

The namespace needs a Secret named `airflow-basic-auth` with the keys
`AIRFLOW_USERNAME` and `AIRFLOW_PASSWORD`. The
[operator's README](https://github.com/DrFaust92/airflow-k8s-operator#authentication)
lists the other ways to log in.

The operator chart depends on this chart and installs it automatically when
`crds.create=true` (the default), so a single-tenant install needs no extra
step.
