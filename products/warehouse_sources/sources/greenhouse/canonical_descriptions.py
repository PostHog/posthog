"""Canonical, documentation-sourced descriptions for Greenhouse Harvest endpoints and columns.

Sourced from the official Greenhouse Harvest API reference (https://developers.greenhouse.io/harvest.html).
Keyed by the endpoint names in `settings.py` `GREENHOUSE_ENDPOINTS`, which match the
`ExternalDataSchema.name` of a synced Greenhouse table. Columns absent here fall back to LLM enrichment.
"""

from products.warehouse_sources.sources.sdk import CanonicalDescriptions

# Fields shared by most Greenhouse objects.
_COMMON_COLUMNS = {
    "id": "Unique identifier for the object.",
    "created_at": "Time at which the object was created.",
    "updated_at": "Time at which the object was last updated.",
}


def _columns(**overrides: str) -> dict[str, str]:
    return {**_COMMON_COLUMNS, **overrides}


CANONICAL_DESCRIPTIONS: CanonicalDescriptions = {
    "candidates": {
        "description": "A person who has applied to or been sourced for a job in Greenhouse.",
        "docs_url": "https://developers.greenhouse.io/harvest.html#the-candidate-object",
        "columns": _columns(
            first_name="Candidate's first name.",
            last_name="Candidate's last name.",
            company="Candidate's current company.",
            title="Candidate's current job title.",
            is_private="Whether the candidate record is private.",
            email_addresses="The candidate's email addresses.",
            phone_numbers="The candidate's phone numbers.",
            social_media_addresses="The candidate's social media handles.",
            recruiter="The recruiter assigned to the candidate.",
            coordinator="The coordinator assigned to the candidate.",
            tags="Tags applied to the candidate.",
            applications="Applications associated with the candidate.",
            last_activity="Time of the candidate's most recent activity.",
        ),
    },
    "applications": {
        "description": "A candidate's application to a specific job in Greenhouse.",
        "docs_url": "https://developers.greenhouse.io/harvest.html#the-application-object",
        "columns": _columns(
            candidate_id="ID of the candidate who applied.",
            jobs="Jobs the application is for.",
            status="Status of the application (active, rejected, hired, or converted).",
            applied_at="Time at which the candidate applied.",
            rejected_at="Time at which the application was rejected, if applicable.",
            last_activity_at="Time of the most recent activity on the application.",
            source="The source the application came from.",
            current_stage="The interview stage the application is currently in.",
            rejection_reason="Reason the application was rejected, if applicable.",
            credited_to="The user credited with the application source.",
        ),
    },
    "jobs": {
        "description": "A job (role) being recruited for in Greenhouse.",
        "docs_url": "https://developers.greenhouse.io/harvest.html#the-job-object",
        "columns": _columns(
            name="Title of the job.",
            status="Status of the job (open, closed, or draft).",
            confidential="Whether the job is confidential.",
            requisition_id="External requisition ID for the job.",
            departments="Departments the job belongs to.",
            offices="Offices the job is located in.",
            hiring_team="Users on the job's hiring team.",
            openings="Open headcount for the job.",
            opened_at="Time at which the job was opened.",
            closed_at="Time at which the job was closed.",
        ),
    },
    "job_posts": {
        "description": "A public posting of a job to a job board or career site.",
        "docs_url": "https://developers.greenhouse.io/harvest.html#the-job-post-object",
        "columns": _columns(
            job_id="ID of the job this post is for.",
            title="Title of the job post.",
            location="Location shown on the job post.",
            internal="Whether the post is internal-only.",
            external="Whether the post is published externally.",
            active="Whether the post is currently active.",
            live="Whether the post is currently live.",
            content="Body content of the job post.",
        ),
    },
    "offers": {
        "description": "An offer extended to a candidate for a job in Greenhouse.",
        "docs_url": "https://developers.greenhouse.io/harvest.html#the-offer-object",
        "columns": _columns(
            application_id="ID of the application the offer is tied to.",
            job_id="ID of the job the offer is for.",
            candidate_id="ID of the candidate receiving the offer.",
            version="Version number of the offer.",
            status="Status of the offer (e.g. draft, approved, sent, accepted).",
            sent_at="Time at which the offer was sent.",
            resolved_at="Time at which the offer was resolved.",
            starts_at="Proposed start date in the offer.",
        ),
    },
    "scorecards": {
        "description": "An interviewer's evaluation of a candidate for an interview.",
        "docs_url": "https://developers.greenhouse.io/harvest.html#the-scorecard-object",
        "columns": _columns(
            application_id="ID of the application being evaluated.",
            candidate_id="ID of the candidate being evaluated.",
            interview="Name of the interview the scorecard is for.",
            interview_step="The interview step the scorecard belongs to.",
            interviewer="The interviewer who submitted the scorecard.",
            submitted_by="The user who submitted the scorecard.",
            submitted_at="Time at which the scorecard was submitted.",
            overall_recommendation="The interviewer's overall recommendation (e.g. yes, no, strong yes).",
            attributes="Per-attribute ratings on the scorecard.",
        ),
    },
    "scheduled_interviews": {
        "description": "A scheduled interview event for a candidate's application.",
        "docs_url": "https://developers.greenhouse.io/harvest.html#the-scheduled-interview-object",
        "columns": _columns(
            application_id="ID of the application the interview is for.",
            interview="Name of the interview.",
            organizer="The user who organized the interview.",
            interviewers="The users conducting the interview.",
            status="Status of the scheduled interview.",
            location="Location of the interview.",
            start="Scheduled start time of the interview.",
            end="Scheduled end time of the interview.",
        ),
    },
    "users": {
        "description": "A Greenhouse user account (recruiter, hiring manager, or admin).",
        "docs_url": "https://developers.greenhouse.io/harvest.html#the-user-object",
        "columns": _columns(
            name="Full name of the user.",
            first_name="First name of the user.",
            last_name="Last name of the user.",
            primary_email_address="Primary email address of the user.",
            emails="Email addresses associated with the user.",
            employee_id="External employee ID of the user.",
            disabled="Whether the user account is disabled.",
            site_admin="Whether the user is a site admin.",
        ),
    },
    "departments": {
        "description": "A department that jobs can be assigned to in Greenhouse.",
        "docs_url": "https://developers.greenhouse.io/harvest.html#the-department-object",
        "columns": {
            "id": "Unique identifier for the department.",
            "name": "Name of the department.",
            "parent_id": "ID of the parent department, if nested.",
            "child_ids": "IDs of child departments.",
            "external_id": "External identifier for the department.",
        },
    },
    "offices": {
        "description": "An office location that jobs can be assigned to in Greenhouse.",
        "docs_url": "https://developers.greenhouse.io/harvest.html#the-office-object",
        "columns": {
            "id": "Unique identifier for the office.",
            "name": "Name of the office.",
            "location": "Location details of the office.",
            "parent_id": "ID of the parent office, if nested.",
            "child_ids": "IDs of child offices.",
            "external_id": "External identifier for the office.",
        },
    },
    "sources": {
        "description": "A source that candidates can be attributed to (e.g. a job board or referral).",
        "docs_url": "https://developers.greenhouse.io/harvest.html#the-source-object",
        "columns": {
            "id": "Unique identifier for the source.",
            "name": "Name of the source.",
            "type": "Type of the source.",
        },
    },
    "rejection_reasons": {
        "description": "A configurable reason an application can be rejected for.",
        "docs_url": "https://developers.greenhouse.io/harvest.html#the-rejection-reason-object",
        "columns": {
            "id": "Unique identifier for the rejection reason.",
            "name": "Name of the rejection reason.",
            "type": "Category of the rejection reason.",
        },
    },
    "close_reasons": {
        "description": "A configurable reason a job opening can be closed for.",
        "docs_url": "https://developers.greenhouse.io/harvest.html#the-close-reason-object",
        "columns": {
            "id": "Unique identifier for the close reason.",
            "name": "Name of the close reason.",
        },
    },
    "job_interview_stages": {
        "description": "A stage on a job's interview plan, such as Application Review, Phone Screen, or Offer.",
        "docs_url": "https://harvestdocs.greenhouse.io/reference/get_v3-job-interview-stages",
        "columns": _columns(
            job_id="ID of the job whose interview plan the stage belongs to.",
            name="Name of the stage on the job's interview plan.",
            sort_order="Position of the stage in the interview plan, ascending from 0.",
            active="Whether the stage is on the job's current interview plan.",
        ),
    },
    "openings": {
        "description": "A single headcount slot on a job. An opening closes when a candidate is hired into it or it is closed without a hire.",
        "docs_url": "https://harvestdocs.greenhouse.io/reference/get_v3-openings",
        "columns": _columns(
            job_id="ID of the job the opening belongs to.",
            opening_id="External identifier for the opening, such as an HRIS position ID.",
            opened_at="Time at which the opening became available to fill.",
            closed_at="Time at which the opening was closed.",
            open="Whether the opening is still available to fill.",
            application_id="ID of the application hired into the opening.",
            close_reason_id="ID of the close reason recorded when the opening was closed.",
            target_start_on="Target start date for the hire that fills the opening.",
            sort_order="Position of the opening in the job's list of openings.",
            custom_fields="Custom field values set on the opening.",
        ),
    },
    "user_roles": {
        "description": "An access role that a Greenhouse user can hold, such as Standard, Private, or Site Admin.",
        "docs_url": "https://harvestdocs.greenhouse.io/reference/get_v3-user-roles",
        "columns": _columns(
            name="Display name of the role.",
            role_type="Category of access the role grants: job_admin or site_admin.",
        ),
    },
    "custom_fields": {
        "description": "An organization-defined custom field on jobs, offers, openings, candidates, applications, or users.",
        "docs_url": "https://harvestdocs.greenhouse.io/reference/get_v3-custom-fields",
        "columns": _columns(
            name="Display name of the custom field.",
            name_key="Stable lowercase key derived from the field name.",
            field_type="Resource the field attaches to, such as job, offer, or candidate.",
            value_type="Data type of the field, such as short_text, single_select, or date.",
            active="Whether the field is in use. False after the field is archived.",
            private="Whether only users with the View Private permission can see the field.",
            required="Whether the UI requires a value before the parent record can be saved.",
            sort_order="Display order of the field within its field type.",
            description="Helper text shown below the field label.",
        ),
    },
    "custom_field_options": {
        "description": "A selectable value on a single_select or multi_select custom field.",
        "docs_url": "https://harvestdocs.greenhouse.io/reference/get_v3-custom-field-options",
        "columns": _columns(
            custom_field_id="ID of the custom field the option belongs to.",
            name="Display label of the option.",
            external_id="External identifier for the option from the source system.",
            sort_order="Display order of the option in the field's dropdown.",
            active="Whether the option can still be selected. False after the option is archived.",
        ),
    },
    "candidate_tags": {
        "description": "A tag name defined in the organization that can be applied to candidates.",
        "docs_url": "https://harvestdocs.greenhouse.io/reference/get_v3-candidate-tags",
        "columns": _columns(
            name="Tag label shown on candidate profiles.",
        ),
    },
    "demographic_answers": {
        "description": "An applicant's answer to a demographic question, one row per selected option. Only Site Admins with access to private data and EEOC reports see answers.",
        "docs_url": "https://harvestdocs.greenhouse.io/reference/get_v3-demographic-answers",
        "columns": _columns(
            application_id="ID of the application the answer was submitted on.",
            demographic_question_id="ID of the demographic question the answer responds to.",
            demographic_answer_option_id="ID of the answer option the applicant selected. Null when the question was skipped or the row holds only free-form text.",
            free_form_text="Text the applicant entered for a free-form answer option.",
        ),
    },
    "eeoc": {
        "description": "A voluntary EEOC self-identification response, at most one per application. Only Site Admins with access to private data and EEOC reports see responses.",
        "docs_url": "https://harvestdocs.greenhouse.io/reference/get_v3-eeoc",
        "columns": _columns(
            application_id="ID of the application the response is attached to.",
            candidate_id="ID of the candidate who submitted the response.",
            gender="Self-identified gender, as an object with id and description. Null values mean the question was skipped.",
            race="Self-identified race or ethnicity, as an object with id and description. Null values mean the question was skipped.",
            veteran_status="Self-identified protected-veteran status, as an object with id and description. Null values mean the question was skipped.",
            disability_status="Self-identified disability status, as an object with id and description. Null values mean the question was skipped.",
            submitted_at="Time at which the candidate submitted the questionnaire. Null until the candidate responds.",
        ),
    },
    "notes": {
        "description": "An entry on a candidate's activity feed: a note, a logged email, a system activity, or another note type.",
        "docs_url": "https://harvestdocs.greenhouse.io/reference/get_v3-notes",
        "columns": _columns(
            candidate_id="ID of the candidate the note is attached to.",
            application_id="ID of the application the note is attached to. Null for candidate-level notes.",
            type="Note type, such as NOTE, EMAIL, ACTIVITY, INTERVIEW, or FEEDBACK.",
            subject="Subject line of the note. Always set for EMAIL notes.",
            body="Free-text body of the note, with mentions shown as plain user names.",
            body_with_tags="Body of the note with mentions kept as embedded user tags.",
            user_id="ID of the user who wrote the note. Null for system-generated notes.",
            visibility="Who can see the note: publicly_visible, privately_visible, or admin_only_visible.",
            email_from="Comma-separated From addresses of a logged email.",
            email_to="Comma-separated To addresses of a logged email.",
            email_cc="Cc addresses of a logged email.",
            email_attachment_file_names="File names of the attachments on a logged email.",
            import_hash="De-duplication key set when a bulk import created the note.",
        ),
    },
    "demographic_question_sets": {
        "description": "A group of demographic questions that collects applicant self-identification data on job posts and candidate surveys. Users who are not Site Admins get no rows.",
        "docs_url": "https://harvestdocs.greenhouse.io/reference/get_v3-demographic-question-sets",
        "columns": _columns(
            title="Name of the question set, unique among the organization's active sets.",
            description="Text shown to applicants above the questions, explaining why the data is collected.",
            active="Whether the set is in use. False after the set was removed; past answers still reference it.",
            enabled="Whether the set can be selected on new job posts and surveys. True and null both mean enabled.",
        ),
    },
    "demographic_questions": {
        "description": "A demographic question asked of applicants. Labels the demographic_question_id on demographic answers. Users who are not Site Admins get no rows.",
        "docs_url": "https://harvestdocs.greenhouse.io/reference/get_v3-demographic-questions",
        "columns": _columns(
            demographic_question_set_id="ID of the demographic question set the question belongs to.",
            name="Prompt text shown to applicants. Null on standard Greenhouse questions.",
            sort_order="Position of the question in its set, ascending.",
            active="Whether the question is in use. False after the question was removed; past answers still reference it.",
            required="Whether applicants must answer the question before they submit the application.",
            answer_type="Answer shape: multi_value_single_select (one choice) or multi_value_multi_select (several choices).",
        ),
    },
    "demographic_answer_options": {
        "description": "A choice offered on a demographic question. Labels the demographic_answer_option_id on demographic answers. Users who are not Site Admins get no rows.",
        "docs_url": "https://harvestdocs.greenhouse.io/reference/get_v3-demographic-answer-options",
        "columns": _columns(
            demographic_question_id="ID of the demographic question the option belongs to.",
            name="Label shown to applicants. Null on standard Greenhouse options.",
            sort_order="Position of the option in the question's choice list, ascending.",
            active="Whether applicants can still select the option. False after the option was removed.",
            free_form="Whether selecting the option asks the applicant for free text.",
            decline_to_answer="Whether the option is the structured decline-to-answer choice.",
        ),
    },
    "prospect_pools": {
        "description": "A prospect pool, a CRM group of prospects. Users without CRM access get no rows.",
        "docs_url": "https://harvestdocs.greenhouse.io/reference/get_v3-prospect-pools",
        "columns": _columns(
            name="Name of the prospect pool, unique in the organization.",
            active="Whether the pool is in use. Inactive pools keep their prospects.",
            description="Free-text purpose of the pool.",
            department_ids="IDs of the departments the pool is limited to. Empty when not limited by department.",
            office_ids="IDs of the offices the pool is limited to. Empty when not limited by office.",
            job_ids="IDs of the jobs the pool is limited to. Empty when not limited by job.",
        ),
    },
    "prospect_pool_stages": {
        "description": "A stage that prospects move through in a prospect pool.",
        "docs_url": "https://harvestdocs.greenhouse.io/reference/get_v3-prospect-pool-stages",
        "columns": _columns(
            prospect_pool_id="ID of the prospect pool the stage belongs to.",
            name="Name of the stage. Unique in its pool, but names can repeat across pools.",
            sort_order="Position of the stage in its pool, ascending.",
        ),
    },
    "approval_flows": {
        "description": "An approval flow on a job or an offer. Approvals turned off for the organization give no rows.",
        "docs_url": "https://harvestdocs.greenhouse.io/reference/get_v3-approval-flows",
        "columns": _columns(
            job_id="ID of the job the flow belongs to.",
            offer_id="ID of the offer the flow gates. Set only on offer_candidate flows for a real offer.",
            approval_type="What the flow approves: open_job, offer_job, or offer_candidate.",
            sequential="Whether approver groups are asked one at a time in sort_order, not all at once.",
            version="Revision counter of the flow. It goes up when the flow or its job changes.",
            requested_by_id="ID of the user who started the flow by requesting approvals.",
            approval_status="State of the flow: pending, approved, or rejected.",
        ),
    },
    "approver_groups": {
        "description": "An ordered step in an approval flow, with the number of approvals the step needs.",
        "docs_url": "https://harvestdocs.greenhouse.io/reference/get_v3-approver-groups",
        "columns": _columns(
            approval_flow_id="ID of the approval flow the group belongs to.",
            approvals_required="Number of approvals in the group that resolve it as approved.",
            sort_order="Zero-based position of the group in its flow. Groups with the same value resolve in parallel.",
            required_for_exception="Whether the group must still approve when the flow is processed as an exception.",
            resolved_at="Time at which the group was approved or rejected. Null while pending.",
        ),
    },
    "approvers": {
        "description": "A user assigned to approve in an approver group, with the state of their response.",
        "docs_url": "https://harvestdocs.greenhouse.io/reference/get_v3-approvers",
        "columns": _columns(
            approver_group_id="ID of the approver group the approver belongs to.",
            user_id="ID of the user assigned as the approver.",
            sort_order="Position of the approver in the group. Lower values are asked first in a sequential flow.",
            status="State of the response: waiting, due, approved, or rejected.",
            resolved_by_id="ID of the user who approved or rejected for this approver.",
            resolved_at="Time at which the approver approved or rejected. Null while waiting or due.",
            request_sent_at="Time at which the approval request email was first sent.",
            version_sent="Version of the approval flow when the request was sent.",
            reminder_sent_at="Time of the most recent manual reminder.",
            reminder_sent_by_id="ID of the user who sent the most recent manual reminder.",
            reminders_sent="Number of manual reminders sent.",
            auto_reminders_sent="Number of automatic reminders sent since the request was last issued.",
            send_auto_reminder_at="Date on which the next automatic reminder is sent.",
            added_by_custom_field_id="ID of the user custom field that added the approver, when added that way.",
        ),
    },
}
