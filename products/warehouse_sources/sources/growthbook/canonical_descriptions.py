from products.warehouse_sources.sources.sdk import CanonicalDescriptions

CANONICAL_DESCRIPTIONS: CanonicalDescriptions = {
    "features": {
        "description": "Feature flags with default values, targeting rules, environments, and revision metadata."
    },
    "experiments": {"description": "Experiments with hypotheses, variations, phases, analysis settings, and status."},
    "metrics": {
        "description": "Legacy metric definitions with data sources, query settings, and measurement behavior."
    },
    "fact_tables": {"description": "Fact table definitions with SQL, identifier columns, and data source references."},
    "fact_metrics": {
        "description": "Metrics built from fact tables, including numerator, denominator, and analysis settings."
    },
    "segments": {"description": "Reusable experiment populations defined by queries or fact table filters."},
    "dimensions": {"description": "Query-based dimensions for grouping experiment results."},
    "projects": {"description": "Projects that organize feature flags, experiments, and access settings."},
    "environments": {
        "description": "Feature flag environments and their default states, project scopes, and parent environments."
    },
    "saved_groups": {"description": "Reusable targeting groups defined by attribute values or conditions."},
    "data_sources": {"description": "Data source definitions with identifier types and experiment assignment queries."},
    "members": {"description": "Organization members with global roles, project roles, and environment access."},
    "teams": {"description": "Teams with their members, global roles, project roles, and environment access."},
    "namespaces": {
        "description": "Namespaces that split traffic so experiments in the same namespace stay mutually exclusive."
    },
    "holdouts": {
        "description": "Holdouts that keep a persistent control group out of features and experiments, with their linked experiments, features, and lifecycle stage."
    },
    "experiment_results": {
        "description": "The latest completed results snapshot for each experiment, with per-variation metric results and analysis settings.",
        "docs_url": "https://docs.growthbook.io/api/",
        "columns": {
            "id": "Unique identifier of the results snapshot.",
            "experimentId": "ID of the experiment the snapshot belongs to.",
            "phase": "Experiment phase the snapshot analyzes.",
            "dateStart": "Start of the analysis window.",
            "dateEnd": "End of the analysis window.",
            "dateUpdated": "When the snapshot was last updated.",
            "results": "Results per dimension, with total users, the sample ratio mismatch check, and metric analyses for each variation.",
        },
    },
    "feature_revisions": {
        "description": "Feature flag revisions across all features, with their status, author, rules, and publish state.",
        "docs_url": "https://docs.growthbook.io/api/",
        "columns": {
            "id": "Stable identifier of the revision.",
            "featureId": "ID of the feature the revision belongs to.",
            "baseVersion": "Feature version the revision was created from.",
            "version": "Version number of the revision.",
            "date": "When the revision was created.",
            "status": "Review and publish status of the revision.",
            "rules": "Feature rules in the revision, each with its own environment scope.",
        },
    },
    "saved_group_revisions": {
        "description": "Saved group revisions with their proposed changes, reviews, and publish state.",
        "docs_url": "https://docs.growthbook.io/api/",
        "columns": {
            "id": "Unique identifier of the revision.",
            "status": "Review and publish status of the revision.",
            "authorId": "User or API key ID that created the revision.",
            "baseSavedGroup": "The saved group the revision started from.",
            "proposedSavedGroup": "The saved group as it would be after the revision is published.",
            "proposedChanges": "Changes the revision proposes to the saved group.",
        },
    },
    "reports": {
        "description": "Saved experiment reports with their analysis settings, sharing level, and latest results.",
        "docs_url": "https://docs.growthbook.io/api/",
        "columns": {
            "id": "Unique identifier of the report.",
            "type": "Report type: experiment-snapshot, or the legacy experiment shape.",
            "status": "Whether the report is published or private in the GrowthBook UI.",
            "shareLevel": "Visibility of the report: public, organization, or private.",
            "experimentId": "ID of the experiment the report analyzes.",
            "snapshotStatus": "Status of the latest report snapshot.",
        },
    },
    "contextual_bandits": {
        "description": "Contextual bandits with their variations, contextual attributes, decision metric, and allocation settings.",
        "docs_url": "https://docs.growthbook.io/api/",
    },
    "contextual_bandit_results": {
        "description": "The latest stats engine output for each contextual bandit, with overall variation weights and per-leaf results.",
        "docs_url": "https://docs.growthbook.io/api/",
        "columns": {
            "contextualBanditId": "ID of the contextual bandit the results belong to.",
            "contextualBanditSnapshot": "Per-context responses and per-leaf statistics from the latest run.",
            "overallWeights": "Variation weights across all contexts.",
            "results": "Per-leaf targeting conditions, variation statistics, and health checks.",
            "latest": "Status of the most recent snapshot run.",
        },
    },
}
