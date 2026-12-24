import logging
import os
from collections.abc import Mapping

import kopf
from kubernetes import client

# Label a Secret must carry, with value "true", before a resource may reference
# it when SECRET_REF_REQUIRE_LABEL is on.
REFERENCEABLE_LABEL = "airflow.drfaust92/referenceable"

# Off by default: any Secret in the resource's namespace may be referenced, as
# before this setting existed. On: only Secrets labelled REFERENCEABLE_LABEL,
# so someone who can create a Variable/Connection/AirflowUser but not read
# Secrets cannot have the operator copy an arbitrary Secret into Airflow.
SECRET_REF_REQUIRE_LABEL = (
    os.getenv("SECRET_REF_REQUIRE_LABEL", "").strip().lower() == "true"
)


def _get_secret_value(
    secret_name: str, secret_key: str, namespace: str, logger=None
) -> str:
    """
    Fetch a value from a Kubernetes Secret.

    Args:
        secret_name: Name of the Kubernetes Secret
        secret_key: Key within the Secret to retrieve
        namespace: Kubernetes namespace where the Secret is located
        logger: Optional logger for debugging

    Returns:
        The value from the Secret

    Raises:
        ValueError: If the Secret or key is not found. The message names the
            Secret, key and namespace and keeps only the HTTP status of a
            Kubernetes API error: the full error carries response headers and
            body, and this message lands in the resource status and Events.
    """
    value, _ = get_secret_value_with_version(secret_name, secret_key, namespace)
    (logger or logging.getLogger(__name__)).debug(
        f"Read key {secret_key!r} of Secret {namespace}/{secret_name}"
    )
    return value


def resolve_value(value_spec: dict | Mapping, namespace: str, logger=None) -> str:
    """
    Resolve a value from either a direct value or a secret reference.

    Args:
        value_spec: Can be either:
                   - A string (direct value)
                   - A dict with 'secretRef' key pointing to secret reference with 'name' and 'key'
        namespace: Kubernetes namespace for secret lookup
        logger: Optional logger for debugging

    Returns:
        The resolved value

    Raises:
        ValueError: If the value cannot be resolved
    """
    # Use an internal logger for local logging but preserve the original
    # `logger` argument so callers (and tests) that expect `None` are not
    # surprised when we pass it to `_get_secret_value`.
    effective_logger = logger if logger is not None else logging.getLogger(__name__)

    # Handle string value (backward compatibility)
    if isinstance(value_spec, str):
        return value_spec

    # Handle Mapping (dict-like) with secretRef (even if other keys are present)
    if isinstance(value_spec, Mapping):
        # Otherwise, handle secretRef or a 'value' field
        if "secretRef" in value_spec:
            secret_ref = value_spec["secretRef"]
            if (
                not isinstance(secret_ref, Mapping)
                or "name" not in secret_ref
                or "key" not in secret_ref
            ):
                raise ValueError("secretRef must contain 'name' and 'key' fields")
            secret_name = secret_ref["name"]
            secret_key = secret_ref["key"]
            return _get_secret_value(secret_name, secret_key, namespace, logger)

        elif "value" in value_spec:
            return value_spec["value"]

        effective_logger.error("secretRef not found in value_spec")

    raise ValueError(f"Invalid value specification: {value_spec}")


def get_secret_value_with_version(
    secret_name: str, secret_key: str, namespace: str
) -> tuple[str, str]:
    """Fetch a Secret value together with the Secret's resourceVersion.

    The version lets a handler tell whether the Secret changed since the value
    was last sent, without storing the value (or a hash of it) anywhere.

    Raises:
        ValueError: If the Secret or key is not found.
        kopf.PermanentError: If SECRET_REF_REQUIRE_LABEL is on and the Secret
            lacks REFERENCEABLE_LABEL.
    """
    import base64

    try:
        secret = client.CoreV1Api().read_namespaced_secret(secret_name, namespace)
    except client.exceptions.ApiException as e:
        raise ValueError(
            f"Failed to fetch Secret '{secret_name}' from namespace "
            f"'{namespace}': HTTP {e.status}"
        ) from e
    # Checked before the key so an unlabelled Secret reveals nothing about its
    # contents.
    labels = (secret.metadata and secret.metadata.labels) or {}
    if SECRET_REF_REQUIRE_LABEL and labels.get(REFERENCEABLE_LABEL) != "true":
        raise kopf.PermanentError(
            f"Secret '{secret_name}' in namespace '{namespace}' may not be "
            f'referenced: add label {REFERENCEABLE_LABEL}="true" to it '
            f"(operator setting SECRET_REF_REQUIRE_LABEL)"
        )
    if not secret.data or secret_key not in secret.data:
        raise ValueError(
            f"Key '{secret_key}' not found in Secret '{secret_name}' in "
            f"namespace '{namespace}'"
        )
    value = base64.b64decode(secret.data[secret_key]).decode("utf-8")
    return value, secret.metadata.resource_version
