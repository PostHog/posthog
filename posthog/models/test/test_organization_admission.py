import uuid
import socket
import threading
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from functools import partial

import pytest

from django.conf import settings as django_settings
from django.db import OperationalError, connections
from django.db.backends.signals import connection_created

from posthog.models import Organization, Team, organization_admission
from posthog.models.organization_admission import (
    MAX_STUCK_READS_PER_DATABASE,
    RELOAD_THREAD_NAME,
    Admission,
    AdmissionUnavailable,
    OrganizationAdmission,
)
from posthog.test.waiting import wait_until

REPLICA = "admission_test_replica"


class FakeClock:
    def __init__(self) -> None:
        self.now = 1_000.0

    def __call__(self) -> float:
        return self.now


class PrimaryFault:
    def __init__(self, failures: int) -> None:
        self.failures = failures

    def __call__(self, execute, sql, params, many, context):
        if self.failures > 0:
            self.failures -= 1
            raise OperationalError("primary is down")
        return execute(sql, params, many, context)


class StuckRead:
    def __init__(self) -> None:
        self.cancelled = False

    def __call__(self, execute, sql, params, many, context):
        if 'FROM "posthog_organization"' not in sql:
            return execute(sql, params, many, context)
        try:
            return execute("SELECT pg_sleep(10)", None, many, context)
        except OperationalError as error:
            self.cancelled = "statement timeout" in str(error)
            raise


def _team_in_organization(is_active: bool | None) -> Team:
    organization = Organization.objects.create(name="Admission test org", is_active=is_active)
    return Team.objects.create(organization=organization, name="Admission test team")


def _loaded(clock: FakeClock | None = None, **kwargs) -> OrganizationAdmission:
    admission = OrganizationAdmission(clock=clock or FakeClock(), **kwargs)
    admission.refresh()
    return admission


@pytest.fixture(scope="module")
def silent_port() -> Iterator[int]:
    silent = socket.socket()
    silent.bind(("127.0.0.1", 0))
    silent.listen()
    yield silent.getsockname()[1]
    silent.close()


@pytest.fixture(scope="module", autouse=True)
def replica_alias(django_db_setup) -> Iterator[None]:
    default = connections.settings["default"]
    mirror = {**default, "TEST": {**default.get("TEST", {}), "MIRROR": "default"}}
    with pytest.MonkeyPatch.context() as patch:
        patch.setitem(connections.settings, REPLICA, mirror)
        patch.setitem(django_settings.DATABASES, REPLICA, mirror)
        yield
        connections[REPLICA].close()


@pytest.mark.django_db
@pytest.mark.parametrize(
    "is_active,expected",
    [
        (True, Admission.ADMITTED),
        (None, Admission.ADMITTED),
        (False, Admission.DEACTIVATED),
    ],
)
def test_admission_by_team_and_organization(is_active: bool | None, expected: Admission) -> None:
    team = _team_in_organization(is_active)
    admission = _loaded()

    assert admission.check(team_id=team.id) == expected
    assert admission.check(organization_id=team.organization_id) == expected
    assert admission.check(organization_id=str(team.organization_id)) == expected


@pytest.mark.django_db
def test_a_deactivated_organization_without_teams_is_deactivated() -> None:
    organization = Organization.objects.create(name="Admission test org", is_active=False)

    assert _loaded().check(organization_id=organization.id) == Admission.DEACTIVATED


@pytest.mark.django_db
@pytest.mark.parametrize(
    "tenant,expected",
    [
        ({}, Admission.UNRESOLVED),
        ({"team_id": 0}, Admission.UNRESOLVED),
        ({"organization_id": "not-a-uuid"}, Admission.UNRESOLVED),
        ({"team_id": 987_654_321}, Admission.ADMITTED),
        ({"organization_id": uuid.uuid4()}, Admission.ADMITTED),
    ],
)
def test_tenant_outside_the_deactivated_set(tenant: dict, expected: Admission) -> None:
    _team_in_organization(is_active=False)

    assert _loaded().check(**tenant) == expected


@pytest.mark.django_db
def test_deactivation_takes_effect_at_the_next_refresh() -> None:
    team = _team_in_organization(is_active=True)
    admission = _loaded()

    Organization.objects.filter(id=team.organization_id).update(is_active=False)
    assert admission.check(team_id=team.id) == Admission.ADMITTED

    admission.refresh()
    assert admission.check(team_id=team.id) == Admission.DEACTIVATED


@pytest.mark.django_db
def test_a_set_older_than_two_refreshes_is_unavailable() -> None:
    team = _team_in_organization(is_active=False)
    clock = FakeClock()
    admission = _loaded(clock)

    clock.now += 59
    assert admission.check(team_id=team.id) == Admission.DEACTIVATED
    clock.now += 1
    with pytest.raises(AdmissionUnavailable):
        admission.check(team_id=team.id)


@pytest.mark.django_db
def test_a_failed_refresh_keeps_the_last_set_until_it_expires() -> None:
    team = _team_in_organization(is_active=False)
    clock = FakeClock()
    admission = _loaded(clock, replica="default")

    clock.now += 30
    with connections["default"].execute_wrapper(PrimaryFault(failures=100)):
        with pytest.raises(OperationalError):
            admission.refresh()
    assert admission.check(team_id=team.id) == Admission.DEACTIVATED

    clock.now += 30
    with pytest.raises(AdmissionUnavailable):
        admission.check(team_id=team.id)


def test_an_unloaded_set_is_unavailable() -> None:
    with pytest.raises(AdmissionUnavailable):
        OrganizationAdmission(clock=FakeClock()).check(team_id=1)


@pytest.mark.django_db(transaction=True, databases=["default", REPLICA])
def test_reads_the_replica_when_the_primary_fails() -> None:
    team = _team_in_organization(is_active=False)

    with connections["default"].execute_wrapper(PrimaryFault(failures=100)):
        assert _loaded(replica=REPLICA).check(team_id=team.id) == Admission.DEACTIVATED


@pytest.mark.django_db(transaction=True, databases=["default", REPLICA])
def test_a_stuck_primary_read_times_out_and_reads_the_replica(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(organization_admission, "READ_TIMEOUT_MILLISECONDS", 200)
    team = _team_in_organization(is_active=False)

    stuck = StuckRead()
    with connections["default"].execute_wrapper(stuck):
        admission = _loaded(replica=REPLICA)

    assert stuck.cancelled
    assert admission.check(team_id=team.id) == Admission.DEACTIVATED


@pytest.mark.django_db
def test_a_primary_that_never_answers_the_connection_times_out(
    monkeypatch: pytest.MonkeyPatch, silent_port: int
) -> None:
    monkeypatch.setattr(organization_admission, "CONNECT_TIMEOUT_SECONDS", 1)
    admission = OrganizationAdmission(clock=FakeClock(), replica="absent")
    errors: list[Exception] = []

    def refresh() -> None:
        connection = connections["default"]
        connection.settings_dict = {**connection.settings_dict, "HOST": "127.0.0.1", "PORT": silent_port}
        try:
            admission.refresh()
        except OperationalError as error:
            errors.append(error)
        finally:
            connections.close_all()

    reload = threading.Thread(target=refresh, daemon=True)
    reload.start()
    reload.join(timeout=10)

    assert not reload.is_alive()
    assert len(errors) == 1


class HeldReads:
    def __init__(self, *aliases: str, only_the_first: bool = False) -> None:
        self.aliases = aliases
        self.only_the_first = only_the_first
        self.started: Counter[str] = Counter()
        self.released = threading.Event()
        self._lock = threading.Lock()

    def on_connection(self, sender, connection, **kwargs) -> None:
        if connection.alias in self.aliases and threading.current_thread().name == RELOAD_THREAD_NAME:
            connection.execute_wrappers.append(partial(self._hold, connection.alias))

    def _hold(self, alias, execute, sql, params, many, context):
        if 'FROM "posthog_organization"' in sql:
            with self._lock:
                self.started[alias] += 1
                first = self.started[alias] == 1
            if first or not self.only_the_first:
                self.released.wait()
        return execute(sql, params, many, context)


@contextmanager
def _reloading(held: HeldReads) -> Iterator[tuple[OrganizationAdmission, list[Exception | None]]]:
    admission = OrganizationAdmission(clock=FakeClock(), replica=REPLICA, refresh_interval=0.05, read_deadline=2.0)
    outcomes: list[Exception | None] = []
    connection_created.connect(held.on_connection, weak=False)
    try:
        admission.start_reloading(outcomes.append)
        yield admission, outcomes
    finally:
        held.released.set()
        admission.stop_reloading()
        connection_created.disconnect(held.on_connection)


@pytest.mark.django_db(transaction=True, databases=["default", REPLICA])
def test_a_primary_read_that_never_returns_falls_back_to_the_replica_in_the_same_reload() -> None:
    team = _team_in_organization(is_active=False)
    held = HeldReads("default")
    reloads = MAX_STUCK_READS_PER_DATABASE + 1

    with _reloading(held) as (admission, outcomes):
        wait_until(lambda: len(outcomes) >= reloads, timeout=30)
        held_primary_reads = held.started["default"]

    assert outcomes[:reloads] == [None] * reloads
    assert held_primary_reads == MAX_STUCK_READS_PER_DATABASE
    assert admission.check(team_id=team.id) == Admission.DEACTIVATED


@pytest.mark.django_db(transaction=True, databases=["default", REPLICA])
def test_a_database_that_hangs_old_reads_is_retried_on_a_new_connection() -> None:
    team = _team_in_organization(is_active=False)
    held = HeldReads("default", REPLICA, only_the_first=True)

    with _reloading(held) as (admission, outcomes):
        wait_until(lambda: None in outcomes, timeout=30)

    assert isinstance(outcomes[0], TimeoutError)
    assert admission.check(team_id=team.id) == Admission.DEACTIVATED
