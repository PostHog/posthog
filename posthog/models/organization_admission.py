import time
import uuid
import threading
import contextlib
from collections.abc import Callable
from enum import StrEnum
from typing import TypeVar

from django.conf import settings
from django.db import DatabaseError, connections, transaction

from posthog.dataclasses import frozen
from posthog.models.organization import Organization

REFRESH_INTERVAL_SECONDS = 30.0
READ_TIMEOUT_MILLISECONDS = 5_000
CONNECT_TIMEOUT_SECONDS = 3
READ_DEADLINE_SECONDS = 15.0
MAX_STUCK_READS = 2
RELOAD_THREAD_NAME = "organization-admission-reload"

_Read = TypeVar("_Read")


class Admission(StrEnum):
    ADMITTED = "admitted"
    DEACTIVATED = "deactivated"
    UNRESOLVED = "unresolved"


@frozen
class _DeactivatedTenants:
    organization_ids: frozenset[uuid.UUID]
    team_ids: frozenset[int]
    loaded_at: float


class AdmissionUnavailable(Exception):
    pass


class OrganizationAdmission:
    def __init__(
        self,
        clock: Callable[[], float] = time.monotonic,
        primary: str = "default",
        replica: str = "replica",
        refresh_interval: float = REFRESH_INTERVAL_SECONDS,
        read_deadline: float = READ_DEADLINE_SECONDS,
    ) -> None:
        self._clock = clock
        self._primary = primary
        self._replica = replica
        self._refresh_interval = refresh_interval
        self._read_deadline = read_deadline
        self._deactivated: _DeactivatedTenants | None = None
        self._swap_lock = threading.Lock()
        self._reloader: threading.Thread | None = None
        self._reloader_lock = threading.Lock()
        self._stop = threading.Event()

    def check(self, *, team_id: int | None = None, organization_id: uuid.UUID | str | None = None) -> Admission:
        parsed_organization_id = _parse_uuid(organization_id)
        if not team_id and not parsed_organization_id:
            return Admission.UNRESOLVED
        deactivated = self._deactivated
        if deactivated is None or self._clock() - deactivated.loaded_at >= 2 * self._refresh_interval:
            raise AdmissionUnavailable()
        if team_id:
            return Admission.DEACTIVATED if team_id in deactivated.team_ids else Admission.ADMITTED
        return Admission.DEACTIVATED if parsed_organization_id in deactivated.organization_ids else Admission.ADMITTED

    def refresh(self, *, from_primary: bool = True) -> None:
        loaded_at = self._clock()
        organization_ids, team_ids = self._read(_load_deactivated, from_primary)
        with self._swap_lock:
            if self._deactivated is None or loaded_at >= self._deactivated.loaded_at:
                self._deactivated = _DeactivatedTenants(
                    organization_ids=organization_ids, team_ids=team_ids, loaded_at=loaded_at
                )

    def start_reloading(self, on_reload: Callable[[Exception | None], None]) -> None:
        with self._reloader_lock:
            if self._reloader is not None and self._reloader.is_alive():
                return
            self._stop.clear()
            self._reloader = threading.Thread(
                target=self._reload_forever, args=(on_reload,), name=f"{RELOAD_THREAD_NAME}-schedule", daemon=True
            )
            self._reloader.start()

    def stop_reloading(self) -> None:
        with self._reloader_lock:
            self._stop.set()
            if self._reloader is not None:
                self._reloader.join()
            self._reloader = None

    def _reload_forever(self, on_reload: Callable[[Exception | None], None]) -> None:
        stuck: list[threading.Thread] = []
        while not self._stop.is_set():
            stuck = [reader for reader in stuck if reader.is_alive()]
            if len(stuck) < MAX_STUCK_READS:
                outcome: list[Exception | None] = []
                reader = threading.Thread(
                    target=self._reload_once, args=(outcome, not stuck), name=RELOAD_THREAD_NAME, daemon=True
                )
                reader.start()
                reader.join(self._read_deadline)
                if reader.is_alive():
                    stuck.append(reader)
                    outcome.append(TimeoutError("the reload read passed its deadline"))
                with contextlib.suppress(Exception):
                    on_reload(outcome[0])
            self._stop.wait(self._refresh_interval)

    def _reload_once(self, outcome: list[Exception | None], from_primary: bool) -> None:
        try:
            self.refresh(from_primary=from_primary)
            outcome.append(None)
        except Exception as error:
            outcome.append(error)
        finally:
            connections.close_all()

    def _read(self, query: Callable[[str], _Read], from_primary: bool) -> _Read:
        if from_primary:
            try:
                return query(self._primary)
            except DatabaseError:
                if self._replica not in settings.DATABASES:
                    raise
        elif self._replica not in settings.DATABASES:
            raise DatabaseError("the primary read is stuck and no replica is configured")
        return query(self._replica)


def _load_deactivated(database: str) -> tuple[frozenset[uuid.UUID], frozenset[int]]:
    _bound_connect(database)
    with transaction.atomic(using=database):
        with connections[database].cursor() as cursor:
            cursor.execute("SELECT set_config('statement_timeout', %s, true)", [str(READ_TIMEOUT_MILLISECONDS)])
        rows = list(Organization.objects.using(database).filter(is_active=False).values_list("id", "team__id"))
    organization_ids = frozenset(organization_id for organization_id, _ in rows)
    team_ids = frozenset(team_id for _, team_id in rows if team_id is not None)
    return organization_ids, team_ids


def _bound_connect(database: str) -> None:
    connection = connections[database]
    options = connection.settings_dict.get("OPTIONS", {})
    if "connect_timeout" not in options:
        connection.settings_dict = {
            **connection.settings_dict,
            "OPTIONS": {**options, "connect_timeout": CONNECT_TIMEOUT_SECONDS},
        }


def _parse_uuid(value: uuid.UUID | str | None) -> uuid.UUID | None:
    if value is None or isinstance(value, uuid.UUID):
        return value
    try:
        return uuid.UUID(value)
    except ValueError:
        return None


ORGANIZATION_ADMISSION = OrganizationAdmission()
