import tempfile
from collections.abc import Callable
from pathlib import Path

from django.test import SimpleTestCase

from parameterized import parameterized

from posthog.test.db_template_cache import MigrationSet, SchemaInputs, TemplateLabel


def _write(directory: Path, name: str, content: str) -> None:
    path = directory / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)


def _add_migration(directory: Path) -> None:
    _write(directory, "0003_third.py", "third")
    _write(directory, "max_migration.txt", "0003_third")


def _edit_applied_migration(directory: Path) -> None:
    _write(directory, "0002_second.py", "second, edited")


def _remove_migration(directory: Path) -> None:
    (directory / "0002_second.py").unlink()
    _write(directory, "max_migration.txt", "0001_first")


def _insert_migration_before_existing(directory: Path) -> None:
    _write(directory, "0001_first_b.py", "parallel branch")


def _edit_helper_module(directory: Path) -> None:
    _write(directory, "_helpers.py", "helper, edited")


def _write_bytecode_cache(directory: Path) -> None:
    _write(directory, "__pycache__/0002_second.cpython-314.pyc", "bytecode")


class TestSchemaInputsExtendTemplates(SimpleTestCase):
    def _inputs(self, directory: Path, base_digest: str = "base") -> SchemaInputs:
        return SchemaInputs(
            base_digest=base_digest, migration_sets={"django:posthog": MigrationSet.read_django(directory)}
        )

    @parameterized.expand(
        [
            ("unchanged", lambda directory: None, True, True),
            ("bytecode cache written", _write_bytecode_cache, True, True),
            ("migration added", _add_migration, True, False),
            ("applied migration edited", _edit_applied_migration, False, False),
            ("applied migration removed", _remove_migration, False, False),
            ("migration sorts before an applied one", _insert_migration_before_existing, False, False),
            ("helper module edited", _edit_helper_module, False, False),
        ]
    )
    def test_checkout_change(
        self,
        _name: str,
        change: Callable[[Path], None],
        expected_extends: bool,
        expected_same_fingerprint: bool,
    ) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            directory = Path(temp_dir)
            _write(directory, "__init__.py", "")
            _write(directory, "_helpers.py", "helper")
            _write(directory, "0001_first.py", "first")
            _write(directory, "0002_second.py", "second")
            _write(directory, "max_migration.txt", "0002_second")
            template = TemplateLabel.for_inputs(self._inputs(directory), roles=["default"], migration_rows=2)

            change(directory)
            checkout = self._inputs(directory)

            assert checkout.extends(template) is expected_extends
            assert (checkout.fingerprint == template.fingerprint) is expected_same_fingerprint

    def test_changed_base_never_extends(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            directory = Path(temp_dir)
            _write(directory, "0001_first.py", "first")
            template = TemplateLabel.for_inputs(self._inputs(directory), roles=["default"], migration_rows=1)

            checkout = self._inputs(directory, base_digest="django upgraded")

            assert not checkout.extends(template)
            assert checkout.fingerprint != template.fingerprint

    @parameterized.expand(
        [
            ("no comment", None),
            ("comment written by a person", "scratch database, do not drop"),
            ("label with a missing field", '{"version": 1, "fingerprint": "abc"}'),
        ]
    )
    def test_unreadable_comment_is_no_label(self, _name: str, comment: str | None) -> None:
        assert TemplateLabel.from_comment(comment) is None

    def test_label_round_trips_only_in_its_own_version(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            directory = Path(temp_dir)
            _write(directory, "0001_first.py", "first")
            label = TemplateLabel.for_inputs(self._inputs(directory), roles=["persons", "default"], migration_rows=1)

            assert TemplateLabel.from_comment(label.to_comment()) == label
            assert TemplateLabel.from_comment(label.to_comment().replace('"version":1', '"version":2')) is None
