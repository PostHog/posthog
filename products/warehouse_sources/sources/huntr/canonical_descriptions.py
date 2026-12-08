from products.warehouse_sources.sources.sdk import CanonicalDescriptions

# Descriptions sourced from the Huntr Organization API docs (https://docs.huntr.co).
# Partial coverage is fine — uncovered columns fall back to LLM enrichment. Huntr timestamps are
# Unix seconds.
CANONICAL_DESCRIPTIONS: CanonicalDescriptions = {
    "members": {
        "description": "A member (job seeker) whose job search the organization is following in Huntr.",
        "docs_url": "https://docs.huntr.co",
        "columns": {
            "id": "The unique ID of the member.",
            "firstName": "The member's first name.",
            "lastName": "The member's last name.",
            "email": "The member's email address.",
            "createdAt": "When the member was created (Unix seconds).",
        },
    },
    "advisors": {
        "description": "An advisor — an organization team member who manages and supports job seekers.",
        "docs_url": "https://docs.huntr.co",
        "columns": {
            "id": "The unique ID of the advisor.",
            "firstName": "The advisor's first name.",
            "lastName": "The advisor's last name.",
            "email": "The advisor's email address.",
        },
    },
    "candidates": {
        "description": "A candidate profile managed within the organization.",
        "docs_url": "https://docs.huntr.co",
        "columns": {
            "id": "The unique ID of the candidate.",
            "firstName": "The candidate's first name.",
            "lastName": "The candidate's last name.",
            "email": "The candidate's email address.",
        },
    },
    "jobs": {
        "description": "A job a member is tracking on their board (a saved role and its application progress).",
        "docs_url": "https://docs.huntr.co",
        "columns": {
            "id": "The unique ID of the job.",
            "title": "The job title.",
            "company": "The company the job is at.",
            "createdAt": "When the job was created (Unix seconds).",
        },
    },
    "job_posts": {
        "description": "A job post published or shared by the organization to its members.",
        "docs_url": "https://docs.huntr.co",
        "columns": {
            "id": "The unique ID of the job post.",
            "title": "The job post title.",
            "createdAt": "When the job post was created (Unix seconds).",
        },
    },
    "employers": {
        "description": "An employer tracked by the organization.",
        "docs_url": "https://docs.huntr.co",
        "columns": {
            "id": "The unique ID of the employer.",
            "name": "The employer's name.",
        },
    },
    "activities": {
        "description": "An activity — an interview, task, or event linked to a member's job search.",
        "docs_url": "https://docs.huntr.co",
        "columns": {
            "id": "The unique ID of the activity.",
            "createdAt": "When the activity was created (Unix seconds).",
        },
    },
    "actions": {
        "description": "An action recorded against a member or job (Huntr's successor to the deprecated events resource).",
        "docs_url": "https://docs.huntr.co",
        "columns": {
            "id": "The unique ID of the action.",
            "createdAt": "When the action was created (Unix seconds).",
        },
    },
    "activity_categories": {
        "description": "A category that classifies an activity, such as Apply, Phone Interview, or Offer Received.",
        "docs_url": "https://docs.huntr.co",
        "columns": {
            "id": "The unique ID of the activity category.",
            "name": "The name of the activity category.",
        },
    },
    "tags": {
        "description": "A tag the organization created to label records such as job posts.",
        "docs_url": "https://docs.huntr.co",
        "columns": {
            "id": "The unique ID of the tag.",
            "name": "The display name of the tag.",
            "description": "An internal description of what the tag means.",
            "color": "The hex color used to display the tag.",
            "targetObjects": "The types of record the tag can be applied to (for example JOB_POST).",
        },
    },
    "candidate_action_metrics": {
        "description": "Per-candidate counts of an action type that employers performed, such as viewing the candidate profile.",
        "docs_url": "https://docs.huntr.co",
        "columns": {
            "candidate_id": "The ID of the candidate the metrics belong to.",
            "action_type": "The action the metrics count (for example CANDIDATE_PROFILE_VIEWED).",
            "uniqueEmployersCt": "The number of unique employers that performed the action.",
            "totalCt": "The total number of times the action was performed.",
            "employers": "The employers that performed the action, each with its own count.",
        },
    },
    "member_groups": {
        "description": "A member group: a set of members, used to share job posts and limit job post visibility.",
        "docs_url": "https://docs.huntr.co",
        "columns": {
            "id": "The unique ID of the member group.",
            "name": "The name of the member group.",
            "description": "The description of the member group.",
            "createdAt": "When the member group was created (Unix seconds).",
        },
    },
    "member_fields": {
        "description": "A custom field the organization defined to describe, filter, and group its members.",
        "docs_url": "https://docs.huntr.co",
        "columns": {
            "id": "The unique ID of the member field. Member rows reference it in memberFieldValues.",
            "name": "The name of the member field.",
            "fieldType": "The field type: MULTIPLE_CHOICE, MULTIPLE_SELECT, TEXT, NUMBER, or DATE.",
            "choices": "The allowed values for MULTIPLE_CHOICE and MULTIPLE_SELECT fields.",
        },
    },
    "goals": {
        "description": "A goal the organization designed for its members, such as a weekly number of applications.",
        "docs_url": "https://docs.huntr.co",
        "columns": {
            "id": "The unique ID of the goal.",
            "name": "The name of the goal.",
            "description": "The private internal description of the goal.",
            "instructions": "The instructions shown to members, in HTML.",
            "status": "The status of the goal, for example ACTIVE.",
            "scheduleType": "Whether the goal is RECURRING or ONE_TIME.",
            "objectiveEntity": "The type of record that counts towards the goal: Activity, Job, or Contact.",
            "objectiveEntityConditions": "The conditions a record must meet to count, such as activity category IDs.",
            "objectiveNumericTarget": "The number of records a member must log to complete the goal.",
            "enrollmentType": "How members are enrolled: MANUAL, ON_SIGNUP, or ON_TRIGGER.",
            "enrollmentStartDate": "When automatic enrollments start (Unix seconds).",
        },
    },
    "member_notes": {
        "description": "An internal note that organization staff or advisors wrote on a member's profile.",
        "docs_url": "https://docs.huntr.co",
        "columns": {
            "id": "The unique ID of the note.",
            "text": "The text of the note.",
            "htmlText": "The text of the note in HTML.",
            "memberId": "The ID of the member the note is about.",
        },
    },
}
