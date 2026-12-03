"""Canonical, documentation-sourced descriptions for Waydev endpoints and columns.

Sourced from the official Waydev API reference (https://api-docs.waydev.co). Keyed by the
resource names in `settings.py` `ENDPOINTS`, which match the `ExternalDataSchema.name` of a
synced Waydev table. Columns absent here fall back to LLM enrichment.
"""

from products.warehouse_sources.sources.sdk import CanonicalDescriptions

CANONICAL_DESCRIPTIONS: CanonicalDescriptions = {
    "Metrics": {
        "description": "The catalog of engineering metrics Waydev can report on for your account, such as "
        "impact, code churn, active days, and efficiency.",
        "docs_url": "https://api-docs.waydev.co/",
        "columns": {
            "id": "Metric identifier, used elsewhere as the metric key.",
            "name": "Human-readable name of the metric.",
            "unit": "Unit the metric is measured in.",
            "description": "HTML-formatted description of what the metric measures.",
        },
    },
    "Incidents": {
        "description": "An incident logged against a repository in Waydev, used to compute "
        "DORA metrics such as change failure rate and mean time to recovery.",
        "docs_url": "https://api-docs.waydev.co/retrieves-all-the-incidents-in-your-account",
        "columns": {
            "id": "Unique identifier of the incident.",
            "developer_id": "Identifier of the developer associated with the incident.",
            "repository_id": "Identifier of the repository the incident was logged against.",
            "number": "Reference number of the incident.",
            "title": "Title of the incident.",
            "url": "URL to the incident in its source system.",
            "issued_at": "Date and time the incident was raised.",
            "fixed_at": "Date and time the incident was marked as resolved, if any.",
        },
    },
    "Repositories": {
        "description": "A code repository connected to Waydev from a Git provider, including repositories "
        "that are not selected for processing.",
        "docs_url": "https://api-docs.waydev.co/returns-information-about-the-repositories-in-your-account",
        "columns": {
            "id": "Unique identifier of the repository in Waydev.",
            "name": "Short name of the repository.",
            "full_name": "Full name of the repository, including its owner or namespace.",
            "html_url": "URL of the repository at its Git provider.",
            "is_selected": "Whether the repository is selected for processing in Waydev.",
            "provider": "Git provider that hosts the repository, such as GitHub.",
        },
    },
    "Contributors": {
        "description": "A contributor (developer identity) known to Waydev from a connected integration.",
        "docs_url": "https://api-docs.waydev.co/list-contributors-in-your-account",
        "columns": {
            "id": "Unique identifier of the contributor.",
            "email": "Email address of the contributor.",
            "official_name": "Name of the contributor in Waydev.",
            "teams": "Teams the contributor belongs to.",
            "integration": "Integration the contributor comes from, such as Jira or GitLab.",
            "merged_developers": "Other developer identities merged into this contributor.",
        },
    },
    "Teams": {
        "description": "A team of developers defined in Waydev, used to group engineering metrics.",
        "docs_url": "https://api-docs.waydev.co/retrieves-all-the-teams-in-your-account",
        "columns": {
            "id": "Unique identifier of the team.",
            "name": "Name of the team.",
            "members_count": "Number of members in the team.",
            "members": "Members of the team, with their names and email addresses.",
            "settings": "Team settings that change how metrics are computed, such as merge and "
            "lines-of-code exclusions and the stats time zone.",
        },
    },
    "TeamMembers": {
        "description": "A developer's membership in a Waydev team, one row per team and developer.",
        "docs_url": "https://api-docs.waydev.co/retrieves-all-members-for-a-specific-team-in-your-account",
        "columns": {
            "id": "Identifier of the developer.",
            "team_id": "Identifier of the team the developer belongs to.",
            "username": "Username of the developer.",
            "name": "Name of the developer.",
            "email": "Email address of the developer.",
        },
    },
    "PullRequests": {
        "description": "A pull request in a repository selected for processing in Waydev.",
        "docs_url": "https://api-docs.waydev.co/retrieves-pull-requests-that-belong-to-the-given-repository",
        "columns": {
            "id": "Identifier of the pull request in Waydev.",
            "repository_id": "Identifier of the repository the pull request belongs to.",
            "title": "Title of the pull request.",
            "body": "Description of the pull request.",
            "state": "State of the pull request, such as merged.",
            "uuid": "Identifier of the pull request at its Git provider.",
            "created_date": "Date and time the pull request was opened.",
            "merged_date": "Date and time the pull request was merged, if any.",
            "closed_date": "Date and time the pull request was closed, if any.",
        },
    },
    "Commits": {
        "description": "A commit in a repository selected for processing in Waydev.",
        "docs_url": "https://api-docs.waydev.co/retrieves-commits-that-belong-to-the-given-repository",
        "columns": {
            "id": "Identifier of the commit in Waydev.",
            "repository_id": "Identifier of the repository the commit belongs to.",
            "message": "Commit message.",
            "sha": "Git SHA of the commit.",
            "date": "Date and time of the commit.",
            "date_local": "Date and time of the commit in local time.",
            "type": "Type of change Waydev assigned to the commit, such as code.",
        },
    },
    "TicketProjects": {
        "description": "A ticket project connected to Waydev from an issue tracker such as Jira, including "
        "projects that are not selected for processing.",
        "docs_url": "https://api-docs.waydev.co/returns-information-about-the-ticket-projects-in-your-account",
        "columns": {
            "id": "Unique identifier of the ticket project in Waydev.",
            "name": "Short name or key of the ticket project.",
            "full_name": "Full name of the ticket project.",
            "url": "URL of the ticket project at its issue tracker.",
            "is_selected": "Whether the ticket project is selected for processing in Waydev.",
            "provider": "Issue tracker that hosts the ticket project, such as Jira.",
        },
    },
    "Tickets": {
        "description": "A ticket in a ticket project selected for processing in Waydev.",
        "docs_url": "https://api-docs.waydev.co/retrieves-tickets-that-belong-to-the-given-ticket-project",
        "columns": {
            "id": "Identifier of the ticket in Waydev.",
            "ticket_project_id": "Identifier of the ticket project the ticket belongs to.",
            "title": "Title of the ticket.",
            "state": "State of the ticket, such as complete.",
            "url": "URL of the ticket at its issue tracker.",
            "created_date": "Date and time the ticket was created.",
        },
    },
}
