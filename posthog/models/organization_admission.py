import time
import uuid
import threading
import contextlib
from collections.abc import Callable
from enum import StrEnum

from django.conf import settings
from django.db import DatabaseError, connections, transaction

from posthog.dataclasses import frozen
from posthog.models.organization import Organization

REFRESH_INTERVAL_SECONDS = 30.0
READ_TIMEOUT_MILLISECONDS = 5_000
CONNECT_TIMEOUT_SECONDS = 3
READ_DEADLINE_SECONDS = 10.0
MAX_STUCK_READS_PER_DATABASE = 3
RELOAD_THREAD_NAME = "organization-admission-reload"

_Deactivated = tuple[frozenset[uuid.UUID], frozenset[int]]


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

    def refresh(self) -> None:
        *fallible, last = self._databases()
        for database in fallible:
            loaded_at = self._clock()
            try:
                self._publish(_load_deactivated(database), loaded_at)
                return
            except DatabaseError:
                continue
        loaded_at = self._clock()
        self._publish(_load_deactivated(last), loaded_at)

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
        stuck: dict[str, list[threading.Thread]] = {}
        while not self._stop.is_set():
            started = time.monotonic()
            error = self._reload_within_deadline(stuck)
            with contextlib.suppress(Exception):
                on_reload(error)
            self._stop.wait(max(0.0, self._refresh_interval - (time.monotonic() - started)))

    def _reload_within_deadline(self, stuck: dict[str, list[threading.Thread]]) -> Exception | None:
        error: Exception = DatabaseError("every database has too many stuck reads")
        for database in self._databases():
            pending = [reader for reader in stuck.get(database, []) if reader.is_alive()]
            stuck[database] = pending
            if len(pending) >= MAX_STUCK_READS_PER_DATABASE:
                continue
            loaded_at = self._clock()
            result: list[_Deactivated | Exception] = []
            reader = threading.Thread(target=_read_into, args=(database, result), name=RELOAD_THREAD_NAME, daemon=True)
            reader.start()
            reader.join(self._read_deadline)
            if reader.is_alive():
                pending.append(reader)
                error = TimeoutError(f"the reload read from {database} passed its deadline")
                continue
            if isinstance(result[0], Exception):
                error = result[0]
                continue
            self._publish(result[0], loaded_at)
            return None
        return error

    def _databases(self) -> list[str]:
        if self._replica in settings.DATABASES:
            return [self._primary, self._replica]
        return [self._primary]

    def _publish(self, deactivated: _Deactivated, loaded_at: float) -> None:
        organization_ids, team_ids = deactivated
        with self._swap_lock:
            if self._deactivated is None or loaded_at >= self._deactivated.loaded_at:
                self._deactivated = _DeactivatedTenants(
                    organization_ids=organization_ids, team_ids=team_ids, loaded_at=loaded_at
                )


def _read_into(database: str, result: list[_Deactivated | Exception]) -> None:
    try:
        result.append(_load_deactivated(database))
    except Exception as error:
        result.append(error)
    finally:
        connections.close_all()


def _load_deactivated(database: str) -> _Deactivated:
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
