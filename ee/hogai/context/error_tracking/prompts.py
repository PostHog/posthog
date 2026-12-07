ERROR_TRACKING_ISSUE_CONTEXT_TEMPLATE = """
## Error Tracking Issue: {issue_name}

**Issue ID:** {issue_id}
**Status:** {issue_status}
**Description:** {issue_description}

### Stack Trace

{stacktrace}
""".strip()

ERROR_TRACKING_DATA_TAG = "error_tracking_data"
ERROR_TRACKING_DATA_ORIGIN = "exception events, which anyone who holds the project's public token can send"
