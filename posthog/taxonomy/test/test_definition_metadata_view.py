from types import SimpleNamespace
from typing import Any
from uuid import uuid4

from posthog.test.base import BaseTest

from posthog.models import User
from posthog.taxonomy.definition_metadata_view import attach_metadata_users, with_metadata

from products.event_definitions.backend.facade.contracts import DefinitionMetadata


def _definition() -> Any:
    return SimpleNamespace(pk=uuid4())


class TestDefinitionMetadataView(BaseTest):
    def test_a_definition_nobody_edited_gets_the_defaults(self) -> None:
        definition = _definition()

        view: Any = with_metadata("event", definition, None)

        assert (view.description, view.verified, view.hidden, view.owner, view.updated_by) == (
            "",
            False,
            False,
            None,
            None,
        )
        assert view.default_columns is None

    def test_sets_the_metadata_and_its_users(self) -> None:
        definition = _definition()
        metadata = DefinitionMetadata(
            definition_id=definition.pk,
            description="A user signed up",
            verified=True,
            verified_by_id=self.user.id,
            owner_id=self.user.id,
            default_columns=("event", "person"),
        )

        view: Any = with_metadata("event", definition, metadata)

        assert view.description == "A user signed up"
        assert view.verified_by == self.user
        assert view.owner == self.user
        assert view.default_columns == ["event", "person"]

    def test_a_property_gets_no_event_only_fields(self) -> None:
        definition = _definition()

        with_metadata("property", definition, None)

        assert not hasattr(definition, "owner_id")
        assert not hasattr(definition, "default_columns")

    def test_attaches_the_users_of_a_page_in_one_query(self) -> None:
        other = User.objects.create_and_join(self.organization, "other@posthog.com", None)
        definitions = [_definition(), _definition()]
        definitions[0].owner_id, definitions[0].updated_by_id, definitions[0].verified_by_id = self.user.id, None, None
        definitions[1].owner_id, definitions[1].updated_by_id, definitions[1].verified_by_id = None, other.id, other.id

        with self.assertNumQueries(1):
            attach_metadata_users(definitions)

        assert (definitions[0].owner, definitions[0].updated_by) == (self.user, None)
        assert (definitions[1].owner, definitions[1].verified_by) == (None, other)
