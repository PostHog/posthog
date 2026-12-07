from django.db import models
from django.utils import timezone

from posthog.models.utils import UUIDModel


class CommunitySkillKind(models.TextChoices):
    """What a catalog entry becomes in a team.

    A `skill` is copied in as a plain LLMSkill by the install path. A `scout` runs on a schedule
    under privileged scopes, so it can never arrive that way — the store hands it to the Signals
    scout-create form instead, where a person reviews the cadence and submits it.
    """

    SKILL = "skill", "Skill"
    SCOUT = "scout", "Scout"


class CommunitySkillTrustTier(models.TextChoices):
    OFFICIAL = "official", "Official"
    VERIFIED = "verified", "Verified"
    COMMUNITY = "community", "Community"


class CommunitySkill(UUIDModel):
    """Instance-global catalog of community-shared agent skills.

    The source of truth for skill content is the PostHog/community-skills GitHub repo;
    rows here are a synced read-model that powers in-app discovery, search, ranking, and
    install. This model is deliberately NOT team-scoped — it is shared catalog data (the
    same way DashboardTemplate GLOBAL templates are), so it has no team_id by design.
    Installing a community skill copies it into a team as a regular LLMSkill.
    """

    class Meta:
        db_table = "llm_analytics_communityskill"

    # The repo directory name — the stable, human-readable identifier used in URLs.
    slug = models.CharField(max_length=64, unique=True)

    # What the entry becomes in a team. A scout takes a different route in (see CommunitySkillKind).
    kind = models.CharField(
        max_length=20,
        choices=CommunitySkillKind.choices,
        default=CommunitySkillKind.SKILL,
        db_default=CommunitySkillKind.SKILL,
    )

    # Mirrors the Agent Skills spec fields carried by LLMSkill.
    name = models.CharField(max_length=64)
    description = models.CharField(max_length=4096)
    body = models.TextField()
    license = models.CharField(max_length=255, blank=True, default="")
    compatibility = models.CharField(max_length=500, blank=True, default="")
    allowed_tools = models.JSONField(blank=True, default=list)
    metadata = models.JSONField(blank=True, default=dict)
    # Cadence, emit posture and tags a published scout travels with, held to the shareable subset in
    # `community_scout_config`. Empty for a `skill` entry, and for a scout that declared none.
    scout_config = models.JSONField(blank=True, default=dict, db_default={})

    # Marketplace fields.
    tags = models.JSONField(blank=True, default=list)
    trust_tier = models.CharField(
        max_length=20,
        choices=CommunitySkillTrustTier.choices,
        default=CommunitySkillTrustTier.COMMUNITY,
    )
    author_handle = models.CharField(max_length=255, blank=True, default="")
    # Opaque key of the PostHog team that published the entry through the publish flow, from SKILL.md.
    # Empty for an entry added by hand. A publish onto this slug is allowed only when its key matches.
    publisher_key = models.CharField(max_length=64, blank=True, default="", db_default="")
    github_url = models.CharField(max_length=8201, blank=True, default="")
    # Commit SHA of the repo state this row was last synced from — lets the sync job skip unchanged skills.
    source_sha = models.CharField(max_length=64, blank=True, default="")
    # Denormalized install counter, incremented on each install. Strongest popularity signal.
    install_count = models.PositiveIntegerField(default=0)

    published_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)
    # Soft-delete for skills removed from the repo, so install history and votes survive.
    deleted = models.BooleanField(default=False)


class CommunitySkillFile(UUIDModel):
    class Meta:
        db_table = "llm_analytics_communityskillfile"
        constraints = [
            models.UniqueConstraint(
                fields=["skill", "path"],
                name="unique_community_skill_file_path",
            ),
        ]

    skill = models.ForeignKey(CommunitySkill, on_delete=models.CASCADE, related_name="files")
    path = models.CharField(max_length=500)
    content = models.TextField()
    content_type = models.CharField(max_length=100, default="text/plain")


class CommunitySkillVote(UUIDModel):
    """A single user's upvote of a community skill. User-scoped, not tenant data."""

    class Meta:
        db_table = "llm_analytics_communityskillvote"
        constraints = [
            models.UniqueConstraint(
                fields=["skill", "user"],
                name="unique_community_skill_vote_per_user",
            ),
        ]

    skill = models.ForeignKey(CommunitySkill, on_delete=models.CASCADE, related_name="votes")
    # db_constraint=False: posthog_user is a hot table — a real FK constraint takes a SHARE ROW
    # EXCLUSIVE lock on it at create time. Cascade is still enforced by the ORM collector.
    user = models.ForeignKey("posthog.User", on_delete=models.CASCADE, db_constraint=False, related_name="+")
    created_at = models.DateTimeField(default=timezone.now)
