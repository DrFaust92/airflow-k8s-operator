"""Which Airflow object a resource owns, and how it comes to own it.

The create handler's result, which kopf stores under ``status.<handler id>``, is
the ownership record: the object's name in Airflow, and whether the resource
created it or adopted it. Records written by older releases hold only a message.
"""

import collections
import dataclasses
import re
import threading
from collections.abc import Callable
from typing import Any

import kopf
import urllib3.exceptions
from airflow_client.client.exceptions import ApiException, NotFoundException

from config.reconcile import adopt_conflict, adoption_allowed, adoption_denied

# status key naming an object whose create request got no usable answer. The name
# was free just before, so if the object exists on the retry, that request made it.
UNCONFIRMED_KEY = "unconfirmedCreate"

_LEGACY_MESSAGE = re.compile(r"(?:Role|User) (.+) created successfully\.")

# One lock per object: Airflow 2's POST /variables overwrites instead of
# answering 409, so two resources with one name must not both find it free.
_locks: dict = collections.defaultdict(threading.Lock)


def is_deleting(meta) -> bool:
    """Whether the resource is being deleted. kopf keeps a timer's ``meta`` up to
    date while the handler runs, so this also sees a delete that came later."""
    return bool((meta or {}).get("deletionTimestamp"))


def _outcome_unknown(exc: Exception) -> bool:
    """Whether Airflow may have carried out the request that raised ``exc``."""
    if isinstance(exc, ApiException):
        return (exc.status or 0) >= 500
    if isinstance(exc, urllib3.exceptions.MaxRetryError):
        exc = exc.reason
    return isinstance(exc, urllib3.exceptions.HTTPError) and not isinstance(
        exc,
        (
            urllib3.exceptions.NewConnectionError,
            urllib3.exceptions.ConnectTimeoutError,
        ),
    )


@dataclasses.dataclass
class Ownership:
    """One resource's claim on the Airflow object called ``name``."""

    kind: str
    name: str
    handler: str
    adopt: bool
    namespace: str
    status: Any
    logger: Any
    patch: Any = None
    # False where the operator admin excluded this kind from the namespace.
    kind_allowed: bool = True

    def __post_init__(self):
        self.status = self.status or {}
        record = self.status.get(self.handler)
        self.exists = bool(record)
        record = record if isinstance(record, dict) else {}
        legacy = _LEGACY_MESSAGE.fullmatch(record.get("message") or "")
        self._name = record.get("name") or (legacy and legacy[1]) or self.name
        self._adopted = bool(record.get("adopted"))

    def create(self, get: Callable, post: Callable, update: Callable) -> dict[str, Any]:
        """Create or adopt the object and return the ownership record."""
        if self.adopt and not adoption_allowed(self.namespace):
            raise adoption_denied(self.kind, self.name, self.namespace)
        unconfirmed = self.status.get(UNCONFIRMED_KEY) == self.name
        with _locks[self.kind, self.name]:
            adopted = self._create(get, post, update, unconfirmed)
        if UNCONFIRMED_KEY in self.status:
            self.patch.status[UNCONFIRMED_KEY] = None
        return {
            "message": f"{self.kind} {self.name} created successfully.",
            "name": self.name,
            "adopted": adopted,
        }

    def _create(self, get, post, update, unconfirmed) -> bool:
        try:
            get()
        except NotFoundException:
            pass
        else:
            if unconfirmed:
                self.logger.info(
                    f"{self.kind} {self.name} was created by an earlier attempt"
                )
            elif not self.adopt:
                raise adopt_conflict(self.kind, self.name)
            else:
                self.logger.info(
                    f"{self.kind} {self.name} already exists in Airflow; adopting"
                )
            update()
            return not unconfirmed
        try:
            post()
        except ApiException as e:
            if e.status != 409:
                self._note_unconfirmed(e)
                raise
            # Taken since the check above, or the conflict is about another value.
            try:
                get()
            except NotFoundException:
                raise kopf.PermanentError(
                    f"Airflow refused to create {self.kind} {self.name} because "
                    f"another object already uses one of its values, such as a "
                    f"user's email"
                ) from e
            if not self.adopt:
                raise adopt_conflict(self.kind, self.name) from e
            update()
            return True
        except Exception as e:
            self._note_unconfirmed(e)
            raise
        return False

    def _note_unconfirmed(self, exc):
        if _outcome_unknown(exc):
            self.patch.status[UNCONFIRMED_KEY] = self.name

    def check(self):
        """Raise unless the recorded object may still be changed."""
        if self._name != self.name:
            raise kopf.PermanentError(
                f"{self.kind} {self._name} can't be renamed to {self.name}; restore "
                f"the name, or delete this resource and create a new one"
            )
        if self._adopted and not self.adopt:
            raise adopt_conflict(self.kind, self.name)
        if self._adopted and not adoption_allowed(self.namespace):
            raise adoption_denied(self.kind, self.name, self.namespace)

    @property
    def created(self) -> bool:
        """Whether this resource made the object, so its spec describes all of
        it. An adopted object can have values that no spec mentions."""
        return self.exists and not self._adopted

    def deletable_name(self) -> str | None:
        """The object to delete with the resource, or None to leave it."""
        if not self.exists:
            # A create that got no answer may still have made the object.
            return self.status.get(UNCONFIRMED_KEY)
        if self._adopted and not (
            self.adopt and self.kind_allowed and adoption_allowed(self.namespace)
        ):
            return None
        return self._name


def should_create(ownership: Ownership, reason) -> bool:
    """Whether an update or restart should make a first create that never
    succeeded. While kopf still retries the create handler, the reason is
    "create"; timers have none."""
    return not ownership.exists and reason in ("update", "resume")
