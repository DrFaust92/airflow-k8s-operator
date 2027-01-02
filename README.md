# Airflow Kubernetes Operator

**Note: This project is currently in draft status and under active development.**

This Kubernetes operator provides a way to manage Airflow resources within a Kubernetes cluster.

## Features

- **Airflow Variables**: Management of Airflow variables
- **Airflow Connections**: Management of Airflow connections
- **Airflow Pools**: Management of Airflow pools
- **Airflow Roles and Users**: Management of Airflow roles (`AirflowRole`) and users (`AirflowUser`, password from a Kubernetes Secret) through the auth manager API — see [Roles and users](#roles-and-users)
- **Adoption is opt-in and admin-controlled**: if a Variable, Connection or Pool with the same name already exists in Airflow, the resource goes to `phase=Error` and the existing object is left untouched. Setting `spec.adopt: true` takes it over, but only in namespaces the operator allows to adopt — see [Adopting existing objects](#adopting-existing-objects)
- **Airflow DAGs**: Adoption of existing DAGs and management of their paused state, and optional delivery of DAG files/packages to the Airflow DAGs folder (GCS, S3, or a mounted volume) — see [Uploading DAGs](#uploading-dags). Deleting a `Dag` resource leaves the DAG record in Airflow unless `spec.deleteDag: true` is set, which also deletes its metadata and run history

## Roadmap (TBD)

- Making reconciliation more async/resilient

## Compatibility

Currently supports the following Airflow versions:

- Airflow 2.0+ (using the Airflow v1 REST API) - tested on Airflow 2.11.2
- Airflow 3.0+ (using the Airflow v2 REST API) - tested on Airflow 3.4.1

## Authentication

The operator supports the following authentication methods:

### Google Cloud Authentication

Recommended for Google Cloud Composer environments. This method uses Application Default Credentials (ADC) with Google Cloud authentication.

**Environment Variables:**

- `USE_GOOGLE_AUTH`: Set to `true` to enable Google Cloud authentication

**Example:**

```bash
export AIRFLOW_HOST=https://your-composer-environment.appspot.com
export USE_GOOGLE_AUTH=true
```

The operator will automatically obtain credentials from the environment (service account, Application Default Credentials, etc.) and refresh the authentication token before each API call.

### Username/Password Authentication

For Airflow instances with basic authentication enabled.

**Environment Variables:**

- `AIRFLOW_USERNAME`: The Airflow username
- `AIRFLOW_PASSWORD`: The Airflow password

**Example:**

```bash
export AIRFLOW_HOST=http://airflow.example.com
export AIRFLOW_USERNAME=admin
export AIRFLOW_PASSWORD=your_password
```

### Access Token Authentication

For Airflow instances that support token-based authentication.
**Environment Variables:**

- `AIRFLOW_ACCESS_TOKEN`: The access token for Airflow API authentication

**Example:**

```bash
export AIRFLOW_HOST=http://airflow.example.com
export AIRFLOW_ACCESS_TOKEN=your_access_token
```

> **Note:** a static `AIRFLOW_ACCESS_TOKEN` is **not refreshed** — once it
> expires the operator starts failing (`phase=Error`) until it is redeployed
> with a new token. For a long-running operator prefer
> `AIRFLOW_USERNAME`/`AIRFLOW_PASSWORD` (auto-refreshed against Airflow 3's
> `/auth/token`), or rotate the token out-of-band. The operator logs a warning
> at startup when a static token is used.

### AWS (MWAA) Authentication

Use this for Amazon Managed Workflows for Apache Airflow (MWAA). The operator will obtain a short-lived web login token from MWAA and use the credential that the login returns to call the Airflow REST API.

Environment variables:

- `USE_AWS_AUTH`: Set to `true` to enable MWAA authentication
- `AWS_REGION`: AWS region of your MWAA environment (for example, `us-east-1`)
- `MWAA_ENV_NAME`: Name of the MWAA environment
- `MWAA_LOGIN_PATH` (optional): Login endpoint path used by MWAA’s web plugin. Defaults to `/aws_mwaa/login` for Airflow 2 and `/pluginsv2/aws_mwaa/login` for Airflow 3. Only override if your environment uses a different path.
- `AIRFLOW_API_BASE_URL` (optional): API base path. MWAA running Airflow 2.x uses `/api/v1`; Airflow 3.x uses `/api/v2`.

Example:

```bash
export USE_AWS_AUTH=true
export AWS_REGION=us-east-1
export MWAA_ENV_NAME=my-mwaa-env
# Optional: set if running Airflow 3 on MWAA
export AIRFLOW_API_BASE_URL=/api/v2
```

IAM requirements:

- Grant the operator’s Kubernetes service account an IAM role (via IRSA) that allows `airflow:CreateWebLoginToken` for a role in the target MWAA environment.

IRSA service account annotation (EKS):

```yaml
serviceAccount:
    annotations:
        eks.amazonaws.com/role-arn: arn:aws:iam::123456789012:role/airflow-operator-mwaa
```

### Configuration

**AIRFLOW_HOST**: Set the base URL of your Airflow instance. Trailing slashes are automatically stripped before appending the API endpoint.

**AIRFLOW_API_BASE_URL**: Optional override for the Airflow API base path (defaults to `/api/v1`). If you're running Airflow 3 (which exposes the Airflow v2 REST API), set this to `/api/v2` so the operator targets the correct endpoints.

Examples:

```bash
# default (Airflow 2.x): operator will call
# http://airflow.example.com/api/v1
AIRFLOW_HOST=http://airflow.example.com

# explicitly strip trailing slash and use default API base
AIRFLOW_HOST=http://airflow.example.com/

# Airflow 3.x (use the v2 API)
AIRFLOW_HOST=http://airflow.example.com
AIRFLOW_API_BASE_URL=/api/v2
```

If `AIRFLOW_API_BASE_URL` is not provided the operator will append `/api/v1` by default.

**AIRFLOW_AUTH_MANAGER_BASE_URL**: Optional base path of the API that serves roles and users. Defaults to `/auth/fab/v1` (the FAB auth manager) when `AIRFLOW_API_BASE_URL` is `/api/v2`, and to `AIRFLOW_API_BASE_URL` otherwise. Only needed for `AirflowRole`/`AirflowUser` with a non-default auth manager path.

**AIRFLOW_AUTH_MANAGER_BASIC_AUTH**: Set to `true` on Airflow 3 with a FAB provider older than 3.2, whose users/roles API only accepts basic auth. See [Roles and users](#roles-and-users).

## Testing Locally

The recommended approach for local testing is to set up a local Kubernetes cluster using [kind](https://kind.sigs.k8s.io/) and deploy Airflow within it.

### Prerequisites

- Docker
- kind
- kubectl
- Python 3.12+

### Setting Up a Local Testing Environment

1. Create a local kind cluster:

```bash
kind create cluster
```

1. Deploy Airflow to the cluster:

```bash
helm repo add apache-airflow https://airflow.apache.org && helm repo update
helm upgrade --install airflow apache-airflow/airflow --version 1.16.0 \
            --set airflowVersion=2.11.2 \
            --set defaultAirflowTag=2.11.2 \
            --set postgresql.image.repository=bitnamilegacy/postgresql \
            --set postgresql.image.tag=16.1.0-debian-11-r15 \
            --set executor=KubernetesExecutor \
            --set workers.replicas=0 \
            --set redis.enabled=false \
            --set triggerer.enabled=false \
            --set statsd.enabled=false \
            --set createUserJob.useHelmHooks=false \
            --set createUserJob.applyCustomEnv=false \
            --set migrateDatabaseJob.useHelmHooks=false \
            --set migrateDatabaseJob.applyCustomEnv=false \
            --set webserver.resources.requests.memory=2Gi \
            --set webserver.resources.limits.memory=2Gi \
            --set config.api.auth_backend=airflow.api.auth.backend.basic_auth \
            --timeout 3m \
            --wait
kubectl port-forward svc/airflow-webserver 8080:8080
```

This deploys the necessary resources to your local kind cluster for testing.

1. Deploy the Custom Resource Definitions (CRDs):

```bash
helm template chart/airflow-k8s-operator-crds | kubectl apply -f -
```

This applies the Airflow Variable, Connection, Pool, and Dag CRDs to your cluster, enabling you to manage Airflow resources using Kubernetes custom resources. (The CRDs live in their own `airflow-k8s-operator-crds` chart.)

1. Deploy a Custom Resource:

After deploying the CRDs, you can create Airflow Variables, Connections, Pools, and Dags as Kubernetes custom resources. Examples are available in the `tests/` directory.

**Deploy an Airflow Variable:**

```bash
kubectl apply -f tests/variable.yaml
```

**Deploy an Airflow Connection:**

```bash
kubectl apply -f tests/connection.yaml
```

These custom resources will be automatically synchronized with your Airflow instance.

1. Run the test suite:

```bash
python tests/operator_test.py
```

### Cleaning Up

To remove the test resources:

```bash
kubectl delete -f tests/
```

To delete the kind cluster:

```bash
kind delete cluster
```

## Installation

Install the operator from an OCI registry.

The operator needs credentials for Airflow and exits at startup without them. Put
them in a Secret first:

```bash
kubectl create namespace airflow-operator
kubectl create secret generic airflow-basic-auth --namespace airflow-operator \
    --from-literal=AIRFLOW_USERNAME=<user> --from-literal=AIRFLOW_PASSWORD=<password>

# install or upgrade the operator from an OCI chart reference
helm upgrade --install airflow-operator oci://ghcr.io/drfaust92/charts/airflow-k8s-operator \
    --namespace airflow-operator \
    --set operator.airflowHost=http://airflow.example.com \
    --set operator.basicAuthSecret.enabled=true
```

For Airflow 3, also add
`--set 'env[0].name=AIRFLOW_API_BASE_URL' --set 'env[0].value=/api/v2'`. See
[Authentication](#authentication) for the other ways to log in.

### Uninstalling

Every custom resource has a finalizer that only a running operator removes, so
delete the resources before the operator:

1. Delete the custom resources and wait until they are gone.
2. Uninstall the release.
3. Delete the namespace, if you want to.

Deleting a namespace that holds both the operator and its resources can leave it
in `Terminating`, because the operator may stop first. To release a resource whose
operator is gone, without changing anything in Airflow:

```bash
kubectl patch variables.airflow.drfaust92 <name> -n <namespace> \
    --type=merge -p '{"metadata":{"finalizers":null}}'
```

### Multi-tenancy (multiple Airflows on one cluster)

By default the operator runs **cluster-wide** (`scope: cluster`): one instance
watches every namespace and talks to a single Airflow. To run **multiple
Airflows on the same cluster**, deploy one operator per namespace with
`scope: namespaced` — each release watches only its own namespace (with
namespaced RBAC) and points at its own `operator.airflowHost`.

Don't combine the two scopes. A `scope: cluster` operator also acts on the
namespaces that have their own operator, so their resources would be applied to
both Airflows.

The CRDs are cluster-scoped and shared, and ship as their own
`airflow-k8s-operator-crds` chart. Install them once, then deploy each tenant
operator with `crds.create=false`:

```bash
# 1) Install the shared CRDs once (cluster-admin).
helm upgrade --install airflow-crds oci://ghcr.io/drfaust92/charts/airflow-k8s-operator-crds

# 2) One operator release per tenant namespace, each with its own Airflow.
#    crds.create=false skips the bundled CRD subchart (installed in step 1).
#    Each namespace needs its own airflow-basic-auth Secret (see Installation).
helm upgrade --install airflow-tenant-a oci://ghcr.io/drfaust92/charts/airflow-k8s-operator \
    --namespace tenant-a --create-namespace \
    --set scope=namespaced --set crds.create=false \
    --set operator.airflowHost=http://airflow-a.tenant-a:8080 \
    --set operator.basicAuthSecret.enabled=true

helm upgrade --install airflow-tenant-b oci://ghcr.io/drfaust92/charts/airflow-k8s-operator \
    --namespace tenant-b --create-namespace \
    --set scope=namespaced --set crds.create=false \
    --set operator.airflowHost=http://airflow-b.tenant-b:8080 \
    --set operator.basicAuthSecret.enabled=true
```

A `Variable`/`Connection`/`Pool`/`Dag` created in `tenant-a` is reconciled only by
that namespace's operator, against Airflow A. Namespaced operators run with
`--standalone`, so they don't peer with (or pause) one another.

> **Migrating existing installs to the CRD chart:** an in-place
> `helm upgrade` of the operator chart needs nothing — the CRDs simply move to
> the bundled subchart under the same release.
>
> **Coming from chart 0.11.0 or older, upgrade once with `crds.create=true` (the
> default) before you set it to `false`.** The CRDs of those versions have no
> `helm.sh/resource-policy: keep`, so Helm would delete them, and with them every
> custom resource in the cluster.
>
> You only need to act if you want
> a **separate** `airflow-k8s-operator-crds` release to own CRDs that were
> previously installed by the operator release: Helm will otherwise reject it
> with "invalid ownership metadata". Re-label them once to hand over ownership:
>
> ```bash
> for crd in connections pools variables dags airflowroles airflowusers; do
>   kubectl annotate crd $crd.airflow.drfaust92 --overwrite \
>     meta.helm.sh/release-name=airflow-crds meta.helm.sh/release-namespace=<ns>
>   kubectl label crd $crd.airflow.drfaust92 --overwrite app.kubernetes.io/managed-by=Helm
> done
> ```
>
> Then set `crds.create=false` on the operator release, so that only one release
> manages the CRDs.

### AWS (MWAA) on EKS

Configure the operator to authenticate against MWAA using IRSA and environment variables:

Values snippet:

```yaml
serviceAccount:
  annotations:
    eks.amazonaws.com/role-arn: arn:aws:iam::123456789012:role/airflow-operator-mwaa

operator:
  # Required by the chart; API calls go to the host that the MWAA login returns.
  airflowHost: https://my-mwaa-env.example.com

env:
  - name: USE_AWS_AUTH
    value: "true"
  - name: AWS_REGION
    value: "us-east-1"
  - name: MWAA_ENV_NAME
    value: "my-mwaa-env"
  # Uncomment for Airflow 3 on MWAA
  # - name: AIRFLOW_API_BASE_URL
  #   value: "/api/v2"
```

Install with Helm using your values file:

```bash
helm upgrade --install airflow-operator oci://ghcr.io/drfaust92/charts/airflow-k8s-operator \
    --namespace airflow-operator --create-namespace \
    -f values-aws.yaml
```

Required IAM policy example (attach to the IRSA role):

```json
{
    "Version": "2012-10-17",
    "Statement": [
        {
            "Effect": "Allow",
            "Action": [
                "airflow:CreateWebLoginToken"
            ],
            "Resource": "arn:aws:airflow:us-east-1:123456789012:role/my-mwaa-env/Admin"
        }
    ]
}
```

## Adopting existing objects

A resource always manages the Airflow object it created. Taking over an object
that already exists in Airflow is *adoption*: `spec.adopt: true` on a
`Variable`, `Connection` or `Pool`, and every `Dag` without `spec.source`
(DAGs can't be created through the API, so such a `Dag` always adopts one).

Adoption is only allowed from the namespaces in `operator.adoptNamespaces`
(env `AIRFLOW_ADOPT_NAMESPACES`). The default is the operator's release
namespace only; `["*"]` allows every namespace. Elsewhere, an adopting resource
goes to `phase=Error` and never modifies or deletes the Airflow object.

An adopted object is managed, and deleted together with its resource, only
while `spec.adopt` is set and the namespace is allowed to adopt. To give an
object back, remove `spec.adopt` and then delete the resource; the object stays
in Airflow. Objects adopted with operator 0.13.0 or earlier count as created by
the resource, because those versions didn't record the difference.

This matters with `scope: cluster`, where every namespace shares one Airflow:
without it, anyone who can create a resource in any namespace could take over,
pause or delete another team's object by reusing its name. With
`scope: namespaced`, each operator only sees its own namespace, which the
default already allows.

A `Dag` with `spec.source` doesn't need the grant, since the DAG comes from a
file the operator delivered. The operator still checks that Airflow loaded the
DAG from that file before pausing or deleting it, so a resource can't point
`spec.dagId` at another team's DAG.

## Roles and users

`AirflowRole` and `AirflowUser` manage Airflow roles and users. Their names
default to the resource name; set `spec.name` (roles) or `spec.username`
(users) for names that aren't valid Kubernetes names. The usual `spec.adopt`
rules apply, so taking over a built-in role such as `Viewer` needs an
adopting namespace. A role or user can't be renamed: to change its name, delete
the resource and create a new one.

```yaml
apiVersion: airflow.drfaust92/v1beta1
kind: AirflowRole
metadata:
  name: data-engineers
spec:
  name: Data Engineers
  actions:
    - action: can_read
      resource: DAGs
    - action: can_edit
      resource: DAGs
---
apiVersion: v1
kind: Secret
metadata:
  name: jane-password
stringData:
  password: change-me
---
apiVersion: airflow.drfaust92/v1beta1
kind: AirflowUser
metadata:
  name: jane
spec:
  email: jane@example.com
  firstName: Jane
  lastName: Doe
  roles: [Data Engineers]
  passwordSecretRef:
    name: jane-password
    key: password
```

The password is read from the Secret and sent when the user is created and
whenever the Secret changes. The operator records only the Secret's
`resourceVersion` in the resource status, never the password.

Where roles and users live depends on the Airflow version:

- **Airflow 2** serves them from the core API (`/api/v1`) with the operator's
  usual credentials.
- **Airflow 3** serves them from the auth manager; for the FAB auth manager
  that is `/auth/fab/v1` (override with `AIRFLOW_AUTH_MANAGER_BASE_URL`). With
  FAB provider 3.2 or later, that API accepts the same Airflow 3 JWT / access
  token as the core API, so the operator uses its usual credentials there.
  Older FAB providers only accept the FAB API auth backends; for those, set
  `AIRFLOW_AUTH_MANAGER_BASIC_AUTH=true` so the operator uses HTTP basic auth
  with `AIRFLOW_USERNAME`/`AIRFLOW_PASSWORD`, and enable the FAB basic auth
  backend in Airflow:

  ```ini
  [fab]
  auth_backends = airflow.providers.fab.auth_manager.api.auth.backend.basic_auth
  ```
- **Cloud Composer and MWAA**: the operator reuses the platform credentials
  against the auth manager path. Whether the FAB API accepts them depends on
  the platform's configuration.

## Pausing a DAG without stopping its runs

`isPaused: true` pauses a DAG right away, and its unfinished runs stop
progressing. On Airflow 3.4 and later, add `drain: true` to let those runs finish
first. Airflow creates no new scheduled runs meanwhile and pauses the DAG once
they are done:

```yaml
apiVersion: airflow.drfaust92/v1beta1
kind: Dag
metadata:
  name: my-dag
spec:
  isPaused: true
  drain: true
```

Setting `isPaused: false` during the drain ends it.

If someone drains a DAG in Airflow while its resource says `isPaused: false`, the
operator waits for the drain to finish and then unpauses the DAG. Use the spec
above to keep it paused.

## Uploading DAGs

The Airflow REST API cannot create DAGs — they come from files in the DAGs
folder. When the operator is configured with a DAGs destination, a `Dag`
resource can carry its own source and the operator delivers it there, then
manages the DAG's paused state as usual:

```bash
# Composer:    gs://<composer-bucket>/dags
# MWAA:        s3://<mwaa-bucket>/dags
# self-hosted: file:///mnt/dags (mount the shared volume via values `volumes`/`volumeMounts`)
helm upgrade --install airflow-operator oci://ghcr.io/drfaust92/charts/airflow-k8s-operator \
  --set operator.airflowHost=... \
  --set operator.dagsUri=gs://my-composer-bucket/dags
```

Add the settings for [authentication](#authentication) too.

The operator runs as UID and GID 999, so a `file://` volume must be writable for
it. For the DAGs volume of the official Airflow chart, which belongs to group 0,
set `podSecurityContext.fsGroup: 0`. Another group could take away Airflow's own
access.

`spec.source` accepts exactly one of:

- `code`: inline Python for a single DAG file
- `configMapRef: {name, key}`: a `.py` from ConfigMap `data`, or a packaged-DAG
  zip from `binaryData`
- `url: {url, sha256}`: downloaded over http(s) and pinned to a SHA-256
- `objectRef: {uri}`: an existing `gs://`/`s3://` object copied into the DAGs
  folder, from a prefix the operator allows (`operator.dagsSourcePrefixes`)

The content is uploaded as `<dagId>.py`, or `<dagId>.zip` when it is a zip
archive ([packaged DAGs](https://airflow.apache.org/docs/apache-airflow/stable/core-concepts/dags.html#packaged-dags):
DAG files at the zip root plus pure-Python dependency packages — no compiled
libraries). A zip may define several DAGs; `dagId` names the primary one whose
paused state is managed.

Uploaded files carry an ownership marker (a header comment for `.py`, the
archive comment for `.zip`). The operator refuses to overwrite or delete a file
in the DAGs folder that it does not own, so hand-managed DAG files are safe.
Deleting the resource removes the file it uploaded. The DAG record (and its run
history) stays in Airflow unless `spec.deleteDag: true` is set. Without
`spec.source`, a `Dag` resource adopts an existing DAG only.

The operator manages an uploaded DAG only once Airflow has loaded it from the
uploaded file. Set `operator.dagsFolder` (env `AIRFLOW_DAGS_FOLDER`) to the path
where Airflow sees the files in `operator.dagsUri`, for example
`/opt/airflow/dags`, to check the whole path. Without it only the file name is
compared, so a file with the same name in another folder matches too.

On S3, the operator needs `s3:GetObject`, `s3:PutObject` and `s3:DeleteObject`
on the DAGs prefix, and `s3:ListBucket` on the bucket. Without `s3:ListBucket`,
S3 answers 403 instead of 404 for a file that doesn't exist yet, and the first
upload fails.

Security notes: a `Dag` resource delivers executable code to your Airflow
workers, so RBAC on the `dags.airflow.drfaust92` resource is the trust
boundary — grant create/update on it as deliberately as you would grant push
access to your DAGs repo. Upload is off unless `operator.dagsUri` is set.

- `objectRef` reads with the *operator's* credentials, so it is denied unless
  the object is under one of `operator.dagsSourcePrefixes` (for example
  `gs://staging-bucket/dags/`). Still scope those credentials to the DAGs bucket
  and the allowed prefixes, and prefer Workload Identity/IRSA via
  `serviceAccount.annotations` over static keys.
- `url` sources must be http(s) without credentials and must pin `sha256`.
  Every address the host resolves to must be public (no private, loopback,
  link-local/metadata, multicast or reserved ranges, including IPv4 embedded
  in IPv6), and the operator connects to the address it checked. Proxy
  environment variables are ignored, at most 5 redirects are followed (each
  re-checked), and downloads are capped at 50MB and 120 seconds.
- Every source is capped at 50MB. The syntax check of a Python source may use half
  of the operator's memory limit (`resources.limits.memory`), so a generated file
  of several megabytes can need a higher limit.
- An uploaded file can define any `dag_id`, not just `spec.dagId`, so it can
  collide with another DAG in the same Airflow. The operator can't prevent
  that without running the code.

## Multi-tenant hardening

Like a `Dag`, other resources reach past their own namespace, so RBAC on them is
a trust boundary too. Two opt-in operator settings narrow that; both are off by
default so existing installs behave as before. They are recommended for
clusters where several teams share one Airflow (`scope: cluster`):

- `operator.authNamespaces` (env `AIRFLOW_AUTH_NAMESPACES`): namespaces whose
  `AirflowUser` and `AirflowRole` resources the operator acts on. Users and
  roles grant access to the whole Airflow (an `AirflowUser` may list any role,
  including `Admin`), so keep them to a namespace only Airflow admins can
  write to, e.g. `--set 'operator.authNamespaces={airflow-admin}'`. Elsewhere
  they go to `phase=Error` and nothing is sent to Airflow. Deleting them still
  works: the operator removes only a user or role the resource itself created
  (before its namespace was excluded) and never one it would have adopted.
  Empty (the default) allows every namespace; `["*"]` does too.
- `operator.secretRefRequireLabel` (env `SECRET_REF_REQUIRE_LABEL`): resolve a
  `secretRef` (Variables, Connections) or `passwordSecretRef` (AirflowUsers)
  only from Secrets labelled `airflow.drfaust92/referenceable: "true"`.
  Without it, anyone who can create one of those resources can have the
  operator copy any Secret in the namespace into Airflow, even without RBAC to
  read Secrets themselves. A reference to an unlabelled Secret goes to
  `phase=Error` naming the Secret and the label to add:

  ```bash
  kubectl label secret jane-password airflow.drfaust92/referenceable=true
  ```

  ConfigMaps (`Dag` `spec.source.configMapRef`) are not gated: they are not
  secret, and `Dag` RBAC is already the boundary for DAG sources.

Both rejections are permanent until something changes. A resource that already
synced picks the fix up on its next periodic reconcile. A resource whose
create was rejected never took ownership of anything in Airflow, so after
allowing its namespace or labelling its Secret, re-create it
(`kubectl replace --force -f ...`).

## Project Architecture

This operator is a small Kubernetes controller whose responsibility is to reconcile custom resources representing Airflow objects (Variables, Connections, Pools, and Dags) with a target Airflow instance. The project follows a simple, modular layout:

- `chart/`: Helm chart and CRD manifests used to install the operator and its CustomResourceDefinitions into a cluster.
- `main.py`: Entrypoint for the operator process (wires controller startup and watches).
- `config/`: Authentication and environment helpers used to configure the Airflow API client and any cloud auth logic.
- `client.py`: Lightweight HTTP client that talks to the Airflow REST API (handles base URL normalization, token acquisition, and retries).
- `resources/`: Mapping code that translates Kubernetes custom resource fields into the payloads expected by the Airflow API for each supported resource.
- `tests/`: Example CRs and unit tests used during development and for local validation.

The controller is implemented as a reconciliation loop: it watches the supported CRDs and attempts to make the Airflow state match the declared Kubernetes resource state. Changes detected in the cluster trigger create/update/delete operations against the Airflow REST API.

## Implementation Details

- Reconciliation flow: on each event the controller validates the CR object, builds the corresponding Airflow API payload and calls the `client` functions to create or update the resource. When a CR is deleted the controller issues the corresponding delete operation to Airflow (if the resource exists).
- Idempotency: operations are written to be idempotent where possible — the client checks for existence and compares remote state with desired state before performing updates.
- Authentication: the operator supports multiple authentication methods. Google Cloud authentication is enabled via the `USE_GOOGLE_AUTH` environment variable and uses Application Default Credentials. Basic auth is supported through `AIRFLOW_USERNAME` and `AIRFLOW_PASSWORD`. The `config/` helpers centralize environment parsing and token handling.
- Reconciliation interval: the frequency with which the operator reconciles resources with the Airflow instance is controlled by the `OPERATOR_RECONCILE_INTERVAL` environment variable. The default value is 300 seconds (5 minutes). You can adjust this variable to change how often the operator checks and updates Airflow resources.
- Error handling: transient HTTP errors are retried; permanent errors are surfaced to the Kubernetes resource status so users can see reconciliation failures.
- CRD design: the CRD YAML files under `chart/airflow-k8s-operator-crds/templates/` define the schema for `Variable`, `Connection`, `Pool`, and `Dag` custom resources. Tests in `tests/` contain minimal example CRs that can be applied to a cluster for end-to-end verification.

## Contributing

[Contributing guidelines to be added]

## License

Licensed under the Apache License, Version 2.0.
