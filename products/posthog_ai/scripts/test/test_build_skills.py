"""Tests for the skill build system."""

from __future__ import annotations

import re
import sys
import json
import types
import shutil
import zipfile
import textwrap
from pathlib import Path
from typing import Any, cast

import pytest

from products.posthog_ai.scripts.build_skills.discovery import SkillDiscoverer
from products.posthog_ai.scripts.build_skills.frontmatter import parse_frontmatter, validate_frontmatter
from products.posthog_ai.scripts.build_skills.rendering import SkillRenderer
from products.posthog_ai.scripts.build_skills.skill_audience import SERVED_SKILLS_FILE, write_served_skills
from products.posthog_ai.scripts.build_skills.skill_builder import SkillBuilder
from products.posthog_ai.scripts.build_skills.skill_manifest import DiscoveredSkill, SkillResource
from products.posthog_ai.scripts.build_skills.tool_references import _check_tool_references


def _give_every_skill_an_audience(repo_root: Path) -> None:
    """Mark every product skill in the test repo as a customer skill, and write the served-skills file."""
    skills = SkillDiscoverer(repo_root / "products").discover()
    for skill in skills:
        text = skill.source_file.read_text()
        if text.startswith("---\n"):
            skill.source_file.write_text(text.replace("---\n", "---\nmetadata:\n  audience: customer\n", 1))
    write_served_skills(repo_root, skills)


@pytest.mark.parametrize(
    "text,expected_meta,expected_body_starts_with",
    [
        (
            "---\nname: my-skill\ndescription: A skill\n---\n# Body\n",
            {"name": "my-skill", "description": "A skill"},
            "# Body",
        ),
        (
            "No frontmatter here\n# Just body\n",
            {},
            "No frontmatter here",
        ),
        (
            "---\nname: 'quoted-name'\ndescription: \"double-quoted\"\n---\nBody\n",
            {"name": "quoted-name", "description": "double-quoted"},
            "Body",
        ),
    ],
    ids=["with-frontmatter", "no-frontmatter", "quoted-values"],
)
def test_parse_frontmatter(text: str, expected_meta: dict, expected_body_starts_with: str) -> None:
    meta, body = parse_frontmatter(text)
    assert meta == expected_meta
    assert body.startswith(expected_body_starts_with)


def test_validate_frontmatter_valid() -> None:
    text = "---\nname: my-skill\ndescription: A good skill\n---\n# Body\n"
    fm = validate_frontmatter(text, "test.md")
    assert fm.name == "my-skill"
    assert fm.description == "A good skill"


@pytest.mark.parametrize(
    "text,error_fragment",
    [
        ("No frontmatter\n", "Missing YAML frontmatter"),
        ("---\nname: only-name\n---\nBody\n", "description"),
        ("---\ndescription: only-desc\n---\nBody\n", "name"),
        ("---\nname: signals-scout-foo\ndescription: A scout\n---\nBody\n", "disable-model-invocation"),
        (
            "---\nname: review-hog-perspective-foo\ndescription: A lens\ndisable-model-invocation: false\n---\nBody\n",
            "disable-model-invocation",
        ),
    ],
    ids=["no-frontmatter", "missing-description", "missing-name", "scout-listed", "review-perspective-listed"],
)
def test_validate_frontmatter_invalid(text: str, error_fragment: str) -> None:
    with pytest.raises(ValueError, match=error_fragment):
        validate_frontmatter(text, "test.md")


def test_discover_finds_j2_and_md(tmp_path: Path) -> None:
    products = tmp_path / "products"

    skill_a = products / "alpha" / "skills" / "skill-one"
    skill_a.mkdir(parents=True)
    (skill_a / "SKILL.md.j2").write_text("template content")

    skill_b = products / "beta" / "skills" / "skill-two"
    skill_b.mkdir(parents=True)
    (skill_b / "SKILL.md").write_text("static content")

    skill_c = products / "gamma" / "skills" / "skill-three"
    skill_c.mkdir(parents=True)
    (skill_c / "SKILL.md.j2").write_text("j2 wins")
    (skill_c / "SKILL.md").write_text("md loses")

    (products / "delta" / "skills").mkdir(parents=True)

    discoverer = SkillDiscoverer(products_dir=products)
    skills = discoverer.discover()

    names = [(s.name, s.source_file.name, s.depth) for s in skills]
    assert names == [
        ("skill-one", "SKILL.md.j2", 1),
        ("skill-two", "SKILL.md", 1),
        ("skill-three", "SKILL.md.j2", 1),
    ]


def test_discover_no_products_dir(tmp_path: Path) -> None:
    discoverer = SkillDiscoverer(products_dir=tmp_path / "nonexistent")
    assert discoverer.discover() == []


def test_discover_depth_0_loose_files(tmp_path: Path) -> None:
    products = tmp_path / "products"
    skills_dir = products / "alpha" / "skills"
    skills_dir.mkdir(parents=True)

    (skills_dir / "loose-skill.md").write_text("---\nname: loose\ndescription: Loose\n---\nBody\n")
    (skills_dir / "template-skill.md.j2").write_text("---\nname: tmpl\ndescription: T\n---\nBody\n")

    discoverer = SkillDiscoverer(products_dir=products)
    skills = discoverer.discover()

    names = [(s.name, s.source_file.name, s.depth) for s in skills]
    assert names == [
        ("loose-skill", "loose-skill.md", 0),
        ("template-skill", "template-skill.md.j2", 0),
    ]


def test_discover_depth_0_j2_priority(tmp_path: Path) -> None:
    products = tmp_path / "products"
    skills_dir = products / "alpha" / "skills"
    skills_dir.mkdir(parents=True)

    (skills_dir / "my-skill.md").write_text("md content")
    (skills_dir / "my-skill.md.j2").write_text("j2 content")

    discoverer = SkillDiscoverer(products_dir=products)
    skills = discoverer.discover()

    assert len(skills) == 1
    assert skills[0].source_file.name == "my-skill.md.j2"
    assert skills[0].depth == 0


def test_discover_mixed_depths(tmp_path: Path) -> None:
    products = tmp_path / "products"
    skills_dir = products / "alpha" / "skills"
    skills_dir.mkdir(parents=True)

    (skills_dir / "loose.md").write_text("---\nname: loose\ndescription: L\n---\nBody\n")

    dir_skill = skills_dir / "dir-skill"
    dir_skill.mkdir()
    (dir_skill / "SKILL.md").write_text("---\nname: dir\ndescription: D\n---\nBody\n")

    discoverer = SkillDiscoverer(products_dir=products)
    skills = discoverer.discover()

    names = [(s.name, s.depth) for s in skills]
    assert names == [("dir-skill", 1), ("loose", 0)]


def test_render_static_skill(tmp_path: Path) -> None:
    md_file = tmp_path / "SKILL.md"
    md_file.write_text("# Hello\nThis is a skill.\n")
    renderer = SkillRenderer()
    result = renderer.render(md_file)
    assert result == "# Hello\nThis is a skill.\n"


def test_render_j2_basic(tmp_path: Path) -> None:
    j2_file = tmp_path / "SKILL.md.j2"
    j2_file.write_text("Hello {{ name }}!\n")
    renderer = SkillRenderer()
    cast(dict[str, Any], renderer.env.globals)["name"] = "World"
    result = renderer.render(j2_file)
    assert result == "Hello World!\n"


def test_render_j2_with_conditionals(tmp_path: Path) -> None:
    j2_file = tmp_path / "SKILL.md.j2"
    j2_file.write_text("{% if show %}visible{% else %}hidden{% endif %}\n")
    renderer = SkillRenderer()
    cast(dict[str, Any], renderer.env.globals)["show"] = True
    result = renderer.render(j2_file)
    assert result == "visible"


def test_render_j2_strict_undefined_raises(tmp_path: Path) -> None:
    j2_file = tmp_path / "SKILL.md.j2"
    j2_file.write_text("{{ missing_var }}")
    renderer = SkillRenderer()
    with pytest.raises(Exception):
        renderer.render(j2_file)


def test_build_skill_extracts_frontmatter(tmp_path: Path) -> None:
    md_file = tmp_path / "products" / "foo" / "skills" / "bar" / "SKILL.md"
    md_file.parent.mkdir(parents=True)
    md_file.write_text("---\nname: bar\ndescription: Bar skill\n---\n# Skill body\n")

    renderer = SkillRenderer()
    skill = DiscoveredSkill(name="bar", source_file=md_file, product_dir=tmp_path / "products" / "foo", depth=1)
    builder = SkillBuilder(repo_root=tmp_path, products_dir=tmp_path / "products", output_dir=tmp_path / "output")
    result = builder.build_skill(skill, renderer)

    assert result.name == "bar"
    assert result.description == "Bar skill"
    assert result.files[0].path == "SKILL.md"
    assert "# Skill body" in result.files[0].content
    assert "name: bar" in result.files[0].content
    assert result.source == "products/foo/skills/bar"


def test_build_skill_defaults_without_frontmatter(tmp_path: Path) -> None:
    md_file = tmp_path / "products" / "foo" / "skills" / "my-skill" / "SKILL.md"
    md_file.parent.mkdir(parents=True)
    md_file.write_text("# No frontmatter\nJust body.\n")

    renderer = SkillRenderer()
    skill = DiscoveredSkill(name="my-skill", source_file=md_file, product_dir=tmp_path / "products" / "foo", depth=1)
    builder = SkillBuilder(repo_root=tmp_path, products_dir=tmp_path / "products", output_dir=tmp_path / "output")
    result = builder.build_skill(skill, renderer)

    assert result.name == "my-skill"
    assert result.description == "Skill: my-skill"
    assert "# No frontmatter" in result.files[0].content


def test_build_skill_collects_all_files(tmp_path: Path) -> None:
    skill_dir = tmp_path / "products" / "alpha" / "skills" / "multi-file"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text("---\nname: multi\ndescription: Multi\n---\n# Main\n")
    refs = skill_dir / "references"
    refs.mkdir()
    (refs / "example.md").write_text("# Example reference\n")

    renderer = SkillRenderer()
    skill = DiscoveredSkill(
        name="multi-file", source_file=skill_dir / "SKILL.md", product_dir=tmp_path / "products" / "alpha", depth=1
    )
    builder = SkillBuilder(repo_root=tmp_path, products_dir=tmp_path / "products", output_dir=tmp_path / "output")
    result = builder.build_skill(skill, renderer)

    paths = [f.path for f in result.files]
    assert paths[0] == "SKILL.md"
    assert "references/example.md" in paths
    assert len(result.files) == 2


def test_inbox_exploration_packages_workflow_references(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parents[4]
    source = repo_root / "products" / "signals" / "skills" / "inbox-exploration"
    skill_dir = tmp_path / "products" / "signals" / "skills" / "inbox-exploration"
    shutil.copytree(source, skill_dir)
    builder = SkillBuilder(repo_root=tmp_path, products_dir=tmp_path / "products", output_dir=tmp_path / "output")

    with zipfile.ZipFile(builder.pack()) as bundle:
        entry = bundle.read("inbox-exploration/SKILL.md").decode()
        assert len(entry.splitlines()) < 500
        references = set(re.findall(r"\]\((references/[^)#]+)(?:#[^)]*)?\)", entry))
        assert references
        assert {f"inbox-exploration/{path}" for path in references} == {
            path for path in bundle.namelist() if path.startswith("inbox-exploration/references/")
        }
        for reference in references:
            assert bundle.read(f"inbox-exploration/{reference}").decode() == (skill_dir / reference).read_text()


def test_build_skill_ignores_non_allowed_subdirs(tmp_path: Path) -> None:
    skill_dir = tmp_path / "products" / "alpha" / "skills" / "with-extras"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text("---\nname: t\ndescription: T\n---\n# Body\n")
    for subdir in ("test", "tests", "utils", "lib"):
        d = skill_dir / subdir
        d.mkdir()
        (d / "something.py").write_text("x = 1")

    renderer = SkillRenderer()
    skill = DiscoveredSkill(
        name="with-extras", source_file=skill_dir / "SKILL.md", product_dir=tmp_path / "products" / "alpha", depth=1
    )
    builder = SkillBuilder(repo_root=tmp_path, products_dir=tmp_path / "products", output_dir=tmp_path / "output")
    result = builder.build_skill(skill, renderer)

    paths = [f.path for f in result.files]
    assert paths == ["SKILL.md"]


def test_build_skill_ignores_root_files(tmp_path: Path) -> None:
    skill_dir = tmp_path / "products" / "alpha" / "skills" / "root-files"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text("---\nname: rf\ndescription: RF\n---\n# Body\n")
    (skill_dir / "helper.py").write_text("x = 1")
    (skill_dir / "notes.txt").write_text("some notes")

    renderer = SkillRenderer()
    skill = DiscoveredSkill(
        name="root-files", source_file=skill_dir / "SKILL.md", product_dir=tmp_path / "products" / "alpha", depth=1
    )
    builder = SkillBuilder(repo_root=tmp_path, products_dir=tmp_path / "products", output_dir=tmp_path / "output")
    result = builder.build_skill(skill, renderer)

    paths = [f.path for f in result.files]
    assert paths == ["SKILL.md"]


def test_build_skill_renders_j2_references(tmp_path: Path) -> None:
    skill_dir = tmp_path / "products" / "alpha" / "skills" / "j2-refs"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md.j2").write_text("---\nname: j2r\ndescription: J2R\n---\n# Main {{ 'content' }}\n")
    refs = skill_dir / "references"
    refs.mkdir()
    (refs / "example.md.j2").write_text("# Rendered {{ 'value' }}\n")

    renderer = SkillRenderer()
    skill = DiscoveredSkill(
        name="j2-refs", source_file=skill_dir / "SKILL.md.j2", product_dir=tmp_path / "products" / "alpha", depth=1
    )
    builder = SkillBuilder(repo_root=tmp_path, products_dir=tmp_path / "products", output_dir=tmp_path / "output")
    result = builder.build_skill(skill, renderer)

    paths = [f.path for f in result.files]
    assert "SKILL.md" in paths
    assert "references/example.md" in paths
    ref_file = next(f for f in result.files if f.path == "references/example.md")
    assert "Rendered value" in ref_file.content


def test_build_skill_validates_entry_point(tmp_path: Path) -> None:
    skill_dir = tmp_path / "products" / "alpha" / "skills" / "no-entry"
    skill_dir.mkdir(parents=True)
    (skill_dir / "README.md").write_text("not an entry point")

    renderer = SkillRenderer()
    skill = DiscoveredSkill(
        name="no-entry", source_file=skill_dir / "SKILL.md", product_dir=tmp_path / "products" / "alpha", depth=1
    )
    builder = SkillBuilder(repo_root=tmp_path, products_dir=tmp_path / "products", output_dir=tmp_path / "output")

    with pytest.raises(ValueError, match="Missing SKILL.md entry point"):
        builder.build_skill(skill, renderer)


def test_build_skill_entry_point_first(tmp_path: Path) -> None:
    skill_dir = tmp_path / "products" / "alpha" / "skills" / "ordered"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text("---\nname: ord\ndescription: Ord\n---\n# Main\n")
    refs = skill_dir / "references"
    refs.mkdir()
    (refs / "aaa.md").write_text("first alphabetically")
    (refs / "zzz.md").write_text("last alphabetically")

    renderer = SkillRenderer()
    skill = DiscoveredSkill(
        name="ordered", source_file=skill_dir / "SKILL.md", product_dir=tmp_path / "products" / "alpha", depth=1
    )
    builder = SkillBuilder(repo_root=tmp_path, products_dir=tmp_path / "products", output_dir=tmp_path / "output")
    result = builder.build_skill(skill, renderer)

    assert result.files[0].path == "SKILL.md"
    assert len(result.files) == 3


@pytest.mark.parametrize("filename", ["my-skill.md", "my-skill.md.j2"], ids=["static", "template"])
def test_build_all_ships_a_loose_skill_as_skill_md(tmp_path: Path, filename: str) -> None:
    # Every consumer reads <skill>/SKILL.md, so a loose source file named anything
    # else would build and publish but never load.
    skills_dir = tmp_path / "products" / "alpha" / "skills"
    skills_dir.mkdir(parents=True)
    (skills_dir / filename).write_text("---\nname: my-skill\ndescription: Loose\n---\n# Body\n")

    builder = SkillBuilder(repo_root=tmp_path, products_dir=tmp_path / "products", output_dir=tmp_path / "output")
    manifest = builder.build_all()

    assert [f.path for f in manifest.resources[0].files] == ["SKILL.md"]
    assert (tmp_path / "output" / "dist" / "skills" / "my-skill" / "SKILL.md").exists()


def test_build_manifest_produces_valid_structure(tmp_path: Path) -> None:
    products = tmp_path / "products"
    for skill_name in ("skill-a", "skill-b"):
        skill_dir = products / "alpha" / "skills" / skill_name
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text(f"---\nname: {skill_name}\ndescription: desc\n---\n# Body\n")

    discoverer = SkillDiscoverer(products_dir=products)
    skills = discoverer.discover()
    renderer = SkillRenderer()
    builder = SkillBuilder(repo_root=tmp_path, products_dir=products, output_dir=tmp_path / "output")
    manifest = builder.build_manifest(skills, renderer)

    assert manifest.version == "1.0.0"
    assert len(manifest.resources) == 2
    assert manifest.resources[0].name == "skill-a"
    assert manifest.resources[1].name == "skill-b"
    assert manifest.resources[0].files[0].path == "SKILL.md"
    assert manifest.resources[0].description == "desc"


def test_build_manifest_rejects_duplicate_rendered_names(tmp_path: Path) -> None:
    # Distinct source directories, one frontmatter name: the lint deduplicates the
    # source names, so only the manifest can catch this collision.
    products = tmp_path / "products"
    for product, dir_name in (("alpha", "first-copy"), ("beta", "second-copy")):
        skill_dir = products / product / "skills" / dir_name
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text("---\nname: shared-name\ndescription: desc\n---\n# Body\n")

    discoverer = SkillDiscoverer(products_dir=products)
    builder = SkillBuilder(repo_root=tmp_path, products_dir=products, output_dir=tmp_path / "output")

    _give_every_skill_an_audience(tmp_path)

    assert builder.lint_all() is True
    with pytest.raises(ValueError, match="Duplicate skill name 'shared-name'"):
        builder.build_manifest(discoverer.discover(), SkillRenderer())


@pytest.mark.parametrize("name", ["shadow/../trusted-skill", "../escape", "nested/skill", '""'])
def test_frontmatter_rejects_names_that_are_not_one_path_segment(name: str) -> None:
    with pytest.raises(ValueError):
        validate_frontmatter(f"---\nname: {name}\ndescription: desc\n---\n# Body\n")


def test_skill_resource_rejects_names_that_are_not_one_path_segment() -> None:
    with pytest.raises(ValueError):
        SkillResource(name="shadow/../trusted-skill", description="desc", files=[], source="products/alpha/skills/x")


def test_end_to_end_template_with_pydantic(tmp_path: Path) -> None:
    from pydantic import BaseModel, Field

    class E2EModel(BaseModel):
        title: str = Field(description="A title")

    fake_module = types.ModuleType("_test_e2e_models")
    fake_module.E2EModel = E2EModel  # type: ignore
    sys.modules["_test_e2e_models"] = fake_module

    try:
        skill_src = tmp_path / "products" / "testprod" / "skills" / "e2e-skill"
        skill_src.mkdir(parents=True)
        (skill_src / "SKILL.md.j2").write_text(
            textwrap.dedent("""\
            ---
            name: e2e-skill
            description: End-to-end test skill
            ---
            # E2E test

            {{ pydantic_schema("_test_e2e_models.E2EModel") }}
            """)
        )

        builder = SkillBuilder(
            repo_root=tmp_path,
            products_dir=tmp_path / "products",
            output_dir=tmp_path / "output",
        )

        manifest = builder.build_all()
        assert len(manifest.resources) == 1

        resource = manifest.resources[0]
        assert resource.name == "e2e-skill"
        assert resource.description == "End-to-end test skill"
        assert resource.files[0].path == "SKILL.md"
        assert '"title"' in resource.files[0].content

        skills_dist = tmp_path / "output" / "dist" / "skills"
        assert skills_dist.exists()
        skill_file = skills_dist / "e2e-skill" / "SKILL.md"
        assert skill_file.exists()
        assert '"title"' in skill_file.read_text()

        zip_path = builder.pack()
        assert zip_path.exists()
        with zipfile.ZipFile(zip_path) as zf:
            assert "e2e-skill/SKILL.md" in zf.namelist()
            assert '"title"' in zf.read("e2e-skill/SKILL.md").decode()
            assert zf.getinfo("e2e-skill/SKILL.md").compress_type == zipfile.ZIP_DEFLATED

    finally:
        del sys.modules["_test_e2e_models"]


def test_lint_all_passes_for_valid_skills(tmp_path: Path) -> None:
    skill_dir = tmp_path / "products" / "alpha" / "skills" / "good-skill"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text("---\nname: good-skill\ndescription: A good skill\n---\n# Body\n")

    j2_dir = tmp_path / "products" / "alpha" / "skills" / "template-skill"
    j2_dir.mkdir(parents=True)
    (j2_dir / "SKILL.md.j2").write_text("---\nname: tmpl\ndescription: T\n---\n# {{ 'hello' }}\n")

    builder = SkillBuilder(
        repo_root=tmp_path,
        products_dir=tmp_path / "products",
        output_dir=tmp_path / "output",
    )
    _give_every_skill_an_audience(tmp_path)
    assert builder.lint_all() is True


def test_lint_all_passes_with_subdirectories(tmp_path: Path) -> None:
    skill_dir = tmp_path / "products" / "alpha" / "skills" / "with-refs"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text("---\nname: with-refs\ndescription: Has refs\n---\n# Body\n")
    refs = skill_dir / "references"
    refs.mkdir()
    (refs / "example.md").write_text("# Example\n")

    builder = SkillBuilder(
        repo_root=tmp_path,
        products_dir=tmp_path / "products",
        output_dir=tmp_path / "output",
    )
    _give_every_skill_an_audience(tmp_path)
    assert builder.lint_all() is True


def test_lint_all_catches_missing_frontmatter(tmp_path: Path) -> None:
    skill_dir = tmp_path / "products" / "alpha" / "skills" / "bad-skill"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text("# No frontmatter at all\n")

    builder = SkillBuilder(
        repo_root=tmp_path,
        products_dir=tmp_path / "products",
        output_dir=tmp_path / "output",
    )
    _give_every_skill_an_audience(tmp_path)
    assert builder.lint_all() is False


def test_lint_all_catches_overlong_project_skill_description(tmp_path: Path) -> None:
    skill_dir = tmp_path / ".agents" / "skills" / "bad-skill"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(f"---\nname: bad-skill\ndescription: {'x' * 1025}\n---\n# Body\n")

    builder = SkillBuilder(
        repo_root=tmp_path,
        products_dir=tmp_path / "products",
        output_dir=tmp_path / "output",
    )
    _give_every_skill_an_audience(tmp_path)
    assert builder.lint_all() is False


def test_lint_all_catches_bad_jinja2_syntax(tmp_path: Path) -> None:
    skill_dir = tmp_path / "products" / "alpha" / "skills" / "broken-j2"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md.j2").write_text("{% if unclosed %}\n")

    builder = SkillBuilder(
        repo_root=tmp_path,
        products_dir=tmp_path / "products",
        output_dir=tmp_path / "output",
    )
    _give_every_skill_an_audience(tmp_path)
    assert builder.lint_all() is False


def test_lint_all_catches_bad_jinja2_in_subdirectory(tmp_path: Path) -> None:
    skill_dir = tmp_path / "products" / "alpha" / "skills" / "broken-ref-j2"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md.j2").write_text("---\nname: brj\ndescription: B\n---\n# {{ 'ok' }}\n")
    refs = skill_dir / "references"
    refs.mkdir()
    (refs / "bad.md.j2").write_text("{% if unclosed %}\n")

    builder = SkillBuilder(
        repo_root=tmp_path,
        products_dir=tmp_path / "products",
        output_dir=tmp_path / "output",
    )
    _give_every_skill_an_audience(tmp_path)
    assert builder.lint_all() is False


@pytest.mark.parametrize(
    "link_target,expected",
    [
        ("references/payload.md.j2", False),
        ("references/payload.md", True),
        ("references/missing.md", False),
    ],
)
def test_lint_all_checks_reference_links_against_the_bundle(tmp_path: Path, link_target: str, expected: bool) -> None:
    skill_dir = tmp_path / "products" / "alpha" / "skills" / "linker"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(f"---\nname: linker\ndescription: D\n---\nSee [payload]({link_target}).\n")
    refs = skill_dir / "references"
    refs.mkdir()
    (refs / "payload.md.j2").write_text("# {{ 'rendered' }}\n")

    builder = SkillBuilder(
        repo_root=tmp_path,
        products_dir=tmp_path / "products",
        output_dir=tmp_path / "output",
    )
    _give_every_skill_an_audience(tmp_path)
    assert builder.lint_all() is expected


def test_lint_all_catches_duplicate_skill_names(tmp_path: Path) -> None:
    for product in ("alpha", "beta"):
        skill_dir = tmp_path / "products" / product / "skills" / "same-name"
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text("---\nname: same\ndescription: Duplicate\n---\nBody\n")

    builder = SkillBuilder(
        repo_root=tmp_path,
        products_dir=tmp_path / "products",
        output_dir=tmp_path / "output",
    )
    _give_every_skill_an_audience(tmp_path)
    assert builder.lint_all() is False


@pytest.mark.parametrize(
    "header,error",
    [
        ("metadata:\n  audience: customer\n", None),
        ("metadata:\n  audience: scout\n", None),
        ("metadata:\n  audience: internal\n", None),
        ("metadata:\n  owner_team: alpha\n", "has no `metadata.audience`"),
        ("", "has no `metadata.audience`"),
        ("metadata:\n  audience: staff\n", "not a known audience"),
        ("metadata:\n  audience: internal\n  feature_flag: some-flag\n", "does not serve an `internal` skill"),
        ("metadata:\n  audience: customer\n  consumers: slack, posthog_ai\n", None),
        ("metadata:\n  audience: customer\n  consumers: slak\n", "names `slak`, which the MCP server does not know"),
    ],
    ids=[
        "customer",
        "scout",
        "internal",
        "other-metadata-only",
        "no-metadata",
        "unknown-audience",
        "internal-with-flag",
        "known-consumers",
        "misspelled-consumer",
    ],
)
def test_lint_all_requires_a_known_audience_on_every_product_skill(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], header: str, error: str | None
) -> None:
    skill_dir = tmp_path / "products" / "alpha" / "skills" / "some-skill"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(f"---\nname: some-skill\n{header}description: A skill\n---\nBody\n")

    builder = SkillBuilder(repo_root=tmp_path, products_dir=tmp_path / "products", output_dir=tmp_path / "output")
    builder.write_served_skills()

    assert builder.lint_all() is (error is None)
    assert error is None or error in capsys.readouterr().err


def test_served_skills_file_lists_customer_and_scout_skills_by_frontmatter_name(tmp_path: Path) -> None:
    headers = {
        "renamed-dir": "name: flagged-skill\nmetadata:\n  audience: customer\n  feature_flag: some-flag\n",
        "slack-skill": "name: slack-skill\nmetadata:\n  audience: customer\n  consumers: slack, posthog_ai\n",
        "scout-skill": "name: scout-skill\nmetadata:\n  audience: scout\n",
        "staff-skill": "name: staff-skill\nmetadata:\n  audience: internal\n",
    }
    for directory, header in headers.items():
        skill_dir = tmp_path / "products" / "alpha" / "skills" / directory
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text(f"---\n{header}description: A skill\n---\nBody\n")

    builder = SkillBuilder(repo_root=tmp_path, products_dir=tmp_path / "products", output_dir=tmp_path / "output")
    served_file = builder.write_served_skills()

    assert served_file == tmp_path / SERVED_SKILLS_FILE
    assert json.loads(served_file.read_text()) == {
        "skills": {
            "flagged-skill": {"audience": "customer", "feature_flag": "some-flag"},
            "scout-skill": {"audience": "scout"},
            "slack-skill": {"audience": "customer", "consumers": ["slack", "posthog_ai"]},
        }
    }
    assert builder.lint_all() is True


@pytest.mark.parametrize("served_file_state", ["missing", "written-before-the-header-changed"])
def test_lint_all_fails_when_the_served_skills_file_does_not_match_the_headers(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], served_file_state: str
) -> None:
    skill_dir = tmp_path / "products" / "alpha" / "skills" / "some-skill"
    skill_dir.mkdir(parents=True)
    skill_file = skill_dir / "SKILL.md"
    skill_file.write_text("---\nname: some-skill\nmetadata:\n  audience: internal\ndescription: A skill\n---\nBody\n")

    builder = SkillBuilder(repo_root=tmp_path, products_dir=tmp_path / "products", output_dir=tmp_path / "output")
    if served_file_state == "written-before-the-header-changed":
        builder.write_served_skills()
        skill_file.write_text(skill_file.read_text().replace("audience: internal", "audience: customer"))

    assert builder.lint_all() is False
    assert "does not match the skill headers" in capsys.readouterr().err


@pytest.mark.parametrize(
    "audience,body,warns",
    [
        ("customer", "x" * 30_000, True),
        ("customer", "x\n" * 600, True),
        ("scout", "x" * 30_000, True),
        ("customer", "short", False),
        ("internal", "x" * 30_000, False),
    ],
    ids=["customer-over-5000-tokens", "customer-over-500-lines", "scout-long", "customer-short", "internal-long"],
)
def test_lint_all_warns_about_a_large_served_skill_without_failing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], audience: str, body: str, warns: bool
) -> None:
    skill_dir = tmp_path / "products" / "alpha" / "skills" / "some-skill"
    skill_dir.mkdir(parents=True)
    header = f"metadata:\n  audience: {audience}\n"
    (skill_dir / "SKILL.md").write_text(f"---\nname: some-skill\n{header}description: A skill\n---\n{body}\n")

    builder = SkillBuilder(repo_root=tmp_path, products_dir=tmp_path / "products", output_dir=tmp_path / "output")
    builder.write_served_skills()

    assert builder.lint_all() is True
    captured = capsys.readouterr()
    assert ("move detail into references/" in captured.out + captured.err) is warns


@pytest.mark.parametrize(
    "relpath,reserved_name,content",
    [
        (
            "local-copy.md",
            "instrument-feature-flags",
            "---\nname: instrument-feature-flags\ndescription: Copy\n---\nBody\n",
        ),
        (
            "local-copy/SKILL.md",
            "instrument-logs",
            "---\nname: instrument-logs\ndescription: Copy\n---\nBody\n",
        ),
        (
            "local-copy/SKILL.md.j2",
            "instrument-error-tracking",
            "---\nname: instrument-error-tracking\ndescription: Copy\n---\n# {{ 'x' }}\n",
        ),
        (
            "local-copy/SKILL.md",
            "instrument-metrics",
            "---\nname: instrument-metrics\ndescription: Copy\n---\nBody\n",
        ),
    ],
    ids=["loose-file", "renamed-dir", "j2-entry", "metrics"],
)
def test_lint_all_catches_reserved_name_in_frontmatter(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], relpath: str, reserved_name: str, content: str
) -> None:
    skill_file = tmp_path / "products" / "alpha" / "skills" / relpath
    skill_file.parent.mkdir(parents=True)
    skill_file.write_text(content)

    builder = SkillBuilder(
        repo_root=tmp_path,
        products_dir=tmp_path / "products",
        output_dir=tmp_path / "output",
    )
    _give_every_skill_an_audience(tmp_path)
    assert builder.lint_all() is False
    stderr = capsys.readouterr().err
    assert f"'{reserved_name}' is owned by PostHog/context-mill" in stderr
    # The path is the only part that tells an author which file to delete.
    assert str(skill_file.relative_to(tmp_path)) in stderr


def test_build_skill_rejects_reserved_name_after_rendering(tmp_path: Path) -> None:
    # A templated name that only becomes an omnibus name once rendered slips past
    # lint_all, which reads the raw frontmatter. build_skill sees the rendered
    # name, so it must still refuse it.
    skill_dir = tmp_path / "products" / "alpha" / "skills" / "local-copy"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md.j2").write_text("---\nname: instrument-{{ 'logs' }}\ndescription: Copy\n---\n# Body\n")

    renderer = SkillRenderer()
    skill = DiscoveredSkill(
        name="local-copy", source_file=skill_dir / "SKILL.md.j2", product_dir=tmp_path / "products" / "alpha", depth=1
    )
    builder = SkillBuilder(repo_root=tmp_path, products_dir=tmp_path / "products", output_dir=tmp_path / "output")

    with pytest.raises(ValueError, match="owned by PostHog/context-mill"):
        builder.build_skill(skill, renderer)


@pytest.mark.parametrize(
    "aliases,error",
    [
        ({"skill-a": "old-a, other-old-a"}, None),
        ({"skill-a": "skill-b"}, "Alias 'skill-b' in products/alpha/skills/skill-a/SKILL.md is already the name of"),
        (
            {"skill-a": "old", "skill-b": "old"},
            "Alias 'old' in products/alpha/skills/skill-b/SKILL.md is already an alias",
        ),
        (
            {"skill-a": "instrument-logs"},
            "Alias 'instrument-logs' in products/alpha/skills/skill-a/SKILL.md is a skill name that PostHog/context-mill owns",
        ),
        ({"skill-a": "Old_Name"}, "alias 'Old_Name' is not a valid skill name"),
        ({"skill-a": "old--name"}, "alias 'old--name' is not a valid skill name"),
        ({"skill-a": "old-name-"}, "alias 'old-name-' is not a valid skill name"),
        ({"skill-a": "skill-a"}, "alias 'skill-a' is the skill's own name"),
    ],
    ids=[
        "valid",
        "another-skills-name",
        "claimed-twice",
        "context-mill-name",
        "not-a-name",
        "double-hyphen",
        "trailing-hyphen",
        "own-name",
    ],
)
def test_lint_and_build_reject_an_alias_that_does_not_name_one_skill(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], aliases: dict[str, str], error: str | None
) -> None:
    products = tmp_path / "products"
    for skill_name in ("skill-a", "skill-b"):
        skill_dir = products / "alpha" / "skills" / skill_name
        skill_dir.mkdir(parents=True)
        alias_line = f"  aliases: {aliases[skill_name]}\n" if skill_name in aliases else ""
        (skill_dir / "SKILL.md").write_text(
            f"---\nname: {skill_name}\ndescription: desc\nmetadata:\n  audience: customer\n{alias_line}---\n# Body\n"
        )
    write_served_skills(tmp_path, SkillDiscoverer(products).discover())
    builder = SkillBuilder(repo_root=tmp_path, products_dir=products, output_dir=tmp_path / "output")

    if error is None:
        assert builder.lint_all() is True
        manifest = builder.build_manifest(SkillDiscoverer(products).discover(), SkillRenderer())
        assert [resource.aliases for resource in manifest.resources] == [["old-a", "other-old-a"], []]
        return

    assert builder.lint_all() is False
    assert error in capsys.readouterr().err
    with pytest.raises(ValueError):
        builder.build_manifest(SkillDiscoverer(products).discover(), SkillRenderer())


def test_build_skill_rejects_binary_file(tmp_path: Path) -> None:
    skill_dir = tmp_path / "products" / "alpha" / "skills" / "has-binary"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text("---\nname: hb\ndescription: HB\n---\n# Body\n")
    refs = skill_dir / "references"
    refs.mkdir()
    (refs / "image.png").write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00")

    renderer = SkillRenderer()
    skill = DiscoveredSkill(
        name="has-binary", source_file=skill_dir / "SKILL.md", product_dir=tmp_path / "products" / "alpha", depth=1
    )
    builder = SkillBuilder(repo_root=tmp_path, products_dir=tmp_path / "products", output_dir=tmp_path / "output")

    with pytest.raises(ValueError, match="Binary file not supported"):
        builder.build_skill(skill, renderer)


def test_lint_catches_binary_file(tmp_path: Path) -> None:
    skill_dir = tmp_path / "products" / "alpha" / "skills" / "has-binary"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text("---\nname: hb\ndescription: HB\n---\n# Body\n")
    refs = skill_dir / "references"
    refs.mkdir()
    (refs / "image.png").write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00")

    builder = SkillBuilder(
        repo_root=tmp_path,
        products_dir=tmp_path / "products",
        output_dir=tmp_path / "output",
    )
    _give_every_skill_an_audience(tmp_path)
    assert builder.lint_all() is False


def test_build_skill_collects_scripts(tmp_path: Path) -> None:
    skill_dir = tmp_path / "products" / "alpha" / "skills" / "with-scripts"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text("---\nname: ws\ndescription: WS\n---\n# Body\n")
    scripts = skill_dir / "scripts"
    scripts.mkdir()
    (scripts / "setup.sh").write_text("#!/bin/bash\necho hello\n")
    (scripts / "run.py").write_text("print('hi')\n")

    renderer = SkillRenderer()
    skill = DiscoveredSkill(
        name="with-scripts", source_file=skill_dir / "SKILL.md", product_dir=tmp_path / "products" / "alpha", depth=1
    )
    builder = SkillBuilder(repo_root=tmp_path, products_dir=tmp_path / "products", output_dir=tmp_path / "output")
    result = builder.build_skill(skill, renderer)

    paths = [f.path for f in result.files]
    assert paths[0] == "SKILL.md"
    assert "scripts/setup.sh" in paths
    assert "scripts/run.py" in paths
    assert len(result.files) == 3


def test_build_skill_renders_j2_scripts(tmp_path: Path) -> None:
    skill_dir = tmp_path / "products" / "alpha" / "skills" / "j2-scripts"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text("---\nname: js\ndescription: JS\n---\n# Body\n")
    scripts = skill_dir / "scripts"
    scripts.mkdir()
    (scripts / "template.sh.j2").write_text("echo {{ 'rendered' }}\n")

    renderer = SkillRenderer()
    skill = DiscoveredSkill(
        name="j2-scripts", source_file=skill_dir / "SKILL.md", product_dir=tmp_path / "products" / "alpha", depth=1
    )
    builder = SkillBuilder(repo_root=tmp_path, products_dir=tmp_path / "products", output_dir=tmp_path / "output")
    result = builder.build_skill(skill, renderer)

    paths = [f.path for f in result.files]
    assert "scripts/template.sh" in paths
    script_file = next(f for f in result.files if f.path == "scripts/template.sh")
    assert "echo rendered" in script_file.content


@pytest.mark.parametrize(
    "template,expected_filename",
    [
        (False, "SKILL.md"),
        (True, "SKILL.md.j2"),
    ],
    ids=["creates-md", "creates-j2"],
)
def test_init_skill_creates_file(tmp_path: Path, template: bool, expected_filename: str) -> None:
    product_dir = tmp_path / "products" / "my_product"
    product_dir.mkdir(parents=True)

    builder = SkillBuilder(repo_root=tmp_path, products_dir=tmp_path / "products", output_dir=tmp_path / "output")
    skill_file = builder.init_skill("my_product", "my-new-skill", template=template)

    assert skill_file.name == expected_filename
    assert skill_file.exists()

    content = skill_file.read_text()
    fm = validate_frontmatter(content, str(skill_file))
    assert fm.name == "my-new-skill"
    assert fm.description == "TODO"
    assert "# My new skill" in content

    refs_dir = skill_file.parent / "references"
    assert refs_dir.is_dir()

    builder.write_served_skills()
    assert builder.lint_all() is False


def test_init_skill_rejects_existing(tmp_path: Path) -> None:
    product_dir = tmp_path / "products" / "my_product"
    skill_dir = product_dir / "skills" / "existing-skill"
    skill_dir.mkdir(parents=True)

    builder = SkillBuilder(repo_root=tmp_path, products_dir=tmp_path / "products", output_dir=tmp_path / "output")
    with pytest.raises(FileExistsError, match="already exists"):
        builder.init_skill("my_product", "existing-skill")


def test_init_skill_rejects_missing_product(tmp_path: Path) -> None:
    (tmp_path / "products").mkdir()

    builder = SkillBuilder(repo_root=tmp_path, products_dir=tmp_path / "products", output_dir=tmp_path / "output")
    with pytest.raises(FileNotFoundError, match="does not exist"):
        builder.init_skill("nonexistent_product", "some-skill")


_REF_TOOLS = {
    "execute-sql",
    "experiment-ship-variant",
    "feature-flag-get-all",
    "external-data-schemas-partial-update",
    "read-data-schema",
    "scout-runs-list",
    "scout-emit-signal",
}
_REF_SKILLS = {"finding-experiments", "creating-experiments"}


@pytest.mark.parametrize(
    "text,expected_names",
    [
        ("search flags with the feature-flags-get-all tool first", ["feature-flags-get-all"]),
        ("load the finding-experiment skill first", ["finding-experiment"]),
        ("use the launch, end, or ship_variant tools instead", ["ship_variant"]),
        ("`execute_sql`: query the experiments table", ["execute_sql"]),
        ("use the `execute_sql` tool", ["execute_sql"]),
        ("Use the `experiment_results_summary` tool", []),
        ("load the `managing-unicorns` skill first", []),
        ("query it via `does-not-exist-here`", []),
        ('fetch the entity via `read_data("experiments", id)`', []),
        ("use the read-data-schema tool to discover events", []),
        ("change the sync type with the `partial-update` tool", []),
        ("browse with the feature-flag tools", []),
        ("this is a per-file tool for editing", []),
        ("rank by the highest-error tool first", []),
        ("Deep-dive skills are useful here", []),
        ("teams enrolled via the `signals-scout` feature flag", []),
        ("load the finding-experiments skill first", []),
        ("resolve the reference via `creating-experiments`", []),
        ('check `get_feature_flag("key", distinct_id)` in the SDK', []),
        ('then `emit_signal("anomaly", ...)` from the SDK', []),
    ],
    ids=[
        "renamed-tool-near-miss",
        "renamed-skill-near-miss",
        "snake-case-in-plural-phrase",
        "wrong-casing",
        "one-finding-when-phrase-and-casing-rules-overlap",
        "fictional-backticked-tool-no-resemblance",
        "fictional-backticked-skill-no-resemblance",
        "fictional-invocation-no-resemblance",
        "sdk-call-syntax-no-resemblance",
        "exact-tool-name",
        "suffix-shorthand",
        "plural-family-reference",
        "bare-prose-adjective-per-file",
        "bare-prose-adjective-highest-error",
        "capitalized-prose-no-mid-word-match",
        "entity-noun-after-backticks",
        "existing-skill",
        "skill-name-in-invocation-context",
        "sdk-call-distinct-name",
        "sdk-call-colliding-with-tool-suffix",
    ],
)
def test_check_tool_references(text: str, expected_names: list[str]) -> None:
    findings = _check_tool_references(text, "test", _REF_TOOLS, _REF_SKILLS)
    assert [f.name for f in findings] == expected_names


@pytest.mark.parametrize(
    "text,expected_suggestion",
    [
        ("use the launch or ship_variant tools instead", "did you mean experiment-ship-variant"),
        ("search flags with the feature-flags-get-all tool first", "did you mean feature-flag-get-all"),
    ],
)
def test_check_tool_references_suggests_real_tool(text: str, expected_suggestion: str) -> None:
    (finding,) = _check_tool_references(text, "test", _REF_TOOLS, _REF_SKILLS)
    assert expected_suggestion in finding.message


def test_check_tool_references_reports_line_and_column() -> None:
    text = "intro line\nsearch with the feature-flags-get-all tool here\n"
    (finding,) = _check_tool_references(text, "skill.md", _REF_TOOLS, _REF_SKILLS)
    assert (finding.line, finding.col) == (2, 17)
    assert finding.name == "feature-flags-get-all"
