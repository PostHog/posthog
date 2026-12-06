from itertools import product
from uuid import UUID

import pytest

from django.contrib.auth.models import AnonymousUser
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from rest_framework.exceptions import PermissionDenied, ValidationError

from posthog.constants import AvailableFeature
from posthog.dataclasses import frozen
from posthog.models import FileSystem, Organization, Team, User
from posthog.models.file_system.tree import FileSystemTree
from posthog.paging import PageRequest

from products.access_control.backend.facade.testing import create_access_control
from products.notebooks.backend.facade import api as notebooks
from products.notebooks.backend.sql_v2_state import MAX_NOTEBOOK_CELLS
from products.signals.backend.models import SignalReport, SignalScoutConfig, SignalScoutRun, SignalScratchpad
from products.signals.backend.spaces import documents, logic
from products.signals.backend.spaces.contracts import (
    ContextConflict,
    InvalidSpecTransition,
    OpenSpec,
    SpecChanges,
    SpecConflict,
    SpecEvidence,
    SpecProposer,
)
from products.signals.backend.spaces.models import SignalSpace, SignalSpaceSpec, SignalSpaceSpecEvidence
from products.signals.backend.task_profiles import SCOUT
from products.tasks.backend.facade import api as tasks

pytestmark = pytest.mark.django_db


def _create_space(team, user, name):
    collection = FileSystemTree(team=team).create_folder(name, created_by=user)
    return SignalSpace.all_teams.create(team=team, collection=collection, created_by=user)


@pytest.fixture
def space(team, user):
    space = _create_space(team, user, "Checkout")
    documents.get_context(space, reader=None)
    space.refresh_from_db()
    return space


@pytest.fixture
def draft(space, team, user):
    return documents.create_spec(
        space,
        title="Receipts",
        body_markdown="# Outline",
        evidence_report_ids=[],
        report_team_id=team.pk,
        created_by=user,
    )


@pytest.mark.parametrize("acting_person", ["reader", "writer", "scout_reader", "scout_writer"])
def test_context_recovers_in_current_collection(space, team, user, acting_person):
    original = documents.get_context(space, reader=None)
    assert original.markdown == logic.CONTEXT_TEMPLATE
    assert (
        FileSystem.objects.get(team=team, type="notebook", ref=original.notebook_short_id).path
        == "Checkout/Checkout context"
    )
    notebooks.delete_notebook(team.pk, space.context_notebook_id, user_id=None)
    logic.update_space(space, team=team, user=user, name="Orders")
    actor = (
        None
        if acting_person.startswith("scout")
        else User.objects.create_and_join(team.organization, email="editor@example.com", password=None)
    )
    writing = acting_person in ("writer", "scout_writer")
    if writing:
        with pytest.raises(ContextConflict) as stale:
            documents.replace_context(space, markdown="New context", base_version=original.version, user=actor)
        recovered = documents.replace_context(
            space, markdown="New context", base_version=stale.value.current_version, user=actor
        )
    else:
        recovered = documents.get_context(space, reader=actor)
    notebook = notebooks.get_notebook(team.pk, recovered.notebook_short_id)
    assert notebook is not None
    assert notebook.created_by_id == (actor.pk if actor is not None and acting_person == "writer" else None)
    assert recovered.notebook_short_id != original.notebook_short_id
    assert recovered.version > original.version
    assert recovered.markdown == ("New context" if writing else logic.CONTEXT_TEMPLATE)
    assert (
        FileSystem.objects.get(team=team, type="notebook", ref=recovered.notebook_short_id).path
        == "Orders/Orders context"
    )
    assert documents.get_context(space, reader=None) == recovered


def test_context_version_and_utf8_limit(space, user):
    original = documents.get_context(space, reader=None)
    markdown = "é" * (documents.MAX_CONTEXT_BYTES // 2)
    current = documents.replace_context(space, markdown=markdown, base_version=original.version, user=user)
    assert (current.markdown, current.version, current.updated_by) == (markdown, original.version + 1, user)
    with pytest.raises(ContextConflict) as conflict:
        documents.replace_context(space, markdown="Stale", base_version=original.version, user=None)
    assert conflict.value.current_version == current.version
    with pytest.raises(ValidationError) as invalid:
        documents.replace_context(space, markdown=markdown + "!", base_version=current.version, user=user)
    assert "markdown" in invalid.value.detail
    assert documents.get_context(space, reader=None) == current


def test_spec_lifecycle(space, team, user, draft):
    assert draft.state == "draft"
    assert draft.proposed_by == SpecProposer(kind="person", name=user.get_full_name() or user.email)
    assert (
        FileSystem.objects.get(team=team, type="notebook", ref=draft.notebook_short_id).path
        == "Checkout/Specs/Receipts"
    )
    report = SignalReport.objects.create(team=team, title="Missing receipts")
    proposed = documents.create_spec(
        space,
        title="Delivery",
        body_markdown="First",
        proposed_by_scout="delivery-check",
        owner_id=user.pk,
        evidence_report_ids=[report.id],
        report_team_id=team.pk,
        created_by=None,
    )
    assert FileSystem.objects.filter(team=team, path="Checkout/Specs", type="folder").count() == 1
    assert proposed.state == "proposed"
    assert proposed.proposed_by == SpecProposer(kind="scout", name="delivery-check")
    assert proposed.owner == user
    assert proposed.evidence == [SpecEvidence(report_id=report.id, title=report.title, status=report.status)]
    listed = documents.list_specs(space, PageRequest(limit=1, offset=1), reader=None, report_team_id=space.team_id)
    assert listed.count == 2
    assert [(item.id, item.body_markdown) for item in listed.results] == [(draft.id, None)]
    filtered = documents.list_specs(
        space, PageRequest(limit=5), state="proposed", reader=None, report_team_id=space.team_id
    )
    assert [item.id for item in filtered.results] == [proposed.id]
    changed = documents.update_spec(
        space,
        proposed.id,
        SpecChanges(title="Dispatch", clear_owner=True, evidence_report_ids=[]),
        report_team_id=team.pk,
        user=user,
    )
    assert (changed.title, changed.body_version, changed.owner, changed.evidence_count) == (
        "Dispatch",
        proposed.body_version + 1,
        None,
        0,
    )
    assert (
        FileSystem.objects.get(team=team, type="notebook", ref=changed.notebook_short_id).path
        == "Checkout/Specs/Dispatch"
    )
    documents.delete_spec(space, proposed.id, user=None)
    assert notebooks.get_notebook(team.pk, proposed.notebook_short_id) is None
    assert not FileSystem.objects.filter(team=team, ref=proposed.notebook_short_id, type="notebook").exists()
    with pytest.raises(SignalSpaceSpec.DoesNotExist):
        documents.get_spec(space, proposed.id, reader=None, report_team_id=space.team_id)


def test_spec_version_conflict_rolls_back_patch(space, user, draft):
    current = documents.update_spec(
        space,
        draft.id,
        SpecChanges(body_markdown="New body", base_version=draft.body_version),
        report_team_id=space.team_id,
        user=user,
    )
    assert (current.body_markdown, current.body_version) == ("New body", draft.body_version + 1)
    report = SignalReport.objects.create(team_id=space.team_id)
    with pytest.raises(SpecConflict) as conflict:
        documents.update_spec(
            space,
            draft.id,
            SpecChanges(
                body_markdown="Stale",
                base_version=draft.body_version,
                title="Wrong",
                evidence_report_ids=[report.id],
                state="ready",
            ),
            report_team_id=space.team_id,
            user=user,
        )
    assert conflict.value.current_version == current.body_version
    assert documents.get_spec(space, draft.id, reader=None, report_team_id=space.team_id) == current


_ALLOWED = {
    ("proposed", "draft"),
    ("proposed", "dismissed"),
    ("draft", "ready"),
    ("draft", "dismissed"),
    ("ready", "draft"),
    ("ready", "building"),
    ("ready", "done"),
    ("building", "ready"),
    ("building", "done"),
    ("dismissed", "draft"),
}


@pytest.mark.parametrize(("initial", "requested"), product(SignalSpaceSpec.State.values, repeat=2))
def test_spec_transition(space, draft, initial, requested):
    SignalSpaceSpec.all_teams.filter(pk=draft.id).update(state=initial)
    if (initial, requested) in _ALLOWED:
        documents.update_spec(space, draft.id, SpecChanges(state=requested), report_team_id=space.team_id, user=None)
        assert documents.get_spec(space, draft.id, reader=None, report_team_id=space.team_id).state == requested
    else:
        with pytest.raises(InvalidSpecTransition) as refused:
            documents.update_spec(
                space, draft.id, SpecChanges(state=requested), report_team_id=space.team_id, user=None
            )
        assert (refused.value.current, refused.value.requested) == (initial, requested)
        assert documents.get_spec(space, draft.id, reader=None, report_team_id=space.team_id).state == initial


@pytest.mark.parametrize("reason", ["owner", "other_team", "deleted", "too_many", "too_many_with_other_environments"])
def test_invalid_spec_metadata(space, team, user, draft, reason):
    if reason == "owner":
        outsider = User.objects.create_and_join(
            Organization.objects.create(name="Other organization"), email="outside@example.com", password=None
        )
        changes = SpecChanges(owner_id=outsider.pk)
        field = "owner_id"
    else:
        if reason.startswith("too_many"):
            count = SignalSpaceSpec.MAX_EVIDENCE + 1
            if reason == "too_many_with_other_environments":
                child = Team.objects.create(organization=team.organization, parent_team=team, name="Staging")
                SignalSpaceSpecEvidence.all_teams.create(
                    team=team, spec_id=draft.id, report=SignalReport.objects.create(team=child)
                )
                count = SignalSpaceSpec.MAX_EVIDENCE
            reports = SignalReport.objects.bulk_create([SignalReport(team=team) for _ in range(count)])
            ids = [report.id for report in reports]
        else:
            report_team = Team.objects.create(organization=team.organization) if reason == "other_team" else team
            status = SignalReport.Status.DELETED if reason == "deleted" else SignalReport.Status.READY
            ids = [SignalReport.objects.create(team=report_team, status=status).id]
        changes = SpecChanges(evidence_report_ids=ids)
        field = "evidence_report_ids"
    with pytest.raises(ValidationError) as invalid:
        documents.update_spec(space, draft.id, changes, report_team_id=team.pk, user=user)
    assert field in invalid.value.detail
    assert documents.get_spec(space, draft.id, reader=None, report_team_id=space.team_id) == draft


@frozen
class _SpecEvidence:
    """The report ids a spec cites, as the spec list and the single spec read show them."""

    listed: list[UUID]
    read: list[UUID]


def test_spec_evidence_belongs_to_the_environment_that_cites_it(space, team, draft):
    child = Team.objects.create(organization=team.organization, parent_team=team, name="Staging")
    replaced, ours = SignalReport.objects.create(team=team), SignalReport.objects.create(team=team)
    theirs = SignalReport.objects.create(team=child)
    for report_team, report in ((team, replaced), (child, theirs), (team, ours)):
        documents.update_spec(
            space, draft.id, SpecChanges(evidence_report_ids=[report.id]), report_team_id=report_team.pk, user=None
        )

    def evidence(report_team: Team) -> _SpecEvidence:
        listed = documents.list_specs(space, PageRequest(limit=1), reader=None, report_team_id=report_team.pk)
        read = documents.get_spec(space, draft.id, reader=None, report_team_id=report_team.pk)
        return _SpecEvidence(
            listed=[item.report_id for item in listed.results[0].evidence],
            read=[item.report_id for item in read.evidence],
        )

    assert evidence(team) == _SpecEvidence(listed=[ours.id], read=[ours.id])
    assert evidence(child) == _SpecEvidence(listed=[theirs.id], read=[theirs.id])


@pytest.mark.parametrize("operation", ["create", "update"])
def test_spec_body_over_the_cell_limit_is_refused(space, team, draft, operation):
    body = "\n\n".join(
        f'<SQLV2 nodeId="s{index}" code="select {index}" returnVariable="df{index}" />'
        for index in range(MAX_NOTEBOOK_CELLS + 1)
    )
    with pytest.raises(ValidationError) as invalid:
        if operation == "create":
            documents.create_spec(
                space,
                title="Many cells",
                body_markdown=body,
                evidence_report_ids=[],
                report_team_id=team.pk,
                created_by=None,
            )
        else:
            documents.update_spec(
                space,
                draft.id,
                SpecChanges(body_markdown=body, base_version=draft.body_version),
                report_team_id=team.pk,
                user=None,
            )
    assert "body_markdown" in invalid.value.detail
    assert documents.list_specs(space, PageRequest(limit=5), reader=None, report_team_id=team.pk).count == 1
    assert documents.get_spec(space, draft.id, reader=None, report_team_id=team.pk) == draft


@pytest.mark.parametrize("operation", ["create", "update"])
def test_evidence_replacement_deletes_old_rows_then_locks_reports_in_id_order(space, team, draft, operation):
    reports = sorted((SignalReport.objects.create(team=team) for _ in range(2)), key=lambda report: report.id)
    ids = [report.id for report in reversed(reports)]
    documents.update_spec(space, draft.id, SpecChanges(evidence_report_ids=[ids[0]]), report_team_id=team.pk, user=None)
    with CaptureQueriesContext(connection) as queries:
        if operation == "create":
            documents.create_spec(
                space, title="New", body_markdown="", evidence_report_ids=ids, report_team_id=team.pk, created_by=None
            )
        else:
            documents.update_spec(
                space, draft.id, SpecChanges(evidence_report_ids=ids), report_team_id=team.pk, user=None
            )
    evidence_table = f'"{SignalSpaceSpecEvidence._meta.db_table}"'

    def step(sql: str) -> str | None:
        if sql.startswith(f"DELETE FROM {evidence_table}"):
            return "delete"
        if f'"{SignalReport._meta.db_table}"' in sql and sql.endswith("ORDER BY id FOR KEY SHARE"):
            return "lock"
        return "insert" if sql.startswith(f"INSERT INTO {evidence_table}") else None

    steps = [name for query in queries.captured_queries if (name := step(query["sql"]))]
    assert steps == ["delete", "lock", "insert"]


@pytest.mark.parametrize("operation", ["read", "update", "delete"])
def test_spec_is_scoped_to_space(space, team, user, draft, operation):
    other = _create_space(team, user, "Pricing")
    with pytest.raises(SignalSpaceSpec.DoesNotExist):
        if operation == "read":
            documents.get_spec(other, draft.id, reader=None, report_team_id=other.team_id)
        elif operation == "update":
            documents.update_spec(other, draft.id, SpecChanges(state="done"), report_team_id=team.pk, user=user)
        else:
            documents.delete_spec(other, draft.id, user=None)
    assert documents.get_spec(space, draft.id, reader=None, report_team_id=space.team_id) == draft


@pytest.fixture
def member(team):
    org = team.organization
    org.available_product_features = [{"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}]
    org.save()
    return User.objects.create_and_join(org, email="member@example.com", password=None)


@pytest.mark.parametrize("operation", ["create", "update"])
def test_spec_owner_needs_project_access(space, draft, team, member, operation):
    create_access_control(team_id=team.id, resource="project", resource_id=str(team.id), access_level="none")
    with pytest.raises(ValidationError) as denied:
        if operation == "create":
            documents.create_spec(
                space,
                title="New",
                body_markdown="",
                evidence_report_ids=[],
                report_team_id=team.pk,
                owner_id=member.id,
                created_by=None,
            )
        else:
            documents.update_spec(space, draft.id, SpecChanges(owner_id=member.id), report_team_id=team.pk, user=None)
    assert "owner_id" in denied.value.detail
    assert documents.list_specs(space, PageRequest(limit=2), reader=None, report_team_id=space.team_id).count == 1
    assert documents.get_spec(space, draft.id, reader=None, report_team_id=space.team_id).owner is None


@pytest.mark.parametrize("operation", ["recover_context", "create_spec"])
def test_creating_space_notebooks_requires_notebook_write_access(space, team, member, operation):
    create_access_control(team_id=team.pk, resource="notebook", access_level="viewer")
    if operation == "recover_context":
        notebooks.delete_notebook(team.pk, space.context_notebook_id, user_id=None)
        with pytest.raises(PermissionDenied):
            documents.replace_context(space, markdown="Denied", base_version=0, user=member)
        space.refresh_from_db()
        assert notebooks.get_markdown_notebook(team.pk, space.context_notebook_id, user_id=None) is None
        repaired = documents.get_context(space, reader=member)
        assert repaired.markdown == logic.CONTEXT_TEMPLATE
        notebook = notebooks.get_notebook(team.pk, repaired.notebook_short_id)
        assert notebook is not None and notebook.created_by_id is None
    else:
        with pytest.raises(PermissionDenied):
            documents.create_spec(
                space, title="New", body_markdown="", evidence_report_ids=[], report_team_id=team.pk, created_by=member
            )
        assert documents.list_specs(space, PageRequest(limit=1), reader=None, report_team_id=space.team_id).count == 0


@pytest.mark.parametrize("level", ["none", "viewer"])
def test_context_notebook_access(space, member, level):
    original = documents.get_context(space, reader=None)
    create_access_control(
        team_id=space.team_id, resource="notebook", resource_id=str(space.context_notebook_id), access_level=level
    )
    if level == "none":
        with pytest.raises(PermissionDenied):
            documents.get_context(space, reader=member)
    else:
        assert documents.get_context(space, reader=member) == original
    with pytest.raises(PermissionDenied):
        documents.replace_context(space, markdown="Denied", base_version=original.version, user=member)
    assert documents.get_context(space, reader=None) == original


@pytest.mark.parametrize("operation", ["list", "read", "update", "delete"])
@pytest.mark.parametrize("level", ["none", "viewer"])
def test_spec_notebook_access(space, team, member, draft, level, operation):
    spec = SignalSpaceSpec.objects.for_team(team.pk).get(pk=draft.id)
    create_access_control(team_id=team.pk, resource="notebook", resource_id=str(spec.notebook_id), access_level=level)
    if operation == "list":
        listed = documents.list_specs(space, PageRequest(limit=5), reader=member, report_team_id=space.team_id)
        expected_ids = [] if level == "none" else [draft.id]
        assert (listed.count, [row.id for row in listed.results]) == (len(expected_ids), expected_ids)
    elif operation == "read" and level == "viewer":
        assert documents.get_spec(space, draft.id, reader=member, report_team_id=space.team_id) == draft
    else:
        denied = SignalSpaceSpec.DoesNotExist if level == "none" else PermissionDenied
        with pytest.raises(denied):
            if operation == "read":
                documents.get_spec(space, draft.id, reader=member, report_team_id=space.team_id)
            elif operation == "update":
                documents.update_spec(space, draft.id, SpecChanges(state="done"), report_team_id=team.pk, user=member)
            else:
                documents.delete_spec(space, draft.id, user=member)
        assert documents.get_spec(space, draft.id, reader=None, report_team_id=space.team_id) == draft


def test_scout_can_edit_restricted_documents(space, team, member, draft):
    spec = SignalSpaceSpec.objects.for_team(team.pk).get(pk=draft.id)
    for notebook_id in [spec.notebook_id, space.context_notebook_id]:
        create_access_control(team_id=team.pk, resource="notebook", resource_id=str(notebook_id), access_level="none")
    context = documents.get_context(space, reader=None)
    assert (
        documents.replace_context(space, markdown="Scout", base_version=context.version, user=None).markdown == "Scout"
    )
    edited = documents.update_spec(
        space,
        draft.id,
        SpecChanges(state="ready", title="Scout", body_markdown="Scout body", base_version=draft.body_version),
        report_team_id=team.pk,
        user=None,
    )
    assert (edited.state, edited.title, edited.body_markdown) == ("ready", "Scout", "Scout body")
    documents.delete_spec(space, draft.id, user=None)
    assert documents.list_specs(space, PageRequest(limit=5), reader=None, report_team_id=space.team_id).count == 0


@pytest.mark.parametrize("operation", ["create", "recover"])
def test_space_row_is_locked_first(space, team, draft, operation):
    report = SignalReport.objects.create(team=team)
    if operation == "recover":
        notebooks.delete_notebook(team.pk, space.context_notebook_id, user_id=None)
    with CaptureQueriesContext(connection) as queries:
        if operation == "recover":
            documents.get_context(space, reader=None)
        else:
            documents.create_spec(
                space,
                title="New",
                body_markdown="",
                evidence_report_ids=[report.pk],
                report_team_id=team.pk,
                created_by=None,
            )
    locks = [q["sql"] for q in queries if q["sql"].startswith("SELECT") and " UPDATE" in q["sql"]]
    assert locks[0].endswith(f'FOR NO KEY UPDATE OF "{space._meta.db_table}"')
    assert all(f'"{report._meta.db_table}"' not in lock for lock in locks)


@pytest.mark.parametrize("operation", ["delete", "prune"])
def test_space_delete_locks_its_specs_before_the_cascade(space, team, draft, operation):
    if operation == "prune":
        FileSystem.objects.filter(pk=space.collection_id)._raw_delete(FileSystem.objects.db)
    with CaptureQueriesContext(connection) as queries:
        if operation == "delete":
            logic.delete_space(space)
        else:
            logic.prune_orphaned_spaces(team.pk)
    statements = [
        q["sql"]
        for q in queries
        if q["sql"].startswith("DELETE") or "FOR UPDATE" in q["sql"] or "FOR NO KEY UPDATE" in q["sql"]
    ]
    first_delete = next(index for index, sql in enumerate(statements) if sql.startswith("DELETE"))
    tables = [sql.split(' FROM "', 1)[1].split('"', 1)[0] for sql in statements[:first_delete]]
    assert tables == [SignalSpace._meta.db_table, SignalSpaceSpec._meta.db_table]
    assert " ORDER BY " in statements[1]
    assert not SignalSpace.all_teams.filter(pk=space.pk).exists()


@pytest.mark.parametrize("operation", ["title", "body", "delete"])
def test_spec_write_does_not_lock_space(space, draft, operation):
    with CaptureQueriesContext(connection) as queries:
        if operation == "delete":
            documents.delete_spec(space, draft.id, user=None)
        else:
            changes = (
                SpecChanges(title="Renamed")
                if operation == "title"
                else SpecChanges(body_markdown="New body", base_version=draft.body_version)
            )
            documents.update_spec(space, draft.id, changes, report_team_id=space.team_id, user=None)
    locks = [q["sql"] for q in queries if "FOR UPDATE" in q["sql"] or "FOR NO KEY UPDATE" in q["sql"]]
    assert all(f'"{space._meta.db_table}"' not in lock for lock in locks)
    tables = [lock.split(' FROM "', 1)[1].split('"', 1)[0] for lock in locks]
    expected = ["posthog_notebook", SignalSpaceSpec._meta.db_table]
    if operation != "body":
        expected.insert(1, FileSystem._meta.db_table)
    assert tables[: len(expected)] == expected


@pytest.mark.parametrize(
    ("invoke", "error"),
    [
        (lambda space, draft, actor: documents.get_context(space, reader=actor), PermissionDenied),
        (
            lambda space, draft, actor: documents.replace_context(space, markdown="", base_version=0, user=actor),
            PermissionDenied,
        ),
        (
            lambda space, draft, actor: documents.list_memory(space, PageRequest(limit=1), reader=actor),
            PermissionDenied,
        ),
        (
            lambda space, draft, actor: documents.list_specs(
                space, PageRequest(limit=1), reader=actor, report_team_id=space.team_id
            ),
            PermissionDenied,
        ),
        (
            lambda space, draft, actor: documents.get_spec(space, draft.id, reader=actor, report_team_id=space.team_id),
            SignalSpaceSpec.DoesNotExist,
        ),
        (
            lambda space, draft, actor: documents.create_spec(
                space,
                title="New",
                body_markdown="",
                evidence_report_ids=[],
                report_team_id=space.team_id,
                created_by=actor,
            ),
            PermissionDenied,
        ),
        (
            lambda space, draft, actor: documents.update_spec(
                space, draft.id, SpecChanges(state="done"), report_team_id=space.team_id, user=actor
            ),
            SignalSpaceSpec.DoesNotExist,
        ),
        (lambda space, draft, actor: documents.delete_spec(space, draft.id, user=actor), SignalSpaceSpec.DoesNotExist),
    ],
    ids=[
        "get_context",
        "replace_context",
        "list_memory",
        "list_specs",
        "get_spec",
        "create_spec",
        "update_spec",
        "delete_spec",
    ],
)
def test_anonymous_person_cannot_access_spec(space, draft, invoke, error):
    with pytest.raises(error):
        invoke(space, draft, AnonymousUser())


@pytest.mark.parametrize(
    "changes", [SpecChanges(title="Renamed"), SpecChanges(body_markdown="New", base_version=0)], ids=["title", "body"]
)
def test_scout_cannot_update_trashed_spec(space, draft, changes):
    row = SignalSpaceSpec.objects.for_team(space.team_id).get(pk=draft.id)
    notebooks.delete_notebook(space.team_id, row.notebook_id, user_id=None)
    with pytest.raises(SignalSpaceSpec.DoesNotExist):
        documents.update_spec(space, draft.id, changes, report_team_id=space.team_id, user=None)


@pytest.mark.parametrize("level", ["editor", "viewer", "none"])
def test_deleting_a_trashed_spec_needs_edit_access(space, member, draft, level):
    row = SignalSpaceSpec.objects.for_team(space.team_id).get(pk=draft.id)
    create_access_control(
        team_id=space.team_id, resource="notebook", resource_id=str(row.notebook_id), access_level=level
    )
    notebooks.delete_notebook(space.team_id, row.notebook_id, user_id=None)
    if level == "editor":
        documents.delete_spec(space, draft.id, user=member)
    else:
        with pytest.raises(PermissionDenied if level == "viewer" else SignalSpaceSpec.DoesNotExist):
            documents.delete_spec(space, draft.id, user=member)
    assert SignalSpaceSpec.objects.for_team(space.team_id).filter(pk=draft.id).exists() is (level != "editor")


def test_open_specs_leave_out_closed_and_trashed_specs(space, team, user, draft):
    def spec(title, state):
        created = documents.create_spec(
            space, title=title, body_markdown="", evidence_report_ids=[], report_team_id=team.pk, created_by=user
        )
        SignalSpaceSpec.objects.for_team(team.pk).filter(pk=created.id).update(state=state)
        return SignalSpaceSpec.objects.for_team(team.pk).get(pk=created.id)

    proposed = spec("Retries", SignalSpaceSpec.State.PROPOSED)
    spec("Refunds", SignalSpaceSpec.State.DONE)
    trashed = spec("Coupons", SignalSpaceSpec.State.READY)
    notebooks.delete_notebook(team.pk, trashed.notebook_id, user_id=None)

    with CaptureQueriesContext(connection) as queries:
        open_specs = documents.list_open_specs(space)

    assert open_specs == [
        OpenSpec(id=proposed.id, title="Retries", state="proposed"),
        OpenSpec(id=draft.id, title="Receipts", state="draft"),
    ]
    assert len(queries.captured_queries) == 1


def test_memory_pages_only_current_scouts(space, team, user):
    other = _create_space(team, user, "Delivery")
    for group, skill, label, keys in [
        (space, "receipt-check", "Receipt QA", ["learned:receipts", "cursor"]),
        (other, "delivery-check", "", ["learned:delivery"]),
    ]:
        scout = SignalScoutConfig.all_teams.create(team=team, space=group, skill_name=skill, display_name=label)
        task_id = tasks.create_task_without_run(team=team, user_id=user.pk, profile=SCOUT)
        now = timezone.now()
        task_run = tasks.create_imported_task_run(task_id, team.pk, created_at=now, completed_at=now, state={})
        run = SignalScoutRun.all_teams.create(
            team=team, scout_config=scout, task_run_id=task_run.id, skill_name=skill, skill_version=1
        )
        for key in keys:
            SignalScratchpad.all_teams.create(team=team, created_by_run=run, key=key, content=f"Note for {key}")
    SignalScratchpad.all_teams.create(team=team, key="pipeline", content="Pipeline note")
    first = documents.list_memory(space, PageRequest(limit=1), reader=user)
    assert first.count == 2
    assert [(e.key, e.kind, e.content) for e in first.results] == [("cursor", "other", "Note for cursor")]
    second = documents.list_memory(space, PageRequest(limit=1, offset=1), reader=user)
    assert [(e.key, e.kind, e.scout_name) for e in second.results] == [("learned:receipts", "learned", "Receipt QA")]
    assert documents.list_memory(other, PageRequest(limit=1), reader=user).results[0].scout_name == "Delivery check"
