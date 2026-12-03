from rest_framework import serializers

from products.business_knowledge.backend.github_repos import (
    MAX_GITHUB_REPOS,
    RepositoryCacheStatus,
    RepositoryHitKind,
    RepositoryVisibility,
)


class RepositoryVisibilitySerializer(serializers.Serializer):
    full_name = serializers.CharField(help_text="Lowercased owner/repo name of a selected repository.")
    visibility = serializers.ChoiceField(
        choices=RepositoryVisibility.choices, help_text="Whether GitHub reports the repository as public or private."
    )


class RepositoryConnectionSerializer(serializers.Serializer):
    connected = serializers.BooleanField(help_text="True when a GitHub installation is connected for this environment.")
    integration_id = serializers.IntegerField(
        allow_null=True,
        help_text="Connected GitHub integration id, or null when GitHub is not connected.",
    )
    integration_name = serializers.CharField(
        help_text="GitHub account name for the connected installation. Empty when GitHub is not connected."
    )
    repos = serializers.ListField(
        child=serializers.CharField(),
        help_text="Lowercased owner/repo names business knowledge is allowed to read.",
    )
    repo_visibility = RepositoryVisibilitySerializer(
        many=True,
        help_text="Visibility of each selected repository. A repository is missing when its visibility is not known yet.",
    )


class RepositoryConnectSerializer(serializers.Serializer):
    integration_id = serializers.IntegerField(help_text="Id of a GitHub integration on this environment.")


class RepositorySelectionSerializer(serializers.Serializer):
    repos = serializers.ListField(
        child=serializers.CharField(),
        allow_empty=True,
        max_length=MAX_GITHUB_REPOS,
        help_text=f"owner/repo names to allow. At most {MAX_GITHUB_REPOS}. Replaces the current list.",
    )


class RepositorySearchQuerySerializer(serializers.Serializer):
    query = serializers.CharField(help_text="File names, path fragments, or identifiers to match. Not a full sentence.")
    repo = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text="Limit the search to this owner/repo. It must already be selected. Omit to search every selected repository.",
    )
    library_id = serializers.UUIDField(
        required=False,
        help_text=(
            "Limit the search to repositories in this library. "
            "Pass the same id to document search and file read. Omit to search every selected repository."
        ),
    )


class RepositoryFileQuerySerializer(serializers.Serializer):
    repo = serializers.CharField(help_text="owner/repo to read. It must already be selected.")
    path = serializers.CharField(help_text="File path returned by the repository search.")
    library_id = serializers.UUIDField(
        required=False,
        help_text=(
            "Require the repository to be in this library. "
            "Pass the same id used for document search and repository search. Omit to read any selected repository."
        ),
    )


class RepositorySearchHitSerializer(serializers.Serializer):
    repo = serializers.CharField(help_text="Lowercased owner/repo the hit came from.")
    path = serializers.CharField(help_text="File path. Empty for a README hit.")
    url = serializers.URLField(help_text="Permalink for the hit. Cite this when you use the hit.")
    kind = serializers.ChoiceField(
        choices=RepositoryHitKind.choices,
        help_text="path is a file name match. readme is a short excerpt of the repository README.",
    )
    excerpt = serializers.CharField(help_text="Short README excerpt. Empty for a path hit.")


class RepositoryCacheStateSerializer(serializers.Serializer):
    repo = serializers.CharField(help_text="Lowercased owner/repo.")
    tree_truncated = serializers.BooleanField(
        help_text="True when the cached file list is incomplete because the repository has too many files."
    )
    cache_status = serializers.ChoiceField(
        choices=RepositoryCacheStatus.choices,
        help_text="ready means the file list was cached recently. warming means a refresh was just queued.",
    )
    description = serializers.CharField(
        allow_blank=True,
        help_text="GitHub description for this repository. Empty when GitHub has none or the cache has not loaded it.",
    )


class RepositorySearchResponseSerializer(serializers.Serializer):
    results = RepositorySearchHitSerializer(many=True, help_text="Path matches, then README excerpts.")
    repositories = RepositoryCacheStateSerializer(
        many=True,
        help_text=(
            "Cache state for each repository that was searched. "
            "Empty when no repository is selected for business knowledge, so there is nothing to search."
        ),
    )


class RepositoryFileSerializer(serializers.Serializer):
    repo = serializers.CharField(help_text="Lowercased owner/repo.")
    path = serializers.CharField(help_text="File path that was read.")
    url = serializers.URLField(
        help_text="Permalink for this file at the cached commit. Cite this when you use the file."
    )
    content = serializers.CharField(help_text="File text, cut off at 32,000 characters.")
    truncated = serializers.BooleanField(help_text="True when content was cut off at 32,000 characters.")
