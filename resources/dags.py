import hashlib
import io
import ipaddress
import json
import os
import pathlib
import re
import socket
import subprocess
import sys
import threading
import urllib.parse
import zipfile

import certifi
import kopf
import urllib3
from airflow_client.client.api.dag_api import DAGApi
from airflow_client.client.exceptions import NotFoundException
from airflow_client.client.model.dag import DAG
from urllib3.connection import HTTPConnection, HTTPSConnection

from config.base import (
    IS_API_V2,
    OPERATOR_RECONCILE_INTERVAL,
    OPERATOR_RECONCILE_INTERVAL_DELAY,
)
from config.client import api_client
from config.dag_storage import (
    MAX_OBJECT_BYTES,
    ObjectTooLarge,
    get_backend,
    read_object,
    source_allowed,
)
from config.k8s_configmap import get_config_map_value
from config.metrics import set_managed
from config.ownership import is_deleting
from config.reconcile import (
    DELETE_MAX_RETRIES,
    adoption_allowed,
    adoption_denied,
    track,
    warn,
)
from resources.schemas import DagSpec

dags_api = DAGApi(api_client=api_client)

# status key: the dag_id this resource last uploaded a file for, so a changed
# spec.dagId doesn't leave the old file behind.
DELIVERED_KEY = "deliveredDagId"
# status key: the DAG record a failed delete still has to remove. By the retry the
# files that prove ownership are gone.
DELETE_RECORD_KEY = "deleteDagRecord"

_ZIP_MAGIC = b"PK\x03\x04"
_URL_CONNECT_TIMEOUT = 10
_URL_READ_TIMEOUT = 30
# Bounds the whole download. The read timeout alone doesn't: it starts again with
# every byte that arrives.
_URL_DEADLINE = 120
_URL_MAX_REDIRECTS = 5
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})

# Compiling can take over 300 times the size of the source, so Python sources are
# checked in a separate process with limited memory, one at a time: half of the
# container's limit, or this much if that is unknown or unlimited.
_SYNTAX_CHECK_MEMORY = 1024 * 1024 * 1024
_CGROUP_MEMORY_LIMITS = (
    "/sys/fs/cgroup/memory.max",
    "/sys/fs/cgroup/memory/memory.limit_in_bytes",  # cgroup v1
)
_SYNTAX_CHECK_TIMEOUT = 60
_SYNTAX_CHECK = """
import resource, sys
name, limit = sys.argv[1], int(sys.argv[2])
try:
    resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
except (OSError, ValueError):
    pass  # not supported on macOS
try:
    # Syntax check only; compile() does not run the code.
    compile(sys.stdin.buffer.read().decode("utf-8"), name, "exec")
except MemoryError:
    sys.exit("is too large or complex to check")
except Exception as e:
    sys.exit(str(e))
"""
_TOO_LARGE = "is too large or complex to check"
_syntax_check_lock = threading.Lock()

# The dag_id becomes the uploaded object/file name; forbid path separators and
# anything else that could traverse out of the DAGs destination. 250 is
# Airflow's dag_id limit and keeps "<dag_id>.zip" under 255 bytes.
_SAFE_DAG_ID = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,249}")

# NAT64 (RFC 6052) embeds an IPv4 address in the low 32 bits.
_NAT64 = ipaddress.ip_network("64:ff9b::/96")


def _marker(namespace, name) -> str:
    return f"managed-by: airflow-k8s-operator dag={namespace}/{name}"


def _redact(url: str) -> str:
    """The URL without userinfo or query, for messages that reach the CR
    status and Events (signed URLs carry their credential in the query)."""
    parsed = urllib.parse.urlparse(url)
    return f"{parsed.scheme}://{parsed.hostname or ''}{parsed.path}"


def _ip_allowed(ip) -> bool:
    """True only for publicly routable unicast addresses.

    Unwraps IPv6 forms that embed an IPv4 address (mapped, NAT64, 6to4) so
    e.g. ::ffff:169.254.169.254 is judged as the metadata address it is.
    """
    if ip.version == 6:
        if ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        elif ip in _NAT64:
            ip = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        elif ip.sixtofour is not None:
            ip = ip.sixtofour
    return ip.is_global and not (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def _resolve(host: str, port: int) -> str:
    """Resolve ``host`` once and return an address safe to connect to.

    Every resolved address must be public: the operator runs inside the
    cluster with cloud credentials, so a Dag resource must not reach the
    metadata service, cluster services or anything else internal (SSRF). The
    caller connects to the returned address itself, so a second lookup can't
    swap in a different answer (DNS rebinding).
    """
    try:
        infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    except socket.gaierror as e:
        raise kopf.TemporaryError(f"Cannot resolve {host}: {e}", delay=60) from e
    addresses = []
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0])
        except ValueError:
            # e.g. a scoped IPv6 literal ("fe80::1%eth0"); never public.
            ip = None
        if ip is None or not _ip_allowed(ip):
            raise kopf.PermanentError(
                f"spec.source.url host {host} resolves to a non-public address "
                f"({info[4][0]}); refusing to fetch"
            )
        addresses.append(str(ip))
    if not addresses:
        raise kopf.TemporaryError(f"Cannot resolve {host}", delay=60)
    return addresses[0]


class _Deadline:
    """Ends every connection it watches after ``seconds``, which wakes up a
    thread that is blocked reading from one of them."""

    def __init__(self, seconds: float):
        self.expired = False
        self._sockets: list[socket.socket] = []
        self._lock = threading.Lock()
        self._timer = threading.Timer(seconds, self._expire)
        self._timer.daemon = True

    def __enter__(self):
        self._timer.start()
        return self

    def __exit__(self, *exc):
        self._timer.cancel()
        with self._lock:
            for sock in self._sockets:
                sock.close()
            self._sockets.clear()

    def watch(self, sock: socket.socket):
        # A duplicate, because TLS replaces the original socket object. Shutting
        # down either one ends the connection.
        with self._lock:
            self._sockets.append(sock.dup())
        if self.expired:
            self._expire()

    def _expire(self):
        self.expired = True
        with self._lock:
            for sock in self._sockets:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass  # already closed by the server

    def connection_class(self, base):
        deadline = self

        class WatchedConnection(base):
            def _new_conn(self):
                sock = super()._new_conn()
                deadline.watch(sock)
                return sock

        return WatchedConnection


def _open(url: str, deadline: _Deadline):
    """Issue one GET for ``url`` against a vetted address. Returns the
    unread response and its pool, which the caller must release."""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise kopf.PermanentError(f"spec.source.url must be http(s): {_redact(url)}")
    if parsed.username is not None or parsed.password is not None:
        # The spec is not a secret; credentials don't belong in it.
        raise kopf.PermanentError("spec.source.url must not contain credentials")
    host = parsed.hostname
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    address = _resolve(host, port)
    timeout = urllib3.Timeout(connect=_URL_CONNECT_TIMEOUT, read=_URL_READ_TIMEOUT)
    if parsed.scheme == "https":
        # Connect to the vetted address but verify the certificate and send
        # SNI for the requested host.
        pool = urllib3.HTTPSConnectionPool(
            address,
            port,
            timeout=timeout,
            retries=False,
            cert_reqs="CERT_REQUIRED",
            ca_certs=certifi.where(),
            server_hostname=host,
            assert_hostname=host,
        )
        pool.ConnectionCls = deadline.connection_class(HTTPSConnection)
    else:
        pool = urllib3.HTTPConnectionPool(address, port, timeout=timeout, retries=False)
        pool.ConnectionCls = deadline.connection_class(HTTPConnection)
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"
    # urllib3 is used directly (not requests) so HTTP(S)_PROXY from the
    # environment can't route the fetch around the address check.
    resp = pool.urlopen(
        "GET",
        path,
        headers={"Host": parsed.netloc, "User-Agent": "airflow-k8s-operator"},
        redirect=False,
        retries=False,
        preload_content=False,
        assert_same_host=False,
    )
    return resp, pool


def _fetch_url(url: str) -> bytes:
    too_slow = kopf.TemporaryError(
        f"Fetching {_redact(url)} took longer than {_URL_DEADLINE}s", delay=60
    )
    with _Deadline(_URL_DEADLINE) as deadline:
        try:
            data = _download(url, deadline)
        except (urllib3.exceptions.HTTPError, OSError) as e:
            if deadline.expired:
                raise too_slow from e
            raise
        # Without a Content-Length, a cut connection looks like the end.
        if deadline.expired:
            raise too_slow
        return data


def _download(url: str, deadline: _Deadline) -> bytes:
    # Redirects are followed manually so every hop passes the address check.
    for _ in range(_URL_MAX_REDIRECTS + 1):
        resp, pool = _open(url, deadline)
        try:
            if resp.status in _REDIRECT_STATUSES:
                location = resp.headers.get("location")
                if not location:
                    raise kopf.PermanentError(
                        f"spec.source.url redirect without a Location: {_redact(url)}"
                    )
                url = urllib.parse.urljoin(url, location)
                continue
            if resp.status >= 400:
                raise kopf.TemporaryError(
                    f"Fetching {_redact(url)} failed: HTTP {resp.status}", delay=60
                )
            data = bytearray()
            for chunk in resp.stream(64 * 1024):
                data += chunk
                if len(data) > MAX_OBJECT_BYTES:
                    raise kopf.PermanentError(
                        f"spec.source.url content exceeds {MAX_OBJECT_BYTES} bytes"
                    )
            return bytes(data)
        finally:
            resp.release_conn()
            pool.close()
    raise kopf.PermanentError(
        f"spec.source.url: too many redirects fetching {_redact(url)}"
    )


def _resolve_source(source, namespace, logger) -> bytes:
    if source.code is not None:
        return source.code.encode("utf-8")
    if source.configMapRef is not None:
        return get_config_map_value(
            source.configMapRef.name, source.configMapRef.key, namespace, logger
        )
    if source.url is not None:
        data = _fetch_url(source.url.url)
        digest = hashlib.sha256(data).hexdigest()
        if digest != source.url.sha256.lower():
            raise kopf.PermanentError(
                f"Downloaded content sha256 {digest} does not match "
                f"spec.source.url.sha256 {source.url.sha256}"
            )
        return data
    if source.objectRef is not None:
        uri = source.objectRef.uri
        # objectRef reads with the operator's cloud credentials, so only
        # prefixes the operator admin allowed are reachable (confused deputy).
        if not source_allowed(uri):
            raise kopf.PermanentError(
                f"spec.source.objectRef {uri} is not under an allowed source "
                f"prefix (operator AIRFLOW_DAGS_SOURCE_PREFIXES)"
            )
        try:
            data = read_object(uri)
        except ObjectTooLarge as e:
            raise kopf.PermanentError(str(e)) from e
        if data is None:
            raise kopf.TemporaryError(f"Source object {uri} not found", delay=30)
        return data
    raise kopf.PermanentError(
        "spec.source must set one of code, configMapRef, url, or objectRef"
    )


def _syntax_check_memory() -> int:
    for path in _CGROUP_MEMORY_LIMITS:
        try:
            limit = int(pathlib.Path(path).read_text())
        except (OSError, ValueError):
            continue  # not this cgroup version, or "max"
        # cgroup v1 reports a huge number when there is no limit.
        return min(limit // 2, 1 << 40) if limit < 1 << 50 else _SYNTAX_CHECK_MEMORY
    return _SYNTAX_CHECK_MEMORY


def _check_syntax(data: bytes, filename: str):
    with _syntax_check_lock:
        try:
            result = subprocess.run(
                [
                    *(sys.executable, "-I", "-S", "-c", _SYNTAX_CHECK),
                    *(filename, str(_syntax_check_memory())),
                ],
                input=data,
                capture_output=True,
                timeout=_SYNTAX_CHECK_TIMEOUT,
            )
        except subprocess.TimeoutExpired as e:
            raise kopf.PermanentError(
                f"spec.source could not be checked within {_SYNTAX_CHECK_TIMEOUT}s"
            ) from e
    if result.returncode:
        # No message when a signal killed it, e.g. for its memory use.
        detail = result.stderr.decode(errors="replace").strip()[-500:]
        if not detail or detail == _TOO_LARGE:
            raise kopf.PermanentError(
                f"spec.source {_TOO_LARGE}; raise the operator's memory limit, which "
                f"the check may use half of"
            )
        raise kopf.PermanentError(f"spec.source is not valid Python: {detail}")


def _prepare(data: bytes, dag_id: str, marker: str) -> tuple[str, bytes]:
    """Validate the source and embed the ownership marker.

    A zip archive gets the marker as its archive comment (does not affect
    parsing); a .py file gets it as a first-line comment. Both embeddings are
    deterministic so unchanged sources compare equal to the stored object.
    """
    if len(data) > MAX_OBJECT_BYTES:
        raise kopf.PermanentError(f"spec.source exceeds {MAX_OBJECT_BYTES} bytes")
    if data[:4] == _ZIP_MAGIC:
        buf = io.BytesIO(data)
        try:
            # Append mode would add an empty archive to data that isn't one.
            zipfile.ZipFile(buf).close()
            with zipfile.ZipFile(buf, "a") as zf:
                zf.comment = marker.encode("utf-8")
        except zipfile.BadZipFile as e:
            raise kopf.PermanentError(f"spec.source is not a valid zip archive: {e}")
        return f"{dag_id}.zip", buf.getvalue()
    try:
        # -sig: a byte order mark is only valid at the very start of a file, where
        # the ownership marker goes.
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError as e:
        raise kopf.PermanentError(f"spec.source is not valid Python: {e}")
    _check_syntax(text.encode("utf-8"), f"{dag_id}.py")
    return f"{dag_id}.py", f"# {marker}\n{text}".encode("utf-8")


def _owned(existing: bytes, marker: str) -> bool:
    if existing[:4] == _ZIP_MAGIC:
        try:
            comment = zipfile.ZipFile(io.BytesIO(existing)).comment
        except zipfile.BadZipFile:
            return False
        return comment.decode("utf-8", errors="replace") == marker
    first_line = existing.split(b"\n", 1)[0].decode("utf-8", errors="replace")
    return first_line == f"# {marker}"


def _read_existing(backend, filename):
    # A file too large to be one we wrote is not ours; don't load it.
    try:
        return backend.read(filename)
    except ObjectTooLarge:
        return b""


def _validate_dag_id(dag_id: str):
    if not _SAFE_DAG_ID.fullmatch(dag_id):
        raise kopf.PermanentError(
            f"dag_id '{dag_id}' is not a safe file name for DAG upload; "
            f"allowed: letters, digits, underscore, dash, dot (no leading dot), "
            f"at most 250 characters"
        )


class _SpecChanged(Exception):
    """The spec was edited while its source was being fetched."""


def _deliver(namespace, name, dag_id, parsed, logger, meta=None, spec=None):
    backend = get_backend()
    if backend is None:
        raise kopf.PermanentError(
            "spec.source is set but DAG upload is not configured on the "
            "operator (AIRFLOW_DAGS_URI is unset)"
        )
    _validate_dag_id(dag_id)
    marker = _marker(namespace, name)
    data = _resolve_source(parsed.source, namespace, logger)
    filename, desired = _prepare(data, dag_id, marker)
    existing = _read_existing(backend, filename)
    if existing == desired:
        return filename
    if existing is not None and not _owned(existing, marker):
        raise kopf.PermanentError(
            f"{filename} already exists in the DAGs folder and is not managed "
            f"by this resource; refusing to overwrite"
        )
    if is_deleting(meta):
        raise kopf.PermanentError("The resource is being deleted; not uploading")
    if spec is not None and DagSpec.model_validate(spec) != parsed:
        raise _SpecChanged
    logger.info(f"Uploading DAG source to {filename}")
    backend.write(filename, desired)
    # The source format may have flipped (.py <-> .zip); drop the stale
    # counterpart if this resource owns it.
    _delete_owned_files(
        backend, dag_id, marker, logger, only=_other_filename(dag_id, filename)
    )
    return filename


def _other_filename(dag_id: str, filename: str) -> str:
    return f"{dag_id}.py" if filename.endswith(".zip") else f"{dag_id}.zip"


def _delete_owned_files(backend, dag_id, marker, logger, only=None, quiet=False):
    for filename in [only] if only else [f"{dag_id}.py", f"{dag_id}.zip"]:
        existing = _read_existing(backend, filename)
        if existing is None:
            continue
        if not _owned(existing, marker):
            if not quiet:
                logger.warning(
                    f"{filename} in the DAGs folder is not managed by this "
                    f"resource; leaving it in place"
                )
            continue
        logger.info(f"Deleting {filename} from the DAGs folder")
        backend.delete(filename)


def _get_dag(dag_id: str) -> dict:
    try:
        resp = dags_api.get_dag(dag_id=dag_id, _preload_content=False)
    except NotFoundException as e:
        raise kopf.TemporaryError(
            f"DAG {dag_id} not found in Airflow; waiting for it to be parsed",
            delay=30,
        ) from e
    return json.loads(resp.data)


def _fileloc(dag_id: str) -> str:
    """The file Airflow parsed the DAG from."""
    return _get_dag(dag_id).get("fileloc") or ""


def _defined_by(fileloc: str, filename: str) -> bool:
    # A packaged DAG's fileloc is the zip path plus the module inside it.
    path = pathlib.PurePosixPath(fileloc)
    folder = os.getenv("AIRFLOW_DAGS_FOLDER")
    if folder:
        return path.is_relative_to(pathlib.PurePosixPath(folder) / filename)
    return filename in path.parts


def _require_own_file(dag_id: str, filename: str):
    """Refuse to manage a DAG that Airflow loaded from some other file.

    A delivered file is named after spec.dagId, but its code can define any
    dag_id, and a resource could point spec.dagId at someone else's DAG while
    shipping a dummy file. Only the DAG that comes from this resource's own
    file is its to pause or delete.
    """
    fileloc = _fileloc(dag_id)
    if not _defined_by(fileloc, filename):
        raise kopf.PermanentError(
            f"DAG {dag_id} is loaded from {pathlib.PurePosixPath(fileloc).name or 'an unknown file'}, "
            f"not from {filename} delivered by this resource; refusing to manage it"
        )


def _pause_changed(old, new) -> bool:
    """Whether this update changed spec.isPaused. Timers get no old and new."""
    if not old or not new:
        return False
    return old.get("spec", {}).get("isPaused") != new.get("spec", {}).get("isPaused")


def _paused_state(dag_id, parsed, pause_changed, logger) -> dict | None:
    """The DAG fields to patch for spec.isPaused and spec.drain, or None to leave
    the DAG as it is.

    Since Airflow 3.4 a DAG can also be draining: it finishes its runs and then
    pauses. Until then is_paused is false, and setting is_paused ends the drain.
    """
    if parsed.is_paused and not parsed.drain:
        return {"is_paused": True}
    if not parsed.is_paused and (pause_changed or not IS_API_V2):
        return {"is_paused": False}
    # Missing before Airflow 3.4.
    state = _get_dag(dag_id).get("scheduling_state") if IS_API_V2 else None
    if not parsed.is_paused:
        if state == "draining":
            logger.info(f"DAG {dag_id} is draining; leaving it until it has paused")
            return None
        return {"is_paused": False}
    if state is None:
        raise kopf.PermanentError("spec.drain requires Airflow 3.4 or later")
    return {"scheduling_state": "draining"} if state == "active" else None


def _patch_dag(
    name,
    spec,
    namespace,
    logger,
    patch,
    status=None,
    meta=None,
    pause_changed=False,
):
    # DAGs cannot be created via the API (they come from DAG files). With
    # spec.source the operator delivers the file to the DAGs folder first;
    # either way the DAG record is adopted by patching its paused state. A
    # missing DAG means the file has not been parsed yet (or was removed) --
    # retry until it shows up.
    parsed = DagSpec.model_validate(spec)
    dag_id = parsed.dag_id or name
    if parsed.source is not None:
        try:
            filename = _deliver(namespace, name, dag_id, parsed, logger, meta, spec)
        except _SpecChanged:
            # kopf keeps a timer's spec up to date while it runs. Uploading what
            # it fetched would undo the update that ran in the meantime.
            logger.info(f"DAG {name} changed while its source was fetched; retrying")
            return _patch_dag(
                name, spec, namespace, logger, patch, status, meta, pause_changed
            )
        previous = (status or {}).get(DELIVERED_KEY)
        if previous and previous != dag_id:
            _delete_owned_files(
                get_backend(), previous, _marker(namespace, name), logger, quiet=True
            )
        patch.status[DELIVERED_KEY] = dag_id
        _require_own_file(dag_id, filename)
    elif not adoption_allowed(namespace):
        # Without a source every Dag resource adopts an existing DAG.
        raise adoption_denied("Dag", name, namespace)
    fields = _paused_state(dag_id, parsed, pause_changed, logger)
    if fields is None:
        return
    try:
        dags_api.patch_dag(
            dag_id=dag_id,
            dag=DAG(**fields),
            update_mask=list(fields),
            _preload_content=False,
        )
    except NotFoundException as e:
        raise kopf.TemporaryError(
            f"DAG {dag_id} not found in Airflow; waiting for it to be parsed",
            delay=30,
        ) from e


def _may_delete_record(backend, dag_id, namespace, name) -> bool:
    """Whether deleting this resource may delete the DAG's Airflow record:
    the DAG comes from a file this resource delivered, or (with no such file)
    the namespace may adopt existing DAGs."""
    if backend is not None and _SAFE_DAG_ID.fullmatch(dag_id):
        marker = _marker(namespace, name)
        owned = [
            f
            for f in (f"{dag_id}.py", f"{dag_id}.zip")
            if (data := _read_existing(backend, f)) and _owned(data, marker)
        ]
        if owned:
            try:
                fileloc = _fileloc(dag_id)
            except kopf.TemporaryError:
                return False
            return any(_defined_by(fileloc, f) for f in owned)
    return adoption_allowed(namespace)


@kopf.on.create("airflow.drfaust92", "v1beta1", "dags")
def create_dag(spec, name, namespace, logger, patch, status=None, meta=None, **kwargs):
    logger.info(f"Adopting Airflow DAG: {name}")
    with track("dag", "create", logger, patch=patch):
        _patch_dag(name, spec, namespace, logger, patch, status, meta)
    set_managed("dag", kwargs.get("uid"), True)
    return {"message": f"DAG {name} adopted successfully."}


@kopf.on.resume("airflow.drfaust92", "v1beta1", "dags")
@kopf.on.update("airflow.drfaust92", "v1beta1", "dags")
@kopf.on.timer(
    "airflow.drfaust92",
    "v1beta1",
    "dags",
    interval=OPERATOR_RECONCILE_INTERVAL,
    initial_delay=OPERATOR_RECONCILE_INTERVAL_DELAY,
)
def reconcile_dag(
    spec,
    name,
    namespace,
    logger,
    patch,
    status=None,
    meta=None,
    old=None,
    new=None,
    **kwargs,
):
    logger.info(f"Reconciling Airflow DAG: {name}")
    with track("dag", "update", logger, patch=patch):
        _patch_dag(
            name,
            spec,
            namespace,
            logger,
            patch,
            status,
            meta,
            _pause_changed(old, new),
        )
    set_managed("dag", kwargs.get("uid"), True)
    return {"message": f"DAG {name} reconciled successfully."}


@kopf.on.delete("airflow.drfaust92", "v1beta1", "dags", retries=DELETE_MAX_RETRIES)
def delete_dag(
    spec, name, namespace, logger, retry=0, status=None, patch=None, **kwargs
):
    # retries caps how long a failing delete blocks: after DELETE_MAX_RETRIES
    # attempts kopf gives up and releases the finalizer instead of wedging the
    # resource forever. The final attempt emits a Warning event + metric.
    #
    # Files this resource delivered are always removed: the operator put them
    # there, and leaving them would keep a DAG running that nothing manages.
    # Ownership markers keep hand-managed files safe. This also cleans up when
    # spec.source was removed before the delete.
    #
    # The DAG record is a separate matter. Deleting it only wipes the run
    # history (and the DAG reappears if a file still defines it), so keep it
    # unless spec.deleteDag asks otherwise.
    #
    # Returns nothing: with a result to store, kopf skips its re-check of a
    # resource whose timer is still running, and it stays in Terminating.
    logger.info(f"Deleting Airflow DAG resource: {name}")
    with track(
        "dag",
        "delete",
        logger,
        delay=10,
        retry=retry,
        max_retries=DELETE_MAX_RETRIES,
        body=kwargs.get("body"),
    ):
        parsed = DagSpec.model_validate(spec)
        dag_id = parsed.dag_id or name
        backend = get_backend()
        # Decide before the files go: whether the DAG record is this
        # resource's depends on which file Airflow loaded it from.
        status = status or {}
        may_delete_record = parsed.delete_dag and (
            status.get(DELETE_RECORD_KEY) == dag_id
            or _may_delete_record(backend, dag_id, namespace, name)
        )
        if backend is None and status.get(DELIVERED_KEY):
            message = (
                f"DAG upload is turned off, so the file uploaded for DAG "
                f"{status[DELIVERED_KEY]} stays in the DAGs folder"
            )
            logger.warning(message)
            warn(kwargs.get("body"), "FileLeftBehind", message)
        for delivered in {dag_id, status.get(DELIVERED_KEY) or dag_id}:
            if backend is not None and _SAFE_DAG_ID.fullmatch(delivered):
                _delete_owned_files(
                    backend,
                    delivered,
                    _marker(namespace, name),
                    logger,
                    quiet=parsed.source is None or delivered != dag_id,
                )
        if may_delete_record:
            try:
                dags_api.delete_dag(dag_id=dag_id, _preload_content=False)
            except NotFoundException:
                logger.info(f"DAG {name} already absent in Airflow")
            except Exception:
                if patch is not None:
                    patch.status[DELETE_RECORD_KEY] = dag_id
                raise
        else:
            logger.info(f"Leaving DAG {name} in Airflow")
        set_managed("dag", kwargs.get("uid"), False)
