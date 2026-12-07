import re
from typing import Any

import pytest
from unittest.mock import MagicMock, patch

from django.test import override_settings

import yaml
import requests
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from parameterized import parameterized

from posthog.models.github_integration_base import GitHubIntegrationError

from products.skills.backend.api.community_publish_services import (
    MAX_COMMUNITY_SKILL_FILE_COUNT,
    MAX_TAG_LENGTH,
    CommunitySkillPublishError,
    CommunitySkillPublishNotConfiguredError,
    CommunitySkillPublishValidationError,
    derive_publisher_key,
    get_community_skills_publisher,
    publish_skill_to_community,
    publisher_branch_key,
    render_community_skill_files,
    render_skill_md,
)
from products.skills.backend.api.skill_services import MAX_SKILL_BODY_BYTES, MAX_SKILL_FILE_BYTES
from products.skills.backend.api.skill_template_services import MAX_TEMPLATE_VARIABLE_BYTES, parse_template_variables
from products.skills.backend.marketplace.packaging import SPEC_DESCRIPTION_MAX_LENGTH

# Mirror of the community-skills repo's frontmatter parser (scripts/build_registry.py) so these
# tests fail if we ever render a SKILL.md the repo's own CI would reject.
FRONTMATTER_RE = re.compile(r"^---\n(.*?)\n---\n?(.*)$", re.DOTALL)


def _parse(content: str) -> tuple[dict, str]:
    match = FRONTMATTER_RE.match(content)
    assert match is not None, "rendered SKILL.md must start with a YAML frontmatter block"
    return yaml.safe_load(match.group(1)) or {}, match.group(2).strip()


class TestRenderSkillMd:
    def test_renders_required_fields_and_body(self) -> None:
        content = render_skill_md(
            name="Make PR", description="Open a PR for the current branch.", body="# Make PR\n\nDo it."
        )
        frontmatter, body = _parse(content)
        assert frontmatter["name"] == "Make PR"
        assert frontmatter["description"] == "Open a PR for the current branch."
        assert frontmatter["trust_tier"] == "community"
        assert body == "# Make PR\n\nDo it."

    def test_optional_fields_omitted_when_empty(self) -> None:
        frontmatter, _ = _parse(render_skill_md(name="X", description="Y", body="Z"))
        for omitted in (
            "tags",
            "author_handle",
            "license",
            "compatibility",
            "allowed_tools",
            "kind",
            "scout_config",
            "publisher_key",
        ):
            assert omitted not in frontmatter

    def test_marks_a_scout_and_carries_its_settings(self) -> None:
        # Without the marker the catalog can't tell a scout from a skill, and it lands inert.
        frontmatter, _ = _parse(
            render_skill_md(
                name="Feed scout",
                description="Watch a feed.",
                body="b",
                kind="scout",
                scout_config={"run_interval_minutes": 720, "emit": False},
            )
        )
        assert frontmatter["kind"] == "scout"
        assert frontmatter["scout_config"] == {"run_interval_minutes": 720, "emit": False}

    @pytest.mark.parametrize(
        "kind,scout_config",
        [
            ("scout", {"network_access": "full"}),
            ("scout", {"model": "claude"}),
            ("scout", {"mcp_gateway_server_ids": ["abc"]}),
            ("scout", {"run_interval_minutes": 5}),
            ("skill", {"emit": False}),
        ],
    )
    def test_rejects_scout_settings_ingest_would_drop(self, kind: str, scout_config: dict[str, Any]) -> None:
        with pytest.raises(CommunitySkillPublishError):
            render_skill_md(name="n", description="d", body="b", kind=kind, scout_config=scout_config)

    def test_rejects_a_scout_with_bundled_files(self) -> None:
        # Ingest refuses one, so publishing it opens a PR that merges and never reaches the catalog.
        with pytest.raises(CommunitySkillPublishError):
            render_community_skill_files(
                slug="signals-scout-feed",
                name="Feed scout",
                description="Watch a feed.",
                body="b",
                kind="scout",
                files=[{"path": "references/playbook.md", "content": "hints", "content_type": "text/markdown"}],
            )

    def test_optional_fields_included_when_set(self) -> None:
        content = render_skill_md(
            name="Make PR",
            description="Open a PR.",
            body="body",
            tags=["github", "workflow"],
            allowed_tools=["query", "docs-search"],
            license="MIT",
            compatibility="Requires gh",
            author_handle="andymaguire",
            # All digits, which YAML reads as an integer unless it is quoted. The registry refuses a
            # key that is not a string, so the skill would merge and never reach the catalog.
            publisher_key="01234567890123456789012345678901",
        )
        frontmatter, _ = _parse(content)
        assert frontmatter["publisher_key"] == "01234567890123456789012345678901"
        assert frontmatter["tags"] == ["github", "workflow"]
        assert frontmatter["allowed_tools"] == ["query", "docs-search"]
        assert frontmatter["license"] == "MIT"
        assert frontmatter["compatibility"] == "Requires gh"
        assert frontmatter["author_handle"] == "andymaguire"

    def test_renders_normalized_template_variables(self) -> None:
        metadata = {
            "owner": "internal-only",
            "variables": [
                {"name": "service", "prompt": "Service name", "required": True},
                {"name": "environment", "prompt": "Target environment", "default": "staging"},
            ],
        }
        content = render_skill_md(
            name="Deploy service",
            description="Deploy a service to an environment.",
            body="Deploy {{ service }} to {{ environment }}.",
            metadata=metadata,
        )

        frontmatter, _ = _parse(content)

        assert frontmatter["metadata"] == {
            "variables": [
                {"name": "service", "prompt": "Service name", "required": True},
                {"name": "environment", "prompt": "Target environment", "required": False, "default": "staging"},
            ]
        }
        # Install reads the schema back out of this frontmatter, so it must parse to the same variables.
        assert parse_template_variables(frontmatter["metadata"]) == parse_template_variables(metadata)

    def test_preserves_leading_whitespace_in_the_body(self) -> None:
        # strip() would turn an opening indented code block into an ordinary paragraph, so the
        # published skill would instruct differently from the skill it was published from.
        content = render_skill_md(name="X", description="Y", body="    indented code\n\ntext\n\n\n")

        assert content.endswith("---\n\n    indented code\n\ntext\n")

    @parameterized.expand(
        [
            ("blank name", "  ", "d", "b"),
            ("blank description", "n", "", "b"),
            # install_community_skill refuses a blank body as having no instructions, so publishing
            # one merges a listing that nobody can ever install.
            ("blank body", "n", "d", "  \n  "),
            # Longer than the Agent Skills spec allows, so compute_spec_problems refuses the skill once
            # someone installs it from the catalog.
            ("description over the spec cap", "n", "x" * (SPEC_DESCRIPTION_MAX_LENGTH + 1), "b"),
            # Longer than CommunitySkill.name: the PR would merge and ingest would then drop the entry.
            ("name over 64 chars", "x" * 65, "d", "b"),
            # The name becomes the commit message, where a trailer would reattribute the App's commit.
            ("name spanning two lines", "Make PR\nCo-authored-by: someone <a@b.c>", "d", "b"),
        ]
    )
    def test_requires_the_fields_a_listing_cannot_do_without(
        self, _label: str, name: str, description: str, body: str
    ) -> None:
        with pytest.raises(CommunitySkillPublishError):
            render_skill_md(name=name, description=description, body=body)

    @parameterized.expand(
        [
            ("with a space in it", "not a handle"),
            ("with a double hyphen", "andy--maguire"),
            # 77 characters: the pattern's repetition can contribute a hyphen and a character each, so
            # nothing bounds the total unless the length is held beside it, and the listing would
            # attribute the skill to a handle GitHub cannot hold.
            ("longer than a GitHub username", "-".join("a" for _ in range(39))),
        ]
    )
    def test_rejects_an_author_handle_that_is_not_a_github_username(self, _label: str, handle: str) -> None:
        with pytest.raises(CommunitySkillPublishError):
            render_skill_md(name="n", description="d", body="b", author_handle=handle)

    @parameterized.expand(
        [
            ("a tool name with a space", ["Bash Write"]),
            ("a tool name with a newline", ["Bash\nWrite"]),
            ("a tool name that is not a string", [123]),
        ]
    )
    def test_rejects_allowed_tools_ingest_would_drop(self, _label: str, allowed_tools: list[Any]) -> None:
        # create_skill stores what a tool call passed without the REST serializer's checks, and
        # ingest rejects a whitespace-bearing or non-string tool name, so publishing one opens a
        # pull request that merges and whose skill never appears in the catalog.
        with pytest.raises(CommunitySkillPublishError):
            render_skill_md(name="n", description="d", body="b", allowed_tools=allowed_tools)


class TestRenderCommunitySkillFiles:
    def test_skill_md_path_and_bundled_files(self) -> None:
        rendered = render_community_skill_files(
            slug="make-pr",
            name="Make PR",
            description="Open a PR.",
            body="body",
            files=[
                {"path": "references/playbook.md", "content": "hints", "content_type": "text/markdown"},
                # A skill created through the Max tool can store the backslash spelling, and ingest
                # canonicalizes it, so the publish has to write the forward-slash path ingest will
                # then look for rather than one flat `scripts\\run.sh` tree entry.
                {"path": "scripts\\run.sh", "content": "echo hi", "content_type": "text/plain"},
            ],
        )
        paths = {f.path for f in rendered}
        assert paths == {
            "skills/make-pr/SKILL.md",
            "skills/make-pr/references/playbook.md",
            "skills/make-pr/scripts/run.sh",
        }

    @parameterized.expand(
        [
            (
                "undeclared placeholder in the body",
                "Deploy {{ missing }}.",
                "hints",
                {},
                "undeclared variable 'missing'",
            ),
            (
                "undeclared placeholder in a bundled file",
                "body",
                "Use {{ missing }}.",
                {},
                "undeclared variable 'missing'",
            ),
            (
                "default over the value cap",
                "{{ repository }}",
                "hints",
                {"default": "x" * (MAX_TEMPLATE_VARIABLE_BYTES + 1)},
                "exceeds the",
            ),
            (
                "default that renders the body past its cap",
                "{{ repository }}" * (MAX_SKILL_BODY_BYTES // 20),
                "hints",
                {"default": "0123456789" * 3},
                "skill body exceeds the",
            ),
        ]
    )
    def test_rejects_a_template_that_could_not_install(
        self, _label: str, body: str, file_content: str, variable: dict[str, Any], message: str
    ) -> None:
        # Sync does not validate templates, so a broken one otherwise merges and fails every install.
        with pytest.raises(CommunitySkillPublishValidationError, match=message):
            render_community_skill_files(
                slug="make-pr",
                name="Make PR",
                description="Open a PR.",
                body=body,
                files=[{"path": "references/playbook.md", "content": file_content, "content_type": "text/markdown"}],
                metadata={"variables": [{"name": "repository", "prompt": "Repository", **variable}]},
            )

    @parameterized.expand(
        [
            ("no metadata", None),
            ("variables is not a list", {"variables": "repository"}),
            ("variables has no valid declarations", {"variables": [{"prompt": "Repository"}]}),
        ]
    )
    def test_a_plain_skill_keeps_double_braces_verbatim(self, _label: str, metadata: dict[str, Any] | None) -> None:
        # Install leaves a plain skill's text alone, so publish must too: GitHub Actions, Liquid and Go
        # template syntax cannot be declared as variables and must not block publishing.
        rendered = render_community_skill_files(
            slug="make-pr",
            name="Make PR",
            description="Open a PR.",
            body="Run on ${{ github.ref }}.",
            files=[{"path": "references/playbook.md", "content": "{{ .Title }}", "content_type": "text/markdown"}],
            metadata=metadata,
        )

        frontmatter, body = _parse(rendered[0].content)

        assert "metadata" not in frontmatter
        assert body == "Run on ${{ github.ref }}."
        assert rendered[1].content == "{{ .Title }}"

    def test_rejects_bad_slug(self) -> None:
        # "new" and the category-tab slugs are rejected by ingest, so publishing one merges a pull
        # request whose skill never appears in the catalog. A trailing newline needs `fullmatch`.
        # A catalog entry installs under its slug, so a slug PostHog bundles is refused here too.
        for bad in [
            "Make-PR",
            "make_pr",
            "-bad",
            "double--hyphen",
            "x" * 65,
            "new",
            "review-hog",
            "make-pr\n",
            "signals-scout-logs",
        ]:
            try:
                render_community_skill_files(slug=bad, name="n", description="d", body="b")
            except CommunitySkillPublishError:
                continue
            raise AssertionError(f"expected rejection for slug {bad!r}")

    @parameterized.expand(
        [
            ("path traversal", ["../escape.md"]),
            ("overwriting the rendered SKILL.md", ["SKILL.md"]),
            # Ingest case-folds paths and drops the whole entry on a collision, so publishing both
            # opens a pull request that merges and then never appears in the catalog.
            ("paths differing only by case", ["references/Guide.md", "references/guide.md"]),
            # Same reason: ingest canonicalizes the backslash spelling, so the two paths that look
            # distinct here are one duplicate path by the time the merged entry is read.
            ("the same path spelled with a backslash", ["references\\guide.md", "references/guide.md"]),
            ("an absolute path", ["/references/guide.md"]),
            # A git tree can't hold `references` as both a blob and a directory, so GitHub rejects
            # the whole tree and the skill can't be published at all.
            ("a name used as both file and folder", ["references", "references/guide.md"]),
        ]
    )
    def test_rejects_unpublishable_bundled_file_paths(self, _label: str, paths: list[str]) -> None:
        with pytest.raises(CommunitySkillPublishError):
            render_community_skill_files(
                slug="make-pr",
                name="n",
                description="d",
                body="b",
                files=[{"path": path, "content": "x", "content_type": "text/plain"} for path in paths],
            )


class TestPublishableSize:
    @pytest.mark.parametrize("content", ["x" * (256 * 1024 + 1), "é" * (128 * 1024) + "x", "\r\n" * (128 * 1024 + 1)])
    def test_rejects_bundled_files_over_the_community_catalog_limit(self, content: str) -> None:
        with pytest.raises(CommunitySkillPublishValidationError, match="256 KiB"):
            render_community_skill_files(
                slug="make-pr",
                name="n",
                description="d",
                body="b",
                files=[{"path": "references/guide.md", "content": content}],
            )

    @pytest.mark.parametrize(
        "body",
        [
            "x" * (256 * 1024 + 1),
            "é" * (128 * 1024) + "x",
            "x\r\n" * (128 * 1024 - 1) + "xxx",
            "x\r" * (128 * 1024 - 1) + "xxx",
        ],
        ids=["ascii", "utf8", "crlf", "cr"],
    )
    def test_rejects_body_and_files_over_the_community_catalog_total(self, body: str) -> None:
        with pytest.raises(CommunitySkillPublishValidationError, match="1 MiB"):
            render_community_skill_files(
                slug="make-pr",
                name="n",
                description="d",
                body=body,
                files=[{"path": f"references/{index}.md", "content": "x" * (256 * 1024)} for index in range(3)],
            )

    @pytest.mark.parametrize(
        "body,content,file_count",
        [
            ("b", "x" * (256 * 1024), 1),
            ("b", "é" * (128 * 1024), 1),
            ("x" * (300 * 1024), "", 0),
            ("x" * (256 * 1024), "x" * (256 * 1024), 3),
            (" \n" + "x" * (256 * 1024) + "\n ", "x" * (256 * 1024), 3),
            ("x\r\n" * (128 * 1024 - 1) + "xx", "x" * (256 * 1024), 3),
        ],
        ids=["file-boundary", "utf8-file-boundary", "large-body", "total-boundary", "body-whitespace", "body-crlf"],
    )
    def test_renders_skills_within_community_catalog_limits(self, body: str, content: str, file_count: int) -> None:
        rendered = render_community_skill_files(
            slug="make-pr",
            name="n",
            description="d",
            body=body,
            files=[{"path": f"references/{index}.md", "content": content} for index in range(file_count)],
        )

        assert _parse(rendered[0].content)[1] == body.strip()
        assert [file.content for file in rendered[1:]] == [content] * file_count

    @parameterized.expand(
        [
            # Ingest's own per-entry caps: breaching one drops the whole entry, so the pull request
            # merges and the skill never appears in the catalog.
            ("body over the catalog cap", "x" * (MAX_SKILL_BODY_BYTES + 1), 1, 10),
            ("more files than the catalog takes", "b", MAX_COMMUNITY_SKILL_FILE_COUNT + 1, 10),
            ("one file over the catalog cap", "b", 1, MAX_SKILL_FILE_BYTES + 1),
        ]
    )
    def test_rejects_a_skill_no_publish_could_survive(
        self, _label: str, body: str, file_count: int, file_size: int
    ) -> None:
        with pytest.raises(CommunitySkillPublishError):
            render_community_skill_files(
                slug="make-pr",
                name="n",
                description="d",
                body=body,
                files=[
                    {"path": f"references/{index}.md", "content": "x" * file_size, "content_type": "text/markdown"}
                    for index in range(file_count)
                ],
            )

    def test_counts_the_rendered_frontmatter_against_the_tree_cap(self) -> None:
        # Nothing caps how many tags a skill stores, and every one is rendered into SKILL.md, so
        # measuring the fields the files came from instead of the files themselves leaves the
        # difference between them unbounded.
        files = [
            {"path": f"references/{index}.md", "content": "\x01" * 200_000, "content_type": "text/markdown"}
            for index in range(4)
        ]
        fields: dict[str, Any] = {"slug": "make-pr", "name": "n", "description": "d", "body": "b"}

        render_community_skill_files(**fields, files=files)

        with pytest.raises(CommunitySkillPublishValidationError, match="5 MB"):
            render_community_skill_files(**fields, files=files, tags=["t" * MAX_TAG_LENGTH] * 4000)

    def test_rejects_a_skill_whose_encoded_payload_blows_the_tree_cap(self) -> None:
        with pytest.raises(CommunitySkillPublishValidationError, match="5 MB"):
            render_community_skill_files(
                slug="make-pr",
                name="n",
                description="d",
                body="b",
                files=[
                    {"path": f"references/{index}.md", "content": "\x01" * 250_000, "content_type": "text/markdown"}
                    for index in range(4)
                ],
            )


# Generated per run rather than checked in: a PEM in a public repo trips secret scanners, and the
# publisher settings take a real key because the App JWT is signed for real in these tests.
PUBLISHER_PRIVATE_KEY = (
    rsa.generate_private_key(public_exponent=65537, key_size=2048)
    .private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    .decode()
)
PUBLISHER_SETTINGS = {
    "COMMUNITY_SKILLS_GITHUB_INSTALLATION_ID": "4242",
    "COMMUNITY_SKILLS_GITHUB_REPO": "community-skills",
    "COMMUNITY_SKILLS_GITHUB_APP_CLIENT_ID": "Iv23licommunity",
    "COMMUNITY_SKILLS_GITHUB_APP_PRIVATE_KEY": PUBLISHER_PRIVATE_KEY,
    # A usable core App, which the publish path must never fall back to: that App is installed
    # across the whole PostHog org, so a fallback hands publishing a credential for every
    # repository in it. Configured here so every case below holds publishing to its own App.
    "GITHUB_APP_CLIENT_ID": "core",
    "GITHUB_APP_PRIVATE_KEY": PUBLISHER_PRIVATE_KEY,
}


class TestCommunitySkillsPublisher:
    def _response(self, status_code: int, payload: dict) -> MagicMock:
        response = MagicMock()
        response.status_code = status_code
        response.json.return_value = payload
        return response

    @override_settings(**PUBLISHER_SETTINGS)
    @patch("products.skills.backend.api.community_publish_services._publisher_app_request")
    def test_mints_a_token_scoped_to_the_publish_repository(self, mock_request: MagicMock) -> None:
        mock_request.side_effect = [
            self._response(200, {"account": {"login": "PostHog", "type": "Organization"}}),
            self._response(201, {"token": "ghs_x"}),
        ]

        publisher = get_community_skills_publisher()
        assert publisher is not None
        # Every write the publisher makes must share the App-JWT calls' egress label.
        assert publisher.source == "community_skills"

        mint_body = mock_request.call_args.kwargs["json_body"]
        assert mint_body["repositories"] == ["community-skills"]
        # A publish writes files and opens a pull request. Anything else the installation holds is
        # blast radius this transient token has no use for.
        assert mint_body["permissions"] == {"contents": "write", "pull_requests": "write", "metadata": "read"}

    @parameterized.expand(
        [
            ("the app is not installed here", 404, False),
            ("github refuses the app credentials", 401, False),
            ("the installation does not grant the permissions a publish needs", 422, False),
            ("github fails the mint", 500, True),
        ]
    )
    def test_only_a_refused_installation_reads_as_not_configured(
        self, _label: str, token_status: int, is_gateway_failure: bool
    ) -> None:
        # None here becomes the endpoint's 503, which tells the publisher this instance can't publish
        # at all. A transient failure must not say that: it sends them to the manual path over an
        # outage that clears by itself.
        with (
            override_settings(**PUBLISHER_SETTINGS),
            patch("products.skills.backend.api.community_publish_services._publisher_app_request") as mock_request,
        ):
            mock_request.side_effect = [
                self._response(200, {"account": {"login": "PostHog", "type": "Organization"}}),
                self._response(token_status, {}),
            ]

            if is_gateway_failure:
                with pytest.raises(CommunitySkillPublishError):
                    get_community_skills_publisher()
            else:
                assert get_community_skills_publisher() is None

    @override_settings(**PUBLISHER_SETTINGS)
    @patch("products.skills.backend.api.community_publish_services._publisher_app_request")
    def test_github_being_unreachable_while_minting_raises_a_publish_error(self, mock_request: MagicMock) -> None:
        # The App-JWT calls go to the transport directly, so a timeout arrives raw rather than as the
        # GitHubIntegrationError api_request would wrap it in. Unhandled, the endpoint answers 500.
        mock_request.side_effect = requests.ConnectTimeout("boom")

        with pytest.raises(CommunitySkillPublishError):
            get_community_skills_publisher()

    @parameterized.expand(
        [
            ("no client id", {"COMMUNITY_SKILLS_GITHUB_APP_CLIENT_ID": ""}),
            ("no private key", {"COMMUNITY_SKILLS_GITHUB_APP_PRIVATE_KEY": ""}),
            ("a private key that cannot sign", {"COMMUNITY_SKILLS_GITHUB_APP_PRIVATE_KEY": "not-a-pem"}),
            ("no installation", {"COMMUNITY_SKILLS_GITHUB_INSTALLATION_ID": ""}),
        ]
    )
    def test_an_unusable_publisher_app_never_reaches_github(self, _label: str, overrides: dict[str, str]) -> None:
        # Publishing is off on this instance, which is the endpoint's 503. Reaching GitHub anyway
        # would answer a deployment nobody can retry their way out of as though it were an outage,
        # and reaching it under the core App would publish with an org-wide credential.
        with (
            override_settings(**{**PUBLISHER_SETTINGS, **overrides}),
            patch(
                "products.skills.backend.api.community_publish_services._publisher_app_request",
                side_effect=AssertionError("GitHub was called with an unusable publisher App"),
            ),
        ):
            assert get_community_skills_publisher() is None


TEAM_A = "11111111-1111-1111-1111-111111111111"
TEAM_B = "22222222-2222-2222-2222-222222222222"
# Branch for slug "make-pr" published by TEAM_A.
TEAM_A_BRANCH = f"community-skill/make-pr-{publisher_branch_key(TEAM_A)}"
PUBLISHER_KEY_SECRET = "publisher-key-secret"
RETIRED_PUBLISHER_KEY_SECRET = "retired-publisher-key-secret"
TEAM_A_KEY = derive_publisher_key(PUBLISHER_KEY_SECRET, TEAM_A)
TEAM_B_KEY = derive_publisher_key(PUBLISHER_KEY_SECRET, TEAM_B)


def _base_branch_skill_md(publisher_key: str | None) -> dict[str, Any]:
    key_line = f'publisher_key: "{publisher_key}"\n' if publisher_key is not None else ""
    content = f"---\nname: Make PR\ndescription: Open a PR.\n{key_line}---\n\nbody\n"
    return {"sha": "abc", "size": len(content), "content": content}


class TestDerivePublisherKey:
    def test_the_key_depends_on_the_secret_and_fits_the_registry_rule(self) -> None:
        # The key decides who may update a listed skill and is public in SKILL.md. Derived from the
        # team id alone, anyone who learns a team id could compute it and take over that team's skills.
        key = derive_publisher_key(PUBLISHER_KEY_SECRET, TEAM_A)

        assert key != derive_publisher_key(RETIRED_PUBLISHER_KEY_SECRET, TEAM_A)
        assert key != TEAM_B_KEY
        assert re.fullmatch(r"[0-9a-f]{32}", key)


class TestPublishSkillToCommunity:
    @pytest.fixture(autouse=True)
    def _publisher_key_secret(self):
        with override_settings(COMMUNITY_SKILLS_PUBLISHER_KEY_SECRETS=PUBLISHER_KEY_SECRET):
            yield

    def _publisher(self, *, open_pr: dict | None = None) -> MagicMock:
        publisher = MagicMock()
        publisher.get_open_pull_request_for_head.return_value = open_pr
        publisher.get_file_entry.return_value = None
        publisher.commit_files_to_branch.return_value = {"success": True, "commit_sha": "abc123"}
        publisher.create_pull_request.return_value = {
            "success": True,
            "pr_number": 12,
            "pr_url": "https://github.com/PostHog/community-skills/pull/12",
        }
        publisher.delete_branch.return_value = {"success": True}
        return publisher

    def _publish(
        self,
        publisher: MagicMock,
        *,
        publisher_id: str = TEAM_A,
        listed_publisher_key: str | None = None,
        first_party: bool = False,
    ) -> dict:
        with patch(
            "products.skills.backend.api.community_publish_services.get_community_skills_publisher",
            return_value=publisher,
        ):
            return publish_skill_to_community(
                slug="make-pr",
                publisher_id=publisher_id,
                name="Make PR",
                description="Open a PR.",
                body="body",
                files=[{"path": "references/playbook.md", "content": "hints", "content_type": "text/markdown"}],
                listed_publisher_key=listed_publisher_key,
                first_party=first_party,
            )

    @pytest.mark.parametrize(
        "description,body,files",
        [
            ("", "body", []),
            ("d", "body", [{"path": "references/guide.md", "content": "x" * (300 * 1024)}]),
            (
                "d",
                "body",
                [{"path": f"references/{index}.md", "content": "x" * (220 * 1024)} for index in range(5)],
            ),
        ],
        ids=["missing-description", "catalog-file-limit", "catalog-total-limit"],
    )
    def test_a_skill_that_cannot_be_published_is_rejected_before_the_publisher_is_acquired(
        self, description: str, body: str, files: list[dict[str, str]]
    ) -> None:
        # Acquiring the publisher talks to GitHub, so a skill that fails rendering used to come back
        # as 502 or 503 whenever the App was down or unconfigured — advice to retry, for a publish
        # that can only succeed once the publisher edits the skill.
        with patch(
            "products.skills.backend.api.community_publish_services.get_community_skills_publisher",
            side_effect=AssertionError("the publisher was acquired before the skill was validated"),
        ):
            with pytest.raises(CommunitySkillPublishValidationError):
                publish_skill_to_community(
                    slug="make-pr", publisher_id=TEAM_A, name="Make PR", description=description, body=body, files=files
                )

    @parameterized.expand(
        [
            ("nothing listed under the name", None, None, "new", "Add community skill: Make PR"),
            ("the catalog lists our key", TEAM_A_KEY, _base_branch_skill_md(TEAM_A_KEY), "same_publisher", None),
            # Sync restores a removed row when its slug is published again, so its owner may still update it.
            ("a removed catalog row with our key", TEAM_A_KEY, None, "same_publisher", None),
            # The catalog syncs periodically, so it misses a skill that merged since the last sync.
            (
                "the base branch has our key before sync",
                None,
                _base_branch_skill_md(TEAM_A_KEY),
                "same_publisher",
                None,
            ),
        ]
    )
    def test_classifies_a_publish_against_the_listed_publisher(
        self,
        _label: str,
        listed_publisher_key: str | None,
        base_branch_entry: dict[str, Any] | None,
        classification: str,
        title: str | None,
    ) -> None:
        publisher = self._publisher()
        publisher.get_file_entry.return_value = base_branch_entry

        result = self._publish(publisher, listed_publisher_key=listed_publisher_key)

        assert result["classification"] == classification
        _, pr_title, pr_body, _, _ = publisher.create_pull_request.call_args.args
        assert pr_title == (title or "Update community skill: Make PR")
        assert f"`{TEAM_A_KEY}`" in pr_body
        skill_md = publisher.commit_files_to_branch.call_args.args[3]["skills/make-pr/SKILL.md"]
        assert _parse(skill_md)[0]["publisher_key"] == TEAM_A_KEY

    @parameterized.expand(
        [
            ("the catalog lists another publisher", TEAM_B_KEY, None),
            # Added by hand, so nobody can prove they published it.
            ("the catalog lists no key", "", None),
            ("the base branch has another publisher", None, _base_branch_skill_md(TEAM_B_KEY)),
            ("the base branch has no key", None, _base_branch_skill_md(None)),
            ("the base branch cannot be parsed", None, {"sha": "abc", "size": 3, "content": "---"}),
            ("the base branch is too large to read inline", None, {"sha": "abc", "size": 3, "content": None}),
            ("the catalog and base branch disagree", TEAM_A_KEY, _base_branch_skill_md(TEAM_B_KEY)),
        ]
    )
    def test_refuses_a_publish_onto_a_name_another_publisher_holds(
        self, _label: str, listed_publisher_key: str | None, base_branch_entry: dict[str, Any] | None
    ) -> None:
        publisher = self._publisher()
        publisher.get_file_entry.return_value = base_branch_entry

        with pytest.raises(CommunitySkillPublishValidationError, match="already exists"):
            self._publish(publisher, listed_publisher_key=listed_publisher_key)

        publisher.commit_files_to_branch.assert_not_called()
        publisher.create_pull_request.assert_not_called()

    def test_a_skill_published_under_a_retired_secret_still_matches_its_publisher(self) -> None:
        publisher = self._publisher()
        publisher.get_file_entry.return_value = None
        retired_key = derive_publisher_key(RETIRED_PUBLISHER_KEY_SECRET, TEAM_A)

        with override_settings(
            COMMUNITY_SKILLS_PUBLISHER_KEY_SECRETS=f"{PUBLISHER_KEY_SECRET},{RETIRED_PUBLISHER_KEY_SECRET}"
        ):
            result = self._publish(publisher, listed_publisher_key=retired_key)

        assert result["classification"] == "same_publisher"
        skill_md = publisher.commit_files_to_branch.call_args.args[3]["skills/make-pr/SKILL.md"]
        assert _parse(skill_md)[0]["publisher_key"] == TEAM_A_KEY

    def test_publishing_without_a_publisher_key_secret_is_not_configured(self) -> None:
        # A publish without a key could never be updated by its own publisher afterwards.
        with (
            override_settings(COMMUNITY_SKILLS_PUBLISHER_KEY_SECRETS=""),
            patch(
                "products.skills.backend.api.community_publish_services.get_community_skills_publisher",
                side_effect=AssertionError("GitHub was reached without a publisher key secret"),
            ),
        ):
            with pytest.raises(CommunitySkillPublishNotConfiguredError):
                publish_skill_to_community(
                    slug="make-pr", publisher_id=TEAM_A, name="Make PR", description="Open a PR.", body="body"
                )

    @parameterized.expand(
        [
            ("an external publish on a self-hosted instance", False, False),
            ("an external publish on cloud", False, True),
            ("a first-party publish on cloud", True, True),
        ]
    )
    def test_pull_request_body_marks_first_party_and_links_staff_lookup_on_cloud(
        self, _label: str, first_party: bool, cloud: bool
    ) -> None:
        publisher = self._publisher()

        with patch("products.skills.backend.api.community_publish_services.is_cloud", return_value=cloud):
            self._publish(publisher, first_party=first_party)

        pr_body = publisher.create_pull_request.call_args.args[2]
        assert ("PostHog's own organization" in pr_body) is first_party
        assert ("https://us.posthog.com/project/2/sql?open_query=" in pr_body) is cloud
        if cloud:
            assert "properties.skill_name%20%3D%20%27make-pr%27" in pr_body

    def test_commits_every_file_in_one_commit(self) -> None:
        publisher = self._publisher()

        result = self._publish(publisher)

        assert result == {
            "pr_url": "https://github.com/PostHog/community-skills/pull/12",
            "pr_number": 12,
            "branch": TEAM_A_BRANCH,
            "classification": "new",
        }
        publisher.commit_files_to_branch.assert_called_once()
        # The skill's directory is replaced, not merged onto main, so a bundled file dropped since
        # the last publish stops being published instead of surviving on the branch.
        assert publisher.commit_files_to_branch.call_args.kwargs["replace_directory"] == "skills/make-pr"
        committed_files = publisher.commit_files_to_branch.call_args.args[3]
        assert set(committed_files) == {"skills/make-pr/SKILL.md", "skills/make-pr/references/playbook.md"}

    @parameterized.expand(
        [
            ("transient github failure", "GitHub said no", True),
            # A branch that already heads a pull request belongs to that review, not to this call.
            ("pull request already exists", "A pull request already exists for PostHog:community-skill/x.", False),
        ]
    )
    def test_branch_cleanup_when_the_pull_request_fails(self, _label: str, error: str, deleted: bool) -> None:
        publisher = self._publisher()
        publisher.create_pull_request.return_value = {"success": False, "error": error}

        with pytest.raises(CommunitySkillPublishError):
            self._publish(publisher)

        assert publisher.delete_branch.called is deleted
        if deleted:
            assert publisher.delete_branch.call_args.args[1] == TEAM_A_BRANCH

    def test_reuses_the_open_pull_request_for_the_same_skill(self) -> None:
        publisher = self._publisher(
            open_pr={"number": 5, "url": "https://github.com/PostHog/community-skills/pull/5", "base": "main"}
        )

        result = self._publish(publisher)

        assert result["pr_number"] == 5
        publisher.create_pull_request.assert_not_called()
        publisher.commit_files_to_branch.assert_called_once()

    def test_a_reused_pull_request_that_ends_mid_publish_opens_a_new_one(self) -> None:
        # Open when we look before the write, merged by the time the commit lands. Returning it would
        # report success for a review that no longer carries the commit, and leave that commit on a
        # public branch with nothing open over it.
        open_pr = {"number": 5, "url": "https://github.com/PostHog/community-skills/pull/5", "base": "main"}
        publisher = self._publisher(open_pr=open_pr)
        publisher.get_open_pull_request_for_head.side_effect = [open_pr, None]

        result = self._publish(publisher)

        assert result["pr_number"] == 12
        publisher.create_pull_request.assert_called_once()
        publisher.delete_branch.assert_not_called()

    def test_refuses_a_pull_request_retargeted_away_from_the_base_branch(self) -> None:
        # Merging it writes to that other branch, so the skill never reaches the catalog. Reusing it
        # would report a successful publish for content nothing will ever pick up.
        publisher = self._publisher(
            open_pr={"number": 5, "url": "https://github.com/PostHog/community-skills/pull/5", "base": "draft"}
        )

        with pytest.raises(CommunitySkillPublishError):
            self._publish(publisher)

        publisher.commit_files_to_branch.assert_not_called()
        publisher.delete_branch.assert_not_called()

    def test_another_team_publishing_the_same_slug_writes_its_own_branch(self) -> None:
        # Slugs are unique per team, so a slug-only branch would let team B rewrite team A's open PR.
        publisher = self._publisher()

        self._publish(publisher, publisher_id=TEAM_B)

        branch = publisher.commit_files_to_branch.call_args.args[1]
        assert branch.startswith("community-skill/make-pr-")
        assert branch != TEAM_A_BRANCH

    def test_a_concurrent_publish_returns_the_pull_request_that_won_the_race(self) -> None:
        # Both requests force-update the same branch, so the loser's commit is already inside the
        # winner's review. Reporting a failure would deny content that is public by then.
        publisher = self._publisher()
        winner = {"number": 9, "url": "https://github.com/PostHog/community-skills/pull/9", "base": "main"}
        publisher.get_open_pull_request_for_head.side_effect = [None, winner]
        publisher.create_pull_request.return_value = {
            "success": False,
            "error": "A pull request already exists for PostHog:community-skill/x.",
        }

        result = self._publish(publisher)

        assert result["pr_number"] == 9
        publisher.delete_branch.assert_not_called()

    def test_a_pull_request_create_that_times_out_after_landing_keeps_the_branch(self) -> None:
        # api_request doesn't retry a POST, so a transport failure here can still have opened the
        # pull request. Cleaning up blind would delete a branch under live review.
        publisher = self._publisher()
        landed = {"number": 9, "url": "https://github.com/PostHog/community-skills/pull/9", "base": "main"}
        publisher.get_open_pull_request_for_head.side_effect = [None, landed]
        publisher.create_pull_request.side_effect = GitHubIntegrationError("timeout")

        result = self._publish(publisher)

        assert result["pr_number"] == 9
        publisher.delete_branch.assert_not_called()

    def test_a_pull_request_create_that_times_out_with_nothing_landed_deletes_the_branch(self) -> None:
        publisher = self._publisher()
        publisher.get_open_pull_request_for_head.side_effect = [None, None]
        publisher.create_pull_request.side_effect = GitHubIntegrationError("timeout")

        with pytest.raises(CommunitySkillPublishError):
            self._publish(publisher)

        assert publisher.delete_branch.call_args.args[1] == TEAM_A_BRANCH
        # Conditional on our own commit: the branch name is shared with every concurrent publish of
        # this skill from this team, and deleting theirs destroys work only we could have recovered.
        assert publisher.delete_branch.call_args.kwargs["expected_sha"] == "abc123"

    def test_github_being_unreachable_raises_a_publish_error(self) -> None:
        publisher = self._publisher()
        publisher.get_open_pull_request_for_head.side_effect = GitHubIntegrationError("network error")

        with pytest.raises(CommunitySkillPublishError):
            self._publish(publisher)
